"""End-to-End-Tests mit echten Dateioperationen – ausschließlich auf KOPIEN echter Instanzen.

Die Originale werden nur gelesen. Kopien liegen in ATMODFIX_TESTDIR (Standard: Hermes-Scratch),
Sicherungen in einem eigenen Ordner. Braucht Netz (Modrinth) und die ATLauncher-Daten.
"""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TESTDIR = Path(os.environ.get("ATMODFIX_TESTDIR", Path(tempfile.gettempdir()) / "atmodfix-e2e"))
os.environ["ATMODFIX_BACKUPS"] = str(TESTDIR / "backups")

from atmodfix import apply as apply_mod  # noqa: E402
from atmodfix.analyze import analyze  # noqa: E402
from atmodfix.cli import main  # noqa: E402
from atmodfix.instance import FLATPAK_DIR, load_instance  # noqa: E402
from atmodfix.metadata import read_jar  # noqa: E402
from atmodfix.modrinth import Modrinth  # noqa: E402

SRC = FLATPAK_DIR
ATL = TESTDIR / "atl"


def sha1(p: Path) -> str:
    return hashlib.sha1(p.read_bytes()).hexdigest()


def snapshot(d: Path) -> dict[str, str]:
    return {p.name: sha1(p) for p in sorted(d.iterdir()) if p.is_file()} if d.is_dir() else {}


def make_copy(name: str) -> Path:
    src = SRC / "instances" / name
    dst = ATL / "instances" / name
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    shutil.copy2(src / "instance.json", dst / "instance.json")
    for sub in ("mods", "disabledmods", "logs", "crash-reports"):
        if (src / sub).is_dir():
            shutil.copytree(src / sub, dst / sub)  # echte Kopien, keine Hardlinks
    (ATL / "downloads").mkdir(parents=True, exist_ok=True)
    return dst


def run(*argv) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = main(["--atl-dir", str(ATL), *argv])
    out = buf.getvalue()
    return rc, out


def errors(root: Path):
    inst = load_instance(root)
    return analyze(inst, inst.read_jars()).errors


@unittest.skipUnless((SRC / "instances/DSDungeons/instance.json").exists(), "ATLauncher-Daten fehlen")
class E2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        TESTDIR.mkdir(parents=True, exist_ok=True)
        cls.originals = {n: snapshot(SRC / "instances" / n / "mods")
                         for n in ("DSDungeons", "MyBestCreation", "Minecraft12110withFabric")}

    @classmethod
    def tearDownClass(cls):
        # Die Originale dürfen sich durch die Tests nicht verändert haben
        for n, snap in cls.originals.items():
            assert snapshot(SRC / "instances" / n / "mods") == snap, f"ORIGINAL {n} VERÄNDERT!"
        print("\n  Originale unverändert (Prüfsummen aller Jars verglichen).")

    def setUp(self):
        apply_mod.BACKUP_ROOT = TESTDIR / "backups"
        if (TESTDIR / "backups").exists():
            shutil.rmtree(TESTDIR / "backups")

    # S1: Abhängigkeit zu alt (echter Absturz vom 16.08.) -> ersetzen, dann rückgängig
    def test_s1_too_old_apply_and_undo(self):
        root = make_copy("DSDungeons")
        mods = root / "mods"
        (mods / "irons_lib-1.20.1-2.1.0.jar").unlink()
        shutil.copy2(SRC / "downloads/irons_lib-1.20.1-1.0.2.1.jar", mods)
        broken = snapshot(mods)
        self.assertEqual([e.kind for e in errors(root)], ["VERSION"])
        rc, out = run("reparieren", "DSDungeons", "--anwenden", "-j")
        self.assertEqual(rc, 0, out)
        names = snapshot(mods)
        self.assertNotIn("irons_lib-1.20.1-1.0.2.1.jar", names)
        lib = [n for n in names if n.startswith("irons_lib-")]
        self.assertEqual(len(lib), 1, lib)
        self.assertEqual(errors(root), [])
        bdir = next((TESTDIR / "backups/DSDungeons").iterdir())
        self.assertTrue((bdir / "entfernt/irons_lib-1.20.1-1.0.2.1.jar").is_file())
        rc, out = run("rueckgaengig", "DSDungeons")
        self.assertEqual(rc, 0, out)
        self.assertEqual(snapshot(mods), broken, "Rückgängig stellt nicht exakt den Zustand davor her")

    # S2: Pflicht-Bibliothek fehlt -> hinzufügen
    def test_s2_missing_library(self):
        root = make_copy("MyBestCreation")
        mods = root / "mods"
        geo = [p for p in mods.iterdir() if p.name.startswith("geckolib")]
        self.assertTrue(geo, "geckolib nicht in MyBestCreation")
        for p in geo:
            p.unlink()
        errs = errors(root)
        self.assertTrue(errs and all(e.kind == "MISSING" and e.target == "geckolib" for e in errs), [e.message for e in errs])
        rc, out = run("reparieren", "MyBestCreation", "--anwenden", "-j")
        self.assertEqual(rc, 0, out)
        self.assertTrue(any(n.startswith("geckolib") for n in snapshot(mods)), out)
        self.assertEqual(errors(root), [])

    # S3: Mod für falsche Minecraft-Version -> passende Version
    def test_s3_wrong_minecraft(self):
        root = make_copy("MyBestCreation")
        mods = root / "mods"
        jei = next(p for p in mods.iterdir() if p.name.lower().startswith("jei"))
        src = Modrinth()
        c = src.candidates("jei", ["forge"], "1.21.1")[0]
        j = src.fetch(c)
        jei.unlink()
        shutil.copy2(j.path, mods / c.filename)
        kinds = {e.kind for e in errors(root)}
        self.assertIn("MINECRAFT", kinds)
        rc, out = run("reparieren", "MyBestCreation", "--anwenden", "-j")
        self.assertEqual(errors(root), [], out)
        self.assertNotIn(c.filename, snapshot(mods))

    # S4: doppelte Mod (alte Kopie daneben) -> ältere entfernen
    def test_s4_duplicate(self):
        root = make_copy("DSDungeons")
        mods = root / "mods"
        shutil.copy2(SRC / "downloads/irons_spellbooks-1.20.1-3.16.1.jar", mods)
        inst = load_instance(root)
        a = analyze(inst, inst.read_jars())
        self.assertTrue(any(p.kind == "DUPLICATE" for p in a.warnings))
        rc, out = run("reparieren", "DSDungeons", "--anwenden", "-j")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("irons_spellbooks-1.20.1-3.16.1.jar", snapshot(mods))
        self.assertIn("irons_spellbooks-1.20.1-3.16.2.jar", snapshot(mods))

    # S5: Laufzeit-Absturz (projectile_damage 3.2.3) -> letzte funktionierende Version
    def test_s5_crash_fix(self):
        import gzip
        root = make_copy("DSDungeons")
        mods = root / "mods"
        # Zustand vom August herstellen: projectile_damage 3.2.3 + damaliges Absturz-Log als latest.log
        for p in mods.glob("projectile_damage-*.jar"):
            p.unlink()
        shutil.copy2(SRC / "downloads/projectile_damage-forge-3.2.3+1.20.1.jar", mods)
        npe = [g for g in sorted((root / "logs").glob("*.log.gz"), key=lambda g: g.stat().st_mtime)
               if b"ModList.get()" in gzip.open(g).read()]
        self.assertTrue(npe, "kein Log mit dem projectile_damage-Absturz gefunden")
        (root / "logs/latest.log").write_bytes(gzip.open(npe[-1]).read())
        os.utime(root / "logs/latest.log", (npe[-1].stat().st_mtime, npe[-1].stat().st_mtime))
        for r in (root / "crash-reports").glob("*.txt"):
            if r.stat().st_mtime > npe[-1].stat().st_mtime:
                r.unlink()
        t = (root / "logs/latest.log").stat().st_mtime - 3600
        for p in mods.iterdir():
            os.utime(p, (t, t))
        os.utime(mods, (t, t))
        rc, out = run("reparieren", "DSDungeons", "--absturz", "--anwenden", "-j")
        self.assertEqual(rc, 0, out)
        names = snapshot(mods)
        self.assertIn("projectile_damage-forge-3.2.2+1.20.1.jar", names, out)
        self.assertNotIn("projectile_damage-forge-3.2.3+1.20.1.jar", names)
        self.assertEqual(errors(root), [])
        run("rueckgaengig", "DSDungeons")
        self.assertIn("projectile_damage-forge-3.2.3+1.20.1.jar", snapshot(mods))

    # S6: Fabric – Mod ohne Fabric API -> Fabric API hinzufügen
    def test_s6_fabric_missing_api(self):
        root = make_copy("Minecraft12110withFabric")
        mods = root / "mods"
        for p in list(mods.iterdir()):
            if "fabric-api" in p.name:
                p.unlink()
        src = Modrinth()
        c = src.candidates("modmenu", ["fabric"], "1.21.10")[0]
        shutil.copy2(src.fetch(c).path, mods / c.filename)
        errs = errors(root)
        self.assertTrue(any(e.kind == "MISSING" for e in errs), [e.message for e in errs])
        rc, out = run("reparieren", "Minecraft12110withFabric", "--anwenden", "-j")
        self.assertEqual(errors(root), [], out)
        self.assertTrue(any("fabric-api" in n for n in snapshot(mods)), out)

    # S7: Abhängigkeit zu neu (unionlib 13 für tiered, das <12.2 verlangt)
    def test_s7_too_new(self):
        root = make_copy("MyBestCreation")
        mods = root / "mods"
        old = next(p for p in mods.iterdir() if p.name.lower().startswith("unionlib"))
        src = Modrinth()
        c = src.candidates("unionlib", ["forge"], "1.20.1")[0]
        old.unlink()
        shutil.copy2(src.fetch(c).path, mods / c.filename)
        errs = errors(root)
        self.assertTrue(any(e.kind == "VERSION" and e.too_old is False for e in errs), [e.message for e in errs])
        rc, out = run("reparieren", "MyBestCreation", "--anwenden", "-j")
        self.assertEqual(errors(root), [], out)

    # S8: Minecraft läuft mit der Instanz -> Anwenden verweigert, nichts verändert
    def test_s8_refuse_when_running(self):
        root = make_copy("DSDungeons")
        mods = root / "mods"
        (mods / "irons_lib-1.20.1-2.1.0.jar").unlink()
        shutil.copy2(SRC / "downloads/irons_lib-1.20.1-1.0.2.1.jar", mods)
        before = snapshot(mods)
        # argv[0] = "java": wie eine echte JVM; zusätzlich eine Shell mit demselben Pfad, die NICHT zählen darf
        fake = subprocess.Popen(["java", "-c", "import time; time.sleep(60)", "net.minecraft.client.main.Main",
                                 "--gameDir", str(root)], executable=sys.executable)
        from atmodfix.instance import minecraft_running_in
        shell = subprocess.Popen(["sh", "-c", f"sleep 30 # {root} net.minecraft --gameDir"])
        time.sleep(0.3)
        self.assertEqual(minecraft_running_in(load_instance(root)), [fake.pid])
        shell.kill()
        shell.wait()
        try:
            time.sleep(0.3)
            rc, out = run("reparieren", "DSDungeons", "--anwenden", "-j")
        finally:
            fake.kill()
            fake.wait()
        self.assertNotEqual(rc, 0)
        self.assertIn("Minecraft läuft gerade", out)
        self.assertEqual(snapshot(mods), before)

    # S9: Fehler mitten im Anwenden -> automatisches Zurückrollen
    def test_s9_rollback_on_failure(self):
        root = make_copy("DSDungeons")
        mods = root / "mods"
        (mods / "irons_lib-1.20.1-2.1.0.jar").unlink()
        shutil.copy2(SRC / "downloads/irons_lib-1.20.1-1.0.2.1.jar", mods)
        shutil.copy2(SRC / "downloads/irons_spellbooks-1.20.1-3.16.1.jar", mods)  # zweite Aktion erzwingen
        before = snapshot(mods)
        real = apply_mod._copy_atomic

        def boom(src, dst):
            raise OSError("simulierter Schreibfehler")
        apply_mod._copy_atomic = boom
        try:
            rc, out = run("reparieren", "DSDungeons", "--anwenden", "-j")
        finally:
            apply_mod._copy_atomic = real
        self.assertNotEqual(rc, 0)
        self.assertIn("zurückgerollt", out)
        self.assertEqual(snapshot(mods), before, "nach dem Fehler nicht sauber zurückgerollt")
        man = next((TESTDIR / "backups/DSDungeons").iterdir()) / "manifest.json"
        self.assertIn('"status": "zurückgerollt"', man.read_text())

    # S10: Datei zwischen Planung und Anwendung verändert -> verweigert
    def test_s10_changed_between_plan_and_apply(self):
        root = make_copy("DSDungeons")
        mods = root / "mods"
        (mods / "irons_lib-1.20.1-2.1.0.jar").unlink()
        target = mods / "irons_lib-1.20.1-1.0.2.1.jar"
        shutil.copy2(SRC / "downloads/irons_lib-1.20.1-1.0.2.1.jar", target)
        from atmodfix.instance import load_instance as li
        from atmodfix.resolver import Resolver
        inst = li(root)
        plan = Resolver(inst, Modrinth(), log=lambda s: None).plan(inst.read_jars(), inst.read_jars(disabled=True))
        self.assertTrue(plan.actions)
        with open(target, "ab") as f:
            f.write(b"\0")
        before = snapshot(mods)
        with self.assertRaises(apply_mod.ApplyError):
            apply_mod.apply_plan(plan, inst, log=lambda s: None)
        self.assertEqual(snapshot(mods), before)

    # S11: fehlerhaft gebauter CurseForge-Upload (EnhancedVisuals 1.8.31, Realfall 12.12.) -> korrekt gebaute Datei
    def test_s11_bad_build_replaced(self):
        root = make_copy("DSDungeons")
        mods = root / "mods"
        for p in mods.glob("EnhancedVisuals*.jar"):
            p.unlink()
        bad = SRC / "downloads/EnhancedVisuals_FORGE_v1.8.31_mc1.20.1.jar"
        if read_jar(bad).srg_refs != 0:
            self.skipTest("kaputter CurseForge-Build nicht mehr im Download-Cache")
        shutil.copy2(bad, mods)
        self.assertEqual([e.kind for e in errors(root)], ["BAD_BUILD"])
        rc, out = run("reparieren", "DSDungeons", "--anwenden", "-j")
        self.assertEqual(rc, 0, out)
        self.assertEqual(errors(root), [])
        new = next(mods.glob("EnhancedVisuals*.jar"))
        self.assertGreater(read_jar(new).srg_refs, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
