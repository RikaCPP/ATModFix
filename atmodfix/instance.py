"""ATLauncher-Installationen und Instanzen finden und lesen."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .metadata import JarInfo, read_jar

FLATPAK_DIR = Path.home() / ".var/app/com.atlauncher.ATLauncher/data"
OTHER_CANDIDATES = [Path.home() / ".local/share/atlauncher", Path.home() / ".local/share/ATLauncher",
                    Path.home() / "ATLauncher", Path.home() / ".atlauncher"]


@dataclass
class LauncherDir:
    path: Path
    running: bool
    how: str

    @property
    def instances_dir(self) -> Path:
        return self.path / "instances"


def _proc_cmdlines():
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            continue
        if raw:
            yield int(pid), [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]


def running_launcher_dirs() -> list[Path]:
    """Arbeitsverzeichnisse laufender ATLauncher-Prozesse (aus --working-dir bzw. cwd)."""
    found = []
    for pid, args in _proc_cmdlines():
        if not any(a.endswith("ATLauncher.jar") for a in args):
            continue
        wd = None
        for i, a in enumerate(args):
            if a.startswith("--working-dir="):
                wd = a.split("=", 1)[1]
            elif a == "--working-dir" and i + 1 < len(args):
                wd = args[i + 1]
        try:
            cwd = Path(os.readlink(f"/proc/{pid}/cwd"))
        except OSError:
            cwd = Path.home()
        if wd is None:
            jar = next(a for a in args if a.endswith("ATLauncher.jar"))
            p = Path(jar).parent if Path(jar).is_absolute() else (cwd / jar).parent
            # Flatpak-Jar liegt in /app/bin; Daten liegen dann im Flatpak-Datenordner
            if str(p).startswith("/app/"):
                p = FLATPAK_DIR
        else:
            p = Path(wd) if Path(wd).is_absolute() else cwd / wd
        p = p.resolve()
        if (p / "instances").is_dir() and p not in found:
            found.append(p)
    return found


def find_launcher_dirs() -> list[LauncherDir]:
    result: list[LauncherDir] = []
    for p in running_launcher_dirs():
        result.append(LauncherDir(p, True, "läuft gerade"))
    for p, how in [(FLATPAK_DIR, "Flatpak")] + [(c, "lokal") for c in OTHER_CANDIDATES]:
        if (p / "instances").is_dir() and all(r.path != p.resolve() for r in result):
            result.append(LauncherDir(p.resolve(), False, how))
    return result


def choose_launcher_dir(explicit: str | None = None) -> LauncherDir:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if not (p / "instances").is_dir():
            raise SystemExit(f"Kein ATLauncher-Ordner (instances/ fehlt): {p}")
        return LauncherDir(p, p in running_launcher_dirs(), "per --atl-dir")
    dirs = find_launcher_dirs()
    if not dirs:
        raise SystemExit("Keine ATLauncher-Installation gefunden. Ordner mit --atl-dir angeben.")
    running = [d for d in dirs if d.running]
    if len(running) > 1:
        raise SystemExit("Mehrere ATLauncher laufen gleichzeitig. Bitte mit --atl-dir wählen:\n  "
                         + "\n  ".join(str(d.path) for d in running))
    if running:
        return running[0]
    # Nichts läuft: Flatpak bevorzugen, sonst erste mit Instanzen
    with_instances = [d for d in dirs if any(d.instances_dir.glob("*/instance.json"))]
    return (with_instances or dirs)[0]


@dataclass
class Instance:
    root: Path
    name: str
    mc_version: str
    loader: str            # forge | neoforge | fabric | quilt | vanilla
    loader_version: str
    java_version: int | None
    fml_version: str | None = None   # NeoForge: FancyModLoader-Version (für loaderVersion-Prüfung)
    raw: dict = field(default_factory=dict, repr=False)
    libraries_dir: Path | None = None

    @property
    def libs(self) -> Path:
        return self.libraries_dir or (self.root.parent.parent / "libraries")

    def loader_jar(self) -> Path | None:
        """Jar des Fabric-/Quilt-Loaders aus der ATLauncher-Bibliothek (bringt eigene Mods mit, z. B. mixinextras)."""
        v = self.loader_version
        cands = {"fabric": [f"net/fabricmc/fabric-loader/{v}/fabric-loader-{v}.jar"],
                 "quilt": [f"org/quiltmc/quilt-loader/{v}/quilt-loader-{v}.jar"]}.get(self.loader, [])
        for base in (self.libs, FLATPAK_DIR / "libraries"):
            for c in cands:
                if (base / c).is_file():
                    return base / c
        return None

    @property
    def mods_dir(self) -> Path:
        return self.root / "mods"

    @property
    def disabled_dir(self) -> Path:
        return self.root / "disabledmods"

    @property
    def version_kind(self) -> str:
        return "fabric" if self.loader in ("fabric", "quilt") else "maven"

    def modrinth_loaders(self) -> list[str]:
        if self.loader == "neoforge" and self.mc_version == "1.20.1":
            return ["neoforge", "forge"]
        if self.loader == "quilt":
            return ["quilt", "fabric"]
        return [self.loader]

    def platforms(self) -> list[str]:
        """Metadaten-Formate, die dieser Loader liest – in Prioritätsreihenfolge."""
        if self.loader == "forge":
            return ["forge"]
        if self.loader == "neoforge":
            return ["neoforge", "forge"]
        if self.loader == "quilt":
            return ["quilt", "fabric"]
        if self.loader == "fabric":
            return ["fabric"]
        return []

    def enabled_jars(self) -> list[Path]:
        if not self.mods_dir.is_dir():
            return []
        return sorted(p for p in self.mods_dir.iterdir() if p.is_file() and p.suffix.lower() == ".jar")

    def disabled_jars(self) -> list[Path]:
        if not self.disabled_dir.is_dir():
            return []
        return sorted(p for p in self.disabled_dir.iterdir() if p.is_file() and p.suffix.lower() == ".jar")

    def other_mod_files(self) -> list[Path]:
        """Dateien im mods-Ordner, die keine .jar sind (Forge lädt die nicht)."""
        if not self.mods_dir.is_dir():
            return []
        return sorted(p for p in self.mods_dir.iterdir() if p.is_file() and p.suffix.lower() != ".jar")

    def read_jars(self, disabled: bool = False) -> list[JarInfo]:
        return [read_jar(p) for p in (self.disabled_jars() if disabled else self.enabled_jars())]

    def curseforge_entries(self) -> dict[str, dict]:
        """Dateiname -> ATLauncher-Eintrag (mit CurseForge-/Modrinth-Infos), nur zur Anzeige."""
        out = {}
        for m in (self.raw.get("launcher") or {}).get("mods", []) or []:
            if isinstance(m, dict) and m.get("file"):
                out[m["file"]] = m
        return out


def load_instance(root: Path) -> Instance:
    data = json.loads((root / "instance.json").read_text(encoding="utf-8"))
    launcher = data.get("launcher") or {}
    lv = launcher.get("loaderVersion") or {}
    loader = str(lv.get("type") or "vanilla").lower()
    if loader == "legacyfabric":
        loader = "fabric"
    mc = str(data.get("id") or "")
    loader_version = str(lv.get("version") or "")
    java = (data.get("javaVersion") or {}).get("majorVersion")
    fml = None
    for lib in data.get("libraries", []) or []:
        name = str(lib.get("name", "")) if isinstance(lib, dict) else ""
        m = re.match(r"net\.neoforged\.fancymodloader:loader:([^:]+)", name)
        if m:
            fml = m.group(1)
    return Instance(root=root, name=str(launcher.get("name") or root.name), mc_version=mc, loader=loader,
                    loader_version=loader_version, java_version=int(java) if java else None, fml_version=fml, raw=data)


def list_instances(ld: LauncherDir) -> list[Instance]:
    out = []
    for p in sorted(ld.instances_dir.iterdir()):
        if (p / "instance.json").is_file():
            try:
                out.append(load_instance(p))
            except (OSError, ValueError):
                continue
    return out


def find_instance(ld: LauncherDir, name: str) -> Instance:
    insts = list_instances(ld)
    for i in insts:
        if name in (i.root.name, i.name):
            return i
    low = name.lower()
    matches = [i for i in insts if low in i.root.name.lower() or low in i.name.lower()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise SystemExit(f"Instanz '{name}' nicht gefunden. Vorhanden: " + ", ".join(i.root.name for i in insts))
    raise SystemExit(f"'{name}' ist mehrdeutig: " + ", ".join(i.root.name for i in matches))


def minecraft_running_in(inst: Instance) -> list[int]:
    """PIDs von Minecraft-Prozessen, die diese Instanz benutzen."""
    root = str(inst.root.resolve())
    pids = []
    for pid, args in _proc_cmdlines():
        if not os.path.basename(args[0]).startswith("java"):
            continue  # nur JVMs zählen – Shells/greps mit dem Pfad in der Befehlszeile sind kein Minecraft
        joined = " ".join(args)
        if root in joined and ("net.minecraft" in joined or "cpw.mods" in joined or "fabricmc" in joined
                               or "--gameDir" in joined or "bootstraplauncher" in joined.lower()):
            pids.append(pid)
    return pids
