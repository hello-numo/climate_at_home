# Web-Konfiguration für das 16×2-LCD am Arduino (Planung)

**Stand:** 11.10.2026 (Redesign: Präfix-Komposition, Schlafmodus, Auto-Wechsel)
**Beteiligte Dateien:**
- `programm.py` (dieser Ordner) – Konfiguration, Rendering, Web-UI (eigene Seite `#lcd`)
- `arduino/server.py` – bringt Seiten + Befehle ans Display
- `arduino/sketch_oct11a.ino` – zeigt an, schaltet Backlight

## Ziel

Auf einer eigenen Web-Seite (`#lcd`, erreichbar über Einstellungen → „LCD bearbeiten
öffnen“) lassen sich per **Drag & Drop** bis zu **3 Seiten** mit je **2 Zeilen** für
das 16×2-Zeichen-LCD zusammensetzen. Jede Zeile ist eine Kette von **Blöcken mit
frei tipmbarem Präfix** (z. B. Präfix `temp ` vor dem Block `temp` → `temp 19,2 C ^`).
Der Raspberry Pi rendert auf je **16 ASCII-Zeichen**; das Arduino macht keine
Berechnung – es zeigt Text, wechselt Seiten (Taster oder automatisch) und schaltet
das Backlight (inkl. Schlafmodus + Taster-Wecken).

## Architektur

```
Web-UI #lcd (Blöcke + Präfixe) → programm.py: "lcd_seiten", "lcd_wechsel", …
                                    │
                                    ▼
              /api/lcd  →  fertige 16-Zeichen-Zeilen + Befehle {iv, bl, schlaf}
                                    │
                                    ▼
              server.py: !iv/!bl-Befehle, dann #Frame → /dev/ttyACM0 (USB)
                                    │
                                    ▼
              Arduino: Strings speichern, Seite anzeigen, Taster/Auto-Wechsel,
                       Backlight an/aus, bei aus: Taster weckt 15 s
```

## Serielles Protokoll

Pro Sendung: erst **Befehlszeilen**, dann **ein Frame**; ASCII-only, `\n`-terminiert:

```
!iv=0            ← 0 = nur Taster, sonst Sekunden für Auto-Wechsel
!bl=1            ← Backlight 1 = an, 0 = aus
!sleep=0         ← Schlafmodus (1 = „:-)“ mit Uhrzeit, solange Licht aus)
!zeit=21:55      ← aktuelle Uhrzeit (Arduino hat keine eigene Uhr)
#temp 19,2 C ^   |rF 58 %          |JETZT LUFTEN!    |TP 13,4 C        |
 └─ Seite 1 ──────┘ └─ Seite 2 ──────┘
```

- Feld 1–8: je Seite 2 Zeilen à **exakt 16 Zeichen**, getrennt durch `|`,
  Frame beginnt mit `#`; alles andere verwirft der Sketch (Schutz vor Garbage)
- Pfeile als ASCII: `^` hoch, `v` runter, `-` unverändert; der Sketch ersetzt sie
  durch eigene HD44780-Zeichen (`createChar` 0/1/2)
- **ASCII-Pflicht**: `°`→``, `ü`→`ue`, `³`→`3` (siehe `lcd_text`/`_lcd_ascii`)
- Sofort-Sync zeigt zuerst kurz `#Laden ...` als Bestätigung, danach Befehle + Frame

## Block-Katalog (10 Blöcke)

Werte erscheinen **ohne Label**; was davorsteht, tippt man als Präfix in die UI
(höchstens 8 ASCII-Zeichen, Leerzeichen bleiben erhalten):

| id | LCD-Wert (Beispiel) | typisches Präfix | Quelle |
|---|---|---|---|
| `temp` | `19,2 C ^` | `temp ` | /api/aktuell, Trend letzte Stunde |
| `feuchte` | `58 %` | `rF ` | /api/aktuell |
| `abs` | `10,8 g/m3 v` | `aF ` | berechnet, Trend |
| `taupunkt` | `13,4 C` | `TP ` | berechnet (Magnus) |
| `lueften` | `JETZT LUFTEN!` | – | Schwelle/Ziel aus Einstellungen |
| `cpu` | `12 %` | `CPU ` | /proc/stat |
| `ram` | `59 %` | `RAM ` | /proc/meminfo |
| `zeit` | `So 09:41` | – | Systemzeit (Mo–So) |
| `datum` | `11.10.` | – | Systemdatum |
| `pfeil` | `^` / `v` / `-` | – | Trend-Pfeil allein |

Pro Zeile höchstens **4 Blöcke**, Summe Präfix + Werte wird serverseitig auf
16 Zeichen begrenzt; die UI zeigt einen Zähler `9/16` (rot bei Überlänge).
Trend-Logik wie in `display.py`: Schwellen 0,3 °C bzw. 0,3 g/m³.

## Einstellungen

| Key | Inhalt |
|---|---|
| `lcd_seiten` | `[Seite, …]`, Seite = `[Zeile1, Zeile2]`, Zeile = Vorlagen-String mit `{var}`-Platzhaltern, z. B. `"T {temp} {pfeil}"` |
| `lcd_wechsel` | `"button"` oder `"auto"` |
| `lcd_iv` | Sekunden pro Seite im Auto-Modus (60–3600); UI zeigt Minuten |
| `lcd_backlight` | 1 = an, 0 = aus |
| `lcd_schlaf_an` / `lcd_schlaf_aus` | `"HH:MM"`, z. B. 22:00–07:00; `""`/`""` = Schlafmodus aus |
| `lcd_schlaflicht` | in der Schlafzeit: `"aus"` (Taster/Klick weckt 15 s) oder `"an"` |

Alte `lcd_seiten`-Konfigurationen (Blöcke als `[{"id","pre"}, …]`) werden beim
Laden automatisch migriert (`_lcd_seiten_normalisieren`). Validierung im `do_POST`:
1–3 Seiten, je 2 Zeilen, alle `{var}` bekannt, gerenderte Zeile ≤16 Zeichen
(mit aktuellen Stationswerten geprüft), HH:MM-Pflicht paarweise, sonst 400.

## API

- `GET /api/lcd` → `{"seiten": [[Z, Z], …], "befehle": {"iv","bl","schlaf","zeit"}}`
  – der Frame enthält **immer die echten Seiten**; „:-)“+Uhrzeit zeichnet der
  Sketch selbst, solange `!sleep=1` und das Backlight aus ist
- `GET /api/lcd/vorschau` → wie oben **plus** `"werte"` (Live-Werte je Variable,
  für Vorschau und Zähler in der UI)
- `GET /api/lcd/status`, `POST /api/lcd/sync` – Sofort-Sync (siehe unten)
- `POST /api/lcd/backlight` `{"an": 1|0}` – weitergeleitet an server.py;
  im Schlafzeitraum mit `nach_ms: 15000` (15-s-Weckstoß)

## Web-UI (eigene Seite `#lcd`)

- **Vorschau**: je Seite ein grünes 16×2-LCD (`#9ecb3e` auf dunklem Gehäuse,
  Monospace, 16 Zellen) – exakt so, wie der Pi rendert; bei `bl=0` abgedunkelt
- Palette mit 10 Variablen (klickbare Buttons); Klick fügt `{var}` an der
  Cursor-Position im zuletzt fokussierten Feld ein; Live-Wert als Titel
- Editor: 3 feste Seiten × 2 Vorlagen-Zeilen (`<input class="lcdVorlage">`,
  Monospace); Zähler zeigt gerenderte Länge mit **echten Stationswerten**
  (ungekürzt, >16 = rot); Tooltip zeigt, was tatsächlich auf dem LCD landet
- Steuerung: Radios Taster/automatisch (+ Minuten-Input 1–60), Backlight-
  Schalter (kein Slider, während Schlafzeit ausgegraut), Schlafzeiten
  `type=time` + „aus“-Checkbox + Auswahl „Backlight aus (Taster weckt 15 s)“ /
  „bleibt an“
- „Speichern & ans LCD senden“: POST `/api/einstellungen` mit allen LCD-Keys,
  dann Sofort-Sync; Button „Jetzt neu senden“ ohne Speichern
- Statuszeile (auf `#lcd` **und** in den Einstellungen): LCD-Server erreichbar?
  Display angeschlossen? Wann zuletzt gesendet? Live-Werte alle 30 s im Hintergrund
  (Editor bleibt unangetastet)

## Sofort-Sync (`Laden ...`)

- `server.py` lauscht **nur auf localhost** (`127.0.0.1:5024`):
  - `GET /status` → `{verbunden, port, zuletzt}`
  - `POST /sync` → Zwischen-Frame „Laden ...“ (~1,2 s), dann Befehle + Frame
  - `POST /backlight` `{"an", "nach_ms"}` → `!bl=<0|1>`; `nach_ms>0` startet
    einen Timer, der `!bl=0` schickt (Weckstoß); neu setzen hebt den Timer auf
- `programm.py` leitet `/api/lcd/status`, `/api/lcd/sync`, `/api/lcd/backlight`
  weiter (Timeout 20 s); ohne `lcd.service` = 502 mit `systemctl start lcd`-Hinweis
- Die 30-s-Schleife läuft weiter (Serial-Zugriff per `ser_lock`)

## Schlafmodus (22:00–07:00)

- `lcd_schlaf_aktiv()` entscheidet (über Mitternacht, HH:MM-validiert); im
  Schlafzeitraum liefert `/api/lcd` `befehle.bl` je nach `lcd_schlaflicht`
  (0 = Taster weckt 15 s, 1 = Licht bleibt an) und `befehle.zeit`
- **Anzeige**: Schlafmodus **und** Licht aus → Arduino zeigt „:-)“ (Zeile 1) +
  Uhrzeit (Zeile 2); Taster/Klick weckt 15 s und zeigt dann die **konfigurierten
  Seiten** mit Licht; `!sleep=0` schaltet sofort zurück auf die Seiten
- **Taster am Arduino**: bei `bl=0` → Backlight 15 s an (Wecken), sonst Seitenwechsel
- Auto-Wechsel (`iv>0`) läuft auch mit ausgeschaltetem Licht weiter
- Webtool: Backlight ist ein einfacher An/Aus-Schalter (kein Slider – das
  4-Kabel-Backpack lässt sich nicht dimmen); Schlafzeit + Auswahl
  „Backlight aus (Taster weckt 15 s)“ oder „bleibt an“

## Änderungen je Datei

**`programm.py`**
- `LCD_BLOECKE` (10 Blöcke), Defaults mit Präfixen, Migration alter `lcd_seiten`
- `lcd_text`/`_lcd_ascii`, `lcd_werte_dict`, `lcd_render_seiten`, `lcd_befehle`,
  `lcd_schlaf_aktiv`, `lcd_render`, `lcd_prefix_sauber` (Leerzeichen bleiben!)
- Endpunkte `/api/lcd`, `/api/lcd/vorschau`, `/api/lcd/status`, `/api/lcd/sync`,
  `/api/lcd/backlight`; Validierung aller LCD-Keys im `do_POST`
- UI: eigene Seite `seite-lcd` (grüne Vorschau, Palette, Editor, Steuerung),
  Einstellungen zeigt nur noch Button-Karte + Status; `route()` kennt `"lcd"`

**`server.py`**
- holt `{seiten, befehle}` von `/api/lcd`, schickt `!iv=`/`!bl=`/`!sleep=`/`!zeit=`
  vor dem `#`-Frame
- Sync-Endpunkt um `POST /backlight` ergänzt (Timer für 15-s-Weckstoß)
- Fällt `/api/lcd` aus, baut `server.py` weiterhin drei Standard-Seiten selbst
- Auto-Reconnect am Serial-Port, Lock, localhost-only, headless, `python3 -u`

**`sketch_oct11a.ino`**
- Zeilen-Parser: `#` → Frame, `!` → Befehle (`!iv`/`!bl`/`!sleep`/`!zeit`)
- Auto-Wechsel per `millis()` (`ivMs`, `letzterWechsel`), `blSoll` + `backlight()`,
  Taster: bei Licht aus → 15-s-Wecken (`wachBis`) mit den normalen Seiten,
  danach Schlaf-Screen „:-)“+Uhrzeit, solange `sleepAktiv` und Licht aus
- `char seiten[3][2][17]`; „Warte auf PC…“ bis zum ersten Frame
- Loop ohne lange Pause (`delay(1)` statt `delay(100)`) – sonst überläuft der
  64-Byte-Serialpuffer und die Seiten wirken „verschoben“

## Umsetzungsreihenfolge und Test

1. `programm.py` neu auf den Pi (`klima.service` neu starten); im Browser:
   `curl http://127.0.0.1:5023/api/lcd` → Seiten + `befehle`
2. `server.py` neu (`lcd.service` neu starten); Journal muss
   `!iv=… | !bl=… | #…|…` zeigen
3. Sketch flashen (dafür `lcd.service` stoppen!): LCD zeigt „Warte auf PC…“,
   dann die Seiten; Taster blättert, Backlight-Schalter wirkt sofort
4. Tests auf dem Entwicklungs-PC: `/tmp/opencode/test_lcd.py`,
   `test_sync.py`, `test_lcd2.py` (Migration, Präfix, Schlaf, Befehlsfolge,
   Weck-Timer per pty)

## Stolperfallen

- **16 Zeichen fix** – Überlänge wird beim Rendern abgeschnitten (UI-Zähler warnt)
- **Nur ASCII** auf dem LCD; Präfix-Leerzeichen sind absichtlich (`"temp "` →
  `temp 19,2 C ^`) – `lcd_prefix_sauber` darf sie **nicht** abschneiden
- Beim Öffnen des Serial-Ports **resetzt der Uno** – `server.py` wartet 4 s;
  State (Backlight/Intervall) stellt der nächste Sync wieder her
- Flashen: `sudo usermod -aG dialout benutzer` + Ab-/Anmelden; vor dem Upload
  `sudo systemctl stop lcd` (sonst kämpfen beide um den Port)
- Auf dem Pi: `/home/benutzer/Dokumente/climate_home/programm.py` bzw.
  `/home/benutzer/Dokumente/climate_home/arduino/server.py`; Services `klima` und `lcd`
- Helligkeit: 4-Pin-Backpack → nur Software an/aus; Dimmen bräuchte GPIO-PWM

## Oberfläche (allgemein)

- Eine Menüleiste mit Icon + Text: Start, Lüften, Statistik, Verlauf, Hilfe, Einstellungen (normale Schreibweise).
- Favicon: `numo_hello.png` (`<link rel="icon">` im Kopf, ausgeliefert unter `/numo_hello.png`).
  Sie liegt außerhalb der `.seite`-Abschnitte und ist deshalb auf **allen** Seiten sichtbar;
  deshalb gibt es keine „Zurück"-Buttons mehr, die Kopfeinträge sind nur noch linksbündige Titel.
- „Lüften" (Icon: offenes Fenster) ist nur ein Auswahl-Button: Ein Klick öffnet das Untermenü
  mit „Verlauf" und „Vergleich" (Lüften drinnen vs. draußen), ohne selbst eine Seite zu öffnen.
- „Verlauf" im Untermenü führt zur Lüftungsseite mit den letzten Lüftungen; Klick auf eine
  Karte öffnet einen Dialog mit Details (Dauer, Feuchteabfall, Temperatur, Erholung, Bewertung).
  Die Lüftungsseite zeigt immer **alle** erkannten Lüftungen – ohne Zeitraum-Auswahl.
- Der einzige Hilfe-Button oben öffnet in einem neuen Tab
  `http://192.168.1.100/#dokumentation/raumklima`; die URL steht zentral in `DOKU_URL`
  (`programm.py`) und wird beim Ausliefern der Seite eingesetzt.
- Benachrichtigungen und LCD werden über die Einstellungen erreicht.
- Die interne Erklärseite `#hilfe` bleibt über Klicks auf Graphen erreichbar.
- Maskottchen Numo ist über die ganze App verteilt: als großes Bild dauerhaft am Ende der Seite
  (außerhalb der `.seite`-Abschnitte, daher auf jeder Ansicht sichtbar) sowie als kleines Bild in
  der Menüleiste, im Kopf der Startseite und in den Köpfen von Verlauf, Statistik, Lüften,
  Hilfeseite, Wetter/Vergleich, Benachrichtigungen, LCD und Einstellungen (abwechselnd
  links/rechts, `numo_hello.png` bzw. `numo_question.png`) und zusätzlich neben der Einleitung
  der Hilfeseite. Bilder werden unter
  `/numo_hello.png` bzw. `/numo_question.png` direkt aus dem Projektverzeichnis ausgeliefert;
  die dezente Animation respektiert `prefers-reduced-motion`.
