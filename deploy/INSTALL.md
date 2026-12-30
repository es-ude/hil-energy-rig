# Deploying rigd on the workstation

Short version: `sudo bash deploy/install.sh` does everything below and is safe
to rerun. It installs from GitHub, never from the checkout it is started in:
the newest `v*` tag by default, or the ref given as first argument
(`sudo rig-install master` for a pre-release). After the first run the same
script is `sudo rig-install` from anywhere. Log out and back in once
afterwards so the new group memberships apply. Upgrading an installation from
before v0.5.0 (old paths): see [Upgrading from 0.4.x](#upgrading-from-04x).
The long version:

```sh
# groups and users
sudo groupadd -f rig        # device access: rigd + leo
sudo groupadd -f rigusers   # queue access: submitters + rigd
sudo groupadd -f rigd       # primary group of the rigd user; the unit and the token file rely on it
sudo useradd -r -M -d /srv/rig -s /usr/sbin/nologin -G rig,rigusers rigd
sudo usermod -aG rig,rigusers leo
sudo bash deploy/add-rig-user.sh <student>   # per submitter: group + staging dir

# spool layout (docs/DESIGN.md §4/§7)
sudo mkdir -p /srv/rig/registry /srv/rig/logs /srv/rig/spool/staging
for d in queue running done failed; do
  sudo install -d -m 2770 -o root -g rigusers /srv/rig/spool/$d
done
sudo chmod 755 /srv/rig /srv/rig/spool /srv/rig/spool/staging
sudo chown rigd:rigd /srv/rig/logs
sudo install -m 644 -o root deploy/rigs.toml.example /srv/rig/registry/rigs.toml   # then edit
sudo mkdir -p /etc/hil-energy-rig && sudo install -m 644 deploy/rigd.toml.example /etc/hil-energy-rig/rigd.toml

# code + venv -- uv usually lives in ~/.local/bin and thus outside
# root's secure_path, hence the absolute path
sudo git clone <repo> /opt/hil-energy-rig && cd /opt/hil-energy-rig
# Python 3.13 must be readable by the rigd user: not under /root (203/EXEC otherwise)
sudo env UV_PYTHON_INSTALL_DIR=/opt/uv-python "$(command -v uv)" python install 3.13
sudo env UV_PYTHON_INSTALL_DIR=/opt/uv-python "$(command -v uv)" sync --no-dev

# openocd must be reachable for the rigd user: the build in ~leo/.local/opt/openocd
# is not. Copy it (it finds its scripts relative to the binary):
sudo cp -a ~leo/.local/opt/openocd /opt/openocd && sudo chown -R root:root /opt/openocd
sudo ln -sfn /opt/openocd/bin/openocd /usr/local/bin/openocd

# udev, systemd
sudo install -m 644 udev/70-hil-energy-rig.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
sudo install -m 644 deploy/systemd/*.service deploy/systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now rigd

# notify hooks (rigd.toml notify_hook), PATH
sudo install -m 755 deploy/rig-telegram /usr/local/bin/rig-telegram
sudo install -m 755 deploy/rig-mail /usr/local/bin/rig-mail
sudo install -m 644 deploy/hil-energy-rig.sh /etc/profile.d/hil-energy-rig.sh
sudo ln -sfn /opt/hil-energy-rig/.venv/bin/rigctl /usr/local/bin/rigctl
```

`rigd.service` sets `TimeoutStopSec=60`: on stop, rigd sends SIGTERM to every
running job, waits one shared grace period of 5 s, SIGKILLs survivors and
switches each rig's output off; 60 s cover that for four rigs with margin.

## Notifications

`rigd` calls the `notify_hook` from rigd.toml with `<event> <rig> <text>`;
only exit 0 counts as delivered. Two hooks ship, pick one.

**Telegram (default, no mail infrastructure needed).** Once:

1. In Telegram, talk to `@BotFather`, send `/newbot`, follow the prompts. It
   answers with a token like `123456:ABC-DEF...`.
2. Store the token readable for the daemon only:
   ```sh
   sudo sh -c 'umask 027; printf "%s\n" "<TOKEN>" > /etc/hil-energy-rig/telegram.token'
   sudo chown root:rigd /etc/hil-energy-rig/telegram.token
   ```
3. Open a chat with your new bot in Telegram and send it any message (a bot
   cannot write to you before you did). Then:
   ```sh
   sudo -u rigd /usr/local/bin/rig-telegram --chat-ids     # prints your chat id
   ```
4. Put that id into `/etc/hil-energy-rig/rigd.toml`:
   `notify_hook = "/usr/local/bin/rig-telegram <chat id>"`, then
   `sudo systemctl restart rigd`.
5. Test the whole chain, including the daemon-down path:
   ```sh
   sudo -u rigd /usr/local/bin/rig-telegram <chat id> healthy rig-a "install test"; echo rc=$?
   sudo systemctl start rig-notify@test.service     # a message must arrive
   ```

**Mail (alternative).** `rig-mail <recipient>` pipes an RFC-822 message into
the first of `sendmail` or `msmtp` it finds and exits non-zero when neither
exists or the transport fails. Either install postfix with the uni mailhub as
`relayhost` (satellite setup), or `msmtp-mta` with a system-wide
`/etc/msmtprc`. Test as above with `rig-mail <recipient> healthy rig-a test`.

## Submitting and disk usage

Submitter workflow — `client/rig-remote` does all of this from the submitter's
machine (`client/README.md`); by hand it is:

```sh
rsync -a bundle/ ws:/srv/rig/spool/staging/$USER/bundle/
ssh ws /opt/hil-energy-rig/.venv/bin/rigctl submit /srv/rig/spool/staging/$USER/bundle
ssh ws /opt/hil-energy-rig/.venv/bin/rigctl status <job-id>
rsync -a ws:/srv/rig/spool/done/<job-id>/results/ ./results/
```

`rigd --once` recovers stale jobs from `running/` and runs one health check over
every rig, then exits -- it never claims a job, so it is safe to run by hand.

**Disk usage.** A job streams its span to `results/trace_current_uA.npy` and
`results/trace_bits.npy`: 5 bytes per sample at 100 kS/s, about **1.8 GB per
hour of measurement span**, up to 7.2 GB for one job at the 4 h maximum.
rig-run refuses to start a job when the spool filesystem has less than
`max_duration_s × 0.55 MB + 100 MB` free. Worst case with four rigs measuring
around the clock is ~170 GB per day, kept for `trace_retention_days`; size
`/srv` for the expected load, or lower the retention.

Raw traces in `done/` and `failed/` (`trace_*.npy`, and `trace_*.npz` of jobs
from before v0.5.0) are pruned by `rigd` after `trace_retention_days`
(rigd.toml, default 30); nothing else is ever deleted, so
`du -sh /srv/rig/spool/done` grows slowly but forever. Archive or remove old
job directories by hand when that matters.

`rigctl` works bare through the symlink `/usr/local/bin/rigctl`; the
`/etc/profile.d/hil-energy-rig.sh` PATH entry only reaches bash logins (zsh
does not read profile.d), so the symlink is what counts.

## Selftest

Acceptance after every rewiring (bump `wiring` in the registry first):
`rigctl selftest <rig> --runs 5` submits five single-span selftest jobs
pinned to the rig and checks each one -- all eight signals `signal 0` ..
`signal 7` with their own pulse width, the common rising edge, the accuracy
of the UART start/end cut (±20 ms) -- and the spread of the frame energy
across the jobs. It flashes
`/opt/hil-energy-rig/firmware/build/rig_selftest-<dut>.elf`,
which `install.sh` builds from the fetched sources for both DUTs (toolchain
and pico-sdk of the admin, `PICO_SDK_PATH` default `~/work/pico-sdk`); the
`.stamp` next to each elf records tag and build time, and `rigctl selftest`
prints it before submitting. Pass `--elf` for a one-off build from elsewhere.

`rigctl selftest <rig> --arch riscv` on an RP2350 rig flashes
`rig_selftest-rp2350-riscv.elf` from the same directory. `install.sh` builds
it only when it finds a RISC-V toolchain, on the admin's login `PATH` or in
`~/.local/opt/riscv-toolchain/bin`; otherwise it warns and still builds the
Arm elfs.

Energy bands are optional per rig (`selftest_e_frame_uJ = [lo, hi]` in
`rigs.toml`). The v0.5.0 selftest firmware is new, so there are no bands yet:
run the selftest a few times per rig, then set the band around the measured
median (and `selftest_spread_pct` if the default 0.5 % does not fit).

## Versions

`rigctl version` prints the installed version with its git describe, the
selftest elfs with their stamps, and the newest tag on GitHub as last seen by
`rig-version-check`. That checker runs daily from
`rig-version-check.timer` as root, reads `/etc/hil-energy-rig/install.env`
(`ADMIN`, `DEST`, `REF`, written by `install.sh`), asks GitHub for the newest
`v*` tag as the admin, writes `/srv/rig/version-check.toml`, and sends one
Telegram message per new tag through rigd's `notify_hook`. It never installs
anything: updating is `sudo rig-install`, and a rigd restart kills a running
job, so it stays a decision of the admin.

## Upgrading from 0.4.x

v0.5.0 renames the install paths. `sudo rig-install` migrates once; rerunning
it changes nothing more.

| Old | New |
|---|---|
| `/opt/odt-energy-rig` | `/opt/hil-energy-rig` |
| `/etc/odt-rig/` (rigd.toml, telegram.token, install.env) | `/etc/hil-energy-rig/` |
| `/etc/profile.d/odt-rig.sh` | `/etc/profile.d/hil-energy-rig.sh` |
| `/etc/udev/rules.d/70-odt-rig.rules` | `/etc/udev/rules.d/70-hil-energy-rig.rules` |
| client `~/.config/odt-rig/rig.env` | `~/.config/hil-energy-rig/rig.env` |

Before upgrading:

1. Wait until no job is running (`rigctl list`): the upgrade restarts rigd,
   which kills running jobs.
2. Nothing to do in `/srv/rig/registry/rigs.toml`: the installer migrates it
   (below). v0.5.0 refuses the key `selftest_e_step_uJ` ("renamed
   selftest_e_frame_uJ; recalibrate"); the old bands belong to the old selftest
   firmware and do not carry over, so you recalibrate after the upgrade.
   Check `selftest_spread_pct` too: values tuned for the old in-job repeats
   (0.1-0.2 %) are too tight. Separate selftest jobs spread 0.07-0.32 %
   (2026-10-10, all four rigs), so the default 0.5 % fits.

Then `sudo rig-install` (the existing symlink still points into
`/opt/odt-energy-rig`). What happens:

- The old script fetches the new tag and hands over to the new script in
  `/opt/odt-energy-rig`. Its bootstrap gate runs the installation only from
  `/opt/hil-energy-rig`, so it clones there, checks out the same ref and
  re-executes itself from the new place.
- Config migration (start of stage 2): `rigd.toml` and `telegram.token` are
  copied from `/etc/odt-rig/` (mode and owner kept) when the new file does not
  exist yet; the old install path inside the copied `rigd.toml` (`rig_run`) is
  rewritten to `/opt/hil-energy-rig`. Nothing of the old install is removed
  here.
- Registry migration (stage 2, after the new venv is built and before the
  units are swapped): `deploy/migrate_registry.py` turns every
  `selftest_e_step_uJ` assignment in the registry rigd loads (the file
  `registry = ...` in `/etc/hil-energy-rig/rigd.toml` names, an absolute path; by default
  `/srv/rig/registry/rigs.toml`) into a
  comment with the prefix `# removed in v0.5.0, recalibrate: `, so the old
  numbers stay readable; everything else in the file, comments and layout
  included, stays as it was. The original is kept as
  `rigs.toml.bak-<date>` next to it. The result must parse to the old
  registry minus that key, or nothing is written: the install then stops with
  "fix <that file> by hand (comment out selftest_e_step_uJ), then rerun:
  sudo rig-install <ref>", and the old rigd keeps running with its
  udev rules (those are removed only in the udev step below). A rerun finds
  nothing left to migrate.
- Old files are removed only once their replacements are installed: the old
  udev rules right after `70-hil-energy-rig.rules` is installed and before
  udev reloads, `/etc/profile.d/odt-rig.sh` right after
  `/etc/profile.d/hil-energy-rig.sh`. `install.env` is written new, and
  `rig-install` and the CLI symlinks point to the new venv. Any stop before
  that (venv, registry migration, config check, firmware build) leaves the
  old udev rules, profile.d file and rigd as they were.
- Left in place on purpose: the old checkout `/opt/odt-energy-rig` (the
  installer prints a hint) and the old config directory `/etc/odt-rig/`. Once
  rigd runs from the new place (`systemctl status rigd`, `rigctl version`),
  remove both by hand: `sudo rm -rf /opt/odt-energy-rig /etc/odt-rig`.

After upgrading:

- Recalibrate: run `rigctl selftest <rig> --runs 5` on every rig and set the
  new `selftest_e_frame_uJ` bands (see [Selftest](#selftest)); the commented
  `selftest_e_step_uJ` lines can go once that is done.
- Submitters move their env file (`rig-remote` stops with the exact command
  when it finds only the old one):
  `mkdir -p ~/.config/hil-energy-rig && mv ~/.config/odt-rig/rig.env ~/.config/hil-energy-rig/`.
  `RIG_RIGCTL` in an env file must not point into the old install path
  (`rig-remote doctor` fails then).
- Firmware built against the old `rig_marker` is refused ("firmware built
  against an older rig_marker; rebuild"), and old manifests (`repeats`,
  `n_steps`, `profile`, …) are refused with the replacement named
  (`INTERFACE.md` §5).
- Results of earlier versions stay where they are and stay readable, but
  `rigctl check` / `rig-analyze` do not re-evaluate them ("result from an
  earlier rig version; not checkable").
