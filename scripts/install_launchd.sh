#!/usr/bin/env bash
# Installe (ou réinstalle) les routines dans launchd.
#   scripts/install_launchd.sh                     installe toutes les routines
#   scripts/install_launchd.sh morning|evening|awake   installe une seule routine
#   scripts/install_launchd.sh [routine] --test    installe puis lance immédiatement une exécution
#   scripts/install_launchd.sh [routine] --remove  désinstalle
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DOMAIN="gui/$(id -u)"

ROUTINES=(morning evening awake)
MODE=""
for arg in "$@"; do
    case "$arg" in
        morning|evening|awake) ROUTINES=("$arg") ;;
        --test|--remove) MODE="$arg" ;;
        *) echo "Argument inconnu : $arg" >&2; exit 2 ;;
    esac
done

if [[ "$MODE" != "--remove" && ! -x "$PROJECT_DIR/.venv/bin/python" ]]; then
    echo "Environnement .venv introuvable : python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
    exit 1
fi

for routine in "${ROUTINES[@]}"; do
    LABEL="com.willem.assistant.$routine"
    TEMPLATE="$PROJECT_DIR/scripts/$LABEL.plist"
    TARGET="$HOME/Library/LaunchAgents/$LABEL.plist"
    case "$routine" in
        morning) SLOTS="06h00, relances à 08h, 10h et 12h si besoin" ;;
        evening) SLOTS="19h00, relances à 21h et 23h si besoin" ;;
        awake) SLOTS="Mac éveillé de 06h41 à 17h45 en semaine (caffeinate -i, l'écran peut s'éteindre)" ;;
    esac

    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true

    if [[ "$MODE" == "--remove" ]]; then
        rm -f "$TARGET"
        echo "Routine $routine désinstallée."
        continue
    fi

    mkdir -p "$PROJECT_DIR/logs" "$HOME/Library/LaunchAgents"
    sed "s|__PROJECT_DIR__|$PROJECT_DIR|g" "$TEMPLATE" > "$TARGET"
    plutil -lint "$TARGET" >/dev/null
    launchctl bootstrap "$DOMAIN" "$TARGET"
    echo "Routine $routine installée : $SLOTS ($TARGET)."

    if [[ "$MODE" == "--test" ]]; then
        launchctl kickstart -k "$DOMAIN/$LABEL"
        echo "Exécution de test lancée. Suivi : tail -f \"$PROJECT_DIR/logs/launchd.$routine.err.log\""
    fi
done
