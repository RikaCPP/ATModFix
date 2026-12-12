"""Differentialtest: Python-Versionslogik gegen die ORIGINAL-Bibliotheken (Java-Orakel).

Benötigt: Temurin-JDK (javac) und die Jars aus der ATLauncher-Bibliothek. Fehlen sie, wird übersprungen.
Testdaten: Grenzfälle + alle Versionen/Bereiche aus den Mods der echten ATLauncher-Instanzen.
"""
from __future__ import annotations

import glob
import os
import random
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from atmodfix.metadata import read_jar  # noqa: E402
from atmodfix.versions import (FabricPredicate, FabricVersion, FabricVersionError, InvalidRange,  # noqa: E402
                               MavenRange, MavenVersion)

LIBS = Path(os.environ.get("ATMODFIX_LIBS", Path.home() / ".var/app/com.atlauncher.ATLauncher/data/libraries"))
INSTANCES = LIBS.parent / "instances"


def _jdk_major(javac: str) -> int:
    try:
        rel = (Path(javac).parents[1] / "release").read_text()
        v = re.search(r'JAVA_VERSION="([^"]+)"', rel).group(1)
        return int(v.split(".")[1]) if v.startswith("1.") else int(re.match(r"\d+", v).group(0))
    except (OSError, AttributeError, ValueError):
        return 0


def _numkey(path: str):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", path)]


JDKS = sorted((j for j in glob.glob(str(Path.home() / ".gradle/jdks/*/bin/javac")) if _jdk_major(j) >= 17), key=_jdk_major)

MAVEN_JAR = LIBS / "org/apache/maven/maven-artifact/3.8.5/maven-artifact-3.8.5.jar"
FABRIC_JAR = LIBS / "net/fabricmc/fabric-loader/0.18.2/fabric-loader-0.18.2.jar"
LANG3 = sorted(glob.glob(str(LIBS / "org/apache/commons/commons-lang3/*/commons-lang3-*.jar")), key=_numkey)

MAVEN_VERSIONS = [
    "1", "1.0", "1.0.0", "1-SNAPSHOT", "1.0-SNAPSHOT", "1.0-alpha-1", "1.0a1", "1.0-a1", "1.0-b2", "1.0-m3",
    "1.0-rc1", "1.0-cr1", "1.0-ga", "1.0-final", "1.0-release", "1.0-sp", "1.0-sp1", "1.0.1-xyz", "1-1", "1.0-1",
    "1.0.0.0.0", "0.0NONE", "1.20.1-47.4.0", "47.1.79", "47.4.0", "2.0.0+1.20.1", "1.0.0-beta.3+mc1.20.1", "v1.2",
    "1.2_01", "1..2", "1.-2", ".1", "1.", "-1", "1.0.0-BETA", "1.0.0-Beta", "RELEASE", "a", "999999999999999999999",
    "1.0-dev", "abc-1.2", "1.20.1-1.0.2.1", "1.20.1-2", "1.20.1-2.1.0", "1.20.1-3", "0.5.1.j", "1.0.0-forge",
    "4.0.0.5", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0X1", "1.0.0-0", "0", "00", "1.00", "1.0-0.1", "1-0.1",
    "1.0.0-20230612.114412-1", "2.1.0-beta+1.20.1", "1.2.3-SNAPSHOT-1", "1.0.0-ALPHA", "1.0.0-milestone",
    "1.0-x", "1.0-y", "1.0-z", "1.0--1", "1.0.-1", "mc1.20.1-0.6.2", "1.20.1-forge-1.2.3",
]
MAVEN_RANGES = [
    "[1.0,2.0)", "(,1.0]", "[1.0]", "[1.0,)", "1.0", "*", "", "[1.0,2.0),[3.0,)", "(1.0,2.0)", "[47,)",
    "[1.20.1,1.21)", "[1.20,1.20.1]", "(,1.0],[1.2,)", "[2.0,1.0]", "[1.0", "1.0]", "[,]", "[ 1.0 , 2.0 )",
    "[1.20.1-2,1.20.1-3)", "[0,)", "[1.0,1.0)", "(1.0]", "[1.0,2.0],[1.5,3.0]", "[1.0,,2.0]", "[47.1.79,)",
    "[1.0-SNAPSHOT,1.0]", "(,)", "[1.0,2.0) ", " [1.0,2.0)", "[1.20.1]", "[1.20,1.21)", "[46,)",
]
FABRIC_VERSIONS = [
    "1.0.0", "1.0", "1", "1.0.0-beta.1", "1.0.0-alpha", "1.0.0+build.5", "0.15.11", "1.21.10", "1.20.1",
    "1.0.0-rc.1+mc1.20", "1.0.0-01", "1.0.0-", "1.x", "abc", "1.0.0.0", "1.0.0-beta.11", "1.0.0-beta.2",
    "2147483648.0", "1..0", "1.0.0-a..b", "0.18.2", "21", "17", "1.0.0-beta", "1.0.0-beta.1.a", "1.0.0-1",
    "1.0.0-a-b", "1.0.0+", "1.0.0-+b", "1.21", "1.21.1", "1.20.6", "0.100.0+1.21.10", "4.5.6-rc.10",
    "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta.x", "v1.0", "1.0.0 ", "1.0.0-ü",
]
FABRIC_PREDICATES = [
    ">=1.0", "<2", "~1.2", "^1.2.3", "1.2.x", "1.x", "*", "=1.0", "1.0", ">=1.0 <2.0", "~1.2.3-beta",
    ">=1.0-", "abc", ">abc", ">=abc", "x", "1.x.2", ">=1.x", "", ">=0.15.0-", "1.21.x", "~1.20.1", "^0.5",
    "~0.5", ">1.0.0-beta.2", "<=1.0.0", ">=1.20 <1.21", "1.20.x", "1.21.10", ">=0.17.0", "^21", ">=17",
    "1.x.x", "1.2.x.x", "* >=1.0", ">=1.0 *", "~1", "^1", "<1.0.0-", ">=1.0.0-alpha <1.0.0",
]


def _collect_real_data():
    versions_m, ranges_m, versions_f, preds_f = set(), set(), set(), set()
    pairs_m, pairs_f = set(), set()   # (range, version) aus echten Abhängigkeiten
    by_id_m, by_id_f = {}, {}
    jars = glob.glob(str(INSTANCES / "*/mods/*.jar")) + glob.glob(str(INSTANCES / "*/disabledmods/*.jar"))
    infos = []
    for j in jars:
        try:
            infos.append(read_jar(Path(j)))
        except OSError:
            continue
    for info in infos:
        for plat, mods in list(info.platforms.items()) + list(info.nested.items()):
            for m in mods:
                if plat in ("forge", "neoforge"):
                    versions_m.add(m.version)
                    by_id_m.setdefault(m.modid, set()).add(m.version)
                else:
                    versions_f.add(m.version)
                    by_id_f.setdefault(m.modid, set()).add(m.version)
    for info in infos:
        for plat, mods in list(info.platforms.items()) + list(info.nested.items()):
            for m in mods:
                for d in m.deps:
                    if plat in ("forge", "neoforge"):
                        if isinstance(d.spec, str) and "\t" not in d.spec:
                            ranges_m.add(d.spec)
                            for v in by_id_m.get(d.modid, ()):
                                pairs_m.add((d.spec, v))
                    else:
                        specs = d.spec if isinstance(d.spec, list) else [d.spec]
                        for s in specs:
                            if isinstance(s, str):
                                preds_f.add(s)
                                for v in by_id_f.get(d.modid, ()):
                                    pairs_f.add((s, v))
    return versions_m, ranges_m, versions_f, preds_f, pairs_m, pairs_f


def _py(cmd: str, a: str, b: str) -> str:
    try:
        if cmd == "MC":
            c = MavenVersion(a).compare(MavenVersion(b))
            return str((c > 0) - (c < 0))
        if cmd == "MR":
            try:
                r = MavenRange(a)
            except InvalidRange:
                return "ERR"
            return "true" if r.contains(MavenVersion(b)) else "false"
        if cmd == "FC":
            if not a or not b:
                return "ERR"
            c = FabricVersion(a).compare(FabricVersion(b))
            return str((c > 0) - (c < 0))
        if cmd == "FR":
            try:
                p = FabricPredicate(a)
            except FabricVersionError:
                return "ERR"
            if not b:
                return "ERR"
            return "true" if p.test(FabricVersion(b)) else "false"
    except FabricVersionError:
        return "ERR"
    raise AssertionError(cmd)


@unittest.skipUnless(JDKS and MAVEN_JAR.exists() and FABRIC_JAR.exists() and LANG3, "JDK oder Original-Jars fehlen")
class DifferentialTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = Path(tempfile.mkdtemp(prefix="oracle-"))
        javac = JDKS[-1]
        cls.java = str(Path(javac).with_name("java"))
        cls.cp = os.pathsep.join([str(MAVEN_JAR), str(FABRIC_JAR), LANG3[-1]])
        subprocess.run([javac, "-d", str(cls.build), "-cp", cls.cp, str(ROOT / "tests/oracle/Oracle.java")], check=True)

    def _ask(self, questions: list[tuple[str, str, str]]) -> list[str]:
        data = "".join(f"{c}\t{a}\t{b}\n" for c, a, b in questions)
        out = subprocess.run([self.java, "-cp", os.pathsep.join([str(self.build), self.cp]), "Oracle"],
                             input=data, capture_output=True, text=True, check=True).stdout
        return out.split("\n")[: len(questions)]

    def _check(self, questions):
        expected = self._ask(questions)
        self.assertEqual(len(expected), len(questions))
        mismatches = []
        for q, exp in zip(questions, expected):
            got = _py(*q)
            if got != exp:
                mismatches.append(f"{q[0]} {q[1]!r} {q[2]!r}: Java={exp} Python={got}")
        self.assertFalse(mismatches, f"{len(mismatches)}/{len(questions)} Abweichungen:\n" + "\n".join(mismatches[:40]))
        return len(questions)

    def test_maven(self):
        vm, rm, _vf, _pf, pairs_m, _pairs_f = _collect_real_data()
        versions = sorted(set(MAVEN_VERSIONS) | vm)
        ranges = sorted(set(MAVEN_RANGES) | rm)
        rnd = random.Random(42)
        qs = [("MC", a, b) for a in MAVEN_VERSIONS for b in MAVEN_VERSIONS]
        qs += [("MC", rnd.choice(versions), rnd.choice(versions)) for _ in range(20000)]
        qs += [("MR", r, v) for r in MAVEN_RANGES for v in MAVEN_VERSIONS]
        qs += [("MR", r, v) for r, v in sorted(pairs_m)]
        qs += [("MR", rnd.choice(ranges), rnd.choice(versions)) for _ in range(20000)]
        qs = [q for q in qs if "\n" not in q[1] + q[2] and "\t" not in q[1] + q[2]]
        n = self._check(qs)
        print(f"\n  Maven: {n} Fragen, {len(vm)} echte Versionen, {len(rm)} echte Bereiche, {len(pairs_m)} echte Paare – identisch")

    def test_fabric(self):
        _vm, _rm, vf, pf, _pairs_m, pairs_f = _collect_real_data()
        versions = sorted(set(FABRIC_VERSIONS) | vf)
        preds = sorted(set(FABRIC_PREDICATES) | pf)
        rnd = random.Random(7)
        qs = [("FC", a, b) for a in FABRIC_VERSIONS for b in FABRIC_VERSIONS if a and b]
        qs += [("FC", rnd.choice(versions), rnd.choice(versions)) for _ in range(5000)]
        qs += [("FR", p, v) for p in FABRIC_PREDICATES for v in FABRIC_VERSIONS if v]
        qs += [("FR", p, v) for p, v in sorted(pairs_f)]
        qs += [("FR", rnd.choice(preds), rnd.choice(versions)) for _ in range(5000)]
        qs = [q for q in qs if "\n" not in q[1] + q[2] and "\t" not in q[1] + q[2] and q[2]]
        n = self._check(qs)
        print(f"\n  Fabric: {n} Fragen, {len(vf)} echte Versionen, {len(pf)} echte Prädikate – identisch")


if __name__ == "__main__":
    unittest.main(verbosity=2)
