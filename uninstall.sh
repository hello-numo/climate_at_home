#!/usr/bin/env bash
# Macht die Installation rückgängig (Raspberry Pi OS oder Fedora).
# Aufruf:  sudo ./uninstall.sh [--lang de|en] [Optionen]
#
# Fragt im Terminal:
#   1. Soll der Installationsordner gelöscht werden? (Standard: nein)
#   2. Falls ja: auch die Messwerte (klima.db) löschen? (Standard: nein, sie werden gesichert)
#   3. Sollen die Pakete entfernt werden? (Standard: nein)
#
# Optionen (für Aufrufe ohne Terminal):
#   --lang de|en        Sprache (Deutsch oder English)
#   --keep-files        Ordner mit Daten behalten
#   --purge             Ordner und Messwerte löschen
#   --delete-folder     Ordner löschen, Messwerte vorher nach ~/climate_home_messwerte_* sichern
#   --remove-packages   i2c-tools, git, Pillow, pyserial entfernen
#   --user BENUTZER     Benutzer, falls nicht aus der Unit oder sudo erkennbar
#
# Immer entfernt: eigene Dienste klima/display/lcd, udev-Regel, i2c-dev-Moduldatei
# und der von install.sh ergänzte I2C-Eintrag in config.txt. Gab es vor der
# Installation schon eigene Units, werden sie wiederhergestellt. Gruppen werden
# nur entfernt, wenn install.sh den Benutzer erst hineingesetzt hat.

set -euo pipefail

msg() { if [[ "${SPRACHE}" == "en" ]]; then printf '%s\n' "$2"; else printf '%s\n' "$1"; fi; }
ist_ja() { [[ "$1" =~ ^([jJyY]|ja|Ja|yes|Yes)$ ]]; }

SPRACHE=""
MODUS="frage"       # frage | keep | purge | delete_keep_data
PAKETE_WEG=0
APP_USER_ARG=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --lang)
            SPRACHE="${2:-}"
            shift 2
            ;;
        --keep-files)
            MODUS="keep"
            shift
            ;;
        --purge)
            MODUS="purge"
            shift
            ;;
        --delete-folder)
            MODUS="delete_keep_data"
            shift
            ;;
        --remove-packages)
            PAKETE_WEG=1
            shift
            ;;
        --user)
            APP_USER_ARG="${2:-}"
            shift 2
            ;;
        -h|--help)
            sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'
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
    msg "Bitte mit sudo starten:  sudo ./uninstall.sh" "Please start with sudo:  sudo ./uninstall.sh" >&2
    exit 1
fi

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_VERZEICHNIS=/etc/systemd/system
DIENSTE=(klima display lcd)

msg "==> Projektordner: ${APP_DIR}" "==> Project folder: ${APP_DIR}"

# Benutzer aus der Unit lesen, bevor sie gelöscht wird
APP_USER="${APP_USER_ARG:-${SUDO_USER:-}}"
if [[ -z "${APP_USER}" && -f "${UNIT_VERZEICHNIS}/klima.service" ]]; then
    APP_USER="$(grep -E '^User=' "${UNIT_VERZEICHNIS}/klima.service" | head -1 | cut -d= -f2-)"
fi

# --------------------------------------------------------------- Rückfragen
if [[ "${MODUS}" == "frage" ]]; then
    if [[ -t 0 ]]; then
        echo
        if [[ "${SPRACHE}" == "en" ]]; then
            echo "What should happen?"
            read -r -p "1) Delete install folder ${APP_DIR}? [y/N] " a
            ist_ja "${a}" && MODUS="delete_keep_data" || MODUS="keep"
            if [[ "${MODUS}" == "delete_keep_data" ]]; then
                read -r -p "2) Also delete the measurements (klima.db)? [y/N] (N = back up first) " b
                ist_ja "${b}" && MODUS="purge" || MODUS="delete_keep_data"
            fi
            read -r -p "3) Remove packages (i2c-tools, git, Pillow, pyserial)? [y/N] " c
            ist_ja "${c}" && PAKETE_WEG=1 || true
        else
            echo "Was soll passieren?"
            read -r -p "1) Installationsordner ${APP_DIR} löschen? [j/N] " a
            ist_ja "${a}" && MODUS="delete_keep_data" || MODUS="keep"
            if [[ "${MODUS}" == "delete_keep_data" ]]; then
                read -r -p "2) Auch die Messwerte (klima.db) löschen? [j/N] (N = vorher sichern) " b
                ist_ja "${b}" && MODUS="purge" || MODUS="delete_keep_data"
            fi
            read -r -p "3) Pakete (i2c-tools, git, Pillow, pyserial) entfernen? [j/N] " c
            ist_ja "${c}" && PAKETE_WEG=1 || true
        fi
    else
        msg "    kein Terminal – Ordner und Messwerte bleiben erhalten (Optionen siehe --help)" \
            "    no terminal – folder and measurements are kept (options: see --help)"
        MODUS="keep"
    fi
fi

# ----------------------------------------------------------- Dienste stoppen
msg "[1/5] Dienste stoppen und entfernen" "[1/5] Stop and remove services"
ENTFERNT=0
WIEDERHERGESTELLT=()
for d in "${DIENSTE[@]}"; do
    if [[ -f "${UNIT_VERZEICHNIS}/${d}.service.vor-raumklima" ]]; then
        # vor der Installation vorhandene Unit wiederherstellen
        systemctl disable --now "${d}" >/dev/null 2>&1 || true
        mv -f "${UNIT_VERZEICHNIS}/${d}.service.vor-raumklima" "${UNIT_VERZEICHNIS}/${d}.service"
        msg "    ${d}: alte Unit wiederhergestellt" "    ${d}: previous unit restored"
        ENTFERNT=1
        WIEDERHERGESTELLT+=("${d}")
    elif [[ -f "${UNIT_VERZEICHNIS}/${d}.service" ]]; then
        systemctl disable --now "${d}" >/dev/null 2>&1 || true
        rm -f "${UNIT_VERZEICHNIS}/${d}.service"
        msg "    ${d}: gestoppt und Unit entfernt" "    ${d}: stopped and unit removed"
        ENTFERNT=1
    else
        msg "    ${d}: nicht eingerichtet" "    ${d}: not installed"
    fi
done
if [[ ${ENTFERNT} -eq 1 ]]; then
    systemctl daemon-reload
    systemctl reset-failed >/dev/null 2>&1 || true
    for d in "${WIEDERHERGESTELLT[@]}"; do
        systemctl enable "${d}" >/dev/null 2>&1 || true
        systemctl restart "${d}" >/dev/null 2>&1 || true
        msg "    ${d}: wieder gestartet" "    ${d}: started again"
    done
fi

# ---------------------------------------------------------------- Hilfsdateien
msg "[2/5] Hilfsdateien entfernen" "[2/5] Remove helper files"
RULE=/etc/udev/rules.d/60-raumklima-i2c.rules
if [[ -f "${RULE}" ]]; then
    rm -f "${RULE}"
    udevadm control --reload-rules 2>/dev/null || true
    udevadm trigger --subsystem-match=i2c-dev 2>/dev/null || true
    msg "    ${RULE} entfernt" "    removed ${RULE}"
fi

MODUL=/etc/modules-load.d/raumklima-i2c.conf
if [[ -f "${MODUL}" ]]; then
    rm -f "${MODUL}"
    msg "    ${MODUL} entfernt" "    removed ${MODUL}"
fi

CONFIG_TXT=""
if [[ -f /boot/firmware/config.txt ]]; then
    CONFIG_TXT=/boot/firmware/config.txt
elif [[ -f /boot/config.txt ]]; then
    CONFIG_TXT=/boot/config.txt
fi
if [[ -n "${CONFIG_TXT}" ]] && grep -q '^# Raumklima: I2C für den AHT20-Sensor$' "${CONFIG_TXT}"; then
    # nur den Block entfernen, den install.sh angehängt hat
    awk 'skip { skip=0; if ($0=="dtparam=i2c_arm=on") next }
         /^# Raumklima: I2C für den AHT20-Sensor$/ { skip=1; next }
         { print }' "${CONFIG_TXT}" > "${CONFIG_TXT}.neu"
    mv "${CONFIG_TXT}.neu" "${CONFIG_TXT}"
    msg "    I2C-Eintrag aus ${CONFIG_TXT} entfernt (wirkt nach Neustart)" \
        "    removed I2C entry from ${CONFIG_TXT} (takes effect after reboot)"
fi

# ----------------------------------------------------------------- Gruppen
msg "[3/5] Gruppen zurücksetzen" "[3/5] Reset groups"
# Nur Gruppen entfernen, in die install.sh den Benutzer gesetzt hat
GRUPPEN_ENTFERNEN="i2c gpio"
if [[ -f "${APP_DIR}/.raumklima-install" ]] && grep -q '^GROUPS_NEW=' "${APP_DIR}/.raumklima-install"; then
    GRUPPEN_ENTFERNEN="$(grep '^GROUPS_NEW=' "${APP_DIR}/.raumklima-install" | cut -d= -f2- | tr ',' ' ')"
fi
if [[ -n "${APP_USER}" ]] && id -u "${APP_USER}" >/dev/null 2>&1; then
    for g in ${GRUPPEN_ENTFERNEN}; do
        if id -nG "${APP_USER}" | grep -qw "${g}"; then
            gpasswd -d "${APP_USER}" "${g}" >/dev/null 2>&1 || true
            msg "    ${APP_USER} aus Gruppe '${g}' entfernt" "    removed ${APP_USER} from group '${g}'"
        fi
    done
else
    msg "    kein Benutzer bekannt – Gruppen bleiben unverändert" \
        "    no user known – groups stay unchanged"
fi

# ----------------------------------------------------- Pakete (optional)
if [[ ${PAKETE_WEG} -eq 1 ]]; then
    msg "[4/5] Pakete entfernen" "[4/5] Remove packages"
    if command -v apt-get >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get remove -y -qq i2c-tools python3-pil python3-serial >/dev/null 2>&1 || true
    elif command -v dnf >/dev/null 2>&1; then
        dnf remove -y -q i2c-tools python3-pillow python3-pyserial >/dev/null 2>&1 || true
    fi
    msg "    Pakete entfernt (soweit vorhanden)" "    packages removed (if present)"
else
    msg "[4/5] Pakete bleiben installiert" "[4/5] Packages stay installed"
fi

# ---------------------------------------------------------- Dateien/Ordner
msg "[5/5] Installationsordner" "[5/5] Install folder"
GELOESCHT=0
if [[ -f "${APP_DIR}/.raumklima-install" ]]; then
    if [[ "${MODUS}" == "delete_keep_data" || "${MODUS}" == "purge" ]]; then
        if [[ "${MODUS}" == "delete_keep_data" && -f "${APP_DIR}/klima.db" ]]; then
            HOME_DIR="$(getent passwd "${APP_USER:-${SUDO_USER:-root}}" 2>/dev/null | cut -d: -f6)"
            HOME_DIR="${HOME_DIR:-/root}"
            SICHER="${HOME_DIR}/climate_home_messwerte_$(date +%Y%m%d_%H%M%S)"
            mkdir -p "${SICHER}"
            mv "${APP_DIR}"/klima.db* "${SICHER}/" 2>/dev/null || true
            chown -R "${APP_USER:-root}:${APP_USER:-root}" "${SICHER}" 2>/dev/null || true
            msg "    Messwerte gesichert in: ${SICHER}" "    measurements backed up to: ${SICHER}"
        fi
        cd /
        rm -rf "${APP_DIR}"
        GELOESCHT=1
        if [[ "${MODUS}" == "purge" ]]; then
            msg "    ${APP_DIR} gelöscht (inkl. klima.db und .env)" \
                "    deleted ${APP_DIR} (including klima.db and .env)"
        else
            msg "    ${APP_DIR} gelöscht (.env und Programmdateien weg, klima.db gesichert)" \
                "    deleted ${APP_DIR} (.env and program files removed, klima.db backed up)"
        fi
    else
        msg "    ${APP_DIR} bleibt erhalten" "    ${APP_DIR} stays"
    fi
else
    msg "    ${APP_DIR} ist kein Installationsordner (kein Marker) – bleibt erhalten" \
        "    ${APP_DIR} is not an install folder (no marker) – stays"
fi

echo
if [[ ${GELOESCHT} -eq 1 ]]; then
    msg "Fertig. Die Installation ist rückgängig gemacht." \
        "Done. The installation has been removed."
else
    msg "Fertig. Dienste und Hilfsdateien sind entfernt." \
        "Done. Services and helper files are removed."
fi
if [[ ${PAKETE_WEG} -eq 0 ]]; then
    msg "Pakete (i2c-tools, git, Pillow, pyserial) bleiben – ggf. mit --remove-packages entfernen." \
        "Packages (i2c-tools, git, Pillow, pyserial) stay – use --remove-packages to remove them."
fi
