#!/usr/bin/env python3
"""
LCD-Server für das 16x2-Display am Arduino.

Die anzuzeigenden Seiten werden in der Weboberfläche von programm.py
(LCD-Seite) aus Blöcken zusammengestellt und dort auf je 16 ASCII-Zeichen
gerendert. Dieses Skript holt sie sich von /api/lcd und schickt alles als
einen Frame ans Display:

    #Zeile|Zeile|Zeile|Zeile|...    (je 16 Zeichen; Seitenwechsel per Taster)

Vor dem Frame gehen Steuerungsbefehle als eigene Zeilen auf die Leitung:

    !iv=<Sekunden>   Seitenwechsel-Intervall (0 = nur Taster)
    !bl=<0|1>        Backlight an/aus
    !sleep=<0|1>     Schlafmodus: bei 1 und ausgeschaltetem Licht zeigt
                     der Sketch „:-) Schlafen“ mit der Uhrzeit aus !zeit
    !zeit=HH:MM      aktuelle Uhrzeit (wird nur bei Bedarf gesendet,
                      Intervall lcd_zeit_sync aus den Einstellungen)

Alle 30 Sekunden sowie auf Befehl von programm.py (Sofort-Sync über
http://127.0.0.1:5024, nur lokal erreichbar). Beim Sofort-Sync zeigt das
Display kurz "Laden ..." und danach die neuen Seiten.

Der Arduino muss nichts berechnen – er zeigt nur empfangenen Text an
(nebst Steuerung: Seitenwechsel, Backlight, Taster-Wecken).
Läuft headless (kein Desktop nötig):  python3 -u server.py
"""

import json
import math
import select
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import serial

SERIAL_PORT = "/dev/ttyACM0"
BAUD_RATE = 9600
BASE = "http://127.0.0.1:5023"  # anderer Rechner: Pi-IP eintragen
SEND_INTERVAL = 30  # Fallback, falls /api/lcd kein sync_iv liefert
SYNC_PORT = 5024  # nur localhost – für programm.py (Sofort-Sync)
LADE_TEXT = "Laden ..."
LADE_DAUER = 1.2  # Sekunden: so lange bleibt die Zwischenanzeige stehen

ser = None
ser_lock = threading.Lock()
letzte_sendung = 0.0
letzter_zeit_sync = 0.0  # Unix-Zeit des letzten !zeit-Syncs
backlight_an = True
backlight_timer = None


def _ascii(text, breite=16):
    """Fürs LCD brauchbar: ASCII, höchstens breite Zeichen, linksbündig."""
    text = str(text if text is not None else "")
    for a, b in (("°", ""), ("³", "3"), ("²", "2"), ("–", "-"), ("—", "-"),
                 ("ä", "ae"), ("ö", "oe"), ("ü", "ue"),
                 ("Ä", "Ae"), ("Ö", "Oe"), ("Ü", "Ue"), ("ß", "ss")):
        text = text.replace(a, b)
    text = "".join(c if 32 <= ord(c) < 127 else "?" for c in text)
    return text[:breite].ljust(breite)


def _standard_seiten():
    """Drei Standard-Seiten aus den aktuellen Werten (Fallback, wenn /api/lcd fehlt)."""
    with urllib.request.urlopen(BASE + "/api/aktuell", timeout=5) as r:
        d = json.load(r)
    if d.get("fehler") or d.get("temp") is None:
        raise RuntimeError(d.get("fehler") or "noch keine Messwerte")
    t, f = float(d["temp"]), float(d["feuchte"])
    ff = max(0.01, min(100.0, f))
    a = math.log(ff / 100.0) + 17.62 * t / (243.12 + t)
    tp = 243.12 * a / (17.62 - a)
    absf = 216.7 * (ff / 100.0) * 6.112 * math.exp(17.62 * t / (243.12 + t)) / (t + 273.15)
    return [
        [f"T {t:.1f} C", f"TP {tp:.1f} C"],
        [f"rF {f:.0f} %", f"aF {absf:.1f} g/m3"],
        [time.strftime("%H:%M"), "Raumklima"],
    ], {"iv": 0.0, "bl": 1, "schlaf": False}


def seiten_holen():
    """Seiten + Befehle von programm.py; Fallback: eigene Standard-Seiten."""
    try:
        with urllib.request.urlopen(BASE + "/api/lcd", timeout=5) as r:
            daten = json.load(r)
        seiten, befehle = daten.get("seiten"), daten.get("befehle") or {}
        if not seiten:
            raise ValueError("keine Seiten")
        return seiten, befehle
    except Exception as e:
        print(f"/api/lcd nicht verfügbar ({e}) – Standard-Seiten")
        return _standard_seiten()


def befehle_text(befehle):
    """Steuerungszeilen für den Arduino: !iv, !bl, !sleep, !zeit."""
    global letzter_zeit_sync
    zeilen = []
    iv = float(befehle.get("iv", 0) or 0)
    iv = max(3.0, min(3600.0, iv)) if iv > 0 else 0.0
    zeilen.append(f"!iv={iv:g}")
    bl = 1 if befehle.get("bl", 1) else 0
    backlight_an = bool(bl)
    zeilen.append(f"!bl={bl}")
    zeilen.append(f"!sleep={1 if befehle.get('schlaf') else 0}")
    # Uhrzeit nur senden, wenn: erster Sync, oder lcd_zeit_sync-intervall abgelaufen
    zeit_sync = float(befehle.get("zeit_sync", 7200) or 0)
    jetzt = time.time()
    soll_zeit = (jetzt - letzter_zeit_sync >= zeit_sync) if zeit_sync > 0 else (letzter_zeit_sync == 0)
    if soll_zeit:
        zeit = str(befehle.get("zeit") or "")[:5]
        zeilen.append(f"!zeit={zeit}" if zeit else "!zeit=--:--")
        letzter_zeit_sync = jetzt
    return "".join(z + "\n" for z in zeilen)


def frame(seiten):
    felder = []
    for page in list(seiten)[:3]:
        zeilen = list(page) + ["", ""]
        for z in zeilen[:2]:
            felder.append(_ascii(z))
    while len(felder) < 2:
        felder.append(_ascii(""))
    return "#" + "|".join(felder) + "\n"


def verbinden():
    global ser
    try:
        ser = serial.Serial(SERIAL_PORT, BAUD_RATE, timeout=1)
        time.sleep(4)  # der Arduino startet beim Öffnen des Ports neu
        print(f"Verbunden mit {SERIAL_PORT}")
        return True
    except Exception as e:
        ser = None
        print(f"Kein Arduino unter {SERIAL_PORT}: {e}")
        return False


def trennen():
    global ser
    if ser is not None:
        try:
            ser.close()
        except Exception:
            pass
        ser = None


def _schreibe(daten):
    """Frame auf die Leitung bringen. Aufrufer hält ser_lock."""
    if ser is None and not verbinden():
        return False, f"Kein Display unter {SERIAL_PORT}"
    try:
        ser.write(daten.encode("ascii", "replace"))
        ser.flush()
        return True, "ok"
    except Exception as e:
        print(f"Serialfehler ({e}) – Verbindung wird neu aufgebaut")
        trennen()
        return False, f"Serialfehler: {e}"


def send_payload():
    """Frische Seiten holen, Befehle voranstellen und ans Display schicken."""
    global letzte_sendung
    seiten, befehle = seiten_holen()
    daten = befehle_text(befehle) + frame(seiten)
    with ser_lock:
        ok, meldung = _schreibe(daten)
    if ok:
        letzte_sendung = time.time()
        print("Gesendet:", daten.strip().replace("\n", " | "))
        return True, daten.strip().replace("\n", " | ")
    return False, meldung


def sende_befehl(zeile):
    """Einzelne Steuerzeile ans Display (ohne Seiten-Frame)."""
    with ser_lock:
        return _schreibe(zeile + "\n")


def zeige_laden(text=LADE_TEXT, dauer=LADE_DAUER):
    """Zwischen-Frame ans Display: kurze „Laden ...“-Bestätigung."""
    daten = "#" + _ascii(text) + "|" + _ascii("") + "\n"
    with ser_lock:
        ok, meldung = _schreibe(daten)
    if ok and dauer > 0:
        time.sleep(dauer)
    return ok, meldung


def backlight_setzen(an, nach_ms=0):
    """Backlight an/aus; nach_ms > 0: danach automatisch wieder ausschalten."""
    global backlight_an, backlight_timer
    if backlight_timer is not None:
        backlight_timer.cancel()  # alter Weck-Nachlauf ist jetzt gegenstandslos
        backlight_timer = None
    ok, meldung = sende_befehl(f"!bl={1 if an else 0}")
    if not ok:
        return False, meldung
    backlight_an = bool(an)
    if an and nach_ms > 0:
        backlight_timer = threading.Timer(nach_ms / 1000.0, backlight_schlaeft)
        backlight_timer.start()
    return True, "ok"


def backlight_schlaeft():
    """Timer-Nachlauf: Backlight nach der Weckzeit wieder ausschalten."""
    global backlight_an, backlight_timer
    backlight_timer = None
    if not backlight_an:
        return  # wurde inzwischen bewusst eingeschaltet
    sende_befehl("!bl=0")
    backlight_an = False


class SyncHandler(BaseHTTPRequestHandler):
    """Minimaler localhost-Endpunkt für programm.py: /status, /sync, /backlight."""

    def log_message(self, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _koerper(self):
        laenge = int(self.headers.get("Content-Length") or 0)
        if laenge <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(laenge) or b"{}")
        except (TypeError, ValueError):
            return {}

    def _antwort(self):
        pfad = urlparse(self.path).path
        if pfad == "/status":
            return self._json({
                "verbunden": ser is not None,
                "port": SERIAL_PORT,
                "zuletzt": letzte_sendung or None,
            })
        if pfad == "/sync":
            daten = self._koerper()
            text = str(daten.get("lade_text", LADE_TEXT))
            dauer = max(0.0, min(5.0, float(daten.get("lade_ms", 1200)) / 1000.0))
            ok, meldung = zeige_laden(text, dauer)
            if not ok:
                return self._json({"fehler": meldung}, 503)
            ok, meldung = send_payload()
            if not ok:
                return self._json({"fehler": meldung}, 503)
            return self._json({"ok": True, "frame": meldung})
        if pfad == "/backlight":
            daten = self._koerper()
            an = bool(daten.get("an"))
            nach_ms = max(0, min(3600000, int(daten.get("nach_ms") or 0)))
            ok, meldung = backlight_setzen(an, nach_ms)
            if not ok:
                return self._json({"fehler": meldung}, 503)
            return self._json({"ok": True, "bl": 1 if an else 0, "nach_ms": nach_ms})
        return self._json({"fehler": "Unbekannter Pfad"}, 404)

    do_GET = _antwort
    do_POST = _antwort


def start_sync_server():
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", SYNC_PORT), SyncHandler)
    except OSError as e:
        print(f"Sync-Port {SYNC_PORT} nicht verfügbar ({e}) – Sofort-Sync aus")
        return
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"  Sofort-Sync: http://127.0.0.1:{SYNC_PORT}/sync (nur lokal)")


def main():
    print("LCD-Server läuft (kein Desktop nötig).")
    print(f"  Seiten:    {BASE}/api/lcd")
    print(f"  Display:   {SERIAL_PORT} / {BAUD_RATE} Baud")
    start_sync_server()
    interaktiv = sys.stdin.isatty()
    if interaktiv:
        print("  'send' + Enter = sofort senden, Strg+C = beenden")
    letzter, sofort = 0.0, True
    while True:
        if interaktiv:
            try:
                bereit = select.select([sys.stdin], [], [], 0)[0]
            except (OSError, ValueError):
                interaktiv, bereit = False, []
            if bereit and sys.stdin.readline().strip().lower() == "send":
                sofort = True
        # Sync-Intervall dynamisch aus den Befehlen (lcd_sync_iv)
        iv = SEND_INTERVAL
        try:
            _, befehle = seiten_holen()
            iv = max(10.0, float(befehle.get("sync_iv", SEND_INTERVAL) or SEND_INTERVAL))
        except Exception:
            pass
        if sofort or time.time() - letzter >= iv:
            letzter, sofort = time.time(), False
            try:
                send_payload()
            except Exception as e:
                print(f"Senden fehlgeschlagen: {e}")
        time.sleep(0.2)


if __name__ == "__main__":
    main()
