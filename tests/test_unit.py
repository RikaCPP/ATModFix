"""Unit-Tests mit synthetischen Jars für Metadaten- und Analyse-Sonderfälle."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from atmodfix.analyze import analyze  # noqa: E402
from atmodfix.instance import Instance  # noqa: E402
from atmodfix.metadata import read_jar  # noqa: E402


def jar_bytes(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def forge_toml(modid, version="1.0", deps=(), loader="javafml", loader_version="[47,)", extra_mods=()):
    s = f'modLoader="{loader}"\nloaderVersion="{loader_version}"\nlicense="x"\n'
    for mid, ver in [(modid, version), *extra_mods]:
        s += f'[[mods]]\nmodId="{mid}"\nversion="{ver}"\n'
    for d in deps:
        s += f'[[dependencies.{modid}]]\n' + "".join(f'{k}={json.dumps(v)}\n' for k, v in d.items())
    return s


def forge_inst(**kw) -> Instance:
    d = dict(root=Path("/nonexistent"), name="T", mc_version="1.20.1", loader="forge", loader_version="47.4.0",
             java_version=17)
    d.update(kw)
    return Instance(**d)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="atmodfix-unit-"))

    def mk(self, name, files):
        p = self.tmp / name
        p.write_bytes(jar_bytes(files))
        return read_jar(p)

    def kinds(self, inst, jars):
        return sorted((p.kind, p.severity, p.target) for p in analyze(inst, jars).problems)


class ForgeTests(Base):
    def test_jarversion_placeholder_from_manifest(self):
        j = self.mk("a.jar", {"META-INF/mods.toml": forge_toml("a", "${file.jarVersion}"),
                              "META-INF/MANIFEST.MF": "Manifest-Version: 1.0\nImplementation-Version: 2.5.1\n"})
        self.assertEqual(j.mods_for("forge")[0].version, "2.5.1")

    def test_missing_mandatory_and_optional_ok(self):
        a = self.mk("a.jar", {"META-INF/mods.toml": forge_toml("a", deps=[
            {"modId": "lib", "mandatory": True, "versionRange": "[1,)"},
            {"modId": "opt", "mandatory": False, "versionRange": "[1,)"}])})
        self.assertEqual(self.kinds(forge_inst(), [a]), [("MISSING", "error", "lib")])

    def test_optional_present_wrong_version_is_error(self):
        # Forge 1.20.1: auch optionale Abhängigkeiten müssen passen, wenn sie installiert sind
        a = self.mk("a.jar", {"META-INF/mods.toml": forge_toml("a", deps=[
            {"modId": "opt", "mandatory": False, "versionRange": "[2,)"}])})
        o = self.mk("o.jar", {"META-INF/mods.toml": forge_toml("opt", "1.0")})
        self.assertEqual(self.kinds(forge_inst(), [a, o]), [("VERSION", "error", "opt")])

    def test_server_side_dependency_ignored_on_client(self):
        a = self.mk("a.jar", {"META-INF/mods.toml": forge_toml("a", deps=[
            {"modId": "srv", "mandatory": True, "versionRange": "[1,)", "side": "SERVER"}])})
        self.assertEqual(self.kinds(forge_inst(), [a]), [])

    def test_forge_version_support_matrix_1201(self):
        a = self.mk("a.jar", {"META-INF/mods.toml": forge_toml("a", deps=[
            {"modId": "forge", "mandatory": True, "versionRange": "[47.1,)"}])})
        self.assertEqual(self.kinds(forge_inst(loader_version="47.0.3"), [a]), [])  # 47.1.79-Override
        b = self.mk("b.jar", {"META-INF/mods.toml": forge_toml("b", deps=[
            {"modId": "forge", "mandatory": True, "versionRange": "[47.4.0,)"}])})
        self.assertEqual(self.kinds(forge_inst(loader_version="47.3.25"), [b]), [("LOADER", "error", "forge")])

    def test_0_0NONE_satisfies_everything(self):
        a = self.mk("a.jar", {"META-INF/mods.toml": forge_toml("a", deps=[
            {"modId": "lib", "mandatory": True, "versionRange": "[5,6)"}])})
        lib = self.mk("lib.jar", {"META-INF/mods.toml": forge_toml("lib", "${file.jarVersion}")})  # kein Manifest
        self.assertEqual(lib.mods_for("forge")[0].version, "0.0NONE")
        self.assertEqual(self.kinds(forge_inst(), [a, lib]), [])

    def test_jarjar_nested_provides_dependency_and_newest_wins(self):
        inner_old = jar_bytes({"META-INF/mods.toml": forge_toml("lib", "1.0")})
        inner_new = jar_bytes({"META-INF/mods.toml": forge_toml("lib", "3.0")})
        a = self.mk("a.jar", {"META-INF/mods.toml": forge_toml("a", deps=[
            {"modId": "lib", "mandatory": True, "versionRange": "[2,)"}]),
            "META-INF/jarjar/metadata.json": json.dumps({"jars": [{"path": "META-INF/jarjar/lib.jar"}]}),
            "META-INF/jarjar/lib.jar": inner_new})
        root_lib = self.mk("lib.jar", {"META-INF/mods.toml": forge_toml("lib", "1.0")})
        self.assertEqual(self.kinds(forge_inst(), [a, root_lib]), [])
        a2 = self.mk("a2.jar", {"META-INF/mods.toml": forge_toml("a2", deps=[
            {"modId": "lib", "mandatory": True, "versionRange": "[2,)"}]),
            "META-INF/jarjar/metadata.json": json.dumps({"jars": [{"path": "META-INF/jarjar/lib.jar"}]}),
            "META-INF/jarjar/lib.jar": inner_old})
        self.assertEqual(self.kinds(forge_inst(), [a2]), [("VERSION", "error", "lib")])

    def test_duplicate_same_mod_is_warning_newest_used(self):
        old = self.mk("x-1.jar", {"META-INF/mods.toml": forge_toml("x", "1.0")})
        new = self.mk("x-2.jar", {"META-INF/mods.toml": forge_toml("x", "2.0")})
        a = self.mk("a.jar", {"META-INF/mods.toml": forge_toml("a", deps=[
            {"modId": "x", "mandatory": True, "versionRange": "[2,)"}])})
        probs = analyze(forge_inst(), [old, new, a]).problems
        self.assertEqual([(p.kind, p.severity) for p in probs], [("DUPLICATE", "warning")])
        self.assertEqual([j.filename for j in probs[0].extra_jars], ["x-1.jar"])

    def test_secondary_modid_clash_is_error(self):
        a = self.mk("a.jar", {"META-INF/mods.toml": forge_toml("a", extra_mods=[("shared", "1")])})
        b = self.mk("b.jar", {"META-INF/mods.toml": forge_toml("b", extra_mods=[("shared", "1")])})
        self.assertIn(("DUPLICATE", "error", "shared"), self.kinds(forge_inst(), [a, b]))

    def test_wrong_minecraft(self):
        a = self.mk("a.jar", {"META-INF/mods.toml": forge_toml("a", deps=[
            {"modId": "minecraft", "mandatory": True, "versionRange": "[1.21,1.22)"}])})
        self.assertEqual(self.kinds(forge_inst(), [a]), [("MINECRAFT", "error", "minecraft")])

    def test_fabric_jar_in_forge_instance(self):
        f = self.mk("f.jar", {"fabric.mod.json": json.dumps({"schemaVersion": 1, "id": "f", "version": "1"})})
        self.assertEqual(self.kinds(forge_inst(), [f]), [("WRONG_LOADER", "warning", None)])

    def test_missing_versionrange_never_matches_like_forge(self):
        # forgespi: UNBOUNDED = createFromVersionSpec("") -> enthält nichts (per Orakel bestätigt)
        a = self.mk("a.jar", {"META-INF/mods.toml": forge_toml("a", deps=[{"modId": "lib", "mandatory": True}])})
        lib = self.mk("lib.jar", {"META-INF/mods.toml": forge_toml("lib", "1.0")})
        self.assertEqual(self.kinds(forge_inst(), [a, lib]), [("VERSION", "error", "lib")])

    def test_neoforge_incompatible_type(self):
        inst = forge_inst(loader="neoforge", loader_version="21.1.77", mc_version="1.21.1")
        toml = forge_toml("a", deps=[{"modId": "bad", "type": "incompatible", "versionRange": "[1,2)"}])
        a = self.mk("a.jar", {"META-INF/neoforge.mods.toml": toml})
        bad = self.mk("bad.jar", {"META-INF/neoforge.mods.toml": forge_toml("bad", "1.5")})
        self.assertEqual(self.kinds(inst, [a, bad]), [("INCOMPATIBLE", "error", "bad")])
        # Forge-only Jar wird von NeoForge 1.21 nicht geladen
        fo = self.mk("fo.jar", {"META-INF/mods.toml": forge_toml("fo")})
        self.assertIn(("WRONG_LOADER", "warning", None), self.kinds(inst, [fo]))


class FabricTests(Base):
    def inst(self):
        return forge_inst(loader="fabric", loader_version="0.18.2", mc_version="1.21.10", java_version=21)

    def fmj(self, mid, ver="1.0.0", **kw):
        d = {"schemaVersion": 1, "id": mid, "version": ver}
        d.update(kw)
        return json.dumps(d)

    def test_depends_breaks_provides_nested(self):
        inner = jar_bytes({"fabric.mod.json": self.fmj("fabric-api-base", "0.4.0")})
        api = self.mk("api.jar", {"fabric.mod.json": self.fmj("fabric-api", "0.138.0+1.21.10", jars=[{"file": "META-INF/jars/base.jar"}],
                                                              provides=["fabric"]),
                                  "META-INF/jars/base.jar": inner})
        a = self.mk("a.jar", {"fabric.mod.json": self.fmj("a", depends={"fabric": "*", "fabric-api-base": ">=0.4",
                                                                        "minecraft": "~1.21.10", "java": ">=21",
                                                                        "fabricloader": ">=0.16"})})
        self.assertEqual(self.kinds(self.inst(), [api, a]), [])
        b = self.mk("b.jar", {"fabric.mod.json": self.fmj("b", breaks={"a": "*"})})
        self.assertIn(("INCOMPATIBLE", "error", "a"), self.kinds(self.inst(), [api, a, b]))

    def test_fabric_duplicates_are_errors(self):
        x1 = self.mk("x1.jar", {"fabric.mod.json": self.fmj("x", "1.0.0")})
        x2 = self.mk("x2.jar", {"fabric.mod.json": self.fmj("x", "2.0.0")})
        self.assertEqual(self.kinds(self.inst(), [x1, x2]), [("DUPLICATE", "error", "x")])

    def test_recommends_is_only_info(self):
        a = self.mk("a.jar", {"fabric.mod.json": self.fmj("a", recommends={"nice": "*"})})
        self.assertEqual(self.kinds(self.inst(), [a]), [("RECOMMENDS", "info", "nice")])


class RobustnessTests(Base):
    def test_garbage_files_do_not_crash(self):
        p = self.tmp / "kaputt.jar"
        p.write_bytes(b"not a zip")
        j = read_jar(p)
        self.assertTrue(j.errors)
        bad_toml = self.mk("t.jar", {"META-INF/mods.toml": "[[mods]\nmodId=="})
        self.assertTrue(bad_toml.errors)
        bad_json = self.mk("j.jar", {"fabric.mod.json": "{ nope"})
        self.assertTrue(bad_json.errors)
        nested_bad = self.mk("n.jar", {"META-INF/mods.toml": forge_toml("n"),
                                       "META-INF/jarjar/metadata.json": json.dumps({"jars": [{"path": "x.jar"}]}),
                                       "x.jar": b"garbage"})
        self.assertTrue(any("x.jar" in e for e in nested_bad.errors))
        analyze(forge_inst(), [j, bad_toml, bad_json, nested_bad])


if __name__ == "__main__":
    unittest.main(verbosity=2)
