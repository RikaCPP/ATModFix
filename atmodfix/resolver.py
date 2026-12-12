"""Plant Reparaturen. Jede Änderung wird vorab mit der vollständigen Analyse geprüft."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Iterator

from .analyze import (BAD_BUILD, DUPLICATE, ERROR, INCOMPATIBLE, LOADER, MINECRAFT, MISSING, VERSION, WARNING, Analysis,
                      Problem, Provider, analyze, effective_platforms, loader_display, satisfied)
from .instance import Instance
from .metadata import JarInfo, ModInfo
from .modrinth import Candidate, Modrinth, SourceError

MAX_ITER = 60
MAX_CHANGES_PER_MOD = 3
SCAN_PER_PROJECT = 12


@dataclass
class Action:
    kind: str                       # replace | add | remove | enable
    reason: str
    old: JarInfo | None = None      # replace/remove: Jar im mods-Ordner; enable: Jar in disabledmods
    new: Candidate | None = None
    new_jar: JarInfo | None = None  # Jar, das danach im mods-Ordner liegt (replace/add/enable)
    old_version: str | None = None
    new_version: str | None = None
    modid: str | None = None

    def describe(self) -> str:
        if self.kind == "replace":
            return (f"ERSETZEN  {self.old.filename}  →  {self.new.filename}"
                    f"   ({self.modid} {self.old_version} → {self.new_version})")
        if self.kind == "add":
            return f"HINZUFÜGEN  {self.new.filename}   ({self.modid} {self.new_version}, {self.new.project_title})"
        if self.kind == "remove":
            return f"ENTFERNEN  {self.old.filename}   (in die Sicherung verschoben)"
        if self.kind == "enable":
            return f"AKTIVIEREN  {self.old.filename}   (aus disabledmods zurück in mods)"
        if self.kind == "disable":
            return f"DEAKTIVIEREN  {self.old.filename}   (nach disabledmods, wie „Disable“ in ATLauncher)"
        return self.kind


@dataclass
class Plan:
    instance: Instance
    actions: list[Action]
    before: Analysis
    after: Analysis
    manual: list[str] = field(default_factory=list)
    log: list[str] = field(default_factory=list)

    @property
    def unresolved(self) -> list[Problem]:
        return self.after.errors

    @property
    def new_errors(self) -> list[Problem]:
        """Fehler, die erst durch diesen Plan entstehen würden (z. B. nicht auflösbare Folgeabhängigkeiten)."""
        old = {p.key for p in self.before.errors}
        return [p for p in self.after.errors if p.key not in old]


def _state_after(state: list[JarInfo], acts: list[Action]) -> list[JarInfo]:
    out = list(state)
    for a in acts:
        if a.kind in ("replace", "remove", "disable"):
            out = [j for j in out if j is not a.old]
        if a.kind in ("replace", "add", "enable"):
            out.append(a.new_jar)
    return out


class Resolver:
    def __init__(self, inst: Instance, source: Modrinth, log=print, max_downloads: int = 80):
        self.inst = inst
        self.src = source
        self.log = log
        self.max_downloads = max_downloads
        self.loaders = inst.modrinth_loaders()
        self.platforms = effective_platforms(inst)
        self.project_of_sha1: dict[str, str] = {}
        self.version_of_sha1: dict[str, dict] = {}
        self.download_budget_hit = False

    # ------------------------------------------------------------------ Hilfen
    def _mod_in(self, jar: JarInfo, modid: str) -> ModInfo | None:
        for p in self.platforms:
            for m in jar.mods_for(p) + jar.nested_for(p):
                if m.modid == modid or modid in m.provides:
                    return m
        return None

    def _root_mod(self, jar: JarInfo, modid: str) -> ModInfo | None:
        for p in self.platforms:
            for m in jar.mods_for(p):
                if m.modid == modid:
                    return m
        return None

    def _fetch(self, c: Candidate) -> JarInfo | None:
        if c._jar is None and self.src.downloads >= self.max_downloads:
            self.download_budget_hit = True
            return None
        try:
            jar = self.src.fetch(c)
        except SourceError as e:
            self.log(f"  ! {e}")
            return None
        self.project_of_sha1[jar.sha1] = c.project_id
        return jar

    def _basic_ok(self, jar: JarInfo) -> bool:
        """Passt das Jar überhaupt zu Minecraft-Version und Loader?"""
        a = analyze(self.inst, [jar])
        if not any(a.jar_platform.values()):
            return False
        return not any(p.kind in (MINECRAFT, LOADER) for p in a.errors)

    def _constraints(self, a: Analysis, modid: str, exclude_owner: str | None = None):
        out = []
        for _jar, m in a.active:
            if m.modid == exclude_owner or m.modid == modid:
                continue
            for d in m.deps:
                if d.modid == modid and d.kind in ("required", "optional") and d.side != "SERVER":
                    out.append((m, d))
        return out

    def _projects_for_jar(self, jar: JarInfo | None) -> list[str]:
        if jar is None:
            return []
        p = self.project_of_sha1.get(jar.sha1)
        return [p] if p else []

    def _projects_for_modid(self, modid: str, a: Analysis, hint_jars: list[JarInfo]) -> list[str]:
        found: list[str] = []

        def add(pid):
            if pid and pid not in found:
                found.append(pid)
        # 1. Jar, das die Mod schon enthält
        prov = a.providers.get(modid)
        if prov and prov.jar is not None and not prov.nested:
            for pid in self._projects_for_jar(prov.jar):
                add(pid)
        # 2. Pflicht-Abhängigkeiten, die Modrinth für die anfragende Mod kennt
        for j in hint_jars:
            v = self.version_of_sha1.get(j.sha1)
            if v:
                for pid in self.src.dependency_projects(v):
                    add(pid)
        # 3. Slug == Mod-ID
        for slug in dict.fromkeys([modid, modid.replace("_", "-"), modid.replace("_", "")]):
            try:
                p = self.src.project(slug)
            except SourceError:
                p = None
            if p and p.get("project_type") == "mod":
                add(p["id"])
        # 4. Suche
        try:
            for hit in self.src.search(modid, self.loaders, self.inst.mc_version, limit=5):
                add(hit.get("project_id"))
        except SourceError as e:
            self.log(f"  ! Suche nach {modid} fehlgeschlagen: {e}")
        return found

    def _candidates(self, pid: str) -> list[Candidate]:
        try:
            return self.src.candidates(pid, self.loaders, self.inst.mc_version)
        except SourceError as e:
            self.log(f"  ! {e}")
            return []

    # ------------------------------------------------------------------ Optionen
    def _x_options(self, p: Problem, a: Analysis, why: str) -> Iterator[list[Action]]:
        """Abhängigkeit X ersetzen bzw. hinzufügen, sodass alle Anforderungen an X erfüllt sind."""
        X = p.target
        prov = p.found
        cons = self._constraints(a, X)
        cur_jar = prov.jar if prov and not prov.builtin else None
        standalone = cur_jar is not None and not prov.nested and self._root_mod(cur_jar, X) is not None
        hint = [p.owner_jar] if p.owner_jar else []
        for pid in self._projects_for_modid(X, a, hint):
            scanned = 0
            for c in self._candidates(pid):
                if cur_jar is not None and c.sha1 == cur_jar.sha1:
                    continue
                if scanned >= SCAN_PER_PROJECT:
                    break
                jar = self._fetch(c)
                scanned += 1
                if jar is None:
                    break
                m = self._mod_in(jar, X)
                if m is None:
                    break  # falsches Projekt
                newp = Provider(X, m.version, jar, m)
                if not all(satisfied(self.inst, d, newp) for _o, d in cons):
                    continue
                if not self._basic_ok(jar):
                    continue
                if standalone:
                    yield [Action("replace", why, old=cur_jar, new=c, new_jar=jar, old_version=prov.version,
                                  new_version=m.version, modid=X)]
                else:
                    yield [Action("add", why, new=c, new_jar=jar, new_version=m.version, modid=X)]
                break  # beste passende Version dieses Projekts gefunden

    def _owner_options(self, p: Problem, a: Analysis, why: str) -> Iterator[list[Action]]:
        """Die anfragende Mod A durch eine Version ersetzen, die mit dem Rest zufrieden ist."""
        A = p.owner
        jar_a = p.owner_jar
        if A is None or jar_a is None or self._root_mod(jar_a, A.modid) is None:
            return
        pids = self._projects_for_jar(jar_a) or self._projects_for_modid(A.modid, a, [])
        for pid in pids:
            scanned = 0
            for c in self._candidates(pid):
                if c.sha1 == jar_a.sha1:
                    continue
                if scanned >= SCAN_PER_PROJECT:
                    break
                jar = self._fetch(c)
                scanned += 1
                if jar is None:
                    break
                m = self._root_mod(jar, A.modid)
                if m is None:
                    break
                if not self._basic_ok(jar):
                    continue
                if p.kind in (VERSION, INCOMPATIBLE) and p.target:
                    deps = [d for d in m.deps if d.modid == p.target and d.side != "SERVER"]
                    prov = a.providers.get(p.target)
                    ok = True
                    for d in deps:
                        if d.kind in ("required", "optional") and prov is not None and not satisfied(self.inst, d, prov):
                            ok = False
                        if d.kind in ("incompatible", "breaks") and prov is not None and satisfied(self.inst, d, prov):
                            ok = False
                    if not ok:
                        continue
                yield [Action("replace", why, old=jar_a, new=c, new_jar=jar, old_version=A.version,
                              new_version=m.version, modid=A.modid)]
                break

    def _rebuild_options(self, p: Problem, a: Analysis, why: str) -> Iterator[list[Action]]:
        """Fehlerhaft gebautes Jar durch eine korrekt gebaute Datei ersetzen – dieselbe Version bevorzugt."""
        A, jar_a = p.owner, p.owner_jar
        if A is None or jar_a is None:
            return
        pids = self._projects_for_jar(jar_a) or self._projects_for_modid(A.modid, a, [])
        for pid in pids:
            cands = self._candidates(pid)
            same = [c for c in cands if c.version_number.split("+")[0].split("-")[0] == A.version
                    or A.version in c.version_number]
            ordered = same + [c for c in cands if c not in same and c.version_type == "release"]
            for c in ordered[:SCAN_PER_PROJECT]:
                if c.sha1 == jar_a.sha1:
                    continue
                jar = self._fetch(c)
                if jar is None:
                    return
                m = self._root_mod(jar, A.modid)
                if m is None:
                    break
                if jar.srg_refs == 0 and jar.named_refs >= 10:
                    continue
                if not self._basic_ok(jar):
                    continue
                yield [Action("replace", why, old=jar_a, new=c, new_jar=jar, old_version=A.version + " (kaputter Build)",
                              new_version=m.version, modid=A.modid)]
                return

    def _enable_options(self, p: Problem, a: Analysis, disabled: list[JarInfo], why: str) -> Iterator[list[Action]]:
        cons = self._constraints(a, p.target)
        for j in disabled:
            m = self._root_mod(j, p.target)
            if m and all(satisfied(self.inst, d, Provider(p.target, m.version, j, m)) for _o, d in cons):
                yield [Action("enable", why, old=j, new_jar=j, new_version=m.version, modid=p.target)]

    def _options(self, p: Problem, a: Analysis, disabled: list[JarInfo]) -> Iterator[list[Action]]:
        why = p.message
        if p.kind == MISSING:
            yield from self._enable_options(p, a, disabled, why)
            yield from self._x_options(p, a, why)
        elif p.kind == VERSION:
            if p.too_old:
                yield from self._x_options(p, a, why)
                yield from self._owner_options(p, a, why)
            else:
                yield from self._owner_options(p, a, why)
                yield from self._x_options(p, a, why)
        elif p.kind == MINECRAFT:
            yield from self._owner_options(p, a, why)
        elif p.kind == INCOMPATIBLE:
            yield from self._owner_options(p, a, why)
        elif p.kind == BAD_BUILD:
            yield from self._rebuild_options(p, a, why)
        elif p.kind == DUPLICATE and p.severity == WARNING:
            yield [Action("remove", f"Ältere Kopie von „{p.target}“ – {loader_display(self.inst)} lädt sie ohnehin nicht.",
                          old=j) for j in p.extra_jars]

    # ------------------------------------------------------------------ Hauptschleife
    def plan(self, jars: list[JarInfo], disabled: list[JarInfo], pre: list[Action] | None = None) -> Plan:
        try:
            known = self.src.versions_by_sha1([j.sha1 for j in jars + disabled])
        except SourceError as e:
            self.log(f"  ! Modrinth-Abfrage fehlgeschlagen: {e}")
            known = {}
        for sha1, v in known.items():
            self.project_of_sha1[sha1] = v["project_id"]
            self.version_of_sha1[sha1] = v

        before = analyze(self.inst, jars)
        state = _state_after(list(jars), pre or [])
        actions: list[Action] = list(pre or [])
        failed: set[tuple] = set()
        visited = {frozenset(j.sha1 for j in state)}
        changes: Counter = Counter()
        manual: list[str] = []

        for _ in range(MAX_ITER):
            a = analyze(self.inst, state)
            todo = [p for p in a.problems if p.key not in failed and (
                (p.severity == ERROR and p.kind in (MISSING, VERSION, MINECRAFT, INCOMPATIBLE, BAD_BUILD)) or
                (p.severity == WARNING and p.kind == DUPLICATE))]
            if not todo:
                break
            p = todo[0]
            self.log(f"• {p.message}")
            before_keys = {q.key for q in a.errors}
            accepted = None
            for acts in self._options(p, a, disabled):
                if any(changes[act.modid] >= MAX_CHANGES_PER_MOD for act in acts if act.modid):
                    continue
                new_state = _state_after(state, acts)
                sig = frozenset(j.sha1 for j in new_state)
                if sig in visited:
                    continue
                a2 = analyze(self.inst, new_state)
                if p.key in {q.key for q in a2.problems}:
                    continue
                new_jars = {act.new_jar.sha1 for act in acts if act.new_jar is not None}
                new_errs = [q for q in a2.errors if q.key not in before_keys]
                foreign = [q for q in new_errs if not (q.owner_jar is not None and q.owner_jar.sha1 in new_jars)]
                if not foreign:
                    accepted = (acts, new_state, sig)
                    break
                # Änderungen, die eine andere, bisher funktionierende Mod kaputtmachen, werden nie übernommen.
            if accepted is None:
                failed.add(p.key)
                self.log("  → keine automatische Lösung gefunden")
                continue
            acts, state, sig = accepted
            visited.add(sig)
            for act in acts:
                if act.modid:
                    changes[act.modid] += 1
                self.log("  → " + act.describe())
            actions.extend(acts)

        actions = self._collapse(actions)
        after = analyze(self.inst, state)
        manual.extend(self._manual_hints(after))
        if self.download_budget_hit:
            manual.append(f"Download-Limit ({self.max_downloads} Jars) erreicht – mit --max-downloads erhöhen und erneut versuchen.")
        return Plan(self.inst, actions, before, after, manual)

    def _version_with_class(self, cur: JarInfo, modid: str, cls: str):
        import zipfile
        entry = cls.replace(".", "/") + ".class"
        from datetime import datetime
        cur_v = self.version_of_sha1.get(cur.sha1) or {}

        def ts(d: str) -> float:
            try:
                return datetime.fromisoformat(d.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return 0.0
        ref = ts(cur_v.get("date_published", "")) if cur_v else 0.0
        for pid in self._projects_for_jar(cur) or self._projects_for_modid(modid, analyze(self.inst, [cur]), []):
            cands = self._candidates(pid)
            if ref:  # zeitlich nächste Versionen zuerst – die Klasse kam/ging meist in einer Nachbarversion
                cands = sorted(cands, key=lambda c: abs(ts(c.date) - ref))
            for c in cands[: SCAN_PER_PROJECT * 3]:
                if c.sha1 == cur.sha1:
                    continue
                jar = self._fetch(c)
                if jar is None:
                    return None
                m = self._root_mod(jar, modid)
                if m is None:
                    break
                try:
                    with zipfile.ZipFile(jar.path) as z:
                        has = entry in z.NameToInfo
                except (OSError, zipfile.BadZipFile):
                    has = False
                if has and self._basic_ok(jar):
                    return c, jar, m
        return None

    def crash_actions(self, info, jars: list[JarInfo]) -> tuple[list[Action], list[str]]:
        """Maßnahmen gegen einen Laufzeit-Absturz: letzte funktionierende Version, neuere Release, sonst deaktivieren."""
        from .metadata import read_jar
        from .versions import MavenVersion, FabricVersion
        acts: list[Action] = []
        notes: list[str] = []
        a = analyze(self.inst, jars)
        if not self.project_of_sha1:
            try:
                for sha1, v in self.src.versions_by_sha1([j.sha1 for j in jars]).items():
                    self.project_of_sha1[sha1] = v["project_id"]
                    self.version_of_sha1[sha1] = v
            except SourceError as e:
                notes.append(f"Modrinth nicht erreichbar: {e}")
        newer = (lambda x, y: FabricVersion(x) > FabricVersion(y)) if self.inst.version_kind == "fabric" \
            else (lambda x, y: MavenVersion(x) > MavenVersion(y))
        for s in info.suspects:
            cur = next((j for j in jars if s.jar is not None and j.path == s.jar), None)
            if cur is None:
                notes.append(f"{s.modid}: kein eigenes Jar im mods-Ordner (eingebettet oder Teil des Loaders) – "
                             f"bitte die Mod aktualisieren, die es mitbringt.")
                continue
            why = f"Absturz beim letzten Start, verdächtig: {s.modid} {s.version or ''} ({s.reason})"
            # 0. fehlende Klasse: Version suchen, die sie wirklich enthält
            if s.missing_class:
                hit = self._version_with_class(cur, s.modid, s.missing_class)
                if hit:
                    c, jar, m = hit
                    acts.append(Action("replace", why + f"; {m.version} enthält {s.missing_class}", old=cur, new=c,
                                       new_jar=jar, old_version=s.version, new_version=m.version, modid=s.modid))
                    break  # Hauptursache behoben – die aufrufende Mod bleibt unangetastet
                notes.append(f"Keine Version von {s.modid} für MC {self.inst.mc_version} auf Modrinth enthält "
                             f"{s.missing_class} (geprüft: bis zu {SCAN_PER_PROJECT * 3} Versionen).")
                continue  # Besitzer der Klasse nicht blind ändern; die aufrufende Mod wird als Nächstes behandelt
            # 1. Version vom letzten funktionierenden Start
            if s.last_good_jar is not None and s.last_good_version and s.last_good_version != s.version:
                gj = read_jar(s.last_good_jar)
                cand = Candidate("atlauncher-cache", "", s.modid, "", s.last_good_version, "release", "",
                                 gj.filename, str(s.last_good_jar), gj.sha1, gj.sha512, gj.size)
                cand._jar = gj
                acts.append(Action("replace", why + f"; {s.last_good_version} lief beim letzten erfolgreichen Start",
                                   old=cur, new=cand, new_jar=gj, old_version=s.version, new_version=s.last_good_version,
                                   modid=s.modid))
                continue
            # 2. neuere stabile Version auf Modrinth
            found = None
            for pid in self._projects_for_jar(cur):
                for c in self._candidates(pid):
                    if c.version_type != "release" or c.sha1 == cur.sha1:
                        continue
                    jar = self._fetch(c)
                    m = self._root_mod(jar, s.modid) if jar else None
                    if m and s.version and newer(m.version, s.version) and self._basic_ok(jar):
                        found = (c, jar, m)
                    break
            if found:
                c, jar, m = found
                acts.append(Action("replace", why + "; neuere stabile Version verfügbar", old=cur, new=c, new_jar=jar,
                                   old_version=s.version, new_version=m.version, modid=s.modid))
                continue
            # 3. deaktivieren, falls nichts zwingend darauf angewiesen ist
            needed_by = sorted({m.modid for _j, m in a.active for d in m.deps
                                if d.modid == s.modid and d.kind == "required" and m.modid != s.modid})
            if needed_by:
                notes.append(f"{s.modid} kann nicht deaktiviert werden – gebraucht von: {', '.join(needed_by)}. "
                             f"Keine andere Version gefunden; bitte beim Mod-Autor melden.")
            else:
                acts.append(Action("disable", why + "; keine bessere Version gefunden, keine andere Mod braucht sie",
                                   old=cur, modid=s.modid, old_version=s.version))
        return acts, notes

    @staticmethod
    def _collapse(actions: list[Action]) -> list[Action]:
        """Mehrfachänderungen an derselben Datei zusammenfassen (A→B, B→C  ⇒  A→C)."""
        out: list[Action] = []
        for act in actions:
            if act.kind == "replace" and act.old is not None and act.new_jar is not None and act.old.sha1 == act.new_jar.sha1:
                continue
            prev = next((o for o in out if o.new_jar is not None and act.old is o.new_jar), None)
            if prev is None:
                out.append(act)
                continue
            out.remove(prev)
            if act.kind in ("remove", "disable"):
                if prev.kind == "replace":
                    out.append(Action(act.kind, act.reason, old=prev.old, modid=act.modid))
                continue  # add/enable + entfernen = nichts tun
            if prev.kind == "add":
                out.append(Action("add", act.reason, new=act.new, new_jar=act.new_jar, new_version=act.new_version,
                                  modid=act.modid))
            elif prev.kind == "replace":
                out.append(Action("replace", act.reason, old=prev.old, new=act.new, new_jar=act.new_jar,
                                  old_version=prev.old_version, new_version=act.new_version, modid=act.modid))
            elif prev.kind == "enable":
                # Deaktiviertes Jar wurde erst aktiviert und dann ersetzt: es bleibt einfach in disabledmods,
                # stattdessen wird das neue Jar hinzugefügt.
                out.append(Action("add", act.reason, new=act.new, new_jar=act.new_jar, new_version=act.new_version,
                                  modid=act.modid))
            else:
                out.append(prev)
                out.append(act)
        return [a for a in out if not (a.kind == "replace" and a.old is not None and a.new_jar is not None
                                       and a.old.sha1 == a.new_jar.sha1)]

    def _manual_hints(self, after: Analysis) -> list[str]:
        hints = []
        cf = self.inst.curseforge_entries()

        def link(jar: JarInfo | None) -> str:
            if jar is None:
                return ""
            e = cf.get(jar.filename) or {}
            url = ((e.get("curseForgeProject") or {}).get("links") or {}).get("websiteUrl")
            return f" – {url}" if url else ""

        loader_needs = [p for p in after.errors if p.kind == LOADER]
        if loader_needs:
            ranges = sorted({p.dep.describe_range() if p.dep else (p.owner.loader_spec or "?") for p in loader_needs})
            hints.append(f"{loader_display(self.inst)}-Version der Instanz ändern (ATLauncher: Instanz → Einstellungen/"
                         f"„Change {loader_display(self.inst)} Version“). Installiert: {self.inst.loader_version}. "
                         f"Gefordert: {'; '.join(ranges)}. Betroffen: "
                         + ", ".join(sorted({p.owner.modid for p in loader_needs if p.owner})))
        for p in after.errors:
            if p.kind == MISSING:
                hints.append(f"„{p.target}“ ({p.dep.describe_range() if p.dep else ''}) für {p.owner.modid} nicht auf Modrinth "
                             f"gefunden – manuell installieren (z. B. CurseForge){link(p.owner_jar)}")
            elif p.kind == VERSION:
                hints.append(f"Keine passende Kombination für {p.owner.modid} ↔ {p.target} auf Modrinth gefunden. "
                             f"{p.target} {p.dep.describe_range()} manuell besorgen{link(p.found.jar if p.found else None)} "
                             f"oder {p.owner.modid} aktualisieren{link(p.owner_jar)}.")
            elif p.kind == MINECRAFT:
                hints.append(f"{p.owner_jar.filename}: keine Version für Minecraft {self.inst.mc_version} auf Modrinth – "
                             f"manuell ersetzen oder deaktivieren{link(p.owner_jar)}")
            elif p.kind in (INCOMPATIBLE, DUPLICATE):
                hints.append(f"{p.message} – bitte selbst entscheiden, welche Mod bleiben soll.")
        return hints
