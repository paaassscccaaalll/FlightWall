#!/usr/bin/env bash
# FlightWall installer for a fresh Raspberry Pi OS Lite (64-bit), Bookworm or Trixie.
#
#   curl -fsSL https://raw.githubusercontent.com/paaassscccaaalll/FlightWall/main/deploy/install.sh | sudo bash
# or, from a clone:
#   sudo ./deploy/install.sh
#
# Idempotent: safe to run again (e.g. after an interrupted install).
# Environment overrides: FLIGHTWALL_REPO, FLIGHTWALL_BRANCH, MATRIX_REF, NO_REBOOT=1
#
# Everything runs inside main(), called on the last line, so a download cut off
# half-way through `curl | bash` executes nothing.
set -euo pipefail

main() {
REPO="${FLIGHTWALL_REPO:-https://github.com/paaassscccaaalll/FlightWall.git}"
BRANCH="${FLIGHTWALL_BRANCH:-main}"
BASE=/opt/flightwall
APP=$BASE/app
VENV=$BASE/venv
MATRIX_SRC=$BASE/rpi-rgb-led-matrix
MATRIX_REPO=https://github.com/hzeller/rpi-rgb-led-matrix.git
# pinned upstream commit (2026-12-11); the Python build lives at the repo root
# (pyproject.toml, scikit-build-core + cython). Override with MATRIX_REF=<sha|branch>.
MATRIX_REF="${MATRIX_REF:-0669a0e0257104a5da40d41aa81b5b07ebdac209}"
DATA=/var/lib/flightwall
SVC_USER=flightwall-svc   # service account of the web UI (not 'flightwall': people often pick that as their login name)

log()  { printf '\n\033[1;33m==> %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
# the web UI runs as a locked-down system account; a login user of that name would
# hand the web UI its sudo rights
if id -u $SVC_USER >/dev/null 2>&1 && [ "$(id -u $SVC_USER)" -ge 1000 ]; then
    die "a login user named '$SVC_USER' exists; FlightWall needs that name for its service account"
fi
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
    git python3 python3-venv python3-dev build-essential cmake cython3 \
    avahi-daemon network-manager polkitd iw \
    libjpeg-dev zlib1g-dev libfreetype-dev   # Pillow fallbacks if no wheel

# ------------------------------------------------------------------ user + dirs
log "Creating service user and directories"
id -u $SVC_USER >/dev/null 2>&1 || useradd --system --home-dir $DATA --shell /usr/sbin/nologin $SVC_USER
# video: vcgencmd (temperature/undervoltage on the health page) needs /dev/vchiq
usermod -aG video $SVC_USER
install -d -m 0755 $BASE
install -d -m 0755 -o root -g root $DATA   # subdirs + owners: system-files.sh

# ------------------------------------------------------------------ code
log "Fetching FlightWall"
SRC_DIR=""
# only when run as a real file from a clone (not via curl | bash)
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
fi
if [ -d "$APP/.git" ]; then
    git -C $APP fetch -q origin && git -C $APP reset -q --hard "origin/$BRANCH"
elif [ -n "$SRC_DIR" ] && [ -d "$SRC_DIR/.git" ] && [ "$SRC_DIR" != "$APP" ]; then
    git -c safe.directory="$SRC_DIR" clone -q "$SRC_DIR" $APP
    git -C $APP remote set-url origin "$REPO"
    git -C $APP fetch -q origin || true
else
    git clone -q --branch "$BRANCH" "$REPO" $APP
fi

# ------------------------------------------------------------------ python env
log "Creating Python environment"
[ -x $VENV/bin/python ] || python3 -m venv $VENV
$VENV/bin/pip install -q --upgrade pip wheel setuptools
$VENV/bin/pip install -q --no-build-isolation -e $APP

# ------------------------------------------------------------------ matrix library
log "Building the LED matrix library (takes several minutes on a Pi 3)"
if [ ! -d $MATRIX_SRC/.git ]; then git clone -q $MATRIX_REPO $MATRIX_SRC; fi
git -C $MATRIX_SRC fetch -q origin
git -C $MATRIX_SRC checkout -q --detach "$MATRIX_REF"
# The fast SetImage() path reads Pillow's internal image struct, so the build needs
# Pillow's C headers of exactly the installed Pillow version (not shipped by pip or
# Debian). Fetch just src/libImaging of that release tag.
PIL_VER=$($VENV/bin/python -c "import PIL; print(PIL.__version__)")
PIL_HDR=$BASE/pillow-headers/$PIL_VER
if [ ! -f "$PIL_HDR/Imaging.h" ]; then
    tmp=$(mktemp -d)
    git clone -q --depth 1 --branch "$PIL_VER" --filter=blob:none --sparse \
        https://github.com/python-pillow/Pillow.git "$tmp/pillow"
    git -C "$tmp/pillow" sparse-checkout set src/libImaging
    install -d "$PIL_HDR"
    cp "$tmp"/pillow/src/libImaging/*.h "$PIL_HDR"/
    rm -rf "$tmp"
fi
[ -f "$PIL_HDR/Imaging.h" ] || die "could not fetch the Pillow $PIL_VER headers"

MARK=$BASE/.matrix-built            # "<matrix commit> pillow-<version>"; read by the renderer
WANT="$MATRIX_REF pillow-$PIL_VER"
if $VENV/bin/python -c "import rgbmatrix" 2>/dev/null && [ "$(cat $MARK 2>/dev/null)" = "$WANT" ]; then
    echo "already built, skipping"
else
    # one compiler at a time: parallel C++ jobs exhaust the Pi 3 A+'s 512 MB and the
    # board swaps itself into a stand-still (even SSH stops answering)
    CPATH="$PIL_HDR" CMAKE_BUILD_PARALLEL_LEVEL=1 MAKEFLAGS=-j1 \
        $VENV/bin/pip install --force-reinstall --no-deps $MATRIX_SRC
fi
$VENV/bin/python -c "import rgbmatrix" && echo "$WANT" > $MARK || die "rgbmatrix Python bindings failed to install"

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
    printf '127.0.1.1\tflightwall\n' >> /etc/hosts
fi
systemctl enable --now avahi-daemon

# ------------------------------------------------------------------ services
log "Installing services and system settings"
bash $APP/deploy/system-files.sh $APP
systemctl enable flightwall-renderer flightwall-web flightwall-netwatch

# ------------------------------------------------------------------ done
IP=$(hostname -I | awk '{print $1}')
log "FlightWall installed. After the reboot open http://flightwall.local (or http://$IP)."
if [ "${NO_REBOOT:-0}" != "1" ]; then
    log "Rebooting in 5 s (boot config changes need it)"
    sleep 5
    systemctl reboot
fi
}

main "$@"
