#!/bin/bash
# One-shot deployment of the rig spooler on the workstation (deploy/INSTALL.md
# as a script). Idempotent: rerunning it after a git pull is the update path.
#
#   sudo bash deploy/install.sh              # from a checkout of the repo
#
# Assumes: this file lives in the repo checkout to deploy from, `uv` is
# installed for the invoking user, the devices' serial numbers in
# deploy/rigs.toml.example are this workstation's (they are, as of 2026-09-02).
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "run as root: sudo bash $0" >&2
    exit 1
fi

SRC=$(cd "$(dirname "$0")/.." && pwd)          # the checkout we deploy from
DEST=/opt/odt-energy-rig
ADMIN=${SUDO_USER:-leo}                        # the human in group rig, leo
UV=$(sudo -u "$ADMIN" -i bash -lc 'command -v uv' 2>/dev/null || true)
[ -n "$UV" ] || { echo "uv not found for $ADMIN (install: https://docs.astral.sh/uv/)" >&2; exit 1; }

step() { printf '\n== %s\n' "$*"; }

step "groups and users"
groupadd -f rig
groupadd -f rigusers
id rigd >/dev/null 2>&1 || useradd -r -M -d /srv/rig -s /usr/sbin/nologin -G rig,rigusers rigd
usermod -aG rig,rigusers "$ADMIN"

step "spool layout under /srv/rig"
mkdir -p /srv/rig/registry /srv/rig/logs /srv/rig/spool/staging
for d in queue running done failed; do
    install -d -m 2770 -o root -g rigusers /srv/rig/spool/$d
done
chmod 755 /srv/rig /srv/rig/spool /srv/rig/spool/staging
chown rigd:rigd /srv/rig/logs
# a staging dir for the admin; students get theirs with:
#   install -d -m 0700 -o <student> -g <student> /srv/rig/spool/staging/<student>
install -d -m 0700 -o "$ADMIN" -g "$(id -gn "$ADMIN")" /srv/rig/spool/staging/"$ADMIN"

step "config (existing files are left alone)"
[ -e /srv/rig/registry/rigs.toml ] || install -m 644 -o root "$SRC/deploy/rigs.toml.example" /srv/rig/registry/rigs.toml
mkdir -p /etc/odt-rig
[ -e /etc/odt-rig/rigd.toml ] || install -m 644 "$SRC/deploy/rigd.toml.example" /etc/odt-rig/rigd.toml

step "code and venv in $DEST"
if [ -d "$DEST/.git" ]; then
    git -C "$DEST" pull --ff-only
else
    # The GitHub remote is private and root has no key: clone from this checkout.
    git clone -q "$SRC" "$DEST"
fi
# The project needs Python 3.13, newer than the system's. uv downloads one,
# and as root it would put it under /root, unreadable for the rigd service
# user (systemd then fails with 203/EXEC). Keep it in a world-readable place.
export UV_PYTHON_INSTALL_DIR=/opt/uv-python
export UV_CACHE_DIR=/var/cache/uv
mkdir -p "$UV_PYTHON_INSTALL_DIR" "$UV_CACHE_DIR"
"$UV" python install 3.13
case "$(readlink -f "$DEST/.venv/bin/python" 2>/dev/null)" in
    /root/*|/home/*) rm -rf "$DEST/.venv" ;;          # venv from a previous, private interpreter
esac
(cd "$DEST" && "$UV" sync --no-dev)
chmod -R a+rX "$DEST" "$UV_PYTHON_INSTALL_DIR"   # rigd runs the venv as user rigd

step "selftest firmware"
# firmware/build*/ is not in git. rigctl selftest looks for
# firmware/build/rig_selftest-<dut>.elf in $DEST; copy whatever is built here.
# On this host build/ is the RP2040 (Pico 1) and build2/ the RP2350 (Pico 2)
# configuration (README "Firmware bauen").
mkdir -p "$DEST/firmware/build"
for pair in "build2:rp2350" "build:rp2040"; do
    dir=${pair%%:*}; dut=${pair##*:}
    if [ -f "$SRC/firmware/$dir/rig_selftest.elf" ]; then
        platform=$(grep -h '^PICO_PLATFORM:' "$SRC/firmware/$dir/CMakeCache.txt" 2>/dev/null | cut -d= -f2)
        case "$platform" in
            rp2040*)  dut=rp2040 ;;
            rp2350*)  dut=rp2350 ;;
        esac
        install -m 644 "$SRC/firmware/$dir/rig_selftest.elf" "$DEST/firmware/build/rig_selftest-$dut.elf"
        echo "rig_selftest-$dut.elf <- firmware/$dir"
    fi
done

step "openocd for the rigd user"
# rig-run (user rigd) shells out to openocd. The build on this host lives in
# the admin's home (~/.local/opt/openocd, README "Toolchain"), which no other
# user can read. Copy the tree to /opt; openocd finds its scripts relative to
# the binary, so the copy works without rebuilding.
ADMIN_HOME=$(getent passwd "$ADMIN" | cut -d: -f6)
if [ -x /usr/bin/openocd ]; then
    echo "system openocd found: /usr/bin/openocd"
elif [ -x "$ADMIN_HOME/.local/opt/openocd/bin/openocd" ]; then
    rm -rf /opt/openocd
    cp -a "$ADMIN_HOME/.local/opt/openocd" /opt/openocd
    chown -R root:root /opt/openocd
    chmod -R a+rX /opt/openocd
    ln -sfn /opt/openocd/bin/openocd /usr/local/bin/openocd
    /usr/local/bin/openocd --version 2>&1 | head -1
else
    echo "WARNING: no openocd found (neither /usr/bin nor $ADMIN_HOME/.local/opt); rig-run will fail" >&2
fi

step "udev"
rm -f /etc/udev/rules.d/60-odt-rig.rules
install -m 644 "$SRC/udev/70-odt-rig.rules" /etc/udev/rules.d/
udevadm control --reload-rules && udevadm trigger

step "systemd, notify hook, PATH"
install -m 644 "$SRC"/deploy/systemd/*.service /etc/systemd/system/
install -m 755 "$SRC/deploy/rig-mail" /usr/local/bin/rig-mail
install -m 755 "$SRC/deploy/rig-telegram" /usr/local/bin/rig-telegram
install -m 644 "$SRC/deploy/odt-rig.sh" /etc/profile.d/odt-rig.sh   # bash logins
ln -sfn "$DEST/.venv/bin/rigctl" /usr/local/bin/rigctl              # every shell (zsh skips profile.d)
systemctl daemon-reload
systemctl enable --now rigd
systemctl restart rigd                         # pick up new code after a pull

step "acceptance"
sleep 2
ls -l /dev/rig/ 2>/dev/null || echo "(no /dev/rig yet: PPK2 or probe not plugged in?)"
systemctl --no-pager --lines=0 status rigd || true
tail -n 5 /srv/rig/logs/rigd.log 2>/dev/null || true
echo
echo "done. $ADMIN must log out and back in once for the new groups (rig, rigusers) to apply."
echo "then: rigctl selftest rig-a"
