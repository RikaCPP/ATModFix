"""Abgleich mit echten Forge-Starts aus den Instanz-Logs.

Jeder Start in logs/*.log(.gz) enthält die Liste der geladenen Mod-Dateien
("Found mod file X ... mods folder locator at DIR"), die Forge-/MC-Version und – wenn die
Abhängigkeitsprüfung scheiterte – Forges Fehlerblock ("Mod ID: 'x', Requested by: 'y'").
Wir rekonstruieren den damaligen Mod-Satz (Jars aus dem mods-Ordner, disabledmods und dem
ATLauncher-Download-Cache), analysieren ihn und verlangen exakt dieselben Abhängigkeitsfehler.
Starts, bei denen Forge die Prüfung bestanden hat, dürfen bei uns keinen Fehler ergeben.
"""
from __future__ import annotations

import copy
import gzip
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from atmodfix.analyze import ERROR, LOADER, MINECRAFT, MISSING, VERSION, analyze  # noqa: E402
from atmodfix.instance import FLATPAK_DIR, load_instance  # noqa: E402
from atmodfix.metadata import read_jar  # noqa: E402

DATA = FLATPAK_DIR
_FOUND = re.compile(r"Found mod file (.+?) of type (\w+) with provider \{mods folder locator at (.+?)\}")
_DEP = re.compile(r"Mod ID: '([^']+)', Requested by: '([^']+)'")
_FORGE = re.compile(r"--fml\.forgeVersion, ([^,\s\]]+)")
_MC = re.compile(r"--fml\.mcVersion, ([^,\s\]]+)")
_PASSED = re.compile(r"Forge mod loading, version|modloading-worker-\d+/")


def read_log(p: Path) -> str:
    if p.suffix == ".gz":
        with gzip.open(p, "rt", encoding="utf-8", errors="replace") as f:
            return f.read()
    return p.read_text(encoding="utf-8", errors="replace")


def parse_log(text: str):
    forge = _FORGE.search(text)
    mc = _MC.search(text)
    files = []
    for m in _FOUND.finditer(text):
        files.append((m.group(1), Path(m.group(3))))
    deps = {(m.group(2), m.group(1)) for m in _DEP.finditer(text)}
    failed = "Missing or unsupported mandatory dependencies" in text or "Unsupported installed optional dependencies" in text
    passed = bool(_PASSED.search(text)) and not failed
    return (forge.group(1) if forge else None, mc.group(1) if mc else None, files, deps, failed, passed)


class LogHistoryTest(unittest.TestCase):
    def test_logs(self):
        logs = sorted(DATA.glob("instances/*/logs/*.log.gz")) + sorted(DATA.glob("instances/*/logs/latest.log"))
        if not logs:
            self.skipTest("keine Logs vorhanden")
        cache: dict[Path, object] = {}
        stats = {"failed_ok": 0, "passed_ok": 0, "skipped_missing_jars": 0, "skipped_other": 0}
        mismatches = []
        for log in logs:
            text = read_log(log)
            forge, mc, files, expected, failed, passed = parse_log(text)
            if not forge or not files or not (failed or passed):
                stats["skipped_other"] += 1
                continue
            inst_root = log.parents[1]
            inst = copy.copy(load_instance(inst_root))
            if inst.loader != "forge":
                stats["skipped_other"] += 1
                continue
            inst.loader_version = forge
            inst.mc_version = mc or inst.mc_version
            jars, missing = [], []
            for fn, folder in files:
                cands = [folder / fn, inst_root / "mods" / fn, inst_root / "disabledmods" / fn, DATA / "downloads" / fn,
                         folder.parent / "disabledmods" / fn]
                path = next((p for p in cands if p.is_file()), None)
                if path is None:
                    missing.append(fn)
                    continue
                if path not in cache:
                    cache[path] = read_jar(path)
                jars.append(cache[path])
            if missing:
                stats["skipped_missing_jars"] += 1
                continue
            a = analyze(inst, jars)
            got = {(p.owner.modid, p.target) for p in a.problems
                   if p.severity == ERROR and p.kind in (MISSING, VERSION, LOADER, MINECRAFT) and p.owner is not None}
            want = expected if failed else set()
            if got != want:
                mismatches.append(f"{log.parent.parent.name}/{log.name} (Forge {forge}, {len(jars)} Jars): "
                                  f"Forge={sorted(want)} wir={sorted(got)}")
            else:
                stats["failed_ok" if failed else "passed_ok"] += 1
        print(f"\n  Log-Abgleich: {stats}")
        self.assertFalse(mismatches, "\n".join(mismatches))
        self.assertGreater(stats["failed_ok"], 0, "kein fehlgeschlagener Start rekonstruierbar")
        self.assertGreater(stats["passed_ok"], 0, "kein erfolgreicher Start rekonstruierbar")


if __name__ == "__main__":
    unittest.main(verbosity=2)
