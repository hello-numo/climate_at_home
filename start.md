# Raumklima – Start und Einrichtung

Diese Anleitung beschreibt, wie man die App auf einem Raspberry Pi aufsetzt. `programm.py` braucht nur die Python-Standardbibliothek. `display.py` braucht zusätzlich Pillow.

## 0. Schnellweg: Installationsskript

```bash
chmod +x install.sh uninstall.sh update.sh
sudo ./install.sh
```

Die Skripte brauchen Ausführungsrechte. Nach dem Klonen sind sie schon gesetzt. Nach dem Kopieren oder Herunterladen fehlen sie manchmal. Dann meldet der Aufruf `Permission denied`. In diesem Fall `chmod +x …` ausführen oder das Skript mit `bash` starten, z. B. `sudo bash install.sh`.

Das Skript fragt zuerst nach der Sprache (Deutsch/English) und danach nach dem Zielverzeichnis (Standard: Dokumente-Ordner des Benutzers, z. B. `~/Dokumente/climate_home`). Mit `--lang de|en` wählt man die Sprache direkt. Dann klont es `https://github.com/hello-numo/climate_at_home`. Enthält das Repository noch keine App-Dateien, kopiert es sie aus dem Ordner des Skripts. Danach prüft und installiert es die Pakete, nimmt den Benutzer in die Gruppen `i2c`, `gpio` und `dialout` auf, schaltet I2C ein, legt `.env` an, richtet die systemd-Dienste `klima`, `display` und (falls vorhanden) `lcd` ein, startet sie und prüft den Sensor. Am Ende zeigt es die Web-Adresse.

Mit `--dir PFAD` und `--user BENUTZER` läuft es ohne Rückfrage.

Das Skript läuft auch auf Fedora (zum Testen ohne Raspberry Pi). Dort wird I2C nicht umkonfiguriert; stattdessen legt es eine udev-Regel an, die `/dev/i2c-*` für die Gruppe `i2c` freigibt. Ohne angeschlossenen AHT20 meldet die Sensorprüfung dann „AHT20 antwortet nicht“ – das ist erwartet. Auf Fedora fehlt außerdem `gpio` als Standardgruppe; das Skript legt sie an.

Zum rückgängig machen:

```bash
sudo ./uninstall.sh
```

Auch `uninstall.sh` fragt zuerst nach der Sprache (`--lang de|en` wählt sie direkt). Dann fragt es im Terminal:
1. Soll der Installationsordner gelöscht werden? (Standard: nein)
2. Falls ja: auch die Messwerte (`klima.db`) löschen? (Standard: nein – sie werden nach `~/climate_home_messwerte_<Zeit>/` gesichert)
3. Sollen die Pakete entfernt werden? (Standard: nein)

Ohne Terminal gibt es Optionen: `--keep-files` (Ordner behalten), `--delete-folder` (Ordner löschen, Messwerte sichern), `--purge` (Ordner und Messwerte löschen), `--remove-packages`.

Immer entfernt werden die eigenen Dienste, die udev-Regel, `/etc/modules-load.d/raumklima-i2c.conf` und der von `install.sh` ergänzte I2C-Eintrag in `config.txt`. Gab es vor der Installation schon eigene Dienste, sichert `install.sh` sie und `uninstall.sh` stellt sie wieder her. Gruppen (`i2c`, `gpio`) entfernt es nur, wenn `install.sh` den Benutzer erst hineingesetzt hat. Den Installationsordner löscht es nur, wenn er von `install.sh` angelegt wurde (Marker-Datei `.raumklima-install`). Der Quellordner bleibt so immer erhalten.

## Updates

`update.sh` prüft, ob es im Repository neue Commits gibt:

```bash
./update.sh              # prüft und fragt, ob installiert werden soll
./update.sh --lang en    # englische Ausgabe
./update.sh --yes        # installiert ohne zu fragen
./update.sh --no         # nur prüfen
```

Bei einer neuen Version zeigt es die Änderungen und fragt „Update installieren? [j/N]“. Nach dem Installieren werden die Dienste neu gestartet (als root) bzw. der passende `systemctl restart`-Befehl angezeigt. `.env` und `klima.db` bleiben erhalten. Ohne Git-Repository funktioniert `update.sh` nicht.

## API-Schlüssel und .env

Im Code gibt es keine eingebauten API-Schlüssel. Open-Meteo und ntfy.sh mit öffentlichem Thema brauchen keinen Schlüssel.

Beim ersten Start legt `programm.py` (und vorher schon `install.sh`) die Datei `.env` neben `programm.py` an. Sie hat die Rechte `600` und enthält `PORT=5023`, `DOKU_URL` und `NTFY_TOKEN=`.

- `PORT` ändert den Web-Port (Neustart nötig).
- `DOKU_URL` ist die Adresse des Hilfe-Buttons.
- `NTFY_TOKEN` ist ein optionaler Access-Token für geschützte ntfy-Themen. Er wird als `Authorization: Bearer …` gesendet.

Unter **Einstellungen → API-Schlüssel (.env)** kann man den ntfy-Token eintragen oder ändern. Leer speichern löscht ihn. Werte in `.env` können auch von Hand geändert werden; ein Neustart von `klima` lädt sie neu.

Unter **Einstellungen → Installation & Dateien** zeigt die App den Installationsordner, den Pfad der Datenbank und den Pfad der `.env` an.

Die Abschnitte 1 bis 4 sind die manuelle Variante, falls das Skript nicht passt.

## Rechte für den AHT20 (I2C)

Der AHT20 hängt am I2C-Bus. Unter Linux ist das eine Gerätedatei, z. B. `/dev/i2c-1`. Diese Datei gehört `root` und der Gruppe `i2c` und hat die Rechte `660` (Lesen und Schreiben nur für Besitzer und Gruppe).

Damit `programm.py` den Sensor lesen darf, müssen zwei Dinge stimmen:

1. **I2C muss eingeschaltet sein.** Dann existiert `/dev/i2c-1` überhaupt.
   - `sudo raspi-config` → Interface Options → I2C → Enable, dann neu starten.
   - Oder `install.sh` setzt `dtparam=i2c_arm=on` in `/boot/firmware/config.txt` und legt `/etc/modules-load.d/raumklima-i2c.conf` mit `i2c-dev` an. Danach neu starten.
2. **Der Benutzer muss in der Gruppe `i2c` sein.**
   - `sudo usermod -aG i2c $USER`
   - Danach einmal ab- und wieder anmelden (oder neu starten). Eine neue Gruppe wirkt nicht in schon laufenden Sitzungen.
   - Beim systemd-Dienst zusätzlich `SupplementaryGroups=i2c` in der Unit setzen. Das macht `install.sh` automatisch. So gilt die Gruppe auch direkt nach `usermod`, ohne neuen Login.

Prüfen:

```bash
ls -l /dev/i2c-1        # erwartet: crw-rw---- root i2c
groups                   # 'i2c' muss in der Liste stehen
i2cdetect -y 1           # Adresse 38 muss erscheinen
```

Wichtig: Die Rechte hängen an der Gerätedatei `/dev/i2c-1`, nicht am Sensor selbst. Die Adresse `0x38` wird nur über diese Datei angesprochen. Wenn die Rechte fehlen oder der Sensor nicht antwortet, schreibt `programm.py` beim Start eine klare Meldung mit dem passenden Befehl ins Journal (`sudo journalctl -u klima -n 30`).

## 1. Vorbereiten

Auf dem Raspberry Pi (Raspberry Pi OS):

```bash
sudo apt update
sudo apt install -y python3 i2c-tools
# nur für das optionale OLED-Display:
sudo apt install -y python3-pil
sudo raspi-config
```

In `raspi-config`:
- **Interface Options → I2C → Enable**
- danach neu starten

Projektordner auf den Pi kopieren, z. B. nach `/home/benutzer/Dokumente/climate_home/`.

## 2. AHT20 anschließen

| Sensor | Pi |
|---|---|
| VIN | 3,3 V (Pin 1) |
| GND | GND (Pin 6) |
| SDA | GPIO 2 / SDA1 (Pin 3) |
| SCL | GPIO 3 / SCL1 (Pin 5) |

Prüfen:

```bash
i2cdetect -y 1
```

Die Adresse `38` muss in der Tabelle stehen. Außerdem muss der Benutzer Zugriff auf `/dev/i2c-1` haben:

```bash
sudo usermod -aG i2c $USER
```

Danach ab- und wieder anmelden.

## 3. Programm starten

```bash
cd /home/benutzer/Dokumente/climate_home
python3 programm.py
```

Die Ausgabe nennt die Adresse, z. B.:

```
Im Netzwerk erreichbar unter: http://192.168.x.x:5023
```

Diese Adresse im Browser eines Geräts im gleichen Netz öffnen.

Wenn der Sensor fehlt oder nicht antwortet, startet die App trotzdem und zeigt „Keine Messwerte verfügbar“. Sie versucht es beim nächsten Intervall erneut.

## 4. Als Dienst einrichten (automatisch starten)

`/etc/systemd/system/klima.service`:

```ini
[Unit]
Description=Raumklima Server
After=network.target

[Service]
ExecStart=/usr/bin/python3 /home/benutzer/Dokumente/climate_home/programm.py
WorkingDirectory=/home/benutzer/Dokumente/climate_home
Restart=always
User=benutzer

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now klima
sudo systemctl status klima
```


## 5. Erste Einstellungen im Web

Unter **Einstellungen**:
- Messintervall (Standard 60 s)
- Temperatur-Offset, falls der Sensor leicht abweicht
- Schwellen für den Lüftungshinweis (Standard: ab 65 % lüften, unter 50 % nicht nötig)
- Lüftungsassistent: Feuchteabfall (Standard 0,8 g/m³) und Temperaturabfall (Standard 0,8 °C; 0 = Temperatur nicht prüfen), ab denen eine Lüftung erkannt wird
- Knopf „Alle Messwerte nachträglich scannen“: rechnet die gesamte Historie mit den aktuellen Schwellen neu durch und zeigt die Anzahl der gefundenen Lüftungen
- Zeitzone (z. B. `Europe/Berlin`) für Uhrzeit und Datum

Unter **Einstellungen → Uhrzeit & Zeitzone** steht der Status des Uhrzeit-Abgleichs und der Knopf „Jetzt mit Zeitserver abgleichen“. Beim Start und alle 6 Stunden fragt die App einen Zeitserver per NTP (`pool.ntp.org`, `time.cloudflare.com`); wenn NTP nicht geht, liest sie den `Date`-Kopf von `https://www.cloudflare.com`. Die Systemuhr wird nicht verändert – die App rechnet die Abweichung selbst auf Zeitstempel und Anzeigen. Die Zeitzone gilt für Web-Oberfläche, LCD und CSV-Export.

Unter **Wetter/Vergleich**:
- Ort und Koordinaten setzen, damit Open-Meteo Außenwerte liefert

Unter **Benachrichtigungen**:
- ntfy.sh-Topic eintragen, Regel anlegen, Testnachricht senden
- Auf dem Handy die ntfy-App installieren und das gleiche Topic abonnieren

## 6. Optional: OLED-Display

Anschluss (SSD1306):
- GND → Pin 14 (GND)
- VCC → Pin 4 (5 V)
- SDA → Pin 15 (GPIO 22)
- SCL → Pin 16 (GPIO 23)

I2C-Bus in `/boot/firmware/config.txt` ergänzen und neu starten:

- Raspberry Pi 5: `dtoverlay=i2c6,pins_22_23` → `/dev/i2c-6`
- Raspberry Pi 3/4: `dtoverlay=i2c-gpio,i2c_gpio_sda=22,i2c_gpio_scl=23` → `/dev/i2c-3`

Test ohne Display:

```bash
DISPLAY_FAKE=1 python3 display.py
```

Start:

```bash
python3 display.py
```

Bus fest erzwingen: `DISPLAY_BUS=3 python3 display.py`. Andere API-Adresse: `DISPLAY_API=http://127.0.0.1:5023`.

Als Dienst (`display.service`) mit `ExecStart=/usr/bin/python3 /home/benutzer/Dokumente/climate_home/display.py` und `Restart=always` einrichten.

## 7. Optional: LCD am Arduino

Die Beschreibung steht in `webconfig.md`. Kurzfassung:

1. Arduino per USB an den Pi anschließen.
2. Benutzer in die Gruppe `dialout` aufnehmen und neu anmelden.
3. `server.py` und Sketch `sketch_oct11a.ino` aus `arduino/` auf den Pi bzw. Arduino bringen (Sketch vorher flashen; bei Problemen `lcd.service` vor dem Upload stoppen).
4. `server.py` als Dienst `lcd` starten (lauscht auf `127.0.0.1:5024`).
5. Im Web unter **LCD** Seiten zusammenstellen und „Speichern & ans LCD senden“ drücken.

## 8. Nützliche Adressen

| Pfad | Inhalt |
|---|---|
| `/` | Web-Oberfläche |
| `/api/aktuell` | letzter Messwert |
| `/api/verlauf?bereich=24h` | Zeitreihe |
| `/api/einstellungen` | Einstellungen (GET/POST) |
| `/api/zeit` | Uhrzeit-Status (GET) und Abgleich starten (POST `/api/zeit/sync`) |
| `/api/lueften/scannen` | alle Messwerte nach Lüftungen scannen (POST) |
| `/api/export.csv` | Messwerte als CSV |
| `/api/export.db` | Sicherung der Datenbank |
| `/api/lcd` | gerenderte LCD-Seiten |

## Fehlerbehebung

- **Kein Sensor:** `i2cdetect -y 1` prüfen, Verkabelung und Adresse `0x38` kontrollieren.
- **Kein Zugriff auf `/dev/i2c-1`:** Gruppe `i2c` prüfen, neu anmelden.
- **Port 5023 belegt:** anderen Port in `programm.py` (`PORT`) setzen.
- **OLED zeigt nichts:** richtigen I2C-Bus wählen (`DISPLAY_BUS`) und I2C-Overlay prüfen.
- **Hilfe-Button zeigt falsche Seite:** `DOKU_URL` in `programm.py` anpassen.
