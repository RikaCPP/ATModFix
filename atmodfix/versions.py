"""Versionsvergleich wie in den echten Mod-Loadern.

* Forge / NeoForge benutzen ``org.apache.maven.artifact.versioning`` (ComparableVersion +
  VersionRange, maven-artifact 3.8.x).  ``MavenVersion`` / ``MavenRange`` bilden das nach.
* Fabric benutzt ``net.fabricmc.loader.api.SemanticVersion`` + VersionPredicate.
  ``FabricVersion`` / ``FabricPredicate`` bilden das nach.

Die Semantik wird in ``tests/test_versions_differential.py`` gegen die Original-Jars geprüft.
"""
from __future__ import annotations

import functools
import re

# ---------------------------------------------------------------------------
# Maven ComparableVersion (maven-artifact 3.8.5)
# ---------------------------------------------------------------------------

_QUALIFIERS = ["alpha", "beta", "milestone", "rc", "snapshot", "", "sp"]
_ALIASES = {"ga": "", "final": "", "release": "", "cr": "rc"}
_RELEASE_VERSION_INDEX = str(_QUALIFIERS.index(""))

_INT, _STR, _LIST = 0, 1, 2


def _java_str_cmp(a: str, b: str) -> int:
    """String.compareTo (UTF-16 code unit order; for our ASCII-ish input == ord order)."""
    if a == b:
        return 0
    return -1 if a < b else 1


def _comparable_qualifier(q: str) -> str:
    try:
        return str(_QUALIFIERS.index(q))
    except ValueError:
        return f"{len(_QUALIFIERS)}-{q}"


class _Int:
    kind = _INT
    __slots__ = ("v",)

    def __init__(self, v: int):
        self.v = v

    def is_null(self):
        return self.v == 0

    def cmp(self, other) -> int:
        if other is None:
            return 0 if self.v == 0 else 1
        if other.kind == _INT:
            return (self.v > other.v) - (self.v < other.v)
        return 1  # int > string, int > list


class _Str:
    kind = _STR
    __slots__ = ("v",)

    def __init__(self, v: str, followed_by_digit: bool):
        if followed_by_digit and len(v) == 1:
            v = {"a": "alpha", "b": "beta", "m": "milestone"}.get(v, v)
        self.v = _ALIASES.get(v, v)

    def is_null(self):
        return _java_str_cmp(_comparable_qualifier(self.v), _RELEASE_VERSION_INDEX) == 0

    def cmp(self, other) -> int:
        if other is None:
            return _java_str_cmp(_comparable_qualifier(self.v), _RELEASE_VERSION_INDEX)
        if other.kind == _INT:
            return -1
        if other.kind == _STR:
            return _java_str_cmp(_comparable_qualifier(self.v), _comparable_qualifier(other.v))
        return -1  # string < list


class _List(list):
    kind = _LIST

    def is_null(self):
        return len(self) == 0

    def normalize(self):
        for i in range(len(self) - 1, -1, -1):
            last = self[i]
            if last.is_null():
                del self[i]
            elif last.kind != _LIST:
                break

    def cmp(self, other) -> int:
        if other is None:
            if len(self) == 0:
                return 0
            for it in self:
                r = it.cmp(None)
                if r != 0:
                    return r
            return 0
        if other.kind == _INT:
            return -1
        if other.kind == _STR:
            return 1
        n = max(len(self), len(other))
        for i in range(n):
            l = self[i] if i < len(self) else None
            r = other[i] if i < len(other) else None
            if l is None:
                res = 0 if r is None else -1 * r.cmp(l)
            else:
                res = l.cmp(r)
            if res != 0:
                return res
        return 0


def _parse_item(is_digit: bool, buf: str):
    if is_digit:
        return _Int(int(buf))  # Python int deckt Int/Long/BigInteger ab
    return _Str(buf, False)


def _parse_maven(version: str) -> _List:
    items = _List()
    version = version.lower()
    lst = items
    stack = [lst]
    is_digit = False
    start = 0
    for i, c in enumerate(version):
        if c == ".":
            lst.append(_Int(0) if i == start else _parse_item(is_digit, version[start:i]))
            start = i + 1
        elif c == "-":
            lst.append(_Int(0) if i == start else _parse_item(is_digit, version[start:i]))
            start = i + 1
            new = _List()
            lst.append(new)
            lst = new
            stack.append(lst)
        elif "0" <= c <= "9":  # Character.isDigit; Versionsstrings sind praktisch immer ASCII
            if not is_digit and i > start:
                lst.append(_Str(version[start:i], True))
                start = i
                new = _List()
                lst.append(new)
                lst = new
                stack.append(lst)
            is_digit = True
        else:
            if is_digit and i > start:
                lst.append(_parse_item(True, version[start:i]))
                start = i
                new = _List()
                lst.append(new)
                lst = new
                stack.append(lst)
            is_digit = False
    if len(version) > start:
        lst.append(_parse_item(is_digit, version[start:]))
    while stack:
        stack.pop().normalize()
    return items


@functools.total_ordering
class MavenVersion:
    """Entspricht DefaultArtifactVersion/ComparableVersion für Vergleiche."""

    __slots__ = ("raw", "_items")

    def __init__(self, raw: str):
        self.raw = raw
        self._items = _parse_maven(raw)

    def compare(self, other: "MavenVersion") -> int:
        return self._items.cmp(other._items)

    def __eq__(self, other):
        return isinstance(other, MavenVersion) and self.compare(other) == 0

    def __lt__(self, other):
        return self.compare(other) < 0

    def __hash__(self):
        return hash(self.raw)

    def __repr__(self):
        return f"MavenVersion({self.raw!r})"

    def __str__(self):
        return self.raw


class InvalidRange(ValueError):
    pass


class _Restriction:
    __slots__ = ("lower", "lower_inc", "upper", "upper_inc")

    def __init__(self, lower, lower_inc, upper, upper_inc):
        self.lower, self.lower_inc, self.upper, self.upper_inc = lower, lower_inc, upper, upper_inc

    def contains(self, v: MavenVersion) -> bool:
        if self.lower is not None:
            c = self.lower.compare(v)
            if c > 0 or (c == 0 and not self.lower_inc):
                return False
        if self.upper is not None:
            c = self.upper.compare(v)
            if c < 0 or (c == 0 and not self.upper_inc):
                return False
        return True

    def describe(self) -> str:
        if self.lower is not None and self.upper is not None and self.lower == self.upper and self.lower_inc and self.upper_inc:
            return f"genau {self.lower}"
        parts = []
        if self.lower is not None:
            parts.append(f"{'≥' if self.lower_inc else '>'} {self.lower}")
        if self.upper is not None:
            parts.append(f"{'≤' if self.upper_inc else '<'} {self.upper}")
        return " und ".join(parts) or "beliebig"


class MavenRange:
    """VersionRange.createFromVersionSpec + containsVersion (maven-artifact 3.8.5).

    Eine nackte Version ("1.2") ist in Maven nur eine *Empfehlung* und erlaubt jede Version.
    """

    def __init__(self, spec: str):
        self.spec = spec
        self.restrictions: list[_Restriction] = []
        self.recommended: MavenVersion | None = None
        process = spec
        upper_bound = None
        lower_bound = None
        while process.startswith("[") or process.startswith("("):
            i1 = process.find(")")
            i2 = process.find("]")
            idx = i2
            if (i2 < 0 or i1 < i2) and i1 >= 0:
                idx = i1
            if idx < 0:
                raise InvalidRange(f"Unbalanced range {spec}")
            r = self._parse_restriction(process[: idx + 1])
            if lower_bound is None:
                lower_bound = r.lower
            if upper_bound is not None:
                if r.lower is None or r.lower.compare(upper_bound) < 0:
                    raise InvalidRange(f"Ranges overlap {spec}")
            self.restrictions.append(r)
            upper_bound = r.upper
            process = process[idx + 1 :].strip()
            if process.startswith(","):
                process = process[1:].strip()
        if process:
            if self.restrictions:
                raise InvalidRange(f"Only fully-qualified sets allowed in multiple set scenario: {spec}")
            self.recommended = MavenVersion(process)
            self.restrictions.append(_Restriction(None, False, None, False))

    @staticmethod
    def _parse_restriction(spec: str) -> _Restriction:
        lower_inc = spec.startswith("[")
        upper_inc = spec.endswith("]")
        process = spec[1:-1].strip()
        idx = process.find(",")
        if idx < 0:
            if not lower_inc or not upper_inc:
                raise InvalidRange(f"Single version must be surrounded by []: {spec}")
            v = MavenVersion(process)
            return _Restriction(v, lower_inc, v, upper_inc)
        lo = process[:idx].strip()
        hi = process[idx + 1 :].strip()
        if lo == hi:
            raise InvalidRange(f"Range cannot have identical boundaries: {spec}")
        lower = MavenVersion(lo) if lo else None
        upper = MavenVersion(hi) if hi else None
        if hi and "," in hi:
            raise InvalidRange(f"Invalid version range {spec}")
        if lower is not None and upper is not None and upper.compare(lower) < 0:
            raise InvalidRange(f"Range defies version ordering: {spec}")
        return _Restriction(lower, lower_inc, upper, upper_inc)

    def contains(self, v: MavenVersion | str) -> bool:
        if isinstance(v, str):
            v = MavenVersion(v)
        return any(r.contains(v) for r in self.restrictions)

    def is_unbounded(self) -> bool:
        return all(r.lower is None and r.upper is None for r in self.restrictions)

    def describe(self) -> str:
        if self.is_unbounded():
            return "beliebig"
        return " oder ".join(r.describe() for r in self.restrictions)

    def lower_violated(self, v: MavenVersion) -> bool:
        """True, wenn v unter allen Untergrenzen liegt (Abhängigkeit zu alt)."""
        lowers = [r for r in self.restrictions if r.lower is not None]
        if not lowers or len(lowers) != len(self.restrictions):
            return False
        return all((r.lower.compare(v) > 0) or (r.lower.compare(v) == 0 and not r.lower_inc) for r in lowers)

    def __repr__(self):
        return f"MavenRange({self.spec!r})"


# ---------------------------------------------------------------------------
# Fabric SemanticVersion + VersionPredicate (fabric-loader 0.18.2, 1:1 nachgebaut)
# ---------------------------------------------------------------------------

_DOT_SEPARATED_ID = re.compile(r"(|[-0-9A-Za-z]+(\.[-0-9A-Za-z]+)*)\Z")
_UNSIGNED_INT = re.compile(r"(0|[1-9][0-9]*)\Z")
WILDCARD = -(2**31)  # COMPONENT_WILDCARD = Integer.MIN_VALUE
_INT_MAX = 2**31 - 1


class FabricVersionError(ValueError):
    pass


def _java_parse_int(s: str) -> int:
    """Integer.parseInt für ASCII-Eingaben."""
    if not re.fullmatch(r"[+-]?[0-9]+", s):
        raise FabricVersionError(f"Could not parse version number component '{s}'")
    v = int(s)
    if v > _INT_MAX or v < -(2**31):
        raise FabricVersionError(f"Could not parse version number component '{s}'")
    return v


@functools.total_ordering
class FabricVersion:
    """SemanticVersionImpl, oder StringVersion falls nicht semver-parsbar (semantic=False)."""

    __slots__ = ("raw", "components", "prerelease", "build", "semantic")

    def __init__(self, raw: str, store_x: bool = False):
        self.raw = raw
        self.semantic = True
        self.components: list[int] = []
        self.prerelease: str | None = None
        self.build: str | None = None
        if not raw:
            raise FabricVersionError("Version must be a non-empty string!")
        try:
            self._parse(raw, store_x)
        except FabricVersionError:
            self.semantic = False
            self.components, self.prerelease, self.build = [], None, None

    @classmethod
    def from_parts(cls, components: list[int], prerelease: str | None, build: str | None) -> "FabricVersion":
        v = cls.__new__(cls)
        v.raw = ".".join(str(c) for c in components) + (f"-{prerelease}" if prerelease else "")
        v.semantic = True
        v.components, v.prerelease, v.build = list(components), prerelease, build
        return v

    def _parse(self, version: str, store_x: bool):
        d = version.find("+")
        if d >= 0:
            self.build = version[d + 1 :]
            version = version[:d]
        d = version.find("-")
        if d >= 0:
            self.prerelease = version[d + 1 :]
            version = version[:d]
        if self.prerelease is not None and not _DOT_SEPARATED_ID.match(self.prerelease):
            raise FabricVersionError("Invalid prerelease string")
        if version.endswith("."):
            raise FabricVersionError("Negative version number component found!")
        if version.startswith("."):
            raise FabricVersionError("Missing version component!")
        parts = version.split(".")
        while parts and parts[-1] == "":  # Java String.split entfernt leere Enden
            parts.pop()
        if not parts:
            raise FabricVersionError("Did not provide version numbers!")
        comps: list[int] = []
        first_wild = -1
        for i, p in enumerate(parts):
            if store_x:
                if p in ("x", "X", "*"):
                    if self.prerelease is not None:
                        raise FabricVersionError("Pre-release versions are not allowed to use X-ranges!")
                    comps.append(WILDCARD)
                    if first_wild < 0:
                        first_wild = i
                    continue
                if i > 0 and comps[i - 1] == WILDCARD:
                    raise FabricVersionError("Interjacent wildcard (1.x.2) are disallowed!")
            if not p.strip():
                raise FabricVersionError("Missing version number component!")
            v = _java_parse_int(p)
            if v < 0:
                raise FabricVersionError("Negative version number component")
            comps.append(v)
        if store_x and len(comps) == 1 and comps[0] == WILDCARD:
            raise FabricVersionError("Versions of form 'x' or 'X' not allowed!")
        if first_wild > 0 and len(comps) > first_wild + 1:
            comps = comps[: first_wild + 1]
        self.components = comps

    def comp(self, i: int) -> int:
        if i < len(self.components):
            return self.components[i]
        return WILDCARD if self.components[-1] == WILDCARD else 0

    def has_wildcard(self) -> bool:
        return any(c < 0 for c in self.components)

    def compare(self, other: "FabricVersion") -> int:
        if not self.semantic or not other.semantic:
            return _java_str_cmp(self.raw, other.raw)
        for i in range(max(len(self.components), len(other.components))):
            a, b = self.comp(i), other.comp(i)
            if a == WILDCARD or b == WILDCARD:
                continue
            if a != b:
                return -1 if a < b else 1
        pa, pb = self.prerelease, other.prerelease
        if pa is None and pb is None:
            return 0
        if pa is not None and pb is not None:
            ta = [t for t in pa.split(".") if t]  # StringTokenizer überspringt leere Tokens
            tb = [t for t in pb.split(".") if t]
            for i, x in enumerate(ta):
                if i >= len(tb):
                    return 1
                y = tb[i]
                if _UNSIGNED_INT.match(x):
                    if _UNSIGNED_INT.match(y):
                        if len(x) != len(y):
                            return -1 if len(x) < len(y) else 1
                    else:
                        return -1
                elif _UNSIGNED_INT.match(y):
                    return 1
                c = _java_str_cmp(x, y)
                if c != 0:
                    return c
            return -1 if len(tb) > len(ta) else 0
        if pa is not None:
            return 0 if other.has_wildcard() else -1
        return 0 if self.has_wildcard() else 1

    def __eq__(self, other):
        return isinstance(other, FabricVersion) and self.compare(other) == 0

    def __lt__(self, other):
        return self.compare(other) < 0

    def __hash__(self):
        return hash(self.raw)

    def __str__(self):
        return self.raw

    def __repr__(self):
        return f"FabricVersion({self.raw!r})"


# (Zeichen, minInclusive, maxInclusive) – Reihenfolge wie im Enum (längster Match zuerst)
_OPS = [(">=", True, False), ("<=", False, True), (">", False, False), ("<", False, False),
        ("=", True, True), ("~", True, False), ("^", True, False)]


class _Term:
    def __init__(self, op: str, ver: FabricVersion):
        self.op, self.ver = op, ver
        self.min_inc, self.max_inc = next((a, b) for o, a, b in _OPS if o == op)

    def test(self, v: FabricVersion) -> bool:
        t = self.ver
        if not (v.semantic and t.semantic):
            if self.min_inc or self.max_inc:
                return v.raw == t.raw
            return False
        c = v.compare(t)
        op = self.op
        if op == ">=":
            return c >= 0
        if op == "<=":
            return c <= 0
        if op == ">":
            return c > 0
        if op == "<":
            return c < 0
        if op == "=":
            return c == 0
        if op == "~":
            return c >= 0 and v.comp(0) == t.comp(0) and v.comp(1) == t.comp(1)
        if op == "^":
            return c >= 0 and v.comp(0) == t.comp(0)
        raise AssertionError(op)

    def __str__(self):
        return f"{self.op}{self.ver}"


class FabricPredicate:
    """VersionPredicateParser.parse: durch Leerzeichen getrennte Terme, alle müssen passen."""

    def __init__(self, spec: str):
        self.spec = spec
        self.terms: list[_Term] = []
        for s in spec.split(" "):
            s = s.strip()
            if not s or s == "*":
                continue
            op = "="
            for o, _a, _b in _OPS:
                if s.startswith(o):
                    op = o
                    s = s[len(o):]
                    break
            ver = FabricVersion(s, store_x=True)
            if ver.semantic:
                if ver.has_wildcard():
                    if op != "=":
                        raise FabricVersionError(f"Invalid predicate: {spec}, wildcard needs '='")
                    n = len(ver.components)
                    op = "^" if n == 2 else "~"
                    ver = FabricVersion.from_parts([ver.comp(i) for i in range(n - 1)], "", ver.build)
            else:
                mi, ma = next((a, b) for o, a, b in _OPS if o == op)
                if not mi and not ma:
                    raise FabricVersionError(f"Invalid predicate: {spec}, non-semver with exclusive bound")
                op = "="
            self.terms.append(_Term(op, ver))

    def test(self, v: FabricVersion | str) -> bool:
        if isinstance(v, str):
            v = FabricVersion(v)
        return all(t.test(v) for t in self.terms)

    def __str__(self):
        return self.spec


class FabricRange:
    """Wert eines depends-Eintrags: String oder Liste (ODER). Leere Liste passt auf nichts."""

    def __init__(self, value):
        if isinstance(value, str):
            value = [value]
        self.specs = [str(x) for x in value]
        self.preds = [FabricPredicate(s) for s in self.specs]

    def contains(self, v: FabricVersion | str) -> bool:
        if isinstance(v, str):
            v = FabricVersion(v)
        return any(p.test(v) for p in self.preds)

    def is_unbounded(self) -> bool:
        return any(not p.terms for p in self.preds)

    def describe(self) -> str:
        if self.is_unbounded():
            return "beliebig"
        return " oder ".join(self.specs) if self.specs else "(keine Version erlaubt)"

    def lower_violated(self, v: FabricVersion) -> bool:
        """True, wenn v in jedem ODER-Zweig an einer Untergrenze scheitert (zu alt)."""
        if not self.preds:
            return False
        for p in self.preds:
            too_old = False
            for t in p.terms:
                if t.op in (">=", ">", "~", "^", "=") and v.semantic and t.ver.semantic and v.compare(t.ver) < 0:
                    too_old = True
            if not too_old:
                return False
        return True


# ---------------------------------------------------------------------------
# Gemeinsame Schnittstelle
# ---------------------------------------------------------------------------

def parse_version(kind: str, raw: str):
    """kind: 'maven' (Forge/NeoForge) oder 'fabric'."""
    return FabricVersion(raw) if kind == "fabric" else MavenVersion(raw)


def parse_range(kind: str, spec):
    if kind == "fabric":
        return FabricRange(spec)
    return MavenRange(spec.strip() if isinstance(spec, str) else "")
