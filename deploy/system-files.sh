#!/usr/bin/env bash
# Install/refresh every system file FlightWall owns (units, sudoers, polkit, tmpfiles,
# journald, NetworkManager captive snippet). Used by install.sh and update.sh.
#   system-files.sh <app dir>
set -euo pipefail
APP="${1:-/opt/flightwall/app}"
D="$APP/deploy"

# persistent dirs. Privilege split: the web user (flightwall) may write only its
# config dir; everything root writes lives in root-owned dirs it cannot tamper with.
DATA=/var/lib/flightwall
install -d -m 0755 -o root -g root "$DATA"
install -d -m 2770 -o flightwall-svc -g flightwall-svc "$DATA/config"
install -d -m 0755 -o root -g root "$DATA/cache"
install -d -m 0700 -o root -g root "$DATA/state"

install -m 0644 "$D/flightwall.env" /etc/default/flightwall
install -m 0644 "$D/tmpfiles-flightwall.conf" /etc/tmpfiles.d/flightwall.conf
systemd-tmpfiles --create /etc/tmpfiles.d/flightwall.conf
install -d /etc/systemd/journald.conf.d
install -m 0644 "$D/journald-flightwall.conf" /etc/systemd/journald.conf.d/flightwall.conf
install -d /etc/NetworkManager/dnsmasq-shared.d
install -m 0644 "$D/nm-captive.conf" /etc/NetworkManager/dnsmasq-shared.d/flightwall-captive.conf
install -d -m 0755 /etc/polkit-1/rules.d
install -m 0644 "$D/polkit-flightwall.rules" /etc/polkit-1/rules.d/50-flightwall.rules

# validate sudoers before activating it; a broken file would lock out sudo
tmp=$(mktemp)
install -m 0440 "$D/sudoers-flightwall" "$tmp"
if visudo -cf "$tmp" >/dev/null; then mv "$tmp" /etc/sudoers.d/flightwall; else rm -f "$tmp"; echo "sudoers invalid, kept old" >&2; fi

chmod 0755 "$D/update.sh" "$D/system-files.sh"
for unit in "$D"/systemd/*.service; do
    install -m 0644 "$unit" /etc/systemd/system/
done
systemctl daemon-reload
