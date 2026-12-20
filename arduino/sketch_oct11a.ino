#include <Wire.h>
#include <LiquidCrystal_I2C.h>

LiquidCrystal_I2C lcd(0x27, 16, 2);

const int buttonPin = 4;
int lastButtonState = HIGH;
int buttonState;
unsigned long lastDebounceTime = 0;
const unsigned long debounceDelay = 50;

int currentPage = 0;
int lastPage = -1;
int totalPages = 1;

// Frame und Befehle vom Raspberry Pi (siehe server.py / programm.py):
//   !iv=<Sekunden>    automatischer Seitenwechsel (0 = nur Taster)
//   !bl=<0|1>         Backlight an/aus
//   !sleep=<0|1>      Schlafmodus; zusammen mit ausgeschaltetem Licht
//                     zeigt das Display „:-) Schlafen“ und die Uhrzeit aus !zeit
//   !zeit=HH:MM       aktuelle Uhrzeit (der Arduino hat keine eigene)
//   #Zeile|Zeile|...  je Zeile 16 ASCII-Zeichen, je 2 Zeilen pro Seite
// Das Display bleibt dumm: keine Berechnung, nur Anzeige und Steuerung.
char buf[170];
byte bufIdx = 0;
char seiten[3][2][17];  // bis zu 3 Seiten à 2 Zeilen
bool datenDa = false;

unsigned long ivMs = 0;        // 0 = nicht automatisch wechseln
unsigned long letzterWechsel = 0;
bool blSoll = true;            // Backlight-Wunsch vom Pi
bool backlightAn = true;       // tatsächlicher Lichtzustand
unsigned long wachBis = 0;     // Taster-Wecken: bis wann Licht an ist (0 = keins)
bool sleepAktiv = false;       // Schlafmodus vom Pi
char zeitText[6] = "--:--";    // Uhrzeit vom Pi für den Schlaf-Screen

// eigene Zeichen für die Trend-Pfeile, die der Pi als ^ v - sendet
byte glyphHoch[8]   = {0b00100, 0b01110, 0b11111, 0b00100, 0b00100, 0b00100, 0b00100, 0b00000};
byte glyphRunter[8] = {0b00100, 0b00100, 0b00100, 0b00100, 0b11111, 0b01110, 0b00100, 0b00000};
byte glyphRechts[8] = {0b00000, 0b00100, 0b00010, 0b11111, 0b00010, 0b00100, 0b00000, 0b00000};

void setup() {
  Serial.begin(9600);
  pinMode(buttonPin, INPUT_PULLUP);

  lcd.init();
  lcd.backlight();
  backlightAn = true;
  lcd.createChar(0, glyphHoch);
  lcd.createChar(1, glyphRunter);
  lcd.createChar(2, glyphRechts);
  lcd.setCursor(0, 0);
  lcd.print("Warte auf PC...");
}

void backlightSetzen(bool an) {
  backlightAn = an;
  if (an) lcd.backlight(); else lcd.noBacklight();
}

// Schlaf-Screen: „:-) Schlafen“ + Uhrzeit; nur wenn Schlafmodus an und Licht aus
bool schlafScreen() {
  return sleepAktiv && !backlightAn;
}

void zeigeSchlafScreen() {
  for (byte i = 0; i < 16; i++) {
    lcd.print(i < 13 ? ":-) Schlafen"[i] : ' ');
  }
  lcd.setCursor(0, 1);
  for (byte i = 0; i < 16; i++) {
    lcd.print(i < 5 ? zeitText[i] : ' ');
  }
}

// "!iv=10" / "!bl=0" / "!sleep=1" / "!zeit=21:55" vom Pi
void befehlAuswerten(const char* s) {
  if (s[0] != '!') return;
  const char* gleich = strchr(s, '=');
  if (!gleich) return;
  const char* wert = gleich + 1;
  if (s[1] == 'i' && s[2] == 'v' && s[3] == '=') {
    long sek = atol(wert);
    ivMs = sek > 0 ? (unsigned long)sek * 1000UL : 0UL;
    letzterWechsel = millis();
  } else if (s[1] == 'b' && s[2] == 'l' && s[3] == '=') {
    blSoll = (atoi(wert) != 0);
    if (blSoll) wachBis = 0;        // dauerhaft an: Weck-Nachlauf hinfällig
    backlightSetzen(blSoll || wachBis != 0);
    lastPage = -1;                  // Schlaf-Screen <-> Seiten neu zeichnen
  } else if (s[1] == 's' && s[2] == 'l' && s[3] == 'e') {  // !sleep=
    sleepAktiv = (atoi(wert) != 0);
    lastPage = -1;
  } else if (s[1] == 'z' && s[2] == 'e' && s[3] == 'i') {  // !zeit=
    byte i = 0;
    while (wert[i] && i < 5) {
      zeitText[i] = wert[i];
      i++;
    }
    while (i < 5) zeitText[i++] = ' ';
    zeitText[5] = '\0';
    lastPage = -1;                  // Uhrzeit im Schlaf-Screen aktualisieren
  }
}

void zeigeZeile(byte seite, byte z) {
  for (byte i = 0; i < 16; i++) {
    char c = seiten[seite][z][i];
    if (c == '^') lcd.write((uint8_t)0);
    else if (c == 'v') lcd.write((uint8_t)1);
    else if (c == '-') lcd.write((uint8_t)2);
    else lcd.print(c);
  }
}

void frameAuswerten(const char* s) {
  if (s[0] != '#') return;  // kein Frame -> verwerfen
  byte feld = 0;
  const char* p = s + 1;
  while (*p && feld < 6) {
    byte i = 0;
    while (*p && *p != '|' && i < 16) {
      seiten[feld / 2][feld % 2][i++] = *p++;
    }
    while (i < 16) seiten[feld / 2][feld % 2][i++] = ' ';  // auf 16 auffüllen
    seiten[feld / 2][feld % 2][16] = '\0';
    if (*p == '|') p++;
    feld++;
  }
  if (feld >= 2) {
    totalPages = feld / 2;
    if (totalPages > 3) totalPages = 3;
    if (currentPage >= totalPages) currentPage = 0;
    datenDa = true;
    letzterWechsel = millis();
    lastPage = -1;  // Bildschirm neu zeichnen
  }
}

void zeileAuswerten(char* s) {
  if (s[0] == '#') frameAuswerten(s);
  else if (s[0] == '!') befehlAuswerten(s);
}

void loop() {
  while (Serial.available()) {
    char inChar = (char)Serial.read();
    if (inChar == '\n') {
      buf[bufIdx] = '\0';
      zeileAuswerten(buf);
      bufIdx = 0;
    } else if (bufIdx < sizeof(buf) - 1) {
      buf[bufIdx++] = inChar;
    } else {
      bufIdx = 0;  // Zeile zu lang -> verwerfen und neu anfangen
    }
  }

  // automatischer Seitenwechsel, solange der Pi kein iv=0 schickt
  if (ivMs > 0 && totalPages > 1 && millis() - letzterWechsel >= ivMs) {
    currentPage = (currentPage + 1) % totalPages;
    letzterWechsel = millis();
  }

  // Taster: bei ausgeschaltetem Licht für 15 Sekunden wecken
  // (dann die konfigurierten Seiten), sonst blättern
  int reading = digitalRead(buttonPin);
  if (reading != lastButtonState) {
    lastDebounceTime = millis();
  }

  if ((millis() - lastDebounceTime) > debounceDelay) {
    if (reading != buttonState) {
      buttonState = reading;
      if (buttonState == LOW) {
        if (!blSoll && wachBis == 0) {
          backlightSetzen(true);
          wachBis = millis() + 15000UL;
          lastPage = -1;  // Schlaf-Screen -> Seiten
        } else if (totalPages > 1) {
          currentPage = (currentPage + 1) % totalPages;
          letzterWechsel = millis();
        }
      }
    }
  }
  lastButtonState = reading;

  // Weckzeit abgelaufen -> Backlight wieder aus (Pi ist im Schlafmodus)
  if (wachBis != 0 && (long)(millis() - wachBis) >= 0) {
    wachBis = 0;
    backlightSetzen(blSoll);
    lastPage = -1;  // Seiten -> Schlaf-Screen
  }

  if (currentPage != lastPage) {
    lcd.clear();
    if (schlafScreen()) {
      zeigeSchlafScreen();
    } else if (datenDa) {
      lcd.setCursor(0, 0);
      zeigeZeile(currentPage, 0);
      lcd.setCursor(0, 1);
      zeigeZeile(currentPage, 1);
    } else {
      lcd.setCursor(0, 0);
      lcd.print("Warte auf PC...");
    }
    lastPage = currentPage;
  }

  // Kurze Pause – wichtig: NICHT lang! Bei delay(100) überläuft der
  // 64-Byte-Serialpuffer des Uno (9600 Baud ~1 Byte/ms) und Felder
  // des Frames verrutschen -> Seiten „verschoben“.
  delay(1);
}
