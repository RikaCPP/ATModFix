"""Liest Mod-Metadaten aus Jar-Dateien (Forge, NeoForge, Fabric, Quilt), inkl. eingebetteter Jars."""
from __future__ import annotations

import hashlib
import io
import json
import re
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .versions import FabricVersionError, InvalidRange, parse_range

FORGE_TOML = "META-INF/mods.toml"
NEOFORGE_TOML = "META-INF/neoforge.mods.toml"
FABRIC_JSON = "fabric.mod.json"
QUILT_JSON = "quilt.mod.json"
JARJAR_META = "META-INF/jarjar/metadata.json"

# Jars ohne Mod-Metadaten, die trotzdem legitim sind (Sprach-Provider, Mod-Locator-Services ...)
_SERVICE_FILES = (
    "META-INF/services/net.minecraftforge.forgespi.locating.IModLocator",
    "META-INF/services/net.minecraftforge.forgespi.language.IModLanguageProvider",
    "META-INF/services/net.minecraftforge.forgespi.locating.IDependencyLocator",
    "META-INF/services/net.neoforged.neoforgespi.locating.IModFileCandidateLocator",
    "META-INF/services/net.neoforged.neoforgespi.language.IModLanguageLoader",
    "META-INF/services/cpw.mods.modlauncher.api.ITransformationService",
    "META-INF/services/net.neoforged.neoforgespi.locating.IDependencyLocator",
)

MAX_NESTING = 4
MAX_NESTED_SIZE = 64 * 1024 * 1024  # eingebettete Jars werden im Speicher gelesen


@dataclass
class Dependency:
    modid: str
    spec: object            # Originalangabe (str oder Liste)
    range: object | None    # MavenRange / FabricRange; None = ungültig -> wird wie "beliebig" behandelt
    kind: str               # required | optional | incompatible | discouraged | recommends | breaks | conflicts | suggests
    side: str = "BOTH"
    invalid_reason: str | None = None
    has_mandatory: bool | None = None   # Forge: war das Feld 'mandatory' vorhanden?
    mandatory: bool | None = None

    def describe_range(self) -> str:
        if self.range is None:
            return f"{self.spec!r} (ungültige Angabe)"
        return self.range.describe()


@dataclass
class ModInfo:
    modid: str
    version: str
    name: str
    platform: str                     # forge | neoforge | fabric | quilt
    deps: list[Dependency] = field(default_factory=list)
    provides: list[str] = field(default_factory=list)
    environment: str = "*"            # Fabric: *, client oder server
    nested_in: str | None = None      # Pfad im Container-Jar, falls eingebettet
    loader_spec: str | None = None    # Forge: loaderVersion-Bereich der modLoader-Sprache
    mod_loader: str | None = None     # Forge: modLoader (javafml, lowcodefml, kotlinforforge ...)


@dataclass
class JarInfo:
    path: Path
    sha1: str
    sha512: str
    size: int
    platforms: dict[str, list[ModInfo]] = field(default_factory=dict)   # platform -> Root-Mods
    nested: dict[str, list[ModInfo]] = field(default_factory=dict)      # platform -> eingebettete Mods
    service_jar: bool = False
    errors: list[str] = field(default_factory=list)
    has_pack_mcmeta: bool = False
    srg_refs: int = 0      # Aufrufe von Vanilla-Methoden unter SRG-Namen (m_12345_)
    named_refs: int = 0    # ... unter Klarnamen (Mojang-Mappings) – in Forge <=1.20.4 zur Laufzeit nicht vorhanden

    @property
    def filename(self) -> str:
        return self.path.name

    def mods_for(self, platform: str) -> list[ModInfo]:
        return self.platforms.get(platform, [])

    def nested_for(self, platform: str) -> list[ModInfo]:
        return self.nested.get(platform, [])


# ---------------------------------------------------------------------------


def _manifest_attr(z: zipfile.ZipFile, key: str) -> str | None:
    try:
        raw = z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
    except KeyError:
        return None
    # Fortsetzungszeilen (beginnen mit einem Leerzeichen) zusammenfügen
    raw = re.sub(r"\r?\n ", "", raw)
    for line in raw.splitlines():
        if line.startswith(key + ":"):
            return line.split(":", 1)[1].strip()
    return None


def _toml_load_lenient(text: str) -> dict:
    """Forge benutzt NightConfig, das etwas toleranter ist als tomllib."""
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        pass
    # Häufige Abweichungen: BOM, Tabs/CRLF, doppelte Tabellen-Schlüssel, ungequotete Werte
    t = text.lstrip("\ufeff").replace("\r\n", "\n")
    try:
        return tomllib.loads(t)
    except tomllib.TOMLDecodeError:
        pass
    # Doppelte Schlüssel innerhalb einer Tabelle: letzte Zeile gewinnt (wie NightConfig)
    out_lines = []
    seen: dict[str, int] = {}
    for line in t.split("\n"):
        s = line.strip()
        if s.startswith("["):
            seen = {}
            out_lines.append(line)
            continue
        m = re.match(r"([A-Za-z0-9_\-\"']+)\s*=", s)
        if m:
            k = m.group(1)
            if k in seen:
                out_lines[seen[k]] = "#" + out_lines[seen[k]]
            seen[k] = len(out_lines)
        out_lines.append(line)
    return tomllib.loads("\n".join(out_lines))


_PLACEHOLDER = re.compile(r"\$\{[^}]*\}")


def _forge_kind(dep: dict, neo: bool) -> str:
    t = dep.get("type")
    if isinstance(t, str) and t.lower() in ("required", "optional", "incompatible", "discouraged"):
        return t.lower()
    m = dep.get("mandatory")
    if isinstance(m, bool):
        return "required" if m else "optional"
    # NeoForge: Standard ist "required"; Forge 47 verlangt eigentlich mandatory
    return "required"


def _parse_forge_toml(z: zipfile.ZipFile, name: str, platform: str, nested_in: str | None) -> tuple[list[ModInfo], list[str]]:
    errors: list[str] = []
    text = z.read(name).decode("utf-8", "replace")
    try:
        data = _toml_load_lenient(text)
    except Exception as e:  # noqa: BLE001
        return [], [f"{name} ist kein gültiges TOML: {e}"]
    jar_version = _manifest_attr(z, "Implementation-Version") or "0.0NONE"
    mods = []
    raw_mods = data.get("mods") or []
    if isinstance(raw_mods, dict):
        raw_mods = [raw_mods]
    deps_table = data.get("dependencies") or {}
    loader = data.get("modLoader")
    loader_spec = data.get("loaderVersion")
    neo = platform == "neoforge"
    for m in raw_mods:
        if not isinstance(m, dict) or not m.get("modId"):
            continue
        modid = str(m["modId"])
        version = str(m.get("version", "1"))
        version = version.replace("${file.jarVersion}", jar_version)
        if _PLACEHOLDER.search(version):
            errors.append(f"{modid}: Version '{version}' enthält einen unbekannten Platzhalter")
        info = ModInfo(modid=modid, version=version, name=str(m.get("displayName") or modid), platform=platform,
                       nested_in=nested_in, loader_spec=str(loader_spec) if loader_spec else None,
                       mod_loader=str(loader) if loader else None)
        dlist = deps_table.get(modid) if isinstance(deps_table, dict) else None
        if isinstance(dlist, dict):
            dlist = [dlist]
        for d in dlist or []:
            if not isinstance(d, dict) or not d.get("modId"):
                continue
            spec = str(d.get("versionRange", "")).strip()
            spec = spec.replace("${file.jarVersion}", jar_version)
            rng = None
            invalid = None
            if _PLACEHOLDER.search(spec):
                invalid = f"Platzhalter in '{spec}'"
            else:
                try:
                    rng = parse_range("maven", spec)
                except InvalidRange as e:
                    invalid = str(e)
            mand = d.get("mandatory")
            info.deps.append(Dependency(modid=str(d["modId"]), spec=spec, range=rng, kind=_forge_kind(d, neo),
                                        side=str(d.get("side", "BOTH")).upper(), invalid_reason=invalid,
                                        has_mandatory=isinstance(mand, bool), mandatory=mand if isinstance(mand, bool) else None))
        mods.append(info)
    return mods, errors


def _json_load_lenient(raw: bytes) -> dict:
    text = raw.decode("utf-8-sig", "replace")
    try:
        return json.loads(text, strict=False)
    except json.JSONDecodeError:
        # Kommentare entfernen (Gson ist lenient)
        text2 = re.sub(r"(?m)^\s*//.*$", "", text)
        text2 = re.sub(r"/\*.*?\*/", "", text2, flags=re.S)
        text2 = re.sub(r",\s*([}\]])", r"\1", text2)
        return json.loads(text2, strict=False)


def _parse_fabric_json(z: zipfile.ZipFile, nested_in: str | None) -> tuple[list[ModInfo], list[str], list[str]]:
    """-> (mods, errors, nested jar paths)"""
    try:
        data = _json_load_lenient(z.read(FABRIC_JSON))
    except Exception as e:  # noqa: BLE001
        return [], [f"fabric.mod.json unlesbar: {e}"], []
    if not isinstance(data, dict) or not data.get("id"):
        return [], ["fabric.mod.json ohne id"], []
    info = ModInfo(modid=str(data["id"]), version=str(data.get("version", "0")), name=str(data.get("name") or data["id"]),
                   platform="fabric", nested_in=nested_in, provides=[str(p) for p in data.get("provides", []) if isinstance(p, str)])
    errors = []
    env = data.get("environment", "*")
    for key, kind in (("depends", "required"), ("recommends", "recommends"), ("suggests", "suggests"),
                      ("breaks", "breaks"), ("conflicts", "conflicts")):
        block = data.get(key) or {}
        if not isinstance(block, dict):
            continue
        for depid, spec in block.items():
            rng, invalid = None, None
            try:
                if not isinstance(spec, (str, list)):
                    raise FabricVersionError("Bereich muss String oder Liste sein")
                rng = parse_range("fabric", spec)
            except FabricVersionError as e:
                invalid = str(e)
            info.deps.append(Dependency(modid=str(depid), spec=spec, range=rng, kind=kind, invalid_reason=invalid))
    if isinstance(env, str):
        info.environment = env
    nested = [j.get("file") for j in data.get("jars", []) if isinstance(j, dict) and j.get("file")]
    return [info], errors, nested


def _parse_quilt_json(z: zipfile.ZipFile, nested_in: str | None) -> tuple[list[ModInfo], list[str], list[str]]:
    try:
        data = _json_load_lenient(z.read(QUILT_JSON))
        ql = data["quilt_loader"]
    except Exception as e:  # noqa: BLE001
        return [], [f"quilt.mod.json unlesbar: {e}"], []
    info = ModInfo(modid=str(ql.get("id")), version=str(ql.get("version", "0")),
                   name=str((ql.get("metadata") or {}).get("name") or ql.get("id")), platform="quilt", nested_in=nested_in,
                   provides=[p if isinstance(p, str) else str(p.get("id")) for p in ql.get("provides", [])])
    for key, kind in (("depends", "required"), ("breaks", "breaks")):
        for d in ql.get(key, []) or []:
            if isinstance(d, str):
                depid, spec, optional = d, "*", False
            elif isinstance(d, dict) and isinstance(d.get("id"), str):
                depid, spec, optional = d["id"], d.get("versions", "*"), bool(d.get("optional"))
            else:
                continue  # "any"-Listen werden nicht ausgewertet
            if ":" in depid:
                depid = depid.split(":", 1)[1]
            rng, invalid = None, None
            try:
                rng = parse_range("fabric", spec if isinstance(spec, (str, list)) else "*")
            except FabricVersionError as e:
                invalid = str(e)
            info.deps.append(Dependency(modid=depid, spec=spec, range=rng,
                                        kind=("optional" if optional and kind == "required" else kind), invalid_reason=invalid))
    nested = [j if isinstance(j, str) else j.get("file") for j in ql.get("jars", [])]
    return [info], [], [n for n in nested if n]


def _scan_zip(z: zipfile.ZipFile, jar: JarInfo, nested_in: str | None, depth: int):
    names = set(z.namelist())
    is_root = nested_in is None
    if is_root:
        jar.service_jar = any(s in names for s in _SERVICE_FILES)
        jar.has_pack_mcmeta = "pack.mcmeta" in names

    def add(platform: str, mods: list[ModInfo]):
        target = jar.platforms if is_root else jar.nested
        target.setdefault(platform, []).extend(mods)

    nested_forge: list[str] = []
    nested_fabric: list[str] = []
    if FORGE_TOML in names:
        mods, errs = _parse_forge_toml(z, FORGE_TOML, "forge", nested_in)
        add("forge", mods)
        jar.errors += [f"{nested_in or ''}: {e}" if nested_in else e for e in errs]
    if NEOFORGE_TOML in names:
        mods, errs = _parse_forge_toml(z, NEOFORGE_TOML, "neoforge", nested_in)
        add("neoforge", mods)
        jar.errors += errs
    if FABRIC_JSON in names:
        mods, errs, nested_fabric = _parse_fabric_json(z, nested_in)
        add("fabric", mods)
        jar.errors += errs
    if QUILT_JSON in names:
        mods, errs, nested_q = _parse_quilt_json(z, nested_in)
        add("quilt", mods)
        jar.errors += errs
        nested_fabric += nested_q
    if JARJAR_META in names:
        try:
            meta = _json_load_lenient(z.read(JARJAR_META))
            nested_forge = [j["path"] for j in meta.get("jars", []) if isinstance(j, dict) and j.get("path")]
        except Exception as e:  # noqa: BLE001
            jar.errors.append(f"jarjar/metadata.json unlesbar: {e}")
    if depth >= MAX_NESTING:
        return
    for p in dict.fromkeys(nested_forge + nested_fabric):
        try:
            zi = z.getinfo(p)
        except KeyError:
            continue
        if zi.file_size > MAX_NESTED_SIZE:
            jar.errors.append(f"eingebettetes Jar {p} zu groß, übersprungen")
            continue
        try:
            with zipfile.ZipFile(io.BytesIO(z.read(p))) as nz:
                _scan_zip(nz, jar, f"{nested_in}!/{p}" if nested_in else p, depth + 1)
        except (zipfile.BadZipFile, OSError) as e:
            jar.errors.append(f"eingebettetes Jar {p} unlesbar: {e}")


def read_jar(path: Path) -> JarInfo:
    data = path.read_bytes()
    jar = JarInfo(path=path, sha1=hashlib.sha1(data).hexdigest(), sha512=hashlib.sha512(data).hexdigest(), size=len(data))
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            _scan_zip(z, jar, None, 0)
            if jar.platforms.get("forge") or jar.platforms.get("neoforge"):
                from .bytecode import vanilla_ref_counts
                jar.srg_refs, jar.named_refs = vanilla_ref_counts(
                    z.read(i) for i in z.infolist()
                    if i.filename.endswith(".class") and i.file_size < 4 * 1024 * 1024)
    except zipfile.BadZipFile:
        jar.errors.append("keine gültige Jar/Zip-Datei")
    return jar
