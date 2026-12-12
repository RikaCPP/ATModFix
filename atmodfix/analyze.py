"""Prüft einen Mod-Satz so, wie der Loader es beim Start tun würde."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .instance import Instance
from .metadata import Dependency, JarInfo, ModInfo
from .versions import FabricVersion, MavenRange, MavenVersion

# Problemarten
MISSING = "MISSING"            # Pflicht-Abhängigkeit fehlt
VERSION = "VERSION"            # Abhängigkeit in falscher Version
MINECRAFT = "MINECRAFT"        # Mod passt nicht zur Minecraft-Version
LOADER = "LOADER"              # Mod passt nicht zur Loader-Version (Forge/NeoForge/Fabric Loader)
INCOMPATIBLE = "INCOMPATIBLE"  # Mod erklärt sich als inkompatibel mit einer anderen
DUPLICATE = "DUPLICATE"        # dieselbe Mod mehrfach
WRONG_LOADER = "WRONG_LOADER"  # Jar ist für einen anderen Loader
BAD_METADATA = "BAD_METADATA"
NO_METADATA = "NO_METADATA"
NOT_JAR = "NOT_JAR"
BAD_BUILD = "BAD_BUILD"        # Jar nicht für die Loader-Laufzeit umbenannt (fehlerhafter Upload)
RECOMMENDS = "RECOMMENDS"

ERROR, WARNING, INFO = "error", "warning", "info"

_LOADER_IDS = {"forge", "neoforge", "fabricloader", "quilt_loader", "fabric-loader"}


@dataclass
class Provider:
    modid: str
    version: str
    jar: JarInfo | None          # None = eingebaut (minecraft, forge, ...)
    mod: ModInfo | None
    nested: bool = False

    @property
    def builtin(self) -> bool:
        return self.jar is None

    def where(self) -> str:
        if self.jar is None:
            return "eingebaut"
        return f"{self.jar.filename}" + (f" (eingebettet: {self.mod.nested_in})" if self.nested and self.mod else "")


@dataclass
class Problem:
    kind: str
    severity: str
    message: str
    owner: ModInfo | None = None
    owner_jar: JarInfo | None = None
    dep: Dependency | None = None
    target: str | None = None
    found: Provider | None = None
    too_old: bool | None = None          # VERSION: True = Abhängigkeit zu alt, False = zu neu
    extra_jars: list[JarInfo] = field(default_factory=list)

    @property
    def key(self) -> tuple:
        return (self.kind, self.owner.modid if self.owner else None,
                self.owner_jar.filename if self.owner_jar else None, self.target)


@dataclass
class Analysis:
    instance: Instance
    problems: list[Problem]
    providers: dict[str, Provider]
    active: list[tuple[JarInfo, ModInfo]]          # geladene Mods (inkl. eingebettete)
    jar_platform: dict[str, str | None]             # Dateiname -> benutztes Metadatenformat

    @property
    def errors(self) -> list[Problem]:
        return [p for p in self.problems if p.severity == ERROR]

    @property
    def warnings(self) -> list[Problem]:
        return [p for p in self.problems if p.severity == WARNING]


def _vkind(inst: Instance) -> str:
    return inst.version_kind


def _ver(inst: Instance, raw: str):
    return FabricVersion(raw) if _vkind(inst) == "fabric" else MavenVersion(raw)


def effective_platforms(inst: Instance) -> list[str]:
    if inst.loader == "neoforge":
        try:
            new = MavenVersion(inst.mc_version).compare(MavenVersion("1.20.5")) >= 0
        except Exception:  # noqa: BLE001
            new = True
        return ["neoforge"] if new else ["forge"]
    return inst.platforms()


_loader_cache: dict = {}


def _loader_bundled(inst: Instance) -> dict[str, str]:
    """Mods, die der Fabric-/Quilt-Loader selbst mitbringt (z. B. mixinextras) – wie Fabric sie bereitstellt."""
    p = inst.loader_jar()
    if p is None:
        return {}
    if p not in _loader_cache:
        from .metadata import read_jar
        out: dict[str, str] = {}
        try:
            j = read_jar(p)
            for plat in ("fabric", "quilt"):
                for m in j.mods_for(plat) + j.nested_for(plat):
                    out.setdefault(m.modid, m.version)
                    for alias in m.provides:
                        out.setdefault(alias, m.version)
        except OSError:
            pass
        _loader_cache[p] = out
    return _loader_cache[p]


def _builtins(inst: Instance) -> dict[str, str]:
    b = {"minecraft": inst.mc_version}
    if inst.loader == "forge":
        b["forge"] = inst.loader_version
    elif inst.loader == "neoforge":
        b["neoforge"] = inst.loader_version
        if inst.mc_version == "1.20.1":
            b["forge"] = inst.loader_version
    elif inst.loader in ("fabric", "quilt"):
        b["fabricloader"] = inst.loader_version
        if inst.loader == "quilt":
            b["quilt_loader"] = inst.loader_version
        if inst.java_version:
            b["java"] = str(inst.java_version)
        for k, v in _loader_bundled(inst).items():
            b.setdefault(k, v)
    return b


def _srg_runtime(inst: Instance) -> bool:
    """Forge 1.17–1.20.4 (und NeoForge 1.20.1) benennen Vanilla zur Laufzeit mit SRG-Namen."""
    try:
        v = MavenVersion(inst.mc_version)
        if v.compare(MavenVersion("1.17")) < 0:
            return False
        if inst.loader == "forge":
            return v.compare(MavenVersion("1.20.4")) <= 0
        return inst.loader == "neoforge" and inst.mc_version == "1.20.1"
    except Exception:  # noqa: BLE001
        return False


def _forge_mandatory_strict(inst: Instance) -> bool:
    """Forge bis 1.20.1 verlangt 'mandatory' in jeder Abhängigkeit und kennt 'type' nicht."""
    if inst.loader != "forge":
        return False
    try:
        return MavenVersion(inst.mc_version).compare(MavenVersion("1.20.1")) <= 0
    except Exception:  # noqa: BLE001
        return False


def loader_display(inst: Instance) -> str:
    return {"forge": "Forge", "neoforge": "NeoForge", "fabric": "Fabric", "quilt": "Quilt"}.get(inst.loader, inst.loader)


def _mod_label(m: ModInfo | None, jar: JarInfo | None) -> str:
    if m is None:
        return jar.filename if jar else "?"
    s = f"„{m.name}“" if m.name and m.name != m.modid else f"„{m.modid}“"
    if jar is not None:
        s += f" ({jar.filename})"
    return s


def satisfied(inst: Instance, dep: Dependency, prov: Provider) -> bool:
    """Prüft wie der Loader, ob prov die Versionsanforderung von dep erfüllt."""
    if dep.range is None:
        return False
    if _vkind(inst) == "maven":
        if prov.version == "0.0NONE":
            return True
        v = MavenVersion(prov.version)
        if dep.range.contains(v):
            return True
        # Forge 1.20.1: VersionSupportMatrix – forge-Abhängigkeiten, die 47.1.79 zulassen, gelten als erfüllt
        if dep.modid == "forge" and inst.mc_version == "1.20.1" and inst.loader == "forge":
            return dep.range.contains(MavenVersion("47.1.79"))
        return False
    return dep.range.contains(FabricVersion(prov.version))


def _too_old(inst: Instance, dep: Dependency, prov: Provider) -> bool | None:
    if dep.range is None:
        return None
    try:
        return bool(dep.range.lower_violated(_ver(inst, prov.version)))
    except Exception:  # noqa: BLE001
        return None


def _with_kind(d: Dependency, kind: str) -> Dependency:
    if d.kind == kind:
        return d
    import dataclasses
    return dataclasses.replace(d, kind=kind)


def analyze(inst: Instance, jars: list[JarInfo], *, other_files: list[Path] | None = None) -> Analysis:
    platforms = effective_platforms(inst)
    problems: list[Problem] = []
    jar_platform: dict[str, str | None] = {}

    # ---- 1. Pro Jar das passende Metadatenformat wählen --------------------------------------
    files: list[tuple[JarInfo, list[ModInfo], bool]] = []   # (jar, mods, nested?)
    connector = False
    for jar in jars:
        plat = next((p for p in platforms if jar.mods_for(p)), None)
        jar_platform[jar.filename] = plat
        if plat is None:
            nplat = next((p for p in platforms if jar.nested_for(p)), None)
            if nplat is not None:
                # Container-Jar (z. B. Kotlin for Forge "-all"): nur eingebettete Mods
                jar_platform[jar.filename] = nplat
                for nm in jar.nested_for(nplat):
                    files.append((jar, [nm], True))
                continue
            others = [p for p in ("forge", "neoforge", "fabric", "quilt") if jar.mods_for(p)]
            if others:
                problems.append(Problem(WRONG_LOADER, WARNING,
                                        f"{jar.filename} ist eine {'/'.join(o.capitalize() for o in others)}-Mod und wird "
                                        f"von {loader_display(inst)} nicht geladen.", owner_jar=jar))
            elif jar.service_jar:
                pass  # Sprach-Provider / Mod-Locator (z. B. Essential, Kotlin for Forge) – legitim
            else:
                problems.append(Problem(NO_METADATA, INFO,
                                        f"{jar.filename} enthält keine Mod-Metadaten (Bibliothek oder Datenpaket?).",
                                        owner_jar=jar))
            continue
        files.append((jar, jar.mods_for(plat), False))
        if plat in ("forge", "neoforge") and _srg_runtime(inst) and jar.srg_refs == 0 and jar.named_refs >= 10:
            problems.append(Problem(BAD_BUILD, ERROR,
                                    f"{jar.filename} ist fehlerhaft gebaut: {jar.named_refs} Aufrufe von Minecraft-Methoden "
                                    f"unter Entwicklernamen statt SRG-Namen – stürzt mit NoSuchMethodError ab "
                                    f"(typisch für einen kaputten Upload; andere Datei derselben Version nehmen).",
                                    owner=jar.mods_for(plat)[0], owner_jar=jar, target=jar.mods_for(plat)[0].modid))
        nested_plats = [plat] if plat in ("fabric", "quilt") else [plat]
        for np in nested_plats:
            for nm in jar.nested_for(np):
                files.append((jar, [nm], True))
        if any(m.modid == "connector" for m in jar.mods_for(plat)):
            connector = True
        for e in jar.errors:
            problems.append(Problem(BAD_METADATA, WARNING, f"{jar.filename}: {e}", owner_jar=jar))

    if connector:
        for p in problems:
            if p.kind == WRONG_LOADER and p.owner_jar and p.owner_jar.mods_for("fabric"):
                p.severity = INFO
                p.message += " (Sinytra Connector ist installiert und lädt sie eventuell trotzdem.)"

    # ---- 2. Doppelte auflösen: pro erster Mod-ID gewinnt die neueste Datei ---------------------
    by_first: dict[str, list[tuple[JarInfo, list[ModInfo], bool]]] = {}
    for f in files:
        by_first.setdefault(f[1][0].modid, []).append(f)
    selected: list[tuple[JarInfo, list[ModInfo], bool]] = []
    for modid, group in by_first.items():
        best = group[0]
        for g in group[1:]:
            if _ver(inst, g[1][0].version) > _ver(inst, best[1][0].version):
                best = g
        selected.append(best)
        roots = [g for g in group if not g[2]]
        if len(roots) > 1:
            losers = [g for g in roots if g is not best]
            sev = ERROR if _vkind(inst) == "fabric" else WARNING
            what = ("Fabric bricht den Start ab." if sev == ERROR else
                    f"{loader_display(inst)} benutzt nur {best[0].filename}" + (" (eingebettet)" if best[2] else "") + ".")
            problems.append(Problem(DUPLICATE, sev,
                                    f"„{modid}“ liegt mehrfach im mods-Ordner: "
                                    + ", ".join(f"{g[0].filename} ({g[1][0].version})" for g in roots) + f". {what}",
                                    owner=best[1][0], owner_jar=best[0], target=modid,
                                    extra_jars=[g[0] for g in losers]))

    providers: dict[str, Provider] = {}
    for k, v in _builtins(inst).items():
        providers[k] = Provider(k, v, None, None)
    active: list[tuple[JarInfo, ModInfo]] = []
    seen_ids: dict[str, JarInfo] = {}
    for jar, mods, nested in selected:
        for m in mods:
            if m.platform in ("fabric", "quilt") and m.environment == "server":
                problems.append(Problem(NO_METADATA, INFO, f"{jar.filename}: reine Server-Mod, wird im Client nicht geladen.",
                                        owner=m, owner_jar=jar))
                continue
            if m.modid in seen_ids and seen_ids[m.modid] is not jar:
                problems.append(Problem(DUPLICATE, ERROR,
                                        f"Mod-ID „{m.modid}“ kommt in {seen_ids[m.modid].filename} und {jar.filename} vor "
                                        f"– {loader_display(inst)} bricht den Start ab.", owner=m, owner_jar=jar, target=m.modid,
                                        extra_jars=[seen_ids[m.modid]]))
                continue
            seen_ids[m.modid] = jar
            providers[m.modid] = Provider(m.modid, m.version, jar, m, nested)
            for alias in m.provides:
                providers.setdefault(alias, Provider(alias, m.version, jar, m, nested))
            active.append((jar, m))

    # ---- 3. Abhängigkeiten prüfen ---------------------------------------------------------------
    for jar, m in active:
        label = _mod_label(m, jar)
        # Forge: loaderVersion der Sprache (javafml/lowcodefml)
        if m.loader_spec and m.mod_loader in ("javafml", "lowcodefml") and inst.loader in ("forge", "neoforge"):
            lv = inst.loader_version if inst.loader == "forge" else inst.fml_version
            if lv:
                try:
                    r = MavenRange(m.loader_spec)
                    major = lv.split(".")[0]
                    if not (r.contains(MavenVersion(lv)) or r.contains(MavenVersion(major))):
                        problems.append(Problem(LOADER, ERROR,
                                                f"{label} braucht den Sprachlader {m.mod_loader} {r.describe()}, "
                                                f"vorhanden ist {lv}.", owner=m, owner_jar=jar, target=inst.loader))
                except Exception:  # noqa: BLE001
                    pass
        strict = _forge_mandatory_strict(inst) and m.platform == "forge"
        for d in m.deps:
            if d.side == "SERVER":
                continue
            if strict:
                if not d.has_mandatory:
                    problems.append(Problem(BAD_METADATA, ERROR,
                                            f"{label}: Abhängigkeit „{d.modid}“ ohne Pflichtfeld 'mandatory' – Forge "
                                            f"{inst.mc_version} bricht beim Laden ab (Mod ist für eine neuere Forge-Version).",
                                            owner=m, owner_jar=jar, dep=d, target=d.modid))
                    continue
                if d.kind in ("required", "optional", "incompatible", "discouraged"):
                    d = _with_kind(d, "required" if d.mandatory else "optional")
            prov = providers.get(d.modid)
            if d.range is None and d.invalid_reason and d.kind in ("required", "optional"):
                problems.append(Problem(BAD_METADATA, ERROR if _vkind(inst) == "maven" else WARNING,
                                        f"{label}: ungültige Versionsangabe für „{d.modid}“: {d.spec!r} ({d.invalid_reason}).",
                                        owner=m, owner_jar=jar, dep=d, target=d.modid))
                continue
            if d.kind in ("required", "optional", "recommends"):
                if prov is None:
                    if d.kind == "required":
                        problems.append(Problem(MISSING, ERROR,
                                                f"{label} braucht „{d.modid}“ ({d.describe_range()}) – nicht installiert.",
                                                owner=m, owner_jar=jar, dep=d, target=d.modid))
                    elif d.kind == "recommends":
                        problems.append(Problem(RECOMMENDS, INFO,
                                                f"{label} empfiehlt „{d.modid}“ ({d.describe_range()}).",
                                                owner=m, owner_jar=jar, dep=d, target=d.modid))
                    continue
                if satisfied(inst, d, prov):
                    continue
                if d.kind == "recommends":
                    problems.append(Problem(RECOMMENDS, INFO,
                                            f"{label} empfiehlt „{d.modid}“ {d.describe_range()}, vorhanden ist {prov.version}.",
                                            owner=m, owner_jar=jar, dep=d, target=d.modid, found=prov))
                    continue
                if d.modid == "minecraft":
                    problems.append(Problem(MINECRAFT, ERROR,
                                            f"{label} ist für Minecraft {d.describe_range()}, die Instanz läuft mit {prov.version}.",
                                            owner=m, owner_jar=jar, dep=d, target=d.modid, found=prov))
                    continue
                if d.modid in _LOADER_IDS and prov.builtin:
                    problems.append(Problem(LOADER, ERROR,
                                            f"{label} braucht {d.modid} {d.describe_range()}, installiert ist {prov.version}.",
                                            owner=m, owner_jar=jar, dep=d, target=d.modid, found=prov))
                    continue
                optional = "" if d.kind == "required" else " (optionale Abhängigkeit, aber in falscher Version installiert)"
                too_old = _too_old(inst, d, prov)
                hint = " – zu alt" if too_old else (" – zu neu" if too_old is False else "")
                problems.append(Problem(VERSION, ERROR,
                                        f"{label} braucht „{d.modid}“ {d.describe_range()}, installiert ist {prov.version} "
                                        f"({prov.where()}){hint}{optional}.",
                                        owner=m, owner_jar=jar, dep=d, target=d.modid, found=prov, too_old=too_old))
            elif d.kind in ("incompatible", "breaks", "discouraged", "conflicts"):
                if prov is None:
                    continue
                if not satisfied(inst, d, prov):
                    continue
                sev = ERROR if d.kind in ("incompatible", "breaks") else WARNING
                problems.append(Problem(INCOMPATIBLE, sev,
                                        f"{label} ist laut eigener Angabe {'inkompatibel' if sev == ERROR else 'problematisch'} mit "
                                        f"„{d.modid}“ {prov.version} ({prov.where()}).",
                                        owner=m, owner_jar=jar, dep=d, target=d.modid, found=prov))

    for f in other_files or []:
        problems.append(Problem(NOT_JAR, INFO, f"{f.name} ist keine .jar-Datei und wird von {loader_display(inst)} ignoriert."))

    # Fehler zuerst, stabile Reihenfolge
    order = {ERROR: 0, WARNING: 1, INFO: 2}
    problems.sort(key=lambda p: (order[p.severity], p.kind, p.message))
    return Analysis(inst, problems, providers, active, jar_platform)
