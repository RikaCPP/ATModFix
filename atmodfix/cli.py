"""Kommandozeile: atmodfix liste | pruefen | reparieren | rueckgaengig | absturz"""
from __future__ import annotations

import argparse
import sys
import textwrap

from . import __version__
from .analyze import ERROR, INFO, WARNING, analyze, loader_display
from .apply import ApplyError, apply_plan, list_backups, undo
from .instance import Instance, choose_launcher_dir, find_instance, find_launcher_dirs, list_instances
from .modrinth import Modrinth, SourceError
from .resolver import Resolver

USE_COLOR = sys.stdout.isatty()


def c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if USE_COLOR else s


ICON = {ERROR: c("31;1", "FEHLER  "), WARNING: c("33;1", "WARNUNG "), INFO: c("36", "HINWEIS ")}


def wrap(s: str, indent: str = "          ") -> str:
    return textwrap.fill(s, width=110, subsequent_indent=indent, break_long_words=False, break_on_hyphens=False)


def header(inst: Instance, ld) -> None:
    print(c("1", f"Instanz: {inst.name}") + f"  ({inst.root})")
    print(f"  Minecraft {inst.mc_version}, {loader_display(inst)} {inst.loader_version}"
          + (f", Java {inst.java_version}" if inst.java_version else ""))


def cmd_liste(args) -> int:
    dirs = find_launcher_dirs()
    if not dirs:
        print("Keine ATLauncher-Installation gefunden.")
        return 1
    chosen = choose_launcher_dir(args.atl_dir)
    print(c("1", "ATLauncher-Installationen:"))
    for d in dirs:
        mark = c("32;1", " ← wird benutzt") if d.path == chosen.path else ""
        print(f"  {d.path}  [{d.how}]{mark}")
    print()
    print(c("1", f"Instanzen in {chosen.path}:"))
    for inst in list_instances(chosen):
        n = len(inst.enabled_jars())
        print(f"  {inst.root.name:32} MC {inst.mc_version:8} {loader_display(inst):9} {inst.loader_version:12} {n:4} Mods")
    return 0


def _analysis(inst: Instance):
    return analyze(inst, inst.read_jars(), other_files=inst.other_mod_files())


def print_problems(problems, show_info: bool):
    shown = 0
    for p in problems:
        if p.severity == INFO and not show_info:
            continue
        print(ICON[p.severity] + wrap(p.message))
        shown += 1
    return shown


def cmd_pruefen(args) -> int:
    ld = choose_launcher_dir(args.atl_dir)
    inst = find_instance(ld, args.instanz)
    header(inst, ld)
    a = _analysis(inst)
    print(f"  {len(a.active)} Mods aktiv ({len(inst.enabled_jars())} Jars im mods-Ordner)\n")
    n = print_problems(a.problems, args.alle)
    infos = sum(1 for p in a.problems if p.severity == INFO)
    if not n:
        print(c("32;1", "Keine Abhängigkeitsprobleme gefunden."))
    print()
    print(f"{len(a.errors)} Fehler, {len(a.warnings)} Warnungen"
          + (f", {infos} Hinweise (mit --alle anzeigen)" if infos and not args.alle else ""))
    if a.errors:
        print(f"Reparaturvorschlag: atmodfix reparieren {inst.root.name}")
    if not args.ohne_absturz:
        from .crash import last_crash
        cr = last_crash(inst)
        if cr is not None and cr.relevant:
            print()
            cr.print_summary(c, wrap)
    return 1 if a.errors else 0


def _make_plan(args, inst):
    src = Modrinth(offline=args.offline, log=lambda s: print(c("2", s)))
    res = Resolver(inst, src, log=lambda s: print(c("2", s)), max_downloads=args.max_downloads)
    jars = inst.read_jars()
    pre, notes = [], []
    if getattr(args, "absturz", False):
        from .crash import last_crash
        cr = last_crash(inst)
        if cr is None or cr.outcome != "runtime":
            print("Der letzte Start ist nicht mit einem Laufzeitfehler abgestürzt – nichts für --absturz zu tun.")
        elif not cr.suspects:
            print("Absturz gefunden, aber keine verdächtige Mod erkennbar (Details: atmodfix absturz).")
        else:
            cr.print_summary(c, wrap)
            pre, notes = res.crash_actions(cr, jars)
    print(c("2", "Suche Lösungen (Modrinth) …"))
    plan = res.plan(jars, inst.read_jars(disabled=True), pre=pre)
    plan.manual[:0] = notes
    return plan, src


def print_plan(plan) -> None:
    print()
    if plan.actions:
        print(c("1", "Geplante Änderungen:"))
        for a in plan.actions:
            print("  " + c("32", a.describe()))
            print("      " + wrap("Grund: " + a.reason, "      "))
            if a.new is not None:
                print("      Quelle: " + a.new.page)
    else:
        print("Keine automatischen Änderungen möglich oder nötig.")
    rest = plan.after.errors
    new = plan.new_errors
    print()
    if new:
        print(c("31;1", f"ACHTUNG: Dieser Plan würde {len(new)} neue(n) Fehler verursachen:"))
        print_problems(new, False)
        print()
        rest = [p for p in rest if p not in new]
    if rest:
        print(c("31;1", f"Danach bleiben {len(rest)} Fehler:"))
        print_problems(rest, False)
    elif plan.before.errors:
        print(c("32;1", f"Danach: keine Abhängigkeitsfehler mehr (vorher {len(plan.before.errors)})."))
    if plan.manual:
        print()
        print(c("1", "Von Hand zu erledigen:"))
        for h in plan.manual:
            print("  • " + wrap(h, "    "))


def cmd_reparieren(args) -> int:
    ld = choose_launcher_dir(args.atl_dir)
    inst = find_instance(ld, args.instanz)
    header(inst, ld)
    try:
        plan, src = _make_plan(args, inst)
    except SourceError as e:
        print(c("31;1", f"Modrinth-Fehler: {e}"))
        return 2
    print_plan(plan)
    print(c("2", f"\n({src.requests} Modrinth-Anfragen, {src.downloads} Downloads)"))
    if not plan.actions:
        return 1 if plan.after.errors else 0
    if plan.new_errors and args.anwenden and not args.trotzdem:
        print(c("31;1", "\nNicht angewendet, weil der Plan neue Fehler verursachen würde. "
                        "Mit --trotzdem trotzdem ausführen."))
        return 2
    if not args.anwenden:
        extra = " --absturz" if getattr(args, "absturz", False) else ""
        print(f"\nNichts wurde verändert. Zum Ausführen: atmodfix reparieren {inst.root.name}{extra} --anwenden")
        return 0
    if not args.ja:
        ans = input("\nÄnderungen jetzt anwenden? Alte Dateien werden gesichert. [j/N] ").strip().lower()
        if ans not in ("j", "ja", "y", "yes"):
            print("Abgebrochen, nichts verändert.")
            return 1
    try:
        bdir = apply_plan(plan, inst, log=print)
    except ApplyError as e:
        print(c("31;1", f"Nicht angewendet: {e}"))
        return 2
    except OSError as e:
        print(c("31;1", f"Dateifehler beim Anwenden: {e}. Alle bereits erledigten Schritte wurden zurückgerollt."))
        return 2
    print(c("32;1", "\nAngewendet.") + f" Sicherung: {bdir}")
    after = _analysis(inst)
    print(f"Prüfung danach: {len(after.errors)} Fehler, {len(after.warnings)} Warnungen.")
    print("Rückgängig machen mit: atmodfix rueckgaengig " + inst.root.name)
    print(wrap("Tipp: In ATLauncher bei der Instanz einmal „Edit Mods“ öffnen – dann übernimmt der Launcher "
               "die geänderten Dateien in seine Mod-Liste.", ""))
    return 0 if not after.errors else 1


def cmd_rueckgaengig(args) -> int:
    ld = choose_launcher_dir(args.atl_dir)
    inst = find_instance(ld, args.instanz)
    if args.liste:
        bks = list_backups(inst)
        if not bks:
            print("Keine Sicherungen vorhanden.")
        for d, data in bks:
            steps = data.get("schritte", [])
            print(f"  {d.name}  [{data.get('status')}]  {len(steps)} Schritte  ({d})")
        return 0
    try:
        bdir = undo(inst, args.sicherung, log=print)
    except (ApplyError, OSError) as e:
        print(c("31;1", str(e)))
        return 2
    import json as _json
    hints = _json.loads((bdir / "manifest.json").read_text()).get("rueckgaengig_hinweise") or []
    if hints:
        print(c("33;1", "Teilweise rückgängig gemacht – bitte prüfen:") + f" ({bdir})")
        for h in hints:
            print("  • " + h)
    else:
        print(c("32;1", "Rückgängig gemacht.") + f" ({bdir.name})")
    after = _analysis(inst)
    print(f"Prüfung danach: {len(after.errors)} Fehler, {len(after.warnings)} Warnungen.")
    return 1 if hints else 0


def cmd_absturz(args) -> int:
    from .crash import last_crash
    ld = choose_launcher_dir(args.atl_dir)
    inst = find_instance(ld, args.instanz)
    header(inst, ld)
    cr = last_crash(inst)
    if cr is None:
        print("Kein Log und kein Crash-Report gefunden.")
        return 0
    cr.print_summary(c, wrap, verbose=True)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="atmodfix", description="Findet und repariert Mod-Abhängigkeitsprobleme in ATLauncher-Instanzen.")
    ap.add_argument("--version", action="version", version=f"atmodfix {__version__}")
    ap.add_argument("--atl-dir", help="ATLauncher-Datenordner (Standard: der gerade laufende Launcher)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("liste", aliases=["list"], help="Installationen und Instanzen anzeigen")
    s.set_defaults(func=cmd_liste)

    s = sub.add_parser("pruefen", aliases=["prüfen", "check"], help="Instanz prüfen (ändert nichts)")
    s.add_argument("instanz")
    s.add_argument("--alle", action="store_true", help="auch Hinweise anzeigen")
    s.add_argument("--ohne-absturz", action="store_true", help="letzten Absturz nicht auswerten")
    s.set_defaults(func=cmd_pruefen)

    s = sub.add_parser("reparieren", aliases=["fix"], help="Reparatur planen (und mit --anwenden ausführen)")
    s.add_argument("instanz")
    s.add_argument("--anwenden", action="store_true", help="Plan wirklich ausführen")
    s.add_argument("-j", "--ja", action="store_true", help="ohne Rückfrage anwenden")
    s.add_argument("--offline", action="store_true", help="nur Modrinth-Cache benutzen")
    s.add_argument("--max-downloads", type=int, default=80)
    s.add_argument("--absturz", action="store_true", help="auch die Ursache des letzten Absturzes beheben")
    s.add_argument("--trotzdem", action="store_true", help="auch anwenden, wenn der Plan neue Fehler verursacht")
    s.set_defaults(func=cmd_reparieren)

    s = sub.add_parser("rueckgaengig", aliases=["rückgängig", "undo"], help="letzte Reparatur rückgängig machen")
    s.add_argument("instanz")
    s.add_argument("--sicherung", help="bestimmte Sicherung (Ordnername)")
    s.add_argument("--liste", action="store_true", help="Sicherungen auflisten")
    s.set_defaults(func=cmd_rueckgaengig)

    s = sub.add_parser("absturz", aliases=["crash"], help="letzten Absturz erklären")
    s.add_argument("instanz")
    s.set_defaults(func=cmd_absturz)

    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\nAbgebrochen.")
        return 130
