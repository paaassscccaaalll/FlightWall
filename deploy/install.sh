#!/usr/bin/env bash
# FlightWall installer for a fresh Raspberry Pi OS Lite (64-bit), Bookworm or Trixie.
#
#   curl -fsSL https://raw.githubusercontent.com/paaassscccaaalll/FlightWall/main/deploy/install.sh | sudo bash
# or, from a clone:
#   sudo ./deploy/install.sh
#
# Idempotent: safe to run again (e.g. after an interrupted install).
# Environment overrides: FLIGHTWALL_REPO, FLIGHTWALL_BRANCH, NO_REBOOT=1
set -euo pipefail

REPO="${FLIGHTWALL_REPO:-https://github.com/paaassscccaaalll/FlightWall.git}"
BRANCH="${FLIGHTWALL_BRANCH:-main}"
BASE=/opt/flightwall
APP=$BASE/app
VENV=$BASE/venv
MATRIX_SRC=$BASE/rpi-rgb-led-matrix
MATRIX_REPO=https://github.com/hzeller/rpi-rgb-led-matrix.git
DATA=/var/lib/flightwall
SVC_USER=flightwall

log()  { printf '\n\033[1;33m==> %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
grep -qi raspberry /proc/device-tree/model 2>/dev/null || die "this is not a Raspberry Pi"

BOOT=/boot/firmware
[ -f $BOOT/config.txt ] || BOOT=/boot
CONFIG_TXT=$BOOT/config.txt
CMDLINE_TXT=$BOOT/cmdline.txt

# ------------------------------------------------------------------ packages
log "Installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q --no-install-recommends \
    git python3 python3-venv python3-dev build-essential cython3 \
    avahi-daemon network-manager iw \
    libjpeg-dev zlib1g-dev libfreetype-dev   # Pillow fallbacks if no wheel

# ------------------------------------------------------------------ user + dirs
log "Creating service user and directories"
id -u $SVC_USER >/dev/null 2>&1 || useradd --system --home-dir $DATA --shell /usr/sbin/nologin $SVC_USER
install -d -m 0755 $BASE
install -d -m 2775 -o $SVC_USER -g $SVC_USER $DATA $DATA/cache

# ------------------------------------------------------------------ code
log "Fetching FlightWall"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." 2>/dev/null && pwd || true)"
if [ -d "$APP/.git" ]; then
    git -C $APP fetch -q origin && git -C $APP reset -q --hard "origin/$BRANCH"
elif [ -n "$SRC_DIR" ] && [ -f "$SRC_DIR/pyproject.toml" ] && [ -d "$SRC_DIR/.git" ] && [ "$SRC_DIR" != "$APP" ]; then
    git clone -q "$SRC_DIR" $APP
    git -C $APP remote set-url origin "$(git -C "$SRC_DIR" remote get-url origin 2>/dev/null || echo "$REPO")"
else
    git clone -q --branch "$BRANCH" "$REPO" $APP
fi

# ------------------------------------------------------------------ python env
log "Creating Python environment"
[ -x $VENV/bin/python ] || python3 -m venv $VENV
$VENV/bin/pip install -q --upgrade pip wheel setuptools
$VENV/bin/pip install -q -e $APP

# ------------------------------------------------------------------ matrix library
log "Building the LED matrix library (takes a few minutes)"
if [ -d $MATRIX_SRC/.git ]; then git -C $MATRIX_SRC pull -q; else git clone -q --depth 1 $MATRIX_REPO $MATRIX_SRC; fi
make -s -C $MATRIX_SRC/lib
if ! $VENV/bin/pip install -q $MATRIX_SRC/bindings/python 2>/dev/null; then
    # older checkouts: Makefile-based build
    $VENV/bin/pip install -q cython
    make -s -C $MATRIX_SRC build-python PYTHON=$VENV/bin/python
    make -s -C $MATRIX_SRC install-python PYTHON=$VENV/bin/python
fi
$VENV/bin/python -c "import rgbmatrix" || die "rgbmatrix Python bindings failed to install"

# ------------------------------------------------------------------ boot config
log "Configuring boot options (audio off, isolcpus=3)"
cp -n $CONFIG_TXT $CONFIG_TXT.flightwall-backup || true
cp -n $CMDLINE_TXT $CMDLINE_TXT.flightwall-backup || true
# onboard audio shares the PWM hardware the matrix library uses
if grep -q '^dtparam=audio=' $CONFIG_TXT; then
    sed -i 's/^dtparam=audio=.*/dtparam=audio=off/' $CONFIG_TXT
else
    echo 'dtparam=audio=off' >> $CONFIG_TXT
fi
echo 'blacklist snd_bcm2835' > /etc/modprobe.d/flightwall-no-audio.conf
# Bluetooth not needed; saves a little power
grep -q '^dtoverlay=disable-bt' $CONFIG_TXT || echo 'dtoverlay=disable-bt' >> $CONFIG_TXT
# one core reserved for refreshing the panel (cmdline.txt is a single line!)
grep -q 'isolcpus=3' $CMDLINE_TXT || sed -i '1 s/$/ isolcpus=3/' $CMDLINE_TXT

# ------------------------------------------------------------------ hostname / mDNS
log "Setting hostname to flightwall (http://flightwall.local)"
hostnamectl set-hostname flightwall
if grep -q '^127\.0\.1\.1' /etc/hosts; then
    sed -i 's/^127\.0\.1\.1.*/127.0.1.1\tflightwall/' /etc/hosts
else
    echo -e '127.0.1.1\tflightwall' >> /etc/hosts
fi
systemctl enable --now avahi-daemon

# ------------------------------------------------------------------ system snippets
log "Installing services and system settings"
install -m 0644 $APP/deploy/flightwall.env /etc/default/flightwall
install -m 0644 $APP/deploy/tmpfiles-flightwall.conf /etc/tmpfiles.d/flightwall.conf
systemd-tmpfiles --create /etc/tmpfiles.d/flightwall.conf
install -d /etc/systemd/journald.conf.d
install -m 0644 $APP/deploy/journald-flightwall.conf /etc/systemd/journald.conf.d/flightwall.conf
install -d /etc/NetworkManager/dnsmasq-shared.d
install -m 0644 $APP/deploy/nm-captive.conf /etc/NetworkManager/dnsmasq-shared.d/flightwall-captive.conf
install -d -m 0755 /etc/polkit-1/rules.d
install -m 0644 $APP/deploy/polkit-flightwall.rules /etc/polkit-1/rules.d/50-flightwall.rules
install -m 0440 $APP/deploy/sudoers-flightwall /etc/sudoers.d/flightwall
visudo -cf /etc/sudoers.d/flightwall >/dev/null || die "sudoers file invalid"
chmod 0755 $APP/deploy/update.sh

for unit in flightwall-renderer flightwall-web flightwall-netwatch; do
    install -m 0644 $APP/deploy/systemd/$unit.service /etc/systemd/system/$unit.service
done
systemctl daemon-reload
systemctl enable flightwall-renderer flightwall-web flightwall-netwatch

# ------------------------------------------------------------------ done
IP=$(hostname -I | awk '{print $1}')
log "FlightWall installed. After the reboot open http://flightwall.local (or http://$IP)."
if [ "${NO_REBOOT:-0}" != "1" ]; then
    log "Rebooting in 5 s (boot config changes need it)"
    sleep 5
    systemctl reboot
fi
