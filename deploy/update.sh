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
HEALTH_TIMEOUT=60

state() {  # state <phase> <message>
    printf '{"phase":"%s","message":"%s","ts":%s}\n' "$1" "$2" "$(date +%s)" > "$STATE.tmp" && mv "$STATE.tmp" "$STATE"
    echo "[update] $1: $2"
}

cd "$APP" || exit 1
git config --global --add safe.directory "$APP" 2>/dev/null || true
CURRENT=$(git rev-parse --short HEAD)

if ! git fetch -q origin "$BRANCH"; then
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

install_rev() {
    git reset -q --hard "$1" && $VENV/bin/pip install -q -e "$APP"
}

healthy() {
    # both services active, renderer status fresh, web answers
    local deadline=$(( $(date +%s) + HEALTH_TIMEOUT ))
    sleep 10
    while [ "$(date +%s)" -lt "$deadline" ]; do
        if systemctl is-active -q flightwall-renderer && systemctl is-active -q flightwall-web \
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

state installing "Installing $LATEST (was $CURRENT)…"
if install_rev "origin/$BRANCH"; then
    systemctl restart flightwall-renderer flightwall-web
    if healthy; then
        # unit files / system snippets may have changed: refresh them
        for u in "$APP"/deploy/systemd/*.service; do install -m 0644 "$u" /etc/systemd/system/; done
        systemctl daemon-reload
        state done "Updated to $LATEST."
        exit 0
    fi
fi

state rolling_back "The new version did not start correctly; going back to $CURRENT…"
install_rev "$CURRENT"
systemctl restart flightwall-renderer flightwall-web
state failed "Update failed; still running $CURRENT."
exit 1
