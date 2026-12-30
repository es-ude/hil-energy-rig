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

DEST=/opt/hil-energy-rig
CONF=/etc/hil-energy-rig
REGISTRY=/srv/rig/registry/rigs.toml
REPO=git@github.com:es-ude/hil-energy-rig.git
# Names of installs before v0.5.0, used only by the bootstrap gate and the
# one-time migration below (spec §11.3). The old checkout is left in place.
OLD_DEST=/opt/odt-energy-rig
OLD_CONF=/etc/odt-rig
OLD_UDEV_FILES="/etc/udev/rules.d/70-odt-rig.rules /etc/udev/rules.d/60-odt-rig.rules"
OLD_PROFILE_FILES="/etc/profile.d/odt-rig.sh"
# Directory of this script, for the helpers next to it. Stage 2 always runs as
# $DEST/deploy/install.sh (install_stage checks that, the exec below starts it
# by that path), so in stage 2 they are the fetched ones.
HERE=$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)

step() { printf '\n== %s\n' "$*"; }

# install_stage STAGE SCRIPT DEST: print 2 when this run is stage 2, else 1.
# Stage 2 needs RIG_INSTALL_STAGE=2 AND the script itself in $DEST/deploy
# (both sides resolved, so a symlinked /opt cannot loop). An installer before
# v0.5.0 checks the new ref out in $OLD_DEST and execs this script from there
# with RIG_INSTALL_STAGE=2 and the ref as $1: that lands in stage 1, which
# fetches into the new $DEST, checks out the same ref and re-execs from there.
install_stage() {
    local stage=$1 here want
    here=$(cd -P "$(dirname "$2")" 2>/dev/null && pwd -P) || { echo 1; return 0; }
    want=$(cd -P "$3/deploy" 2>/dev/null && pwd -P) || { echo 1; return 0; }
    if [ "$stage" = 2 ] && [ "$here" = "$want" ]; then echo 2; else echo 1; fi
}

# migrate_old_config ROOT: one-time copy of the config from the names before
# v0.5.0, idempotent. ROOT is a path prefix: "" on the workstation, a tmp dir
# in tests. Files already in $CONF are never overwritten; cp -p keeps mode and
# owner (telegram.token: 0640 root:rigd). The old udev and profile.d files
# stay: remove_old_files takes them out only once their replacements are
# installed, so an abort in between leaves a working old install.
migrate_old_config() {
    local root=$1 f
    install -d -m 755 "$root$CONF"
    for f in rigd.toml telegram.token; do
        [ -e "$root$OLD_CONF/$f" ] && [ ! -e "$root$CONF/$f" ] || continue
        cp -p "$root$OLD_CONF/$f" "$root$CONF/$f"
        echo "copied $OLD_CONF/$f -> $CONF/$f"
        if [ "$f" = rigd.toml ]; then
            # rig_run points into the old venv; cat > keeps mode and owner.
            sed "s#$OLD_DEST/#$DEST/#g" "$root$CONF/$f" > "$root$CONF/$f.tmp"
            cat "$root$CONF/$f.tmp" > "$root$CONF/$f"
            rm -f "$root$CONF/$f.tmp"
        fi
    done
    if [ -d "$root$OLD_DEST" ]; then
        echo "the old checkout $OLD_DEST is no longer used; remove it by hand once rigd runs from $DEST"
    fi
}

# remove_old_files ROOT FILE...: delete the given files of the install before
# v0.5.0 if present ($OLD_UDEV_FILES, $OLD_PROFILE_FILES), idempotent.
remove_old_files() {
    local root=$1 f
    shift
    for f in "$@"; do
        [ -e "$root$f" ] || continue
        rm -f "$root$f"
        echo "removed $f"
    done
}

# registry_file ROOT PYTHON: print the registry rigd loads -- the file
# $CONF/rigd.toml names (registry = ...), resolved by the new code exactly as
# the config check below loads it; $REGISTRY only while no rigd.toml exists.
# The path is printed with ROOT in front (ROOT as in migrate_old_config).
# Fails, with the reason on stderr, when rigd.toml does not load. PYTHON is
# the new venv's interpreter; -P keeps the cwd off sys.path.
registry_file() {
    local conf=$1$CONF/rigd.toml path
    if [ ! -e "$conf" ]; then
        printf '%s\n' "$1$REGISTRY"
        return 0
    fi
    path=$(RIG_CONFIG=$conf "$2" -P -c '
import sys
from rig.config import load_config
try:
    print(load_config().registry)
except Exception as e:
    sys.exit(f"registry path: {e}")') || return 1
    printf '%s\n' "$1$path"
}

# seed_registry FILE: the example registry as FILE, unless FILE exists. FILE
# is what registry_file printed, so it can be outside /srv/rig/registry.
seed_registry() {
    [ -e "$1" ] || install -D -m 644 -o root "$SRC/deploy/rigs.toml.example" "$1"
}

# migrate_registry FILE PYTHON: v0.5.0 rejects selftest_e_step_uJ (the
# selftest measures frames now, spec §9), and rigd does not start with it in
# the registry. deploy/migrate_registry.py comments those statements out,
# multi-line arrays included, keeps the old numbers readable for the
# recalibration and the old file as rigs.toml.bak-<date>. It writes nothing
# unless the result parses to the old registry minus that key, and it is
# idempotent. FILE comes from registry_file; PYTHON is the new venv's
# interpreter (stdlib is enough, -I keeps the environment out). Returns the
# script's status: 1 = file unchanged.
migrate_registry() {
    [ -f "$1" ] || return 0
    "$2" -I "$HERE/migrate_registry.py" "$1"
}

# riscv_toolchain SEARCH_PATH: print "<triple> <dir>" of the RISC-V gcc for
# the selftest firmware, or fail. Needed because install.sh runs under sudo and
# as_admin is not a login shell: neither the admin's PATH nor their
# PICO_TOOLCHAIN_PATH reaches cmake, so both values are passed to it. The
# triples are tried in pico-sdk's order, each through all of SEARCH_PATH.
riscv_toolchain() {
    local triple dir rest
    for triple in riscv32-pico-elf riscv32-unknown-elf riscv32-corev-elf riscv-none-elf; do
        rest=$1:
        while [ -n "$rest" ]; do
            dir=${rest%%:*}
            rest=${rest#*:}
            if [ -n "$dir" ] && [ -x "$dir/$triple-gcc" ]; then
                printf '%s %s\n' "$triple" "$dir"
                return 0
            fi
        done
    done
    return 1
}

# tests/test_install.py sources this file for the functions above.
if [ "${RIG_INSTALL_LIB:-}" = 1 ]; then return 0 2>/dev/null || exit 0; fi

if [ "$(id -u)" -ne 0 ]; then
    echo "run as root: sudo bash $0" >&2
    exit 1
fi

ADMIN=${SUDO_USER:-leo}                        # the human in group rig, leo
REF=${1:-}                                     # empty: newest v* tag
ADMIN_HOME=$(getent passwd "$ADMIN" | cut -d: -f6)
as_admin() { sudo -u "$ADMIN" -H "$@"; }
UV=$(sudo -u "$ADMIN" -i bash -lc 'command -v uv' 2>/dev/null || true)
[ -n "$UV" ] || { echo "uv not found for $ADMIN (install: https://docs.astral.sh/uv/)" >&2; exit 1; }

if [ "$(install_stage "${RIG_INSTALL_STAGE:-}" "$0" "$DEST")" != 2 ]; then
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

step "config migration from the install before v0.5.0"
migrate_old_config ""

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
for d in queue running "done" failed; do   # quoted: shellcheck >= 0.11 reads a bare done as the keyword (SC1010)
    install -d -m 2770 -o root -g rigusers /srv/rig/spool/$d
done
chmod 755 /srv/rig /srv/rig/spool /srv/rig/spool/staging
chown rigd:rigd /srv/rig/logs
# a staging dir for the admin; students get theirs with deploy/add-rig-user.sh:
#   sudo bash deploy/add-rig-user.sh <student>
install -d -m 0700 -o "$ADMIN" -g "$(id -gn "$ADMIN")" /srv/rig/spool/staging/"$ADMIN"

step "config (existing files are left alone)"
mkdir -p "$CONF"
[ -e "$CONF/rigd.toml" ] || install -m 644 "$SRC/deploy/rigd.toml.example" "$CONF/rigd.toml"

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

step "registry (seed, migration of selftest_e_step_uJ)"
# Needs the venv above, so it runs here and not with migrate_old_config. The
# file is the one rigd.toml names, which the config check below loads; a
# missing one is seeded with the example first. On
# failure the registry is unchanged and the units are not swapped: the old
# rigd (if any) keeps running.
REGISTRY_FILE=$(registry_file "" "$DEST/.venv/bin/python") || {
    echo "fix $CONF/rigd.toml, then rerun: sudo rig-install $REF" >&2
    exit 1
}
seed_registry "$REGISTRY_FILE"
migrate_registry "$REGISTRY_FILE" "$DEST/.venv/bin/python" || {
    echo "fix $REGISTRY_FILE by hand (comment out selftest_e_step_uJ), then rerun: sudo rig-install $REF" >&2
    exit 1
}

step "config check with the new code"
# rigd exits on a bad rigd.toml or registry and systemd would restart it in a
# loop. Stop here instead, before the units are swapped: the old rigd (if
# any) keeps running.
if ! RIG_CONFIG="$CONF/rigd.toml" "$DEST/.venv/bin/python" -P -c '
import sys
from rig.config import load_config
from rig.registry import load_registry
try:
    load_registry(load_config().registry)
except Exception as e:
    sys.exit(f"config check: {e}")'; then
    echo "fix $CONF/rigd.toml or the registry, then rerun: sudo rig-install $REF" >&2
    exit 1
fi
echo "rigd.toml and registry load"

step "selftest firmware"
# Built from the fetched sources, one elf per DUT and architecture, as the
# admin (toolchain and pico-sdk are theirs). One run checks all eight signals
# (the -hi elfs of v0.2 are gone and removed here). rigctl selftest looks for
# firmware/build/rig_selftest-<dut>.elf (with --arch riscv:
# rig_selftest-<dut>-riscv.elf); the .stamp next to each is what
# `rigctl version` prints. No toolchain: keep whatever elfs are there. The
# RISC-V toolchain is optional.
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
    ADMIN_PATH=$(sudo -u "$ADMIN" -i bash -lc 'printf %s "$PATH"' 2>/dev/null || true)
    if rv=$(riscv_toolchain "$ADMIN_PATH:$ADMIN_HOME/.local/opt/riscv-toolchain/bin"); then
        # its own build dir: cmake cannot switch the platform of an existing one
        bdir="$DEST/firmware/build-rp2350-riscv"
        if as_admin cmake -S "$DEST/firmware" -B "$bdir" -G Ninja -DPICO_SDK_PATH="$PICO_SDK_PATH" \
                -DPICO_PLATFORM=rp2350-riscv -DPICO_BOARD=pico2 \
                -DPICO_TOOLCHAIN_PATH="${rv#* }" -DPICO_GCC_TRIPLE="${rv%% *}" >/dev/null \
            && as_admin cmake --build "$bdir" --target rig_selftest >/dev/null; then
            install -m 644 "$bdir/rig_selftest.elf" "$DEST/firmware/build/rig_selftest-rp2350-riscv.elf"
            echo "$stamp" > "$DEST/firmware/build/rig_selftest-rp2350-riscv.elf.stamp"
            echo "rig_selftest-rp2350-riscv.elf <- pico2, $stamp"
        else
            echo "WARNING: RISC-V selftest build failed: rig_selftest-rp2350-riscv.elf not rebuilt" >&2
        fi
    else
        echo "WARNING: no RISC-V toolchain (riscv32-pico-elf-gcc, ... on the admin's PATH or in $ADMIN_HOME/.local/opt/riscv-toolchain/bin): rig_selftest-rp2350-riscv.elf not rebuilt" >&2
    fi
else
    echo "WARNING: no pico-sdk at $PICO_SDK_PATH or no arm-none-eabi-gcc/cmake: selftest elfs not rebuilt" >&2
    echo "         elfs from before v0.5.0 speak the old protocol: rigctl selftest fails until they are rebuilt" >&2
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
install -m 644 "$SRC/udev/70-hil-energy-rig.rules" /etc/udev/rules.d/
remove_old_files "" $OLD_UDEV_FILES          # the new rule is in place: only now
udevadm control --reload-rules && udevadm trigger

step "systemd, notify hook, PATH"
install -m 644 "$SRC"/deploy/systemd/*.service "$SRC"/deploy/systemd/*.timer /etc/systemd/system/
install -m 755 "$SRC/deploy/rig-mail" /usr/local/bin/rig-mail
install -m 755 "$SRC/deploy/rig-telegram" /usr/local/bin/rig-telegram
install -m 755 "$SRC/deploy/rig-version-check" /usr/local/bin/rig-version-check
# Both symlinks are (re)pointed at $DEST on every run: this also moves them
# off an install before v0.5.0.
ln -sfn "$DEST/deploy/install.sh" /usr/local/bin/rig-install
printf 'ADMIN=%s\nDEST=%s\nREF=%s\n' "$ADMIN" "$DEST" "$REF" > "$CONF/install.env"   # read by rig-version-check
chmod 644 "$CONF/install.env"
install -m 644 "$SRC/deploy/hil-energy-rig.sh" /etc/profile.d/hil-energy-rig.sh   # bash logins
remove_old_files "" $OLD_PROFILE_FILES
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
