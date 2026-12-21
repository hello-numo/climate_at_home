# Raumklima

Diese App misst Temperatur und Luftfeuchte in einem Raum, speichert die Werte und zeigt sie im Browser an. Sie läuft auf einem Raspberry Pi mit einem AHT20-Sensor am I2C-Bus.

## Was die App macht

- **Messen:** `programm.py` liest alle 60 Sekunden (einstellbar) Temperatur und relative Luftfeuchte vom AHT20-Sensor am I2C-Bus 1.
- **Speichern:** Die Werte landen in der SQLite-Datenbank `klima.db` neben dem Programm. Ein Puffer im RAM schreibt gebündelt, damit die SD-Karte länger hält.
- **Anzeigen:** Eine Web-Oberfläche auf Port `5023` zeigt:
  - Start: aktuelle Werte, Trends, Lüftungshinweis
  - Verlauf: Diagramme und Tabelle für 1 Stunde bis „alles“, Export als CSV und Sicherung der DB
  - Statistik: Mittel, Median, Min/Max, Spannweite, Histogramm, Tageswerte
  - Lüften: erkennt Lüftungen am schnellen Abfall der absoluten Feuchte und der Temperatur (einzelne Ausreißer werden geglättet), bewertet Dauer und Wirkung und zeigt den aktuellen Zustand („Fenster kann zu“)
  - Wetter/Vergleich: Außenwerte von Open-Meteo (mit gesetztem Ort) und Vergleich mit innen
  - Benachrichtigungen: eigene Regeln senden Nachrichten über ntfy.sh (z. B. „Jetzt lüften“)
  - LCD: Konfiguration eines 16×2-LCD an einem Arduino per USB (siehe `arduino/` und `webconfig.md`)
  - Einstellungen: Messintervall, Temperatur-Offset, Schwellen fürs Lüften, Display-Seiten, Zeitzone und Uhrzeit-Abgleich
  - Hilfe: interne Erklärungen; der Hilfe-Button oben öffnet zusätzlich eine externe Doku-Seite (`DOKU_URL`)
- **Weitere Kennzahlen:** absolute Luftfeuchte (g/m³) und Taupunkt werden aus Temperatur und Feuchte berechnet.
- **Uhrzeit:** Beim Start und alle 6 Stunden holt die App die Uhrzeit von einem Zeitserver (NTP: `pool.ntp.org`, `time.cloudflare.com`; als Rückfall der `Date`-Kopf von `https://www.cloudflare.com`). Die Systemuhr bleibt unverändert; die App merkt sich die Abweichung und rechnet sie auf Messwerte und Anzeigen. Die Zeitzone wählt man in den Einstellungen (z. B. `Europe/Berlin`). Sie gilt für Web-Oberfläche, LCD und CSV-Export.
- **OLED-Display (optional):** `display.py` zeigt vier Seiten auf einem SSD1306 128×64 per I2C an (Werte, Lüftungsempfehlung, Systemlast, Trends). Es holt die Daten von der lokalen Web-API.

## Dateien

| Datei | Zweck |
|---|---|
| `programm.py` | Server, Sensor-Loop, Datenbank, Web-Oberfläche, ntfy, LCD-Logik |
| `display.py` | optionale OLED-Anzeige (SSD1306) |
| `install.sh` | Installation: fragt nach Sprache und Zielordner, holt das Repository, richtet Pakete, Rechte und Dienste ein |
| `uninstall.sh` | macht die Installation rückgängig (fragt nach Sprache, Ordnern, Messwerten und Paketen) |
| `update.sh` | prüft auf neue Versionen im Repository und installiert sie nach Rückfrage |
| `arduino/server.py`, `arduino/sketch_oct11a.ino` | LCD-Server und Sketch für das optionale 16×2-LCD am Arduino |
| `klima.db` | Messwerte und Einstellungen (wird automatisch angelegt, nicht im Repository) |
| `.env` | Umgebungsvariablen und optionale Schlüssel (wird automatisch angelegt, nicht im Repository) |
| `webconfig.md` | Konzept für das LCD am Arduino |
| `README.md`, `start.md` | Übersicht und Einrichtungsanleitung |
| `LICENSE` | GPLv3 |
| `numo_hello.png`, `numo_question.png` | Maskottchen und Favicon |

## Aufbau

```
AHT20 (I2C) ──► programm.py (Port 5023, SQLite) ──► Browser
                        │
                        ├──► ntfy.sh (Benachrichtigungen)
                        ├──► Open-Meteo (Außenwetter)
                        └──► /api/lcd ──► server.py ──► Arduino 16×2-LCD (USB)
OLED 128×64 ◄── display.py (fragt die lokale API)
```

## Hardware

- Raspberry Pi 4B (Pi 3/5 gehen auch; `display.py` erkennt den passenden I2C-Bus)
- AHT20-Sensormodul
- optional: SSD1306-OLED 128×64 (I2C-Adresse 0x3C)
- optional: Arduino Uno + 16×2-LCD mit I2C-Backpack + Taster, per USB angeschlossen
- Netzwerkzugang ins LAN und (für Wetter/ntfy) Internet

## Installation

Automatisch auf Linux (getestet auf Fedora und Ubuntu) auf einem Rasberry Pi 4B
Anforderungen: 
- 2-6% von der CPU Leistung
- 90 MB RAM

```bash
chmod +x install.sh uninstall.sh update.sh
sudo ./install.sh
```

Die Skripte brauchen Ausführungsrechte. Nach dem Klonen sind sie schon gesetzt. Nach dem Kopieren oder Herunterladen fehlen sie manchmal. Dann meldet der Aufruf `Permission denied`. In diesem Fall `chmod +x …` ausführen oder das Skript mit `bash` starten, z. B. `sudo bash install.sh`.

Das Skript fragt nach dem Zielverzeichnis, klont das Repository, prüft und installiert die Pakete, schaltet I2C ein, setzt die Rechte, legt `.env` und die systemd-Dienste an, startet alles und zeigt die Web-Adresse. Es läuft grundsätzlich auf allen Linux Distributionen. Getestet wurde es auf einem Rasberry Pi 4B auf Ubuntu und Fedora. `sudo ./uninstall.sh` deinstalliert Programm wieder. Gab es vor der Installation schon eigene Dienste, stellt `uninstall.sh` sie wieder her. Beide Skripte fragen nach der Sprache (Deutsch/English). `./update.sh` prüft auf neue Versionen im Repository und installiert sie nach Rückfrage. Eine ausführliche Anleitung, die Erklärung der Rechte für den I2C-Sensor und die `.env`/API-Schlüssel stehen in `start.md`.
