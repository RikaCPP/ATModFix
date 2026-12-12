"""Letzten Start auswerten: Absturzursache, verdächtige Mods, letzter funktionierender Stand."""
from __future__ import annotations

import gzip
import os
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .instance import FLATPAK_DIR, Instance
from .metadata import JarInfo, read_jar

_FOUND = re.compile(r"Found mod file (.+?) of type (\w+) with provider \{mods folder locator at (.+?)\}")
_DEP = re.compile(r"Mod ID: '([^']+)', Requested by: '([^']+)', Expected range: '([^']*)', Actual version: '([^']*)'")
_FORGE = re.compile(r"--fml\.forgeVersion, ([^,\s\]]+)")
_PASSED = re.compile(r"Forge mod loading, version|modloading-worker-\d+/|Loading \d+ mods:|Sound engine started|Created: \d+x\d+x\d+ minecraft:textures/atlas")
_FRAME = re.compile(r"\bat (?:[A-Z][A-Z -]*/)?([a-z0-9_.\-]+)@([^/\s]+)/")
_CAUSED = re.compile(r"Caused by: ([\w.$]+(?:Error|Exception|Throwable))(?::\s*(.*))?")
_NOSUCH = re.compile(r"java\.lang\.(NoSuchMethodError|NoSuchFieldError|NoClassDefFoundError|ClassNotFoundException|"
                     r"AbstractMethodError|IncompatibleClassChangeError):\s*'?([^'\n]*)'?")
_MIXIN_MOD = re.compile(r"(?:Mixin apply for mod|from mod) ([a-z0-9_\-]+)")
_LIFECYCLE_MOD = re.compile(r"Failed to register automatic subscribers\. ModID: ([a-z0-9_\-]+)"
                            r"|Caught exception from .*?\(([a-z0-9_\-]+)\)"
                            r"|Exception caught during firing event.*?mod ([a-z0-9_\-]+)")
_MISSING_CLASS = re.compile(r"(?:ClassNotFoundException|NoClassDefFoundError):\s*'?([\w.$/]+)")
_FIELD_OWNER = re.compile(r"Class ([\w.$/]+) does not have member field")
_ABSTRACT_OWNER = re.compile(r"of (?:interface|abstract class|class) ([\w.$/]+)")
_ICCE_OWNER = re.compile(r"(?:Found|Expected) (?:interface|class) ([\w.$/]+)")


def owner_class(kind: str, what: str) -> str | None:
    """Klasse, der die fehlende Methode/das fehlende Feld gehört, aus der JVM-Meldung."""
    what = what.strip().strip("'")
    if kind == "NoSuchFieldError":
        m = _FIELD_OWNER.search(what)
        if m:
            return m.group(1).replace("/", ".")
    if kind in ("AbstractMethodError",):
        m = _ABSTRACT_OWNER.search(what)
        return m.group(1).replace("/", ".") if m else None
    if kind == "IncompatibleClassChangeError":
        m = _ICCE_OWNER.search(what)
        return m.group(1).replace("/", ".") if m else None
    sig = what.split("(")[0].strip()
    parts = sig.split()
    if not parts:
        return None
    token = parts[-1].replace("/", ".")
    if kind in ("NoSuchMethodError", "NoSuchFieldError"):
        return token.rsplit(".", 1)[0] if "." in token else None
    return token  # NoClassDefFoundError / ClassNotFoundException
_SUSPECTED = re.compile(r"Suspected Mods?: (.+)")
_MOD_SECTION = re.compile(r"-- MOD (\S+) --\s*\n\s*Details:\s*\n(.*?)(?=\n-- |\nStacktrace:|\Z)", re.S)

_IGNORED_MODULES = {"minecraft", "forge", "fmlloader", "fmlcore", "javafmllanguage", "lowcodelanguage", "mclanguage",
                    "modlauncher", "bootstraplauncher", "securejarhandler", "java.base", "mixin", "eventbus",
                    "coremods", "cpw.mods.modlauncher", "cpw.mods.securejarhandler", "net.minecraftforge.eventbus",
                    "jdk.internal", "neoforge", "loader", "fml_loader", "fancymodloader", "accesstransformers",
                    "jarjar", "unionfs", "datafixerupper", "authlib", "brigadier", "kotlin", "kotlinx"}


def log_start_time(p: Path, text: str) -> float:
    """Startzeit eines Logs: Uhrzeit der ersten Zeile + Datum der Datei (Mitternacht berücksichtigt)."""
    import datetime as dt
    mtime = p.stat().st_mtime
    m = re.search(r"^\[(\d{2}):(\d{2}):(\d{2})\]", text, re.M)
    if not m:
        return mtime
    end = dt.datetime.fromtimestamp(mtime)
    start = end.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=int(m.group(3)), microsecond=0)
    if start > end + dt.timedelta(seconds=1):
        start -= dt.timedelta(days=1)
    return start.timestamp()


def read_log(p: Path) -> str:
    if p.suffix == ".gz":
        with gzip.open(p, "rt", encoding="utf-8", errors="replace") as f:
            return f.read()
    return p.read_text(encoding="utf-8", errors="replace")


@dataclass
class LaunchLog:
    path: Path
    mtime: float
    forge: str | None
    files: list[str]
    dep_errors: list[tuple[str, str, str, str]]    # (requester, modid, range, actual)
    outcome: str                                     # ok | dependency | runtime | graphics | unknown

    @classmethod
    def parse(cls, p: Path) -> "LaunchLog":
        text = read_log(p)
        return cls.from_text(p, text)

    @classmethod
    def from_text(cls, p: Path, text: str) -> "LaunchLog":
        forge = _FORGE.search(text)
        files = [m.group(1) for m in _FOUND.finditer(text)]
        deps = [(m.group(2), m.group(1), m.group(3), m.group(4)) for m in _DEP.finditer(text)]
        if "Missing or unsupported mandatory dependencies" in text or "Unsupported installed optional dependencies" in text:
            outcome = "dependency"
        elif "early-display-errors" in text or "Failed to initialize graphics window" in text:
            outcome = "graphics"
        elif ("uncaughtException" in text or "Minecraft Crash Report" in text or "Reported exception" in text
              or "---- Minecraft Crash Report ----" in text or "Exception in thread \"main\"" in text):
            outcome = "runtime"
        elif _PASSED.search(text):
            outcome = "ok"
        else:
            outcome = "unknown"
        return cls(p, p.stat().st_mtime, forge.group(1) if forge else None, files, deps, outcome)


@dataclass
class Suspect:
    modid: str
    version: str | None
    reason: str
    missing_class: str | None = None     # Klasse, die diese Mod liefern müsste (z. B. 'yesman.epicfight.api.X')
    jar: Path | None = None              # aktuelles Jar im mods-Ordner
    last_good_jar: Path | None = None    # Jar vom letzten funktionierenden Start (Cache/disabledmods)
    last_good_version: str | None = None


@dataclass
class CrashInfo:
    inst: Instance
    log: LaunchLog | None
    report: Path | None
    outcome: str
    exception: str | None = None
    detail: list[str] = field(default_factory=list)
    suspects: list[Suspect] = field(default_factory=list)
    last_good: LaunchLog | None = None
    changed_since_good: list[tuple[str, str | None, str | None]] = field(default_factory=list)  # (modid, alt, neu)
    mods_changed_after: bool = False
    gpu_hint: str | None = None

    @property
    def relevant(self) -> bool:
        return self.outcome in ("dependency", "runtime", "graphics")

    def print_summary(self, c, wrap, verbose: bool = False):
        import time
        when = time.strftime("%d.%m.%Y %H:%M", time.localtime(self.log.mtime)) if self.log else "?"
        titles = {
            "ok": c("32;1", f"Letzter Start ({when}) lief ohne Absturz."),
            "dependency": c("31;1", f"Letzter Start ({when}) scheiterte an Mod-Abhängigkeiten."),
            "runtime": c("31;1", f"Letzter Start ({when}) ist abgestürzt."),
            "graphics": c("33;1", f"Letzter Start ({when}) scheiterte beim Öffnen des Grafikfensters (kein Mod-Problem)."),
            "unknown": f"Letzter Start ({when}): Ergebnis aus dem Log nicht erkennbar.",
        }
        print(titles.get(self.outcome, self.outcome))
        if self.mods_changed_after and self.outcome != "ok":
            print("  " + wrap("Seit diesem Start wurde der mods-Ordner verändert – der Fehler kann schon behoben sein.", "  "))
        if self.outcome == "dependency" and self.log:
            for req, mid, rng, act in self.log.dep_errors[:10]:
                print(f"  • {req} braucht {mid} {rng}, war: {act}")
        if self.exception:
            print("  Ursache: " + wrap(self.exception, "           "))
        for d in self.detail[: (10 if verbose else 3)]:
            print("  " + wrap(d, "    "))
        if self.gpu_hint:
            print("  " + wrap(self.gpu_hint, "  "))
        for s in self.suspects:
            line = f"  Verdächtig: {s.modid} {s.version or ''} – {s.reason}"
            print(c("1", line))
            if s.last_good_version and s.last_good_version != s.version:
                print(f"    Beim letzten funktionierenden Start war {s.modid} {s.last_good_version} installiert.")
        if self.last_good and (verbose or self.outcome == "runtime"):
            import time as _t
            print(f"  Letzter erfolgreicher Start: {_t.strftime('%d.%m.%Y %H:%M', _t.localtime(self.last_good.mtime))}"
                  f" ({self.last_good.path.name})")
            if self.changed_since_good:
                shown = self.changed_since_good if verbose else self.changed_since_good[:12]
                print(f"  Seitdem geändert ({len(self.changed_since_good)}):")
                for mid, old, new in shown:
                    if old and new:
                        print(f"    {mid}: {old} → {new}")
                    elif new:
                        print(f"    {mid}: neu ({new})")
                    else:
                        print(f"    {mid}: entfernt (war {old})")
                if len(shown) < len(self.changed_since_good):
                    print(f"    … (alle mit: atmodfix absturz {self.inst.root.name})")
        if self.suspects and self.outcome == "runtime":
            print(f"  Vorschlag: atmodfix reparieren {self.inst.root.name} --absturz")
        elif self.outcome == "dependency":
            print(f"  Vorschlag: atmodfix reparieren {self.inst.root.name}")


def _jar_lookup(inst: Instance, fname: str) -> Path | None:
    for p in (inst.mods_dir / fname, inst.disabled_dir / fname, inst.root.parent.parent / "downloads" / fname,
              FLATPAK_DIR / "downloads" / fname):
        if p.is_file():
            return p
    return None


_jar_cache: dict[Path, JarInfo] = {}


def _read(p: Path) -> JarInfo | None:
    if p not in _jar_cache:
        try:
            _jar_cache[p] = read_jar(p)
        except OSError:
            return None
    return _jar_cache[p]


def _first_mod(j: JarInfo, platforms) -> tuple[str, str] | None:
    for pl in platforms:
        ms = j.mods_for(pl) or j.nested_for(pl)
        if ms:
            return ms[0].modid, ms[0].version
    return None


def _class_owner(inst: Instance, jars: list[JarInfo], cls: str) -> JarInfo | None:
    """Welches Jar enthält die Klasse (z. B. 'net.foo.Bar')?"""
    entry = cls.replace(".", "/").split("$")[0] + ".class"
    for j in jars:
        try:
            with zipfile.ZipFile(j.path) as z:
                if entry in z.NameToInfo:
                    return j
        except (OSError, zipfile.BadZipFile):
            continue
    return None


def _package_owner(jars: list[JarInfo], cls: str) -> JarInfo | None:
    """Jar, das die meisten Klassen im Paket der fehlenden Klasse enthält (Klasse selbst fehlt ja)."""
    parts = cls.replace(".", "/").split("/")[:-1]
    for depth in range(len(parts), 2, -1):
        prefix = "/".join(parts[:depth]) + "/"
        best, best_n = None, 0
        for j in jars:
            try:
                with zipfile.ZipFile(j.path) as z:
                    n = sum(1 for x in z.namelist() if x.startswith(prefix) and x.endswith(".class"))
            except (OSError, zipfile.BadZipFile):
                continue
            if n > best_n:
                best, best_n = j, n
        if best is not None:
            return best
    return None


def _gpu_hint() -> str | None:
    try:
        ver = Path("/proc/driver/nvidia/version").read_text().split("Module")[1].split()[2]
    except (OSError, IndexError):
        return None
    ext = f"org.freedesktop.Platform.GL.nvidia-{ver.replace('.', '-')}"
    roots = [Path.home() / ".local/share/flatpak", Path("/var/lib/flatpak")]
    have = any((r / "runtime" / ext).exists() for r in roots)
    if have:
        return (f"NVIDIA-Treiber {ver} und die passende Flatpak-Erweiterung sind jetzt installiert – "
                f"vermutlich passte damals die Erweiterung nicht zum Treiber. Einfach erneut starten.")
    return (f"Die Flatpak-Erweiterung {ext} fehlt (NVIDIA-Treiber {ver}). "
            f"Abhilfe: im Terminal „flatpak update“ ausführen, danach ATLauncher neu starten.")


def last_crash(inst: Instance) -> CrashInfo | None:
    from .analyze import effective_platforms
    logs_dir = inst.root / "logs"
    latest = logs_dir / "latest.log"
    reports = sorted((inst.root / "crash-reports").glob("crash-*.txt"), key=lambda p: p.stat().st_mtime) \
        if (inst.root / "crash-reports").is_dir() else []
    if not latest.is_file() and not reports:
        return None
    latest_text = read_log(latest) if latest.is_file() else ""
    log = LaunchLog.from_text(latest, latest_text) if latest.is_file() else None
    report = reports[-1] if reports else None
    # Crash-Report gehört zum letzten Start, wenn er nach dessen Beginn geschrieben wurde
    report_text = ""
    started = log_start_time(latest, latest_text) if log else 0.0
    if report is not None and (log is None or report.stat().st_mtime >= started - 1):
        report_text = report.read_text(encoding="utf-8", errors="replace")
    else:
        report = None
    outcome = log.outcome if log else "runtime"
    if report_text and outcome in ("ok", "unknown"):
        outcome = "runtime" if "Mod loading error" not in report_text else "dependency"
    info = CrashInfo(inst, log, report, outcome)
    if outcome == "graphics":
        info.gpu_hint = _gpu_hint()

    text = latest_text + "\n" + report_text
    platforms = effective_platforms(inst)
    current = inst.read_jars()
    by_modid: dict[str, JarInfo] = {}
    for j in current:
        for pl in platforms:
            for m in j.mods_for(pl):
                by_modid.setdefault(m.modid, j)

    from .analyze import analyze as _analyze
    known = {k for k, p in _analyze(inst, current).providers.items() if not p.builtin}

    def add_suspect(modid: str, reason: str):
        modid = modid.strip()
        if not modid or modid in _IGNORED_MODULES or any(s.modid == modid for s in info.suspects):
            return
        if modid not in known:   # nur echte, installierte Mods (keine Log-Wörter wie "plugin")
            return
        j = by_modid.get(modid)
        ver = None
        if j is not None:
            fm = next((m for pl in platforms for m in j.mods_for(pl) if m.modid == modid), None)
            ver = fm.version if fm else None
        info.suspects.append(Suspect(modid, ver, reason, jar=j.path if j else None))

    lifecycle = "broken mod state" in text or "Failed to complete lifecycle event" in text
    if lifecycle and outcome in ("ok", "unknown"):
        outcome = info.outcome = "runtime"
    if lifecycle:
        info.detail.append("Forge konnte nicht alle Mods laden und lief im „broken mod state“ weiter. Fehlender Ton, "
                           "fehlende Registry-Einträge und spätere Abstürze sind dann Folgefehler.")
        for m in _LIFECYCLE_MOD.finditer(text):
            mod = next(g for g in m.groups() if g)
            window = text[m.end(): m.end() + 4000]
            mc = _MISSING_CLASS.search(window)
            if mc:
                cls = mc.group(1).replace("/", ".")
                info.exception = f"{mod} konnte nicht geladen werden: Klasse {cls} fehlt"
                owner = _class_owner(inst, current, cls) or _package_owner(current, cls)
                om = _first_mod(owner, platforms) if owner else None
                if om and om[0] != mod:
                    add_suspect(om[0], f"{mod} braucht die Klasse {cls}, die in dieser Version von {om[0]} fehlt")
                    for s in info.suspects:
                        if s.modid == om[0]:
                            s.missing_class = cls
                add_suspect(mod, f"konnte beim Start nicht geladen werden (fehlende Klasse {cls})")
            else:
                info.exception = info.exception or f"{mod} konnte beim Start nicht geladen werden"
                add_suspect(mod, "konnte beim Start nicht geladen werden")
            break
    if outcome == "runtime" and not info.suspects:
        causes = list(_CAUSED.finditer(text))
        if causes:
            last = causes[-1]
            info.exception = f"{last.group(1)}: {(last.group(2) or '').strip()}"[:400]
            # Frames des tiefsten "Caused by"-Blocks
            block = text[last.end(): last.end() + 6000].split("Caused by:")[0]
            for fm in _FRAME.finditer(block):
                mod = fm.group(1)
                if mod not in _IGNORED_MODULES and not mod.startswith(("java.", "jdk.", "cpw.", "net.minecraftforge")):
                    add_suspect(mod, "steht im Stacktrace der Absturzursache")
                    break
    if outcome == "runtime":
        for m in _MOD_SECTION.finditer(report_text):
            details = m.group(2)
            fm = re.search(r"Failure message: (.+)", details)
            if fm:
                info.detail.append(f"{m.group(1)}: {fm.group(1).strip()}")
                add_suspect(m.group(1), "Forge meldet: " + fm.group(1).strip()[:160])
        for m in _NOSUCH.finditer(text):
            kind, what = m.group(1), m.group(2)
            cls = owner_class(kind, what)
            owner = _class_owner(inst, current, cls) if cls else None
            if owner is not None:
                om = _first_mod(owner, platforms)
                if om:
                    add_suspect(om[0], f"{kind}: {what.strip()[:120]} – eine andere Mod erwartet eine andere Version hiervon")
                    break
        for line in text.splitlines():
            if "ixin" in line:
                for m in _MIXIN_MOD.finditer(line):
                    add_suspect(m.group(1), "Mixin-Fehler")
        sm = _SUSPECTED.search(report_text)
        if sm and sm.group(1).strip() != "NONE":
            for part in re.findall(r"\(([a-z0-9_\-]+)\)", sm.group(1)):
                add_suspect(part, "im Crash-Report als verdächtig genannt")

    # ---- letzter funktionierender Start --------------------------------------------------------
    history = []
    if logs_dir.is_dir():
        for p in sorted(logs_dir.glob("*.log.gz"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                ll = LaunchLog.parse(p)
            except (OSError, EOFError):
                continue
            if ll.outcome == "ok" and ll.files and (log is None or ll.mtime < log.mtime):
                history.append(ll)
                break
    if history:
        good = history[0]
        info.last_good = good
        good_mods: dict[str, tuple[str, Path]] = {}
        for fn in good.files:
            p = _jar_lookup(inst, fn)
            if p is None:
                continue
            j = _read(p)
            fm = _first_mod(j, platforms) if j else None
            if fm:
                good_mods.setdefault(fm[0], (fm[1], p))
        cur_mods = {}
        for j in current:
            fm = _first_mod(j, platforms)
            if fm:
                cur_mods.setdefault(fm[0], fm[1])
        for mid in sorted(set(good_mods) | set(cur_mods)):
            old = good_mods.get(mid, (None, None))[0]
            new = cur_mods.get(mid)
            if old != new:
                info.changed_since_good.append((mid, old, new))
        for s in info.suspects:
            if s.modid in good_mods:
                s.last_good_version, s.last_good_jar = good_mods[s.modid]

    if log is not None:
        newest = max((p.stat().st_mtime for p in inst.enabled_jars()), default=0)
        try:
            newest = max(newest, inst.mods_dir.stat().st_mtime)
        except OSError:
            pass
        info.mods_changed_after = newest > log.mtime + 1
    return info
