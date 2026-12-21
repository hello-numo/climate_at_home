#!/usr/bin/env python3
"""
Raumklima-Server für Raspberry Pi 4B + Adafruit AHT20 (I2C)

Verkabelung:  VIN -> 3.3V | GND -> GND | SCL -> GPIO 3 | SDA -> GPIO 2

Start:        python3 programm.py
Aufruf:       http://<IP-des-Pi>:5023   (von jedem Gerät im Netzwerk)

Keine externen Python-Pakete nötig (nur Standardbibliothek).
Messwerte werden in klima.db (SQLite) neben dieser Datei gespeichert.
"""

import csv
import email.utils
import fcntl
import io
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import struct
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    ZoneInfo = None

# ----------------------------------------------------------------- Konfiguration
# Werte aus der Datei .env neben programm.py (wird beim ersten Start angelegt).
BASIS = os.path.dirname(os.path.abspath(__file__))
DB_PFAD = os.path.join(BASIS, "klima.db")
ENV_PFAD = os.path.join(BASIS, ".env")
ENV_STANDARD = {
    "PORT": "5023",
    "DOKU_URL": "http://192.168.1.100/#dokumentation/raumklima",  # Hilfe & Verbesserungen
    "NTFY_TOKEN": "",  # optional: Access-Token für geschützte ntfy-Themen
}


def env_lesen():
    """Liest .env als Dict (KEY=VALUE, # = Kommentar). Fehlende Datei = leer."""
    werte = {}
    try:
        with open(ENV_PFAD, encoding="utf-8") as f:
            for zeile in f:
                zeile = zeile.strip()
                if not zeile or zeile.startswith("#") or "=" not in zeile:
                    continue
                k, v = zeile.split("=", 1)
                werte[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return werte


def env_laden():
    """Lädt .env in die Umgebung. Schon gesetzte Umgebungsvariablen haben Vorrang."""
    for k, v in env_lesen().items():
        if k and k not in os.environ and v != "":
            os.environ[k] = v


def env_schreiben(werte):
    """Schreibt die Schlüssel nach .env (Rechte 600, nur der Besitzer darf lesen)."""
    alle = {k: v for k, v in env_lesen().items() if k}
    alle.update(werte)
    zeilen = [
        "# Raumklima – Umgebungsvariablen (wird beim ersten Start automatisch angelegt)",
        "# Diese Datei enthält Schlüssel. Nicht weitergeben.",
    ]
    for k in list(ENV_STANDARD) + [k for k in alle if k not in ENV_STANDARD]:
        if k in alle:
            zeilen.append(f"{k}={alle[k]}")
    tmp = ENV_PFAD + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(zeilen) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, ENV_PFAD)


def env_erstelle():
    """Legt .env beim ersten Start an, falls sie fehlt. Liefert True, wenn neu angelegt."""
    if os.path.exists(ENV_PFAD):
        return False
    env_schreiben(dict(ENV_STANDARD))
    return True


env_laden()
try:
    PORT = int(os.environ.get("PORT") or 5023)
except ValueError:
    PORT = 5023
DOKU_URL = os.environ.get("DOKU_URL") or ENV_STANDARD["DOKU_URL"]
I2C_BUS = 1
AHT20_ADRESSE = 0x38

I2C_SLAVE = 0x0703  # ioctl-Konstante von Linux
ZUKUNFT = 4102444800  # Jahr 2100, als "kein Ende"

BEREICHE = {
    "1h": 3600,
    "3h": 3 * 3600,
    "6h": 6 * 3600,
    "24h": 24 * 3600,
    "3d": 3 * 86400,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
    "alles": None,
}

# Lüftungsassistent: wann eine Lüftung beginnt und wann das Fenster zu sein kann.
# Erkennung und Bewertung arbeiten mit der absoluten Luftfeuchte (g/m³), weil
# nur sie zeigt, wie viel Wasserdampf tatsächlich in der Raumluft steckt.
LUEFT_START_ABFALL = 0.8  # g/m³: Abfall der abs. Feuchte, der eine Lüftung startet
LUEFT_START_TEMP = 0.8  # °C: Abfall der Temperatur, der eine Lüftung startet (0 = aus)
LUEFT_START_ZEIT = 600  # Sekunden: Fenster, in dem dieser Abfall erkannt wird
LUEFT_STABIL_ABFALL = 0.15  # g/m³: Abfall über das Zeitfenster, der noch als "sinkend" gilt
LUEFT_SCHLIESSEN_ZEIT = 900  # Sekunden: so lange bleibt der "Fenster zu"-Hinweis stehen
LUEFT_WIRKSAM_FAKTOR = 1.5  # ab LUEFT_START_ABFALL × Faktor gilt die Lüftung als effektiv
LUEFT_ERHOLUNG_ZEIT = 30 * 60  # Sekunden: Temperatur-Erholung nach dem Lüften beobachten

# Messwerte werden im RAM gepuffert und erst gesammelt in die SQLite-DB
# geschrieben, damit die SD-Karte nicht für jede Messung einen eigenen
# Schreibzyklus (commit + WAL-Anhang) bekommt.
PUFFER_ZEIT = 30 * 60  # Sekunden: spätestens dann wird der Puffer geschrieben
PUFFER_MAX = 240  # Zeilen: harte Grenze im RAM (bei 10-s-Intervall ≈ 40 Min)

STANDARD_EINSTELLUNGEN = {
    "intervall": 60.0,
    "temp_offset": 0.0,
    "tag_start": 7.0,  # "Tagsüber" beginnt um 07:00 Uhr
    "nacht_start": 22.0,  # "Nacht" beginnt um 22:00 Uhr
    "lueften_schwelle": 65.0,  # ab dieser Luftfeuchte: "Jetzt lüften"
    "lueften_ziel": 50.0,  # darunter: "Nicht lüften nötig"
    "lueft_min_abfall": 0.8,  # g/m³: Abfall der abs. Feuchte, ab dem gelüftet wird
    "lueft_min_temp": 0.8,  # °C: Abfall der Temperatur, ab dem gelüftet wird (0 = aus)
    "lueft_stabil_min": 5.0,  # Minuten ohne nennenswerten Abfall: Fenster zu
    "lueft_min_dauer": 5.0,  # Minuten: kürzere Lüftungen gelten als "zu kurz"
    "lueft_max_dauer": 45.0,  # Minuten: längere Lüftungen gelten als "zu lang"
    "ort_lat": 0.0,  # Ort für das Außenwetter (Open-Meteo); 0 = nicht gesetzt
    "ort_lon": 0.0,
    "ort_name": "",
    "ntfy_regeln": [],  # Liste von Regeln (siehe ntfy-Sektion unten); Intervall liegt pro Regel
    "ntfy_zustand": [],  # Zustand je Regel (Delta-Vorherwerte, letzte Auslösung) – intern
    "display_intervall": 5.0,  # Sekunden pro Seite auf dem OLED-Display (display.py)
    "display_seiten": ["werte", "empfehlung", "system", "trends"],  # Reihenfolge der Display-Seiten
    # LCD am Arduino (siehe webconfig.md): 3 Seiten, je 2 Zeilen mit {var}-Platzhaltern
    "lcd_seiten": [
        ["T {temp} {pfeil}", "aF {abs} {pfeil}"],
        ["rF {feuchte}", "{lueften}"],
        ["{zeit}", "{datum}"],
    ],
    "lcd_wechsel": "button",  # "button" = nur Taster, "auto" = Seitenwechsel nach lcd_iv
    "lcd_iv": 60.0,  # Sekunden pro Seite im Auto-Modus (UI zeigt Minuten)
    "lcd_backlight": 1.0,  # 1 = Backlight an, 0 = aus (außerhalb der Schlafzeit)
    "lcd_schlaf_an": "22:00",  # Backlight aus von ... bis ... ("" = Schlafmodus aus)
    "lcd_schlaf_aus": "07:00",
    "lcd_schlaflicht": "aus",  # in der Schlafzeit: "aus" (Taster weckt 15 s) oder "an"
    # Sync-Intervall Pi → Arduino (Sekunden); 0 = kein automatischer Sync
    "lcd_sync_iv": 300.0,  # 5 Minuten
    # Uhrzeit-Sync ans Arduino: alle ... Sekunden (0 = Uhr nur einmal setzen)
    "lcd_zeit_sync": 7200.0,  # 2 Stunden
    # Zeitzone für Uhrzeit und Datum (IANA-Name, z. B. "Europe/Berlin")
    "zeitzone": "Europe/Berlin",
}

# Zeitserver für den Uhrzeit-Abgleich (NTP, UDP Port 123; HTTP als Rückfall)
ZEIT_SERVER = ["pool.ntp.org", "time.cloudflare.com"]
ZEIT_HTTP_SERVER = "https://www.cloudflare.com"
ZEIT_SYNC_INTERVALL = 6 * 3600  # Sekunden: alle 6 Stunden neu abgleichen
# Auswahl für die Einstellungen (die Anzeige unterstützt alle IANA-Zeitzonen)
ZEITZONEN = [
    "Europe/Berlin", "Europe/Vienna", "Europe/Zurich", "Europe/London", "Europe/Dublin",
    "Europe/Paris", "Europe/Amsterdam", "Europe/Brussels", "Europe/Copenhagen",
    "Europe/Oslo", "Europe/Stockholm", "Europe/Helsinki", "Europe/Madrid",
    "Europe/Rome", "Europe/Lisbon", "Europe/Prague", "Europe/Warsaw",
    "Europe/Budapest", "Europe/Athens", "Europe/Bucharest", "Europe/Kyiv",
    "Europe/Istanbul", "Europe/Moscow", "UTC",
    "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles",
    "America/Toronto", "America/Mexico_City", "America/Sao_Paulo",
    "Asia/Dubai", "Asia/Kolkata", "Asia/Bangkok", "Asia/Singapore",
    "Asia/Hong_Kong", "Asia/Shanghai", "Asia/Tokyo", "Asia/Seoul",
    "Australia/Perth", "Australia/Sydney", "Pacific/Auckland",
    "Africa/Cairo", "Africa/Johannesburg", "Africa/Lagos",
]

ZEIT_LOCK = threading.Lock()
ZEIT_OFFSET = 0.0  # Sekunden: Zeitserver minus Systemuhr
ZEIT_STATUS = {
    "synchronisiert": False,
    "offset": 0.0,
    "quelle": "",
    "server_zeit": None,
    "letzte": None,
    "fehler": None,
}


def jetzt_ts():
    """Aktuelle Unix-Zeit inklusive Abgleich mit dem Zeitserver."""
    return time.time() + ZEIT_OFFSET


def zeitzone_name():
    try:
        if DB is not None:
            name = str(DB.einstellungen().get("zeitzone") or "").strip()
            if name:
                return name
    except Exception:
        pass
    return STANDARD_EINSTELLUNGEN["zeitzone"]


def zeitzone_obj(name=None):
    if ZoneInfo is None:
        return None
    name = name or zeitzone_name()
    try:
        return ZoneInfo(name)
    except Exception:
        try:
            return ZoneInfo(STANDARD_EINSTELLUNGEN["zeitzone"])
        except Exception:
            return None


def zeitzone_gueltig(name):
    if not isinstance(name, str) or not name.strip() or len(name) > 64:
        return False
    if ZoneInfo is not None:
        try:
            ZoneInfo(name)
            return True
        except Exception:
            return False
    return name in ZEITZONEN


def jetzt_datetime():
    """Aktuelle Ortszeit in der gewählten Zeitzone (mit Zeitserver-Abgleich)."""
    z = zeitzone_obj()
    if z is not None:
        return datetime.fromtimestamp(jetzt_ts(), z)
    return datetime.fromtimestamp(jetzt_ts())


def zeit_formatieren(ts, muster="%Y-%m-%d %H:%M:%S"):
    """Unix-Zeit in der gewählten Zeitzone als Text formatieren."""
    z = zeitzone_obj()
    if z is not None:
        return datetime.fromtimestamp(ts, z).strftime(muster)
    return datetime.fromtimestamp(ts).strftime(muster)


def _ntp_zeit(server, timeout=1.5):
    """Fragt einen NTP-Zeitserver per UDP (Port 123) und liefert Unix-Sekunden."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(b"\x1b" + 47 * b"\0", (server, 123))
        daten, _ = s.recvfrom(48)
    if len(daten) < 48:
        raise OSError("NTP-Antwort zu kurz")
    sek, bruch = struct.unpack("!II", daten[40:48])
    if sek < 2208988800:  # vor 1970
        raise OSError("Ungültige NTP-Zeit")
    return (sek - 2208988800) + bruch / 2 ** 32


def _http_zeit(url=ZEIT_HTTP_SERVER, timeout=2.0):
    """Rückfall: Uhrzeit aus dem Date-Kopf einer HTTPS-Antwort (ganze Sekunden)."""
    req = Request(url, headers={"User-Agent": "Raumklima/1.0"}, method="HEAD")
    with urlopen(req, timeout=timeout) as r:
        kopf = r.headers.get("Date")
    if not kopf:
        raise OSError("Kein Date-Kopf")
    return email.utils.parsedate_to_datetime(kopf).timestamp()


def zeit_status():
    with ZEIT_LOCK:
        st = dict(ZEIT_STATUS)
    jetzt = jetzt_datetime()
    st["jetzt"] = int(jetzt_ts())
    st["lokal"] = jetzt.strftime("%Y-%m-%d %H:%M:%S")
    st["zeitzone"] = zeitzone_name()
    st["zone"] = jetzt.strftime("%z")
    return st


def zeit_abgleichen():
    """Holt die Uhrzeit von einem Zeitserver und merkt sich den Unterschied zur Systemuhr.

    Die Systemuhr selbst wird nicht verändert (das braucht root). Stattdessen
    rechnet die App den Unterschied auf alle Zeitstempel und Anzeigen drauf.
    Gibt den Status zurück.
    """
    global ZEIT_OFFSET
    server_ts, quelle, fehler = None, "", None
    for srv in ZEIT_SERVER:
        try:
            server_ts, quelle = _ntp_zeit(srv), srv
            break
        except Exception as e:
            fehler = str(e)
    if server_ts is None:
        try:
            server_ts, quelle = _http_zeit(), ZEIT_HTTP_SERVER
        except Exception as e:
            fehler = (fehler + " / " if fehler else "") + str(e)
    if server_ts is None:
        with ZEIT_LOCK:
            ZEIT_STATUS["fehler"] = fehler or "Kein Zeitserver erreichbar"
        return zeit_status()
    offset = server_ts - time.time()
    with ZEIT_LOCK:
        ZEIT_OFFSET = offset
        ZEIT_STATUS.update({
            "synchronisiert": True,
            "offset": round(offset, 3),
            "quelle": quelle,
            "server_zeit": int(server_ts),
            "letzte": int(server_ts),
            "fehler": None,
        })
    return zeit_status()


def zeit_thread():
    """Gleicht die Uhr regelmäßig mit dem Zeitserver ab."""
    while True:
        time.sleep(ZEIT_SYNC_INTERVALL)
        try:
            zeit_abgleichen()
        except Exception:
            pass


# Bekannte Seiten des OLED-Displays (siehe display.py)
DISPLAY_SEITEN_IDS = ("werte", "empfehlung", "system", "trends")

# Blöcke für das LCD am Arduino (Reihenfolge = Palette in der Weboberfläche).
# Der Wert erscheint ohne Label; was davor steht, tippt man als Präfix in der UI.
LCD_BLOECKE = {
    "temp": "Temperatur",
    "feuchte": "Luftfeuchte",
    "abs": "Absolute Feuchte",
    "taupunkt": "Taupunkt",
    "lueften": "Lüften",
    "cpu": "CPU",
    "ram": "RAM",
    "zeit": "Uhrzeit",
    "datum": "Datum",
    "pfeil": "Trend-Pfeil",
}
# Schwellen für die Trend-Pfeile (°C bzw. g/m³), wie in display.py
LCD_TREND_SCHWELLE = {"temp": 0.3, "abs": 0.3}

# Absolute Luftfeuchte in g/m³ aus Temperatur (°C) und relativer Feuchte (%):
#   AF = (216,7 × (rF / 100) × 6,112 × e^(17,62 × T / (243,12 + T))) / (T + 273,15)
ABS_SQL = (
    "216.7 * (feuchte / 100.0) * 6.112 "
    "* exp(17.62 * temp / (243.12 + temp)) / (temp + 273.15)"
)


def absolute_feuchte(temp, feuchte):
    """Absolute Luftfeuchte in g/m³ aus Temperatur (°C) und relativer Feuchte (%)."""
    return (
        216.7
        * (feuchte / 100.0)
        * 6.112
        * math.exp(17.62 * temp / (243.12 + temp))
        / (temp + 273.15)
    )

def dewpoint(temp, feuchte):
    """Taupunkt in °C aus Temperatur (°C) und relativer Feuchte (%) (Magnus-Formel)."""
    a = math.log(feuchte / 100.0) + (17.62 * temp) / (243.12 + temp)
    return 243.12 * a / (17.62 - a)


def _gleitender_median(werte):
    """Median über je drei benachbarte Messpunkte – dämpft einzelne Ausreißer."""
    n = len(werte)
    ergebnis = []
    for k in range(n):
        fenster = werte[max(0, k - 1):min(n, k + 2)]
        ergebnis.append(sorted(fenster)[len(fenster) // 2])
    return ergebnis


def lueft_analyse(zeilen, konst):
    """Erkennt Lüftungen in einer Zeitreihe (ts, temp, feuchte), aufsteigend sortiert.

    Eine Lüftung beginnt, wenn die absolute Luftfeuchte UND die Temperatur
    innerhalb von 10 Minuten deutlich fallen. Einzelne Ausreißer werden vorher
    mit einem gleitenden Median (3 Messpunkte) geglättet. Die Lüftung endet,
    wenn die Feuchte über das eingestellte Zeitfenster nicht mehr nennenswert
    sinkt – dann kann das Fenster zu.
    """
    min_abfall = max(0.2, float(konst.get("lueft_min_abfall", LUEFT_START_ABFALL)))
    min_temp = max(0.0, float(konst.get("lueft_min_temp", LUEFT_START_TEMP)))
    stabil_zeit = max(60, int(float(konst.get("lueft_stabil_min", 5.0)) * 60))
    min_dauer = max(60, int(float(konst.get("lueft_min_dauer", 5.0)) * 60))
    max_dauer = max(min_dauer + 60, int(float(konst.get("lueft_max_dauer", 45.0)) * 60))
    wirksam = min_abfall * LUEFT_WIRKSAM_FAKTOR
    roh = [
        (ts, temp, feuchte, absolute_feuchte(temp, feuchte)) for ts, temp, feuchte in zeilen
    ]
    n = len(roh)
    if n < 5:
        return []
    ts = [p[0] for p in roh]
    temps = _gleitender_median([p[1] for p in roh])
    absw = _gleitender_median([p[3] for p in roh])
    ereignisse = []
    i = 0
    j = 0  # ältester Punkt im Start-Fenster von i
    skip_ts = -1  # bis zu dieser Zeit nach einer Lüftung nicht neu erkennen
    while i < n:
        if ts[i] <= skip_ts:
            i += 1
            continue
        while j < i and ts[j] < ts[i] - LUEFT_START_ZEIT:
            j += 1
        if i - j < 3:  # zu wenig Punkte im Fenster für einen Vergleich
            i += 1
            continue
        k_hoch = max(range(j, i), key=lambda k: absw[k])
        if (absw[i] <= absw[k_hoch] - min_abfall
                and temps[k_hoch] - temps[i] >= min_temp):
            # Start ist das Ende des Plateaus vor dem Abfall, nicht der früheste
            # Höchstwert im Fenster (sonst misst die Dauer auch die Ruhephase mit).
            plateau = absw[k_hoch] - max(0.05, min_abfall * 0.15)
            start_k = k_hoch
            for m in range(i, k_hoch, -1):
                if absw[m] >= plateau:
                    start_k = m
                    break
            k_min = start_k  # tiefster Punkt der Lüftung
            s = start_k  # ältester Punkt im Stabilisierungs-Fenster
            # Ab dem Auslöser weiterlaufen: kurz nach dem Höchstwert kann die
            # Feuchte noch unverändert sein, obwohl der Abfall schon im Gange ist.
            k = i
            while k < n:
                while s < k and ts[s] < ts[k] - stabil_zeit:
                    s += 1
                if absw[k] < absw[k_min]:
                    k_min = k
                    k += 1
                    continue
                # Fällt die Feuchte über das Zeitfenster noch nennenswert
                # (Vergleich mit dem höchsten Wert im Fenster)?
                fenster_max = max(absw[m] for m in range(s, k + 1))
                if fenster_max - absw[k] > LUEFT_STABIL_ABFALL:
                    k += 1
                    continue
                break  # stabilisiert – Fenster kann zu
            aktiv = k >= n
            k_end = n - 1 if aktiv else k
            ts_start, temp_start, _, af_start = roh[start_k]
            ts_end, temp_end, _, _ = roh[k_end]
            _, _, _, af_end = roh[k_min]
            dauer = max(1, ts_end - ts_start)
            abfall = af_start - af_end
            if dauer < min_dauer:
                bewertung = "zu kurz"
            elif dauer > max_dauer:
                bewertung = "zu lang"
            elif abfall < wirksam:
                bewertung = "schwach"
            else:
                bewertung = "effektiv"
            # Temperatur-Erholung: wie stark ist die Temperatur in den folgenden
            # LUEFT_ERHOLUNG_ZEIT Sekunden wieder gestiegen (falls Daten reichen)?
            temp_erholung, erholung_dauer = None, None
            if not aktiv:
                ziel = ts_end + LUEFT_ERHOLUNG_ZEIT
                r = k_end
                while r + 1 < n and roh[r + 1][0] <= ziel:
                    r += 1
                if r > k_end:
                    erholung_dauer = roh[r][0] - ts_end
                    temp_erholung = roh[r][1] - temp_end
            ereignisse.append(
                {
                    "start": ts_start,
                    "ende": ts_end,
                    "dauer": dauer,
                    "aktiv": aktiv,
                    "abs_von": af_start,
                    "abs_bis": af_end,
                    "abfall": abfall,
                    "temp_von": temp_start,
                    "temp_bis": temp_end,
                    "temp_delta": temp_end - temp_start,
                    "temp_erholung": temp_erholung,
                    "erholung_dauer": erholung_dauer,
                    "bewertung": bewertung,
                }
            )
            # Nach der Lüftung erst wieder neu suchen, wenn der alte Höchstwert
            # aus dem 10-Minuten-Fenster gefallen ist – sonst wird derselbe
            # Abfall gleich mehrfach erkannt.
            skip_ts = max(ts_end, ts_start + LUEFT_START_ZEIT)
            i = n if aktiv else max(i + 1, k_end + 1, k + 1)
            j = max(j, i)
            continue
        i += 1
    return ereignisse


def lueft_status(ereignisse, zeilen, jetzt, konst):
    """Aktueller Zustand des Lüftungsassistenten:
    "lueftung" = Feuchte sinkt gerade, "fertig" = Fenster schließen, "ruhe" = nichts."""
    stabil_abfall = LUEFT_STABIL_ABFALL
    if not ereignisse:
        return {"phase": "ruhe"}
    letztes = ereignisse[-1]
    if letztes["aktiv"]:
        return dict(letztes, phase="lueftung")
    if jetzt - letztes["ende"] > LUEFT_SCHLIESSEN_ZEIT:
        return {"phase": "ruhe"}
    nachher = [z for z in zeilen if z[0] > letztes["ende"]]
    if nachher:
        letzte_af = absolute_feuchte(nachher[-1][1], nachher[-1][2])
        if letzte_af - letztes["abs_bis"] > max(0.3, stabil_abfall * 2):
            return {"phase": "ruhe"}  # Feuchte steigt wieder – Fenster wurde geschlossen
    return dict(letztes, phase="fertig")


def _sql_math():
    """Prüft, ob die SQLite-Bibliothek exp() kennt (Math-Funktionen)."""
    try:
        sqlite3.connect(":memory:").execute("SELECT exp(1)").fetchone()
        return True
    except Exception:
        return False


MIT_SQL_MATH = _sql_math()


# ----------------------------------------------------------------- Sensor
def crc8(daten):
    """CRC-8 des AHT20 (Polynom 0x31, Startwert 0xFF)."""
    crc = 0xFF
    for byte in daten:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


class AHT20:
    def __init__(self, bus=I2C_BUS, adresse=AHT20_ADRESSE):
        self.fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        try:
            fcntl.ioctl(self.fd, I2C_SLAVE, adresse)
            self._initialisieren()
        except Exception:
            self.schliessen()
            raise

    def schliessen(self):
        try:
            os.close(self.fd)
        except OSError:
            pass

    def _initialisieren(self):
        time.sleep(0.04)
        os.write(self.fd, bytes([0xBA]))  # Soft-Reset
        time.sleep(0.03)
        status = os.read(self.fd, 1)[0]
        if not status & 0x08:  # nicht kalibriert -> Kalibrierung starten
            os.write(self.fd, bytes([0xBE, 0x08, 0x00]))
            time.sleep(0.02)

    def lesen(self):
        """Gibt (Temperatur in °C, relative Feuchte in %) zurück."""
        os.write(self.fd, bytes([0xAC, 0x33, 0x00]))
        time.sleep(0.09)
        for _ in range(10):
            d = os.read(self.fd, 7)
            if len(d) == 7 and not d[0] & 0x80:
                break
            time.sleep(0.01)
        else:
            raise IOError("Sensor antwortet nicht (busy)")
        if crc8(d[:6]) != d[6]:
            raise IOError("Prüfsummenfehler beim Lesen")
        roh_feuchte = (d[1] << 12) | (d[2] << 4) | (d[3] >> 4)
        roh_temp = ((d[3] & 0x0F) << 16) | (d[4] << 8) | d[5]
        feuchte = roh_feuchte / 1048576 * 100
        temp = roh_temp / 1048576 * 200 - 50
        return temp, max(0.0, min(100.0, feuchte))


# ----------------------------------------------------------------- Datenbank
class Datenbank:
    def __init__(self, pfad):
        self.lock = threading.Lock()
        self.pfad = pfad
        self.con = sqlite3.connect(pfad, check_same_thread=False)
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute(
            "CREATE TABLE IF NOT EXISTS messung ("
            "ts INTEGER PRIMARY KEY, temp REAL NOT NULL, feuchte REAL NOT NULL)"
        )
        self.con.execute(
            "CREATE TABLE IF NOT EXISTS einstellung ("
            "schluessel TEXT PRIMARY KEY, wert TEXT NOT NULL)"
        )
        self.con.commit()
        self.puffer = []  # gepufferte Messwerte (ts, temp, feuchte) im RAM
        self.puffer_seit = time.time()

    def speichern(self, ts, temp, feuchte):
        """Nimmt den Messwert nur im RAM auf – geschrieben wird in flush()."""
        with self.lock:
            self.puffer.append((ts, temp, feuchte))

    def flush(self):
        """Schreibt alle gepufferten Messwerte mit einem einzigen commit."""
        with self.lock:
            self._flush_unter_lock()

    def flush_wenn_faellig(self):
        """Schreibt den Puffer, sobald PUFFER_ZEIT vergangen oder er voll ist."""
        with self.lock:
            if (
                len(self.puffer) < PUFFER_MAX
                and time.time() - self.puffer_seit < PUFFER_ZEIT
            ):
                return
            self._flush_unter_lock()

    def _flush_unter_lock(self):
        if not self.puffer:
            return
        self.con.executemany(
            "INSERT OR REPLACE INTO messung VALUES (?,?,?)", self.puffer
        )
        self.con.commit()
        self.puffer = []
        self.puffer_seit = time.time()

    def zeilen(self, von, bis=ZUKUNFT):
        """Messwerte inklusive noch nicht geschriebenem Puffer (sofort aktuell)."""
        self.flush_wenn_faellig()
        with self.lock:
            db = self.con.execute(
                "SELECT ts, temp, feuchte FROM messung WHERE ts>=? AND ts<=? ORDER BY ts",
                (von, bis),
            ).fetchall()
            puf = [r for r in self.puffer if von <= r[0] <= bis]
        if not puf:
            return db
        # Pufferzeilen sind die neuesten -> hinten anhängen reicht
        return list(db) + puf

    def tabelle(self, von, bis, limit, offset):
        self.flush_wenn_faellig()
        with self.lock:
            gesamt = self.con.execute(
                "SELECT COUNT(*) FROM messung WHERE ts>=? AND ts<=?", (von, bis)
            ).fetchone()[0]
            puf = sorted(
                (r for r in self.puffer if von <= r[0] <= bis),
                key=lambda r: r[0],
                reverse=True,
            )
            gesamt += len(puf)
            if offset < len(puf):
                # In DESC-Ausgabe stehen die Pufferzeilen ganz vorn
                kopf = list(puf[offset : offset + limit])
                rest = limit - len(kopf)
                db_teil = self.con.execute(
                    "SELECT ts, temp, feuchte FROM messung WHERE ts>=? AND ts<=? "
                    "ORDER BY ts DESC LIMIT ? OFFSET ?",
                    (von, bis, rest, 0),
                ).fetchall()
                return gesamt, kopf + db_teil
            zeilen = self.con.execute(
                "SELECT ts, temp, feuchte FROM messung WHERE ts>=? AND ts<=? "
                "ORDER BY ts DESC LIMIT ? OFFSET ?",
                (von, bis, limit, offset - len(puf)),
            ).fetchall()
            return gesamt, zeilen

    def statistik(self, von, bis):
        self.flush_wenn_faellig()
        with self.lock:
            c = self.con
            puf = [r for r in self.puffer if von <= r[0] <= bis]
            anzahl, avg_t, avg_f = c.execute(
                "SELECT COUNT(*), AVG(temp), AVG(feuchte) FROM messung "
                "WHERE ts>=? AND ts<=?",
                (von, bis),
            ).fetchone()
            if not anzahl and not puf:
                return {"anzahl": 0}
            if puf:
                # Aggregate aus DB und Puffer kombinieren (Puffer = neueste Werte)
                n = anzahl + len(puf)
                avg_t = ((avg_t or 0.0) * anzahl + sum(r[1] for r in puf)) / n
                avg_f = ((avg_f or 0.0) * anzahl + sum(r[2] for r in puf)) / n
            else:
                n = anzahl

            def sql_extrem(feld, richtung):
                z = c.execute(
                    f"SELECT {feld}, ts FROM messung WHERE ts>=? AND ts<=? "
                    f"ORDER BY {feld} {richtung} LIMIT 1",
                    (von, bis),
                ).fetchone()
                return {"wert": z[0], "ts": z[1]} if z else None

            def kombiniere(db_ext, puf_paare, richtung):
                """Klein-/Größtes aus SQL-Extrem und Pufferpaaren [(wert, ts), …]."""
                best = db_ext
                for w, ts in puf_paare:
                    if best is None or (
                        w < best["wert"] if richtung == "ASC" else w > best["wert"]
                    ):
                        best = {"wert": w, "ts": ts}
                return best

            erg = {
                "anzahl": n,
                "temp": {
                    "avg": avg_t,
                    "min": kombiniere(
                        sql_extrem("temp", "ASC"), [(r[1], r[0]) for r in puf], "ASC"
                    ),
                    "max": kombiniere(
                        sql_extrem("temp", "DESC"), [(r[1], r[0]) for r in puf], "DESC"
                    ),
                },
                "feuchte": {
                    "avg": avg_f,
                    "min": kombiniere(
                        sql_extrem("feuchte", "ASC"), [(r[2], r[0]) for r in puf], "ASC"
                    ),
                    "max": kombiniere(
                        sql_extrem("feuchte", "DESC"), [(r[2], r[0]) for r in puf], "DESC"
                    ),
                },
            }
            if MIT_SQL_MATH:
                a = c.execute(
                    f"SELECT AVG({ABS_SQL}) FROM messung WHERE ts>=? AND ts<=?",
                    (von, bis),
                ).fetchone()[0]
                puf_abs = [(absolute_feuchte(r[1], r[2]), r[0]) for r in puf]
                erg["absfeuchte"] = {
                    "avg": ((a or 0.0) * anzahl + sum(w for w, _ in puf_abs)) / n
                    if puf
                    else a,
                    "min": kombiniere(
                        sql_extrem(f"({ABS_SQL})", "ASC"), puf_abs, "ASC"
                    ),
                    "max": kombiniere(
                        sql_extrem(f"({ABS_SQL})", "DESC"), puf_abs, "DESC"
                    ),
                }
            else:
                werte = [
                    (absolute_feuchte(t, f), ts)
                    for t, f, ts in c.execute(
                        "SELECT temp, feuchte, ts FROM messung WHERE ts>=? AND ts<=?",
                        (von, bis),
                    )
                ] + [(absolute_feuchte(r[1], r[2]), r[0]) for r in puf]
                lo = min(werte, key=lambda z: z[0])
                hi = max(werte, key=lambda z: z[0])
                erg["absfeuchte"] = {
                    "avg": sum(z[0] for z in werte) / len(werte),
                    "min": {"wert": lo[0], "ts": lo[1]},
                    "max": {"wert": hi[0], "ts": hi[1]},
                }
            return erg

    def tage(self, von, bis, offset):
        """Pro Tag: [Tag, Anzahl, Ø/Min/Max Temperatur, Ø/Min/Max Feuchte,
        Ø/Min/Max absoluter Feuchte (falls verfügbar)].
        offset = Sekunden zwischen UTC und Ortszeit des Betrachters."""
        abs_spalten = (
            f", AVG({ABS_SQL}), MIN({ABS_SQL}), MAX({ABS_SQL})" if MIT_SQL_MATH else ""
        )
        self.flush_wenn_faellig()
        with self.lock:
            zeilen = self.con.execute(
                "SELECT (ts + ?) / 86400, COUNT(*), AVG(temp), MIN(temp), MAX(temp), "
                f"AVG(feuchte), MIN(feuchte), MAX(feuchte){abs_spalten} FROM messung "
                "WHERE ts>=? AND ts<=? GROUP BY 1 ORDER BY 1",
                (offset, von, bis),
            ).fetchall()
            puf = [r for r in self.puffer if von <= r[0] <= bis]

            # Puffer je Tag zusammenfassen (inkl. absoluter Feuchte)
            pt = {}
            for ts, temp, feuchte in puf:
                tag = (ts + offset) // 86400
                w = absolute_feuchte(temp, feuchte)
                s = pt.get(tag)
                if s is None:
                    s = pt[tag] = {
                        "n": 0, "sum_t": 0.0, "min_t": temp, "max_t": temp,
                        "sum_f": 0.0, "min_f": feuchte, "max_f": feuchte,
                        "sum_a": 0.0, "min_a": w, "max_a": w,
                    }
                s["n"] += 1
                s["sum_t"] += temp
                s["sum_f"] += feuchte
                s["sum_a"] += w
                s["min_t"] = min(s["min_t"], temp)
                s["max_t"] = max(s["max_t"], temp)
                s["min_f"] = min(s["min_f"], feuchte)
                s["max_f"] = max(s["max_f"], feuchte)
                s["min_a"] = min(s["min_a"], w)
                s["max_a"] = max(s["max_a"], w)

            sql_tage = {z[0]: z for z in zeilen}
            aus = []
            for tag in sorted(set(sql_tage) | set(pt)):
                z = sql_tage.get(tag)
                s = pt.get(tag)
                if z and s:
                    n = z[1] + s["n"]
                    row = [
                        tag, n,
                        (z[2] * z[1] + s["sum_t"]) / n,
                        min(z[3], s["min_t"]), max(z[4], s["max_t"]),
                        (z[5] * z[1] + s["sum_f"]) / n,
                        min(z[6], s["min_f"]), max(z[7], s["max_f"]),
                    ]
                    if MIT_SQL_MATH:
                        row += [
                            (z[8] * z[1] + s["sum_a"]) / n,
                            min(z[9], s["min_a"]), max(z[10], s["max_a"]),
                        ]
                elif s:
                    row = [
                        tag, s["n"], s["sum_t"] / s["n"], s["min_t"], s["max_t"],
                        s["sum_f"] / s["n"], s["min_f"], s["max_f"],
                    ]
                    if MIT_SQL_MATH:
                        row += [s["sum_a"] / s["n"], s["min_a"], s["max_a"]]
                else:
                    row = list(z)
                aus.append([row[0], row[1]] + [round(v, 2) for v in row[2:]])

            if not MIT_SQL_MATH and aus:
                # Absolute Feuchte je Tag nachrechnen, wenn SQLite kein exp() kennt
                summen = {}
                for tag, temp, feuchte in self.con.execute(
                    "SELECT (ts + ?) / 86400, temp, feuchte FROM messung "
                    "WHERE ts>=? AND ts<=?",
                    (offset, von, bis),
                ):
                    w = absolute_feuchte(temp, feuchte)
                    s = summen.setdefault(tag, [0.0, w, w])
                    s[0] += w
                    if w < s[1]:
                        s[1] = w
                    if w > s[2]:
                        s[2] = w
                for tag, s in pt.items():
                    e = summen.setdefault(tag, [0.0, s["min_a"], s["max_a"]])
                    e[0] += s["sum_a"]
                    e[1] = min(e[1], s["min_a"])
                    e[2] = max(e[2], s["max_a"])
                for r in aus:
                    s = summen.get(r[0])
                    if s:
                        r += [round(s[0] / r[1], 2), round(s[1], 2), round(s[2], 2)]
            return aus

    def einstellungen(self):
        werte = dict(STANDARD_EINSTELLUNGEN)
        with self.lock:
            for k, v in self.con.execute("SELECT schluessel, wert FROM einstellung"):
                if k not in werte:
                    continue
                if k in ("ort_name", "ntfy_regeln", "ntfy_zustand", "display_seiten",
                         "lcd_seiten", "lcd_wechsel", "lcd_schlaf_an", "lcd_schlaf_aus",
                         "lcd_schlaflicht", "zeitzone"):
                    werte[k] = str(v)
                    continue
                try:
                    werte[k] = float(v)
                except ValueError:
                    pass
        for k in ("ntfy_regeln", "ntfy_zustand", "display_seiten", "lcd_seiten"):
            if isinstance(werte.get(k), str):
                try:
                    werte[k] = json.loads(werte[k])
                except ValueError:
                    werte[k] = []
            if not isinstance(werte.get(k), list):
                werte[k] = []
        werte["display_seiten"] = list(
            dict.fromkeys(s for s in werte["display_seiten"] if s in DISPLAY_SEITEN_IDS)
        )
        # lcd_seiten auf das aktuelle Schema bringen (auch alte Konfigurationen)
        werte["lcd_seiten"] = _lcd_seiten_normalisieren(
            werte.get("lcd_seiten") or STANDARD_EINSTELLUNGEN["lcd_seiten"]
        )
        # String-Optionen gegen Schrott aus der DB sichern
        werte["lcd_wechsel"] = "auto" if str(werte.get("lcd_wechsel")) == "auto" else "button"
        werte["lcd_schlaflicht"] = "an" if str(werte.get("lcd_schlaflicht")) == "an" else "aus"
        return werte

    def setze_einstellung(self, schluessel, wert):
        with self.lock:
            self.con.execute(
                "INSERT OR REPLACE INTO einstellung VALUES (?,?)", (schluessel, str(wert))
            )
            self.con.commit()

    def sicherung(self):
        """Konsistente Kopie der gesamten Datenbank (inkl. WAL) als Bytes."""
        self.flush()  # gepufferte Werte sollen in der Sicherung enthalten sein
        with self.lock:
            fd, pfad = tempfile.mkstemp(suffix=".db", prefix="klima_export_")
            os.close(fd)
            try:
                ziel = sqlite3.connect(pfad)
                try:
                    self.con.backup(ziel)
                finally:
                    ziel.close()
                with open(pfad, "rb") as f:
                    return f.read()
            finally:
                try:
                    os.unlink(pfad)
                except OSError:
                    pass

    def importieren(self, daten):
        """Ersetzt die Datenbank durch eine importierte SQLite-Datei.
        Gibt die Anzahl der importierten Messwerte zurück."""
        if not daten.startswith(b"SQLite format 3\x00"):
            raise ValueError("Die Datei ist keine gültige SQLite-Datenbank")
        fd, roh = tempfile.mkstemp(suffix=".db", prefix="klima_import_")
        with os.fdopen(fd, "wb") as f:
            f.write(daten)
        try:
            pruef = sqlite3.connect(roh)
            try:
                if pruef.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("Die Datenbank ist beschädigt")
                tabellen = {
                    z[0]
                    for z in pruef.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
                if "messung" not in tabellen:
                    raise ValueError("Keine Raumklima-Datenbank (Tabelle 'messung' fehlt)")
                pruef.execute(
                    "CREATE TABLE IF NOT EXISTS einstellung ("
                    "schluessel TEXT PRIMARY KEY, wert TEXT NOT NULL)"
                )
                pruef.commit()
            finally:
                pruef.close()
            neu = self.pfad + ".import"
            shutil.copyfile(roh, neu)
            with self.lock:
                self.puffer = []  # gepufferte Werte gehören zur alten DB
                self.con.close()
                for rest in ("", "-wal", "-shm"):
                    try:
                        os.unlink(self.pfad + rest)
                    except OSError:
                        pass
                os.replace(neu, self.pfad)
                self.con = sqlite3.connect(self.pfad, check_same_thread=False)
                self.con.execute("PRAGMA journal_mode=WAL")
                anzahl = self.con.execute("SELECT COUNT(*) FROM messung").fetchone()[0]
            return anzahl
        finally:
            try:
                os.unlink(roh)
            except OSError:
                pass

    def erweitert(self, von, bis=ZUKUNFT):
        """Zusätzliche Kennzahlen: Median, Standardabweichung, Spanne."""
        # Nur bei manuellem Seitenaufruf abgefragt -> Puffer sofort schreiben,
        # damit Median/StdExakt über DB-SQL exakt bleiben.
        self.flush()
        with self.lock:
            c = self.con
            r = c.execute(
                "SELECT COUNT(*), AVG(temp), AVG(feuchte), AVG(temp*temp), AVG(feuchte*feuchte),"
                " MIN(temp), MAX(temp), MIN(feuchte), MAX(feuchte)"
                " FROM messung WHERE ts>=? AND ts<=?",
                (von, bis),
            ).fetchone()
            n = r[0]
            if not n:
                return {"anzahl": 0}

            def median(feld):
                halb = (n - 1) // 2
                w = c.execute(
                    f"SELECT {feld} FROM messung WHERE ts>=? AND ts<=? "
                    f"ORDER BY {feld} LIMIT 1 OFFSET ?",
                    (von, bis, halb),
                ).fetchone()[0]
                if n % 2:
                    return w
                w2 = c.execute(
                    f"SELECT {feld} FROM messung WHERE ts>=? AND ts<=? "
                    f"ORDER BY {feld} LIMIT 1 OFFSET ?",
                    (von, bis, halb + 1),
                ).fetchone()[0]
                return (w + w2) / 2

            def zeitstempel(feld, wert):
                """ts der ersten Messung mit diesem Wert (für Min/Max)."""
                if wert is None:
                    return None
                r = c.execute(
                    f"SELECT ts FROM messung WHERE ts>=? AND ts<=? AND {feld}=? LIMIT 1",
                    (von, bis, wert),
                ).fetchone()
                return r[0] if r else None

            def block(avg, varianz_roh, lo, hi, med, lo_ts=None, hi_ts=None):
                v = varianz_roh - avg * avg
                return {
                    "avg": avg,
                    "median": med,
                    "std": (v if v > 0 else 0) ** 0.5,
                    "min": lo,
                    "min_ts": lo_ts,
                    "max": hi,
                    "max_ts": hi_ts,
                    "spanne": hi - lo,
                }

            if MIT_SQL_MATH:
                a = c.execute(
                    f"SELECT AVG({ABS_SQL}), AVG(({ABS_SQL})*({ABS_SQL})), "
                    f"MIN({ABS_SQL}), MAX({ABS_SQL}) FROM messung "
                    "WHERE ts>=? AND ts<=?",
                    (von, bis),
                ).fetchone()
                abswerte = block(a[0], a[1], a[2], a[3], median(f"({ABS_SQL})"),
                                 zeitstempel(f"({ABS_SQL})", a[2]), zeitstempel(f"({ABS_SQL})", a[3]))
            else:
                paare = sorted(
                    (absolute_feuchte(t, f), ts)
                    for ts, t, f in c.execute(
                        "SELECT ts, temp, feuchte FROM messung WHERE ts>=? AND ts<=?",
                        (von, bis),
                    )
                )
                w = [p[0] for p in paare]
                h = (len(w) - 1) // 2
                med = w[h] if len(w) % 2 else (w[h] + w[h + 1]) / 2
                avg = sum(w) / len(w)
                abswerte = block(avg, sum(x * x for x in w) / len(w), w[0], w[-1], med,
                                 paare[0][1], paare[-1][1])

            return {
                "anzahl": n,
                "temp": block(r[1], r[3], r[5], r[6], median("temp"),
                              zeitstempel("temp", r[5]), zeitstempel("temp", r[6])),
                "feuchte": block(r[2], r[4], r[7], r[8], median("feuchte"),
                                 zeitstempel("feuchte", r[7]), zeitstempel("feuchte", r[8])),
                "absfeuchte": abswerte,
            }


# ----------------------------------------------------------------- Messschleife
class Messer(threading.Thread):
    def __init__(self, db):
        super().__init__(daemon=True)
        self.db = db
        self.wecker = threading.Event()  # weckt die Schleife nach Einstellungsänderung
        self.sensor = None
        self.aktuell = None
        self.fehler = None

    def messen(self):
        try:
            if self.sensor is None:
                self.sensor = AHT20()
            temp, feuchte = self.sensor.lesen()
            temp += self.db.einstellungen()["temp_offset"]
            ts = int(jetzt_ts())
            self.db.speichern(ts, round(temp, 2), round(feuchte, 2))
            self.db.flush_wenn_faellig()  # alle PUFFER_ZEIT Sekunden einmal schreiben
            self.aktuell = {"ts": ts, "temp": temp, "feuchte": feuchte}
            self.fehler = None
        except Exception as e:  # Sensor nicht erreichbar -> beim nächsten Mal neu versuchen
            if self.sensor is not None:
                self.sensor.schliessen()
                self.sensor = None
            self.aktuell = None
            self.fehler = f"Keine Messwerte verfügbar ({e})"

    def run(self):
        while True:
            start = time.monotonic()
            self.messen()
            intervall = self.db.einstellungen()["intervall"]
            rest = max(0.5, intervall - (time.monotonic() - start))
            self.wecker.wait(rest)
            self.wecker.clear()


# ------------------------------------------------------- Benachrichtigungen
# Regeln im Format:
#   {"id","name","topic","typ","richtung","wert","abs","nur_wechsel","aktiv","intervall","text"}
# typ:     "temp"|"feuchte_rel"|"feuchte_abs"|"temp_delta"|"feuchte_delta"|"lueften"
# richtung: "hoch"|"tief" (Schwellenregeln), "steigt"|"faellt" (Delta-Regeln),
#           "ja"|"nein" (Lüften-Regel)
# wert:    Schwellenwert bzw. Delta-Schwelle bzw. optionaler Lüften-Schwellen-Override
# abs:     bei "feuchte_delta": Delta in g/m³ (True) statt in Prozentpunkten (False)
# nur_wechsel: erst senden, wenn die Bedingung zwischendurch einmal nicht erfüllt war
# intervall: Sekunden zwischen zwei Prüfungen dieser Regel (min. 15)
# text:    eigener Nachrichtentext (leer = automatisch)

TYPEN = {
    "temp": {"titel": "Temperatur", "einheit": "°C", "dez": 1,
             "richtungen": ("hoch", "tief"), "werte": "wert", "basis": "temp"},
    "feuchte_rel": {"titel": "Relative Feuchte", "einheit": "%", "dez": 0,
                    "richtungen": ("hoch", "tief"), "werte": "wert", "basis": "feuchte"},
    "feuchte_abs": {"titel": "Absolute Feuchte", "einheit": "g/m³", "dez": 1,
                    "richtungen": ("hoch", "tief"), "werte": "wert", "basis": "abs"},
    "taupunkt": {"titel": "Taupunkt", "einheit": "°C", "dez": 1,
                 "richtungen": ("hoch", "tief"), "werte": "wert", "basis": "temp"},
    "taupunkt_abstand": {"titel": "Taupunkt-Abstand", "einheit": "°C", "dez": 1,
                         "richtungen": ("tief", "hoch"), "werte": "wert", "basis": "temp"},
    "temp_delta": {"titel": "Temperaturänderung", "einheit": "°C", "dez": 1,
                   "richtungen": ("steigt", "faellt"), "werte": "wert", "basis": "temp"},
    "feuchte_delta": {"titel": "Relative Feuchte", "einheit": "%", "dez": 0,
                      "richtungen": ("steigt", "faellt"), "werte": "wert", "basis": "feuchte"},
    "taupunkt_delta": {"titel": "Taupunktänderung", "einheit": "°C", "dez": 1,
                       "richtungen": ("steigt", "faellt"), "werte": "wert", "basis": "temp"},
    "lueften": {"titel": "Lüften", "einheit": "%", "dez": 0,
                "richtungen": ("ja", "nein"), "werte": "option", "basis": "feuchte"},
}
# Kompatible Kurzformen aus der alten Datenstruktur ("feld"/"bedingung")
_ALTE_TYPER = {"temp": "temp", "feuchte": "feuchte_rel", "abs": "feuchte_abs"}
ALTE_BEDINGUNGEN = {"hoch": "hoch", "tief": "tief"}


def ntfy_regel_normalisieren(r):
    """Macht eine Regel in das aktuelle Schema konform (alte Regeln werden übernommen)."""
    if not isinstance(r, dict):
        return None
    typ = str(r.get("typ") or "").strip()
    if not typ and r.get("feld") in _ALTE_TYPER:  # alte Struktur
        typ = _ALTE_TYPER[r["feld"]]
        richtung = ALTE_BEDINGUNGEN.get(str(r.get("bedingung", "")), "hoch")
        wert = r.get("wert")
    else:
        if typ not in TYPEN:
            return None
        richtung = str(r.get("richtung", "")).strip()
        if richtung not in TYPEN[typ]["richtungen"]:
            return None
        wert = r.get("wert")
    if wert is not None:
        try:
            s_wert = str(wert).strip().replace(",", ".")
            m = re.search(r"^-?\d+(?:\.\d+)?", s_wert)
            wert = float(m.group(0)) if m else float(s_wert)
        except (TypeError, ValueError):
            wert = None
    intervall = r.get("intervall")
    try:
        intervall = float(intervall) if intervall is not None else 300.0
    except (TypeError, ValueError):
        intervall = 300.0
    intervall = min(86400.0, max(15.0, intervall))
    return {
        "id": str(r.get("id") or "").strip()[:40] or "r" + str(abs(hash(
            (str(r.get("topic", "")), typ, richtung, wert))) % 10**9),
        "name": str(r.get("name", "")).strip()[:60],
        "topic": str(r.get("topic", "")).strip()[:100],
        "typ": typ,
        "richtung": richtung,
        "wert": wert,
        "abs": bool(r.get("abs", False)),
        "nur_wechsel": bool(r.get("nur_wechsel", True)),
        "aktiv": bool(r.get("aktiv", True)),
        "intervall": intervall,
        "text": str(r.get("text", "")).strip()[:400],
    }


def ntfy_sende(topic, titel, text, prioritaet="default", tags=""):
    """Eine Nachricht über ntfy.sh an ein Topic senden."""
    daten = text.encode("utf-8")
    kopf = {"Title": titel.encode("utf-8"), "User-Agent": "raumklima/1.0"}
    if prioritaet:
        kopf["Priority"] = prioritaet
    if tags:
        kopf["Tags"] = tags
    token = (os.environ.get("NTFY_TOKEN") or "").strip()
    if token:
        kopf["Authorization"] = f"Bearer {token}"
    anfrage = Request("https://ntfy.sh/" + topic.strip(), data=daten, headers=kopf)
    with urlopen(anfrage, timeout=10) as r:
        return r.status


def _zahl(x, dez):
    return f"{x:.{dez}f}".replace(".", ",")


def ntfy_wert_ermitteln(regel, werte):
    """Liefert den Messwert, auf den sich die Regel bezieht (None = nicht verfügbar)."""
    typ = regel.get("typ")
    if typ == "lueften":
        return werte.get("feuchte")
    t = werte.get("temp")
    f = werte.get("feuchte")
    if typ == "taupunkt":
        if t is not None and f is not None:
            return dewpoint(t, f)
        return None
    if typ == "taupunkt_abstand":
        if t is not None and f is not None:
            dp = dewpoint(t, f)
            return t - dp
        return None
    if typ == "taupunkt_delta":
        if t is not None and f is not None:
            return dewpoint(t, f)
        return None
    basis = TYPEN.get(typ, {}).get("basis", "feuchte")
    return werte.get(basis)


def ntfy_werttext(regel, wert):
    """Anzeigetext des aktuellen Werts (mit Einheit)."""
    t = TYPEN[regel["typ"]]
    if regel["typ"] == "feuchte_delta" and regel.get("abs"):
        t = {"titel": "Absolute Feuchte", "einheit": "g/m³", "dez": 1}
    return f"{_zahl(wert, t['dez'])} {t['einheit']}"


def _ntfy_delta_pruefen(regel, wert, werte, zustand, jetzt):
    """Delta-Regeln (Anstieg/Abfall seit der letzten Prüfung). Liefert (ausgelöst, text)."""
    schwelle = regel.get("wert")
    if schwelle is None:
        return False, None
    ist_abs = regel["typ"] == "feuchte_delta" and regel.get("abs")
    ist_wert = werte.get("abs") if ist_abs else wert
    t = TYPEN[regel["typ"]]
    einheit, dez = ("g/m³", 1) if ist_abs else (t["einheit"], t["dez"])
    titel = "Absolute Feuchte" if ist_abs else t["titel"]
    # Der Vorwert hängt an der Messgröße, nicht nur an der Regel: ändert der Nutzer
    # etwa "relative Feuchte" auf "absolute Feuchte", darf der alte %-Wert nicht als
    # Vergleichsbasis dienen (sonst würde der Unterschied in Prozentpunkten als g/m³
    # gelesen – und die Regel meldet nie etwas).
    schlüssel = f"vorher_{regel['typ']}_{'abs' if ist_abs else 'rel'}"
    vorher = zustand.get(schlüssel)
    zustand[schlüssel] = ist_wert
    zustand["wert"] = ist_wert
    if not isinstance(vorher, (int, float)) or not isinstance(ist_wert, (int, float)):
        return False, None  # erster Prüflauf: nur Vorwert merken
    delta = ist_wert - vorher
    steigt = regel["richtung"] == "steigt"
    ausgeloest = delta >= schwelle if steigt else delta <= -schwelle
    if not ausgeloest:
        return False, None
    return True, (f"{titel} um {_zahl(abs(delta), dez)} {einheit} "
                  f"{'gestiegen' if steigt else 'gefallen'} "
                  f"(jetzt {_zahl(ist_wert, dez)} {einheit})")


def ntfy_regel_pruefen(regel, werte, zustand):
    """Prüft eine Regel. Liefert (ausgelöst, text_oder_None) und aktualisiert zustand."""
    if not regel.get("aktiv"):
        return False, None
    typ, richtung = regel.get("typ"), regel.get("richtung")
    if typ not in TYPEN or richtung not in TYPEN[typ]["richtungen"]:
        return False, None
    wert = ntfy_wert_ermitteln(regel, werte)
    if wert is None:
        return False, None
    jetzt = jetzt_ts()
    titel = TYPEN[typ]["titel"]
    ausgeloest, text = False, None

    if typ in ("temp", "feuchte_rel", "feuchte_abs", "taupunkt", "taupunkt_abstand"):
        lim = regel.get("wert")
        if lim is None:
            return False, None
        ausgeloest = wert >= lim if richtung == "hoch" else wert <= lim
        if ausgeloest:
            vv, ll = _zahl(wert, TYPEN[typ]["dez"]), _zahl(lim, TYPEN[typ]["dez"])
            if typ == "taupunkt_abstand" and richtung == "tief":
                text = f"Taupunkt-Abstand gering: {vv} °C (Schwelle {ll} °C) – Schimmel- & Kondensationsgefahr!"
            elif typ == "taupunkt_abstand" and richtung == "hoch":
                text = f"Taupunkt-Abstand ausreichend: {vv} °C (Schwelle {ll} °C)"
            else:
                text = f"{titel}: {vv} {TYPEN[typ]['einheit']} (Schwelle {ll} {TYPEN[typ]['einheit']})"

    elif typ in ("temp_delta", "feuchte_delta", "taupunkt_delta"):
        ausgeloest, text = _ntfy_delta_pruefen(regel, wert, werte, zustand, jetzt)

    elif typ == "lueften":
        # Schwelle ggf. pro Regel überschreiben, sonst aus den Einstellungen
        lim = regel.get("wert")
        if not isinstance(lim, (int, float)):
            e = zustand.get("einstellungen") or {}
            lim = e.get("lueften_schwelle", 65.0) if richtung == "ja" else e.get("lueften_ziel", 50.0)
        if richtung == "ja":
            ausgeloest = wert >= lim
            if ausgeloest:
                text = f"Jetzt lüften: relative Feuchte {_zahl(wert, 0)} % (Schwelle {_zahl(lim, 0)} %)"
        else:
            ausgeloest = wert <= lim
            if ausgeloest:
                text = f"Nicht lüften nötig: relative Feuchte {_zahl(wert, 0)} % (Ziel {_zahl(lim, 0)} %)"

    if not ausgeloest:
        zustand["war"] = False
        return False, None
    if regel.get("nur_wechsel", True) and zustand.get("war"):
        return False, None  # Bedingung ist seit der letzten Auslösung dauerhaft erfüllt
    zustand["war"] = True
    zustand["ts_ausloesung"] = jetzt
    return True, (regel.get("text") or text)


class Benachrichtiger(threading.Thread):
    """Prüft die aktiven Regeln – jede im eigenen Intervall – und sendet bei Zustandswechsel.

    Der Zustand je Regel (Vorherwerte, ob die Bedingung zuletzt erfüllt war) wird in der
    Einstellung "ntfy_zustand" mitgeschrieben, damit Neustarts keine doppelten Nachrichten
    auslösen und Delta-Regeln über Neustarts hinweg rechnen.
    """

    def __init__(self, db):
        super().__init__(daemon=True)
        self.db = db
        self.wecker = threading.Event()
        self.zustand = {}  # Regel-ID -> Zustandsdict
        self.zustand_laden()

    def zustand_laden(self):
        try:
            roh = self.db.einstellungen().get("ntfy_zustand", [])
        except Exception:
            roh = []
        self.zustand = {}
        if isinstance(roh, list):
            for e in roh:
                if isinstance(e, dict) and e.get("id"):
                    self.zustand[str(e["id"])] = e

    def zustand_speichern(self):
        try:
            liste = [{"id": k, **{kk: vv for kk, vv in v.items() if kk != "einstellungen"}}
                     for k, v in self.zustand.items() if isinstance(v, dict)]
            self.db.setze_einstellung("ntfy_zustand", json.dumps(liste, ensure_ascii=False))
        except Exception as e:
            print(f"ntfy-Zustand konnte nicht gespeichert werden: {e}")

    def werte_holen(self):
        """Aktuelle Werte inkl. absoluter Feuchte; None, wenn keine Messung vorliegt."""
        try:
            a = MESSER.aktuell
        except AttributeError:
            return None
        if not a or a.get("temp") is None or a.get("feuchte") is None:
            return None
        return {"temp": a["temp"], "feuchte": a["feuchte"],
                "abs": absolute_feuchte(a["temp"], a["feuchte"])}

    def pruefen(self):
        wert = self.werte_holen()
        if not wert:
            return
        einst = self.db.einstellungen()
        jetzt = jetzt_ts()
        geaendert = False
        for roh in einst.get("ntfy_regeln", []):
            r = ntfy_regel_normalisieren(roh)
            if not r or not r["aktiv"] or not r["topic"]:
                continue
            z = self.zustand.setdefault(r["id"], {})
            z["einstellungen"] = einst  # für lueften-Schwellen aus den Einstellungen
            if jetzt < float(z.get("naechste_pruefung") or 0):
                continue
            z["naechste_pruefung"] = jetzt + r["intervall"]
            try:
                ausgeloest, text = ntfy_regel_pruefen(r, wert, z)
            except Exception as e:
                print(f"ntfy-Regelfehler ({r['name'] or r['id']}): {e}")
                continue
            geaendert = True
            if ausgeloest and text:
                try:
                    ntfy_sende(r["topic"], r["name"] or "Raumklima", text, "default", "droplet,house")
                    print(f"ntfy gesendet ({r['topic']}): {text}")
                except Exception as e:
                    print(f"ntfy-Fehler ({r['topic']}): {e}")
        # Regeln, die gelöscht wurden, aus dem Zustand entfernen
        ids = {r["id"] for r in (ntfy_regel_normalisieren(x) for x in einst.get("ntfy_regeln", [])) if r}
        for alt in [k for k in self.zustand if k not in ids]:
            del self.zustand[alt]
            geaendert = True
        if geaendert:
            self.zustand_speichern()

    def run(self):
        while True:
            try:
                self.pruefen()
            except Exception as e:
                print(f"Benachrichtiger-Fehler: {e}")
            self.wecker.wait(self.naechstes_intervall())
            self.wecker.clear()

    def naechstes_intervall(self):
        """Kürzestes Intervall aller aktiven Regeln (oder 300 s, wenn keine aktiv)."""
        try:
            regeln = [ntfy_regel_normalisieren(r) for r in self.db.einstellungen().get("ntfy_regeln", [])]
            ivs = [r["intervall"] for r in regeln if r and r["aktiv"] and r["topic"]]
        except Exception:
            ivs = []
        return max(5.0, min(ivs) if ivs else 300.0)

    def jetzt_pruefen(self):
        """Lässt die nächste Prüfung sofort stattfinden (z. B. nach dem Speichern)."""
        for z in self.zustand.values():
            if isinstance(z, dict):
                z["naechste_pruefung"] = 0
        self.wecker.set()


# ------------------------------------------------------------- LCD am Arduino
#16x2-Zeichen-Display am Arduino (server.py + sketch_oct11a.ino): die Konfiguration
#liegt in der Einstellung "lcd_seiten", das Rendern passiert hier, damit der
#Arduino nur noch empfangenen Text anzeigen muss (siehe webconfig.md).
_LCD_WOCHENTAGE = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")
_LCD_CPU_VORHER = None


def _lcd_ascii(text):
    """Nur die ASCII-Umschrift von lcd_text, ohne aufzufüllen (für Präfixe)."""
    text = str(text if text is not None else "")
    for a, b in (("°", ""), ("³", "3"), ("²", "2"), ("–", "-"), ("—", "-"),
                 ("ä", "ae"), ("ö", "oe"), ("ü", "ue"),
                 ("Ä", "Ae"), ("Ö", "Oe"), ("Ü", "Ue"), ("ß", "ss")):
        text = text.replace(a, b)
    return "".join(c if 32 <= ord(c) < 127 else "?" for c in text)


def lcd_text(text, breite=16):
    """Zeichenkette fürs LCD: ASCII, höchstens breite Zeichen, linksbündig."""
    return _lcd_ascii(text)[:breite].ljust(breite)


def lcd_zahl(wert, dez=1):
    """Zahl mit deutschem Komma; None (noch keine Messung) als --."""
    return "--" if wert is None else f"{wert:.{dez}f}".replace(".", ",")


def _lcd_pfeil(delta, schwelle):
    if delta is None or abs(delta) < schwelle:
        return "-"
    return "^" if delta > 0 else "v"


def lcd_trend():
    """Trend von Temperatur und absoluter Feuchte über die letzte Stunde.

    Vergleicht die mittleren 3 Messungen der letzten drei Stunde-Minuten mit
    der Mitte des Zeitraums (wie display.py). Ergebnis als ASCII-Pfeile.
    """
    jetzt = int(jetzt_ts())
    zeilen = DB.zeilen(jetzt - 3600, jetzt)
    if len(zeilen) < 10:
        return "-", "-"
    mitte = len(zeilen) // 2
    letzte = zeilen[-3:]
    frueher = zeilen[max(0, mitte - 1):mitte + 2]

    def delta(holen):
        neu = [holen(r) for r in letzte]
        alt = [holen(r) for r in frueher]
        if not neu or not alt:
            return None
        return sum(neu) / len(neu) - sum(alt) / len(alt)

    return (
        _lcd_pfeil(delta(lambda r: r[1]), LCD_TREND_SCHWELLE["temp"]),
        _lcd_pfeil(delta(lambda r: absolute_feuchte(r[1], r[2])), LCD_TREND_SCHWELLE["abs"]),
    )


def _lcd_cpu():
    """CPU-Auslastung in % aus /proc/stat (nur verfügbar auf Linux)."""
    global _LCD_CPU_VORHER
    try:
        with open("/proc/stat") as f:
            z = [int(x) for x in f.readline().split()[1:]]
        jetzt = (sum(z), z[3] + z[4])
        vorher, _LCD_CPU_VORHER = _LCD_CPU_VORHER, jetzt
        if vorher and jetzt[0] > vorher[0]:
            return 100.0 * (1 - (jetzt[1] - vorher[1]) / (jetzt[0] - vorher[0]))
    except (OSError, IndexError, ValueError):
        pass
    return None


def _lcd_ram():
    """RAM-Auslastung in % aus /proc/meminfo."""
    try:
        gesamt = verf = 0
        with open("/proc/meminfo") as f:
            for z in f:
                if z.startswith("MemTotal:"):
                    gesamt = int(z.split()[1])
                elif z.startswith("MemAvailable:"):
                    verf = int(z.split()[1])
        if gesamt and verf:
            return 100.0 * (gesamt - verf) / gesamt
    except (OSError, ValueError):
        pass
    return None


def _lcd_variablen(vorlage):
    """Alle {var}-Namen aus einer Vorlage-Zeile extrahieren."""
    return re.findall(r"\{([a-z_]+)\}", str(vorlage or "").lower())


def _lcd_seiten_normalisieren(roh):
    """lcd_seiten auf das aktuelle Schema bringen: 3 Seiten x 2 Vorlagen-Zeilen.

    Alte Konfigurationen (Blöcke als Diktate, IDs oder Strings) werden in
    Vorlagen-Zeilen mit {var}-Platzhaltern umgewandelt.
    """
    if not isinstance(roh, list) or not roh:
        return [["", ""], ["", ""], ["", ""]]
    seiten = []
    for seite in list(roh)[:3]:
        if not isinstance(seite, list):
            seiten.append(["", ""])
            continue
        zeilen = []
        for i in range(2):
            zeile = seite[i] if i < len(seite) else ""
            if isinstance(zeile, list):
                # altes Block-Schema -> Vorlage
                teile = []
                for b in list(zeile)[:4]:
                    if isinstance(b, dict):
                        bid, pre = str(b.get("id") or ""), str(b.get("pre") or "")
                    else:
                        bid, pre = str(b or ""), ""
                    if bid in LCD_BLOECKE:
                        teile.append(pre + "{" + bid + "}")
                zeile = "".join(teile)
            elif isinstance(zeile, str) and zeile and not re.search(r"\{[a-z_]+\}", zeile, re.I):
                # alte Konfiguration: Zeile ist Block-Name ohne Klammern
                if zeile in LCD_BLOECKE:
                    zeile = "{" + zeile + "}"
            if not isinstance(zeile, str):
                zeile = ""
            zeilen.append(zeile)
        seiten.append(zeilen)
    while len(seiten) < 3:
        seiten.append(["", ""])
    return seiten


def lcd_render_vorlage(vorlage, werte):
    """Vorlage rendern: {var} durch Werte ersetzen, ASCII, max. 16 Zeichen."""
    def ersetze(m):
        name = m.group(1).lower()
        return str(werte.get(name) or "")
    text = re.sub(r"\{([a-z_]+)\}", ersetze, str(vorlage or ""), flags=re.IGNORECASE)
    return lcd_text(text)


def lcd_werte_dict(e):
    """Alle Block-Werte als Text (ohne Präfix) für die aktuelle Messung."""
    a = MESSER.aktuell if MESSER else None
    temp = a.get("temp") if a else None
    feuchte = a.get("feuchte") if a else None
    hat_daten = temp is not None and feuchte is not None
    ptrend, atrend = lcd_trend() if temp is not None else ("-", "-")
    if feuchte is None:
        lueften = "KEINE DATEN"
    elif feuchte >= float(e.get("lueften_schwelle", 65)):
        lueften = "JETZT LUFTEN!"
    elif feuchte <= float(e.get("lueften_ziel", 50)):
        lueften = "NICHT LUFTEN"
    else:
        lueften = "LUFTEN OPTIONAL"
    jetzt = jetzt_datetime()
    return {
        "temp": f"{lcd_zahl(temp)} C {ptrend}" if temp is not None else "KEINE DATEN",
        "feuchte": f"{lcd_zahl(feuchte, 0)} %" if feuchte is not None else "KEINE DATEN",
        "abs": (f"{lcd_zahl(absolute_feuchte(temp, feuchte))} g/m3 {atrend}"
                if hat_daten else "KEINE DATEN"),
        "taupunkt": f"{lcd_zahl(dewpoint(temp, feuchte))} C" if hat_daten else "KEINE DATEN",
        "lueften": lueften,
        "cpu": f"{lcd_zahl(_lcd_cpu(), 0)} %",
        "ram": f"{lcd_zahl(_lcd_ram(), 0)} %",
        "zeit": f"{_LCD_WOCHENTAGE[jetzt.weekday()]} {jetzt:%H:%M}",
        "datum": f"{jetzt:%d.%m.}",
        "pfeil": ptrend,
    }


def lcd_render_seiten(e=None):
    """Alle konfigurierten LCD-Seiten als [[Zeile, Zeile], …] mit je 16 ASCII-Zeichen."""
    e = e or DB.einstellungen()
    konfig = e.get("lcd_seiten") or STANDARD_EINSTELLUNGEN["lcd_seiten"]
    werte = lcd_werte_dict(e)
    seiten = []
    for seite in list(konfig)[:3]:
        zeilen = []
        for i in range(2):
            vorlage = seite[i] if i < len(seite) else ""
            zeilen.append(lcd_render_vorlage(vorlage, werte))
        seiten.append(zeilen)
    return seiten or [["", ""]]


def lcd_schlaf_aktiv(e=None, minute=None):
    """True, wenn der Schlafzeitraum gerade läuft (z. B. 22:00–07:00)."""
    e = e or DB.einstellungen()
    an = str(e.get("lcd_schlaf_an") or "").strip()
    aus = str(e.get("lcd_schlaf_aus") or "").strip()
    if len(an) != 5 or len(aus) != 5 or an == aus:
        return False

    def hhmm(s):
        try:
            h, m = int(s[:2]), int(s[3:])
            if not (0 <= h <= 23 and 0 <= m <= 59 and s[2] == ":"):
                raise ValueError
            return h * 60 + m
        except ValueError:
            return None

    a, b = hhmm(an), hhmm(aus)
    if a is None or b is None:
        return False
    if minute is None:
        j = jetzt_datetime()
        minute = j.hour * 60 + j.minute
    return a <= minute < b if a < b else minute >= a or minute < b


def lcd_befehle(e=None):
    """Steuerungsbefehle für server.py/sketch: Seitenwechsel, Backlight, Schlaf, Uhrzeit."""
    e = e or DB.einstellungen()
    schlaf = lcd_schlaf_aktiv(e)
    backlight = bool(float(e.get("lcd_backlight", 1.0) or 0))
    if schlaf:
        # Schlafzeit: entweder Licht bleibt an oder es geht aus (Taster weckt 15 s)
        bl = 1 if str(e.get("lcd_schlaflicht")) == "an" else 0
    else:
        bl = 1 if backlight else 0
    jetzt = jetzt_datetime()
    return {
        "iv": float(e.get("lcd_iv", 60) or 60) if str(e.get("lcd_wechsel")) == "auto" else 0.0,
        "bl": bl,
        "schlaf": schlaf,
        "zeit": f"{jetzt:%H:%M}",
        # Sync-Intervall Pi→Arduino und Uhrzeit-Sync (für server.py)
        "sync_iv": max(0.0, float(e.get("lcd_sync_iv", 300) or 0)),
        "zeit_sync": max(0.0, float(e.get("lcd_zeit_sync", 7200) or 0)),
    }


def lcd_render():
    """Alles für server.py: Seiten + Befehle.

    Der Sketch zeigt „:-)“ mit Uhrzeit selbst, solange !sleep=1 und das
    Backlight aus ist – der Frame enthält deshalb immer die echten Seiten.
    """
    e = DB.einstellungen()
    return {"seiten": lcd_render_seiten(e), "befehle": lcd_befehle(e)}


# Sofort-Sync mit dem LCD-Server (server.py): lokaler Endpunkt auf dem Pi,
# damit nach dem Speichern sofort gesendet wird statt erst in 30 Sekunden.
LCD_SYNC_URL = "http://127.0.0.1:5024"


def lcd_server_status():
    """Zustand des LCD-Servers (server.py) für die Weboberfläche."""
    try:
        with urlopen(LCD_SYNC_URL + "/status", timeout=2) as r:
            s = json.load(r)
        return {"server": True, "verbunden": bool(s.get("verbunden")),
                "port": s.get("port"), "zuletzt": s.get("zuletzt")}
    except Exception:
        return {"server": False, "verbunden": False, "port": None, "zuletzt": None}


def lcd_server_sync():
    """LCD-Server anweisen, jetzt zu senden (mit „Laden ...“-Zwischenanzeige)."""
    req = Request(
        LCD_SYNC_URL + "/sync",
        data=json.dumps({"lade_text": "Laden ...", "lade_ms": 1200}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=20) as r:
        return json.load(r)


def lcd_server_backlight(an):
    """Backlight sofort umschalten; im Schlafzeitraum weckt „an“ für 15 Sekunden."""
    wecken = an and lcd_schlaf_aktiv()
    req = Request(
        LCD_SYNC_URL + "/backlight",
        data=json.dumps({"an": 1 if an else 0,
                         "nach_ms": 15000 if wecken else 0}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=5) as r:
        return {"weckt": wecken, **json.load(r)}


# ----------------------------------------------------------------- Web-Server
DB = None
MESSER = None
BENACHRICHTIGER = None


def zeitraum(q):
    """Liest den Zeitraum aus der Anfrage: entweder von/bis (Unix-Sekunden)
    oder ein Bereich wie 1h, 24h, 7d, alles."""
    jetzt = int(jetzt_ts())
    try:
        if "von" in q:
            von = int(float(q["von"]))
            bis = int(float(q["bis"])) if "bis" in q else jetzt + 60
            return von, bis
    except ValueError:
        pass
    bereich = q.get("bereich", "24h")
    if bereich not in BEREICHE:
        bereich = "24h"
    sek = BEREICHE[bereich]
    return (0 if sek is None else jetzt - sek), jetzt + 60


def begrenze(wert, kleinster, groesster, standard):
    try:
        return max(kleinster, min(groesster, int(wert)))
    except (TypeError, ValueError):
        return standard


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _roh(self, daten, typ, code=200, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(daten)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(daten)

    def _json(self, obj, code=200):
        self._roh(json.dumps(obj).encode(), "application/json; charset=utf-8", code)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = u.path
        try:
            if p in ("/", "/index.html"):
                html = HTML.replace(
                    "__LCD_BLOECKE__",
                    json.dumps([[k, v] for k, v in LCD_BLOECKE.items()], ensure_ascii=False),
                ).replace("__DOKU_URL__", DOKU_URL)
                return self._roh(html.encode(), "text/html; charset=utf-8")

            # Maskottchen Numo – dezent in der Oberfläche eingebunden
            if p in ("/numo_hello.png", "/numo_question.png"):
                try:
                    with open(os.path.join(BASIS, os.path.basename(p)), "rb") as f:
                        return self._roh(f.read(), "image/png")
                except OSError:
                    return self._roh(b"Nicht gefunden", "text/plain; charset=utf-8", 404)

            if p == "/api/aktuell":
                a = MESSER.aktuell or {}
                return self._json(
                    {
                        "ts": a.get("ts"),
                        "temp": a.get("temp"),
                        "feuchte": a.get("feuchte"),
                        "fehler": MESSER.fehler,
                        "intervall": DB.einstellungen()["intervall"],
                    }
                )

            if p == "/api/statistik":
                von, bis = zeitraum(q)
                return self._json(DB.statistik(von, bis))

            if p == "/api/verlauf":
                von, bis = zeitraum(q)
                zeilen = DB.zeilen(von, bis)
                n = len(zeilen)
                punkte = begrenze(q.get("punkte"), 50, 5000, 1500)
                gemittelt = n > punkte
                if gemittelt:
                    gr = -(-n // punkte)
                    daten = []
                    for i in range(0, n, gr):
                        blk = zeilen[i : i + gr]
                        k = len(blk)
                        daten.append(
                            [
                                sum(r[0] for r in blk) / k,
                                round(sum(r[1] for r in blk) / k, 2),
                                round(sum(r[2] for r in blk) / k, 2),
                            ]
                        )
                else:
                    daten = [list(r) for r in zeilen]
                return self._json({"daten": daten, "anzahl": n, "gemittelt": gemittelt})

            if p == "/api/histogramm":
                von, bis = zeitraum(q)
                feld = q.get("feld", "temp")
                klassen = begrenze(q.get("klassen"), 5, 60, 20)
                zeilen = DB.zeilen(von, bis)
                if feld == "abs":
                    werte = [absolute_feuchte(r[1], r[2]) for r in zeilen]
                elif feld == "taupunkt":
                    werte = [dewpoint(r[1], r[2]) for r in zeilen]
                else:
                    idx = 1 if feld == "temp" else 2
                    werte = [r[idx] for r in zeilen]
                if not werte:
                    return self._json({"klassen": [], "anzahl": 0})
                lo, hi = min(werte), max(werte)
                if hi - lo < 0.01:
                    hi = lo + 0.01
                breite = (hi - lo) / klassen
                zaehler = [0] * klassen
                for w in werte:
                    zaehler[min(int((w - lo) / breite), klassen - 1)] += 1
                return self._json(
                    {
                        "anzahl": len(werte),
                        "klassen": [
                            {"von": lo + i * breite, "bis": lo + (i + 1) * breite, "anzahl": z}
                            for i, z in enumerate(zaehler)
                        ],
                    }
                )

            if p == "/api/tage":
                von, bis = zeitraum(q)
                off = begrenze(q.get("offset"), -50400, 50400, 0)
                return self._json({"tage": DB.tage(von, bis, off)})

            if p == "/api/tabelle":
                von, bis = zeitraum(q)
                pro = begrenze(q.get("pro_seite"), 10, 500, 100)
                seite = begrenze(q.get("seite"), 0, 10**9, 0)
                gesamt, zeilen = DB.tabelle(von, bis, pro, seite * pro)
                return self._json(
                    {"anzahl": gesamt, "pro_seite": pro, "zeilen": [list(z) for z in zeilen]}
                )

            if p == "/api/export.csv":
                von, bis = zeitraum(q)
                puffer = io.StringIO()
                w = csv.writer(puffer, delimiter=";")
                w.writerow(["Zeit", "Temperatur_C", "Feuchte_Prozent", "Abs_Feuchte_g_m3"])
                for ts, t, f in DB.zeilen(von, bis):
                    w.writerow(
                        [
                            zeit_formatieren(ts, "%Y-%m-%d %H:%M:%S"),
                            f"{t:.2f}".replace(".", ","),
                            f"{f:.2f}".replace(".", ","),
                            f"{absolute_feuchte(t, f):.2f}".replace(".", ","),
                        ]
                    )
                return self._roh(
                    puffer.getvalue().encode("utf-8-sig"),
                    "text/csv; charset=utf-8",
                    extra={"Content-Disposition": 'attachment; filename="klima.csv"'},
                )

            if p == "/api/export.db":
                daten = DB.sicherung()
                return self._roh(
                    daten,
                    "application/vnd.sqlite3",
                    extra={"Content-Disposition": 'attachment; filename="klima.db"'},
                )

            if p == "/api/erweitert":
                von, bis = zeitraum(q)
                return self._json(DB.erweitert(von, bis))

            if p == "/api/lueften":
                von, bis = zeitraum(q)
                jetzt = int(jetzt_ts())
                konst = DB.einstellungen()
                zeilen = DB.zeilen(von, bis)
                ereignisse = lueft_analyse(zeilen, konst)
                # Der aktuelle Zustand wird immer auf die letzten 12 Stunden gerechnet,
                # unabhängig vom gewählten Zeitraum der Seite.
                z_status = DB.zeilen(jetzt - 12 * 3600, jetzt + 60)
                status = lueft_status(lueft_analyse(z_status, konst), z_status, jetzt, konst)
                fertig = [e for e in ereignisse if not e["aktiv"]]
                dauern = [e["dauer"] for e in fertig]
                abfaelle = [e["abfall"] for e in fertig]
                effektiv = [e for e in fertig if e["bewertung"] == "effektiv"]
                erholungen = [e["temp_erholung"] for e in fertig if e["temp_erholung"] is not None]
                avg = lambda werte: sum(werte) / len(werte) if werte else None
                return self._json(
                    {
                        "ereignisse": list(reversed(ereignisse)),
                        "status": status,
                        "uebersicht": {
                            "anzahl": len(fertig),
                            "dauer_avg": avg(dauern),
                            "abfall_avg": avg(abfaelle),
                            "temp_avg": avg([e["temp_delta"] for e in fertig]),
                            "erholung_avg": avg(erholungen),
                            "effektiv": len(effektiv),
                            "effektiv_quote": (100.0 * len(effektiv) / len(fertig)) if fertig else None,
                            "letzte_ts": fertig[-1]["start"] if fertig else None,
                        },
                    }
                )

            if p == "/api/lcd":
                return self._json(lcd_render())

            if p == "/api/lcd/vorschau":
                e = DB.einstellungen()
                return self._json({"seiten": lcd_render_seiten(e),
                                   "werte": lcd_werte_dict(e),
                                   "befehle": lcd_befehle(e)})

            if p == "/api/lcd/status":
                return self._json(lcd_server_status())

            if p == "/api/zeit":
                return self._json(zeit_status())

            if p == "/api/einstellungen":
                return self._json(DB.einstellungen())

            if p == "/api/env":
                env_erstelle()
                return self._json({
                    "basis": BASIS,
                    "db_pfad": DB_PFAD,
                    "env_pfad": ENV_PFAD,
                    "vorhanden": os.path.exists(ENV_PFAD),
                    "ntfy_token_gesetzt": bool((os.environ.get("NTFY_TOKEN") or "").strip()),
                })

            if p == "/api/ntfy.test":
                topic = str(q.get("topic", [""])[0]).strip()
                if not topic:
                    return self._json({"fehler": "Kein Topic angegeben"}, 400)
                try:
                    ntfy_sende(topic, "Raumklima", "Testnachricht – die Verbindung zu ntfy.sh funktioniert.", "default", "white_check_mark")
                except Exception as e:
                    return self._json({"fehler": f"Senden fehlgeschlagen: {e}"}, 502)
                return self._json({"ok": True})

            self._roh(b"Nicht gefunden", "text/plain; charset=utf-8", 404)
        except Exception as e:
            self._json({"fehler": str(e)}, 500)

    def do_POST(self):
        pfad = urlparse(self.path).path
        if pfad == "/api/import.db":
            try:
                laenge = int(self.headers.get("Content-Length", 0))
            except ValueError:
                laenge = 0
            if laenge <= 0:
                return self._json({"fehler": "Keine Datei erhalten"}, 400)
            if laenge > 256 * 1024 * 1024:
                return self._json({"fehler": "Datei zu groß (max. 256 MB)"}, 413)
            daten = self.rfile.read(laenge)
            try:
                anzahl = DB.importieren(daten)
            except ValueError as e:
                return self._json({"fehler": str(e)}, 400)
            except Exception as e:
                return self._json({"fehler": "Import fehlgeschlagen: " + str(e)}, 500)
            return self._json({"ok": True, "anzahl": anzahl})
        if pfad == "/api/lcd/sync":
            try:
                return self._json(lcd_server_sync())
            except Exception as e:
                detail = ""
                if hasattr(e, "read"):
                    try:
                        detail = str(json.loads(e.read()).get("fehler", ""))
                    except Exception:
                        pass
                return self._json(
                    {"fehler": detail or "LCD-Server nicht erreichbar (sudo systemctl start lcd)"},
                    502,
                )
        if pfad == "/api/lcd/backlight":
            try:
                laenge = int(self.headers.get("Content-Length", 0))
            except ValueError:
                laenge = 0
            daten = json.loads(self.rfile.read(laenge) or b"{}")
            an = bool(daten.get("an"))
            try:
                return self._json(lcd_server_backlight(an))
            except Exception as e:
                return self._json(
                    {"fehler": f"LCD-Server nicht erreichbar (sudo systemctl start lcd): {e}"},
                    502,
                )
        if pfad == "/api/env":
            try:
                laenge = int(self.headers.get("Content-Length", 0))
                daten = json.loads(self.rfile.read(laenge) or b"{}")
                tok = str(daten.get("ntfy_token", "")).strip()
                if len(tok) > 300 or any(c.isspace() for c in tok):
                    return self._json(
                        {"fehler": "Der ntfy-Token darf keine Leerzeichen enthalten und höchstens 300 Zeichen lang sein"}, 400)
                env_schreiben({"NTFY_TOKEN": tok})
                os.environ["NTFY_TOKEN"] = tok
                return self._json({
                    "env_pfad": ENV_PFAD,
                    "vorhanden": True,
                    "ntfy_token_gesetzt": bool(tok),
                })
            except Exception as e:
                return self._json({"fehler": "Speichern fehlgeschlagen: " + str(e)}, 500)
        if pfad == "/api/lueften/scannen":
            try:
                zeilen = DB.zeilen(0, int(jetzt_ts()) + 60)
                ereignisse = lueft_analyse(zeilen, DB.einstellungen())
                fertig = [e for e in ereignisse if not e["aktiv"]]
                return self._json({
                    "ok": True,
                    "geprueft": len(zeilen),
                    "anzahl": len(fertig),
                    "effektiv": sum(1 for e in fertig if e["bewertung"] == "effektiv"),
                    "letzte_ts": fertig[-1]["start"] if fertig else None,
                })
            except Exception as e:
                return self._json({"fehler": "Scan fehlgeschlagen: " + str(e)}, 500)
        if pfad == "/api/zeit/sync":
            try:
                return self._json(zeit_abgleichen())
            except Exception as e:
                return self._json({"fehler": "Zeitserver nicht erreichbar: " + str(e)}, 502)
        if pfad != "/api/einstellungen":
            return self._roh(b"Nicht gefunden", "text/plain; charset=utf-8", 404)
        try:
            laenge = int(self.headers.get("Content-Length", 0))
            daten = json.loads(self.rfile.read(laenge) or b"{}")
            aktuell = DB.einstellungen()
            intervall = float(daten.get("intervall", aktuell["intervall"]))
            offset = float(daten.get("temp_offset", aktuell["temp_offset"]))
            tag_start = int(daten.get("tag_start", aktuell["tag_start"]))
            nacht_start = int(daten.get("nacht_start", aktuell["nacht_start"]))
            lueften = "lueften_schwelle" in daten or "lueften_ziel" in daten
            lueftass = any(
                k in daten
                for k in ("lueft_min_abfall", "lueft_min_temp", "lueft_stabil_min",
                          "lueft_min_dauer", "lueft_max_dauer")
            )
            ort = any(k in daten for k in ("ort_lat", "ort_lon", "ort_name"))
            zeit = "zeitzone" in daten
            display = "display_seiten" in daten or "display_intervall" in daten
            lcd = any(k in daten for k in ("lcd_seiten", "lcd_wechsel", "lcd_iv",
                                           "lcd_backlight", "lcd_schlaf_an", "lcd_schlaf_aus",
                                           "lcd_schlaflicht", "lcd_sync_iv", "lcd_zeit_sync"))
            if lueften:
                schwelle = float(daten["lueften_schwelle"])
                ziel = float(daten["lueften_ziel"])
                if not 10 <= schwelle <= 95 or not 10 <= ziel <= 95:
                    return self._json({"fehler": "Die Lüften-Schwellen müssen zwischen 10 % und 95 % liegen"}, 400)
                if ziel >= schwelle:
                    return self._json({"fehler": "Der Lüften-Zielwert muss unter der Schwelle liegen (z. B. 65 % und 50 %)"}, 400)
            if lueftass:
                l_ab = float(daten.get("lueft_min_abfall", aktuell["lueft_min_abfall"]))
                l_temp = float(daten.get("lueft_min_temp", aktuell.get("lueft_min_temp", LUEFT_START_TEMP)))
                l_st = float(daten.get("lueft_stabil_min", aktuell["lueft_stabil_min"]))
                l_min = float(daten.get("lueft_min_dauer", aktuell["lueft_min_dauer"]))
                l_max = float(daten.get("lueft_max_dauer", aktuell["lueft_max_dauer"]))
                if not 0.2 <= l_ab <= 10:
                    return self._json({"fehler": "Der Feuchtenabfall für die Lüftungs-Erkennung muss zwischen 0,2 und 10 g/m³ liegen"}, 400)
                if not 0 <= l_temp <= 15:
                    return self._json({"fehler": "Der Temperaturabfall für die Lüftungs-Erkennung muss zwischen 0 und 15 °C liegen"}, 400)
                if not 1 <= l_st <= 60:
                    return self._json({"fehler": "Das Zeitfenster des Lüftungsassistenten muss zwischen 1 und 60 Minuten liegen"}, 400)
                if not 1 <= l_min <= 240:
                    return self._json({"fehler": "Die Mindestdauer muss zwischen 1 Minute und 4 Stunden liegen"}, 400)
                if not 5 <= l_max <= 480:
                    return self._json({"fehler": "Die Höchstdauer muss zwischen 5 Minuten und 8 Stunden liegen"}, 400)
                if l_max <= l_min:
                    return self._json({"fehler": "Die Höchstdauer muss über der Mindestdauer liegen (z. B. 5 und 45 Minuten)"}, 400)
            if display:
                d_int = float(daten.get("display_intervall", aktuell["display_intervall"]))
                d_seiten = daten.get("display_seiten", aktuell["display_seiten"])
                if not 2 <= d_int <= 3600:
                    return self._json({"fehler": "Das Display-Intervall muss zwischen 2 Sekunden und 1 Stunde liegen"}, 400)
                if not isinstance(d_seiten, list) or any(s not in DISPLAY_SEITEN_IDS for s in d_seiten):
                    return self._json({"fehler": "Unbekannte Display-Seite"}, 400)
                d_seiten = list(dict.fromkeys(d_seiten))
            if lcd:
                if "lcd_seiten" in daten:
                    roh = daten.get("lcd_seiten", aktuell["lcd_seiten"])
                    if not isinstance(roh, list) or not 1 <= len(roh) <= 3:
                        return self._json({"fehler": "Das LCD hat zwischen 1 und 3 Seiten"}, 400)
                    lcd_sauber = []
                    for seite in roh:
                        if not isinstance(seite, list) or len(seite) > 2:
                            return self._json({"fehler": "Jede LCD-Seite hat höchstens zwei Zeilen"}, 400)
                        zeilen = []
                        for i in range(2):
                            zeile = seite[i] if i < len(seite) else ""
                            if isinstance(zeile, list):
                                # altes Block-Schema akzeptieren
                                teile = []
                                for b in list(zeile)[:4]:
                                    if isinstance(b, dict):
                                        bid, pre = str(b.get("id") or ""), str(b.get("pre") or "")
                                    else:
                                        bid, pre = str(b or ""), ""
                                    if bid in LCD_BLOECKE:
                                        teile.append(pre + "{" + bid + "}")
                                zeile = "".join(teile)
                            if not isinstance(zeile, str):
                                zeile = str(zeile or "")
                            # alte Konfiguration: Block-Name ohne Klammern
                            if zeile and not re.search(r"\{[a-z_]+\}", zeile, re.I) and zeile in LCD_BLOECKE:
                                zeile = "{" + zeile + "}"
                            # alle {var}-Platzhalter müssen bekannt sein
                            for var in re.findall(r"\{([a-zA-Z_]+)\}", zeile):
                                if var.lower() not in LCD_BLOECKE:
                                    return self._json(
                                        {"fehler": f"Unbekannte Variable: {var}"}, 400)
                            # gerenderte Länge mit aktuellen Stationswerten prüfen
                            werte = lcd_werte_dict(aktuell)
                            gerendert = lcd_render_vorlage(zeile, werte).rstrip()
                            if len(gerendert) > 16:
                                return self._json(
                                    {"fehler": f"Zeile „{gerendert}“ ist {len(gerendert)} Zeichen "
                                               f"lang – auf dem LCD bleiben nur 16 sichtbar"}, 400)
                            zeilen.append(zeile)
                        lcd_sauber.append(zeilen)
                    while len(lcd_sauber) < 3:
                        lcd_sauber.append(["", ""])
                else:
                    lcd_sauber = aktuell["lcd_seiten"]
                w_wechsel = str(daten.get("lcd_wechsel", aktuell["lcd_wechsel"]))
                if w_wechsel not in ("button", "auto"):
                    return self._json({"fehler": "Seitenwechsel muss Taster oder automatisch sein"}, 400)
                w_iv = float(daten.get("lcd_iv", aktuell["lcd_iv"]))
                if not 60 <= w_iv <= 3600:
                    return self._json(
                        {"fehler": "Das Seitenwechsel-Intervall muss zwischen 1 Minute und 1 Stunde liegen"},
                        400)
                w_bl = 1.0 if float(daten.get("lcd_backlight", aktuell["lcd_backlight"]) or 1) else 0.0
                w_sync_iv = float(daten.get("lcd_sync_iv", aktuell.get("lcd_sync_iv", 300)))
                if not 30 <= w_sync_iv <= 3600:
                    return self._json(
                        {"fehler": "Das Sync-Intervall muss zwischen 30 Sekunden und 1 Stunde liegen"}, 400)
                w_zeit_sync = float(daten.get("lcd_zeit_sync", aktuell.get("lcd_zeit_sync", 7200)))
                if not 0 <= w_zeit_sync <= 86400:
                    return self._json(
                        {"fehler": "Der Uhrzeit-Sync muss zwischen 0 (aus) und 24 Stunden liegen"}, 400)
                w_an = str(daten.get("lcd_schlaf_an", aktuell["lcd_schlaf_an"] or ""))[:5]
                w_aus = str(daten.get("lcd_schlaf_aus", aktuell["lcd_schlaf_aus"] or ""))[:5]
                for t in (w_an, w_aus):
                    if t and (len(t) != 5 or t[2] != ":" or not t[:2].isdigit()
                              or not t[3:].isdigit() or not 0 <= int(t[:2]) <= 23
                              or not 0 <= int(t[3:]) <= 59):
                        return self._json(
                            {"fehler": "Die Schlafzeit muss im Format HH:MM sein (z. B. 22:00)"}, 400)
                if bool(w_an) != bool(w_aus):
                    return self._json(
                        {"fehler": "Bitte beide Schlafzeiten setzen oder beide leeren"}, 400)
                w_licht = str(daten.get("lcd_schlaflicht", aktuell["lcd_schlaflicht"]))
                if w_licht not in ("aus", "an"):
                    return self._json(
                        {"fehler": "In der Schlafzeit muss das Backlight aus sein oder anbleiben"},
                        400)
            if not 2 <= intervall <= 86400:
                return self._json({"fehler": "Das Intervall muss zwischen 2 Sekunden und 24 Stunden liegen"}, 400)
            if not -10 <= offset <= 10:
                return self._json({"fehler": "Die Temperatur-Korrektur muss zwischen -10 und 10 liegen"}, 400)
            if not 0 <= tag_start < nacht_start <= 23:
                return self._json({"fehler": "Tagsüber muss vor der Nacht beginnen (z. B. 07:00 und 22:00 Uhr)"}, 400)
            if ort:
                lat = float(daten.get("ort_lat", aktuell["ort_lat"]))
                lon = float(daten.get("ort_lon", aktuell["ort_lon"]))
                name = str(daten.get("ort_name", aktuell["ort_name"]))[:80]
                if not -90 <= lat <= 90 or not -180 <= lon <= 180:
                    return self._json({"fehler": "Die Orts-Koordinaten sind ungültig (Breite -90 bis 90, Länge -180 bis 180)"}, 400)
                if (lat == 0) != (lon == 0):
                    return self._json({"fehler": "Bitte Breitengrad und Längengrad gemeinsam setzen"}, 400)
            if zeit:
                wz = str(daten.get("zeitzone") or "").strip()
                if not zeitzone_gueltig(wz):
                    return self._json({"fehler": "Unbekannte Zeitzone"}, 400)
            ntfy = "ntfy_regeln" in daten
            if ntfy:
                regeln = daten.get("ntfy_regeln", aktuell["ntfy_regeln"])
                if not isinstance(regeln, list) or len(regeln) > 50:
                    return self._json({"fehler": "Die Benachrichtigungs-Regeln sind ungültig"}, 400)
                sauber, ids = [], set()
                for r in regeln:
                    n = ntfy_regel_normalisieren(r)
                    if not n:
                        return self._json({"fehler": "Eine Benachrichtigungs-Regel ist ungültig (Typ, Richtung oder Wert)"}, 400)
                    if not n["topic"]:
                        return self._json({"fehler": f"Für „{n['name'] or 'Regel'}“ fehlt das ntfy-Topic"}, 400)
                    if n["id"] in ids:
                        return self._json({"fehler": "Zwei Regeln haben dieselbe Kennung"}, 400)
                    roh_iv = r.get("intervall")
                    if roh_iv is not None:
                        try:
                            roh_iv = float(roh_iv)
                        except (TypeError, ValueError):
                            return self._json({"fehler": f"Für „{n['name'] or 'Regel'}“ ist das Prüfintervall keine Zahl"}, 400)
                        if not 15 <= roh_iv <= 86400:
                            return self._json({"fehler": f"Das Prüfintervall von „{n['name'] or 'Regel'}“ muss zwischen 15 Sekunden und 24 Stunden liegen"}, 400)
                    if n["wert"] is not None and not -1000 <= n["wert"] <= 1000:
                        return self._json({"fehler": "Ein Schwellenwert liegt außerhalb des erlaubten Bereichs"}, 400)
                    t = TYPEN[n["typ"]]
                    braucht_wert = t["werte"] == "wert"
                    if braucht_wert and n["wert"] is None:
                        return self._json({"fehler": f"Für „{t['titel']}“ fehlt der Schwellenwert"}, 400)
                    if n["typ"] == "feuchte_delta" and n["abs"]:
                        n["wert"] = min(100.0, max(0.05, n["wert"] or 0.5))
                    ids.add(n["id"])
                    sauber.append(n)
            DB.setze_einstellung("intervall", intervall)
            DB.setze_einstellung("temp_offset", offset)
            DB.setze_einstellung("tag_start", tag_start)
            DB.setze_einstellung("nacht_start", nacht_start)
            if lueften:
                DB.setze_einstellung("lueften_schwelle", schwelle)
                DB.setze_einstellung("lueften_ziel", ziel)
            if lueftass:
                DB.setze_einstellung("lueft_min_abfall", l_ab)
                DB.setze_einstellung("lueft_min_temp", l_temp)
                DB.setze_einstellung("lueft_stabil_min", l_st)
                DB.setze_einstellung("lueft_min_dauer", l_min)
                DB.setze_einstellung("lueft_max_dauer", l_max)
            if ort:
                DB.setze_einstellung("ort_lat", lat)
                DB.setze_einstellung("ort_lon", lon)
                DB.setze_einstellung("ort_name", name)
            if zeit:
                DB.setze_einstellung("zeitzone", wz)
            if ntfy:
                DB.setze_einstellung("ntfy_regeln", json.dumps(sauber, ensure_ascii=False))
            if display:
                DB.setze_einstellung("display_intervall", d_int)
                DB.setze_einstellung("display_seiten", json.dumps(d_seiten))
            if lcd:
                DB.setze_einstellung("lcd_seiten", json.dumps(lcd_sauber, ensure_ascii=False))
                DB.setze_einstellung("lcd_wechsel", w_wechsel)
                DB.setze_einstellung("lcd_iv", w_iv)
                DB.setze_einstellung("lcd_backlight", w_bl)
                DB.setze_einstellung("lcd_schlaf_an", w_an)
                DB.setze_einstellung("lcd_schlaf_aus", w_aus)
                DB.setze_einstellung("lcd_schlaflicht", w_licht)
                DB.setze_einstellung("lcd_sync_iv", w_sync_iv)
                DB.setze_einstellung("lcd_zeit_sync", w_zeit_sync)
            MESSER.wecker.set()  # neues Intervall sofort übernehmen
            if ntfy and BENACHRICHTIGER:
                BENACHRICHTIGER.jetzt_pruefen()  # neue Regeln sofort prüfen
            self._json(DB.einstellungen())
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            self._json({"fehler": "Ungültige Eingabe"}, 400)


# ----------------------------------------------------------------- Oberfläche
HTML = r"""<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#f6f6f7">
<link rel="icon" type="image/png" href="/numo_hello.png">
<title>Raumklima</title>
<style>
:root{
  --bg:#f6f6f7;--karte:#ffffff;--karte2:#fafafa;--rand:#e3e3e6;--text:#18181b;
  --grau:#71717a;--grau2:#a1a1aa;--temp:#c2410c;--feu:#0369a1;--ok:#15803d;--fehler:#b91c1c;--radius:10px;
  --ease:cubic-bezier(.22,.9,.28,1);--tr:.16s;
}
*{box-sizing:border-box;margin:0}
body{
  background:var(--bg);color:var(--text);min-height:100vh;
  font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
}
.verborgen{display:none!important}
.seite{max-width:1100px;margin:0 auto;padding:20px 18px 56px}
.kopf{display:flex;justify-content:flex-start;align-items:center;gap:12px;margin-bottom:20px}
h1{font-size:22px;font-weight:650;letter-spacing:-.01em}
.status{display:flex;align-items:center;gap:8px;color:var(--grau);font-size:13px;margin-top:3px}
.punkt{width:8px;height:8px;border-radius:50%;background:var(--grau2);flex:none;transition:background .3s}
.punkt.ok{background:var(--ok);animation:puls .55s var(--ease)}
.punkt.aus{background:var(--fehler);animation:puls .55s var(--ease)}
.aktionen,.zurueck{display:flex;align-items:center;gap:10px}
.ibtn{display:inline-flex;align-items:center;gap:8px;padding:10px 15px;border-radius:8px;background:transparent;
  border:0;color:var(--text);text-decoration:none;font-weight:500;cursor:pointer;font-size:15px}
.ibtn:hover{background:#e9e9ec}
.ibtn svg{width:18px;height:18px;stroke:currentColor;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;flex:none}
@media(max-width:560px){.ibtn span{display:none}.ibtn{padding:11px}}

/* Eine Menüleiste für alle Seiten – Settings, Benachrichtigungen und LCD bleiben in den Einstellungen */
.menueWrap{max-width:1100px;margin:0 auto;padding:12px 18px 0}
.hauptmenue{display:flex;flex-wrap:wrap;align-items:center;gap:2px;padding:8px 10px;
  background:var(--karte);border:1px solid var(--rand);border-radius:var(--radius)}
.hauptmenue .ibtn{padding:9px 12px;font-size:14px;color:var(--text)}
.hauptmenue .ibtn:hover{background:#e9e9ec}
.hauptmenue .ibtn svg{width:17px;height:17px}
.hauptmenue .ibtn span{display:inline}
.mnItem{position:relative;display:inline-flex;align-items:center}
.mnItem>.ibtn{padding-right:10px}
.mnKlippe{width:13px;height:13px;margin-left:3px;color:var(--grau);
  transition:transform .16s var(--ease)}
.mnItem.offen .mnKlippe{transform:rotate(180deg)}
.mnUnter{display:none;position:absolute;top:100%;left:0;z-index:30;min-width:200px;flex-direction:column;
  padding:6px;background:var(--karte);border:1px solid var(--rand);border-radius:10px;
  box-shadow:0 10px 26px rgba(0,0,0,.12)}
.mnItem.offen .mnUnter{display:flex;animation:fadeUp .18s var(--ease)}
.mnUnter a{display:flex;align-items:center;gap:8px;padding:9px 10px;border-radius:7px;
  color:var(--text);text-decoration:none;font-size:14px}
.mnUnter a:hover{background:#e9e9ec}
.mnUnter a svg{width:16px;height:16px;stroke:currentColor;fill:none;stroke-width:1.8;
  stroke-linecap:round;stroke-linejoin:round;flex:none}
@media(max-width:560px){.hauptmenue .ibtn span{display:inline}.hauptmenue .ibtn{padding:8px;font-size:13px}}

/* Maskottchen Numo – bewusst zurückhaltend als Akzent */
.kopfMitNumo{display:flex;align-items:center;gap:12px}
.numo{width:46px;height:46px;flex:none;user-select:none;pointer-events:none;
  transform-origin:72% 78%;animation:numoGruss 9s ease-in-out infinite}
.numoKlein{width:36px;height:36px}
.mnNumo{margin-left:auto;width:30px;height:30px}
/* Großer Numo dauerhaft am Seitenende */
.numoFuss{display:flex;justify-content:center;padding:6px 18px 30px;max-width:1100px;margin:0 auto}
.numoFuss img{width:112px;height:112px;opacity:.9;transform-origin:72% 78%;
  animation:numoGruss 9s ease-in-out infinite}
@media(max-width:560px){.numoFuss img{width:82px;height:82px}}
@keyframes numoWackel{0%,90%,100%{transform:rotate(0)}93%{transform:rotate(4deg)}96%{transform:rotate(-3deg)}}
.kopfMitNumo .numoKlein{animation:numoWackel 11s ease-in-out infinite}
@keyframes numoGruss{0%,88%,100%{transform:rotate(0)}91%{transform:rotate(-6deg)}94%{transform:rotate(5deg)}97%{transform:rotate(-2deg)}}
.hilfeIntroMitNumo{display:flex;align-items:flex-start;gap:16px;max-width:920px}
.hilfeIntroMitNumo .hilfeIntro{flex:1}
.hilfeNumo{width:78px;height:78px;flex:none;opacity:.92;transform:rotate(-4deg)}
@media(max-width:560px){.numo{width:38px;height:38px}.hilfeNumo{width:56px;height:56px}}

/* Kleine UI-Verbesserungen: ruhige Anker-Sprünge, sichtbarer Tastaturfokus */
html{scroll-behavior:smooth}
a:focus-visible,button:focus-visible,.ibtn:focus-visible{outline:2px solid var(--grau);outline-offset:2px}

/* Startseite */
.hero{display:grid;grid-template-columns:repeat(4, 1fr);gap:14px}
@media(max-width:900px){.hero{grid-template-columns:1fr}}
.karte{background:var(--karte);border:1px solid var(--rand);border-radius:var(--radius);padding:20px}
.hero .karte{position:relative;min-height:250px;display:flex;flex-direction:column}
.label{font-size:12px;letter-spacing:.05em;text-transform:uppercase;color:var(--grau);font-weight:600}
.gross{display:flex;align-items:baseline;gap:6px;margin:8px 0 2px}
.zahl{font-weight:400;letter-spacing:-.03em;line-height:1;font-variant-numeric:tabular-nums}
#kT .zahl{font-size:clamp(64px,11vw,118px)}
#kF .zahl{font-size:clamp(48px,6.5vw,80px)}
#kA .zahl{font-size:clamp(44px,6vw,76px)}
#kD .zahl{font-size:clamp(44px,6vw,76px)}
.einheit{font-size:clamp(22px,3vw,34px);color:var(--grau);font-weight:400}
.nv{font-size:22px;font-weight:600;color:var(--fehler);padding:42px 0}
.trend,.beschr{color:var(--grau);font-size:14px;min-height:21px}
#kF .beschr{font-size:16px;font-weight:600;color:var(--text);margin:2px 0 6px}
.spark{margin-top:auto;width:100%;height:64px;display:block}
.nichtok .trend,.nichtok .beschr,.nichtok .spark,.nichtok .risk-indicator,.nichtok .ktab{display:none}
.luefBox{margin-top:18px;font-size:20px;line-height:1.5;color:var(--text)}
.luefText{font-weight:650}
.luefBox .grau{font-size:15px}
/* Lüftungsassistent */
.lueftBanner{margin:-6px 0 18px;padding:15px 18px;border:1px solid #fcd34d;background:#fffbeb;
  border-radius:var(--radius);display:flex;flex-direction:column;gap:3px}
.lueftBanner.schliessen{border-color:#fca5a5;background:#fef2f2}
.lueftBanner.schliessen .lbTitel{color:var(--fehler)}
.lbTitel{font-size:18px;font-weight:650}
.lbDetail{color:var(--grau);font-size:14px;line-height:1.5}
.lbLink{margin-top:5px;font-size:13px;color:var(--text);font-weight:600;align-self:flex-start}
.lueftZahl{display:inline-flex;align-items:baseline;gap:6px;margin:6px 0 2px}
.lueftZahl .zahl{font-size:34px}
.lueftZahl .einheit{font-size:15px}
.lueftKarte h3{font-variant-numeric:tabular-nums}
.lueftKarte{cursor:pointer;transition:border-color .16s var(--ease),transform .14s var(--ease)}
.lueftKarte:hover{border-color:var(--grau)}
.lueftKarte:active{transform:scale(.995)}
.lueftKarte:focus-visible{outline:2px solid var(--grau);outline-offset:2px}
.lueftDetailKopf{margin-bottom:12px}
.lueftDetailGrund{font-size:13px;color:var(--grau);line-height:1.6;margin-top:14px}
.fehler{color:var(--fehler);margin-top:12px;font-size:14px}
.abschnitt{margin:30px 0 12px;font-size:13px;letter-spacing:.05em;text-transform:uppercase;color:var(--grau);font-weight:600}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:14px}
.stats .tagTitel{grid-column:1/-1;margin:12px 2px -4px;font-size:13px;font-weight:650;color:var(--grau)}
#trStats{grid-template-columns:repeat(auto-fit,minmax(260px,1fr))}
.hero .karte[data-feld]{cursor:pointer}
.hero .karte[data-feld]:focus-visible{outline:2px solid var(--grau2);outline-offset:2px}
.stat{padding:16px 18px}
.stat-kopf{display:flex;justify-content:space-between;align-items:baseline;gap:10px;margin-bottom:10px;flex-wrap:wrap}
.stat h3{font-size:16px;font-weight:650}
.sub{color:var(--grau);font-size:12px}
.tab{display:grid;grid-template-columns:88px repeat(4,minmax(0,1fr));gap:0 10px;align-items:baseline}
@media(max-width:640px){.tab{grid-template-columns:70px repeat(4,minmax(0,1fr));gap:0 6px}.tab .w{font-size:16px}.tab .h{font-size:10px}}
.ztab{display:flex;flex-direction:column}
.zrow{display:grid;grid-template-columns:minmax(140px,1.1fr) repeat(4,minmax(0,1fr));gap:0 12px;align-items:baseline;
  padding:8px 0;border-top:1px solid var(--rand)}
.zrow:first-child{border-top:0}
.ztab .zh{color:var(--grau);font-size:12px;text-transform:uppercase;letter-spacing:.04em;font-weight:600;
  padding-bottom:6px;border-bottom:1px solid var(--rand)}
.zn{color:var(--grau);font-size:14px}
.zv .v{font-size:19px;font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap}
.zv .v small{display:block;font-size:11px;color:var(--grau);font-weight:400;margin-top:1px}
.zv.t .v{color:var(--temp)}.zv.f .v{color:var(--feu)}.zv.a .v{color:#7c3aed}.zv.d .v{color:#8b5cf6}
@media(max-width:640px){.zrow{grid-template-columns:minmax(80px,1fr) repeat(3,minmax(0,1fr));gap:0 6px}
  .zv .v{font-size:16px}.ztab .zh{font-size:10px}.zn{font-size:12px}}
.ntfyKarte{border:1px solid var(--rand);border-radius:12px;padding:16px 18px;margin-bottom:12px;
  background:var(--karte2);transition:border-color .2s var(--ease)}
.ntfyKarte:hover{border-color:var(--grau)}
.ntfyKarte.aus{opacity:.6}
.ntfyKopf{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:12px}
.ntfyTitel{font-weight:650;font-size:16px}
.ntfyBed{font-size:15px;margin:8px 0;line-height:1.5}
.ntfyMeta{font-size:13px;color:var(--grau);margin-top:6px}
.ntfyAktionen{display:flex;gap:8px;align-items:center;margin-top:14px;flex-wrap:wrap}
.ntfyAktionen button,.ntfyAktionen .schalter{font-size:13px;padding:8px 14px}
.tab>div{padding:7px 0;border-top:1px solid var(--rand)}
.tab .h{border-top:0;color:var(--grau);font-size:11px;text-transform:uppercase;letter-spacing:.04em;padding:0 0 4px}
.tab .h .e{text-transform:none;letter-spacing:0}
.tab .n{color:var(--grau);font-size:14px}
.tab .w{font-size:19px;font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap}
.tab .w small{display:block;font-size:11px;color:var(--grau);font-weight:400}
.tab .t{color:var(--temp)}.tab .f{color:var(--feu)}.tab .a{color:#7c3aed}.tab .d{color:#8b5cf6}
/* Einzelne Wert-Kachel (Startseite) */
.ktab{display:grid;grid-template-columns:1fr auto;gap:0 12px;align-items:baseline}
.ktab>div{padding:7px 0;border-top:1px solid var(--rand)}
.ktab .n{color:var(--grau);font-size:14px}
.ktab .v{font-size:21px;font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap;text-align:right}
.ktab .v small{display:block;font-size:11px;color:var(--grau);font-weight:400}
.ktab .t{color:var(--temp)}.ktab .f{color:var(--feu)}.ktab .a{color:#7c3aed}.ktab .d{color:#8b5cf6}
@media(max-width:640px){.ktab .v{font-size:18px}}
.leer{color:var(--grau);padding:14px 0}

/* Kondensationsrisiko */
.hero-condens{margin-top:14px}
.risk-indicator{display:flex;align-items:center;gap:10px;margin:10px 0}
.risk-dot{width:12px;height:12px;border-radius:50%;background:#d1d5db}
.risk-dot.niedrig{background:#22c55e}
.risk-dot.mittel{background:#eab308}
.risk-dot.hoch{background:#ef4444}
.risk-text{font-size:18px;font-weight:600}

/* Verlauf */
.steuer{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:12px}
.segment{display:inline-flex;flex-wrap:wrap;gap:2px;padding:3px;background:transparent;border:0;border-radius:8px}
.segment button{background:transparent;border:0;border-radius:8px;padding:8px 13px;color:var(--grau);font:inherit;cursor:pointer}
.segment button:hover{color:var(--text)}
.segment button.aktiv{background:#e9e9ec;color:var(--text);font-weight:600}
select,input{font:inherit;color:var(--text);background:var(--karte);border:1px solid var(--rand);border-radius:8px;padding:9px 12px}
button.primaer{font:inherit;font-weight:600;color:var(--text);background:transparent;border:0;border-radius:8px;padding:11px 20px;cursor:pointer}
button.sekundaer{font:inherit;color:var(--text);background:transparent;border:0;border-radius:8px;padding:9px 14px;cursor:pointer}
button.primaer:hover,button.sekundaer:hover{background:#e9e9ec}
button:disabled{opacity:.4;cursor:default}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px}
.exp{display:inline-flex;align-items:center;gap:9px;font:inherit;font-weight:600;color:var(--text);
  background:transparent;border:0;border-radius:8px;padding:11px 20px;cursor:pointer;user-select:none}
.exp:hover{transform:translateY(-1px);background:#e9e9ec}
.exp:active{transform:scale(1.05);transition-duration:.07s}
.exp svg{width:17px;height:17px;stroke:currentColor;fill:none;stroke-width:1.8;
  stroke-linecap:round;stroke-linejoin:round;flex:none}
.exp .dreh,.exp .haken{display:none}
.exp.laedt{opacity:.75;cursor:default}
.exp.laedt .ico,.exp.laedt .haken{display:none}
.exp.laedt .dreh{display:block;stroke-dasharray:28 24;animation:drehen .7s linear infinite}
.exp.fertig{background:transparent;color:var(--ok);cursor:default}
.exp.fertig .ico,.exp.fertig .dreh{display:none}
.exp.fertig .haken{display:block}
.exp.fehler{background:transparent;color:var(--fehler);cursor:default}
.exp.fehler .haken,.exp.fehler .dreh{display:none}
@keyframes drehen{to{transform:rotate(360deg)}}
.expzeile{display:flex;gap:10px;flex-wrap:wrap;margin-top:12px}

/* ---------- Bewegung / Feedback ---------- */
.ibtn,button,.segment button,select,input{
  transition:background var(--tr),color var(--tr),border-color var(--tr),box-shadow var(--tr),transform .14s var(--ease)}
.ibtn:hover,button:not(:disabled):hover{transform:translateY(-1px)}
.ibtn:active,button:not(:disabled):active{transform:scale(1.05);transition-duration:.07s}
input:focus,select:focus{border-color:var(--grau2);box-shadow:0 0 0 3px rgba(24,24,27,.07);outline:none}
.karte,.chartkarte,table{transition:border-color .18s}
.karte:hover,.chartkarte:hover{border-color:#d4d4d8}

@keyframes reinR{from{opacity:0;transform:translateX(34px)}to{opacity:1;transform:none}}
@keyframes reinL{from{opacity:0;transform:translateX(-34px)}to{opacity:1;transform:none}}
.seite.reinR{animation:reinR .32s var(--ease)}
.seite.reinL{animation:reinL .32s var(--ease)}

@keyframes karteRein{from{opacity:0;transform:translateY(12px) scale(.985)}to{opacity:1;transform:none}}
.stats .stat{animation:karteRein .34s var(--ease) both}
.stats .stat:nth-child(2){animation-delay:.05s}
.stats .stat:nth-child(3){animation-delay:.1s}
.stats .stat:nth-child(4){animation-delay:.15s}
.stats .stat:nth-child(5){animation-delay:.2s}

@keyframes pop{0%{transform:scale(1)}40%{transform:scale(1.07)}100%{transform:scale(1)}}
.zahl{display:inline-block}
.zahl.neu{animation:pop .34s var(--ease)}
.segment button.aktiv{animation:pop .26s var(--ease)}
.exp.fertig{animation:pop .34s var(--ease)}
button.primaer.gespeichert{background:transparent;color:var(--ok);animation:pop .34s var(--ease)}

@keyframes puls{0%{transform:scale(.3);opacity:0}60%{transform:scale(1.3)}100%{transform:scale(1);opacity:1}}

@keyframes fadeUp{from{opacity:0;transform:translateY(5px)}to{opacity:1;transform:none}}
.melde{animation:fadeUp .3s var(--ease)}

@keyframes chartRein{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
.chartkarte.chartRein{animation:chartRein .34s var(--ease) both}

/* ---------- Aufklappbereich erweiterte Statistiken ---------- */
.knopfzeile{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:14px}

@media(prefers-reduced-motion:reduce){
  *,*::before,*::after{animation-duration:.01ms!important;animation-iteration-count:1!important;
    transition-duration:.01ms!important}
}
.chartkarte{background:var(--karte);border:1px solid var(--rand);border-radius:var(--radius);padding:14px 14px 8px;margin-bottom:14px}
.charttitel{font-weight:600;font-size:14px;margin:0 0 6px 4px}
.charttitel span{color:var(--grau);font-weight:400}
.klegende{display:flex;flex-wrap:wrap;gap:6px 16px;margin:0 0 8px 4px;font-size:12.5px;color:var(--grau)}
.kleg{display:inline-flex;align-items:center;gap:6px;white-space:nowrap}
.kleg i{width:10px;height:10px;border-radius:3px;display:inline-block;flex:none}
canvas{width:100%;display:block;touch-action:pan-y}
.chartkarte canvas{height:280px}
#cSL{height:140px}
.grau{color:var(--grau);font-size:13px}
table{width:100%;border-collapse:collapse;background:var(--karte);border-radius:var(--radius);overflow:hidden;border:1px solid var(--rand)}
th,td{padding:10px 14px;text-align:left;border-bottom:1px solid var(--rand);font-variant-numeric:tabular-nums}
th{color:var(--grau);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.04em}
tr:last-child td{border-bottom:0}

/* Einstellungen */
.form{max-width:560px}
.form h3{font-size:15px;margin:20px 0 8px}
.form h3:first-child{margin-top:0}
.form .reihe{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.form input[type=number]{width:110px}
/* LCD am Arduino: Blöcke, Slots, Vorschau (Drag & Drop) */
.lcdTitel{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--grau);
  font-weight:650;margin:14px 0 6px}
.lcdPalette{display:flex;flex-wrap:wrap;gap:8px}
.lcdChip{display:inline-flex;align-items:center;gap:6px;padding:7px 11px;border:1px dashed var(--rand);
  border-radius:8px;background:var(--karte2);cursor:pointer;font-size:14px;font-family:inherit}
.lcdChip:hover{border-color:var(--text);background:var(--karte)}
.lcdChip .val{color:var(--grau);font-size:12px}
.lcdPage{border:1px solid var(--rand);border-radius:10px;padding:10px 12px;margin-bottom:10px;
  background:var(--karte2)}
.lcdPage h4{margin:0 0 8px;font-size:12px;letter-spacing:.04em;text-transform:uppercase;
  color:var(--grau);font-weight:650}
.lcdVorlage{width:100%;font:inherit;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  font-size:13px;padding:7px 10px;border:1px solid var(--rand);border-radius:6px;
  background:var(--karte);color:var(--text);margin-bottom:4px}
.lcdVorlage:focus{outline:2px solid var(--text);border-color:transparent}
.lcdZaehler{margin-left:auto;font-size:11px;color:var(--grau2);white-space:nowrap}
.lcdZaehler.voll{color:var(--fehler);font-weight:650}
.lcdZeileTitel{font-size:11px;color:var(--grau);margin:6px 0 3px;display:flex;
  justify-content:space-between;align-items:center}
/* Vorschau: grünes 16x2-Display wie das echte LCD */
.lcdPreviews{display:flex;flex-wrap:wrap;gap:16px}
.lcdGeraet{background:#2f332b;border-radius:10px;padding:12px 12px 8px;
  box-shadow:0 2px 8px rgba(0,0,0,.25)}
.lcdScreen{background:#9ecb3e;color:#1d2b12;
  font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  font-size:16px;line-height:1.55;letter-spacing:5px;padding:8px 10px;border-radius:4px;
  box-shadow:inset 0 0 12px rgba(40,80,10,.25);white-space:pre;overflow:hidden}
.lcdScreen.los{filter:brightness(.45)}
.lcdNr{color:#b9c2ae;font-size:11px;text-align:center;margin-top:6px}

/* Hilfe / Erklärungen (eigene Seite) */
.hilfeIntro{font-size:15px;line-height:1.65;margin-bottom:4px;max-width:74ch}
.hilfeAbschnitt{margin-top:30px}
.hilfeAbschnitt>h2{font-size:17px;font-weight:650;letter-spacing:-.01em;margin:0 0 10px}
.hilfeKarte{background:var(--karte);border:1px solid var(--rand);border-radius:var(--radius);
  padding:16px 18px 18px;animation:karteRein .3s var(--ease) both}
.hilfeKarte:nth-child(2){animation-delay:.04s}
.hilfeKarte h4{font-size:12px;text-transform:uppercase;letter-spacing:.05em;color:var(--grau);
  font-weight:650;margin:18px 0 6px}
.hilfeKarte h4:first-child{margin-top:4px}
.hilfeKarte p{font-size:14.5px;line-height:1.65;margin:0}
.hilfeKarte .formel{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px;
  background:#f4f4f5;border:1px solid var(--rand);border-radius:8px;padding:10px 12px;margin-top:8px;
  overflow-x:auto;line-height:1.65}
.hilfeSprung{animation:pop .5s var(--ease)}

/* Außenwetter / Lüften-Vergleich */
.vergleich{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:14px}
.vergleich .karte{margin-bottom:0}
.vkarte h3{font-size:16px;font-weight:650;margin-bottom:2px}
.chip{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:650;margin-bottom:10px}
.chip.gut{background:#dcfce7;color:var(--ok)}
.chip.schlecht{background:#fee2e2;color:var(--fehler)}
.chip.mittel{background:#fef3c7;color:#a16207}
.urteil{margin-top:14px;font-size:15.5px;line-height:1.6}
.urteil strong{font-weight:650}
.wTabelle td:nth-child(2),.wTabelle td:nth-child(3){font-variant-numeric:tabular-nums}

/* --- ntfy-Regeln und Assistent --- */
.ntfyKarte{border:1px solid var(--rand);border-radius:var(--radius);padding:14px;margin-bottom:10px;background:var(--karte)}
.ntfyKarte.aus{opacity:.55}
.ntfyKarte .nkKopf{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.ntfyTitel{font-weight:650;font-size:15.5px}
.ntfyBed{font-size:14.5px;margin-top:6px}
.ntfyMeta{font-size:12.5px;color:var(--grau);margin-top:4px}
.ntfyAktionen{display:flex;gap:8px;align-items:center;margin-top:10px;flex-wrap:wrap}
.ntfyAktionen button,.ntfyAktionen .schalter{font-size:13px;padding:6px 12px}
.schalter{display:inline-flex;align-items:center;gap:6px;cursor:pointer;color:var(--grau)}
.schalter input{width:15px;height:15px;accent-color:var(--ok)}
.ntfyPfad{font-size:12.5px;color:var(--grau);word-break:break-all}
.ntfyPfad a{color:var(--feu)}

.modal{position:fixed;inset:0;background:rgba(24,24,27,.42);display:flex;align-items:center;justify-content:center;
  padding:20px;z-index:60;opacity:1;transition:opacity .18s var(--ease)}
.modal[hidden]{display:none}
.modalBox{background:var(--karte);border:1px solid var(--rand);border-radius:14px;width:100%;max-width:540px;
  max-height:88vh;overflow:auto;padding:20px;box-shadow:0 18px 48px rgba(0,0,0,.22)}
.modalBox h3{margin-bottom:6px}
.punkte{display:flex;gap:6px;margin:12px 0 16px}
.punkt{flex:1;height:3px;border-radius:2px;background:var(--rand)}
.punkt.aktiv{background:var(--text)}
.punkt.fertig{background:var(--ok)}
.wizardFeld{margin-bottom:12px}
.wizardFeld label,.wahlzeile{display:block;font-size:13px;color:var(--grau);margin-bottom:4px}
.wizardFeld input[type=text],.wizardFeld input[type=number],.wizardFeld textarea,.wizardFeld select{
  width:100%;padding:8px 10px;border:1px solid var(--rand);border-radius:8px;background:var(--karte);
  font:inherit;color:var(--text);box-sizing:border-box}
.wizardFeld textarea{min-height:64px;resize:vertical}
.wizKatTitel{font-weight:600;font-size:13px;color:var(--text);margin:14px 0 6px;text-transform:uppercase;letter-spacing:.03em;display:flex;align-items:center;gap:6px}
.wizKatTitel:first-child{margin-top:4px}
.wizKatGruppe{display:flex;flex-direction:column;gap:6px;margin-bottom:6px}
.wahl{display:flex;align-items:center;gap:9px;padding:9px 10px;border:1px solid var(--rand);border-radius:8px;
  margin-bottom:7px;cursor:pointer;font-size:14.5px}
.wahl input{width:16px;height:16px;accent-color:var(--text);flex:none}
.wahl.aktiv{border-color:var(--text);background:var(--karte)}
.hinweis{font-size:13px;color:var(--grau);line-height:1.6}
.wizardFuss{display:flex;gap:8px;align-items:center;margin-top:18px}
.wizardFuss .primaer{margin-left:auto}
.wizardFehler{color:var(--fehler);font-size:13px;margin-top:10px}
.mono{font-family:ui-monospace,monospace;font-size:.92em}
.wTabelle tr.gut td:last-child{color:var(--ok);font-weight:650}
.wTabelle tr.schlecht td:last-child{color:var(--fehler)}
.wTabelle tr.mittel td:last-child{color:#a16207}
.wTabelle tr.aktuell td{background:var(--karte2)}
.ortTreffer button{display:block;width:100%;text-align:left;margin-top:6px}
</style>
</head>
<body>

<!-- ===================== MENÜLEISTE (auf allen Seiten) ===================== -->
<div class="menueWrap">
  <nav class="hauptmenue" aria-label="Menü">
    <a class="ibtn" href="#home" title="Startseite">
      <svg viewBox="0 0 24 24"><path d="M3 10l9-7 9 7"/><path d="M5 9v11h14V9"/><path d="M9 20v-6h6v6"/></svg><span>Start</span>
    </a>
    <div class="mnItem" id="mnLueften">
      <button class="ibtn mnTrigger" type="button" aria-haspopup="true" aria-expanded="false" title="Verlauf oder Vergleich wählen">
        <svg viewBox="0 0 24 24"><path d="M3 20V6a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v14"/><path d="M15 8l6-3v15l-6-3"/><path d="M2 20h20"/><path d="M9 4v16"/></svg><span>Lüften</span>
        <svg class="mnKlippe" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>
      </button>
      <div class="mnUnter">
        <a href="#lueften"><svg viewBox="0 0 24 24"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></svg><span>Verlauf</span></a>
        <a href="#wetter"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.9 4.9l1.4 1.4m11.4 11.4l1.4 1.4M2 12h2m16 0h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg><span>Vergleich – drinnen vs. draußen</span></a>
      </div>
    </div>
    <a class="ibtn" href="#statistik" title="Statistiken und erweiterte Statistiken">
      <svg viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M3 15h18M9 3v18"/></svg><span>Statistik</span>
    </a>
    <a class="ibtn" href="#verlauf" title="Verlauf und Histogramm">
      <svg viewBox="0 0 24 24"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></svg><span>Verlauf</span>
    </a>
    <a class="ibtn" href="__DOKU_URL__" target="_blank" rel="noopener" title="Hilfe und Dokumentation öffnen">
      <svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="M9.1 9a3 3 0 0 1 5.8 1c0 2-3 2.6-3 4"/><path d="M12 17.5h.01"/></svg><span>Hilfe</span>
    </a>
    <a class="ibtn" href="#einstellungen" title="Einstellungen">
      <svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3h0a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5h0a1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8v0a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg><span>Einstellungen</span>
    </a>
    <img class="numo numoKlein mnNumo" src="/numo_hello.png" alt="" aria-hidden="true">
  </nav>
</div>

<!-- ===================== STARTSEITE ===================== -->
<section class="seite" id="seite-home">
  <header class="kopf">
    <div class="kopfMitNumo">
      <img class="numo" src="/numo_hello.png" alt="" aria-hidden="true">
      <div>
        <h1>Raumklima</h1>
        <div class="status"><span class="punkt" id="punkt"></span><span id="stand">Verbinde …</span></div>
      </div>
    </div>
  </header>

  <div class="lueftBanner verborgen" id="lueftBanner" role="status">
    <div class="lbTitel" id="lbTitel">–</div>
    <div class="lbDetail" id="lbDetail"></div>
    <a class="lbLink" href="#lueften">Zum Lüftungsassistenten →</a>
  </div>

  <div class="hero">
    <div class="karte" id="kT" data-feld="temp" tabindex="0" role="button" title="Verlauf Temperatur öffnen">
      <div class="label">Temperatur</div>
      <div class="gross" id="gT"><span class="zahl" id="temp">–</span><span class="einheit">°C</span></div>
      <div class="nv verborgen">Keine Messwerte verfügbar</div>
      <div class="trend" id="trT"></div>
      <canvas class="spark" id="sT"></canvas>
    </div>
    <div class="karte" id="kF" data-feld="feuchte" tabindex="0" role="button" title="Verlauf Luftfeuchte öffnen">
      <div class="label">Luftfeuchte</div>
      <div class="gross" id="gF"><span class="zahl" id="feuchteWert">–</span><span class="einheit">%</span></div>
      <div class="nv verborgen">Keine Messwerte verfügbar</div>
      <div class="trend" id="trF"></div>
      <div class="beschr" id="feuchteWort">–</div>
      <canvas class="spark" id="sF"></canvas>
    </div>
    <div class="karte" id="kA" data-feld="abs" tabindex="0" role="button" title="Verlauf Absolute Feuchte öffnen">
      <div class="label">Absolute Feuchte</div>
      <div class="gross" id="gA"><span class="zahl" id="absWert">–</span><span class="einheit">g/m³</span></div>
      <div class="nv verborgen">Keine Messwerte verfügbar</div>
      <div class="trend" id="trA"></div>
      <canvas class="spark" id="sA"></canvas>
    </div>
    <div class="karte" id="kD" data-feld="taupunkt" tabindex="0" role="button" title="Verlauf Taupunkt öffnen">
      <div class="label">Taupunkt</div>
      <div class="gross" id="gD"><span class="zahl" id="taupunkt">–</span><span class="einheit">°C</span></div>
      <div class="nv verborgen">Keine Messwerte verfügbar</div>
      <div class="trend" id="trD"></div>
      <canvas class="spark" id="sD"></canvas>
    </div>
  </div>
  <div class="luefBox" id="luefBox">
    <span class="luefText" id="luefText">–</span><span class="grau" id="luefSub"></span>
  </div>

  <div class="hero-condens">
    <div class="karte" id="kKondens">
      <div class="label">Kondensationsrisiko</div>
      <div class="risk-indicator" id="riskIndicator">
        <span class="risk-dot" id="riskDot"></span>
        <span class="risk-text" id="riskText">–</span>
      </div>
      <div class="ktab" style="margin-top:12px">
        <div class="n">Raumtemperatur</div><div class="v t" id="riskTemp">–</div>
        <div class="n">Taupunkt</div><div class="v d" id="riskTaupunkt">–</div>
        <div class="n">Differenz</div><div class="v" id="riskAbstand">–</div>
      </div>
    </div>
  </div>
  <div class="knopfzeile" id="luefAktionen">
    <a class="ibtn" href="#wetter" title="Vergleich mit dem Wetter draußen">
      <svg viewBox="0 0 24 24"><path d="M12 3v2m0 14v2m9-9h-2M5 12H3m14.5-6.5l-1.4 1.4M7.9 16.1l-1.4 1.4m11 0l-1.4-1.4M7.9 7.9L6.5 6.5"/><circle cx="12" cy="12" r="4"/></svg>
      <span>Mehr Optionen: draußen vs. drinnen</span>
    </a>
  </div>
  <div class="fehler" id="fehler"></div>

  <div class="abschnitt">Trends</div>
  <div class="steuer">
    <div class="segment" id="segTrend">
      <button data-r="30m" class="aktiv">30 Min</button>
      <button data-r="1h">1 Std</button>
      <button data-r="24h">24 Std</button>
      <button data-r="30d">Monat</button>
      <button data-r="custom">Eigener Zeitraum</button>
    </div>
    <span class="grau" id="trN"></span>
  </div>
  <div class="steuer verborgen" id="trEigen">
    <input type="datetime-local" id="trVon"><span class="grau">bis</span><input type="datetime-local" id="trBis">
    <button class="sekundaer" id="trAnwenden">Anwenden</button>
  </div>
  <div class="steuer">
    <div class="segment" id="segTrFeld">
      <button data-tf="alle" class="aktiv">Alle</button>
      <button data-tf="temp">Temperatur</button>
      <button data-tf="feuchte">Feuchte</button>
      <button data-tf="abs">Abs. Feuchte</button>
      <button data-tf="taupunkt">Taupunkt</button>
    </div>
    <button class="sekundaer" id="trVerlauf" style="margin-left:auto">Verlauf öffnen →</button>
  </div>
  <div class="stats" id="trStats"></div>
  <div id="trDiagramme">
    <div class="chartkarte" id="wTr1"><div class="charttitel">Temperatur &amp; Taupunkt <span>in °C</span></div><div class="klegende" id="kLegTr1"></div><canvas id="cTr1" data-erkl="temp"></canvas></div>
    <div class="chartkarte" id="wTr2"><div class="charttitel">Luftfeuchte &amp; Absolute Feuchte <span>relative Veränderung · Start = 100 %</span></div><div class="klegende" id="kLegTr2"></div><canvas id="cTr2" data-erkl="feuchte"></canvas></div>
  </div>
  <div class="grau" id="trHinweis"></div>
</section>

<!-- ===================== VERLAUF / HISTOGRAMM ===================== -->
<section class="seite verborgen" id="seite-verlauf">
  <header class="kopf">
    <div class="zurueck">
      <h1>Verlauf &amp; Histogramm</h1>
    </div>
    <img class="numo numoKlein" src="/numo_hello.png" alt="" aria-hidden="true">
  </header>

  <div class="steuer">
    <div class="segment" id="segAnsicht">
      <button data-v="verlauf" class="aktiv">Verlauf</button>
      <button data-v="verteilung">Histogramm</button>
      <button data-v="tage">Tage</button>
      <button data-v="tabelle">Tabelle</button>
    </div>
  </div>
  <div class="steuer">
    <span class="grau" id="vZeitraum"></span>
    <div class="segment" id="segZeitraum">
      <button data-z="1h">1 Std</button>
      <button data-z="3h">3 Std</button>
      <button data-z="6h">6 Std</button>
      <button data-z="24h">24 Std</button>
      <button data-z="tag">Tag</button>
      <button data-z="tagzeit">Tagsüber</button>
      <button data-z="nacht">Nacht</button>
      <button data-z="3d">3 Tage</button>
      <button data-z="7d">7 Tage</button>
      <button data-z="30d">30 Tage</button>
      <button data-z="100d" data-lang>100 Tage</button>
      <button data-z="1j" data-lang>1 Jahr</button>
      <button data-z="alles" data-lang>Alles</button>
      <button data-z="custom">Eigener Zeitraum</button>
    </div>
  </div>
  <div class="steuer verborgen" id="vEigen">
    <input type="datetime-local" id="vVon"><span class="grau">bis</span><input type="datetime-local" id="vBis">
    <button class="sekundaer" id="vAnwenden">Anwenden</button>
  </div>
  <div class="steuer" id="feldZeile">
    <div class="segment" id="segFeld">
      <button data-f="alle" class="aktiv">Alle</button>
      <button data-f="temp">Temperatur</button>
      <button data-f="feuchte">Feuchte</button>
      <button data-f="abs">Abs. Feuchte</button>
      <button data-f="taupunkt">Taupunkt</button>
    </div>
    <select id="klassen" class="verborgen" title="Anzahl der Balken">
      <option value="10">10 Klassen</option><option value="20" selected>20 Klassen</option><option value="40">40 Klassen</option>
    </select>
  </div>

  <div id="diagramme">
    <div class="chartkarte verborgen" id="wP1"><div class="charttitel">Temperatur &amp; Taupunkt <span>in °C</span></div><div class="klegende" id="kLeg1"></div><canvas id="cP1" data-erkl="temp"></canvas></div>
    <div class="chartkarte verborgen" id="wP2"><div class="charttitel">Absolute Feuchte <span>in g/m³</span></div><div class="klegende" id="kLeg2"></div><canvas id="cP2" data-erkl="absfeuchte"></canvas></div>
    <div class="chartkarte verborgen" id="wP3"><div class="charttitel">Relative Feuchte <span>in %</span></div><div class="klegende" id="kLeg3"></div><canvas id="cP3" data-erkl="feuchte"></canvas></div>
    <div class="chartkarte" id="wT"><div class="charttitel">Temperatur <span>in °C</span></div><canvas id="cT" data-erkl="temp"></canvas></div>
    <div class="chartkarte" id="wF"><div class="charttitel">Luftfeuchte <span>in %</span></div><canvas id="cF" data-erkl="feuchte"></canvas></div>
    <div class="chartkarte" id="wA"><div class="charttitel">Absolute Feuchte <span>in g/m³</span></div><canvas id="cA" data-erkl="absfeuchte"></canvas></div>
    <div class="chartkarte" id="wD"><div class="charttitel">Taupunkt <span>in °C</span></div><canvas id="cD" data-erkl="taupunkt"></canvas></div>
  </div>

  <div id="tabelleBox" class="verborgen">
    <div class="steuer">
      <div class="segment" id="segCsv">
        <button data-c="alles" class="aktiv">Alles</button>
        <button data-c="zeitraum">Zeitraum</button>
      </div>
      <span id="csvZeitraum" class="verborgen" style="display:inline-flex;gap:8px;align-items:center;flex-wrap:wrap">
        <input type="datetime-local" id="csvVon"><span class="grau">bis</span><input type="datetime-local" id="csvBis">
      </span>
      <button class="sekundaer" id="csv" style="margin-left:auto">CSV exportieren</button>
    </div>
    <table><thead><tr><th>Zeit</th><th>Temperatur</th><th>Feuchte</th><th>Abs. Feuchte</th><th>Taupunkt</th></tr></thead><tbody id="tbody"></tbody></table>
    <div class="grau" id="seitenInfo" style="margin-top:10px"></div>
  </div>
  <div class="grau" id="hinweis"></div>
</section>

<!-- ===================== ERWEITERTE STATISTIKEN ===================== -->
<section class="seite verborgen" id="seite-statistik">
  <header class="kopf">
    <div class="zurueck">
      <h1>Statistik</h1>
    </div>
    <img class="numo numoKlein" src="/numo_question.png" alt="" aria-hidden="true">
  </header>

  <div class="steuer">
    <div class="segment" id="segErw">
      <button data-e="1h">1 Std</button>
      <button data-e="3h">3 Std</button>
      <button data-e="6h">6 Std</button>
      <button data-e="24h">24 Std</button>
      <button data-e="tag" class="aktiv">Tag</button>
      <button data-e="tagzeit">Tagsüber</button>
      <button data-e="nacht">Nacht</button>
      <button data-e="3d">3 Tage</button>
      <button data-e="7d">7 Tage</button>
      <button data-e="30d">30 Tage</button>
      <button data-e="100d">100 Tage</button>
      <button data-e="1j">1 Jahr</button>
      <button data-e="alles">Alles</button>
      <button data-e="custom">Eigener Zeitraum</button>
    </div>
    <span class="grau" id="erwN"></span>
  </div>
  <div class="steuer" id="erwTag">
    <div class="segment" id="segErwTag">
      <button data-t="heute" class="aktiv">Heute</button>
      <button data-t="gestern">Gestern</button>
      <button data-t="vorgestern">Vorgestern</button>
      <button data-t="datum">Datum</button>
    </div>
    <input type="date" id="erwDatum" class="verborgen">
  </div>
  <div class="steuer verborgen" id="erwEigen">
    <input type="datetime-local" id="erwVon"><span class="grau">bis</span><input type="datetime-local" id="erwBis">
    <button class="sekundaer" id="erwAnwenden">Anwenden</button>
  </div>
  <div class="steuer">
    <div class="segment" id="segSFeld">
      <button data-sf="alle" class="aktiv">Alle</button>
      <button data-sf="temp">Temperatur</button>
      <button data-sf="feuchte">Feuchte</button>
      <button data-sf="abs">Abs. Feuchte</button>
      <button data-sf="taupunkt">Taupunkt</button>
    </div>
  </div>

  <div class="abschnitt">Statistik</div>
  <div class="stats" id="erwBasis"></div>

  <div class="abschnitt">Erweiterte Statistiken</div>
  <div class="stats">
    <div class="karte stat" id="erwKarte">
      <div class="stat-kopf"><h3>Zusätzliche Kennzahlen</h3><span class="sub">Median, Standardabweichung, Spanne</span></div>
      <div class="ztab" id="erwTab"></div>
    </div>
  </div>

  <div class="abschnitt">Minimum, Maximum und Durchschnitt je Tag</div>
  <div class="chartkarte" id="wST"><div class="charttitel">Temperatur je Tag <span>Min–Max-Balken · Ø als Punkt</span></div><canvas id="cST" data-erkl="tagwerte"></canvas></div>
  <div class="chartkarte" id="wSF"><div class="charttitel">Luftfeuchte je Tag <span>Min–Max-Balken · Ø als Punkt</span></div><canvas id="cSF" data-erkl="tagwerte"></canvas></div>
  <div class="chartkarte" id="wSA"><div class="charttitel">Absolute Feuchte je Tag <span>Min–Max-Balken · Ø als Punkt</span></div><canvas id="cSA" data-erkl="tagwerte"></canvas></div>
  <div class="chartkarte" id="wSD"><div class="charttitel">Taupunkt je Tag <span>Min–Max-Balken · Ø als Punkt</span></div><canvas id="cSD" data-erkl="tagwerte"></canvas></div>

  <div class="abschnitt">Messlücken</div>
  <div class="chartkarte" id="wSL"><div class="charttitel">Messdichte <span>rot = Zeit ohne Messung</span></div><canvas id="cSL" data-erkl="messluecken"></canvas></div>
  <div class="grau" id="statHinweis"></div>

  <div class="abschnitt">Mehr Ansichten</div>
  <div class="knopfzeile" id="ansichten">
    <button class="sekundaer" data-ans="verteilung" data-b="7d">Histogramm öffnen</button>
    <button class="sekundaer" data-ans="tage" data-b="30d">Tage öffnen</button>
    <button class="sekundaer" data-ans="verlauf" data-b="alles">Verlauf „Alles“ öffnen</button>
    <button class="sekundaer" data-ans="tabelle" data-b="30d">Tabelle öffnen</button>
  </div>
</section>

<!-- ===================== LÜFTUNGSASSISTENT ===================== -->
<section class="seite verborgen" id="seite-lueften">
  <header class="kopf">
    <div class="zurueck">
      <h1>Lüften</h1>
    </div>
    <img class="numo numoKlein" src="/numo_hello.png" alt="" aria-hidden="true">
  </header>

  <div class="lueftBanner verborgen" id="lueftStBanner">
    <div class="lbTitel" id="lueftStTitel">–</div>
    <div class="lbDetail" id="lueftStDetail"></div>
  </div>

  <div class="abschnitt">Übersicht</div>
  <div class="stats" id="lueftStats"></div>

  <div class="abschnitt">Letzte Lüftungen</div>
  <div class="stats" id="lueftListe"></div>
  <div class="grau" id="lueftHinweis"></div>
</section>

<!-- ===================== HILFE ===================== -->
<section class="seite verborgen" id="seite-hilfe">
  <header class="kopf">
    <div class="zurueck">
      <h1>Wie funktionieren diese Messwerte</h1>
    </div>
    <img class="numo numoKlein" src="/numo_question.png" alt="" aria-hidden="true">
  </header>

  <div class="hilfeIntroMitNumo">
    <p class="hilfeIntro">Der AHT20-Sensor misst Temperatur und relative Luftfeuchte direkt am Raspberry Pi.
      Alles Weitere – absolute Feuchte, Warnungen zum Lüften, Tageswerte und Messlücken – wird daraus
      berechnet. Klick auf einen Graphen im Verlauf oder in den Statistiken springt direkt zum passenden Abschnitt.</p>
    <img class="hilfeNumo" src="/numo_question.png" alt="" aria-hidden="true">
  </div>

  <div class="hilfeAbschnitt" id="hilfe-temp">
    <h2>Temperatur</h2>
    <div class="hilfeKarte">
      <h4>Wie setzt sich der Wert zusammen</h4>
      <p>Die Lufttemperatur in Grad Celsius, direkt vom AHT20-Sensor. In den Einstellungen lässt sich eine
        Korrektur addieren (z. B. -1,5, wenn der Pi den Sensor aufheizt); sie wirkt erst auf neue Messungen.</p>
      <h4>Messung</h4>
      <p>Der AHT20 sitzt am I²C-Bus des Raspberry Pi (Adresse 0x38) und liefert alle Sekunden gemäß
        eingestelltem Intervall (Standard: 60 Sekunden) einen Wert. Gespeichert werden Zeitstempel,
        Temperatur und Luftfeuchte.</p>
      <h4>Auswirkung</h4>
      <p>Wärmere Luft kann deutlich mehr Wasserdampf aufnehmen als kalte – deshalb steigt bei gleichem
        Wassergehalt die relative Feuchte, wenn es kalt wird. Die Temperatur fließt deshalb auch in die
        absolute Feuchte ein.</p>
    </div>
  </div>

  <div class="hilfeAbschnitt" id="hilfe-feuchte">
    <h2>Relative Luftfeuchtigkeit</h2>
    <div class="hilfeKarte">
      <h4>Wie setzt sich der Wert zusammen</h4>
      <p>Relative Luftfeuchte in Prozent ist das Verhältnis von tatsächlich enthaltenem Wasserdampf zur
        maximal möglichen Menge bei derselben Temperatur. 60 % heißt: Bei dieser Temperatur sind 60 % der
        aufnehmbaren Feuchte erreicht.</p>
      <h4>Messung</h4>
      <p>Direkt vom AHT20-Sensor (Temperatur und Feuchte aus einem Chip), alle Sekunden gemäß eingestelltem
        Intervall.</p>
      <h4>Auswirkung</h4>
      <p>Ab etwa 60 % wirkt die Raumluft feucht, unter 40 % ist sie trocken. Weil der Wert von der Temperatur
        abhängt, zeigt er allein nicht, wie viel Wasser tatsächlich in der Luft ist – dafür gibt es die
        absolute Feuchte.</p>
    </div>
  </div>

  <div class="hilfeAbschnitt" id="hilfe-abs">
    <h2>Absolute Luftfeuchtigkeit</h2>
    <div class="hilfeKarte">
      <h4>Wie setzt sich der Wert zusammen</h4>
      <p>Die absolute Feuchte gibt an, wie viele Gramm Wasserdampf in einem Kubikmeter Luft stecken (g/m³).
        Sie wird aus Temperatur und relativer Feuchte berechnet – der Sensor misst sie nicht selbst.</p>
      <div class="formel">Absolute Feuchte = (216,7 × (relative Feuchte / 100) × 6,112 × e^(17,62 × Temperatur / (243,12 + Temperatur))) / (Temperatur + 273,15)</div>
      <h4>Messung</h4>
      <p>Grundlage sind die Messwerte Temperatur und relative Feuchte des AHT20; die Umrechnung erfolgt für
        jeden Messwert einzeln – auch in Statistiken, Histogrammen und Tageswerten.</p>
      <h4>Auswirkung</h4>
      <p>Beim Lüften im Winter kommt kalte, fast wasserdarme Außenluft herein, die absolute Feuchte im Raum
        sinkt. Steigt sie, wurde Feuchte freigesetzt (Kochen, Duschen, Atmen, Wäsche) oder es kam feuchte
        Luft dazu. Deshalb ist sie beim Lüften aussagekräftiger als die relative Feuchte.</p>
    </div>
  </div>

  <div class="hilfeAbschnitt" id="hilfe-lueften">
    <h2>Warnungen zum Lüften</h2>
    <div class="hilfeKarte">
      <h4>Wie setzt sich die Warnung zusammen</h4>
      <p>Die Startseite zeigt unter den aktuellen Messwerten einen Hinweis: „Jetzt lüften“, sobald die
        relative Luftfeuchte die eingestellte Schwelle erreicht (Standard: 65 %), und „Nicht lüften nötig“,
        bis der Zielwert unterschritten ist (Standard: 50 %). Dazwischen steht „Lüften optional“.
        Beide Werte lassen sich in den Einstellungen ändern; der Zielwert muss unter der Schwelle liegen.</p>
      <h4>Warum zwei Werte</h4>
      <p>Schwelle und Zielwert bilden eine Hysteresis: Die Warnung schaltet erst wieder aus, wenn es wirklich
        trocken genug ist. Dadurch pendelt die Anzeige nicht ständig zwischen Ein und Aus.</p>
      <h4>Worauf es ankommt</h4>
      <p>Gelüftet wird gegen die Feuchte in der Raumluft. Weil die relative Feuchte mit der Temperatur
        steigt und fällt, zeigt die absolute Feuchte (g/m³) zuverlässiger, ob tatsächlich Wasser in der Luft
        ist – im Winter kühlt Außenluft im Raum schnell ab und die relative Feuchte klettert, ohne dass mehr
        Wasserdampf dazugekommen ist.</p>
      <h4>Lüftungsassistent</h4>
      <p>Zusätzlich erkennt der Lüftungsassistent Lüftungen automatisch: fällt die absolute Feuchte
        innerhalb weniger Minuten deutlich (Standard: 0,8 g/m³), gilt das Fenster als offen. Die Startseite
        meldet dann, sobald die Feuchte nicht mehr nennenswert sinkt und sich eingestellt hat (Standard:
        5 Minuten ohne weiteren Abfall): „Fenster jetzt schließen“. Die Seite „Lüften“ zeigt die Auswertung
        der letzten Lüftungen mit Dauer, Feuchteabfall, Temperaturverlust und Einschätzung. Schwellen und
        Zeitfenster lassen sich unter „Einstellungen → Lüftungsassistent“ anpassen.</p>
    </div>
  </div>

  <div class="hilfeAbschnitt" id="hilfe-luecken">
    <h2>Messlücken</h2>
    <div class="hilfeKarte">
      <h4>Wie setzt sich die Lücke zusammen</h4>
      <p>Gemessen wird im eingestellten Intervall. Eine Messung deckt genau ein Intervall ab: Ist der Abstand
        zwischen zwei Messungen größer als Intervall + 2 Minuten, endet die Messung nach einem Intervall und
        die Lücke läuft bis zur nächsten Messung. Solche Zeiten erscheinen im Verlauf als Unterbrechung der
        Linie und in der Messdichte rot.</p>
      <h4>Entstehung</h4>
      <p>Lücken entstehen bei Stromausfall, Neustart des Dienstes, Sensorausfall oder einer bewusst
        pausierten Messung.</p>
      <h4>Auswirkung</h4>
      <p>In Lücken fehlen Werte: Statistiken und Durchschnitte verwenden nur vorhandene Messungen, die
        Linien im Verlauf sind unterbrochen. Über der Messdichte stehen Anteil ohne Messung und die größte
        Lücke; ein Zeiger auf ein rotes Feld zeigt Dauer und Zeitraum an.</p>
    </div>
  </div>

  <div class="hilfeAbschnitt" id="hilfe-diagramme">
    <h2>Tageswerte, Histogramm und Tabelle</h2>
    <div class="hilfeKarte">
      <h4>Je Tag</h4>
      <p>Für jeden Tag werden alle Messungen zwischen 00:00 und 24:00 Uhr (Ortszeit) ausgewertet: Der Balken
        reicht vom niedrigsten zum höchsten Wert, der Strich zeigt den Durchschnitt. Tage ohne Messungen
        bleiben leer.</p>
      <h4>Histogramm</h4>
      <p>Der Wertebereich wird in 10, 20 oder 40 Klassen unterteilt; die Balkenhöhe zählt, wie viele
        Messungen in eine Klasse fallen. Ein hoher Balken zeigt den üblichen Zustand im Raum.</p>
      <h4>Tabelle und Export</h4>
      <p>Die Tabelle zeigt jede Messung untereinander (Zeit, Temperatur, Feuchte, absolute Feuchte) und lädt
        beim Scrollen nach. Der CSV-Export oben liefert entweder alle Messwerte oder einen gewählten
        Zeitraum; in den Einstellungen zusätzlich die komplette Datenbank als SQLite-Datei.</p>
    </div>
  </div>
</section>

<!-- ===================== MEHR OPTIONEN: DRAUSSEN VS. DRINNEN ===================== -->
<section class="seite verborgen" id="seite-wetter">
  <header class="kopf">
    <div class="zurueck">
      <h1>Lüften: draußen vs. drinnen</h1>
    </div>
    <img class="numo numoKlein" src="/numo_hello.png" alt="" aria-hidden="true">
  </header>

  <div class="steuer">
    <span class="grau">Stand</span>
    <span class="grau" id="wStand">–</span>
    <button class="sekundaer" id="wAktualisieren" style="margin-left:auto">Aktualisieren</button>
  </div>

  <div class="vergleich">
    <div class="karte vkarte">
      <div class="label">Drinnen (gemessen)</div>
      <h3 id="wInnenTitel">Raumklima</h3>
      <div class="grau" id="wInnenStand">–</div>
      <div class="ktab" style="margin-top:10px">
        <div class="n">Temperatur</div><div class="v t" id="wIT">–</div>
        <div class="n">Relative Feuchte</div><div class="v f" id="wIF">–</div>
        <div class="n">Absolute Feuchte</div><div class="v a" id="wIA">–</div>
      </div>
    </div>
    <div class="karte vkarte">
      <div class="label">Draußen (Wettervorhersage)</div>
      <h3 id="wAussenTitel">–</h3>
      <div class="grau" id="wAussenStand">–</div>
      <div class="ktab" style="margin-top:10px">
        <div class="n">Temperatur</div><div class="v t" id="wAT">–</div>
        <div class="n">Relative Feuchte</div><div class="v f" id="wAF">–</div>
        <div class="n">Absolute Feuchte</div><div class="v a" id="wAA">–</div>
      </div>
    </div>
  </div>

  <div class="karte urteil" id="wUrteilBox">
    <div class="label">Vergleich</div>
    <div id="wUrteil">–</div>
  </div>

  <div class="abschnitt">Die nächsten Stunden draußen</div>
  <div id="wStundenBox" class="karte" style="padding:6px 0">
    <table class="wTabelle" style="border:0;box-shadow:none">
      <thead><tr><th>Zeit</th><th>Temperatur</th><th>Abs. Feuchte</th><th>Effekt</th></tr></thead>
      <tbody id="wStunden"></tbody>
    </table>
  </div>
  <div class="grau" id="wStundenFuß" style="margin-top:8px"></div>

  <div class="abschnitt">Ort ändern</div>
  <div class="karte form">
    <div class="reihe">
      <input id="wOrt" type="text" placeholder="Ort suchen (z. B. Flensburg)" style="flex:1;min-width:180px">
      <button class="sekundaer" id="wSuchen">Suchen</button>
    </div>
    <div id="wTreffer" class="ortTreffer"></div>
    <div class="reihe" style="margin-top:12px">
      <span class="grau">oder Breite/Länge manuell:</span>
      <input id="wLat" type="number" step="0.0001" min="-90" max="90" placeholder="Breite">
      <input id="wLon" type="number" step="0.0001" min="-180" max="180" placeholder="Länge">
      <button class="sekundaer" id="wSpeichern">Übernehmen</button>
    </div>
    <div class="grau" id="wOrtMeldung" style="margin-top:8px"></div>
  </div>

  <div class="abschnitt">Worauf sich der Vergleich stützt</div>
  <div class="karte" style="font-size:14.5px;line-height:1.65">
    <p style="margin:0 0 10px">
      Draußen-Werte stammen von <strong>Open-Meteo</strong> (open-meteo.com), einem quelloffenen Wetterdienst.
      Für den gewählten Punkt werden die aktuelle Temperatur und die relative Luftfeuchte abgefragt;
      die absolute Feuchte wird daraus mit derselben Formel berechnet wie für die Messwerte im Raum.
    </p>
    <p style="margin:0 0 10px" class="grau">
      Genauigkeit: Es handelt sich um Modellvorhersagen, nicht um Messungen an deinem Haus. Je nach Wetterlage
      weichen die Werte um etwa 1–2 K bei der Temperatur und um mehrere Prozentpunkte bei der Luftfeuchte ab;
      mikroklimatische Unterschiede (Stadt, Tal, Küste, Bodenfeuchte) sind nicht enthalten. Die Vorhersage für
      die nächsten Stunden ist in der Regel belastbarer als die für mehrere Tage.
    </p>
    <p style="margin:0" class="grau">
      Quelle und Modellwahl: Open-Meteo (open-meteo.com), u. a. auf Basis von ICON/DWD und anderen Modellen.
      Es werden keine Wetterdaten auf dem Raspberry Pi gespeichert; die Abfrage läuft im Browser.
    </p>
  </div>
</section>

<!-- ===================== BENACHRICHTIGUNGEN (ntfy) ===================== -->
<section class="seite verborgen" id="seite-ntfy">
  <header class="kopf">
    <div class="zurueck">
      <h1>Benachrichtigungen</h1>
    </div>
    <img class="numo numoKlein" src="/numo_question.png" alt="" aria-hidden="true">
    <a class="ibtn" href="#einstellungen" title="Einstellungen">
      <svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h0a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51h0a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v0a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg><span>Einstellungen</span>
    </a>
  </header>

  <div class="grau" style="margin-bottom:12px">
    Nachrichten gehen über <a href="https://ntfy.sh" target="_blank" rel="noopener">ntfy.sh</a> an dein Handy.
    Installiere die ntfy-App (iOS/Android) oder öffne eine Web-Seite mit deinem Topic.
    Jede Regel prüft die Messwerte in ihrem eigenen Intervall und meldet sich nur, wenn sich der
    Zustand ändert – nicht bei jeder Prüfung.
  </div>

  <div class="reihe">
    <button class="primaer" id="ntfyNeu">+ Neue Regel</button>
    <button class="sekundaer" id="ntfyAlle" style="margin-left:auto">Alle Regeln prüfen</button>
  </div>

  <div id="ntfyRegeln" style="margin-top:12px"></div>
  <div class="grau" id="ntfyMeldung" style="margin-top:10px"></div>

  <div class="abschnitt">So funktioniert es</div>
  <div class="karte" style="font-size:14.5px;line-height:1.65">
    <p style="margin:0 0 10px">
      <strong>1.</strong> Öffne die ntfy-App oder <a href="https://ntfy.sh" target="_blank" rel="noopener">ntfy.sh</a>
      und lege ein Topic an – z.&nbsp;B. <span class="mono">klima-wohnzimmer</span>. Ein Topic ist einfach ein
      Name; jeder, der es kennt, kann die Nachrichten lesen. Wähle also etwas Unrätbares.
    </p>
    <p style="margin:0 0 10px">
      <strong>2.</strong> Trage den Topic-Namen in eine Regel ein und lege fest, wann eine Nachricht raus soll.
      Mit „Bearbeiten" kannst du eine Regel später ändern, mit dem Papierkorb löschen.
      „Test senden" prüft, ob dein Handy die Nachrichten erreichen.
    </p>
    <p style="margin:0" class="grau">
      Gesendet wird erst, wenn die Bedingung erstmals zutrifft (Zustandswechsel). Bei Änderungs-Regeln
      („steigt um …") wird gegen den letzten Prüfwert gerechnet.
    </p>
  </div>
</section>

<div class="modal" id="ntfyModal" hidden>
  <div class="modalBox" role="dialog" aria-modal="true" aria-labelledby="ntfyWizTitel">
    <h3 id="ntfyWizTitel">Neue Regel</h3>
    <div class="punkte" id="ntfyPunkte"></div>

    <!-- Schritt 1: Name -->
    <div class="wizardSchritt" data-schritt="1">
      <div class="wizardFeld">
        <label for="wizName">Name der Regel</label>
        <input id="wizName" type="text" maxlength="60" placeholder="z. B. Wohnzimmer">
      </div>
      <div class="hinweis">Der Name taucht in der Liste auf und steht als Titel auf der Nachricht.</div>
    </div>

    <!-- Schritt 2: Topic -->
    <div class="wizardSchritt" data-schritt="2" hidden>
      <div class="hinweis" style="margin-bottom:12px">
        Öffne <a href="https://ntfy.sh" target="_blank" rel="noopener">ntfy.sh</a> (oder die ntfy-App auf dem
        Handy) und lege dort ein Topic an – ein Name deiner Wahl, z.&nbsp;B.
        <span class="mono">klima-a1b2c3</span>. Jeder, der den Namen kennt, kann die Nachrichten lesen.
        Trage diesen Namen hier ein.
      </div>
      <div class="wizardFeld">
        <label for="wizTopic">ntfy-Topic</label>
        <input id="wizTopic" type="text" maxlength="100" placeholder="z. B. klima-a1b2c3">
      </div>
      <button class="sekundaer" id="wizTest" type="button">Testnachricht senden</button>
      <span class="grau" id="wizTestMeldung" style="margin-left:8px;font-size:13px"></span>
    </div>

    <!-- Schritt 3: Wiederauslösen -->
    <div class="wizardSchritt" data-schritt="3" hidden>
      <label class="wahl aktiv" for="wizWechsel">
        <input id="wizWechsel" type="checkbox" checked>
        <span>Erst wieder senden, wenn die Bedingung zwischendurch mindestens einmal
          <strong>nicht</strong> erfüllt war.</span>
      </label>
      <div class="hinweis">
        Ohne Häkchen bekommt du bei dauerhaft erfüllter Bedingung bei jeder Prüfung eine Nachricht.
        Mit Häkchen nur beim Überschreiten der Schwelle – in der Regel genau das, was man will.
      </div>
    </div>

    <!-- Schritt 4: Bedingung -->
    <div class="wizardSchritt" data-schritt="4" hidden>
      <div class="wizardFeld">
        <label>Wann soll eine Nachricht rausgehen?</label>
        <div id="wizTypen"></div>
      </div>
      <div class="wizardFeld" id="wizWertFeld">
        <label for="wizWert" id="wizWertLabel">Schwellenwert</label>
        <div class="reihe">
          <input id="wizWert" type="text" inputmode="decimal" placeholder="Wert">
          <span class="grau" id="wizEinheit"></span>
        </div>
      </div>
      <div class="wizardFeld" id="wizLueftenSchwelle" hidden>
        <label for="wizLSchwelle">Schwelle (optional – leer lassen, um die Einstellungen zu verwenden)</label>
        <div class="reihe">
          <input id="wizLSchwelle" type="text" inputmode="decimal" placeholder="">
          <span class="grau">% relative Feuchte</span>
        </div>
      </div>
      <div class="hinweis" id="wizTypHinweis"></div>
    </div>

    <!-- Schritt 5: Intervall -->
    <div class="wizardSchritt" data-schritt="5" hidden>
      <div class="wizardFeld">
        <label for="wizIntWert">Alle wie oft soll geprüft werden?</label>
        <div class="reihe">
          <input id="wizIntWert" type="text" inputmode="numeric" value="5" style="width:110px">
          <select id="wizIntEinheit" style="width:auto">
            <option value="1">Sekunden</option>
            <option value="60" selected>Minuten</option>
            <option value="3600">Stunden</option>
            <option value="86400">Tage</option>
          </select>
        </div>
      </div>
      <div class="hinweis">
        Ab 15 Sekunden möglich. Kürzere Intervalle bedeuten schnellere Reaktion, aber mehr Last –
        die Messung selbst läuft alle 60 Sekunden.
      </div>
    </div>

    <!-- Schritt 6: Text + fertig -->
    <div class="wizardSchritt" data-schritt="6" hidden>
      <div class="hinweis" style="margin-bottom:12px">Vorschau der Nachricht – du kannst sie anpassen oder
        leer lassen, dann steht dort automatisch, was gerade zutrifft.</div>
      <div class="wizardFeld">
        <label for="wizText">Text der Nachricht (optional)</label>
        <textarea id="wizText" maxlength="400" placeholder="z. B. Fenster auf, es ist Zeit zu lüften!"></textarea>
      </div>
      <div class="karte" style="background:var(--bg);border-style:dashed">
        <div class="grau" style="font-size:12px">Vorschau</div>
        <div id="wizVorschau" style="font-size:14.5px;margin-top:4px"></div>
      </div>
    </div>

    <div class="wizardFehler" id="wizFehler"></div>
    <div class="wizardFuss">
      <button class="sekundaer" id="wizZurueck" type="button">Zurück</button>
      <button class="sekundaer" id="wizAbbrechen" type="button">Abbrechen</button>
      <button class="primaer" id="wizWeiter" type="button">Weiter</button>
    </div>
  </div>
</div>

<!-- Details zu einer erkannten Lüftung -->
<div class="modal" id="lueftModal" hidden>
  <div class="modalBox" role="dialog" aria-modal="true" aria-labelledby="lueftDetailTitel">
    <h3 id="lueftDetailTitel">Lüftung – Details</h3>
    <div class="lueftDetailKopf grau" id="lueftDetailKopf"></div>
    <div class="ktab" id="lueftDetailWerte"></div>
    <div class="lueftDetailGrund" id="lueftDetailGrund"></div>
    <div class="wizardFuss">
      <button class="sekundaer" id="lueftDetailSchliessen" type="button">Schließen</button>
    </div>
  </div>
</div>

<!-- ===================== LCD AM ARDUINO ===================== -->
<section class="seite verborgen" id="seite-lcd">
  <header class="kopf">
    <div class="zurueck">
      <h1>LCD am Arduino</h1>
    </div>
    <img class="numo numoKlein" src="/numo_hello.png" alt="" aria-hidden="true">
    <a class="ibtn" href="#einstellungen" title="Einstellungen">
      <svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h0a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51h0a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v0a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg><span>Einstellungen</span>
    </a>
  </header>

  <div class="grau" style="margin-bottom:12px">
    Drei Seiten à zwei Zeilen, je höchstens 16 Zeichen. Variablen in
    <span class="mono">{klammern}</span> werden durch die aktuellen Werte ersetzt
    (z. B. <span class="mono">T {temp} {pfeil}</span>). Klick auf eine Variable
    fügt sie an der Cursor-Position ein. Speichern schickt alles sofort ans Display.
  </div>
  <div class="grau" id="lcdStatus" style="margin-bottom:14px">LCD-Server: wird geprüft …</div>

  <div class="lcdTitel">Vorschau</div>
  <div id="lcdPreviews" class="lcdPreviews"></div>

  <div class="lcdTitel">Variablen (klicken zum Einfügen)</div>
  <div class="lcdPalette" id="lcdPalette"></div>

  <div class="lcdTitel">Seiten</div>
  <div id="lcdSeitenBox"></div>

  <div class="lcdTitel">Steuerung</div>
  <div class="karte form">
    <div class="reihe">
      <span class="grau">Seitenwechsel</span>
      <label class="schalter"><input type="radio" name="lcdWechsel" value="button"> Taster</label>
      <label class="schalter"><input type="radio" name="lcdWechsel" value="auto"> automatisch alle</label>
      <input id="lcdIv" type="number" min="1" max="60" step="1">
      <span class="grau">Minuten</span>
    </div>
    <div class="reihe" style="margin-top:10px">
      <span class="grau">Backlight</span>
      <button class="sekundaer" id="lcdBacklight">Backlight: an</button>
      <span class="grau">Schalter, kein Dimmen (4-Kabel-Backpack)</span>
    </div>
    <div class="reihe" style="margin-top:10px">
      <span class="grau">Schlafzeit</span>
      <input id="lcdSchlafAn" type="time" value="22:00">
      <span class="grau">bis</span>
      <input id="lcdSchlafAus" type="time" value="07:00">
      <label class="schalter"><input type="checkbox" id="lcdSchlafAusAn"> aus</label>
    </div>
    <div class="reihe" style="margin-top:10px">
      <span class="grau">In der Schlafzeit</span>
      <label class="schalter"><input type="radio" name="lcdSchlafLicht" value="aus">
        Backlight aus (Taster weckt 15 s)</label>
      <label class="schalter"><input type="radio" name="lcdSchlafLicht" value="an">
        Backlight bleibt an</label>
      <span class="grau">Bei aus zeigt das LCD „:-) Schlafen“ mit Uhrzeit</span>
    </div>
    <div class="reihe" style="margin-top:10px">
      <span class="grau">Sync-Intervall (Pi → Arduino)</span>
      <input id="lcdSyncIv" type="number" min="30" max="3600" step="30">
      <span class="grau">Sekunden</span>
    </div>
    <div class="reihe" style="margin-top:10px">
      <span class="grau">Uhrzeit-Sync ans Arduino</span>
      <input id="lcdZeitSync" type="number" min="0" max="86400" step="60">
      <span class="grau">Sekunden (0 = nur einmal setzen)</span>
    </div>
    <div style="margin-top:16px;display:flex;gap:10px;flex-wrap:wrap">
      <button class="primaer" id="lcdSpeichern">Speichern &amp; ans LCD senden</button>
      <button class="sekundaer" id="lcdSenden">Jetzt neu senden</button>
    </div>
    <div class="grau" id="lcdMeldung" style="margin-top:10px"></div>
  </div>
</section>

<!-- ===================== EINSTELLUNGEN ===================== -->
<section class="seite verborgen" id="seite-einstellungen">
  <header class="kopf">
    <div class="zurueck">
      <h1>Einstellungen</h1>
    </div>
    <img class="numo numoKlein" src="/numo_question.png" alt="" aria-hidden="true">
  </header>
  <div class="karte form">
    <h3>Messintervall</h3>
    <div class="reihe">
      <input id="intWert" type="number" min="1" step="1">
      <select id="intEinheit">
        <option value="1">Sekunden</option><option value="60">Minuten</option><option value="3600">Stunden</option>
      </select>
    </div>
    <div class="grau" style="margin-top:6px">Kürzestes Intervall: 2 Sekunden. Gilt sofort nach dem Speichern.</div>

    <h3>Temperatur-Korrektur</h3>
    <div class="reihe"><input id="offset" type="number" step="0.1"><span class="grau">°C (z. B. -1,5, wenn der Pi den Sensor aufheizt)</span></div>
    <div class="grau" style="margin-top:6px">Wirkt nur auf neue Messwerte.</div>

    <h3>Tagsüber und Nacht</h3>
    <div class="reihe">
      <span class="grau">Tagsüber ab</span><select id="tagStart"></select>
      <span class="grau">Nacht ab</span><select id="nachtStart"></select>
    </div>
    <div class="grau" style="margin-top:6px">Bestimmt die Statistik "Tagsüber" und "Nacht" auf der Statistikseite.</div>

    <h3>Uhrzeit &amp; Zeitzone</h3>
    <div class="reihe">
      <span class="grau">Zeitzone</span>
      <select id="zeitzone"></select>
    </div>
    <div class="grau" style="margin-top:6px">Gilt für die Anzeige von Uhrzeit und Datum (Web, LCD, CSV). Die Uhr wird beim Start und alle 6 Stunden über einen Zeitserver (NTP) abgeglichen; die Systemuhr bleibt unverändert.</div>
    <div class="reihe" style="margin-top:8px">
      <button class="sekundaer" id="zeitSync">Jetzt mit Zeitserver abgleichen</button>
      <span class="grau" id="zeitStatus">wird geprüft …</span>
    </div>

    <h3>Lüften</h3>
    <div class="reihe">
      <span class="grau">Lüften ab</span><input id="luefSchwelle" type="number" min="10" max="95" step="1"><span class="grau">% Luftfeuchte</span>
      <span class="grau">Zielwert</span><input id="luefZiel" type="number" min="10" max="95" step="1"><span class="grau">%</span>
    </div>
    <div class="grau" style="margin-top:6px">Die Startseite empfiehlt "Jetzt lüften", sobald die Luftfeuchte die Schwelle erreicht, und "Nicht lüften nötig", bis der Zielwert unterschritten ist.</div>

    <h3>Lüftungsassistent</h3>
    <div class="reihe">
      <span class="grau">Lüftung erkennen bei einem Abfall der absoluten Feuchte von mindestens</span>
      <input id="lueftAbfall" type="number" min="0.2" max="10" step="0.1"><span class="grau">g/m³</span>
    </div>
    <div class="reihe">
      <span class="grau">und einem Abfall der Temperatur von mindestens</span>
      <input id="lueftTemp" type="number" min="0" max="15" step="0.1"><span class="grau">°C (0 = Temperatur nicht prüfen)</span>
    </div>
    <div class="reihe">
      <span class="grau">Fenster kann zu, wenn die Feuchte</span>
      <input id="lueftStabil" type="number" min="1" max="60" step="1"><span class="grau">Minuten nicht mehr nennenswert sinkt</span>
    </div>
    <div class="reihe">
      <span class="grau">Bewertung: zu kurz unter</span>
      <input id="lueftMinDauer" type="number" min="1" max="240" step="1"><span class="grau">Minuten, zu lang über</span>
      <input id="lueftMaxDauer" type="number" min="5" max="480" step="1"><span class="grau">Minuten</span>
    </div>
    <div class="grau" style="margin-top:6px">Der Assistent erkennt Lüftungen automatisch am deutlichen Abfall der absoluten Feuchte (g/m³) und der Temperatur (°C) und zeigt auf der Startseite an, wann das Fenster geschlossen werden kann.</div>
    <div class="reihe" style="margin-top:10px">
      <button class="sekundaer" id="lueftScan">Alle Messwerte nachträglich scannen</button>
      <span class="grau" id="lueftScanStatus"></span>
    </div>
    <div class="grau" style="margin-top:6px">Rechnet alle gespeicherten Messwerte mit den aktuellen Schwellen neu durch und zeigt, wie viele Lüftungen gefunden werden. Die Liste unter „Lüften“ wird dabei ebenfalls neu berechnet.</div>

    <div style="margin-top:24px"><button class="primaer" id="speichern">Speichern</button></div>
    <div class="grau" id="meldung" style="margin-top:10px"></div>
  </div>

  <div class="karte form" style="margin-top:14px">
    <h3>Benachrichtigungen (ntfy)</h3>
    <div class="grau" style="margin-bottom:14px">
      Nachrichten gehen an dein Handy, sobald eine Regel zutrifft – über
      <a href="https://ntfy.sh" target="_blank" rel="noopener">ntfy.sh</a>.
      <span id="ntfyKurz"></span>
    </div>
    <div class="reihe">
      <a class="primaer" href="#ntfy" style="text-decoration:none;display:inline-block">Benachrichtigungen öffnen</a>
    </div>
  </div>

  <div class="karte form" style="margin-top:14px">
    <h3>API-Schlüssel (.env)</h3>
    <div class="grau" style="margin-bottom:14px">
      Die Datei <span class="mono">.env</span> wird beim ersten Start automatisch angelegt
      und enthält die Umgebungsvariablen (Port, Doku-Adresse, Schlüssel).
      Für Open-Meteo und ntfy.sh mit öffentlichem Thema ist kein Schlüssel nötig.
      Ein ntfy-Access-Token wird nur für geschützte Themen gebraucht.
    </div>
    <div class="reihe">
      <span class="grau">ntfy-Token</span>
      <input id="envNtfyToken" type="password" autocomplete="off" placeholder="leer = kein Token">
    </div>
    <div class="grau" id="envStatus" style="margin-top:6px"></div>
    <div style="margin-top:12px"><button class="sekundaer" id="envSpeichern">Schlüssel speichern</button></div>
    <div class="grau" id="envMeldung" style="margin-top:10px"></div>
  </div>

  <div class="karte form" style="margin-top:14px">
    <h3>Installation &amp; Dateien</h3>
    <div class="grau" style="margin-bottom:6px">Installationsordner: <span class="mono" id="infoBasis">…</span></div>
    <div class="grau" style="margin-bottom:6px">Datenbank (Messwerte): <span class="mono" id="infoDb">…</span></div>
    <div class="grau">Schlüssel-Datei: <span class="mono" id="infoEnv">…</span></div>
    <div class="grau" style="margin-top:6px">Der Ordner wird beim Installieren gewählt und kann hier nur gelesen werden.</div>
  </div>

  <div class="karte form" style="margin-top:14px">
    <h3>Display (OLED)</h3>
    <div class="grau" style="margin-bottom:14px">
      Vier-Seiten-Anzeige auf dem angeschlossenen SSD1306-Display, gesteuert vom Skript
      <span class="mono">display.py</span>. Seiten aktivieren, mit den Pfeilen sortieren und
      das Wechselintervall wählen – die Anzeige übernimmt die Änderungen sofort.
    </div>
    <div class="reihe">
      <span class="grau">Seitenwechsel alle</span>
      <input id="dispIntervall" type="number" min="2" max="3600" step="1">
      <span class="grau">Sekunden</span>
    </div>
    <div id="dispSeiten" style="margin-top:12px"></div>
    <div style="margin-top:16px"><button class="sekundaer" id="dispSpeichern">Display-Einstellungen speichern</button></div>
    <div class="grau" id="dispMeldung" style="margin-top:10px"></div>
  </div>

  <div class="karte form" style="margin-top:14px">
    <h3>LCD am Arduino (16×2)</h3>
    <div class="grau" style="margin-bottom:12px">
      Seiten, Blöcke, Präfixe, Seitenwechsel, Backlight und Schlafzeit werden auf einer
      eigenen Seite eingerichtet – mit Vorschau, die so aussieht wie das Display.
    </div>
    <div class="grau" id="lcdStatusKurz" style="margin-bottom:12px">LCD-Server: wird geprüft …</div>
    <div class="reihe">
      <a class="primaer" href="#lcd" style="text-decoration:none;display:inline-block">LCD bearbeiten öffnen</a>
    </div>
  </div>

  <div class="karte form" style="margin-top:14px">
    <h3>Daten &amp; Export</h3>
    <div class="grau" style="margin-bottom:14px">
      Export lädt die komplette Datenbank herunter: alle Messwerte und Einstellungen als SQLite-Datei
      (<span class="mono">klima.db</span>). Import ersetzt die aktuelle Datenbank durch eine
      zuvor exportierte Datei.
    </div>
    <div class="expzeile">
      <button class="exp" id="dbExport">
        <svg viewBox="0 0 24 24" class="ico"><path d="M12 3v12m0 0l-4-4m4 4l4-4M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/></svg>
        <svg viewBox="0 0 24 24" class="dreh" aria-hidden="true"><circle cx="12" cy="12" r="8"/></svg>
        <svg viewBox="0 0 24 24" class="haken" aria-hidden="true"><path d="M4 12.5l5 5L20 6.5"/></svg>
        <span id="expText">Datenbank exportieren</span>
      </button>
      <label class="exp" id="dbImport" for="dbDatei">
        <svg viewBox="0 0 24 24" class="ico"><path d="M12 21V9m0 0l-4 4m4-4l4 4M4 7V5a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v2"/></svg>
        <svg viewBox="0 0 24 24" class="dreh" aria-hidden="true"><circle cx="12" cy="12" r="8"/></svg>
        <svg viewBox="0 0 24 24" class="haken" aria-hidden="true"><path d="M4 12.5l5 5L20 6.5"/></svg>
        <span id="impText">Datenbank importieren</span>
      </label>
      <input type="file" id="dbDatei" accept=".db,.sqlite,.sqlite3,application/octet-stream" hidden>
    </div>
    <div class="grau" id="expMeldung" style="margin-top:10px"></div>
    <div class="grau" id="impMeldung" style="margin-top:6px"></div>
  </div>
</section>

<!-- Numo bleibt auf jeder Seite ganz unten sichtbar -->
<div class="numoFuss" aria-hidden="true">
  <img src="/numo_hello.png" alt="">
</div>

<script>
const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
function animiere(sel) {
  $$(sel).forEach((el, i) => {
    el.classList.remove("chartRein"); void el.offsetWidth;
    el.style.animationDelay = (i * 70) + "ms";
    el.classList.add("chartRein");
  });
}
function setze(el, txt) {
  if (el.textContent === txt) return;
  el.textContent = txt;
  el.classList.remove("melde"); void el.offsetWidth; el.classList.add("melde");
}
function pop(el) {
  el.classList.remove("neu"); void el.offsetWidth; el.classList.add("neu");
}
const TZ = -new Date().getTimezoneOffset() * 60;   // Sekunden zwischen UTC und Ortszeit dieses Geräts
const FARBE = {temp: "#c2410c", feuchte: "#0369a1", abs: "#7c3aed"};
function absFeuchte(t, f) {
  // Absolute Feuchte in g/m³:
  // (216,7 × (rF / 100) × 6,112 × e^(17,62 × T / (243,12 + T))) / (T + 273,15)
  t = parseFloat(t); f = parseFloat(f);
  if (!isFinite(t) || !isFinite(f)) return null;
  return 216.7 * (f / 100) * 6.112 * Math.exp(17.62 * t / (243.12 + t)) / (t + 273.15);
}
function taupunkt(t, f) {
  // Taupunkt in °C (Magnus-Formel):
  // γ = 243.12 × (ln(rF/100) + (17.62 × T)/(243.12 + T)) / (17.62 - (ln(rF/100) + (17.62 × T)/(243.12 + T)))
  t = parseFloat(t); f = parseFloat(f);
  if (!isFinite(t) || !isFinite(f)) return null;
  const a = Math.log(f / 100) + (17.62 * t) / (243.12 + t);
  return 243.12 * a / (17.62 - a);
}
function absTage(tage) {
  // [Tag, Anzahl, Ø, Min, Max] der absoluten Feuchte – exakt aus den
  // Serverspalten, sonst aus den Tageswerten abgeleitet.
  return tage.map(r => r.length >= 11
    ? [r[0], r[1], r[8], r[9], r[10]]
    : [r[0], r[1], absFeuchte(r[2], r[5]), absFeuchte(r[3], r[6]), absFeuchte(r[4], r[7])]);
}
let einst = {intervall: 60, temp_offset: 0, tag_start: 7, nacht_start: 22, lueften_schwelle: 65, lueften_ziel: 50,
             lueft_min_abfall: 0.8, lueft_stabil_min: 5, lueft_min_dauer: 5, lueft_max_dauer: 45,
             zeitzone: "Europe/Berlin",
             ntfy_regeln: [], display_intervall: 5,
             display_seiten: ["werte", "empfehlung", "system", "trends"]};
const NTFY_KATEGORIEN = [
  {id: "temp", name: "🌡️ Temperatur"},
  {id: "feuchte_rel", name: "💧 Relative Luftfeuchte"},
  {id: "feuchte_abs", name: "🌫️ Absolute Feuchte"},
  {id: "taupunkt", name: "❄️ Taupunkt & Schimmelgefahr"},
  {id: "lueften", name: "🪟 Lüften-Empfehlungen"}
];
// Regeltypen für den Assistenten – nach Kategorien strukturiert
const NTFY_TYPEN = [
  {typ: "temp", richtung: "hoch", kat: "temp", label: "Temperatur ab … °C", wert: "wert", einheit: "°C", dez: 1,
   hinweis: "Löst aus, sobald die Temperatur die Schwelle erreicht oder überschreitet."},
  {typ: "temp", richtung: "tief", kat: "temp", label: "Temperatur unter … °C", wert: "wert", einheit: "°C", dez: 1,
   hinweis: "Löst aus, sobald die Temperatur die Schwelle erreicht oder darunter liegt."},
  {typ: "temp_delta", richtung: "steigt", kat: "temp", label: "Temperaturanstieg um … °C", wert: "wert", einheit: "°C", dez: 1,
   hinweis: "Gemessen seit der letzten Prüfung. Sinnvoll mit kurzem Intervall."},
  {typ: "temp_delta", richtung: "faellt", kat: "temp", label: "Temperaturabfall um … °C", wert: "wert", einheit: "°C", dez: 1,
   hinweis: "Gemessen seit der letzten Prüfung. Sinnvoll mit kurzem Intervall."},

  {typ: "feuchte_rel", richtung: "hoch", kat: "feuchte_rel", label: "Relative Feuchte ab … %", wert: "wert", einheit: "%", dez: 0,
   hinweis: "Löst aus, sobald die relative Luftfeuchte die Schwelle erreicht oder überschreitet."},
  {typ: "feuchte_rel", richtung: "tief", kat: "feuchte_rel", label: "Relative Feuchte unter … %", wert: "wert", einheit: "%", dez: 0,
   hinweis: "Löst aus, sobald die relative Luftfeuchte die Schwelle erreicht oder darunter liegt."},
  {typ: "feuchte_delta", richtung: "steigt", abs: false, kat: "feuchte_rel", label: "Feuchtigkeitsanstieg um … Prozentpunkte",
   wert: "wert", einheit: "%", dez: 0, hinweis: "Relative Feuchte, gemessen seit der letzten Prüfung."},
  {typ: "feuchte_delta", richtung: "faellt", abs: false, kat: "feuchte_rel", label: "Feuchtigkeitsabfall um … Prozentpunkte",
   wert: "wert", einheit: "%", dez: 0, hinweis: "Relative Feuchte, gemessen seit der letzten Prüfung."},

  {typ: "feuchte_abs", richtung: "hoch", kat: "feuchte_abs", label: "Absolute Feuchte ab … g/m³", wert: "wert", einheit: "g/m³", dez: 1,
   hinweis: "Absolute Feuchte in Gramm pro Kubikmeter – zeigt, wie viel Wasser tatsächlich in der Luft ist."},
  {typ: "feuchte_abs", richtung: "tief", kat: "feuchte_abs", label: "Absolute Feuchte unter … g/m³", wert: "wert", einheit: "g/m³", dez: 1,
   hinweis: "Absolute Feuchte in Gramm pro Kubikmeter – zeigt, wie viel Wasser tatsächlich in der Luft ist."},
  {typ: "feuchte_delta", richtung: "steigt", abs: true, kat: "feuchte_abs", label: "Absolute Feuchte steigt um … g/m³",
   wert: "wert", einheit: "g/m³", dez: 1, hinweis: "Absolute Feuchte, gemessen seit der letzten Prüfung."},
  {typ: "feuchte_delta", richtung: "faellt", abs: true, kat: "feuchte_abs", label: "Absolute Feuchte fällt um … g/m³",
   wert: "wert", einheit: "g/m³", dez: 1, hinweis: "Absolute Feuchte, gemessen seit der letzten Prüfung."},

  {typ: "taupunkt", richtung: "hoch", kat: "taupunkt", label: "Taupunkt ab … °C", wert: "wert", einheit: "°C", dez: 1,
   hinweis: "Löst aus, sobald der Taupunkt die Schwelle erreicht oder überschreitet."},
  {typ: "taupunkt", richtung: "tief", kat: "taupunkt", label: "Taupunkt unter … °C", wert: "wert", einheit: "°C", dez: 1,
   hinweis: "Löst aus, sobald der Taupunkt die Schwelle erreicht oder darunter liegt."},
  {typ: "taupunkt_abstand", richtung: "tief", kat: "taupunkt", label: "Taupunkt-Abstand unter … °C (Schimmelgefahr)", wert: "wert", einheit: "°C", dez: 1,
   hinweis: "Warnung bei hoher Kondensationsgefahr: Temperatur minus Taupunkt ist kleiner als Schwelle (z. B. 3 °C)."},
  {typ: "taupunkt_abstand", richtung: "hoch", kat: "taupunkt", label: "Taupunkt-Abstand ab … °C", wert: "wert", einheit: "°C", dez: 1,
   hinweis: "Gibt Entwarnung, wenn der Abstand zwischen Raumtemperatur und Taupunkt ausreichend groß ist."},
  {typ: "taupunkt_delta", richtung: "steigt", kat: "taupunkt", label: "Taupunktanstieg um … °C", wert: "wert", einheit: "°C", dez: 1,
   hinweis: "Gemessen seit der letzten Prüfung."},
  {typ: "taupunkt_delta", richtung: "faellt", kat: "taupunkt", label: "Taupunktabfall um … °C", wert: "wert", einheit: "°C", dez: 1,
   hinweis: "Gemessen seit der letzten Prüfung."},

  {typ: "lueften", richtung: "ja", kat: "lueften", label: "Lüften ja – Feuchte über der Schwelle", wert: "option",
   einheit: "%", dez: 0, hinweis: "Die Schwelle steht in den Einstellungen (Luftfeuchte, ab der gelüftet werden soll)."},
  {typ: "lueften", richtung: "nein", kat: "lueften", label: "Lüften nein – Feuchte unter dem Ziel", wert: "option",
   einheit: "%", dez: 0, hinweis: "Das Ziel steht in den Einstellungen (Luftfeuchte, unter der gelüftet werden muss)."}
];
const ntfyTypFinde = (t, r, abs) => NTFY_TYPEN.find(x => x.typ === t && x.richtung === r &&
  (t !== "feuchte_delta" || !!x.abs === !!abs));
let vAnsicht = "verlauf", feld = "alle", seite = 0, tick = 0;

async function api(pfad, opts) {
  const r = await fetch(pfad, opts);
  let d = null;
  try { d = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error((d && d.fehler) || "Fehler " + r.status);
  return d;
}
const fmt = (v, d = 1) => v == null || isNaN(v) ? "–" : v.toFixed(d).replace(".", ",");
const pad2 = n => String(n).padStart(2, "0");
// Zeitzone aus den Einstellungen für alle Uhrzeit-/Datumsanzeigen
const tzOpt = () => (einst && einst.zeitzone) ? {timeZone: einst.zeitzone} : {};
const datum = ts => new Date(ts * 1000).toLocaleDateString("de-DE", Object.assign({day: "2-digit", month: "2-digit"}, tzOpt()));
const uhr = ts => new Date(ts * 1000).toLocaleTimeString("de-DE", Object.assign({hour: "2-digit", minute: "2-digit"}, tzOpt()));
const zeit = ts => new Date(ts * 1000).toLocaleString("de-DE", Object.assign({day: "2-digit", month: "2-digit", year: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit"}, tzOpt()));
const zk = (ts, mitDatum) => mitDatum ? datum(ts) + " " + uhr(ts) : uhr(ts);
const achsenZeit = (ts, spanne) => new Date(ts * 1000).toLocaleString("de-DE",
  Object.assign(spanne <= 86400 ? {hour: "2-digit", minute: "2-digit"} : {day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit"}, tzOpt()));
function intervallText(s) {
  if (s % 3600 === 0) return s / 3600 + " Std";
  if (s % 60 === 0) return s / 60 + " Min";
  return s + " Sek";
}

// ---------- Zeichnen
function vorbereiten(canvas) {
  const dpr = window.devicePixelRatio || 1;
  const b = canvas.clientWidth, h = canvas.clientHeight;
  canvas.width = Math.round(b * dpr); canvas.height = Math.round(h * dpr);
  const c = canvas.getContext("2d");
  c.setTransform(dpr, 0, 0, dpr, 0, 0);
  c.clearRect(0, 0, b, h);
  return {c, b, h};
}
function leer(canvas, text) {
  const {c, h} = vorbereiten(canvas);
  c.fillStyle = "#71717a"; c.font = "14px system-ui,sans-serif"; c.textAlign = "left";
  c.fillText(text, 16, h / 2);
  canvas.onpointermove = canvas.onpointerleave = null;
}
function rr(c, x, y, w, h, r) {
  c.beginPath();
  r = Math.max(0, r);            // nie negativ – sonst Absturz bei roundRect
  if (c.roundRect) c.roundRect(x, y, w, h, [r, r, 0, 0]); else c.rect(x, y, w, h);
  c.fill();
}
function tooltip(c, text, px, py, b) {
  c.font = "12px system-ui,sans-serif";
  const w = c.measureText(text).width + 18;
  let x = px + 12; if (x + w > b - 4) x = px - w - 12;
  const y = Math.max(6, py - 32);
  c.fillStyle = "#ffffff"; c.strokeStyle = "#d4d4d8";
  c.beginPath(); if (c.roundRect) c.roundRect(x, y, w, 26, 6); else c.rect(x, y, w, 26); c.fill(); c.stroke();
  c.fillStyle = "#18181b"; c.textAlign = "left"; c.fillText(text, x + 9, y + 17);
}
function raster(c, b, h, L, R, T, B, min, max, beschriftung) {
  c.font = "11px system-ui,sans-serif"; c.fillStyle = "#71717a"; c.strokeStyle = "#e4e4e7"; c.lineWidth = 1; c.textAlign = "right";
  for (let i = 0; i <= 4; i++) {
    const v = min + (max - min) * i / 4, yy = T + (1 - i / 4) * (h - T - B);
    c.beginPath(); c.moveTo(L, yy); c.lineTo(b - R, yy); c.stroke();
    c.fillText(beschriftung(v), L - 7, yy + 4);
  }
}
function gruppenGroesse(v) {
  // Wie viele Rohmessungen auf einen angezeigten Punkt kommen (Server fasst zusammen).
  if (!v || !v.gemittelt || !v.daten || !v.daten.length) return 1;
  return Math.max(1, Math.ceil(v.anzahl / v.daten.length));
}
function abstandSchritt(ts, gr) {
  // Abstand, den eine Messung abdeckt: das eingestellte Intervall
  // (bei zusammengefassten Charts mal die Gruppierungsgröße), jedoch nie
  // kleiner als der typische Abstand der angezeigten Punkte.
  const intervall = (+einst.intervall || 60) * Math.max(1, gr || 1);
  if (ts.length < 2) return intervall;
  const d = [];
  for (let i = 1; i < ts.length; i++) d.push(ts[i] - ts[i - 1]);
  d.sort((a, b) => a - b);
  return Math.max(intervall, d[Math.floor(d.length / 2)]);
}
function abstandSchwelle(ts, gr) {
  if (ts.length < 2) return Infinity;
  return abstandSchritt(ts, gr) + 120;   // Intervall + 2 Minuten
}
function linienChart(canvas, daten, idx, farbe, einheit, x0, x1, gr) {
  if (!canvas.clientWidth) return;   // Karte gerade ausgeblendet (falsches Feld gewählt)
  if (!daten.length) return leer(canvas, "Keine Daten im Zeitraum");
  const L = 46, R = 14, T = 14, B = 28;
  let min = Infinity, max = -Infinity;
  for (const d of daten) { if (d[idx] < min) min = d[idx]; if (d[idx] > max) max = d[idx]; }
  if (max - min < 0.5) { const m = (max + min) / 2; min = m - 0.25; max = m + 0.25; }
  const pad = (max - min) * 0.1; min -= pad; max += pad;
  const t0 = x0 != null ? x0 : daten[0][0];
  const t1 = x1 != null ? x1 : daten[daten.length - 1][0];
  const tss = daten.map(d => d[0]);
  const schritt = abstandSchritt(tss, gr);
  const luecke = abstandSchwelle(tss, gr);
  function zeichne(hover) {
    const {c, b, h} = vorbereiten(canvas);
    const x = t => L + (t1 === t0 ? 0.5 : (t - t0) / (t1 - t0)) * (b - L - R);
    const y = v => T + (1 - (v - min) / (max - min)) * (h - T - B);
    raster(c, b, h, L, R, T, B, min, max, v => fmt(v));
    c.fillStyle = "#71717a"; c.textAlign = "center";
    for (let i = 0; i <= 4; i++) {
      const t = t0 + (t1 - t0) * i / 4;
      c.fillText(achsenZeit(t, t1 - t0), Math.min(Math.max(x(t), L + 22), b - R - 22), h - 8);
    }
    c.beginPath();
    let offen = false, letzter = null;
    for (let i = 0; i < daten.length; i++) {
      const d = daten[i];
      if (d[0] < t0 || d[0] > t1) { offen = false; letzter = null; continue; }
      const px = x(d[0]), py = y(d[idx]);
      if (!offen || (letzter != null && d[0] - letzter > luecke)) c.moveTo(px, py);
      else c.lineTo(px, py);
      offen = true; letzter = d[0];
      const next = daten[i + 1];
      if (next && next[0] - d[0] > luecke) {
        // Lücke: die Linie läuft nur noch so weit wie ein Messintervall
        // (flach auf dem letzten Wert), danach bricht sie ab.
        const e = Math.min(d[0] + schritt, t1);
        if (e > d[0]) c.lineTo(x(e), py);
        offen = false;
      }
    }
    c.strokeStyle = farbe; c.lineWidth = 2; c.lineJoin = "round"; c.stroke();
    if (hover != null && daten[hover] && daten[hover][0] >= t0 && daten[hover][0] <= t1) {
      const d = daten[hover], px = x(d[0]), py = y(d[idx]);
      c.strokeStyle = "#d4d4d8"; c.lineWidth = 1; c.beginPath(); c.moveTo(px, T); c.lineTo(px, h - B); c.stroke();
      c.fillStyle = farbe; c.beginPath(); c.arc(px, py, 4.5, 0, 7); c.fill();
      tooltip(c, zeit(d[0]) + "   " + fmt(d[idx], 1) + " " + einheit, px, py, b);
    }
  }
  canvas.onpointermove = e => {
    const rect = canvas.getBoundingClientRect(), b = rect.width;
    const t = t0 + ((e.clientX - rect.left - L) / (b - L - R)) * (t1 - t0);
    if (t < t0 || t > t1) return zeichne(null);
    let lo = 0, hi = daten.length - 1;
    while (lo < hi) { const m = (lo + hi) >> 1; if (daten[m][0] < t) lo = m + 1; else hi = m; }
    if (lo > 0 && Math.abs(daten[lo - 1][0] - t) < Math.abs(daten[lo][0] - t)) lo--;
    zeichne(lo);
  };
  canvas.onpointerleave = () => zeichne(null);
  zeichne(null);
}
// Mehrere Reihen in EINEM Diagramm. Gleiche Einheit (z. B. °C): gemeinsame
// absolute Achse. Verschiedene Einheiten (% und g/m³): relatives Maß, der
// Startwert im Zeitraum entspricht 100 %.
function paarChart(canvas, reihen, x0, x1, gr) {
  if (!canvas.clientWidth) return;   // Karte gerade ausgeblendet (falsches Feld gewählt)
  const L = 46, R = 14, T = 14, B = 28;
  const rel = new Set(reihen.map(r => r.einheit)).size > 1;
  const basis = reihen.map(r => {
    for (const w of r.werte) if (w[1] != null && isFinite(w[1])) return w[1];
    return null;
  });
  const serien = reihen.map((r, i) => {
    const b = basis[i];
    if (b == null) return null;
    const nenn = Math.abs(b) < 0.5 ? 1 : Math.abs(b);      // negative Basis nicht umdrehen
    const werte = r.werte.filter(w => w[1] != null && isFinite(w[1]))
                         .map(w => [w[0], rel ? 100 + (w[1] - b) / nenn * 100 : w[1], w[1]]);
    return werte.length ? {...r, werte} : null;
  }).filter(Boolean);
  if (!serien.length) return leer(canvas, "Keine Daten im Zeitraum");
  const ts = [...new Set(serien.flatMap(s => s.werte.map(w => w[0])))].sort((a, b) => a - b);
  if (!ts.length) return leer(canvas, "Keine Daten im Zeitraum");
  let min = Infinity, max = -Infinity;
  for (const s of serien) for (const w of s.werte) { if (w[1] < min) min = w[1]; if (w[1] > max) max = w[1]; }
  const span = Math.max(max - min, 0.4);
  if (rel && 100 >= min - span && 100 <= max + span) { min = Math.min(min, 100); max = Math.max(max, 100); }
  const pad = (max - min) * 0.1; min -= pad; max += pad;
  if (max - min < 0.001) { min -= 0.5; max += 0.5; }
  const dez = rel ? ((max - min) < 4 ? 1 : 0) : Math.max(...serien.map(s => s.dez));
  const t0 = x0 != null ? x0 : ts[0];
  const t1 = x1 != null ? x1 : ts[ts.length - 1];
  const schritt = abstandSchritt(ts, gr);
  const luecke = abstandSchwelle(ts, gr);
  const nachsten = (s, t) => {
    let lo = 0, hi = s.werte.length - 1;
    while (lo < hi) { const m = (lo + hi) >> 1; if (s.werte[m][0] < t) lo = m + 1; else hi = m; }
    if (lo > 0 && Math.abs(s.werte[lo - 1][0] - t) < Math.abs(s.werte[lo][0] - t)) lo--;
    return s.werte[lo];
  };
  function zeichne(hover) {
    const {c, b, h} = vorbereiten(canvas);
    const x = t => L + (t1 === t0 ? 0.5 : (t - t0) / (t1 - t0)) * (b - L - R);
    const y = v => T + (1 - (v - min) / (max - min)) * (h - T - B);
    raster(c, b, h, L, R, T, B, min, max, v => fmt(v, dez) + (rel ? " %" : ""));
    c.fillStyle = "#71717a"; c.textAlign = "center";
    for (let i = 0; i <= 4; i++) {
      const t = t0 + (t1 - t0) * i / 4;
      c.fillText(achsenZeit(t, t1 - t0), Math.min(Math.max(x(t), L + 22), b - R - 22), h - 8);
    }
    if (rel && 100 >= min && 100 <= max) {   // Startwert-Linie
      c.save(); c.strokeStyle = "#a1a1aa"; c.lineWidth = 1; c.setLineDash([5, 5]);
      c.beginPath(); c.moveTo(L, y(100)); c.lineTo(b - R, y(100)); c.stroke(); c.restore();
    }
    for (const s of serien) {
      c.beginPath();
      let offen = false, letzter = null;
      for (let i = 0; i < s.werte.length; i++) {
        const w = s.werte[i];
        if (w[0] < t0 || w[0] > t1) { offen = false; letzter = null; continue; }
        const px = x(w[0]), py = y(w[1]);
        if (!offen || (letzter != null && w[0] - letzter > luecke)) c.moveTo(px, py);
        else c.lineTo(px, py);
        offen = true; letzter = w[0];
        const next = s.werte[i + 1];
        if (next && next[0] - w[0] > luecke) {      // Lücke: nur noch ein Messintervall flach ziehen
          const e = Math.min(w[0] + schritt, t1);
          if (e > w[0]) c.lineTo(x(e), py);
          offen = false;
        }
      }
      c.strokeStyle = s.farbe; c.lineWidth = 2; c.lineJoin = "round"; c.stroke();
    }
    if (hover != null && hover >= t0 && hover <= t1) {
      c.strokeStyle = "#d4d4d8"; c.lineWidth = 1;
      c.beginPath(); c.moveTo(x(hover), T); c.lineTo(x(hover), h - B); c.stroke();
      const zeilen = [zeit(hover)];
      let py = T + 10;
      for (const s of serien) {
        const w = nachsten(s, hover);
        if (!w || Math.abs(w[0] - hover) > luecke) continue;
        if (w[0] >= t0 && w[0] <= t1) {
          c.fillStyle = s.farbe; c.beginPath(); c.arc(x(w[0]), y(w[1]), 4.5, 0, 7); c.fill();
          py = y(w[1]);
        }
        zeilen.push("●  " + s.titel + "  " + fmt(w[2], s.dez) + " " + s.einheit +
                    (rel ? "  (" + fmt(w[1], dez) + " %)" : ""));
      }
      ktip(c, zeilen, x(hover), py, b);
    }
  }
  canvas.onpointermove = e => {
    const rect = canvas.getBoundingClientRect(), b = rect.width;
    const t = t0 + ((e.clientX - rect.left - L) / (b - L - R)) * (t1 - t0);
    if (t < t0 || t > t1) return zeichne(null);
    let lo = 0, hi = ts.length - 1;
    while (lo < hi) { const m = (lo + hi) >> 1; if (ts[m] < t) lo = m + 1; else hi = m; }
    if (lo > 0 && Math.abs(ts[lo - 1] - t) < Math.abs(ts[lo] - t)) lo--;
    zeichne(ts[lo]);
  };
  canvas.onpointerleave = () => zeichne(null);
  zeichne(null);
}
function ktip(c, zeilen, px, py, b) {
  c.font = "12px system-ui,sans-serif";
  const bh = 18, w = Math.max(...zeilen.map(t => c.measureText(t).width)) + 18;
  const hh = bh * zeilen.length + 10;
  let x = px + 14; if (x + w > b - 4) x = px - w - 14;
  let y = Math.max(6, py - hh - 8);
  c.fillStyle = "#ffffff"; c.strokeStyle = "#d4d4d8"; c.lineWidth = 1;
  c.beginPath(); if (c.roundRect) c.roundRect(x, y, w, hh, 6); else c.rect(x, y, w, hh); c.fill(); c.stroke();
  c.fillStyle = "#18181b"; c.textAlign = "left";
  zeilen.forEach((t, i) => c.fillText(t, x + 9, y + 17 + i * bh));
}
function balkenChart(canvas, klassen, farbe, einheit) {
  if (!canvas.clientWidth) return;   // Karte gerade ausgeblendet (falsches Feld gewählt)
  if (!klassen.length) return leer(canvas, "Keine Daten im Zeitraum");
  const L = 46, R = 14, T = 14, B = 28;
  const maxN = Math.max(...klassen.map(k => k.anzahl), 1);
  function zeichne(hover) {
    const {c, b, h} = vorbereiten(canvas);
    const bw = (b - L - R) / klassen.length;
    raster(c, b, h, L, R, T, B, 0, maxN, v => Math.round(v));
    klassen.forEach((k, i) => {
      const hh = k.anzahl / maxN * (h - T - B);
      c.fillStyle = i === hover ? "#18181b" : farbe;
      rr(c, L + i * bw + 1.5, h - B - hh, Math.max(1, bw - 3), hh, Math.min(5, bw / 2));
    });
    c.fillStyle = "#71717a"; c.textAlign = "center"; c.font = "11px system-ui,sans-serif";
    const schritt = Math.ceil(klassen.length / 7);
    klassen.forEach((k, i) => { if (i % schritt === 0) c.fillText(fmt((k.von + k.bis) / 2), L + (i + .5) * bw, h - 8); });
    if (hover != null) {
      const k = klassen[hover];
      tooltip(c, fmt(k.von, 1) + " – " + fmt(k.bis, 1) + " " + einheit + ":  " + k.anzahl + "×", L + (hover + .5) * bw, T + 34, b);
    }
  }
  canvas.onpointermove = e => {
    const rect = canvas.getBoundingClientRect();
    const i = Math.floor((e.clientX - rect.left - L) / ((rect.width - L - R) / klassen.length));
    zeichne(i >= 0 && i < klassen.length ? i : null);
  };
  canvas.onpointerleave = () => zeichne(null);
  zeichne(null);
}
function tageChart(canvas, tage, basis, farbe, einheit, tv, tb) {
  if (!canvas.clientWidth) return;   // Karte gerade ausgeblendet (falsches Feld gewählt)
  if (!tage.length) return leer(canvas, "Keine Daten im Zeitraum");
  const L = 46, R = 14, T = 14, B = 28;
  const tagVon = tv != null ? tv : tage[0][0];
  const tagBis = tb != null ? tb : tage[tage.length - 1][0];
  const slots = Math.max(1, tagBis - tagVon + 1);
  const sichtbar = tage.filter(d => d[0] >= tagVon && d[0] <= tagBis);
  if (!sichtbar.length) return leer(canvas, "Keine Daten im gewählten Zeitraum");
  let min = Infinity, max = -Infinity;
  for (const d of sichtbar) { if (d[basis + 1] < min) min = d[basis + 1]; if (d[basis + 2] > max) max = d[basis + 2]; }
  if (max - min < 0.5) { const m = (max + min) / 2; min = m - 0.25; max = m + 0.25; }
  const pad = (max - min) * 0.1; min -= pad; max += pad;
  const tagTs = s => s * 86400 - TZ;   // Beginn des Tages in Ortszeit
  function zeichne(hover) {
    const {c, b, h} = vorbereiten(canvas);
    const slot = (b - L - R) / slots, y = v => T + (1 - (v - min) / (max - min)) * (h - T - B);
    raster(c, b, h, L, R, T, B, min, max, v => fmt(v));
    const bw = Math.max(3, Math.min(36, slot * 0.62));
    sichtbar.forEach(d => {
      const rel = d[0] - tagVon, cx = L + (rel + .5) * slot;
      const y1 = y(d[basis + 2]), y2 = y(d[basis + 1]);
      c.globalAlpha = rel === hover ? 1 : 0.55; c.fillStyle = farbe;
      rr(c, cx - bw / 2, y1, bw, Math.max(3, y2 - y1), Math.min(6, bw / 2));
      c.globalAlpha = 1; c.fillStyle = "#18181b"; c.fillRect(cx - bw / 2 - 2, y(d[basis]) - 1, bw + 4, 2);
    });
    c.globalAlpha = 1;
    c.fillStyle = "#71717a"; c.textAlign = "center"; c.font = "11px system-ui,sans-serif";
    const schritt = Math.max(1, Math.ceil(slots / Math.max(1, Math.floor((b - L - R) / 64))));
    for (let s = 0; s < slots; s += schritt)
      c.fillText(datum(tagTs(tagVon + s)), L + (s + .5) * slot, h - 8);
    if (hover != null) {
      const d = sichtbar.find(x => x[0] - tagVon === hover);
      if (d) tooltip(c, datum(tagTs(d[0])) + "   Ø " + fmt(d[basis]) + "  (" + fmt(d[basis + 1]) + " – " + fmt(d[basis + 2]) + ") " + einheit,
        L + (d[0] - tagVon + .5) * slot, y(d[basis + 2]) + 4, b);
    }
  }
  canvas.onpointermove = e => {
    const rect = canvas.getBoundingClientRect();
    const s = Math.floor((e.clientX - rect.left - L) / ((rect.width - L - R) / slots));
    zeichne(s >= 0 && s < slots ? s : null);
  };
  canvas.onpointerleave = () => zeichne(null);
  zeichne(null);
}
function dauerText(s) {
  if (s < 3600) return Math.max(1, Math.round(s / 60)) + " Min";
  if (s < 86400) return Math.floor(s / 3600) + " Std " + Math.round((s % 3600) / 60) + " Min";
  return Math.floor(s / 86400) + " Tag " + Math.floor((s % 86400) / 3600) + " Std";
}
function lueckenChart(canvas, daten, von, bis, gr) {
  if (daten.length < 2 || bis <= von) return leer(canvas, "Keine oder zu wenig Daten im Zeitraum");
  const L = 46, R = 14, T = 30, B = 28;
  const tss = daten.map(d => d[0]);
  const schritt = abstandSchritt(tss, gr);
  const schwelle = abstandSchwelle(tss, gr);
  const seg = [];
  let ohne = 0, groesste = {dauer: 0, von: 0, bis: 0};
  const lueckeVon = (a, b2) => {
    if (b2 <= a) return;
    const dauer = b2 - a;
    seg.push({v: a, b: b2, luecke: true});
    ohne += dauer;
    if (dauer > groesste.dauer) groesste = {dauer, von: a, bis: b2};
  };
  if (daten[0][0] - von > schwelle) lueckeVon(von, daten[0][0]);
  for (let i = 1; i < daten.length; i++) {
    const a = daten[i - 1][0], b2 = daten[i][0];
    if (b2 - a > schwelle) {
      // eine Messung deckt nur ein Intervall ab, dann Lücke bis zur nächsten Messung
      seg.push({v: a, b: a + schritt, luecke: false});
      lueckeVon(a + schritt, b2);
    } else seg.push({v: a, b: b2, luecke: false});
  }
  const ende = daten[daten.length - 1][0];
  if (bis - ende > schwelle) {
    seg.push({v: ende, b: Math.min(ende + schritt, bis), luecke: false});
    lueckeVon(ende + schritt, bis);
  }
  function zeichne(hover) {
    const {c, b, h} = vorbereiten(canvas);
    const x = t => L + Math.max(0, Math.min(1, (t - von) / (bis - von))) * (b - L - R);
    const y0 = T + 4, bh = 20;
    rr(c, L, y0, b - L - R, bh, 4);
    c.fillStyle = "#f3f4f6"; c.fillRect(L, y0, b - L - R, bh);
    seg.forEach((s, i) => {
      const x1 = x(s.v), x2 = Math.max(x(s.b), x1 + 1), w = x2 - x1;
      if (s.luecke) {
        c.fillStyle = i === hover ? "#fecaca" : "#fee2e2";
        c.fillRect(x1, y0, w, bh);
        c.fillStyle = "#dc2626";
        c.fillRect(x1, y0, w, 2);
        c.fillRect(x1, y0 + bh - 2, w, 2);
      } else {
        c.fillStyle = i === hover ? "#18181b" : "#3f3f46";
        c.fillRect(x1, y0, w, bh);
      }
    });
    c.fillStyle = "#71717a"; c.textAlign = "center"; c.font = "11px system-ui,sans-serif";
    for (let i = 0; i <= 4; i++) {
      const t = von + (bis - von) * i / 4;
      c.fillText(achsenZeit(t, bis - von), Math.min(Math.max(x(t), L + 22), b - R - 22), h - 8);
    }
    c.textAlign = "left"; c.font = "12px system-ui,sans-serif";
    c.fillStyle = ohne ? "#b91c1c" : "#71717a";
    c.fillText(ohne
      ? "Ohne Messung: " + dauerText(ohne) + " (" + Math.round(ohne / (bis - von) * 100) + " %) · größte Lücke: " + dauerText(groesste.dauer)
      : "Keine Messlücken im Zeitraum", L, 16);
    if (hover != null && seg[hover]) {
      const s = seg[hover], cx = (x(s.v) + x(s.b)) / 2;
      const txt = s.luecke
        ? "Lücke: " + dauerText(s.b - s.v) + "  (" + zeit(s.v) + " – " + zeit(s.b) + ")"
        : "Messung: " + zeit(s.v) + " – " + zeit(s.b);
      tooltip(c, txt, cx, y0 + 30, b);
    }
  }
  canvas.onpointermove = e => {
    const rect = canvas.getBoundingClientRect(), b = rect.width;
    const px = e.clientX - rect.left;
    let treffer = null;
    for (let i = 0; i < seg.length; i++) {
      const x1 = L + Math.max(0, Math.min(1, (seg[i].v - von) / (bis - von))) * (b - L - R);
      const x2 = L + Math.max(0, Math.min(1, (seg[i].b - von) / (bis - von))) * (b - L - R);
      if (px >= x1 && px <= x2) { treffer = i; break; }
    }
    zeichne(treffer);
  };
  canvas.onpointerleave = () => zeichne(null);
  zeichne(null);
}
function zeichneSpark(canvas, daten, idx, farbe) {
  const {c, b, h} = vorbereiten(canvas);
  if (daten.length < 2) return;
  let min = Infinity, max = -Infinity;
  for (const d of daten) { if (d[idx] < min) min = d[idx]; if (d[idx] > max) max = d[idx]; }
  const pad = Math.max((max - min) * 0.15, 0.2); min -= pad; max += pad;
  const t0 = daten[0][0], t1 = daten[daten.length - 1][0];
  const x = t => (t - t0) / (t1 - t0) * b, y = v => h - 4 - ((v - min) / (max - min)) * (h - 8);
  c.beginPath();
  daten.forEach((d, i) => i ? c.lineTo(x(d[0]), y(d[idx])) : c.moveTo(x(d[0]), y(d[idx])));
  c.strokeStyle = farbe; c.lineWidth = 2; c.lineJoin = "round"; c.stroke();
}

// ---------- Startseite
function feuchteText(f) {
  return f < 30 ? "Sehr trocken" : f < 40 ? "Eher trocken" : f <= 60 ? "Angenehm" : f <= 70 ? "Etwas feucht" : "Feucht";
}
function relAusAbs(abs, t) {
  // Relative Luftfeuchte (%) aus absoluter Feuchte (g/m³) und Temperatur (°C)
  const es = 6.112 * Math.exp(17.62 * t / (243.12 + t));
  return abs * (t + 273.15) / (2.167 * es);
}
function luefSetzen(a, daten) {
  const fv = fmt(a.feuchte, 0);
  const schwelle = +einst.lueften_schwelle || 65, ziel = +einst.lueften_ziel || 50;
  const zustand = a.feuchte >= schwelle ? "ja" : a.feuchte <= ziel ? "nein" : "dazwischen";
  // Prognose für die nächsten 30 Minuten: hält der Trend der absoluten Feuchte an,
  // wo landen wir dann bei relativer Luftfeuchte?
  let prognose = null, trendAbs = null;
  if (daten && daten.length >= 2) {
    const last = daten[daten.length - 1];
    let ref = null;
    for (let i = daten.length - 1; i >= 0; i--) { if (daten[i][0] <= last[0] - 1800) { ref = daten[i]; break; } }
    if (ref) {
      const absJetzt = absFeuchte(a.temp, a.feuchte);
      trendAbs = absJetzt - absFeuchte(ref[1], ref[2]);
      if (!isFinite(trendAbs) || Math.abs(trendAbs) < 0.1) trendAbs = null;
      else prognose = relAusAbs(absJetzt + trendAbs, a.temp);
    }
  }
  let text;
  if (trendAbs != null && zustand === "ja" && trendAbs <= -1.0) text = "Wird gerade gelüftet";
  else if (prognose != null && zustand !== "ja" && prognose >= schwelle) text = "Bald lüften – Feuchte steigt";
  else text = zustand === "ja" ? "Jetzt lüften" : zustand === "nein" ? "Nicht lüften nötig" : "Lüften optional";
  $("#luefBox").classList.remove("verborgen");
  setze($("#luefText"), text);
  setze($("#luefSub"), ` · ${fv} % Luftfeuchte · lüften ab ${fmt(schwelle, 0)} %, ausreicht bis unter ${fmt(ziel, 0)} %` +
    (prognose != null ? ` · Prognose 30 Min: ${fmt(prognose, 0)} %` : ""));
}
function trendText(daten, idx, einheit) {
  if (daten.length < 2) return "";
  const last = daten[daten.length - 1];
  let ref = null;
  for (let i = daten.length - 1; i >= 0; i--) { if (daten[i][0] <= last[0] - 1800) { ref = daten[i]; break; } }
  if (!ref) return "";
  const d = last[idx] - ref[idx];
  if (Math.abs(d) < 0.05) return "→ unverändert in 30 Min";
  return (d > 0 ? "↑ +" : "↓ −") + fmt(Math.abs(d)) + " " + einheit + " in 30 Min";
}
async function ladeAktuell() {
  let a = null;
  try { a = await api("/api/aktuell"); } catch (e) {}
  const ok = !!(a && a.temp != null && !a.fehler);
  for (const id of ["gT", "gF", "gA", "gD"]) {
    $("#" + id).classList.toggle("verborgen", !ok);
    $("#" + id).nextElementSibling.classList.toggle("verborgen", ok);
  }
  $("#kT").classList.toggle("nichtok", !ok); $("#kF").classList.toggle("nichtok", !ok);
  $("#kA").classList.toggle("nichtok", !ok); $("#kD").classList.toggle("nichtok", !ok);
  $("#kKondens").classList.toggle("nichtok", !ok);
  $("#punkt").className = "punkt " + (ok ? "ok" : "aus");
  if (a) einst.intervall = a.intervall;
  setze($("#stand"), ok ? "Letzte Messung " + uhr(a.ts) + " Uhr · alle " + intervallText(a.intervall)
                        : (a ? "Sensor nicht verfügbar" : "Server nicht erreichbar"));
  setze($("#fehler"), ok ? "" : (a ? (a.fehler || "Noch keine Messung") : "Server nicht erreichbar"));
  if (!ok) { $("#luefBox").classList.add("verborgen"); return; }
  const tv = fmt(a.temp, 1), fv = fmt(a.feuchte, 0), av = fmt(absFeuchte(a.temp, a.feuchte), 1);
  const dv = fmt(taupunkt(a.temp, a.feuchte), 1);
  if ($("#temp").textContent !== tv) { $("#temp").textContent = tv; pop($("#temp")); }
  if ($("#feuchteWert").textContent !== fv) { $("#feuchteWert").textContent = fv; pop($("#feuchteWert")); }
  const fw = feuchteText(a.feuchte);
  if ($("#feuchteWort").textContent !== fw) { $("#feuchteWort").textContent = fw; pop($("#feuchteWort")); }
  if ($("#absWert").textContent !== av) { $("#absWert").textContent = av; pop($("#absWert")); }
  if ($("#taupunkt").textContent !== dv) { $("#taupunkt").textContent = dv; pop($("#taupunkt")); }
  luefSetzen(a);

  // Kondensationsrisiko berechnen
  const dp = taupunkt(a.temp, a.feuchte);
  const abstand = a.temp - dp;
  setze($("#riskTemp"), fmt(a.temp, 1) + " °C");
  setze($("#riskTaupunkt"), fmt(dp, 1) + " °C");
  setze($("#riskAbstand"), fmt(abstand, 1) + " °C");
  const riskDot = $("#riskDot");
  riskDot.className = "risk-dot";
  if (abstand >= 5) { riskDot.classList.add("niedrig"); setze($("#riskText"), "Niedrig"); }
  else if (abstand >= 3) { riskDot.classList.add("mittel"); setze($("#riskText"), "Mittel"); }
  else { riskDot.classList.add("hoch"); setze($("#riskText"), "Hoch"); }

  try {
    const v = await api("/api/verlauf?bereich=6h&punkte=120");
    const ad = v.daten.map(d => [d[0], absFeuchte(d[1], d[2])]);
    const dd = v.daten.map(d => [d[0], taupunkt(d[1], d[2])]);
    zeichneSpark($("#sT"), v.daten, 1, FARBE.temp);
    zeichneSpark($("#sF"), v.daten, 2, FARBE.feuchte);
    zeichneSpark($("#sA"), ad, 1, FARBE.abs);
    zeichneSpark($("#sD"), dd, 1, "#8b5cf6");
    $("#trT").textContent = trendText(v.daten, 1, "°C");
    $("#trF").textContent = trendText(v.daten, 2, "%");
    $("#trA").textContent = trendText(ad, 1, "g/m³");
    $("#trD").textContent = trendText(dd, 1, "°C");
    luefSetzen(a, v.daten);   // Prognose für die nächsten 30 Min mit einbeziehen
  } catch (e) {}
}
const heuteDatum = () => {
  const d = new Date();
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
};
function tagFenster(tag, datum) {
  const jetzt = Math.floor(Date.now() / 1000);
  if (tag === "datum" && datum) {
    const d = new Date(datum + "T00:00:00");
    if (!isNaN(d)) {
      const von = Math.floor(d.getTime() / 1000);
      return {von, bis: Math.min(von + 86399, jetzt + 60)};
    }
  }
  const d = new Date(); d.setHours(0, 0, 0, 0);
  if (tag === "gestern") d.setDate(d.getDate() - 1);
  else if (tag === "vorgestern") d.setDate(d.getDate() - 2);
  const von = Math.floor(d.getTime() / 1000);
  return {von, bis: Math.min(von + 86399, jetzt + 60)};
}
function werteKachel(titel, einheit, s, klasse, dez, mitDatum, nurDurchschnitt) {
  if (!s || s.avg == null) return "";
  const z = (name, wert, ts) =>
    `<div class="n">${name}</div><div class="v ${klasse}">${fmt(wert, dez)}` +
    (ts ? `<small>${zk(ts, mitDatum)}</small>` : "") + `</div>`;
  return `<div class="karte stat"><div class="stat-kopf"><h3>${titel}</h3><span class="sub">in ${einheit}</span></div>` +
    `<div class="ktab">${z("Durchschnitt", s.avg, null)}` +
    (nurDurchschnitt ? "" : `${z("Niedrigster", s.min.wert, s.min.ts)}${z("Höchster", s.max.wert, s.max.ts)}`) +
    `</div></div>`;
}
function fenster() {
  const jetzt = new Date(), ts = Math.floor(jetzt.getTime() / 1000);
  const um = (h, tage = 0) => { const x = new Date(jetzt); x.setDate(x.getDate() + tage); x.setHours(h, 0, 0, 0); return Math.floor(x.getTime() / 1000); };
  const tS = um(einst.tag_start), nS = um(einst.nacht_start);
  let tag, nacht;
  if (ts >= tS) tag = {von: tS, bis: Math.min(ts, nS), label: "heute"};
  else tag = {von: um(einst.tag_start, -1), bis: um(einst.nacht_start, -1), label: "gestern"};
  if (ts >= nS) nacht = {von: nS, bis: ts, label: "heute Nacht"};
  else if (ts >= tS) nacht = {von: um(einst.nacht_start, -1), bis: tS, label: "letzte Nacht"};
  else nacht = {von: um(einst.nacht_start, -1), bis: ts, label: "diese Nacht"};
  return {ts, heute: um(0), tag, nacht};
}
// ---------- Trends (Startseite)
let trendBereich = "30m", trendFeld = "alle", trendCVon = 0, trendCBis = 0;
const TREND_SEK = {"30m": 1800, "1h": 3600, "24h": 86400, "30d": 2592000};
const TREND_NAME = {"30m": "30 Min", "1h": "1 Std", "24h": "24 Std", "30d": "30 Tage", "custom": "Eigener Zeitraum"};
const TREND_FELDER = [
  {id: "temp",     sfx: "T", titel: "Temperatur",       einheit: "°C",   dez: 1, farbe: FARBE.temp,   klasse: "t", w: 1},
  {id: "feuchte",  sfx: "F", titel: "Luftfeuchte",      einheit: "%",    dez: 0, farbe: FARBE.feuchte, klasse: "f", w: 2},
  {id: "abs",      sfx: "A", titel: "Absolute Feuchte", einheit: "g/m³", dez: 1, farbe: FARBE.abs,     klasse: "a", w: "a"},
  {id: "taupunkt", sfx: "D", titel: "Taupunkt",         einheit: "°C",   dez: 1, farbe: "#8b5cf6",     klasse: "d", w: "d"}
];
function trendFenster() {
  const jetzt = Math.floor(Date.now() / 1000);
  if (trendBereich === "custom") {
    if (trendCVon && trendCBis > trendCVon) return {von: trendCVon, bis: trendCBis};
    return {von: jetzt - 86400, bis: jetzt + 60};
  }
  return {von: jetzt - TREND_SEK[trendBereich], bis: jetzt + 60};
}
function trendReihe(f, daten) {
  if (f.w === "a") return daten.map(d => [d[0], absFeuchte(d[1], d[2])]);
  if (f.w === "d") return daten.map(d => [d[0], taupunkt(d[1], d[2])]);
  return daten.map(d => [d[0], d[f.w]]);
}
function trendUebernehmen() {
  const von = new Date($("#trVon").value), bis = new Date($("#trBis").value);
  if (isNaN(von) || isNaN(bis) || bis <= von) return false;
  trendCVon = Math.floor(von.getTime() / 1000); trendCBis = Math.floor(bis.getTime() / 1000);
  return true;
}
async function ladeTrends() {
  const w = trendFenster();
  const zeig = f => trendFeld === "alle" || trendFeld === f;
  setze($("#trN"), "berechne …");
  try {
    const v = await api(`/api/verlauf?von=${w.von}&bis=${w.bis}&punkte=3000`);
    const roh = v.daten || [];
    const gr = gruppenGroesse(v);
    const name = TREND_NAME[trendBereich];
    const mitDatum = trendBereich !== "30m" && trendBereich !== "1h";
    const reihen = TREND_FELDER.map(f => ({
      id: f.id, titel: f.titel, farbe: f.farbe, einheit: f.einheit, dez: f.dez,
      werte: trendReihe(f, roh).filter(d => d[0] >= w.von && d[0] <= w.bis &&
                                            d[1] != null && isFinite(d[1]))
    }));
    let html = "";
    TREND_FELDER.forEach(f => {
      if (!zeig(f.id)) return;
      const sicht = reihen.find(r => r.id === f.id).werte;
      if (sicht.length < 2) {
        html += `<div class="karte stat"><div class="stat-kopf"><h3>${f.titel}</h3>` +
          `<span class="sub">in ${f.einheit} · ${name}</span></div>` +
          `<div class="leer">Keine Messwerte im Zeitraum</div></div>`;
        return;
      }
      const a = sicht[0], b = sicht[sicht.length - 1];
      const d = b[1] - a[1];
      const still = Math.abs(d) < (f.dez ? 0.05 : 0.5);
      const pfeil = still ? "→" : d > 0 ? "↑" : "↓";
      const vz = still ? "" : d > 0 ? "+" : "−";
      html += `<div class="karte stat">
        <div class="stat-kopf"><h3>${f.titel}</h3><span class="sub">in ${f.einheit} · ${name}</span></div>
        <div class="ktab">
          <div class="n">Jetzt</div><div class="v ${f.klasse}">${fmt(b[1], f.dez)}</div>
          <div class="n">Veränderung</div><div class="v">${pfeil} ${vz}${fmt(still ? 0 : Math.abs(d), f.dez)}</div>
          <div class="n">Startwert</div><div class="v">${fmt(a[1], f.dez)}<small>${zk(a[0], mitDatum)}</small></div>
        </div></div>`;
    });
    $("#trStats").innerHTML = html;
    // Zwei Paar-Diagramme: °C-Paar und Feuchte-Paar (relatives Maß)
    const paare = [
      {karte: "#wTr1", canvas: "#cTr1", legende: "#kLegTr1", ids: ["temp", "taupunkt"]},
      {karte: "#wTr2", canvas: "#cTr2", legende: "#kLegTr2", ids: ["feuchte", "abs"]}
    ];
    for (const p of paare) {
      const sr = reihen.filter(r => p.ids.includes(r.id) && zeig(r.id) && r.werte.length >= 2);
      if (!sr.length) {
        $(p.karte).classList.add("verborgen");
        leer($(p.canvas), "Keine Daten im Zeitraum");
        continue;
      }
      $(p.karte).classList.remove("verborgen");
      legende(p.legende, sr);
      paarChart($(p.canvas), sr, w.von, w.bis, gr);
    }
    setze($("#trN"), v.anzahl + " Messwerte");
    setze($("#trHinweis"), v.anzahl
      ? "Veränderung = letzter minus erster Messwert im gewählten Zeitraum · „Verlauf öffnen“ zeigt den gewählten Wert im Detail."
      : "Keine Messwerte im Zeitraum");
  } catch (e) { setze($("#trN"), "Fehler: " + e.message); }
}
segment("#segTrend", "r", r => {
  trendBereich = r;
  $("#trEigen").classList.toggle("verborgen", r !== "custom");
  if (r === "custom" && !$("#trVon").value) {
    const jetzt = new Date();
    $("#trBis").value = lokalIso(jetzt);
    $("#trVon").value = lokalIso(new Date(jetzt.getTime() - 86400000));
    trendUebernehmen();
  }
  ladeTrends();
});
segment("#segTrFeld", "tf", tf => { trendFeld = tf; ladeTrends(); });
$("#trAnwenden").onclick = () => {
  if (!trendUebernehmen()) { setze($("#trN"), "Bitte einen gültigen Zeitraum wählen (von vor bis)."); return; }
  ladeTrends();
};

// Kacheln der Startseite und der Trend-Bereich öffnen direkt den passenden Verlauf
function oeffneVerlauf(f, r) {
  feld = f || "alle";
  $$("#segFeld button").forEach(b => b.classList.toggle("aktiv", b.dataset.f === feld));
  if (r) {
    seite = 0;
    if (r === "custom") { const w = trendFenster(); setzeErwBereich("custom", w.von, w.bis); }
    else setzeErwBereich({"30m": "1h", "1h": "1h", "24h": "24h", "30d": "30d"}[r] || erwBereich);
  }
  location.hash = "#verlauf";
}
$("#trVerlauf").onclick = () => oeffneVerlauf(trendFeld, trendBereich);
$$("#seite-home .hero .karte[data-feld]").forEach(k => {
  k.onclick = () => oeffneVerlauf(k.dataset.feld);
  k.onkeydown = e => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); oeffneVerlauf(k.dataset.feld); }
  };
});

// ---------- Statistiken (eigene Seite)
let erwBereich = "tag", erwTag = "heute", sFeld = "alle", erwCVon = 0, erwCBis = 0;
function erwFenster() {
  const jetzt = Math.floor(Date.now() / 1000);
  if (erwBereich === "custom") {
    if (erwCVon && erwCBis > erwCVon) return {von: erwCVon, bis: erwCBis};
    return {von: jetzt - 86400, bis: jetzt + 60};
  }
  if (erwBereich === "tag") return tagFenster(erwTag, $("#erwDatum").value);
  const f = fenster();
  if (erwBereich === "tagzeit") return {von: f.tag.von, bis: Math.min(f.tag.bis + 60, jetzt + 60)};
  if (erwBereich === "nacht") return {von: f.nacht.von, bis: jetzt + 60};
  const sek = {"1h": 3600, "3h": 3 * 3600, "6h": 21600, "24h": 86400, "3d": 3 * 86400,
               "7d": 604800, "30d": 2592000, "100d": 100 * 86400, "1j": 365 * 86400}[erwBereich];
  if (!sek) return {von: 0, bis: jetzt + 60};
  return {von: jetzt - sek, bis: jetzt + 60};
}
// Ein gemeinsamer Zeitraum für Statistiken und Verlauf: beide Seiten haben
// dieselbe Auswahl und denselben Zustand, ändern also immer auch den anderen.
function setzeErwBereich(b, von, bis) {
  if (b === "custom" && von && bis && bis > von) { erwCVon = von; erwCBis = bis; }
  erwBereich = b;
  $$("#segErw button").forEach(x => x.classList.toggle("aktiv", x.dataset.e === b));
  $$("#segZeitraum button").forEach(x => x.classList.toggle("aktiv", x.dataset.z === b));
  $("#erwTag").classList.toggle("verborgen", b !== "tag");
  $("#erwEigen").classList.toggle("verborgen", b !== "custom");
  $("#vEigen").classList.toggle("verborgen", b !== "custom");
  if (b === "custom") {
    const j = Math.floor(Date.now() / 1000);
    if (!erwCVon || !erwCBis || erwCBis <= erwCVon) { erwCBis = j; erwCVon = j - 86400; }
    $("#erwVon").value = lokalIso(new Date(erwCVon * 1000));
    $("#erwBis").value = lokalIso(new Date(erwCBis * 1000));
    $("#vVon").value = lokalIso(new Date(erwCVon * 1000));
    $("#vBis").value = lokalIso(new Date(erwCBis * 1000));
  }
  setze($("#vZeitraum"), zeitraumText());
}
function zeitraumText() {
  const t = {"1h": "Letzte Stunde", "3h": "Letzte 3 Stunden", "6h": "Letzte 6 Stunden",
             "24h": "Letzte 24 Stunden", "3d": "Letzte 3 Tage",
             "7d": "Letzte 7 Tage", "30d": "Letzte 30 Tage", "100d": "Letzte 100 Tage",
             "1j": "Letztes Jahr", "alles": "Alle Messwerte", "custom": "Eigener Zeitraum",
             "tagzeit": "Tagsüber", "nacht": "Nacht"}[erwBereich];
  if (t) return t;
  if (erwBereich === "tag") {
    const d = erwTag === "datum" ? $("#erwDatum").value : erwTag;
    return "Tag" + (d ? " · " + d : "");
  }
  return "Zeitraum";
}
async function ladeBasis() {
  const w = erwFenster();
  const zeig = f => sFeld === "alle" || sFeld === f;
  const mitDatum = erwBereich !== "tag";
  try {
    const s = await api(`/api/statistik?von=${w.von}&bis=${w.bis}`);
    if (!s || !s.anzahl) {
      $("#erwBasis").innerHTML = '<div class="karte stat"><div class="leer">Keine Messwerte im Zeitraum</div></div>';
      return;
    }
    $("#erwBasis").innerHTML =
      (zeig("temp") ? werteKachel("Temperatur", "°C", s.temp, "t", 1, mitDatum) : "") +
      (zeig("abs") ? werteKachel("Absolute Feuchte", "g/m³", s.absfeuchte, "a", 1, mitDatum, true) : "") +
      (zeig("feuchte") ? werteKachel("Relative Feuchte", "%", s.feuchte, "f", 0, mitDatum) : "") +
      (zeig("taupunkt") ? werteKachel("Taupunkt", "°C", {
        avg: taupunkt(s.temp.avg, s.feuchte.avg),
        min: {wert: taupunkt(s.temp.min.wert, s.feuchte.min.wert), ts: s.temp.min.ts},
        max: {wert: taupunkt(s.temp.max.wert, s.feuchte.max.wert), ts: s.temp.max.ts}
      }, "d", 1, mitDatum) : "");
  } catch (e) {
    $("#erwBasis").innerHTML = '<div class="karte stat"><div class="leer">Fehler: ' + esc(e.message) + "</div></div>";
  }
}
async function ladeErweitert() {
  const w = erwFenster();
  setze($("#erwN"), "berechne …");
  try {
    const s = await api(`/api/erweitert?von=${w.von}&bis=${w.bis}`);
    if (!s || !s.anzahl) {
      $("#erwTab").innerHTML = '<div class="leer" style="grid-column:1/-1">Keine Messwerte im Zeitraum</div>';
      setze($("#erwN"), "");
      return;
    }
    setze($("#erwN"), s.anzahl + " Messwerte");
    const ax = s.absfeuchte;
    const wert = (v, dez, ts) =>
      `<div class="v">${v == null ? "–" : fmt(v, dez)}` +
      (ts ? `<small>${zk(ts, true)}</small>` : "") + `</div>`;
    const zeile = (n, t, f, a, d, tT, fT, aT, dT) =>
      `<div class="zrow"><div class="zn">${n}</div>` +
      `<div class="zv t">${wert(t, 1, tT)}</div>` +
      `<div class="zv f">${wert(f, 1, fT)}</div>` +
      `<div class="zv a">${a == null ? '<span class="grau">–</span>' : wert(a, 1, aT)}</div>` +
      `<div class="zv d">${d == null ? '<span class="grau">–</span>' : wert(d, 1, dT)}</div></div>`;
    $("#erwTab").innerHTML =
      '<div class="zh h"></div><div class="zh">Temperatur <span class="e">°C</span></div>' +
      '<div class="zh">Luftfeuchte <span class="e">%</span></div>' +
      '<div class="zh">Abs. Feuchte <span class="e">g/m³</span></div>' +
      '<div class="zh">Taupunkt <span class="e">°C</span></div>' +
      zeile("Durchschnitt", s.temp.avg, s.feuchte.avg, ax && ax.avg, taupunkt(s.temp.avg, s.feuchte.avg), null, null, null, null) +
      zeile("Median", s.temp.median, s.feuchte.median, null, taupunkt(s.temp.median, s.feuchte.median), null, null, null, null) +
      zeile("Std.-Abweichung", s.temp.std, s.feuchte.std, null, null, null, null, null, null) +
      zeile("Niedrigster", s.temp.min, s.feuchte.min, ax && ax.min, taupunkt(s.temp.min, s.feuchte.min), s.temp.min_ts, s.feuchte.min_ts, ax && ax.min_ts, s.temp.min_ts) +
      zeile("Höchster", s.temp.max, s.feuchte.max, ax && ax.max, taupunkt(s.temp.max, s.feuchte.max), s.temp.max_ts, s.feuchte.max_ts, ax && ax.max_ts, s.temp.max_ts) +
      zeile("Spanne", s.temp.spanne, s.feuchte.spanne, null, null, null, null, null, null);
    const k = $("#erwKarte");
    k.classList.remove("chartRein"); void k.offsetWidth; k.classList.add("chartRein");
  } catch (e) { setze($("#erwN"), "Fehler: " + e.message); }
}
async function ladeStatistikSeite() {
  const w = erwFenster();
  const q = `von=${w.von}&bis=${w.bis}`;
  const zeig = f => sFeld === "alle" || sFeld === f;
  $("#wST").classList.toggle("verborgen", !zeig("temp"));
  $("#wSF").classList.toggle("verborgen", !zeig("feuchte"));
  $("#wSA").classList.toggle("verborgen", !zeig("abs"));
  $("#wSD").classList.toggle("verborgen", !zeig("taupunkt"));
  await ladeBasis();
  await ladeErweitert();
  try {
    const t = await api(`/api/tage?${q}&offset=${TZ}`);
    const tv = w.von ? Math.floor((w.von + TZ) / 86400) : null;
    const tb = Math.floor((w.bis + TZ) / 86400);
    tageChart($("#cST"), t.tage, 2, FARBE.temp, "°C", tv, tb);
    tageChart($("#cSF"), t.tage, 5, FARBE.feuchte, "%", tv, tb);
    tageChart($("#cSA"), absTage(t.tage), 2, FARBE.abs, "g/m³", tv, tb);
    tageChart($("#cSD"), t.tage.map(r => [r[0], r[1], taupunkt(r[2], r[5]), taupunkt(r[3], r[6]), taupunkt(r[4], r[7])]), 2, "#8b5cf6", "°C", tv, tb);
  } catch (e) {
    leer($("#cST"), "Fehler: " + e.message);
    leer($("#cSF"), "Fehler: " + e.message);
    leer($("#cSA"), "Fehler: " + e.message);
    leer($("#cSD"), "Fehler: " + e.message);
  }
  try {
    const v = await api(`/api/verlauf?${q}&punkte=5000`);
    const von = w.von || (v.daten.length ? v.daten[0][0] : w.bis - 3600);
    lueckenChart($("#cSL"), v.daten, von, w.bis, gruppenGroesse(v));
    setze($("#statHinweis"), v.anzahl
      ? v.anzahl + " Messwerte im Zeitraum · dargestellt ist die Zeit ohne Messung"
      : "Keine Messwerte im Zeitraum");
  } catch (e) { setze($("#statHinweis"), "Fehler: " + e.message); }
}
segment("#segErw", "e", e => {
  setzeErwBereich(e);
  ladeStatistikSeite();
});
segment("#segErwTag", "t", t => {
  erwTag = t;
  $("#erwDatum").classList.toggle("verborgen", t !== "datum");
  if (t === "datum" && !$("#erwDatum").value) $("#erwDatum").value = heuteDatum();
  ladeStatistikSeite();
});
$("#erwDatum").onchange = () => { if (erwTag === "datum") ladeStatistikSeite(); };
segment("#segSFeld", "sf", e => { sFeld = e; ladeStatistikSeite(); });
function eigenUebernehmen(vonId, bisId) {
  const von = new Date($(vonId).value), bis = new Date($(bisId).value);
  if (isNaN(von) || isNaN(bis) || bis <= von) return false;
  erwCVon = Math.floor(von.getTime() / 1000); erwCBis = Math.floor(bis.getTime() / 1000);
  return true;
}
$("#erwAnwenden").onclick = () => {
  if (!eigenUebernehmen("#erwVon", "#erwBis")) { setze($("#erwN"), "Bitte einen gültigen Zeitraum wählen (von vor bis)."); return; }
  ladeStatistikSeite();
};
$("#vAnwenden").onclick = () => {
  if (!eigenUebernehmen("#vVon", "#vBis")) { setze($("#hinweis"), "Bitte einen gültigen Zeitraum wählen (von vor bis)."); return; }
  setzeErwBereich("custom");
  seite = 0;
  ladeV();
};
$("#ansichten").onclick = e => {
  const b = e.target.closest("button"); if (!b) return;
  vAnsicht = b.dataset.ans; seite = 0;
  setzeErwBereich(b.dataset.b);
  $$("#segAnsicht button").forEach(x => x.classList.toggle("aktiv", x.dataset.v === vAnsicht));
  location.hash = "#verlauf";
};

// ---------- Verlauf / Histogramm
function zp() { const w = erwFenster(); return `von=${w.von}&bis=${w.bis}`; }
function fensterGrenzen() {
  const w = erwFenster();
  return w.von ? [w.von, w.bis] : null;      // 0 = alles: die Achse folgt den Daten
}
function paarReihen(daten) {
  return [
    {id: "temp",     titel: "Temperatur",       farbe: FARBE.temp,   einheit: "°C",   dez: 1, werte: daten.map(d => [d[0], d[1]])},
    {id: "feuchte",  titel: "Luftfeuchte",      farbe: FARBE.feuchte, einheit: "%",   dez: 0, werte: daten.map(d => [d[0], d[2]])},
    {id: "abs",      titel: "Absolute Feuchte", farbe: FARBE.abs,     einheit: "g/m³", dez: 1, werte: daten.map(d => [d[0], absFeuchte(d[1], d[2])])},
    {id: "taupunkt", titel: "Taupunkt",         farbe: "#8b5cf6",     einheit: "°C",   dez: 1, werte: daten.map(d => [d[0], taupunkt(d[1], d[2])])}
  ];
}
function legende(sel, reihen) {
  $(sel).innerHTML = reihen.map(r => {
    let zuletzt = null;
    for (let i = r.werte.length - 1; i >= 0; i--)
      if (r.werte[i][1] != null && isFinite(r.werte[i][1])) { zuletzt = r.werte[i]; break; }
    return `<span class="kleg"><i style="background:${r.farbe}"></i>${r.titel} ` +
      (zuletzt ? fmt(zuletzt[1], r.dez) + " " + r.einheit : "–") + "</span>";
  }).join("");
}
async function ladeV() {
  const q = zp();
  const tab = vAnsicht === "tabelle";
  const zeig = f => feld === "alle" || feld === f;
  const kombi = feld === "alle" && vAnsicht === "verlauf";
  $("#klassen").classList.toggle("verborgen", vAnsicht !== "verteilung");
  $("#segFeld").classList.toggle("verborgen", tab);
  $("#diagramme").classList.toggle("verborgen", tab);
  $("#tabelleBox").classList.toggle("verborgen", !tab);
  $("#wP1").classList.toggle("verborgen", !kombi);
  $("#wP2").classList.toggle("verborgen", !kombi);
  $("#wP3").classList.toggle("verborgen", !kombi);
  $("#wT").classList.toggle("verborgen", !zeig("temp") || kombi);
  $("#wF").classList.toggle("verborgen", !zeig("feuchte") || kombi);
  $("#wA").classList.toggle("verborgen", !zeig("abs") || kombi);
  $("#wD").classList.toggle("verborgen", !zeig("taupunkt") || kombi);
  setze($("#vZeitraum"), zeitraumText());
  try {
    if (tab) await ladeTabelle(q);
    else if (vAnsicht === "verlauf") {
      const v = await api("/api/verlauf?" + q);
      const g = fensterGrenzen();
      const gr = gruppenGroesse(v);
      const g0 = g ? g[0] : null, g1 = g ? g[1] : null;
      if (kombi) {
        const reihen = paarReihen(v.daten);
        const p1 = reihen.filter(r => r.id === "temp" || r.id === "taupunkt");
        const p2 = reihen.filter(r => r.id === "abs");
        const p3 = reihen.filter(r => r.id === "feuchte");
        legende("#kLeg1", p1);
        legende("#kLeg2", p2);
        legende("#kLeg3", p3);
        paarChart($("#cP1"), p1, g0, g1, gr);
        paarChart($("#cP2"), p2, g0, g1, gr);
        paarChart($("#cP3"), p3, g0, g1, gr);
      } else {
        linienChart($("#cT"), v.daten, 1, FARBE.temp, "°C", g0, g1, gr);
        linienChart($("#cF"), v.daten, 2, FARBE.feuchte, "%", g0, g1, gr);
        linienChart($("#cA"), v.daten.map(d => [d[0], absFeuchte(d[1], d[2])]), 1,
                    FARBE.abs, "g/m³", g0, g1, gr);
        linienChart($("#cD"), v.daten.map(d => [d[0], taupunkt(d[1], d[2])]), 1,
                    "#8b5cf6", "°C", g0, g1, gr);
      }
      setze($("#hinweis"), v.anzahl + " Messwerte" +
        (kombi ? " · 3 Diagramme: Temperatur & Taupunkt, Absolute Feuchte, Relative Feuchte" : "") +
        (v.gemittelt ? " (zur Darstellung zu Gruppen zusammengefasst)" : ""));
    } else if (vAnsicht === "verteilung") {
      const kl = $("#klassen").value;
      const [h1, h2, h3, h4] = await Promise.all([
        api(`/api/histogramm?${q}&feld=temp&klassen=${kl}`),
        api(`/api/histogramm?${q}&feld=feuchte&klassen=${kl}`),
        api(`/api/histogramm?${q}&feld=abs&klassen=${kl}`),
        api(`/api/histogramm?${q}&feld=taupunkt&klassen=${kl}`)]);
      balkenChart($("#cT"), h1.klassen, FARBE.temp, "°C");
      balkenChart($("#cF"), h2.klassen, FARBE.feuchte, "%");
      balkenChart($("#cA"), h3.klassen, FARBE.abs, "g/m³");
      balkenChart($("#cD"), h4.klassen, "#8b5cf6", "°C");
      setze($("#hinweis"), h1.anzahl + " Messwerte · Balkenhöhe = Anzahl der Messungen im jeweiligen Wertebereich");
    } else if (vAnsicht === "tage") {
      const t = await api(`/api/tage?${q}&offset=${TZ}`);
      const g = fensterGrenzen();
      const tv = g ? Math.floor((g[0] + TZ) / 86400) : null;
      const tb = g ? Math.floor((g[1] + TZ) / 86400) : null;
      tageChart($("#cT"), t.tage, 2, FARBE.temp, "°C", tv, tb);
      tageChart($("#cF"), t.tage, 5, FARBE.feuchte, "%", tv, tb);
      tageChart($("#cA"), absTage(t.tage), 2, FARBE.abs, "g/m³", tv, tb);
      tageChart($("#cD"), t.tage.map(r => [r[0], r[1], taupunkt(r[2], r[5]), taupunkt(r[3], r[6]), taupunkt(r[4], r[7])]), 2, "#8b5cf6", "°C", tv, tb);
      setze($("#hinweis"), t.tage.length + " Tage · Balken = niedrigster bis höchster Wert des Tages, weißer Strich = Durchschnitt");
    }
  } catch (e) { setze($("#hinweis"), "Fehler: " + e.message); }
}
let tabQ = "", tabSeite = 0, tabEnde = false, tabLdt = false, tabNr = 0, tabAnz = 0;
async function ladeTabelle(q) {
  tabQ = q; tabSeite = 0; tabEnde = false; tabAnz = 0;
  const ich = ++tabNr;
  $("#tbody").innerHTML = '<tr><td colspan="4" class="grau">Lade Messwerte …</td></tr>';
  $("#hinweis").classList.remove("melde");
  $("#hinweis").textContent = "";
  await tabSeiteLaden(ich);
}
async function tabSeiteLaden(ich) {
  if (tabLdt || tabEnde || ich !== tabNr) return;
  tabLdt = true;
  let fertig = false;
  try {
    const t = await api(`/api/tabelle?${tabQ}&seite=${tabSeite}`);
    if (ich !== tabNr) return;
    const alt = $("#tbody").querySelector("td[colspan]");
    if (alt) alt.closest("tr").remove();
    $("#tbody").insertAdjacentHTML("beforeend",
      t.zeilen.map(z => `<tr><td>${zeit(z[0])}</td><td>${fmt(z[1], 2)} °C</td><td>${fmt(z[2], 2)} %</td><td>${fmt(absFeuchte(z[1], z[2]), 1)} g/m³</td><td>${fmt(taupunkt(z[1], z[2]), 1)} °C</td></tr>`).join(""));
    tabAnz += t.zeilen.length;
    tabEnde = !t.zeilen.length || t.zeilen.length < t.pro_seite;
    tabSeite++;
    if (!tabAnz) $("#tbody").innerHTML = '<tr><td colspan="5" class="grau">Keine Messwerte im Zeitraum.</td></tr>';
    setze($("#seitenInfo"), t.anzahl ? `${tabAnz} von ${t.anzahl} Messwerten` : "");
    fertig = true;
  } catch (e) {
    if (ich === tabNr) setze($("#seitenInfo"), "Fehler: " + e.message);
  } finally { tabLdt = false; }
  if (fertig && !tabEnde && document.documentElement.scrollHeight <= window.innerHeight + 150)
    tabSeiteLaden(ich);
}
window.addEventListener("scroll", () => {
  if ($("#tabelleBox").classList.contains("verborgen")) return;
  if (window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 700)
    tabSeiteLaden(tabNr);
});
function segment(id, attr, fn) {
  $(id).onclick = e => {
    const b = e.target.closest("button"); if (!b) return;
    $$(id + " button").forEach(x => x.classList.toggle("aktiv", x === b));
    fn(b.dataset[attr]);
    animiere("#diagramme .chartkarte");
  };
}
const lokalIso = d => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
// 100 Tage, 1 Jahr und Alles gibt es nur in der Ansicht "Tage" – dort sind
// auch große Zeiträume sinnvoll dargestellt.
function langeZeitraeumeZeigen() {
  const lang = vAnsicht === "tage";
  $$("#segZeitraum button[data-lang]").forEach(b => b.classList.toggle("verborgen", !lang));
}
segment("#segAnsicht", "v", v => { vAnsicht = v; seite = 0; langeZeitraeumeZeigen(); ladeV(); });
langeZeitraeumeZeigen();
segment("#segFeld", "f", f => { feld = f; ladeV(); });
segment("#segZeitraum", "z", z => { setzeErwBereich(z); seite = 0; ladeV(); });
$("#klassen").onchange = ladeV;
let csvModus = "alles";
segment("#segCsv", "c", c => {
  csvModus = c;
  $("#csvZeitraum").classList.toggle("verborgen", c !== "zeitraum");
  if (c === "zeitraum" && !$("#csvVon").value) {
    const jetzt = new Date();
    $("#csvBis").value = lokalIso(jetzt);
    $("#csvVon").value = lokalIso(new Date(jetzt.getTime() - 86400000));
  }
});
$("#csv").onclick = () => {
  if (csvModus === "zeitraum") {
    const von = new Date($("#csvVon").value), bis = new Date($("#csvBis").value);
    if (isNaN(von) || isNaN(bis) || bis <= von) {
      setze($("#seitenInfo"), "Bitte einen gültigen Zeitraum wählen (von vor bis).");
      return;
    }
    location.href = `/api/export.csv?von=${Math.floor(von.getTime() / 1000)}&bis=${Math.floor(bis.getTime() / 1000)}`;
  } else {
    location.href = "/api/export.csv?bereich=alles";
  }
};

// ---------- Lüftungsassistent
// Die Lüftungsseite zeigt immer alle erkannten Lüftungen – keine Zeitraum-Auswahl.
const LUEFT_BEWERTUNG = {
  "effektiv": ["gut", "effektiv"],
  "zu kurz": ["mittel", "zu kurz"],
  "zu lang": ["schlecht", "zu lang"],
  "schwach": ["mittel", "kaum Wirkung"]
};
function minText(sek) {
  const m = Math.round(sek / 60);
  if (m < 60) return m + " Min";
  const h = Math.floor(m / 60), r = m % 60;
  return h + " Std" + (r ? " " + r + " Min" : "");
}
function lueftBannerZeigen(prefix, s) {
  const b = $(prefix === "lb" ? "#lueftBanner" : "#lueftStBanner");
  if (s.phase === "fertig" || s.phase === "lueftung") {
    b.classList.remove("verborgen");
    b.classList.toggle("schliessen", s.phase === "fertig");
    setze($("#" + prefix + "Titel"), s.phase === "fertig"
      ? "Fenster jetzt schließen"
      : "Fenster offen – es wird gerade gelüftet");
    const fall = fmt(s.abfall, 1);
    const temp = s.temp_delta < -0.2 ? ` · ${fmt(s.temp_delta, 1)} °C kälter` : "";
    setze($("#" + prefix + "Detail"), s.phase === "fertig"
      ? `Seit ${uhr(s.start)} ist die absolute Feuchte von ${fmt(s.abs_von, 1)} auf ` +
        `${fmt(s.abs_bis, 1)} g/m³ gefallen (−${fall} g/m³) und stabilisiert sich${temp}.`
      : `Seit ${uhr(s.start)} sinkt die absolute Feuchte: ${fmt(s.abs_von, 1)} → ` +
        `${fmt(s.abs_bis, 1)} g/m³${temp}. Der Hinweis erscheint, sobald die Feuchte steht.`);
  } else {
    b.classList.add("verborgen");
  }
}
async function ladeLueftHinweis() {
  try {
    const l = await api("/api/lueften?bereich=24h");
    lueftBannerZeigen("lb", l.status || {phase: "ruhe"});
  } catch (e) { $("#lueftBanner").classList.add("verborgen"); }
}
function lueftKarte(e) {
  const chip = LUEFT_BEWERTUNG[e.bewertung] || ["mittel", e.bewertung || "–"];
  const erhol = e.temp_erholung == null ? "–"
    : (Math.abs(e.temp_erholung) < 0.05 ? "±0,0" : (e.temp_erholung > 0 ? "+" : "") + fmt(e.temp_erholung, 1)) + " °C";
  const erholSub = e.temp_erholung == null
    ? (e.aktiv ? "Lüftung läuft noch" : "keine Daten nach dem Lüften")
    : `in ${minText(e.erholung_dauer)} nach dem Lüften`;
  return `<div class="karte stat lueftKarte" tabindex="0" role="button" title="Details zu dieser Lüftung öffnen">
    <div class="stat-kopf"><h3>${zk(e.start, true)} – ${uhr(e.ende)}</h3><span class="chip ${chip[0]}">${chip[1]}</span></div>
    <div class="ktab">
      <div class="n">Dauer</div><div class="v">${minText(e.dauer)}${e.aktiv ? ' <span class="grau">läuft</span>' : ""}</div>
      <div class="n">Absolute Feuchte</div><div class="v a">${fmt(e.abs_von, 1)} → ${fmt(e.abs_bis, 1)}<small>${fmt(-e.abfall, 1)} g/m³ weniger</small></div>
      <div class="n">Temperatur</div><div class="v t">${fmt(e.temp_von, 1)} → ${fmt(e.temp_bis, 1)}<small>${fmt(e.temp_delta, 1)} °C</small></div>
      <div class="n">Erholung</div><div class="v t">${erhol}<small>${erholSub}</small></div>
    </div></div>`;
}

// Details zu einer erkannten Lüftung in einem Dialog anzeigen
function lueftDetails(e) {
  if (!e) return;
  const chip = LUEFT_BEWERTUNG[e.bewertung] || ["mittel", e.bewertung || "–"];
  setze($("#lueftDetailTitel"), `Lüftung am ${zk(e.start, true)}`);
  setze($("#lueftDetailKopf"),
    `${uhr(e.start)} – ${uhr(e.ende)} Uhr · ${minText(e.dauer)} · ` +
    (e.aktiv ? "läuft noch" : "beendet"));
  const erhol = e.temp_erholung == null
    ? (e.aktiv ? "noch keine Daten" : "keine Daten nach dem Lüften")
    : (Math.abs(e.temp_erholung) < 0.05 ? "±0,0"
        : (e.temp_erholung > 0 ? "+" : "") + fmt(e.temp_erholung, 1)) + " °C" +
      (e.erholung_dauer != null ? ` in ${minText(e.erholung_dauer)}` : "");
  $("#lueftDetailWerte").innerHTML =
    `<div class="n">Bewertung</div><div class="v"><span class="chip ${chip[0]}">${chip[1]}</span></div>` +
    `<div class="n">Dauer</div><div class="v">${minText(e.dauer)}${e.aktiv ? " (läuft)" : ""}</div>` +
    `<div class="n">Absolute Feuchte</div><div class="v a">${fmt(e.abs_von, 1)} → ${fmt(e.abs_bis, 1)} g/m³` +
      `<small>${fmt(e.abfall, 1)} g/m³ weniger</small></div>` +
    `<div class="n">Temperatur</div><div class="v t">${fmt(e.temp_von, 1)} → ${fmt(e.temp_bis, 1)} °C` +
      `<small>${fmt(e.temp_delta, 1)} °C Veränderung</small></div>` +
    `<div class="n">Erholung danach</div><div class="v t">${erhol}</div>`;
  setze($("#lueftDetailGrund"),
    "Erkannt am deutlichen Abfall der absoluten Luftfeuchte und der Temperatur innerhalb von " +
    "10 Minuten (Standard: mindestens 0,8 g/m³ und 0,8 °C). Beendet, wenn die Feuchte " +
    "5 Minuten nicht mehr nennenswert sinkt. Die Schwellen sind unter " +
    "„Einstellungen → Lüftungsassistent“ einstellbar.");
  $("#lueftModal").hidden = false;
}
$("#lueftDetailSchliessen").onclick = () => { $("#lueftModal").hidden = true; };
$("#lueftModal").onclick = ev => { if (ev.target.id === "lueftModal") $("#lueftModal").hidden = true; };
document.addEventListener("keydown", ev => {
  if (ev.key === "Escape") $("#lueftModal").hidden = true;
});

function lueftStatKarte(titel, wert, einheit, sub) {
  return `<div class="karte stat"><div class="stat-kopf"><h3>${titel}</h3>${sub ? `<span class="sub">${sub}</span>` : ""}</div>
    <div class="lueftZahl"><span class="zahl">${wert}</span>${einheit ? `<span class="einheit">${einheit}</span>` : ""}</div></div>`;
}
async function ladeLueften() {
  const jetzt = Math.floor(Date.now() / 1000);
  setze($("#lueftHinweis"), "Lüftungen werden analysiert …");
  try {
    const l = await api(`/api/lueften?von=0&bis=${jetzt + 60}`);
    lueftBannerZeigen("lueftSt", l.status || {phase: "ruhe"});
    const u = l.uebersicht || {};
    $("#lueftStats").innerHTML =
      (u.letzte_ts ? lueftStatKarte("Letzte Lüftung", zk(u.letzte_ts, true), "", `Beginn · vor ${minText(jetzt - u.letzte_ts)}`) : "") +
      (u.anzahl ? lueftStatKarte("Lüftungen", u.anzahl, u.anzahl === 1 ? "Lüftung" : "Lüftungen", "insgesamt") : "") +
      (u.dauer_avg != null ? lueftStatKarte("Ø Dauer", minText(u.dauer_avg), "", u.effektiv_quote != null ? `Ø Abfall ${fmt(u.abfall_avg, 1)} g/m³` : "") : "") +
      (u.effektiv_quote != null ? lueftStatKarte("Effektiv", fmt(u.effektiv_quote, 0), "%", `${u.effektiv} von ${u.anzahl} als effektiv eingestuft`) : "") +
      (u.temp_avg != null ? lueftStatKarte("Ø Temperaturverlust", fmt(u.temp_avg, 1), "°C", "während des Lüftens") : "") +
      (u.erholung_avg != null ? lueftStatKarte("Ø Erholung", (Math.abs(u.erholung_avg) < 0.05 ? "±0,0" : (u.erholung_avg > 0 ? "+" : "") + fmt(u.erholung_avg, 1)), "°C", "danach in bis zu 30 Min") : "");
    $("#lueftStats").classList.toggle("verborgen", !u.anzahl && !u.letzte_ts);
    const liste = l.ereignisse || [];
    // Nach Tagen gruppieren: kleine Zwischenüberschrift vor dem ersten Ereignis eines Tages
    let html = "", letzterTag = null;
    const heute = new Date(); heute.setHours(0, 0, 0, 0);
    const gestern = new Date(heute); gestern.setDate(gestern.getDate() - 1);
    for (const e of liste) {
      const d = new Date(e.start * 1000); d.setHours(0, 0, 0, 0);
      if (d.getTime() !== letzterTag) {
        letzterTag = d.getTime();
        const label = d.getTime() === heute.getTime() ? "Heute"
          : d.getTime() === gestern.getTime() ? "Gestern"
          : d.toLocaleDateString("de-DE", {weekday: "short", day: "2-digit", month: "2-digit", year: "numeric"});
        html += `<div class="tagTitel">${label}</div>`;
      }
      html += lueftKarte(e);
    }
    $("#lueftListe").innerHTML = liste.length
      ? html
      : '<div class="karte stat"><div class="leer">Es wurde noch keine Lüftung erkannt. ' +
        'Erkannt werden deutliche Abfälle der absoluten Luftfeuchte – die Einstellungen dazu stehen unter „Einstellungen → Lüftungsassistent“.</div></div>';
    $$("#lueftListe .lueftKarte").forEach((k, i) => {
      k.onclick = () => lueftDetails(liste[i]);
      k.onkeydown = ev => {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          lueftDetails(liste[i]);
        }
      };
    });
    setze($("#lueftHinweis"), liste.length
      ? `${liste.length} ${liste.length === 1 ? "Lüftung" : "Lüftungen"} erkannt · Erkennung über die absolute Luftfeuchte (g/m³)`
      : "");
  } catch (e) { setze($("#lueftHinweis"), "Fehler: " + e.message); }
}


// ---------- Einstellungen
const stunden = [...Array(24).keys()].map(h => `<option value="${h}">${pad2(h)}:00 Uhr</option>`).join("");
$("#tagStart").innerHTML = stunden; $("#nachtStart").innerHTML = stunden;
const ZEITZONEN = ["Europe/Berlin", "Europe/Vienna", "Europe/Zurich", "Europe/London", "Europe/Dublin",
  "Europe/Paris", "Europe/Amsterdam", "Europe/Brussels", "Europe/Copenhagen", "Europe/Oslo",
  "Europe/Stockholm", "Europe/Helsinki", "Europe/Madrid", "Europe/Rome", "Europe/Lisbon",
  "Europe/Prague", "Europe/Warsaw", "Europe/Budapest", "Europe/Athens", "Europe/Bucharest",
  "Europe/Kyiv", "Europe/Istanbul", "Europe/Moscow", "UTC", "America/New_York", "America/Chicago",
  "America/Denver", "America/Los_Angeles", "America/Toronto", "America/Mexico_City", "America/Sao_Paulo",
  "Asia/Dubai", "Asia/Kolkata", "Asia/Bangkok", "Asia/Singapore", "Asia/Hong_Kong", "Asia/Shanghai",
  "Asia/Tokyo", "Asia/Seoul", "Australia/Perth", "Australia/Sydney", "Pacific/Auckland",
  "Africa/Cairo", "Africa/Johannesburg", "Africa/Lagos"];
$("#zeitzone").innerHTML = ZEITZONEN.map(z => `<option value="${z}">${z}</option>`).join("");
function zeitzoneSetzen(name) {
  const sel = $("#zeitzone");
  if (name && ![...sel.options].some(o => o.value === name))
    sel.insertAdjacentHTML("beforeend", `<option value="${name}">${name}</option>`);
  sel.value = name || "Europe/Berlin";
}
async function ladeZeitStatus() {
  try {
    const z = await api("/api/zeit");
    setze($("#zeitStatus"), z.synchronisiert
      ? `Abgeglichen mit ${z.quelle} · ${z.lokal} (${z.zeitzone}) · Differenz zur Systemuhr ${z.offset >= 0 ? "+" : ""}${fmt(z.offset, 1)} s`
      : `Noch kein Abgleich${z.fehler ? ": " + z.fehler : ""}`);
  } catch (e) { setze($("#zeitStatus"), "Fehler: " + e.message); }
}
$("#zeitSync").onclick = async () => {
  setze($("#zeitStatus"), "Frage Zeitserver …");
  try {
    const z = await api("/api/zeit/sync", {method: "POST"});
    setze($("#zeitStatus"), z.synchronisiert
      ? `Abgeglichen mit ${z.quelle} · ${z.lokal} (${z.zeitzone}) · Differenz zur Systemuhr ${z.offset >= 0 ? "+" : ""}${fmt(z.offset, 1)} s`
      : `Kein Zeitserver erreichbar${z.fehler ? ": " + z.fehler : ""}`);
  } catch (e) { setze($("#zeitStatus"), "Fehler: " + e.message); }
};
$("#lueftScan").onclick = async () => {
  setze($("#lueftScanStatus"), "Scanne alle Messwerte …");
  try {
    const r = await api("/api/lueften/scannen", {method: "POST"});
    setze($("#lueftScanStatus"), `${r.anzahl} Lüftungen in ${r.geprueft} Messwerten gefunden` +
      (r.effektiv != null ? ` (${r.effektiv} effektiv)` : "") +
      (r.letzte_ts ? ` · letzte: ${zk(r.letzte_ts, true)}` : ""));
  } catch (e) { setze($("#lueftScanStatus"), "Fehler: " + e.message); }
};
async function ladeEinstellungen() {
  try {
    einst = await api("/api/einstellungen");
    const einheit = einst.intervall % 3600 === 0 ? 3600 : einst.intervall % 60 === 0 ? 60 : 1;
    $("#intEinheit").value = einheit;
    $("#intWert").value = einst.intervall / einheit;
    $("#offset").value = einst.temp_offset;
    $("#tagStart").value = einst.tag_start;
    $("#nachtStart").value = einst.nacht_start;
    zeitzoneSetzen(einst.zeitzone);
    ladeZeitStatus();
    $("#luefSchwelle").value = einst.lueften_schwelle ?? 65;
    $("#luefZiel").value = einst.lueften_ziel ?? 50;
    $("#lueftAbfall").value = einst.lueft_min_abfall ?? 0.8;
    $("#lueftTemp").value = einst.lueft_min_temp ?? 0.8;
    $("#lueftStabil").value = einst.lueft_stabil_min ?? 5;
    $("#lueftMinDauer").value = einst.lueft_min_dauer ?? 5;
    $("#lueftMaxDauer").value = einst.lueft_max_dauer ?? 45;
    displaySeiten = Array.isArray(einst.display_seiten) && einst.display_seiten.length
      ? einst.display_seiten.slice()
      : DISP_SEITEN.map(s => s[0]);
    $("#dispIntervall").value = Math.round(einst.display_intervall ?? 5);
    dispRendern();
    lcdStatusLaden();
    ladeEnv();
    const anzahl = (einst.ntfy_regeln || []).length;
    $("#ntfyKurz").textContent = anzahl
      ? ` ${anzahl} ${anzahl === 1 ? "Regel" : "Regeln"} aktiv.`
      : " Noch keine Regel angelegt.";
    setze($("#meldung"), "");
  } catch (e) { setze($("#meldung"), "Fehler: " + e.message); }
}

// ---------- API-Schlüssel (.env)
async function ladeEnv() {
  try {
    const d = await api("/api/env");
    $("#infoBasis").textContent = d.basis || "–";
    $("#infoDb").textContent = d.db_pfad || "–";
    $("#infoEnv").textContent = d.env_pfad || "–";
    $("#envStatus").textContent = d.ntfy_token_gesetzt
      ? "ntfy-Token ist gesetzt. Neuen Wert eingeben und speichern, um ihn zu ändern; leer speichern löscht ihn."
      : "Kein ntfy-Token gesetzt (nur nötig für geschützte ntfy-Themen).";
  } catch (e) { setze($("#envMeldung"), "Fehler: " + e.message); }
}
$("#envSpeichern").onclick = async () => {
  try {
    const d = await api("/api/env", {
      method: "POST",
      body: JSON.stringify({ntfy_token: $("#envNtfyToken").value.trim()})
    });
    $("#envNtfyToken").value = "";
    $("#envStatus").textContent = d.ntfy_token_gesetzt
      ? "ntfy-Token ist gesetzt. Neuen Wert eingeben und speichern, um ihn zu ändern; leer speichern löscht ihn."
      : "Kein ntfy-Token gesetzt (nur nötig für geschützte ntfy-Themen).";
    setze($("#envMeldung"), d.ntfy_token_gesetzt ? "Gespeichert in .env." : "Token entfernt.");
  } catch (e) { setze($("#envMeldung"), "Fehler: " + e.message); }
};

// ---------- Display (OLED, display.py)
const DISP_SEITEN = [
  ["werte", "Umweltwerte (Temperatur, Luftfeuchte, absolute Feuchte)"],
  ["empfehlung", "Lüftungsempfehlung (Taupunkt-Vergleich innen / außen)"],
  ["system", "System-Auslastung (CPU, RAM, SD-Karte)"],
  ["trends", "Trends (Pfeile für Temperatur und Feuchte)"],
];
let displaySeiten = [];
function dispRendern() {
  const drin = DISP_SEITEN.filter(([id]) => displaySeiten.includes(id));
  const draussen = DISP_SEITEN.filter(([id]) => !displaySeiten.includes(id));
  const reihe = (id, name, i, an) => `
    <div class="reihe" data-id="${id}">
      <label class="schalter"><input type="checkbox"${an ? " checked" : ""}> an</label>
      <span class="grau">${i == null ? "" : (i + 1) + ". "}${esc(name)}</span>
      ${an ? `<button class="sekundaer" data-a="hoch" title="Nach oben">↑</button>
      <button class="sekundaer" data-a="runter" title="Nach unten">↓</button>` : ""}
    </div>`;
  $("#dispSeiten").innerHTML =
    drin.map(([id, name], i) => reihe(id, name, i, true)).join("") +
    draussen.map(([id, name]) => reihe(id, name, null, false)).join("");
}
$("#dispSeiten").onclick = e => {
  const zeile = e.target.closest("[data-id]");
  if (!zeile) return;
  const id = zeile.dataset.id;
  if (e.target.matches('input[type="checkbox"]')) {
    if (e.target.checked) {
      if (!displaySeiten.includes(id)) displaySeiten.push(id);
    } else {
      displaySeiten = displaySeiten.filter(x => x !== id);
    }
    dispRendern();
  } else if (e.target.dataset.a === "hoch" || e.target.dataset.a === "runter") {
    const i = displaySeiten.indexOf(id);
    const j = i + (e.target.dataset.a === "hoch" ? -1 : 1);
    if (i >= 0 && j >= 0 && j < displaySeiten.length) {
      [displaySeiten[i], displaySeiten[j]] = [displaySeiten[j], displaySeiten[i]];
      dispRendern();
    }
  }
};
$("#dispSpeichern").onclick = async () => {
  try {
    const iv = Math.round(+$("#dispIntervall").value);
    if (!isFinite(iv) || iv < 2 || iv > 3600)
      throw new Error("Intervall muss zwischen 2 und 3600 Sekunden liegen");
    einst = await api("/api/einstellungen", {
      method: "POST",
      body: JSON.stringify({display_seiten: displaySeiten, display_intervall: iv})
    });
    displaySeiten = einst.display_seiten.slice();
    $("#dispIntervall").value = Math.round(einst.display_intervall);
    dispRendern();
    setze($("#dispMeldung"), "Gespeichert – das Display übernimmt sofort.");
  } catch (e) { setze($("#dispMeldung"), "Fehler: " + e.message); }
};

// ---------- LCD am Arduino (eigene Seite: Vorlagen-Editor, Vorschau, Steuerung)
const LCD_BLOECKE_JS = __LCD_BLOECKE__;
const LCD_NAME = Object.fromEntries(LCD_BLOECKE_JS);
const lcd16 = s => (s || "").padEnd(16).slice(0, 16);
let lcdLaeuft = false;
let lcdWerte = {};
let lcdBefehle = {};
let lcdKonfig = {seiten: [["", ""], ["", ""], ["", ""]], wechsel: "button", iv: 60,
                 backlight: 1, schlafAn: "22:00", schlafAus: "07:00",
                 schlafAusAn: false, schlaflicht: "aus",
                 syncIv: 300, zeitSync: 7200};
let lcdFokusFeld = null;  // letztes fokussiertes Vorlagen-Feld (für Variablen-Klick)

// Vorlage rendern: {var} durch Werte ersetzen; `kuerzen=false` für Längenprüfung
function lcdRendern(vorlage, kuerzen = true) {
  const s = String(vorlage || "").replace(/\{([a-zA-Z_]+)\}/g,
    (_, name) => LCD_NAME[name.toLowerCase()] ? (lcdWerte[name.toLowerCase()] || "") : "");
  return kuerzen ? lcd16(s) : s;
}

function lcdLaden(einst, werte, befehle) {
  const k = einst.lcd_seiten;
  lcdKonfig.seiten = [0, 1, 2].map(i => {
    const seite = (Array.isArray(k) && Array.isArray(k[i])) ? k[i] : [];
    return [0, 1].map(j => typeof seite[j] === "string" ? seite[j] : "");
  });
  lcdKonfig.wechsel = einst.lcd_wechsel === "auto" ? "auto" : "button";
  lcdKonfig.iv = Math.round(+einst.lcd_iv || 60);  // intern Sekunden
  lcdKonfig.backlight = (einst.lcd_backlight == null ? 1 : +einst.lcd_backlight) ? 1 : 0;
  lcdKonfig.schlafAn = einst.lcd_schlaf_an || "22:00";
  lcdKonfig.schlafAus = einst.lcd_schlaf_aus || "07:00";
  lcdKonfig.schlafAusAn = !einst.lcd_schlaf_an;
  lcdKonfig.schlaflicht = einst.lcd_schlaflicht === "an" ? "an" : "aus";
  lcdKonfig.syncIv = Math.round(+einst.lcd_sync_iv || 300);
  lcdKonfig.zeitSync = Math.round(+einst.lcd_zeit_sync || 7200);
  if (werte) lcdWerte = werte;
  if (befehle) lcdBefehle = befehle;
  $$('input[name="lcdWechsel"]').forEach(r => r.checked = r.value === lcdKonfig.wechsel);
  $$('input[name="lcdSchlafLicht"]').forEach(r => r.checked = r.value === lcdKonfig.schlaflicht);
  $("#lcdIv").value = Math.max(1, Math.round(lcdKonfig.iv / 60));  // Anzeige in Minuten
  $("#lcdIv").disabled = lcdKonfig.wechsel !== "auto";
  // Button zeigt den tatsächlichen Lichtzustand (im Schlaf: lcdBefehle.bl)
  const blIst = lcdBefehle.bl != null ? lcdBefehle.bl : lcdKonfig.backlight;
  $("#lcdBacklight").textContent = "Backlight: " + (blIst ? "an" : "aus");
  $("#lcdSchlafAn").value = lcdKonfig.schlafAn;
  $("#lcdSchlafAus").value = lcdKonfig.schlafAus;
  $("#lcdSchlafAusAn").checked = lcdKonfig.schlafAusAn;
  $("#lcdSchlafAn").disabled = lcdKonfig.schlafAusAn;
  $("#lcdSchlafAus").disabled = lcdKonfig.schlafAusAn;
  $("#lcdSyncIv").value = lcdKonfig.syncIv;
  $("#lcdZeitSync").value = lcdKonfig.zeitSync;
  lcdBacklightState();
  lcdAllesRendern();
}

// Backlight-Schalter: funktioniert immer – auch im Schlafmodus
// (dort weckt „an“ für 15 s, „aus“ schaltet sofort aus)
function lcdBacklightState() {
  // Button bleibt immer aktiv; Titel-Hinweis bei Schlafmodus
  const schlaf = !!lcdBefehle.schlaf;
  $("#lcdBacklight").title = schlaf
    ? "Im Schlafmodus: „an“ weckt für 15 s, „aus“ schaltet sofort aus" : "";
}

function lcdVorschauBauen() {
  const schlafDunkel = !!lcdBefehle.schlaf && !lcdBefehle.bl;
  if (schlafDunkel) {
    $("#lcdPreviews").innerHTML =
      `<div class="lcdGeraet"><div class="lcdScreen los">` +
      `${esc(lcd16(":-) Schlafen") + "\n" + lcd16(lcdBefehle.zeit || ""))}</div>` +
      `<div class="lcdNr">Schlafmodus</div></div>`;
    return;
  }
  $("#lcdPreviews").innerHTML = lcdKonfig.seiten.map((seite, i) => {
    const z0 = lcdRendern(seite[0]);
    const z1 = lcdRendern(seite[1]);
    return `<div class="lcdGeraet">` +
      `<div class="lcdScreen${lcdBefehle.bl ? "" : " los"}">${esc(z0 + "\n" + z1)}</div>` +
      `<div class="lcdNr">Seite ${i + 1}</div></div>`;
  }).join("");
}

function lcdPaletteBauen() {
  $("#lcdPalette").innerHTML = LCD_BLOECKE_JS.map(([id, name]) =>
    `<button type="button" class="lcdChip" data-var="${id}" ` +
    `title="Aktueller Wert: ${esc(lcdWerte[id] || "–")}">${esc(name)}` +
    `<span class="val">${esc(lcdWerte[id] || "")}</span></button>`).join("");
  $$("#lcdPalette .lcdChip").forEach(chip => {
    chip.onclick = () => {
      const text = "{" + chip.dataset.var + "}";
      const feld = lcdFokusFeld || $("#lcdSeitenBox .lcdVorlage");
      if (!feld) return;
      feld.focus();
      const start = feld.selectionStart ?? feld.value.length;
      const end = feld.selectionEnd ?? start;
      feld.setRangeText(text, start, end, "end");
      feld.dispatchEvent(new Event("input"));
    };
  });
}

function lcdEditorBauen() {
  let html = "";
  lcdKonfig.seiten.forEach((seite, i) => {
    html += `<div class="lcdPage"><h4>Seite ${i + 1}</h4>`;
    for (let j = 0; j < 2; j++) {
      const roh = String(seite[j] || "");
      const gerendert = lcdRendern(roh, false);  // ungekürzt prüfen
      const angezeigt = lcdRendern(roh, true);   // was auf dem LCD landet
      const n = gerendert.replace(/ +$/, "").length;
      html += `<div class="lcdZeileTitel">Zeile ${j + 1}` +
        `<span class="lcdZaehler${n > 16 ? " voll" : ""}" ` +
        `title="Auf dem LCD: „${esc(angezeigt.replace(/ +$/, ""))}“">${n}/16</span></div>` +
        `<input class="lcdVorlage" data-seite="${i}" data-zeile="${j}" ` +
        `maxlength="64" value="${esc(roh)}" placeholder="z. B. T {temp} {pfeil}">`;
    }
    html += `</div>`;
  });
  $("#lcdSeitenBox").innerHTML = html;
  $$("#lcdSeitenBox .lcdVorlage").forEach(inp => {
    inp.onfocus = () => { lcdFokusFeld = inp; };
    inp.oninput = () => {
      const i = +inp.dataset.seite, j = +inp.dataset.zeile;
      lcdKonfig.seiten[i][j] = inp.value;
      lcdVorschauBauen();
      // Zähler mit tatsächlichen Stationswerten prüfen (ungekürzt)
      const z = inp.previousElementSibling.querySelector(".lcdZaehler");
      const gerendert = lcdRendern(inp.value, false);
      const angezeigt = lcdRendern(inp.value, true);
      const n = gerendert.replace(/ +$/, "").length;
      z.textContent = n + "/16";
      z.classList.toggle("voll", n > 16);
      z.title = "Auf dem LCD: „" + angezeigt.replace(/ +$/, "") + "“";
    };
  });
}

function lcdAllesRendern() {
  lcdVorschauBauen();
  lcdPaletteBauen();
  lcdEditorBauen();
}

$$('input[name="lcdWechsel"]').forEach(r => {
  r.onchange = () => {
    if (!r.checked) return;
    lcdKonfig.wechsel = r.value;
    $("#lcdIv").disabled = lcdKonfig.wechsel !== "auto";
  };
});
$("#lcdIv").oninput = () => {
  // Eingabe in Minuten, intern Sekunden
  lcdKonfig.iv = Math.max(60, Math.round((+$("#lcdIv").value || 1) * 60));
};
$$('input[name="lcdSchlafLicht"]').forEach(r => {
  r.onchange = () => {
    if (r.checked) lcdKonfig.schlaflicht = r.value;
  };
});
$("#lcdSchlafAusAn").onchange = () => {
  lcdKonfig.schlafAusAn = $("#lcdSchlafAusAn").checked;
  $("#lcdSchlafAn").disabled = lcdKonfig.schlafAusAn;
  $("#lcdSchlafAus").disabled = lcdKonfig.schlafAusAn;
};
$("#lcdSchlafAn").onchange = () => { lcdKonfig.schlafAn = $("#lcdSchlafAn").value; };
$("#lcdSchlafAus").onchange = () => { lcdKonfig.schlafAus = $("#lcdSchlafAus").value; };
$("#lcdSyncIv").oninput = () => { lcdKonfig.syncIv = Math.round(+$("#lcdSyncIv").value || 300); };
$("#lcdZeitSync").oninput = () => { lcdKonfig.zeitSync = Math.round(+$("#lcdZeitSync").value || 7200); };

$("#lcdBacklight").onclick = async () => {
  if (lcdLaeuft) return;
  try {
    if (lcdBefehle.schlaf) {
      // Im Schlafmodus: „an“ weckt 15 s, „aus“ schaltet sofort aus
      const jetztAn = !lcdBefehle.bl;
      await api("/api/lcd/backlight", {method: "POST",
        body: JSON.stringify({an: jetztAn, nach_ms: jetztAn ? 15000 : 0})});
      lcdBefehle.bl = jetztAn ? 1 : 0;
      $("#lcdBacklight").textContent = "Backlight: " + (jetztAn ? "an" : "aus");
      setze($("#lcdMeldung"), jetztAn
        ? "Geweckt – Backlight für 15 Sekunden an."
        : "Backlight ausgeschaltet.");
      lcdVorschauBauen();
    } else {
      lcdKonfig.backlight = lcdKonfig.backlight ? 0 : 1;
      einst = await api("/api/einstellungen", {
        method: "POST", body: JSON.stringify({lcd_backlight: lcdKonfig.backlight})});
      await api("/api/lcd/backlight", {method: "POST",
        body: JSON.stringify({an: !!lcdKonfig.backlight})});
      $("#lcdBacklight").textContent = "Backlight: " + (lcdKonfig.backlight ? "an" : "aus");
      setze($("#lcdMeldung"), "Backlight " + (lcdKonfig.backlight ? "an" : "aus") + "geschaltet.");
      lcdVorschauBauen();
    }
  } catch (e) { setze($("#lcdMeldung"), "Fehler: " + e.message); }
};

async function lcdStatusLaden() {
  try {
    const s = await api("/api/lcd/status");
    let txt;
    if (s.server && s.verbunden) {
      txt = "LCD-Server: ✓ verbunden mit " + s.port +
        (s.zuletzt ? " · zuletzt gesendet " + uhr(s.zuletzt) + " Uhr" : "");
    } else if (s.server) {
      txt = "LCD-Server: läuft, aber kein Display unter " + (s.port || "/dev/ttyACM0");
    } else {
      txt = "LCD-Server: ✗ nicht erreichbar (sudo systemctl start lcd)";
    }
    setze($("#lcdStatus"), txt);
    setze($("#lcdStatusKurz"), txt);
  } catch (e) {
    setze($("#lcdStatus"), "LCD-Server-Status nicht abrufbar: " + e.message);
  }
}

// Sendet die aktuellen Seiten ans LCD: das Display zeigt kurz „Laden ...“,
// danach die neuen Seiten. Antwort kommt erst, wenn wirklich gesendet wurde.
async function lcdJetztSenden(meldungNachher) {
  if (lcdLaeuft) return;
  lcdLaeuft = true;
  $("#lcdSpeichern").disabled = true;
  $("#lcdSenden").disabled = true;
  setze($("#lcdMeldung"), "Wird ans LCD gesendet …");
  try {
    await api("/api/lcd/sync", {method: "POST", body: "{}"});
    setze($("#lcdMeldung"), meldungNachher ||
      "Ans LCD gesendet – das Display zeigt die Seiten jetzt.");
  } catch (e) {
    setze($("#lcdMeldung"), "Nicht ans LCD gesendet: " + e.message);
  } finally {
    lcdLaeuft = false;
    $("#lcdSpeichern").disabled = false;
    $("#lcdSenden").disabled = false;
    lcdStatusLaden();
  }
}

$("#lcdSpeichern").onclick = async () => {
  if (lcdLaeuft) return;
  try {
    einst = await api("/api/einstellungen", {
      method: "POST",
      body: JSON.stringify({
        lcd_seiten: lcdKonfig.seiten,
        lcd_wechsel: lcdKonfig.wechsel,
        lcd_iv: lcdKonfig.iv,
        lcd_backlight: lcdKonfig.backlight,
        lcd_schlaf_an: lcdKonfig.schlafAusAn ? "" : (lcdKonfig.schlafAn || ""),
        lcd_schlaf_aus: lcdKonfig.schlafAusAn ? "" : (lcdKonfig.schlafAus || ""),
        lcd_schlaflicht: lcdKonfig.schlaflicht === "an" ? "an" : "aus",
        lcd_sync_iv: lcdKonfig.syncIv,
        lcd_zeit_sync: lcdKonfig.zeitSync,
      })
    });
    const v = await api("/api/lcd/vorschau");
    lcdLaden(einst, v.werte, v.befehle);
  } catch (e) { setze($("#lcdMeldung"), "Fehler: " + e.message); return; }
  await lcdJetztSenden("Gespeichert und ans LCD gesendet.");
};

$("#lcdSenden").onclick = () => lcdJetztSenden();

async function ladeLcdSeite() {
  try {
    const [e, v] = await Promise.all([api("/api/einstellungen"), api("/api/lcd/vorschau")]);
    einst = e;
    lcdLaden(e, v.werte, v.befehle);
  } catch (err) {
    setze($("#lcdMeldung"), "Fehler: " + err.message);
  }
  lcdStatusLaden();
}

// Live-Werte nachladen, ohne den Editor neu zu bauen (Eingabefokus bleibt erhalten).
async function lcdWerteAuffrischen() {
  try {
    const v = await api("/api/lcd/vorschau");
    lcdWerte = v.werte || {};
    lcdBefehle = v.befehle || {};
    lcdVorschauBauen();
    lcdPaletteBauen();
    lcdBacklightState();
    // Zähler im Editor mit aktuellen Stationswerten aktualisieren
    $$("#lcdSeitenBox .lcdVorlage").forEach(inp => {
      const z = inp.previousElementSibling.querySelector(".lcdZaehler");
      const gerendert = lcdRendern(inp.value, false);
      const angezeigt = lcdRendern(inp.value, true);
      const n = gerendert.replace(/ +$/, "").length;
      z.textContent = n + "/16";
      z.classList.toggle("voll", n > 16);
      z.title = "Auf dem LCD: „" + angezeigt.replace(/ +$/, "") + "“";
    });
  } catch (err) { /* stiller Durchlauf wie alle 10-s-Updates */ }
}

// ---------- Benachrichtigungen (eigene Seite)
let ntfyRegeln = [];
const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g,
  c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const ntfyZahl = (v, dez) => v == null || isNaN(v) ? "–" : Number(v).toFixed(dez).replace(".", ",");
// Deutsche Komma-Eingabe ("22,5") in eine Zahl verwandeln; leer/ungültig -> null
function ntfyZahlAus(el) {
  if (!el) return null;
  const s = (el.value || "").trim().replace(",", ".");
  if (!s) return null;
  const m = s.match(/^-?\d+(?:\.\d+)?/);
  if (!m) return null;
  const n = parseFloat(m[0]);
  return isFinite(n) ? n : null;
}

function ntfyIntervallText(s) {
  s = Math.round(Number(s) || 300);
  if (s % 86400 === 0) return s / 86400 + " " + (s / 86400 === 1 ? "Tag" : "Tage");
  if (s % 3600 === 0) return s / 3600 + " " + (s / 3600 === 1 ? "Stunde" : "Stunden");
  if (s % 60 === 0) return s / 60 + " " + (s / 60 === 1 ? "Minute" : "Minuten");
  return s + " Sekunden";
}

function ntfyBedText(r) {
  const t = NTFY_TYPEN.find(x => x.typ === r.typ && x.richtung === r.richtung &&
    (r.typ !== "feuchte_delta" || !!x.abs === !!r.abs));
  if (!t) return esc(r.typ || "");
  const mitWert = w => t.label.replace("…", ntfyZahl(w, t.dez));
  if (r.typ === "lueften")
    return r.richtung === "ja"
      ? (r.wert == null ? "Jetzt lüften (Feuchte über der Schwelle)" : "Jetzt lüften (ab " + mitWert(r.wert) + ")")
      : (r.wert == null ? "Nicht lüften nötig (Feuchte unter dem Ziel)" : "Nicht lüften nötig (unter " + mitWert(r.wert) + ")");
  return mitWert(r.wert);
}

function ntfyRegelKarte(r, i) {
  const titel = r.name || "Ohne Namen";
  const ziele = r.topic ? `https://ntfy.sh/${encodeURIComponent(r.topic)}` : "";
  const t = ntfyTypFinde(r.typ, r.richtung, r.abs);
  const typName = t ? t.label : r.typ + " " + r.richtung;
  return `<div class="ntfyKarte${r.aktiv === false ? " aus" : ""}" data-i="${i}">
    <div class="nkKopf">
      <span class="ntfyTitel">${esc(titel)}</span>
      ${r.aktiv === false ? '<span class="chip mittel">pausiert</span>' : ""}
    </div>
    <div class="ntfyBed">${esc(typName)}</div>
    <div class="ntfyMeta">Topic: ${r.topic
      ? (ziele ? `<a href="${esc(ziele)}" target="_blank" rel="noopener">${esc(r.topic)}</a>` : esc(r.topic))
      : "<em>nicht gesetzt</em>"}</div>
    <div class="ntfyMeta">Prüft alle ${ntfyIntervallText(r.intervall)}${r.nur_wechsel === false
      ? " · sendet bei jeder erfüllten Bedingung" : " · meldet nur beim Überschreiten"}</div>
    ${r.text ? `<div class="ntfyMeta">Nachricht: ${esc(r.text)}</div>` : ""}
    <div class="ntfyAktionen">
      <button class="sekundaer" data-a="test">Test senden</button>
      <button class="sekundaer" data-a="edit">Bearbeiten</button>
      <label class="schalter"><input type="checkbox" data-a="aktiv"${r.aktiv === false ? "" : " checked"}> an</label>
      <button class="sekundaer" data-a="del" style="color:var(--fehler);margin-left:auto">Löschen</button>
    </div>
  </div>`;
}

async function ntfySpeichernUndListe(meldung) {
  einst = await api("/api/einstellungen", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ntfy_regeln: ntfyRegeln})
  });
  ntfyZeichnen(einst.ntfy_regeln || []);
  if (meldung) setze($("#ntfyMeldung"), meldung);
}

function ntfyZeichnen(regeln) {
  ntfyRegeln = Array.isArray(regeln) ? regeln : [];
  const box = $("#ntfyRegeln");
  if (!ntfyRegeln.length) {
    box.innerHTML = '<div class="grau" style="margin-top:10px">Noch keine Benachrichtigung ' +
      'eingerichtet. Lege mit „+ Neue Regel" die erste an.</div>';
    return;
  }
  box.innerHTML = ntfyRegeln.map(ntfyRegelKarte).join("");
  box.querySelectorAll(".ntfyKarte").forEach(el => {
    const i = +el.dataset.i;
    el.querySelectorAll("[data-a]").forEach(inp => {
      const a = inp.dataset.a;
      if (a === "aktiv") {
        inp.onchange = async () => {
          ntfyRegeln[i].aktiv = inp.checked;
          try { await ntfySpeichernUndListe(inp.checked ? "Regel aktiviert." : "Regel pausiert."); }
          catch (e) { setze($("#ntfyMeldung"), "Fehler: " + e.message); }
        };
      } else if (a === "test") {
        inp.onclick = async () => {
          inp.disabled = true;
          try {
            await api("/api/ntfy.test?topic=" + encodeURIComponent(ntfyRegeln[i].topic));
            setze($("#ntfyMeldung"), "Testnachricht gesendet.");
          } catch (e) { setze($("#ntfyMeldung"), "Fehler: " + e.message); }
          inp.disabled = false;
        };
      } else if (a === "edit") {
        inp.onclick = () => ntfyAssistent(ntfyRegeln[i]);
      } else if (a === "del") {
        inp.onclick = async () => {
          const name = ntfyRegeln[i].name || "diese Regel";
          if (!confirm(`„${name}" wirklich löschen?`)) return;
          ntfyRegeln.splice(i, 1);
          try { await ntfySpeichernUndListe("Regel gelöscht."); }
          catch (e) { setze($("#ntfyMeldung"), "Fehler: " + e.message); }
        };
      }
    });
  });
}

async function ladeNtfy() {
  try {
    einst = await api("/api/einstellungen");
    ntfyZeichnen(einst.ntfy_regeln || []);
    setze($("#ntfyMeldung"), "");
  } catch (e) { setze($("#ntfyMeldung"), "Fehler: " + e.message); }
}

// ---------- Assistent (Schritt für Schritt)
let wiz = null, wizSchritt = 1, wizBearbeiten = null;

function wizSetzeTyp(index) {
  wiz.typIndex = index;
  const t = NTFY_TYPEN[index];
  $$("#wizTypen .wahl").forEach((el, i) => el.classList.toggle("aktiv", i === index));
  const option = t.wert === "option";
  $("#wizWertFeld").hidden = option;
  $("#wizLueftenSchwelle").hidden = !option;
  $("#wizEinheit").textContent = t.einheit;
  $("#wizTypHinweis").textContent = t.hinweis || "";
  if (!option) $("#wizWertLabel").textContent = "Wert (" + t.einheit + ")";
  wizVorschau();
}

function wizWertAuslesen() {
  const t = NTFY_TYPEN[wiz.typIndex || 0];
  return ntfyZahlAus($(t.wert === "option" ? "#wizLSchwelle" : "#wizWert"));
}

function wizVorschau() {
  const t = NTFY_TYPEN[wiz.typIndex || 0];
  const wert = wizWertAuslesen();
  const name = ($("#wizName").value || "").trim();
  const wertText = wert == null ? "…" : ntfyZahl(wert, t.dez);
  // Das "…" im Label ist die Lücke für den Wert – die Einheit steckt schon im Label.
  const bed = t.label.replace("…", wertText);
  const text = ($("#wizText").value || "").trim();
  $("#wizVorschau").textContent = text || ((name ? name + ": " : "") + bed);
}

function wizZeigeSchritt(n) {
  wizSchritt = n;
  $$(".wizardSchritt").forEach(el => el.hidden = +el.dataset.schritt !== n);
  const punkte = $("#ntfyPunkte");
  punkte.innerHTML = [1, 2, 3, 4, 5, 6].map(i =>
    `<span class="punkt ${i === n ? "aktiv" : i < n ? "fertig" : ""}"></span>`).join("");
  $("#wizZurueck").style.visibility = n === 1 ? "hidden" : "visible";
  $("#wizWeiter").textContent = n === 6 ? "Fertig" : "Weiter";
  $("#wizFehler").textContent = "";
  const fokus = n === 1 ? "#wizName" : n === 2 ? "#wizTopic" : n === 4 ? "#wizWert" : n === 5 ? "#wizIntWert" : null;
  if (fokus) setTimeout(() => $(fokus) && $(fokus).focus(), 40);
  if (n === 6) wizVorschau();
}

function wizPruefe() {
  if (wizSchritt === 1 && !($("#wizName").value || "").trim())
    return "Bitte gib der Regel einen Namen.";
  if (wizSchritt === 2 && !($("#wizTopic").value || "").trim())
    return "Bitte trage das ntfy-Topic ein.";
  if (wizSchritt === 4) {
    const t = NTFY_TYPEN[wiz.typIndex || 0];
    if (t.wert !== "option") {
      const v = wizWertAuslesen();
      if (v == null || isNaN(v)) return "Bitte einen Wert eingeben.";
    }
  }
  if (wizSchritt === 5) {
    const sek = wizIntervall();
    if (!(sek >= 15)) return "Das Intervall muss mindestens 15 Sekunden betragen.";
  }
  return "";
}

function wizIntervall() {
  return (ntfyZahlAus($("#wizIntWert")) || 0) * (parseFloat($("#wizIntEinheit").value) || 1);
}

function wizVollstaendig() {
  const t = NTFY_TYPEN[wiz.typIndex || 0];
  if (t.wert === "option") return true;
  return wizWertAuslesen() != null;
}

function wizWertText() {
  const t = NTFY_TYPEN[wiz.typIndex || 0];
  if (t.wert === "option") return "";
  const v = wizWertAuslesen();
  return v == null ? "" : " " + ntfyZahl(v, t.dez) + " " + t.einheit;
}

async function wizSpeichern() {
  const t = NTFY_TYPEN[wiz.typIndex || 0];
  const alt = wizBearbeiten || {};
  const regel = {
    id: alt.id || "r" + Date.now().toString(36),
    name: ($("#wizName").value || "").trim(),
    topic: ($("#wizTopic").value || "").trim(),
    typ: t.typ, richtung: t.richtung, abs: !!t.abs,
    wert: wizWertAuslesen(), intervall: wizIntervall(),
    nur_wechsel: $("#wizWechsel").checked,
    aktiv: alt.aktiv !== false,
    text: ($("#wizText").value || "").trim()
  };
  const i = ntfyRegeln.findIndex(r => r.id === regel.id);
  const vorher = ntfyRegeln.slice();          // bei Fehler unverändert wiederherstellen
  if (i >= 0) ntfyRegeln[i] = regel; else ntfyRegeln.push(regel);
  try {
    await ntfySpeichernUndListe(i >= 0 ? "Regel gespeichert." : "Regel angelegt.");
  } catch (e) {
    ntfyRegeln = vorher;
    ntfyZeichnen(vorher);
    throw new Error(e.message);
  }
}

function ntfyAssistent(bearbeiten) {
  wizBearbeiten = bearbeiten || null;
  wiz = {typIndex: 0};
  $("#ntfyWizTitel").textContent = bearbeiten ? "Regel bearbeiten" : "Neue Regel";
  $("#wizName").value = bearbeiten ? (bearbeiten.name || "") : "";
  $("#wizTopic").value = bearbeiten ? (bearbeiten.topic || "") : "";
  $("#wizWechsel").checked = bearbeiten ? bearbeiten.nur_wechsel !== false : true;
  $("#wizText").value = bearbeiten ? (bearbeiten.text || "") : "";
  $("#wizTestMeldung").textContent = "";
  const t = bearbeiten ? ntfyTypFinde(bearbeiten.typ, bearbeiten.richtung, bearbeiten.abs) : null;
  const idx = t ? NTFY_TYPEN.indexOf(t) : 0;
  $("#wizWert").value = bearbeiten && bearbeiten.wert != null ? String(bearbeiten.wert).replace(".", ",") : "";
  $("#wizLSchwelle").value = $("#wizWert").value;
  const iv = bearbeiten && bearbeiten.intervall ? bearbeiten.intervall : 300;
  const einheit = iv % 86400 === 0 ? 86400 : iv % 3600 === 0 ? 3600 : iv % 60 === 0 ? 60 : 1;
  $("#wizIntEinheit").value = einheit;
  $("#wizIntWert").value = String(iv / einheit).replace(".", ",");
  let html = "";
  for (const kat of NTFY_KATEGORIEN) {
    const regelnKat = NTFY_TYPEN.filter(x => x.kat === kat.id);
    if (!regelnKat.length) continue;
    html += `<div class="wizKatTitel">${esc(kat.name)}</div><div class="wizKatGruppe">`;
    for (const x of regelnKat) {
      const i = NTFY_TYPEN.indexOf(x);
      html += `<label class="wahl${i === idx ? " aktiv" : ""}"><input type="radio" name="wizTyp" value="${i}"${i === idx ? " checked" : ""}><span>${esc(x.label)}</span></label>`;
    }
    html += `</div>`;
  }
  $("#wizTypen").innerHTML = html;
  $$("#wizTypen input").forEach(inp => inp.onchange = () => wizSetzeTyp(+inp.value));
  wizSetzeTyp(idx);
  $("#ntfyModal").hidden = false;
  wizZeigeSchritt(1);
}

$("#ntfyNeu").onclick = () => ntfyAssistent(null);
$("#wizAbbrechen").onclick = () => { $("#ntfyModal").hidden = true; };
$("#ntfyModal").onclick = e => { if (e.target.id === "ntfyModal") $("#ntfyModal").hidden = true; };
$("#wizZurueck").onclick = () => { if (wizSchritt > 1) wizZeigeSchritt(wizSchritt - 1); };
$("#wizWeiter").onclick = async () => {
  const fehler = wizPruefe();
  if (fehler) { $("#wizFehler").textContent = fehler; return; }
  if (wizSchritt < 6) { wizZeigeSchritt(wizSchritt + 1); return; }
  $("#wizWeiter").disabled = true;
  try { await wizSpeichern(); $("#ntfyModal").hidden = true; }
  catch (e) { $("#wizFehler").textContent = e.message; }
  $("#wizWeiter").disabled = false;
};
$("#wizTest").onclick = async () => {
  const topic = ($("#wizTopic").value || "").trim();
  if (!topic) { $("#wizTestMeldung").textContent = "Zuerst ein Topic eintragen."; return; }
  $("#wizTest").disabled = true;
  $("#wizTestMeldung").textContent = "Sende …";
  try {
    await api("/api/ntfy.test?topic=" + encodeURIComponent(topic));
    $("#wizTestMeldung").textContent = "✓ Testnachricht gesendet.";
  } catch (e) { $("#wizTestMeldung").textContent = "✗ " + e.message; }
  $("#wizTest").disabled = false;
};
["#wizName", "#wizWert", "#wizLSchwelle", "#wizText"].forEach(s =>
  $(s).oninput = wizVorschau);

$("#ntfyAlle").onclick = async () => {
  if (!ntfyRegeln.length) { setze($("#ntfyMeldung"), "Es gibt noch keine Regeln."); return; }
  let ok = 0, fehl = 0, letzter = "";
  for (const r of ntfyRegeln) {
    try { await api("/api/ntfy.test?topic=" + encodeURIComponent(r.topic)); ok++; letzter = r.topic; }
    catch (e) { fehl++; letzter = e.message; }
  }
  setze($("#ntfyMeldung"), fehl
    ? `${ok} gesendet, ${fehl} fehlgeschlagen: ${letzter}`
    : `Testnachricht an ${ok} ${ok === 1 ? "Topic" : "Topics"} gesendet.`);
};

$("#speichern").onclick = async () => {
  try {
    const komma = (el, std) => parseFloat(($(el).value || String(std)).replace(",", "."));
    const intervall = parseFloat($("#intWert").value) * parseFloat($("#intEinheit").value);
    const offset = komma("#offset", 0);
    const schwelle = komma("#luefSchwelle", 65);
    const ziel = komma("#luefZiel", 50);
    const lAbfall = komma("#lueftAbfall", 0.8);
    const lTemp = komma("#lueftTemp", 0.8);
    const lStabil = komma("#lueftStabil", 5);
    const lMin = komma("#lueftMinDauer", 5);
    const lMax = komma("#lueftMaxDauer", 45);
    einst = await api("/api/einstellungen", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({intervall, temp_offset: offset, tag_start: +$("#tagStart").value,
        nacht_start: +$("#nachtStart").value, zeitzone: $("#zeitzone").value,
        lueften_schwelle: schwelle, lueften_ziel: ziel,
        lueft_min_abfall: lAbfall, lueft_min_temp: lTemp, lueft_stabil_min: lStabil,
        lueft_min_dauer: lMin, lueft_max_dauer: lMax})
    });
    setze($("#meldung"), "Gespeichert.");
    const sb = $("#speichern");
    sb.classList.remove("gespeichert"); void sb.offsetWidth; sb.classList.add("gespeichert");
    setTimeout(() => sb.classList.remove("gespeichert"), 1600);
  } catch (e) { setze($("#meldung"), "Fehler: " + e.message); }
};

$("#dbExport").onclick = async () => {
  const b = $("#dbExport"), txt = $("#expText"), m = $("#expMeldung");
  if (b.classList.contains("laedt") || b.classList.contains("fertig")) return;
  b.classList.add("laedt"); setze(txt, "Exportiere …"); setze(m, "");
  try {
    const r = await fetch("/api/export.db");
    if (!r.ok) throw new Error(((await r.json()).fehler) || r.statusText);
    const blob = await r.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = "klima.db"; document.body.appendChild(a);
    a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
    b.classList.remove("laedt"); b.classList.add("fertig");
    setze(txt, "Exportiert");
    setze(m, "klima.db · " + (blob.size / 1048576).toFixed(2).replace(".", ",") + " MB");
    setTimeout(() => { b.classList.remove("fertig"); setze(txt, "Datenbank exportieren"); setze(m, ""); }, 4000);
  } catch (e) {
    b.classList.remove("laedt");
    setze(txt, "Datenbank exportieren");
    setze(m, "Fehler: " + e.message);
  }
};

$("#dbImport").onclick = ev => {
  const l = $("#dbImport");
  if (l.classList.contains("laedt") || l.classList.contains("fertig") || l.classList.contains("fehler"))
    ev.preventDefault();
};
$("#dbDatei").onchange = async ev => {
  const f = ev.target.files[0];
  if (!f) return;
  const l = $("#dbImport"), txt = $("#impText"), m = $("#impMeldung");
  const weiter = confirm(
    "Die aktuelle Datenbank wird durch „" + f.name + "“ ersetzt.\n\n" +
    "Alle bisherigen Messwerte und Einstellungen gehen verloren. Fortfahren?");
  if (!weiter) { ev.target.value = ""; return; }
  l.classList.remove("fertig", "fehler"); l.classList.add("laedt");
  setze(txt, "Importiere …"); setze(m, "");
  try {
    const r = await fetch("/api/import.db", {method: "POST", body: f});
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.fehler || "Fehler " + r.status);
    l.classList.remove("laedt"); l.classList.add("fertig");
    setze(txt, "Importiert");
    setze(m, (d.anzahl != null ? d.anzahl + " Messwerte" : "Fertig") + " übernommen – Seite wird neu geladen …");
    setTimeout(() => location.reload(), 1500);
  } catch (e) {
    l.classList.remove("laedt"); l.classList.add("fehler");
    setze(txt, "Datenbank importieren");
    setze(m, "Fehler: " + e.message);
    setTimeout(() => { l.classList.remove("fehler"); setze(m, ""); }, 6000);
    ev.target.value = "";
  }
};

// ---------- Hilfe (eigene Seite)
const HILFE_SPRUNG = {
  temp: "hilfe-temp", feuchte: "hilfe-feuchte", absfeuchte: "hilfe-abs",
  messluecken: "hilfe-luecken", tagwerte: "hilfe-diagramme", histogramm: "hilfe-diagramme",
  alle: "hilfe-diagramme", allgemein: null
};
let hilfeSprung = null;
function hilfeOeffnen(schluessel) {
  hilfeSprung = HILFE_SPRUNG[schluessel] || null;
  if (location.hash === "#hilfe") hilfeSpringe();
  else location.hash = "#hilfe";
}
function hilfeSpringe() {
  const ziel = hilfeSprung;
  hilfeSprung = null;
  if (!ziel) return;
  const el = document.getElementById(ziel);
  if (!el) return;
  el.scrollIntoView({behavior: "smooth", block: "start"});
  el.classList.remove("hilfeSprung"); void el.offsetWidth; el.classList.add("hilfeSprung");
}
$$(".chartkarte").forEach(k => {
  k.style.cursor = "pointer";
  k.onclick = () => {
    const c = k.querySelector("canvas");
    if (!c) return;
    let key = c.dataset.erkl || "temp";
    if (k.closest("#seite-verlauf")) {
      if (vAnsicht === "verteilung") key = "histogramm";
      else if (vAnsicht === "tage") key = "tagwerte";
    }
    hilfeOeffnen(key);
  };
});


// ---------- Außenwetter (Open-Meteo)
const OM = "https://api.open-meteo.com/v1/forecast";
const GEO = "https://geocoding-api.open-meteo.com/v1/search";
var wetterDaten = null, wetterFehler = "";

function wetterUrteil(tIn, fIn, tAus, fAus) {
  const aIn = absFeuchte(tIn, fIn), aAus = absFeuchte(tAus, fAus);
  const dT = tAus - tIn, dA = aAus - aIn;
  const kelvin = d => `${fmt(Math.abs(d), 1)} °C ${d < 0 ? "kälter" : "wärmer"}`;
  let text, klasse;
  if (dA <= -1) {
    klasse = "gut";
    const zusatz = dT < -1 ? ` und ${kelvin(dT)}` : dT > 1 ? `, aber ${kelvin(dT)}` : "";
    text = `<strong>Lüften bringt etwas.</strong> Draußen ist die Luft ${fmt(-dA, 1)} g/m³
      absolut trockener als drinnen${zusatz} – Fenster auf senkt die Luftfeuchte im Raum.`;
  } else if (dA >= 1) {
    klasse = "schlecht";
    const zusatz = dT < -1 ? ` (dafür ${kelvin(dT)})` : dT > 1 ? ` und ist ${kelvin(dT)}` : "";
    text = `<strong>Lüften bringt wenig.</strong> Draußen enthält die Luft ${fmt(dA, 1)} g/m³
      mehr Wasser als drinnen${zusatz} – beim Lüften gelangt mehr Wasser in den Raum, als entweicht.`;
  } else {
    klasse = "mittel";
    const zusatz = Math.abs(dT) > 1 ? `; draußen ist es ${kelvin(dT)}` : "";
    text = `<strong>Ähnliche Luftfeuchte.</strong> Drinnen und draußen liegen nur ${fmt(Math.abs(dA), 1)} g/m³
      auseinander${zusatz}. Lüften tauscht die Luft, ändert die Feuchte im Raum aber kaum.`;
  }
  return {klasse, text, aIn, aAus, dT, dA};
}

function stundenEffekt(aAus, aIn) {
  if (aIn == null || isNaN(aIn)) return {klasse: "", text: "–"};
  const d = aAus - aIn;
  if (d <= -1) return {klasse: "gut", text: "trocken"};
  if (d >= 1) return {klasse: "schlecht", text: "feucht"};
  return {klasse: "mittel", text: "ähnlich"};
}

async function ladeWetter() {
  const lat = +einst.ort_lat, lon = +einst.ort_lon;
  const name = (einst.ort_name || "").trim();
  $("#wOrt").value = name;
  $("#wLat").value = lat ? String(lat) : "";
  $("#wLon").value = lon ? String(lon) : "";
  if (!lat || !lon) {
    wetterDaten = null;
    setze($("#wStand"), "Kein Ort eingestellt");
    setze($("#wAussenTitel"), "Noch kein Ort");
    setze($("#wAussenStand"), "Unten Ort suchen oder Breite/Länge eintragen.");
    ["wAT", "wAF", "wAA"].forEach(id => setze($("#" + id), "–"));
    setze($("#wUrteil"), "Sobald ein Ort festgelegt ist, wird hier verglichen, ob Lüften draußen Sinn ergibt.");
    $("#wStunden").innerHTML = "";
    setze($("#wStundenFuß"), "");
    return;
  }
  setze($("#wAussenTitel"), name || `${fmt(lat, 2)}° / ${fmt(lon, 2)}°`);
  setze($("#wStand"), "Lade Wetterdaten …");
  try {
    const url = OM + "?latitude=" + lat + "&longitude=" + lon +
      "&current=temperature_2m,relative_humidity_2m" +
      "&hourly=temperature_2m,relative_humidity_2m" +
      "&forecast_days=2&timezone=auto";
    const d = await (await fetch(url)).json();
    const c = d.current || {}, h = d.hourly || {};
    const tA = c.temperature_2m, fA = c.relative_humidity_2m;
    if (tA == null || fA == null) throw new Error("Keine aktuellen Wetterdaten erhalten");
    wetterDaten = {tA, fA, zeit: c.time, hourly: h};
    wetterFehler = "";
    setze($("#wStand"), "Vorhersage vom " + String(c.time || "").replace("T", " ") + " Uhr · Open-Meteo");
    setze($("#wAussenStand"), (d.timezone || "") + " · " + (name || "Koordinaten"));
    setze($("#wAT"), fmt(tA, 1) + " °C");
    setze($("#wAF"), fmt(fA, 0) + " %");
    setze($("#wAA"), fmt(absFeuchte(tA, fA), 1) + " g/m³");
  } catch (e) {
    wetterDaten = null;
    wetterFehler = e.message;
    setze($("#wStand"), "Wetterdaten nicht verfügbar: " + e.message);
    ["wAT", "wAF", "wAA"].forEach(id => setze($("#" + id), "–"));
  }
  werteVergleichen();
}

var innenDaten = null;
async function ladeInnen() {
  try {
    const a = await api("/api/aktuell");
    if (a && a.temp != null && a.feuchte != null && !a.fehler) {
      innenDaten = {t: a.temp, f: a.feuchte, ts: a.ts};
      setze($("#wInnenStand"), "Letzte Messung " + uhr(a.ts) + " Uhr");
      setze($("#wIT"), fmt(a.temp, 1) + " °C");
      setze($("#wIF"), fmt(a.feuchte, 0) + " %");
      setze($("#wIA"), fmt(absFeuchte(a.temp, a.feuchte), 1) + " g/m³");
      return;
    }
  } catch (e) {}
  innenDaten = null;
  setze($("#wInnenStand"), "Keine Messwerte verfügbar");
  ["wIT", "wIF", "wIA"].forEach(id => setze($("#" + id), "–"));
}

function werteVergleichen() {
  const aIn = innenDaten ? absFeuchte(innenDaten.t, innenDaten.f) : null;
  if (!wetterDaten) {
    setze($("#wUrteil"),
      wetterFehler ? "Wetterdaten nicht verfügbar: " + wetterFehler
      : "Kein Ort eingestellt.");
    $("#wUrteilBox").querySelector(".chip")?.remove();
    $("#wStunden").innerHTML = "";
    setze($("#wStundenFuß"), "");
    return;
  }
  if (innenDaten) {
    const u = wetterUrteil(innenDaten.t, innenDaten.f, wetterDaten.tA, wetterDaten.fA);
    $("#wUrteilBox").querySelector(".chip")?.remove();
    const chip = document.createElement("span");
    chip.className = "chip " + u.klasse;
    chip.textContent = u.klasse === "gut" ? "Lüften sinnvoll" : u.klasse === "schlecht" ? "Lüften wenig sinnvoll" : "Nahezu gleich";
    $("#wUrteilBox").insertBefore(chip, $("#wUrteil"));
    $("#wUrteil").innerHTML = u.text;
  } else {
    $("#wUrteilBox").querySelector(".chip")?.remove();
    $("#wUrteil").innerHTML = "Ohne Messwerte im Raum lässt sich der Unterschied nicht berechnen – " +
      "die Werte draußen und die Stundenliste unten zeigen das Wetter trotzdem.";
  }
  // Stundenliste der Vorhersage
  const h = wetterDaten.hourly;
  if (!h || !h.time) { $("#wStunden").innerHTML = ""; return; }
  const jetzt = Date.now();
  let reihen = "";
  let anzahl = 0;
  for (let i = 0; i < h.time.length && anzahl < 12; i++) {
    const ts = new Date(h.time[i]).getTime();
    if (ts < jetzt - 30 * 60000) continue;
    const t = h.temperature_2m[i], f = h.relative_humidity_2m[i];
    if (t == null || f == null) continue;
    const a = absFeuchte(t, f);
    const e = stundenEffekt(a, aIn);
    reihen += `<tr class="${e.klasse}"><td>${new Date(ts).toLocaleTimeString("de-DE", {hour: "2-digit", minute: "2-digit"})} Uhr</td>` +
      `<td>${fmt(t, 1)} °C</td><td>${fmt(a, 1)} g/m³</td><td>${e.text}</td></tr>`;
    anzahl++;
  }
  $("#wStunden").innerHTML = reihen || '<tr><td colspan="4" class="grau">Keine Vorhersage verfügbar</td></tr>';
  setze($("#wStundenFuß"), aIn == null
    ? "Die Effekt-Spalte erscheint, sobald Messwerte im Raum vorliegen."
    : "Verglichen mit der absoluten Feuchte im Raum (" + fmt(aIn, 1) +
      " g/m³): „trocken“ = Außentrocknung beim Lüften, „feuchter“ = es gelangt mehr Wasser hinein.");
}

$("#wAktualisieren").onclick = () => { ladeInnen().then(ladeWetter); };

$("#wSuchen").onclick = async () => {
  const q = $("#wOrt").value.trim();
  const box = $("#wTreffer");
  box.innerHTML = "";
  if (!q) return;
  setze($("#wOrtMeldung"), "Suche …");
  try {
    const d = await (await fetch(GEO + "?name=" + encodeURIComponent(q) + "&count=6&language=de&format=json")).json();
    const treffer = d.results || [];
    if (!treffer.length) { setze($("#wOrtMeldung"), "Kein Ort gefunden."); return; }
    setze($("#wOrtMeldung"), treffer.length + " Treffer – anklicken:");
    box.innerHTML = treffer.map(r =>
      `<button class="sekundaer" data-lat="${r.latitude}" data-lon="${r.longitude}" data-name="${(r.name || "").replace(/"/g, "")}">` +
      `${r.name}${r.admin1 ? ", " + r.admin1 : ""}${r.country ? " · " + r.country : ""} ` +
      `(${fmt(r.latitude, 2)}° / ${fmt(r.longitude, 2)}°)</button>`).join("");
    box.querySelectorAll("button").forEach(b => b.onclick = async () => {
      setze($("#wOrtMeldung"), "Ort wird gespeichert …");
      try {
        einst = await api("/api/einstellungen", {
          method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({ort_lat: +b.dataset.lat, ort_lon: +b.dataset.lon, ort_name: b.dataset.name})
        });
        box.innerHTML = "";
        setze($("#wOrtMeldung"), "Ort gespeichert: " + b.dataset.name);
        ladeWetter();
      } catch (e) { setze($("#wOrtMeldung"), "Fehler: " + e.message); }
    });
  } catch (e) { setze($("#wOrtMeldung"), "Fehler: " + e.message); }
};

$("#wSpeichern").onclick = async () => {
  const lat = parseFloat(($("#wLat").value || "").replace(",", "."));
  const lon = parseFloat(($("#wLon").value || "").replace(",", "."));
  if (isNaN(lat) || isNaN(lon) || !(-90 <= lat <= 90) || !(-180 <= lon <= 180)) {
    setze($("#wOrtMeldung"), "Bitte gültige Breite (-90 bis 90) und Länge (-180 bis 180) eingeben.");
    return;
  }
  setze($("#wOrtMeldung"), "Wird gespeichert …");
  try {
    einst = await api("/api/einstellungen", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ort_lat: lat, ort_lon: lon, ort_name: $("#wOrt").value.trim() || "Eigener Ort"})
    });
    setze($("#wOrtMeldung"), "Ort gespeichert.");
    ladeWetter();
  } catch (e) { setze($("#wOrtMeldung"), "Fehler: " + e.message); }
};

// ---------- Kleines Untermenü bei „Lüften" (Verlauf / Vergleich)
function mnSchliessen() {
  $("#mnLueften").classList.remove("offen");
  $("#mnLueften .mnTrigger").setAttribute("aria-expanded", "false");
}
$("#mnLueften .mnTrigger").onclick = ev => {
  ev.stopPropagation();
  const offen = $("#mnLueften").classList.toggle("offen");
  $("#mnLueften .mnTrigger").setAttribute("aria-expanded", String(offen));
};
document.addEventListener("click", ev => {
  if (!ev.target.closest("#mnLueften")) mnSchliessen();
});
document.addEventListener("keydown", ev => {
  if (ev.key === "Escape") mnSchliessen();
});

// ---------- Navigation
function route() {
  mnSchliessen();
  const h = location.hash.replace("#", "");
  const name = ["verlauf", "einstellungen", "statistik", "lueften", "hilfe", "wetter", "ntfy", "lcd"].includes(h) ? h : "home";
  const reihen = ["home", "verlauf", "statistik", "lueften", "wetter", "hilfe", "ntfy", "lcd", "einstellungen"];
  const alt = reihen.findIndex(x => !$("#seite-" + x).classList.contains("verborgen"));
  const neu = reihen.indexOf(name);
  $$(".seite").forEach(s => s.classList.toggle("verborgen", s.id !== "seite-" + name));
  const el = $("#seite-" + name);
  el.classList.remove("reinR", "reinL");
  void el.offsetWidth;                       // Animation bei jedem Wechsel neu starten
  el.classList.add(neu >= alt ? "reinR" : "reinL");
  window.scrollTo(0, 0);
  if (name === "home") { ladeAktuell(); ladeLueftHinweis(); ladeTrends(); animiere("#trDiagramme .chartkarte"); }
  else if (name === "verlauf") { langeZeitraeumeZeigen(); ladeV(); animiere("#diagramme .chartkarte"); }
  else if (name === "statistik") { ladeStatistikSeite(); animiere("#seite-statistik .chartkarte"); }
  else if (name === "lueften") ladeLueften();
  else if (name === "wetter") { ladeInnen().then(ladeWetter); }
  else if (name === "ntfy") ladeNtfy();
  else if (name === "lcd") ladeLcdSeite();
  else if (name === "hilfe") hilfeSpringe();
  else ladeEinstellungen();
}
window.addEventListener("hashchange", route);
let rt; window.addEventListener("resize", () => { clearTimeout(rt); rt = setTimeout(route, 250); });
setInterval(() => {
  tick++;
  const h = location.hash.replace("#", "");
  if (h === "") { ladeAktuell(); ladeLueftHinweis(); if (tick % 3 === 0) ladeTrends(); }
  else if (h === "verlauf" && erwBereich !== "custom" && !(vAnsicht === "tabelle" && seite > 0) && tick % 3 === 0) ladeV();
  else if (h === "lueften" && tick % 3 === 0) ladeLueften();
  else if (h === "lcd" && tick % 3 === 0) lcdWerteAuffrischen();
}, 10000);
(async () => { try { einst = await api("/api/einstellungen"); } catch (e) {} route(); })();
</script>
</body>
</html>
"""


# ----------------------------------------------------------------- Start
def lokale_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # sendet nichts, ermittelt nur die Route
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "<IP-des-Pi>"


def sensor_pruefung():
    """Prüft beim Start, ob der AHT20 erreichbar ist, und erklärt Fehler verständlich.

    Gibt True zurück, wenn ein Messwert gelesen wurde. Bei einem Fehler läuft
    der Server trotzdem weiter und der Mess-Thread versucht es weiter.
    """
    pfad = f"/dev/i2c-{I2C_BUS}"
    benutzer = os.environ.get("USER") or os.environ.get("LOGNAME") or "$USER"
    if not os.path.exists(pfad):
        print(f"[Sensor] {pfad} fehlt – I2C ist nicht aktiv.")
        print("         Einschalten: sudo raspi-config → Interface Options → I2C → Enable")
        print("         oder im Projektordner: sudo ./install.sh, danach neu starten.")
        return False
    if not os.access(pfad, os.R_OK | os.W_OK):
        print(f"[Sensor] Keine Lese-/Schreibrechte für {pfad}.")
        print(f"         Der Benutzer muss in der Gruppe 'i2c' sein:")
        print(f"           sudo usermod -aG i2c {benutzer}")
        print("         Danach neu anmelden oder: sudo systemctl restart klima")
        return False
    sensor = None
    try:
        sensor = AHT20()
        temp, feuchte = sensor.lesen()
    except PermissionError:
        print(f"[Sensor] Zugriff auf {pfad} verweigert (fehlende i2c-Gruppe).")
        print(f"         sudo usermod -aG i2c {benutzer}   und danach neu anmelden")
        return False
    except OSError as e:
        print(f"[Sensor] AHT20 antwortet nicht ({e}).")
        print("         Verkabelung: VIN → 3,3 V | GND → GND | SDA → GPIO 2 | SCL → GPIO 3")
        print(f"         Adresse prüfen: i2cdetect -y {I2C_BUS}   (erwartet: 38)")
        return False
    finally:
        if sensor is not None:
            sensor.schliessen()
    print(f"[Sensor] AHT20 gefunden auf {pfad}: {temp:.1f} °C, {feuchte:.1f} % rF")
    return True


def main():
    global DB, MESSER, BENACHRICHTIGER
    if env_erstelle():
        print(f"[Umgebung] {ENV_PFAD} angelegt.")
    DB = Datenbank(DB_PFAD)
    st = zeit_abgleichen()
    if st.get("synchronisiert"):
        print(f"[Zeit] Abgeglichen mit {st['quelle']} (Abweichung {st['offset']:+.2f} s), Zeitzone {st['zeitzone']}")
    else:
        print(f"[Zeit] Kein Zeitserver erreichbar ({st.get('fehler')}) – nutze Systemuhr.")
    threading.Thread(target=zeit_thread, daemon=True).start()
    sensor_pruefung()
    MESSER = Messer(DB)
    MESSER.start()
    BENACHRICHTIGER = Benachrichtiger(DB)
    BENACHRICHTIGER.start()

    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    print("Raumklima-Server läuft.")
    print(f"  Im Netzwerk erreichbar unter: http://{lokale_ip()}:{PORT}")
    print(f"  oder: http://{socket.gethostname()}.local:{PORT}")
    print("Beenden mit Strg+C")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBeendet.")
    finally:
        server.server_close()
        DB.flush()  # gepufferte Messwerte beim sauberen Beenden nicht verlieren


if __name__ == "__main__":
    main()
