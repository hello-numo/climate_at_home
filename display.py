#!/usr/bin/env python3
"""OLED-Vier-Seiten-Anzeige (SSD1306 128x64, I2C) für das Raumklima.

Die Seiten, ihre Reihenfolge und das Wechselintervall werden im Web unter
Einstellungen -> Display festgelegt; Änderungen greifen sofort, weil die
Konfiguration bei jedem Seitenwechsel von der lokalen Web-API gelesen wird.

Anschluss:
  GND  -> Pin 14 (GND)
  VCC  -> Pin 4 (5 V)
  SDA  -> Pin 15 (GPIO 22)
  SCL  -> Pin 16 (GPIO 23)

I2C-Bus einmalig einrichten (in /boot/firmware/config.txt ergänzen, danach reboot):
  Raspberry Pi 5:  dtoverlay=i2c6,pins_22_23        -> /dev/i2c-6
  Raspberry Pi 3/4: dtoverlay=i2c-gpio,i2c_gpio_sda=22,i2c_gpio_scl=23
                                                     -> /dev/i2c-3
  Bus erzwingen:   DISPLAY_BUS=3 python3 display.py

Start:       python3 display.py
Test (ohne Display, speichert PNGs):  DISPLAY_FAKE=1 python3 display.py
Api-Adresse: DISPLAY_API=http://127.0.0.1:5023 (Standard)

Für systemd:
  [Unit] Description=OLED-Anzeige Raumklima After=network.target
  [Service] ExecStart=/usr/bin/python3 /home/benutzer/Dokumente/climate_home/display.py Restart=always
  [Install] WantedBy=multi-user.target
"""

import json
import os
import shutil
import time
import urllib.request

BREITE, HOEHE = 128, 64
SSD1306_ADRESSE = 0x3C
I2C_KANDIDATEN = (6, 3, 4, 5, 1, 0)  # Pi5 i2c6 (GPIO 22/23), dann Software-I2C u.a.
API = os.environ.get("DISPLAY_API", "http://127.0.0.1:5023")
TP_AB = 3.0  # Kelvin: innen-Taupunkt minus außen-Taupunkt ab dem "Lüften empfohlen"
TREND_SCHWELLE = {"temp": 0.3, "feuchte": 1.0, "abs": 0.3}
DEFAULT_SEITEN = ["werte", "empfehlung", "system", "trends"]
SEITEN_NAMEN = {
    "werte": "Umweltwerte",
    "empfehlung": "Lüftungsempfehlung",
    "system": "System-Auslastung",
    "trends": "Trends",
}


def taupunkt(t, f):
    """Taupunkt in °C (Magnus-Formel, wie in programm.py)."""
    if t is None or f is None or f <= 0:
        return None
    import math
    a = math.log(f / 100) + (17.62 * t) / (243.12 + t)
    return 243.12 * a / (17.62 - a)


def absolute_feuchte(t, f):
    """Absolute Luftfeuchte in g/m³."""
    if t is None or f is None:
        return None
    import math
    return 216.7 * (f / 100) * 6.112 * math.exp(17.62 * t / (243.12 + t)) / (t + 273.15)


def zahl(w, dez=1):
    """Deutsche Zahl mit Komma, None -> Gedankenstrich."""
    if w is None:
        return "–"
    return f"{w:.{dez}f}".replace(".", ",")


def api(pfad, timeout=4):
    with urllib.request.urlopen(API + pfad, timeout=timeout) as r:
        return json.load(r)


# ------------------------------------------------------------------ SSD1306
class SSD1306:
    """Minimaler SSD1306-Treiber (128x64, I2C) ohne externe Bibliotheken."""

    def __init__(self, bus, adresse=SSD1306_ADRESSE):
        import fcntl
        self._ioctl = fcntl.ioctl
        self.fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        try:
            self._ioctl(self.fd, 0x0703, adresse)  # I2C_SLAVE
            self._befehl(
                0xAE, 0xD5, 0x80, 0xA8, 0x3F, 0xD3, 0x00, 0x40,
                0x8D, 0x14, 0x20, 0x00, 0xA1, 0xC8, 0xDA, 0x12,
                0x81, 0x7F, 0xD9, 0xF1, 0xDB, 0x40, 0xA4, 0xA6,
                0x2E, 0xAF,
            )
        except OSError:
            os.close(self.fd)
            raise

    def _befehl(self, *bs):
        os.write(self.fd, bytes([0x00]) + bytes(bs))

    def zeig(self, roh):
        """1024 Bytes Bild (128x64, 1 Bit, zeilenweise) ausgeben."""
        self._befehl(0x21, 0, 127, 0x22, 0, 7)  # Spalten-/Seitenbereich
        daten = bytes([0x40]) + roh
        try:
            os.write(self.fd, daten)
        except OSError:
            for i in range(0, len(daten), 32):  # Adapter mit kleinem Puffer
                os.write(self.fd, daten[i:i + 32])

    def aus(self):
        try:
            self._befehl(0xAE)  # Display ausschalten
        finally:
            os.close(self.fd)


def bus_finden(log):
    """Passenden I2C-Bus suchen: Env-Var, sonst Probe mit Display-off-Befehl."""
    erzwungen = os.environ.get("DISPLAY_BUS")
    kandidaten = (int(erzwungen),) if erzwungen else I2C_KANDIDATEN
    for bus in kandidaten:
        try:
            d = SSD1306(bus)
        except (OSError, ValueError):
            continue
        log(f"Display auf I2C-Bus {bus} (GPIO 22/23: Bus 6 bzw. 3)")
        return d
    return None


# -------------------------------------------------------------------- Daten
def daten_holen():
    """Alles, was die Seiten brauchen, von der lokalen Web-API holen."""
    d = {"aktuell": None, "verlauf": None, "seiten": DEFAULT_SEITEN, "intervall": 5.0,
         "aussen": None, "ort": ""}
    try:
        a = api("/api/aktuell")
        if a.get("ts"):
            d["aktuell"] = a
    except Exception:
        pass
    try:
        d["verlauf"] = api("/api/verlauf?bereich=1h&punkte=120").get("daten") or []
    except Exception:
        pass
    try:
        e = api("/api/einstellungen")
        seiten = e.get("display_seiten")
        if isinstance(seiten, list):
            d["seiten"] = [s for s in seiten if s in SEITEN_NAMEN]
        try:
            d["intervall"] = max(2.0, min(3600.0, float(e.get("display_intervall") or 5)))
        except (TypeError, ValueError):
            pass
        d["ort"] = str(e.get("ort_name") or "")
        lat, lon = e.get("ort_lat") or 0.0, e.get("ort_lon") or 0.0
        if lat or lon:
            d["aussen"] = aussenwerte(lat, lon)
    except Exception:
        pass
    return d


_aussen_cache = {"ts": 0.0, "daten": None, "koordinaten": None}


def aussenwerte(lat, lon):
    """Aktuelle Außentemperatur/-feuchte von Open-Meteo (10 Minuten gecacht)."""
    jetzt = time.time()
    if (
        _aussen_cache["daten"] is not None
        and jetzt - _aussen_cache["ts"] < 600
        and _aussen_cache["koordinaten"] == (lat, lon)
    ):
        return _aussen_cache["daten"]
    url = (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat}&longitude={lon}"
        "&current=temperature_2m,relative_humidity_2m"
    )
    try:
        with urllib.request.urlopen(url, timeout=6) as r:
            c = json.load(r).get("current") or {}
        wert = (c.get("temperature_2m"), c.get("relative_humidity_2m"))
        if wert[0] is None or wert[1] is None:
            raise ValueError
        _aussen_cache.update(ts=jetzt, daten=wert, koordinaten=(lat, lon))
        return wert
    except Exception:
        return _aussen_cache["daten"]  # letzter Wert oder None


def system_werte():
    """CPU-Auslastung (kurze Messung), RAM- und SD-Belegung in Prozent."""
    def cpu_lesen():
        with open("/proc/stat") as f:
            w = [int(x) for x in f.readline().split()[1:5]]
        return sum(w), w[3]  # gesamt, idle

    try:
        t1, i1 = cpu_lesen()
        time.sleep(0.4)
        t2, i2 = cpu_lesen()
        dt, di = t2 - t1, i2 - i1
        cpu = max(0.0, min(100.0, 100.0 * (1 - di / dt))) if dt > 0 else 0.0
    except OSError:
        cpu = None

    ram = None
    try:
        gesamt = verf = None
        with open("/proc/meminfo") as f:
            for z in f:
                if z.startswith("MemTotal:"):
                    gesamt = int(z.split()[1])
                elif z.startswith("MemAvailable:"):
                    verf = int(z.split()[1])
        if gesamt and verf is not None:
            ram = max(0.0, min(100.0, 100.0 * (gesamt - verf) / gesamt))
    except OSError:
        pass

    try:
        du = shutil.disk_usage("/")
        sd = 100.0 * du.used / du.total if du.total else None
    except OSError:
        sd = None
    return cpu, ram, sd


# ------------------------------------------------------------------- Seiten
def font_holen(groesse):
    from PIL import ImageFont
    for pfad in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
        "/usr/share/fonts/dejavu/DejaVuSansMono-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        try:
            return ImageFont.truetype(pfad, groesse)
        except OSError:
            continue
    return ImageFont.load_default()


def seite_werte(d, zeichne, font):
    a = d["aktuell"]
    if not a:
        return fehlerseite(zeichne, "KEINE", "DATEN", font)
    t, f = a.get("temp"), a.get("feuchte")
    af = absolute_feuchte(t, f)
    zeichne.text((2, 0), f"T   {zahl(t)} °C", font=font, fill=1)
    zeichne.text((2, 21), f"rF  {zahl(f)} %", font=font, fill=1)
    zeichne.text((2, 42), f"aF  {zahl(af)} g/m³", font=font, fill=1)


def seite_empfehlung(d, zeichne, font, font_klein):
    a = d["aktuell"]
    if not a:
        return fehlerseite(zeichne, "KEINE", "DATEN", font)
    aussen = d["aussen"]
    tp_in = taupunkt(a.get("temp"), a.get("feuchte"))
    if aussen is None:
        zeichne.text((64, 22), "LÜFTUNG?", font=font, fill=1, anchor="mm")
        hinweis = "Ort im Web festlegen" if not d["ort"] else "Wetter nicht verfügbar"
        zeichne.text((64, 44), hinweis, font=font_klein, fill=1, anchor="mm")
        return
    tp_aus = taupunkt(aussen[0], aussen[1])
    delta = (tp_in - tp_aus) if tp_in is not None and tp_aus is not None else None
    if delta is None:
        zeilen = ["KEINE", "DATEN"]
    elif tp_aus >= tp_in:
        zeilen = ["FENSTER", "SCHLIESSEN"]
    elif delta >= TP_AB:
        zeilen = ["LÜFTEN", "EMPFOHLEN"]
    else:
        zeilen = ["NICHT LÜFTEN"]
    y = 20 if len(zeilen) > 1 else 26
    for z in zeilen:
        zeichne.text((64, y), z, font=font, fill=1, anchor="mm")
        y += 22
    zeichne.text(
        (64, 53),
        f"TP innen {zahl(tp_in)}°  außen {zahl(tp_aus)}°",
        font=font_klein, fill=1, anchor="mm",
    )


def seite_system(d, zeichne, font, font_klein):
    cpu, ram, sd = system_werte()
    for i, (name, wert) in enumerate((("CPU", cpu), ("RAM", ram), ("SD", sd))):
        y = i * 21
        zeichne.text((2, y), f"{name}  {zahl(wert)} %", font=font_klein, fill=1)
        zeichne.rectangle((2, y + 13, 125, y + 18), outline=1)
        if wert:
            füllung = int(121 * max(0.0, min(100.0, wert)) / 100)
            if füllung > 0:
                zeichne.rectangle((4, y + 15, 3 + füllung, y + 16), fill=1)


def pfeil(z, schwelle):
    if z is None or abs(z) < schwelle:
        return "→"
    return "↑" if z > 0 else "↓"


def pfeil_bild(zeichne, x, y, richtung):
    """Trend-Pfeil als Dreieck zeichnen (Schriften haben oft keine Pfeilzeichen)."""
    if richtung == "↑":
        zeichne.polygon([(x, y - 5), (x - 6, y + 4), (x + 6, y + 4)], fill=1)
    elif richtung == "↓":
        zeichne.polygon([(x, y + 5), (x - 6, y - 4), (x + 6, y - 4)], fill=1)
    else:
        zeichne.polygon([(x + 5, y), (x - 4, y - 6), (x - 4, y + 6)], fill=1)


def seite_trends(d, zeichne, font):
    daten = d["verlauf"] or []
    t = f = a = None
    if len(daten) >= 10:
        mitte = len(daten) // 2
        letzte = daten[-3:]
        frueher = daten[max(0, mitte - 1):mitte + 2]
        def ø(idx):
            lw = [r[idx] for r in letzte if r[idx] is not None]
            fw = [r[idx] for r in frueher if r[idx] is not None]
            if not lw or not fw:
                return None
            return sum(lw) / len(lw) - sum(fw) / len(fw)
        t, f = ø(1), ø(2)
        aa = [(absolute_feuchte(r[1], r[2]), r[0]) for r in letzte]
        fa = [(absolute_feuchte(r[1], r[2]), r[0]) for r in frueher]
        av = [x[0] for x in aa if x[0] is not None]
        bv = [x[0] for x in fa if x[0] is not None]
        if av and bv:
            a = sum(av) / len(av) - sum(bv) / len(bv)
    akt = d["aktuell"] or {}
    werte = (
        ("T", pfeil(t, TREND_SCHWELLE["temp"]), zahl(akt.get("temp")) + " °"),
        ("rF", pfeil(f, TREND_SCHWELLE["feuchte"]), zahl(akt.get("feuchte")) + " %"),
        ("aF", pfeil(a, TREND_SCHWELLE["abs"]),
         zahl(absolute_feuchte(akt.get("temp"), akt.get("feuchte"))) + " g/m³"),
    )
    for i, (name, pfe, wert) in enumerate(werte):
        y = i * 21
        zeichne.text((2, y + 2), name, font=font, fill=1)
        pfeil_bild(zeichne, 50, y + 9, pfe)
        zeichne.text((126, y + 2), wert, font=font, fill=1, anchor="ra")


def fehlerseite(zeichne, z1, z2=None, font=None):
    from PIL import ImageFont  # nur für die fallback-Größe
    f = font or ImageFont.load_default()
    if z2:
        zeichne.text((64, 22), z1, font=f, fill=1, anchor="mm")
        zeichne.text((64, 44), z2, font=f, fill=1, anchor="mm")
    else:
        zeichne.text((64, 32), z1, font=f, fill=1, anchor="mm")


def seite_rendern(seiten_id, d):
    """Ein PIL-Bild (1 Bit, 128x64) für die gewählte Seite bauen."""
    from PIL import Image, ImageDraw
    img = Image.new("1", (BREITE, HOEHE))
    zeichne = ImageDraw.Draw(img)
    font = font_holen(16)
    font_gross = font_holen(17)
    font_klein = font_holen(10)
    if seiten_id == "werte":
        seite_werte(d, zeichne, font)
    elif seiten_id == "empfehlung":
        seite_empfehlung(d, zeichne, font_gross, font_klein)
    elif seiten_id == "system":
        seite_system(d, zeichne, font, font_klein)
    elif seiten_id == "trends":
        seite_trends(d, zeichne, font)
    else:
        fehlerseite(zeichne, "UNBEKANNTE", "SEITE", font_gross)
    # Seitenanzeige: Punkte unten in der Mitte
    aktive = d.get("seiten") or []
    if aktive and seiten_id in aktive:
        gesamt = len(aktive)
        x0 = 64 - (gesamt * 8 - 4) // 2
        for i in range(gesamt):
            x = x0 + i * 8
            if i == aktive.index(seiten_id):
                zeichne.ellipse((x - 2, 59, x + 2, 63), fill=1)
            else:
                zeichne.ellipse((x - 2, 59, x + 2, 63), outline=1)
    return img


# --------------------------------------------------------------------- Start
def main():
    try:
        from PIL import Image  # noqa: F401  – nur prüfen, dass Pillow da ist
    except ImportError:
        print("Pillow fehlt: sudo apt install python3-pil")
        return 1

    fake_dir = os.environ.get("DISPLAY_FAKE")
    if fake_dir and fake_dir != "1":
        os.makedirs(fake_dir, exist_ok=True)
    elif fake_dir:
        fake_dir = "/tmp/display_fake"
        os.makedirs(fake_dir, exist_ok=True)

    def log(msg):
        print(f"[display] {msg}", flush=True)

    display = None
    if not fake_dir:
        display = bus_finden(log)
        if display is None:
            log(f"kein Display gefunden (I2C-Bus {I2C_KANDIDATEN});"
                " weiter ohne Anzeige – Einrichtung siehe Dateikopf")

    seiten_nr = 0
    zyklus = 0
    while True:
        d = daten_holen()
        seiten = d["seiten"] or []
        try:
            if seiten:
                id_ = seiten[seiten_nr % len(seiten)]
                img = seite_rendern(id_, d)
                name = id_
            else:
                from PIL import Image, ImageDraw
                img = Image.new("1", (BREITE, HOEHE))
                fehlerseite(ImageDraw.Draw(img), "IM WEB UNTER",
                            "EINSTELLUNGEN > DISPLAY", font_holen(13))
                name = "hinweis"
            if fake_dir:
                pfad = os.path.join(fake_dir, f"seite_{zyklus:03d}.png")
                img.save(pfad)
                log(f"{name} -> {pfad}")
            elif display:
                display.zeig(img.convert("1").tobytes())
        except Exception as e:
            log(f"Fehler beim Zeigen: {e}")
            if not fake_dir and display is None:
                display = bus_finden(log)
        zyklus += 1
        if seiten:
            seiten_nr = (seiten_nr + 1) % len(seiten)

        # Warten, aber auf Config-Änderungen im Web reagieren (halbe Sekunde)
        gesamt = max(2.0, d["intervall"])
        gewartet = 0.0
        while gewartet < gesamt:
            time.sleep(min(0.5, gesamt - gewartet))
            gewartet += 0.5
            neu = daten_holen()
            if neu["seiten"] != d["seiten"] or neu["intervall"] != d["intervall"]:
                d = neu
                break


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n[display] beendet")
