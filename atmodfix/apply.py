"""Plan anwenden (mit Sicherung und automatischem Zurückrollen) und rückgängig machen."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path

from .instance import Instance, minecraft_running_in
from .resolver import Plan

BACKUP_ROOT = Path(os.environ.get("ATMODFIX_BACKUPS", Path.home() / "ATLauncher-Backups/atmodfix"))


class ApplyError(RuntimeError):
    pass


def _sha1(p: Path) -> str:
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_atomic(src: Path, dst: Path):
    tmp = dst.with_name("." + dst.name + ".atmodfix-tmp")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dst)


def _write_manifest(path: Path, data: dict):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    os.replace(tmp, path)


def backup_dir_for(inst: Instance) -> Path:
    return BACKUP_ROOT / inst.root.name


def apply_plan(plan: Plan, inst: Instance, log=print) -> Path:
    if not plan.actions:
        raise ApplyError("Der Plan enthält keine Änderungen.")
    pids = minecraft_running_in(inst)
    if pids:
        raise ApplyError(f"Minecraft läuft gerade mit dieser Instanz (PID {', '.join(map(str, pids))}). Bitte zuerst beenden.")
    mods = inst.mods_dir
    mods.mkdir(exist_ok=True)

    # ---- Vorabprüfung: nichts hat sich seit der Planung verändert, keine Namenskollisionen ----
    leaving = set()
    for a in plan.actions:
        if a.kind in ("replace", "remove", "enable", "disable"):
            expected_dir = inst.disabled_dir if a.kind == "enable" else mods
            if a.old.path.parent.resolve() != expected_dir.resolve():
                raise ApplyError(f"{a.old.path} liegt nicht in {expected_dir.name}/ – Plan ist inkonsistent, nichts verändert.")
            if not a.old.path.is_file():
                raise ApplyError(f"{a.old.path} existiert nicht mehr – bitte neu planen.")
            if _sha1(a.old.path) != a.old.sha1:
                raise ApplyError(f"{a.old.path.name} wurde seit der Planung verändert – bitte neu planen.")
            if a.kind != "enable":
                leaving.add(a.old.path.name)
            if a.kind == "disable" and (inst.disabled_dir / a.old.path.name).exists():
                raise ApplyError(f"{a.old.path.name} liegt schon in disabledmods – bitte prüfen.")
    arriving = []
    for a in plan.actions:
        if a.kind in ("replace", "add"):
            name = a.new.filename
            arriving.append(name)
            if (mods / name).exists() and name not in leaving:
                raise ApplyError(f"{name} liegt schon im mods-Ordner (andere Datei) – bitte prüfen.")
        if a.kind == "enable":
            arriving.append(a.old.path.name)
            if (mods / a.old.path.name).exists():
                raise ApplyError(f"{a.old.path.name} liegt schon im mods-Ordner.")
    if len(arriving) != len(set(arriving)):
        raise ApplyError("Der Plan würde dieselbe Datei zweimal anlegen – bitte neu planen.")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = backup_dir_for(inst)
    bdir = base / stamp
    n = 1
    while bdir.exists():
        n += 1
        bdir = base / f"{stamp}-{n}"
    (bdir / "entfernt").mkdir(parents=True, exist_ok=False)
    manifest = {
        "instanz": str(inst.root),
        "erstellt": stamp,
        "status": "läuft",
        "vorher": sorted([[p.name, _sha1(p)] for p in inst.enabled_jars()]),
        "schritte": [],
    }
    mpath = bdir / "manifest.json"
    _write_manifest(mpath, manifest)

    done: list[dict] = []
    try:
        # erst alles Alte wegräumen, dann Neues hinlegen (Dateinamen können übereinstimmen)
        for a in plan.actions:
            if a.kind in ("replace", "remove"):
                dst = bdir / "entfernt" / a.old.path.name
                shutil.move(str(a.old.path), dst)
                step = {"art": "entfernt", "datei": a.old.path.name, "sha1": a.old.sha1, "grund": a.reason}
                done.append(step)
                manifest["schritte"].append(step)
                _write_manifest(mpath, manifest)
            elif a.kind == "disable":
                inst.disabled_dir.mkdir(exist_ok=True)
                shutil.move(str(a.old.path), inst.disabled_dir / a.old.path.name)
                step = {"art": "deaktiviert", "datei": a.old.path.name, "sha1": a.old.sha1, "grund": a.reason}
                done.append(step)
                manifest["schritte"].append(step)
                _write_manifest(mpath, manifest)
        for a in plan.actions:
            if a.kind in ("replace", "add"):
                dst = mods / a.new.filename
                _copy_atomic(a.new_jar.path, dst)
                if _sha1(dst) != a.new_jar.sha1:
                    raise ApplyError(f"{dst.name}: Prüfsumme nach dem Kopieren falsch")
                step = {"art": "hinzugefügt", "datei": dst.name, "sha1": a.new_jar.sha1, "quelle": a.new.page,
                        "ersetzt": a.old.path.name if a.old else None, "grund": a.reason}
            elif a.kind == "enable":
                dst = mods / a.old.path.name
                shutil.move(str(a.old.path), dst)
                step = {"art": "aktiviert", "datei": dst.name, "sha1": a.old.sha1, "grund": a.reason}
            else:
                continue
            done.append(step)
            manifest["schritte"].append(step)
            _write_manifest(mpath, manifest)
    except BaseException as e:
        log(f"Fehler beim Anwenden ({e}) – rolle zurück …")
        probs = _revert_steps(inst, bdir, list(reversed(done)), log)
        manifest["status"] = "zurückgerollt" if not probs else "zurückrollen unvollständig"
        manifest["rueckroll_hinweise"] = probs
        _write_manifest(mpath, manifest)
        if probs:
            raise ApplyError(f"Fehler beim Anwenden ({e}). Zurückrollen UNVOLLSTÄNDIG: " + "; ".join(probs)
                             + f" – Sicherung: {bdir}") from e
        raise
    manifest["status"] = "angewendet"
    manifest["nachher"] = sorted([[p.name, _sha1(p)] for p in inst.enabled_jars()])
    _write_manifest(mpath, manifest)
    return bdir


def _revert_steps(inst: Instance, bdir: Path, steps: list[dict], log) -> list[str]:
    problems = []
    mods = inst.mods_dir
    for s in steps:
        name = s["datei"]
        if s["art"] == "hinzugefügt":
            p = mods / name
            if p.exists():
                if _sha1(p) == s["sha1"]:
                    p.unlink()
                else:
                    keep = bdir / "konflikt"
                    keep.mkdir(exist_ok=True)
                    shutil.move(str(p), keep / name)
                    problems.append(f"{name} wurde inzwischen verändert – nach {keep} verschoben statt gelöscht")
        elif s["art"] == "entfernt":
            src = bdir / "entfernt" / name
            dst = mods / name
            if dst.exists():
                problems.append(f"{name} existiert bereits im mods-Ordner – Sicherung bleibt in {src}")
            elif src.exists():
                shutil.move(str(src), dst)
            else:
                problems.append(f"Sicherung von {name} fehlt")
        elif s["art"] == "deaktiviert":
            src = inst.disabled_dir / name
            dst = mods / name
            if src.exists() and not dst.exists():
                shutil.move(str(src), dst)
            else:
                problems.append(f"{name} konnte nicht aus disabledmods zurückgeholt werden")
        elif s["art"] == "aktiviert":
            src = mods / name
            inst.disabled_dir.mkdir(exist_ok=True)
            dst = inst.disabled_dir / name
            if src.exists() and not dst.exists():
                shutil.move(str(src), dst)
            else:
                problems.append(f"{name} konnte nicht nach disabledmods zurück")
    for pr in problems:
        log("  ! " + pr)
    return problems


def list_backups(inst: Instance) -> list[tuple[Path, dict]]:
    out = []
    base = backup_dir_for(inst)
    if not base.is_dir():
        return out
    for d in sorted(base.iterdir()):
        m = d / "manifest.json"
        if m.is_file():
            try:
                data = json.loads(m.read_text())
            except ValueError:
                continue
            if Path(data.get("instanz", "")) == inst.root:
                out.append((d, data))
    return out


def undo(inst: Instance, name: str | None = None, log=print) -> Path:
    pids = minecraft_running_in(inst)
    if pids:
        raise ApplyError(f"Minecraft läuft gerade mit dieser Instanz (PID {', '.join(map(str, pids))}). Bitte zuerst beenden.")
    backups = [b for b in list_backups(inst) if b[1].get("status") in ("angewendet", "läuft")]
    if name:
        backups = [b for b in backups if b[0].name == name]
    if not backups:
        raise ApplyError("Keine anwendbare Sicherung gefunden.")
    bdir, data = backups[-1]
    problems = _revert_steps(inst, bdir, list(reversed(data["schritte"])), log)
    data["status"] = "rückgängig gemacht" + (" (mit Hinweisen)" if problems else "")
    data["rueckgaengig_hinweise"] = problems
    _write_manifest(bdir / "manifest.json", data)
    return bdir
