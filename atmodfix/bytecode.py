"""Minimaler Class-File-Leser: Methodenreferenzen aus dem Konstantenpool."""
from __future__ import annotations

import struct


def method_refs(data: bytes) -> list[tuple[str, str]]:
    """(Klasse, Methode) aller Methodenreferenzen (Methodref/InterfaceMethodref) einer .class-Datei."""
    if len(data) < 10 or data[:4] != b"\xca\xfe\xba\xbe":
        return []
    try:
        n = struct.unpack(">H", data[8:10])[0]
        i, k = 10, 1
        utf: dict[int, str] = {}
        cls: dict[int, int] = {}
        nat: dict[int, int] = {}
        meth: list[tuple[int, int]] = []
        while k < n:
            t = data[i]
            if t == 1:
                ln = struct.unpack(">H", data[i + 1:i + 3])[0]
                utf[k] = data[i + 3:i + 3 + ln].decode("utf-8", "replace")
                i += 3 + ln
            elif t == 7:
                cls[k] = struct.unpack(">H", data[i + 1:i + 3])[0]
                i += 3
            elif t == 12:
                nat[k] = struct.unpack(">H", data[i + 1:i + 3])[0]
                i += 5
            elif t in (10, 11):
                meth.append(struct.unpack(">HH", data[i + 1:i + 5]))
                i += 5
            elif t in (8, 16, 19, 20):
                i += 3
            elif t in (3, 4, 9, 17, 18):
                i += 5
            elif t in (5, 6):
                i += 9
                k += 1
            elif t == 15:
                i += 4
            else:
                return []
            k += 1
        return [(utf.get(cls.get(c, -1), ""), utf.get(nat.get(nt, -1), "")) for c, nt in meth]
    except (struct.error, IndexError):
        return []


_SKIP = {"<init>", "<clinit>", "values", "valueOf", "ordinal", "name", "equals", "hashCode", "toString", "getClass",
         "compareTo"}


def vanilla_ref_counts(classes) -> tuple[int, int]:
    """(SRG-Aufrufe, Aufrufe mit Klarnamen) auf Mojang-benannte Vanilla-Klassen (net/minecraft/..., ohne class_NNNN)."""
    srg = named = 0
    for data in classes:
        if b"net/minecraft/" not in data:
            continue
        for c, m in method_refs(data):
            if not c.startswith("net/minecraft/") or c.startswith("net/minecraftforge/") or "/class_" in c:
                continue
            if m.startswith("m_") and m.endswith("_"):
                srg += 1
            elif m not in _SKIP and not m.startswith(("method_", "comp_", "lambda$")):
                named += 1
    return srg, named
