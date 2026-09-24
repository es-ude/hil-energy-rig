#!/bin/bash
# Deployment of the rig spooler on the workstation (deploy/INSTALL.md as a
# script). Installs FROM GITHUB, never from the checkout it is started in:
# by default the newest v* tag, or the ref given as the first argument.
# Idempotent: rerunning it is the update path.
#
#   sudo bash deploy/install.sh [ref]        # first time, from any checkout
#   sudo rig-install [ref]                   # afterwards, from anywhere
#
# Assumes: `uv` is installed for the invoking user, who also has the SSH key
# for the (private) GitHub repo; the arm-none-eabi toolchain and the pico-sdk
# (PICO_SDK_PATH, default ~/work/pico-sdk) for the selftest firmware.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "run as root: sudo bash $0" >&2
    exit 1
fi

DEST=/opt/odt-energy-rig
REPO=git@github.com:LeoBuron/odt-energy-rig.git
ADMIN=${SUDO_USER:-leo}                        # the human in group rig, leo
REF=${1:-}                                     # empty: newest v* tag
ADMIN_HOME=$(getent passwd "$ADMIN" | cut -d: -f6)
as_admin() { sudo -u "$ADMIN" -H "$@"; }
UV=$(sudo -u "$ADMIN" -i bash -lc 'command -v uv' 2>/dev/null || true)
[ -n "$UV" ] || { echo "uv not found for $ADMIN (install: https://docs.astral.sh/uv/)" >&2; exit 1; }

step() { printf '\n== %s\n' "$*"; }

if [ "${RIG_INSTALL_STAGE:-}" != 2 ]; then
    step "source from GitHub into $DEST"
    if [ ! -d "$DEST/.git" ]; then
        rm -rf "$DEST"
        install -d -o "$ADMIN" "$DEST"         # /opt is root's; the admin clones into an empty dir
        as_admin git clone -q "$REPO" "$DEST"
    fi
    chown -R "$ADMIN" "$DEST"                  # git runs as the admin (SSH key), root installs
    as_admin git -C "$DEST" remote set-url origin "$REPO"   # older installs cloned from the checkout
    if [ -n "$(as_admin git -C "$DEST" status --porcelain)" ]; then
        echo "$DEST has local changes; git stash or checkout there first" >&2
        exit 1
    fi
    as_admin git -C "$DEST" fetch -q --tags --prune --prune-tags origin   # a tag withdrawn on GitHub goes away here too
    if [ -z "$REF" ]; then
        REF=$(as_admin git -C "$DEST" tag -l 'v[0-9]*' | sort -V | tail -n 1)
        [ -n "$REF" ] || { echo "no v* tag on origin; pass a ref (e.g. master)" >&2; exit 1; }
    fi
    if as_admin git -C "$DEST" show-ref -q --verify "refs/remotes/origin/$REF"; then
        as_admin git -C "$DEST" checkout -q -B "$REF" "origin/$REF"
    else
        as_admin git -C "$DEST" checkout -q --detach "$REF"
    fi
    echo "$DEST at $(as_admin git -C "$DEST" describe --tags --always) ($REF)"
    RIG_INSTALL_STAGE=2 exec bash "$DEST/deploy/install.sh" "$REF"   # the fetched version of this script
fi
SRC=$DEST                                      # every file below comes from the fetched tree

step "groups and users"
groupadd -f rig
groupadd -f rigusers
groupadd -f rigd       # primary group of the rigd user; rigd.service and the token file rely on it
id rigd >/dev/null 2>&1 || useradd -r -M -d /srv/rig -s /usr/sbin/nologin -G rig,rigusers rigd
GROUPS_BEFORE=$(id -nG "$ADMIN")
usermod -aG rig,rigusers "$ADMIN"
RELOGIN=$([ "$(id -nG "$ADMIN")" = "$GROUPS_BEFORE" ] && echo no || echo yes)

step "spool layout under /srv/rig"
mkdir -p /srv/rig/registry /srv/rig/logs /srv/rig/spool/staging
for d in queue running done failed; do
    install -d -m 2770 -o root -g rigusers /srv/rig/spool/$d
done
chmod 755 /srv/rig /srv/rig/spool /srv/rig/spool/staging
chown rigd:rigd /srv/rig/logs
# a staging dir for the admin; students get theirs with deploy/add-rig-user.sh:
#   sudo bash deploy/add-rig-user.sh <student>
install -d -m 0700 -o "$ADMIN" -g "$(id -gn "$ADMIN")" /srv/rig/spool/staging/"$ADMIN"

step "config (existing files are left alone)"
[ -e /srv/rig/registry/rigs.toml ] || install -m 644 -o root "$SRC/deploy/rigs.toml.example" /srv/rig/registry/rigs.toml
mkdir -p /etc/odt-rig
[ -e /etc/odt-rig/rigd.toml ] || install -m 644 "$SRC/deploy/rigd.toml.example" /etc/odt-rig/rigd.toml

step "venv in $DEST"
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
# Built from the fetched sources, one elf per DUT, as the admin (toolchain
# and pico-sdk are theirs). One run checks all eight channels D0..D7 (since
# v0.3.0; the -hi elfs for D4..D7 are gone and removed here). rigctl selftest
# looks for firmware/build/rig_selftest-<dut>.elf; the .stamp next to each is
# what `rigctl version` prints. No toolchain: keep whatever elfs are there.
PICO_SDK_PATH=${PICO_SDK_PATH:-$ADMIN_HOME/work/pico-sdk}
mkdir -p "$DEST/firmware/build"
rm -f "$DEST"/firmware/build/rig_selftest-*-hi.elf "$DEST"/firmware/build/rig_selftest-*-hi.elf.stamp
if [ -d "$PICO_SDK_PATH" ] && command -v arm-none-eabi-gcc >/dev/null && command -v cmake >/dev/null; then
    stamp="$(as_admin git -C "$DEST" describe --tags --always --dirty) $(date -Iseconds)"
    for pair in "pico2:rp2350" "pico:rp2040"; do
        board=${pair%%:*}; dut=${pair##*:}
        bdir="$DEST/firmware/build-$dut"
        as_admin cmake -S "$DEST/firmware" -B "$bdir" -G Ninja -DPICO_SDK_PATH="$PICO_SDK_PATH" \
            -DPICO_BOARD="$board" >/dev/null
        as_admin cmake --build "$bdir" --target rig_selftest >/dev/null
        install -m 644 "$bdir/rig_selftest.elf" "$DEST/firmware/build/rig_selftest-$dut.elf"
        echo "$stamp" > "$DEST/firmware/build/rig_selftest-$dut.elf.stamp"
        echo "rig_selftest-$dut.elf <- $board, $stamp"
    done
else
    echo "WARNING: no pico-sdk at $PICO_SDK_PATH or no arm-none-eabi-gcc/cmake: selftest elfs not rebuilt" >&2
    echo "         elfs from before v0.3.0 have no D4..D7 signature: rigctl selftest fails with 'D4: 0 pulses'" >&2
fi

step "openocd for the rigd user"
# rig-run (user rigd) shells out to openocd. The build on this host lives in
# the admin's home (~/.local/opt/openocd, README "Toolchain"), which no other
# user can read. Copy the tree to /opt; openocd finds its scripts relative to
# the binary, so the copy works without rebuilding.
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
install -m 644 "$SRC"/deploy/systemd/*.service "$SRC"/deploy/systemd/*.timer /etc/systemd/system/
install -m 755 "$SRC/deploy/rig-mail" /usr/local/bin/rig-mail
install -m 755 "$SRC/deploy/rig-telegram" /usr/local/bin/rig-telegram
install -m 755 "$SRC/deploy/rig-version-check" /usr/local/bin/rig-version-check
ln -sfn "$DEST/deploy/install.sh" /usr/local/bin/rig-install
printf 'ADMIN=%s\nDEST=%s\nREF=%s\n' "$ADMIN" "$DEST" "$REF" > /etc/odt-rig/install.env   # read by rig-version-check
chmod 644 /etc/odt-rig/install.env
install -m 644 "$SRC/deploy/odt-rig.sh" /etc/profile.d/odt-rig.sh   # bash logins
ln -sfn "$DEST/.venv/bin/rigctl" /usr/local/bin/rigctl              # every shell (zsh skips profile.d)
systemctl daemon-reload
systemctl enable --now rigd
systemctl restart rigd                         # pick up the new code
systemctl enable --now rig-version-check.timer
systemctl start rig-version-check.service      # refresh the state rigctl version reads

step "acceptance"
sleep 2
ls -l /dev/rig/ 2>/dev/null || echo "(no /dev/rig yet: PPK2 or probe not plugged in?)"
systemctl --no-pager --lines=0 status rigd || true
tail -n 5 /srv/rig/logs/rigd.log 2>/dev/null || true
/usr/local/bin/rigctl version || true
echo
if [ "$RELOGIN" = yes ]; then
    echo "done. $ADMIN was added to rig/rigusers: log out and back in once, then: rigctl selftest rig-a"
else
    echo "done. groups unchanged, no re-login needed. then: rigctl selftest rig-a"
fi
