#!/usr/bin/env bash
# FlightWall updater with automatic rollback. Runs as root.
#
#   update.sh --check     fetch and print JSON {"current","latest","available"}
#   update.sh             install the latest version; roll back if it does not come up healthy
#
# The web UI starts the install detached from itself (it restarts during the update):
#   sudo systemd-run --unit=flightwall-update --collect /opt/flightwall/app/deploy/update.sh
# Progress is written to /run/flightwall/update.json.
set -uo pipefail

APP=/opt/flightwall/app
VENV=/opt/flightwall/venv
BRANCH="${FLIGHTWALL_BRANCH:-main}"
STATE=/run/flightwall/update.json
HEALTH_TIMEOUT=90
SERVICES="flightwall-renderer flightwall-web flightwall-netwatch"

state() {  # state <phase> <message>   (messages contain no quotes/backslashes)
    # /run/flightwall is root-owned; temp file + mv so readers never see a torn file
    local tmp
    tmp=$(mktemp "$STATE.XXXXXX") || return 0
    printf '{"phase":"%s","message":"%s","ts":%s}\n' "$1" "$2" "$(date +%s.%N)" > "$tmp"
    chmod 0644 "$tmp" && mv -f "$tmp" "$STATE"
    echo "[update] $1: $2"
}

# one updater at a time (check or install); lock lives in root-only /run
exec 9>/run/flightwall-update.lock
if ! flock -n 9; then
    [ "${1:-}" = "--check" ] && echo '{"error":"busy"}' && exit 1
    echo "[update] another update is running"; exit 1
fi

# rollback data lives in a fresh root-only dir (never somewhere the web user can write:
# a planted symlink or edited freeze file would make root overwrite files or install anything)
WORK=$(mktemp -d /run/flightwall-update.XXXXXX) || exit 1
trap 'rm -rf "$WORK"' EXIT
FREEZE="$WORK/pip-freeze-before-update.txt"

cd "$APP" || exit 1
CURRENT=$(git rev-parse --short HEAD)

if ! timeout 60 git fetch -q origin "$BRANCH"; then
    [ "${1:-}" = "--check" ] && echo '{"error":"cannot reach update server"}' && exit 1
    state failed "Cannot reach the update server. Is the internet connected?"; exit 1
fi
LATEST=$(git rev-parse --short "origin/$BRANCH")

if [ "${1:-}" = "--check" ]; then
    AVAILABLE=false; [ "$CURRENT" != "$LATEST" ] && AVAILABLE=true
    printf '{"current":"%s","latest":"%s","available":%s}\n' "$CURRENT" "$LATEST" "$AVAILABLE"
    exit 0
fi

if [ "$CURRENT" = "$LATEST" ]; then state done "Already up to date ($CURRENT)."; exit 0; fi

install_rev() {  # install_rev <rev> [freeze-file]
    git reset -q --hard "$1" || return 1
    if [ -n "${2:-}" ] && [ -f "$2" ]; then
        $VENV/bin/pip install -q -r "$2" || return 1    # restore exact old dependencies
    fi
    # setuptools/wheel are in the venv already: no PyPI round-trip for the build backend
    $VENV/bin/pip install -q --no-build-isolation -e "$APP" || return 1
    bash "$APP/deploy/system-files.sh" "$APP" || return 1
}

healthy() {
    # all services active, renderer status fresh, web answers
    local deadline=$(( $(date +%s) + HEALTH_TIMEOUT ))
    sleep 10
    while [ "$(date +%s)" -lt "$deadline" ]; do
        if systemctl is-active -q $SERVICES \
           && $VENV/bin/python - <<'EOF'
import json, time, urllib.request
s = json.load(open("/run/flightwall/status.json"))
assert time.time() - s["ts"] < 10
urllib.request.urlopen("http://127.0.0.1/api/status", timeout=5).read()
EOF
        then return 0; fi
        sleep 3
    done
    return 1
}

$VENV/bin/pip freeze --exclude-editable 2>/dev/null | grep -vi "^rgbmatrix" > "$FREEZE" || rm -f "$FREEZE"

state installing "Installing $LATEST (was $CURRENT)..."
if install_rev "origin/$BRANCH"; then
    systemctl restart $SERVICES
    if healthy; then
        state done "Updated to $LATEST."
        exit 0
    fi
fi

state rolling_back "The new version did not start correctly; going back to $CURRENT..."
if install_rev "$CURRENT" "$FREEZE"; then
    systemctl restart $SERVICES
    if healthy; then
        state failed "Update failed; still running $CURRENT."
        exit 1
    fi
fi
state failed "Update failed and going back did not fully work. Please restart the display (unplug it for 10 seconds)."
exit 2
