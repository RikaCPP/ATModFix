# atmodfix

Findet und repariert Mod-Abhängigkeitsprobleme in ATLauncher-Instanzen (Forge, NeoForge, Fabric).

> **Hinweis:** Dieses Projekt wurde von einer KI geschrieben (Claude von Anthropic, über den Hermes Agent) –
> Code, Tests und Dokumentation. Geprüft wurde es mit den unten beschriebenen Tests und an echten Instanzen,
> trotzdem gilt: vor dem Anwenden einer Reparatur den Plan lesen; Sicherungen legt das Tool selbst an.

## Installation

Python ≥ 3.11, nur Standardbibliothek. Linux (liest `/proc`, um den laufenden ATLauncher zu finden).

```
git clone https://github.com/RikaCPP/ATModFix.git
cd ATModFix
python3 -m atmodfix liste
```

Optional als Befehl `atmodfix` (z. B. `~/.local/bin/atmodfix`):

```sh
#!/bin/sh
PYTHONPATH="$HOME/ATModFix" exec python3 -m atmodfix "$@"
```

## Benutzung

```
atmodfix liste                              # Installationen + Instanzen (nimmt automatisch den laufenden ATLauncher)
atmodfix pruefen DSDungeons                 # prüfen, ändert nichts (+ Auswertung des letzten Starts)
atmodfix reparieren DSDungeons              # Plan anzeigen, ändert nichts
atmodfix reparieren DSDungeons --anwenden   # Plan ausführen (mit Rückfrage, Sicherung)
atmodfix reparieren DSDungeons --absturz    # zusätzlich Ursache des letzten Absturzes beheben
atmodfix absturz DSDungeons                 # letzten Start/Absturz erklären
atmodfix rueckgaengig DSDungeons            # letzte Reparatur zurücknehmen (--liste zeigt Sicherungen)
```

Instanznamen dürfen abgekürzt werden (`atmodfix pruefen dung`). Mit `--atl-dir PFAD` lässt sich eine andere
ATLauncher-Installation wählen; ohne Angabe wird die gerade laufende benutzt, sonst die Flatpak-Installation.

Nach einer Reparatur in ATLauncher bei der Instanz einmal **Edit Mods** öffnen. Der Launcher gleicht dann seine
Mod-Liste mit dem `mods`-Ordner ab (neue Dateien rein, entfernte raus). `instance.json` wird von atmodfix nie verändert.

## Was geprüft wird

Die Prüfung bildet die echten Loader nach:

- **Forge/NeoForge**: `mods.toml`/`neoforge.mods.toml`, Pflicht- und optionale Abhängigkeiten (optionale müssen passen,
  wenn installiert), `side`, `${file.jarVersion}`, eingebettete Mods (JarJar), Auswahl der neuesten Datei pro Mod-ID,
  doppelte Mod-IDs, `loaderVersion`, Forge-1.20.1-Sonderregel (47.1.79), `0.0NONE`.
- **Fabric/Quilt**: `depends`/`recommends`/`breaks`/`conflicts`, `provides`, eingebettete Jars, Fabric-SemVer.
- Mods für falsche Minecraft-Version, falschen Loader, Dateien ohne Mod-Metadaten.

Die Versionslogik ist gegen die Originalbibliotheken geprüft (maven-artifact 3.8.5, fabric-loader 0.18.2), die
Analyse gegen 70 echte Forge-Starts aus den Logs.

## Wie repariert wird

Für jedes Problem sucht der Resolver auf Modrinth passende Versionen (gleiche MC-Version und Loader, Release vor Beta),
lädt Kandidaten (SHA-512-geprüft, Cache in `~/.cache/atmodfix`) und liest ihre echten Metadaten. Eine Änderung wird
nur übernommen, wenn die vollständige Analyse danach das Problem nicht mehr zeigt und keine fremde Mod neu kaputtgeht.
Folgeabhängigkeiten werden in weiteren Runden aufgelöst.

- Abhängigkeit **zu alt** → Abhängigkeit aktualisieren (sonst die anfragende Mod ändern)
- Abhängigkeit **zu neu** → anfragende Mod aktualisieren (sonst Abhängigkeit herabstufen)
- Abhängigkeit **fehlt** → aus `disabledmods` reaktivieren oder von Modrinth hinzufügen
- **falsche MC-Version** → passende Version der Mod
- **doppelte Datei** → ältere Kopie entfernen (wird von Forge ohnehin ignoriert)
- **Loader zu alt** → nur Hinweis (Forge-Version in ATLauncher ändern)
- **Laufzeit-Absturz** (`--absturz`): verdächtige Mod aus Stacktrace/Crash-Report; zurück auf die Version vom letzten
  funktionierenden Start (aus dem ATLauncher-Download-Cache), sonst neuere stabile Version, sonst deaktivieren
  (nur wenn keine andere Mod sie braucht).

## Sicherheit

- Ersetzte/entfernte Jars werden nach `~/ATLauncher-Backups/atmodfix/<Instanz>/<Zeit>/entfernt/` verschoben, nie gelöscht.
  `manifest.json` protokolliert jeden Schritt; `rueckgaengig` stellt den Zustand exakt wieder her.
- Vor dem Anwenden: Abbruch, wenn Minecraft mit der Instanz läuft oder sich eine Datei seit der Planung geändert hat.
- Fehler mitten im Anwenden → automatisches Zurückrollen.

## Tests

```
python3 -m unittest tests.test_unit                     # synthetische Jars
python3 -m unittest tests.test_versions_differential    # gegen Original-Java-Bibliotheken (braucht JDK)
python3 -m unittest tests.test_crash_history            # gegen echte Forge-Starts aus den Logs
python3 -m unittest tests.test_e2e                      # 10 Szenarien auf KOPIEN der Instanzen (Netz nötig)
```

## Lizenz

MIT – siehe [LICENSE](LICENSE).
