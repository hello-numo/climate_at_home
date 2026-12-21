#!/usr/bin/env bash
# Installiert das Raumklima-Setup (Raspberry Pi OS oder Fedora).
# Aufruf:  sudo ./install.sh [--lang de|en] [--user BENUTZER] [--dir ZIELVERZEICHNIS]
#
# Was das Skript macht:
#   1. fragt nach der Sprache und dem Zielverzeichnis
#   2. klont das Repository und kopiert fehlende Dateien aus diesem Ordner
#   3. prüft und installiert die Pakete
#   4. nimmt den Benutzer in die Gruppen i2c, gpio und dialout auf
#   5. schaltet I2C ein (Pi) bzw. erlaubt den Zugriff (Fedora)
#   6. legt .env an (wird beim ersten Start auch von programm.py erstellt)
#   7. richtet die systemd-Dienste ein, startet sie und zeigt die URL

set -euo pipefail

REPO_URL="https://github.com/hello-numo/climate_at_home"
QUELLE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

msg() { if [[ "${SPRACHE}" == "en" ]]; then printf '%s\n' "$2"; else printf '%s\n' "$1"; fi; }
ist_ja() { [[ "$1" =~ ^([jJyY]|ja|Ja|yes|Yes)$ ]]; }

# --------------------------------------------------------------- Grundlagen
SPRACHE=""
APP_USER_ARG=""
ZIEL_ARG=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --lang)
            SPRACHE="${2:-}"
            shift 2
            ;;
        --user)
            APP_USER_ARG="${2:-}"
            shift 2
            ;;
        --dir)
            ZIEL_ARG="${2:-}"
            shift 2
            ;;
        -h|--help)
            echo "Aufruf: sudo ./install.sh [--lang de|en] [--user BENUTZER] [--dir ZIELVERZEICHNIS]"
            exit 0
            ;;
        *)
            echo "Unbekannte Option: $1 (siehe --help)" >&2
            exit 1
            ;;
    esac
done
if [[ "${SPRACHE}" != "de" && "${SPRACHE}" != "en" ]]; then
    if [[ -t 0 ]]; then
        echo "Sprache wählen / Choose language:"
        echo "  1) Deutsch"
        echo "  2) English"
        read -r -p "Auswahl / Choice [1]: " wahl
        if [[ "${wahl}" == "2" ]]; then SPRACHE="en"; else SPRACHE="de"; fi
    else
        SPRACHE="de"
    fi
fi

if [[ "${EUID}" -ne 0 ]]; then
    msg "Bitte mit sudo starten:  sudo ./install.sh" "Please start with sudo:  sudo ./install.sh" >&2
    exit 1
fi

APP_USER="${APP_USER_ARG:-${SUDO_USER:-${USER}}}"
if [[ -z "${APP_USER}" || "${APP_USER}" == "root" ]]; then
    if [[ -t 0 ]]; then
        if [[ "${SPRACHE}" == "en" ]]; then
            read -r -p "User that runs the services: " APP_USER
        else
            read -r -p "Benutzer, der die Dienste ausführen soll: " APP_USER
        fi
    else
        msg "Kein Benutzer angegeben. Bitte --user BENUTZER verwenden." "No user given. Please use --user USER." >&2
        exit 1
    fi
fi
if ! id -u "${APP_USER}" >/dev/null 2>&1; then
    msg "Benutzer '${APP_USER}' existiert nicht." "User '${APP_USER}' does not exist." >&2
    exit 1
fi
HOME_DIR="$(getent passwd "${APP_USER}" | cut -d: -f6)"
HOME_DIR="${HOME_DIR:-/home/${APP_USER}}"
# Standard: Dokumente-Ordner des Benutzers (auf Deutsch z. B. ~/Dokumente)
DOKUMENTE=""
if command -v xdg-user-dir >/dev/null 2>&1; then
    # HOME des Dienstbenutzers setzen: unter sudo zeigt xdg-user-dir sonst /root
    DOKUMENTE="$(HOME="${HOME_DIR}" xdg-user-dir DOCUMENTS 2>/dev/null || true)"
fi
if [[ -z "${DOKUMENTE}" || "${DOKUMENTE}" == "${HOME_DIR}" ]]; then
    for d in "${HOME_DIR}/Dokumente" "${HOME_DIR}/Documents"; do
        if [[ -d "${d}" ]]; then
            DOKUMENTE="${d}"
            break
        fi
    done
fi
if [[ -z "${DOKUMENTE}" || "${DOKUMENTE}" == "${HOME_DIR}" ]]; then
    DOKUMENTE="${HOME_DIR}/Documents"
fi
STANDARD_ZIEL="${DOKUMENTE}/climate_home"

ZIEL="${ZIEL_ARG}"
if [[ -z "${ZIEL}" ]]; then
    if [[ -t 0 ]]; then
        if [[ "${SPRACHE}" == "en" ]]; then
            read -r -p "Target directory [${STANDARD_ZIEL}]: " ZIEL
        else
            read -r -p "Zielverzeichnis [${STANDARD_ZIEL}]: " ZIEL
        fi
    else
        msg "    kein Terminal – nutze Standardverzeichnis ${STANDARD_ZIEL}" \
            "    no terminal – using default directory ${STANDARD_ZIEL}"
    fi
    ZIEL="${ZIEL:-${STANDARD_ZIEL}}"
fi
# ~ zu /home/BENUTZER auflösen und Pfad absolut machen
ZIEL="${ZIEL/#\~/${HOME_DIR}}"
if [[ "${ZIEL}" != /* ]]; then
    ZIEL="$(pwd)/${ZIEL}"
fi

PYTHON="/usr/bin/python3"
if [[ ! -x "${PYTHON}" ]]; then
    msg "${PYTHON} fehlt. Bitte python3 installieren." "${PYTHON} is missing. Please install python3." >&2
    exit 1
fi
if command -v apt-get >/dev/null 2>&1; then
    PAKETMANAGER="apt"
elif command -v dnf >/dev/null 2>&1; then
    PAKETMANAGER="dnf"
else
    msg "Weder apt-get noch dnf gefunden. Bitte i2c-tools, git und Pillow von Hand installieren." \
        "Neither apt-get nor dnf found. Please install i2c-tools, git and Pillow manually." >&2
    exit 1
fi

msg "==> Projektordner: ${QUELLE}" "==> Project folder: ${QUELLE}"
msg "==> Zielverzeichnis: ${ZIEL}" "==> Target directory: ${ZIEL}"
msg "==> Dienstbenutzer: ${APP_USER}" "==> Service user: ${APP_USER}"

# ---------------------------------------------------- Repository klonen
msg "[1/7] Repository holen" "[1/7] Fetch repository"
mkdir -p "$(dirname "${ZIEL}")"
if [[ "${ZIEL}" != "${QUELLE}" ]]; then
    if [[ -d "${ZIEL}/.git" ]]; then
        msg "    Repository vorhanden, aktualisiere" "    repository exists, updating"
        git -C "${ZIEL}" pull --ff-only -q || msg "    Aktualisieren nicht möglich – nutze vorhandenen Stand" \
            "    update not possible – using current files"
    elif [[ ! -d "${ZIEL}" || -z "$(ls -A "${ZIEL}" 2>/dev/null)" ]]; then
        mkdir -p "${ZIEL}"
        if command -v git >/dev/null 2>&1; then
            if git clone -q "${REPO_URL}" "${ZIEL}"; then
                msg "    ${REPO_URL} geklont" "    cloned ${REPO_URL}"
            else
                msg "    Klonen fehlgeschlagen – nutze Dateien aus ${QUELLE}" \
                    "    clone failed – using files from ${QUELLE}"
            fi
        else
            msg "    git fehlt – nutze Dateien aus ${QUELLE}" "    git is missing – using files from ${QUELLE}"
        fi
    else
        msg "    nutze vorhandenes Verzeichnis" "    using existing directory"
    fi
    # Solange das Repository leer ist: App-Dateien aus dem Skriptordner kopieren
    if [[ ! -f "${ZIEL}/programm.py" ]]; then
        msg "    Repository enthält noch keine App-Dateien – kopiere aus ${QUELLE}" \
            "    repository has no app files yet – copying from ${QUELLE}"
        for f in programm.py display.py numo_hello.png numo_question.png README.md \
                 webconfig.md readme.md start.md install.sh uninstall.sh update.sh; do
            [[ -f "${QUELLE}/${f}" ]] && cp -a "${QUELLE}/${f}" "${ZIEL}/"
        done
    fi
fi
if [[ ! -f "${ZIEL}/programm.py" ]]; then
    msg "In ${ZIEL} fehlt programm.py. Installation wird abgebrochen." \
        "programm.py is missing in ${ZIEL}. Installation stopped." >&2
    exit 1
fi
APP_DIR="${ZIEL}"
# Merken, in welchen Gruppen der Benutzer vorher schon war (für uninstall)
NEUE_GRUPPEN=""
for g in i2c gpio; do
    id -nG "${APP_USER}" | grep -qw "${g}" || NEUE_GRUPPEN="${NEUE_GRUPPEN:+${NEUE_GRUPPEN},}${g}"
done
printf 'INSTALL_DIR=%s\nGROUPS_NEW=%s\n' "${APP_DIR}" "${NEUE_GRUPPEN}" > "${APP_DIR}/.raumklima-install"
chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}"
msg "    Dateien liegen in ${APP_DIR}" "    files are in ${APP_DIR}"

# ---------------------------------------------------------- Abhängigkeiten
msg "[2/7] Abhängigkeiten prüfen" "[2/7] Check dependencies"
PAKETE=()
command -v i2cdetect >/dev/null 2>&1 || PAKETE+=(i2c-tools)
command -v git >/dev/null 2>&1 || PAKETE+=(git)
# Pillow wird nur für das optionale OLED-Display (display.py) gebraucht
if [[ -f "${APP_DIR}/display.py" ]] && ! "${PYTHON}" -c "import PIL" >/dev/null 2>&1; then
    if [[ "${PAKETMANAGER}" == "apt" ]]; then
        PAKETE+=(python3-pil)
    else
        PAKETE+=(python3-pillow)
    fi
fi
if [[ -f "${APP_DIR}/arduino/server.py" || -f "${APP_DIR}/../WETTER_ARDUINIO/sketch_oct11a/server.py" ]]; then
    if ! "${PYTHON}" -c "import serial" >/dev/null 2>&1; then
        if [[ "${PAKETMANAGER}" == "apt" ]]; then
            PAKETE+=(python3-serial)
        else
            PAKETE+=(python3-pyserial)
        fi
    fi
fi
if [[ ${#PAKETE[@]} -gt 0 ]]; then
    msg "    installiere: ${PAKETE[*]}" "    installing: ${PAKETE[*]}"
    if [[ "${PAKETMANAGER}" == "apt" ]]; then
        apt-get update -qq
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${PAKETE[@]}"
    else
        dnf install -y -q "${PAKETE[@]}"
    fi
else
    msg "    alles schon vorhanden" "    everything already present"
fi

# ----------------------------------------------------------------- Gruppen
msg "[3/7] Gruppen setzen" "[3/7] Set groups"
getent group i2c >/dev/null || groupadd -r i2c
getent group gpio >/dev/null || groupadd -r gpio
getent group dialout >/dev/null || groupadd -r dialout
usermod -aG i2c,gpio,dialout "${APP_USER}"
msg "    ${APP_USER} ist jetzt in: i2c, gpio, dialout" "    ${APP_USER} is now in: i2c, gpio, dialout"

# ------------------------------------------------------------ I2C aktivieren
msg "[4/7] I2C aktivieren" "[4/7] Enable I2C"
NEUSTART_NOETIG=0
if command -v raspi-config >/dev/null 2>&1; then
    raspi-config nonint do_i2c 0 || true
fi
CONFIG_TXT=""
if [[ -f /boot/firmware/config.txt ]]; then
    CONFIG_TXT=/boot/firmware/config.txt
elif [[ -f /boot/config.txt ]]; then
    CONFIG_TXT=/boot/config.txt
fi
if [[ -n "${CONFIG_TXT}" ]]; then
    # Raspberry Pi OS: I2C über das Geräte-Overlay einschalten
    if ! grep -Eq '^[[:space:]]*dtparam=i2c_arm=on' "${CONFIG_TXT}"; then
        printf '\n# Raumklima: I2C für den AHT20-Sensor\ndtparam=i2c_arm=on\n' >> "${CONFIG_TXT}"
        msg "    dtparam=i2c_arm=on in ${CONFIG_TXT} ergänzt" \
            "    added dtparam=i2c_arm=on to ${CONFIG_TXT}"
        NEUSTART_NOETIG=1
    else
        msg "    I2C ist in ${CONFIG_TXT} schon aktiv" "    I2C is already active in ${CONFIG_TXT}"
    fi
    # /dev/i2c-1 braucht zusätzlich das Kernel-Modul i2c-dev
    if ! grep -rqs '^i2c-dev' /etc/modules-load.d /etc/modules 2>/dev/null; then
        mkdir -p /etc/modules-load.d
        echo "i2c-dev" > /etc/modules-load.d/raumklima-i2c.conf
        modprobe i2c-dev 2>/dev/null || true
        msg "    i2c-dev wird beim Start geladen" "    i2c-dev will be loaded at boot"
        NEUSTART_NOETIG=1
    fi
else
    # Anderes Linux (z. B. Fedora): I2C ist schon da, nur die Rechte fehlen
    msg "    kein Raspberry-Pi-System – I2C wird nicht umkonfiguriert" \
        "    not a Raspberry Pi – I2C is not reconfigured"
    if [[ -e /dev/i2c-1 ]]; then
        mkdir -p /etc/udev/rules.d
        RULE=/etc/udev/rules.d/60-raumklima-i2c.rules
        echo 'SUBSYSTEM=="i2c-dev", GROUP="i2c", MODE="0660"' > "${RULE}"
        udevadm control --reload-rules 2>/dev/null || true
        udevadm trigger --subsystem-match=i2c-dev 2>/dev/null || true
        msg "    ${RULE} geschrieben (Gruppe i2c darf /dev/i2c-* lesen/schreiben)" \
            "    wrote ${RULE} (group i2c may read/write /dev/i2c-*)"
    fi
fi
[[ -e /dev/i2c-1 ]] || NEUSTART_NOETIG=1

# -------------------------------------------------------- Umgebung (.env)
msg "[5/7] Umgebung (.env) anlegen" "[5/7] Create environment (.env)"
# Im Code gibt es keine eingebauten API-Schlüssel. Open-Meteo und öffentliche
# ntfy-Themen brauchen keinen Schlüssel; NTFY_TOKEN ist optional.
ENV_DATEI="${APP_DIR}/.env"
if [[ ! -f "${ENV_DATEI}" ]]; then
    cat > "${ENV_DATEI}" <<'EOF'
# Raumklima – Umgebungsvariablen (wird beim ersten Start automatisch angelegt)
# Diese Datei enthält Schlüssel. Nicht weitergeben.
PORT=5023
DOKU_URL=http://192.168.1.100/#dokumentation/raumklima
NTFY_TOKEN=
EOF
    chown "${APP_USER}:${APP_USER}" "${ENV_DATEI}"
    chmod 600 "${ENV_DATEI}"
    msg "    ${ENV_DATEI} angelegt" "    created ${ENV_DATEI}"
else
    chown "${APP_USER}:${APP_USER}" "${ENV_DATEI}"
    chmod 600 "${ENV_DATEI}"
    msg "    ${ENV_DATEI} ist schon vorhanden" "    ${ENV_DATEI} already exists"
fi
PORT_WERT="$(grep -E '^PORT=' "${ENV_DATEI}" | tail -1 | cut -d= -f2- | tr -d '[:space:]')"
PORT_WERT="${PORT_WERT:-5023}"

# ---------------------------------------------------------- systemd-Dienste
msg "[6/7] systemd-Dienste einrichten" "[6/7] Set up systemd services"
UNIT_VERZEICHNIS=/etc/systemd/system

schreibe_dienst() {
    local name="$1" beschreibung="$2" skript="$3" extra_gruppen="$4"
    # Eine schon vorhandene fremde Unit sichern, damit uninstall sie wiederherstellen kann
    if [[ -f "${UNIT_VERZEICHNIS}/${name}.service" && ! -f "${UNIT_VERZEICHNIS}/${name}.service.vor-raumklima" ]]; then
        cp -a "${UNIT_VERZEICHNIS}/${name}.service" "${UNIT_VERZEICHNIS}/${name}.service.vor-raumklima"
        msg "    vorhandene Unit gesichert als ${name}.service.vor-raumklima" \
            "    saved existing unit as ${name}.service.vor-raumklima"
    fi
    cat > "${UNIT_VERZEICHNIS}/${name}.service" <<EOF
[Unit]
Description=${beschreibung}
After=network.target

[Service]
Type=simple
User=${APP_USER}
WorkingDirectory=$(dirname "${skript}")
ExecStart=${PYTHON} -u ${skript}
Restart=always
RestartSec=5
SupplementaryGroups=${extra_gruppen}

[Install]
WantedBy=multi-user.target
EOF
    msg "    ${UNIT_VERZEICHNIS}/${name}.service geschrieben" "    wrote ${UNIT_VERZEICHNIS}/${name}.service"
}

schreibe_dienst klima "Raumklima Server" "${APP_DIR}/programm.py" "i2c gpio dialout"
DIENSTE=(klima)

if [[ -f "${APP_DIR}/display.py" ]]; then
    schreibe_dienst display "Raumklima OLED-Anzeige" "${APP_DIR}/display.py" "i2c gpio"
    DIENSTE+=(display)
fi

LCD_DIR=""
for k in "${APP_DIR}/arduino" "${APP_DIR}/../WETTER_ARDUINIO/sketch_oct11a"; do
    if [[ -f "${k}/server.py" ]]; then
        LCD_DIR="$(cd "${k}" && pwd)"
        break
    fi
done
LCD_PFAD="${LCD_DIR}/server.py"
if [[ -n "${LCD_DIR}" && -f "${LCD_PFAD}" ]]; then
    schreibe_dienst lcd "Raumklima LCD-Server (Arduino)" "${LCD_PFAD}" "dialout"
    DIENSTE+=(lcd)
fi

systemctl daemon-reload
systemctl enable "${DIENSTE[@]}" >/dev/null
for d in "${DIENSTE[@]}"; do
    if systemctl restart "${d}"; then
        msg "    ${d} gestartet" "    ${d} started"
    else
        msg "    ${d} konnte nicht gestartet werden (sudo journalctl -u ${d} -n 30)" \
            "    ${d} could not be started (sudo journalctl -u ${d} -n 30)"
    fi
done

# ------------------------------------------------------ Sensor prüfen/Start
msg "[7/7] Prüfung" "[7/7] Check"
sleep 2
for d in "${DIENSTE[@]}"; do
    if systemctl is-active --quiet "${d}"; then
        msg "    ${d}: läuft" "    ${d}: running"
    else
        msg "    ${d}: FEHLER (sudo journalctl -u ${d} -n 30)" \
            "    ${d}: ERROR (sudo journalctl -u ${d} -n 30)"
    fi
done

if [[ -e /dev/i2c-1 ]] && command -v i2cdetect >/dev/null 2>&1; then
    if i2cdetect -y 1 2>/dev/null | grep -Eq '(^|[^0-9a-f])38( |$)'; then
        msg "    AHT20 auf Adresse 0x38 gefunden" "    AHT20 found at address 0x38"
    else
        msg "    AHT20 NICHT gefunden (Adresse 0x38). Verkabelung prüfen:" \
            "    AHT20 NOT found (address 0x38). Check wiring:"
        echo "      VIN -> 3,3 V | GND -> GND | SDA -> GPIO 2 | SCL -> GPIO 3"
    fi
elif [[ ${NEUSTART_NOETIG} -eq 1 ]]; then
    msg "    I2C ist jetzt eingeschaltet, aber noch nicht aktiv." \
        "    I2C is enabled now, but not active yet."
    msg "    Bitte einmal neu starten:  sudo reboot" "    Please reboot once:  sudo reboot"
fi

IP_ADRESSE="$(hostname -I 2>/dev/null | awk '{print $1}')"
IP_ADRESSE="${IP_ADRESSE:-<IP-des-Pi>}"
echo
msg "Fertig. Web-Oberfläche:  http://${IP_ADRESSE}:${PORT_WERT}" \
    "Done. Web interface:  http://${IP_ADRESSE}:${PORT_WERT}"
msg "Sensor-Log:              sudo journalctl -u klima -n 20" \
    "Sensor log:              sudo journalctl -u klima -n 20"
msg "Einstellungen (Schlüssel): http://${IP_ADRESSE}:${PORT_WERT}/#einstellungen" \
    "Settings (keys):         http://${IP_ADRESSE}:${PORT_WERT}/#einstellungen"
if [[ ${NEUSTART_NOETIG} -eq 1 ]]; then
    msg "Hinweis: Nach der ersten Einrichtung einmal neu starten (sudo reboot)," \
        "Note: after the first setup, reboot once (sudo reboot),"
    msg "        damit I2C aktiv ist und die neue Gruppe für Anmeldungen gilt." \
        "      so I2C is active and the new group applies to logins."
fi
