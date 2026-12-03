# cad2step

Wandelt **3D-Volumenkörper aus DXF/DWG** (z. B. aus ZWCAD oder AutoCAD) in **STEP-Dateien** um –
auch dann, wenn FreeCAD & Co. nur eine leere Datei liefern.

![Anleitung: DXF auf cad2step.bat ziehen](docs/anleitung.gif)

## Warum ist die STEP-Datei sonst leer?

3D-Körper (`3DSOLID`, `BODY`, `REGION`, `SURFACE`) werden in DWG/DXF nicht als Linien oder Flächen
gespeichert, sondern als eingebetteter Datenblock des Geometrie-Kerns **ACIS**. Seit DXF 2013 liegt
dieser Block binär (SAB) in einem eigenen Abschnitt der Datei.

- FreeCAD liest aus DXF nur 2D-/einfache Objekte und überspringt die Körper → leere STEP-Datei.
- `ezdxf` kann den Block öffnen, aber nicht nach STEP umrechnen (und scheitert an der Art, wie ZWCAD
  die Lage-Transformation speichert).

`cad2step` liest die ACIS-Daten selbst, baut daraus mit **OpenCascade** echte B-Rep-Volumenkörper und
schreibt eine STEP-Datei (AP214, Einheit mm, ein benanntes Teil pro Körper).

## Benutzung (Windows)

1. `cad2step.bat` und `cad2step.py` in **denselben Ordner** legen.
2. Eine `.dxf`, `.dwg` oder `.sat` mit der Maus **auf `cad2step.bat` ziehen**.
3. Die STEP-Datei entsteht neben der Ausgangsdatei.

Beim ersten Start fragt die Bat, ob fehlende Komponenten installiert werden sollen:

| Fehlt | Was passiert bei „J“ |
|---|---|
| Python | Python 3.12 wird per `winget` installiert (nur für den Benutzer) |
| Python-Pakete | `pip install ezdxf cadquery-ocp` |
| ODA File Converter (nur für DWG) | Installation per `winget` (Freeware der Open Design Alliance) |

Vorher in ZWCAD/AutoCAD **speichern** – umgewandelt wird der gespeicherte Stand.

### Kommandozeile

```
python -m pip install -r requirements.txt
python cad2step.py zeichnung.dxf                 # -> zeichnung.step
python cad2step.py zeichnung.dwg -o teil.step    # DWG braucht den ODA File Converter
python cad2step.py export.sat                    # SAT, z. B. aus dem CAD-Befehl ACISOUT
python cad2step.py zeichnung.dxf --scale 25.4    # Einheiten-Faktor nach mm erzwingen
```

## Unterstützt

- Eingabe: DXF (ASCII/binär, ACIS als SAT oder SAB), DWG (über ODA File Converter), SAT/SAB
- Körper im Modellbereich und in Blöcken (`INSERT`, auch verschachtelt)
- Flächen: Ebene, Zylinder (auch elliptisch), Kegel, Kugel, Torus, B-Spline (best effort)
- Verrundungen mit konstantem Radius („rolling ball“), für die ACIS keine Fläche speichert:
  werden als Rohrfläche um die Kugelmittelpunktsbahn neu aufgebaut
- Kanten: Gerade, Kreis, Ellipse, B-Spline, auch umgekehrt laufende und geteilte
  (`{ ref n }`) Kurven
- Genäherte ACIS-Übergangskurven werden bis 0,5 mm Abweichung toleriert
- Lässt sich eine einzelne Fläche nicht erzeugen, wird der Körper ohne sie exportiert
  (mit Warnung) statt ganz zu fehlen
- Einheiten aus `$INSUNITS` (mm, cm, m, Zoll, Fuß)

## Grenzen

- Freiform-/Spline-Flächen werden nach bestem Bemühen gelesen. Passt eine Fläche nicht, wird sie aus
  den Randkanten angenähert und eine Warnung ausgegeben.
- `.dwl` / `.dwl2` sind nur Sperrdateien des CAD-Programms und enthalten keine Geometrie.

## Abhängigkeiten

- [ezdxf](https://github.com/mozman/ezdxf) – DXF lesen, ACIS-Daten entpacken
- [cadquery-ocp](https://github.com/CadQuery/OCP) – OpenCascade für Python, STEP schreiben
- optional [ODA File Converter](https://www.opendesign.com/guestfiles/oda_file_converter) – DWG → DXF
