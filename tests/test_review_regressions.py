"""Regressionstests für die Befunde des unabhängigen Reviews (synthetische Instanzen, Fake-Quelle, kein Netz)."""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
_TMP = Path(tempfile.mkdtemp(prefix="atmodfix-rev-"))
os.environ["ATMODFIX_BACKUPS"] = str(_TMP / "backups")

from atmodfix import apply as ap  # noqa: E402
from atmodfix import crash  # noqa: E402
from atmodfix.analyze import analyze  # noqa: E402
from atmodfix.instance import FLATPAK_DIR, Instance  # noqa: E402
from atmodfix.metadata import read_jar  # noqa: E402
from atmodfix.modrinth import Candidate  # noqa: E402
from atmodfix.resolver import Resolver  # noqa: E402



def toml(mid, ver, deps=(), mandatory_key=True):
    s = f'modLoader="javafml"\nloaderVersion="[47,)"\nlicense="x"\n[[mods]]\nmodId="{mid}"\nversion="{ver}"\n'
    for dm, rng in deps:
        s += f'[[dependencies.{mid}]]\nmodId="{dm}"\n' + ("mandatory=true\n" if mandatory_key else "") + \
             f'versionRange="{rng}"\nside="BOTH"\n'
    return s


def mk(p: Path, mid, ver, deps=(), nested=None, extra=None):
    p.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("META-INF/mods.toml", toml(mid, ver, deps))
        if nested:
            b = io.BytesIO()
            with zipfile.ZipFile(b, "w") as nz:
                nz.writestr("META-INF/mods.toml", toml(*nested))
            z.writestr("META-INF/jarjar/y.jar", b.getvalue())
            z.writestr("META-INF/jarjar/metadata.json", json.dumps({"jars": [{"path": "META-INF/jarjar/y.jar"}]}))
        for k, v in (extra or {}).items():
            z.writestr(k, v)
    return p


class Fake:
    def __init__(self, c):
        self.c = c
        self.downloads = 0
        self.requests = 0

    def versions_by_sha1(self, s):
        return {}

    def dependency_projects(self, v):
        return []

    def project(self, slug):
        return {"id": slug, "project_type": "mod"} if slug in self.c else None

    def search(self, *a, **k):
        return []

    def candidates(self, pid, loaders, mc):
        out = []
        for p in self.c.get(pid, []):
            j = read_jar(p)
            out.append(Candidate("modrinth", pid, pid, "v", "x", "release", "", p.name, str(p), j.sha1, j.sha512, j.size))
        return out

    def fetch(self, c):
        self.downloads += 1
        c._jar = read_jar(Path(c.url))
        return c._jar


def forge(root):
    return Instance(root=root, name="T", mc_version="1.20.1", loader="forge", loader_version="47.4.0", java_version=17)


def names(d: Path):
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


class ReviewRegressions(unittest.TestCase):
    def setUp(self):
        ap.BACKUP_ROOT = _TMP / "backups"
        self.S = Path(tempfile.mkdtemp(prefix="case-", dir=_TMP))

    # Befund 1: enable + replace derselben Datei
    def test_enable_then_replace_applies_and_keeps_disabled_jar(self):
        root = self.S / "inst"
        mk(root / "mods/a.jar", "amod", "1.0", [("bmod", "[1,)")])
        mk(root / "disabledmods/bmod-1.0.jar", "bmod", "1.0", [("minecraft", "[1.19,1.20)")])
        good = mk(self.S / "cache/bmod-1.1.jar", "bmod", "1.1", [("minecraft", "[1.20.1,1.21)")])
        inst = forge(root)
        plan = Resolver(inst, Fake({"bmod": [good]}), log=lambda s: None).plan(inst.read_jars(), inst.read_jars(disabled=True))
        self.assertEqual(plan.after.errors, [])
        self.assertEqual([a.kind for a in plan.actions], ["add"], [a.describe() for a in plan.actions])
        ap.apply_plan(plan, inst, log=lambda s: None)
        self.assertEqual(names(root / "mods"), ["a.jar", "bmod-1.1.jar"])
        self.assertEqual(names(root / "disabledmods"), ["bmod-1.0.jar"])
        self.assertEqual(analyze(inst, inst.read_jars()).errors, [])

    def test_rollback_restores_into_original_directory(self):
        root = self.S / "inst"
        mk(root / "mods/a.jar", "amod", "1.0", [("bmod", "[1,)")])
        mk(root / "disabledmods/bmod-1.0.jar", "bmod", "1.0")
        mk(root / "mods/old.jar", "oldmod", "1.0", [("minecraft", "[1.19,1.20)")])
        newo = mk(self.S / "cache/old-2.jar", "oldmod", "2.0")
        inst = forge(root)
        plan = Resolver(inst, Fake({"oldmod": [newo]}), log=lambda s: None).plan(inst.read_jars(), inst.read_jars(disabled=True))
        kinds = sorted(a.kind for a in plan.actions)
        self.assertEqual(kinds, ["enable", "replace"])
        before_m, before_d = names(root / "mods"), names(root / "disabledmods")
        real = ap._copy_atomic

        def boom(src, dst):
            raise OSError("simuliert")
        ap._copy_atomic = boom
        try:
            with self.assertRaises(OSError):
                ap.apply_plan(plan, inst, log=lambda s: None)
        finally:
            ap._copy_atomic = real
        self.assertEqual(names(root / "mods"), before_m)
        self.assertEqual(names(root / "disabledmods"), before_d)

    # Befund 2: NoSuchMethodError mit mehreren Parametern
    def test_nosuchmethod_multi_arg_finds_owner(self):
        root = self.S / "inst"
        mk(root / "mods/libmod.jar", "libmod", "1.0", extra={"com/lib/Api.class": b"\xca\xfe"})
        mk(root / "mods/caller.jar", "caller", "1.0", extra={"com/caller/X.class": b"\xca\xfe"})
        (root / "logs").mkdir(parents=True)
        inst = forge(root)
        for msg in ["'void com.lib.Api.doIt(int, java.lang.String)'", "'void com.lib.Api.doIt(int)'",
                    "'java.util.Map com.lib.Api.reg(net.minecraft.resources.ResourceLocation, java.util.function.Function)'"]:
            crash._jar_cache.clear()
            (root / "logs/latest.log").write_text("[10:00:00] [main/INFO]: start\n[10:00:01] [main/ERROR]: Exception in thread \"main\"\n"
                                                  "java.lang.NoSuchMethodError: " + msg + "\n")
            ci = crash.last_crash(inst)
            self.assertIn("libmod", [s.modid for s in ci.suspects], msg)
        crash._jar_cache.clear()
        (root / "logs/latest.log").write_text("[10:00:00] x\nException in thread \"main\" java.lang.NoClassDefFoundError: com/lib/Api$Inner\n")
        self.assertIn("libmod", [s.modid for s in crash.last_crash(inst).suspects])

    def test_jei_plugin_line_is_not_a_suspect(self):
        root = self.S / "inst"
        mk(root / "mods/caller.jar", "caller", "1.0")
        (root / "logs").mkdir(parents=True)
        (root / "logs/latest.log").write_text(
            "[10:00:00] start\n[10:00:01] [Render thread/ERROR]: Caught an error from mod plugin: class jeresources.jei.JEIConfig\n"
            "---- Minecraft Crash Report ----\nCaused by: java.lang.IllegalStateException: boom\n"
            "\tat TRANSFORMER/caller@1.0/com.caller.X.run(X.java:1)\n")
        crash._jar_cache.clear()
        self.assertEqual([s.modid for s in crash.last_crash(forge(root)).suspects], ["caller"])

    # Befund 3: Fabric-Loader bringt mixinextras mit
    @unittest.skipUnless((FLATPAK_DIR / "libraries/net/fabricmc/fabric-loader/0.18.2").is_dir(), "fabric-loader fehlt")
    def test_fabric_loader_bundled_mixinextras(self):
        fi = Instance(root=self.S / "fab", name="F", mc_version="1.21.10", loader="fabric", loader_version="0.18.2",
                      java_version=21, libraries_dir=FLATPAK_DIR / "libraries")
        p = self.S / "fab/mods/usesmx.jar"
        p.parent.mkdir(parents=True)
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("fabric.mod.json", json.dumps({"schemaVersion": 1, "id": "usesmx", "version": "1.0.0",
                                                      "depends": {"fabricloader": ">=0.15", "mixinextras": ">=0.3.2"}}))
        self.assertEqual(analyze(fi, [read_jar(p)]).problems, [])

    # Befund 4: Rückfalllösung darf keine funktionierende Mod kaputtmachen
    def test_no_fallback_that_breaks_foreign_mod(self):
        root = self.S / "inst"
        mk(root / "mods/x-1.jar", "xmod", "1.0", nested=("ymod", "1.0"))
        mk(root / "mods/a.jar", "amod", "1.0", [("xmod", "[2,)")])
        mk(root / "mods/b.jar", "bmod", "1.0", [("xmod", "[2,)")])
        mk(root / "mods/c.jar", "cmod", "1.0", [("ymod", "[1,)")])
        x2 = mk(self.S / "cache/x-2.jar", "xmod", "2.0")
        inst = forge(root)
        plan = Resolver(inst, Fake({"xmod": [x2]}), log=lambda s: None).plan(inst.read_jars(), [])
        before = {p.key for p in plan.before.errors}
        self.assertEqual([p.message for p in plan.after.errors if p.key not in before], [])

    def test_plan_reports_new_errors(self):
        # Kettenfehler, die sich nicht auflösen lassen, müssen als "neu" markiert werden
        root = self.S / "inst"
        mk(root / "mods/a.jar", "amod", "1.0", [("xmod", "[2,)")])
        mk(root / "mods/x-1.jar", "xmod", "1.0")
        x2 = mk(self.S / "cache/x-2.jar", "xmod", "2.0", [("zmod", "[1,)")])   # zmod gibt es nirgends
        inst = forge(root)
        plan = Resolver(inst, Fake({"xmod": [x2]}), log=lambda s: None).plan(inst.read_jars(), [])
        self.assertTrue(all(p.key not in {q.key for q in plan.before.errors} for p in plan.new_errors))
        if plan.actions:
            self.assertTrue(plan.new_errors, "neue Fehler durch den Plan werden nicht ausgewiesen")

    # Non-blocking: Forge 1.20.1 ohne 'mandatory'
    def test_forge_1201_dependency_without_mandatory_is_error(self):
        p = self.S / "a.jar"
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("META-INF/mods.toml", toml("a", "1.0", [("b", "[1,)")], mandatory_key=False))
        kinds = [(q.kind, q.severity) for q in analyze(forge(self.S), [read_jar(p)]).problems]
        self.assertEqual(kinds, [("BAD_METADATA", "error")])

    # Non-blocking: abgebrochene Anwendung (Status "läuft") muss rückgängig zu machen sein
    def test_undo_interrupted_apply(self):
        root = self.S / "inst"
        mk(root / "mods/x.jar", "xmod", "1.0", [("minecraft", "[1.19,1.20)")])
        newx = mk(self.S / "cache/x2.jar", "xmod", "2.0")
        inst = forge(root)
        plan = Resolver(inst, Fake({"xmod": [newx]}), log=lambda s: None).plan(inst.read_jars(), [])
        before = names(root / "mods")
        bdir = ap.apply_plan(plan, inst, log=lambda s: None)
        m = json.loads((bdir / "manifest.json").read_text())
        m["status"] = "läuft"      # so als wäre der Prozess mittendrin beendet worden
        (bdir / "manifest.json").write_text(json.dumps(m))
        ap.undo(inst, log=lambda s: None)
        self.assertEqual(names(root / "mods"), before)

    # Realfall DSDungeons 12.12.: battle_arts braucht Klasse, die nur eine bestimmte Epic-Fight-Version hat
    def test_lifecycle_missing_class_finds_version_containing_it(self):
        root = self.S / "inst"
        mk(root / "mods/lib-17.jar", "libmod", "17", extra={"com/lib/api/Other.class": b"\xca\xfe", "com/lib/Core.class": b"\xca\xfe"})
        mk(root / "mods/caller.jar", "caller", "1.0", [("libmod", "[10,)")])
        v16 = mk(self.S / "cache/lib-16.jar", "libmod", "16", extra={"com/lib/api/ex/Needed.class": b"\xca\xfe"})
        v17 = root / "mods/lib-17.jar"
        (root / "logs").mkdir(parents=True)
        (root / "logs/latest.log").write_text(
            "[10:00:00] [main/INFO]: start\n"
            "[10:00:01] [modloading-worker-0/ERROR]: Failed to register automatic subscribers. ModID: caller, class x.Y\n"
            "java.lang.NoClassDefFoundError: com/lib/api/ex/Needed\n"
            "Caused by: java.lang.ClassNotFoundException: com.lib.api.ex.Needed\n"
            "[10:00:02] [Render thread/FATAL]: Failed to complete lifecycle event CONSTRUCT, 1 errors found\n"
            "[10:00:03] [Render thread/ERROR]: Error starting SoundSystem. Turning off sounds & music\n"
            "Caused by: java.lang.IllegalStateException: Registry is already frozen\n")
        inst = forge(root)
        crash._jar_cache.clear()
        ci = crash.last_crash(inst)
        self.assertEqual(ci.outcome, "runtime")
        self.assertEqual([s.modid for s in ci.suspects][:1], ["libmod"])
        self.assertEqual(ci.suspects[0].missing_class, "com.lib.api.ex.Needed")
        r = Resolver(inst, Fake({"libmod": [read_jar(v17), v16][1:] and [v17, v16]}), log=lambda s: None)
        r.project_of_sha1[read_jar(v17).sha1] = "libmod"
        acts, notes = r.crash_actions(ci, inst.read_jars())
        self.assertEqual([(a.kind, a.modid, a.new_version) for a in acts], [("replace", "libmod", "16")], notes)


if __name__ == "__main__":
    unittest.main(verbosity=2)
