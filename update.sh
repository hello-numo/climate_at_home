#!/usr/bin/env bash
# Prüft, ob es eine neue Version im Repository gibt, und installiert sie auf Wunsch.
# Aufruf:  ./update.sh [--lang de|en] [--yes|--no]
#
#   --yes   Update installieren, ohne zu fragen
#   --no    nur prüfen, nicht installieren
#
# Das Skript holt neue Commits per git fetch. Sind neue da, fragt es.
# .env und klima.db bleiben unberührt (sie sind nicht im Repository).

set -euo pipefail

msg() { if [[ "${SPRACHE}" == "en" ]]; then printf '%s\n' "$2"; else printf '%s\n' "$1"; fi; }
ist_ja() { [[ "$1" =~ ^([jJyY]|ja|Ja|yes|Yes)$ ]]; }

SPRACHE=""
ANTWORT_FEST=""   # "" = fragen, "ja" = installieren, "nein" = nur prüfen
while [[ $# -gt 0 ]]; do
    case "$1" in
        --lang)
            SPRACHE="${2:-}"
            shift 2
            ;;
        --yes)
            ANTWORT_FEST="ja"
            shift
            ;;
        --no)
            ANTWORT_FEST="nein"
            shift
            ;;
        -h|--help)
            sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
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

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
msg "==> Projektordner: ${APP_DIR}" "==> Project folder: ${APP_DIR}"

# --------------------------------------------------------------- Vorprüfung
if ! command -v git >/dev/null 2>&1; then
    msg "git fehlt. Bitte installieren: sudo apt install git  (oder: sudo dnf install git)" \
        "git is missing. Please install it: sudo apt install git  (or: sudo dnf install git)" >&2
    exit 1
fi
if [[ ! -d "${APP_DIR}/.git" ]]; then
    msg "Kein Git-Repository in ${APP_DIR}. Update nur für Installationen aus git clone." \
        "No git repository in ${APP_DIR}. Updates only work for installations from git clone." >&2
    exit 1
fi
cd "${APP_DIR}"

# -------------------------------------------------------- Neue Version holen
msg "Suche nach Updates …" "Looking for updates …"
if ! git fetch --quiet origin 2>/dev/null; then
    msg "Repository nicht erreichbar. Bitte Netzwerk prüfen." \
        "Repository not reachable. Please check the network." >&2
    exit 1
fi

# Vergleichsbranch: Upstream des aktuellen Branches, sonst origin/main
UPSTREAM="$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || echo origin/main)"
if ! git rev-parse --verify --quiet "${UPSTREAM}" >/dev/null; then
    msg "Kein Vergleichsbranch (${UPSTREAM}) gefunden." "No branch to compare (${UPSTREAM}) found." >&2
    exit 1
fi

LOKAL="$(git rev-parse HEAD)"
REMOTE="$(git rev-parse "${UPSTREAM}")"
if [[ "${LOKAL}" == "${REMOTE}" ]]; then
    msg "Alles aktuell – keine neue Version." "Everything is up to date – no new version."
    exit 0
fi
if git merge-base --is-ancestor "${REMOTE}" HEAD; then
    msg "Die lokale Version ist neuer als das Repository – kein Update." \
        "The local version is newer than the repository – no update."
    exit 0
fi

NEU="$(git rev-list --count "HEAD..${REMOTE}")"
msg "Neue Version verfügbar: ${NEU} neue(r) Commit(s)." "New version available: ${NEU} new commit(s)."
echo "----------------------------------------"
git --no-pager log --oneline "HEAD..${REMOTE}" | head -10
echo "----------------------------------------"

# ------------------------------------------------------------------ Fragen
if [[ -z "${ANTWORT_FEST}" ]]; then
    if [[ -t 0 ]]; then
        if [[ "${SPRACHE}" == "en" ]]; then
            read -r -p "Install update? [y/N] " a
        else
            read -r -p "Update installieren? [j/N] " a
        fi
        ist_ja "${a}" && ANTWORT_FEST="ja" || ANTWORT_FEST="nein"
    else
        msg "Kein Terminal – Update wird nicht installiert (mit --yes installieren)." \
            "No terminal – update not installed (use --yes to install)."
        ANTWORT_FEST="nein"
    fi
fi
if [[ "${ANTWORT_FEST}" != "ja" ]]; then
    msg "Update nicht installiert." "Update not installed."
    exit 0
fi

# ------------------------------------------------------------ Installieren
msg "Installiere Update …" "Installing update …"
if ! git pull --ff-only --quiet; then
    msg "Update fehlgeschlagen. Bitte prüfen: git status" \
        "Update failed. Please check: git status" >&2
    exit 1
fi
msg "Dateien sind aktualisiert. .env und klima.db bleiben erhalten." \
    "Files are updated. .env and klima.db are kept."

# Dienste neu starten (nur wenn sie eingerichtet sind)
DIENSTE=()
for d in klima display lcd; do
    [[ -f "/etc/systemd/system/${d}.service" ]] && DIENSTE+=("${d}")
done
if [[ ${#DIENSTE[@]} -eq 0 ]]; then
    msg "Keine Dienste eingerichtet – nichts neu zu starten." \
        "No services installed – nothing to restart."
elif [[ "${EUID}" -eq 0 ]]; then
    systemctl daemon-reload
    systemctl restart "${DIENSTE[@]}"
    sleep 1
    for d in "${DIENSTE[@]}"; do
        if systemctl is-active --quiet "${d}"; then
            msg "    ${d}: neu gestartet und läuft" "    ${d}: restarted and running"
        else
            msg "    ${d}: FEHLER (sudo journalctl -u ${d} -n 30)" \
                "    ${d}: ERROR (sudo journalctl -u ${d} -n 30)"
        fi
    done
else
    msg "Bitte Dienste neu starten:  sudo systemctl restart ${DIENSTE[*]}" \
        "Please restart the services:  sudo systemctl restart ${DIENSTE[*]}"
fi
msg "Update fertig." "Update done."
