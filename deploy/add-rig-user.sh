#!/bin/bash
# Give one workstation account access to the rig queue: group rigusers plus a
# private staging directory. Idempotent; rerunning is harmless.
#
#   sudo bash deploy/add-rig-user.sh <login>
#
# The account must already exist. Afterwards the person logs out and back in
# once so the new group applies, then:
#   rsync -a mybundle/ /srv/rig/spool/staging/<login>/mybundle/
#   rigctl submit /srv/rig/spool/staging/<login>/mybundle
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "run as root: sudo bash $0 <login>" >&2
    exit 1
fi
if [ $# -ne 1 ]; then
    echo "usage: sudo bash $0 <login>" >&2
    exit 1
fi
USER_NAME=$1
STAGING=/srv/rig/spool/staging

id "$USER_NAME" >/dev/null 2>&1 || { echo "no such account: $USER_NAME" >&2; exit 1; }
getent group rigusers >/dev/null || { echo "group rigusers missing: run deploy/install.sh first" >&2; exit 1; }
[ -d "$STAGING" ] || { echo "$STAGING missing: run deploy/install.sh first" >&2; exit 1; }

usermod -aG rigusers "$USER_NAME"
install -d -m 0700 -o "$USER_NAME" -g "$(id -gn "$USER_NAME")" "$STAGING/$USER_NAME"

echo "groups of $USER_NAME: $(id -nG "$USER_NAME")"
ls -ld "$STAGING/$USER_NAME"
echo "done. $USER_NAME must log out and back in once for group rigusers to apply."
