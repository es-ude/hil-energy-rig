# Install from GitHub, version visibility, update reminder

> Names and paths updated to the 0.5.0 naming on 2026-10-09 (spec `docs/superpowers/specs/2026-10-09-uart-control-generic-rig-design.md` §11.3); otherwise this document is historical.

Status: approved in conversation 2026-09-07 (Leo: "Stufe 1 und 2 umsetzen und
installiere bitte immer von github und nicht dem lokalen checkout").

## Goal

Three places can drift from the newest release: the deployment under
`/opt/hil-energy-rig` (rigd, rig-run and every user's `rigctl` share its venv),
the selftest elfs copied into it, and the tag the base project pins. Today
none of them shows whether it is current, and `deploy/install.sh` installs
whatever the admin's checkout holds, elfs included. After this change:

1. `install.sh` fetches from GitHub and installs the newest tag by default,
   builds the selftest firmware from those sources, and can be run from
   anywhere as `sudo rig-install [ref]`.
2. rigd logs its version at startup; `rigctl version` shows installed
   version, git describe of the install, elf build stamps, and the newest tag
   on GitHub as last seen by the checker.
3. A daily systemd timer compares the newest tag on GitHub with the installed
   version and sends one Telegram message per new tag through the configured
   notify hook. It never installs anything.

Not in scope: automatic deployment (a rigd restart kills a running job),
checking the base project's pin (after the first HAR run, #10).

## Facts the design rests on

- The repo is private; root has no GitHub key; `leo` has an SSH key and `gh`.
  install.sh already runs `uv` as the admin via `sudo -u`; git goes the same way.
- Toolchain on this host: `/usr/bin/arm-none-eabi-gcc`, cmake, ninja,
  pico-sdk 2.3.0 at `/home/leo/work/pico-sdk` (README "Firmware bauen").
  `firmware/CMakeLists.txt` takes `PICO_SDK_PATH` and `PICO_BOARD` (pico | pico2).
- `rig-telegram <chat_id> <event> <rig> <text...>` exits 0 only on delivery;
  `notify_hook = "/usr/local/bin/rig-telegram 447016169"` in `/etc/hil-energy-rig/rigd.toml`.
  `/etc/hil-energy-rig/telegram.token` is `0640 root:rigd`, so the checker runs as root.
- `rig.__version__` and `pyproject.toml` are kept equal by a test; tags are
  `v<version>` (release workflow).

## Design

### A. `deploy/install.sh` (rewrite of the source step, rest unchanged)

```
sudo bash deploy/install.sh [ref]      # first time, from any checkout
sudo rig-install [ref]                 # afterwards; symlink to $DEST/deploy/install.sh
```

- `ADMIN=${SUDO_USER:-leo}` as today. `REF=${1:-}`; empty means newest
  `v*` tag on origin (`git ls-remote --tags`, sort -V, last); `master` or any
  ref is accepted for testing a pre-release.
- `$DEST` is owned by `$ADMIN` (`chown -R` on first run), so every git
  command runs as `sudo -u "$ADMIN" git -C "$DEST" ...`. Root does the rest.
  First run: `git clone $REPO $DEST`
  as `$ADMIN`. Update: `git fetch --tags --prune origin`, then
  `git checkout --detach $REF` (a tag) or `git checkout -B master origin/master`
  (branch) so the working tree is exactly the ref. `git status --porcelain`
  non-empty aborts with a message: someone edited /opt by hand.
- Two-stage exec: after the checkout, if `RIG_INSTALL_STAGE` is unset, the
  script sets it to 2 and `exec`s `$DEST/deploy/install.sh "$REF"` so the
  rest of the run uses the fetched version of the script and of every file
  it installs (`SRC=$DEST`). Stage 2 skips fetch and checkout.
- Persist for the checker: `/etc/hil-energy-rig/install.env` with `ADMIN=`, `DEST=`,
  `REF=` (0644 root).
- Firmware: for `pico:rp2040` and `pico2:rp2350`, as `$ADMIN`:
  `cmake -S $DEST/firmware -B $DEST/firmware/build-<dut> -G Ninja
  -DPICO_SDK_PATH=$PICO_SDK_PATH -DPICO_BOARD=<board>` and `cmake --build`;
  `PICO_SDK_PATH` from the environment, default `$ADMIN_HOME/work/pico-sdk`.
  Result installed as `$DEST/firmware/build/rig_selftest-<dut>.elf` (path
  `rigctl selftest` expects, unchanged) plus a sidecar
  `rig_selftest-<dut>.elf.stamp` holding `git describe --tags --always` and
  the build time (what `rigctl version` prints). Missing SDK or toolchain:
  keep the existing elfs, print a warning, continue (the daemon must not stay
  down because the firmware did not build). The old copy-from-checkout loop
  goes away.
- `ln -sfn $DEST/deploy/install.sh /usr/local/bin/rig-install`; install
  `deploy/rig-version-check` to `/usr/local/bin`, the timer units to
  `/etc/systemd/system`, `systemctl enable --now rig-version-check.timer`.
- Acceptance output adds `rigctl version`.

### B. Version visibility (Python, tested)

- `rig/daemon.py`: startup line becomes
  `rigd v<version> up: %d rigs, spool %s`.
- `rig/version.py`: `describe(install_dir, state_path) -> list[str]` builds the
  lines `rigctl version` prints: `installed v<ver> (<git describe or "no git">)`,
  one line per `firmware/build/*.elf` with its stamp (or mtime when no stamp),
  `newest tag on GitHub: v<x> (checked <iso>)` from the state file, or
  `newest tag: unknown (rig-version-check has not run)`; if newest != installed
  a final line `update available: sudo rig-install`. Pure function over
  paths, git via `subprocess` guarded by `shutil.which("git")`.
- `rig/ctl.py`: subcommand `version`, `install_dir` defaults to the parent of
  the `rig` package's parent (`pathlib.Path(rig.__file__).parents[1]`),
  state path `/srv/rig/version-check.toml`, both overridable by `--install-dir`
  and `--state` for tests. Exit 0 always; it informs, it does not judge.
- State file (written by the checker, read by rigctl):
  ```toml
  latest_tag = "v0.2.1"
  installed = "v0.2.1"
  checked = "2026-09-07T10:00:00"
  notified_tag = "v0.2.1"       # last tag a Telegram went out for
  ```

### C. `deploy/rig-version-check` (bash, root, daily)

- Sources `/etc/hil-energy-rig/install.env`. Newest tag: `sudo -u $ADMIN git ls-remote
  --tags origin` in `$DEST`, filter `refs/tags/v[0-9]*`, strip `^{}`, sort -V,
  last. Installed: `v$($DEST/.venv/bin/python -c 'import rig; print(rig.__version__)')`.
- Writes the state file atomically (tmp + mv, 0644) with `checked = now`,
  preserving `notified_tag` from the previous file.
- If `latest_tag != installed` and `notified_tag != latest_tag`: read
  `notify_hook` via `$DEST/.venv/bin/python -c 'from rig.config import load_config; print(load_config().notify_hook or "")'`
  and run `$notify_hook update-available $(hostname) "v<latest> on GitHub, installed v<inst>: sudo rig-install"`.
  On exit 0 set `notified_tag = latest_tag`. No hook configured: only the
  state file. Network failure: leave `latest_tag` as before, update nothing
  but `checked`, exit 0 (the timer must not flap).
- Env overrides for the test: `RIG_VC_ENV` (install.env path), `RIG_VC_STATE`,
  `RIG_VC_LS_REMOTE` (command printing ls-remote lines), `RIG_VC_INSTALLED`,
  `RIG_VC_HOOK`. With `RIG_VC_ENV` unset the script insists on root.
- `deploy/systemd/rig-version-check.service` (Type=oneshot) and
  `rig-version-check.timer` (`OnCalendar=daily`, `Persistent=true`,
  `RandomizedDelaySec=1h`).

### D. Release of the pending work

After the code lands: bump to 0.2.1 (`pyproject.toml`, `rig/__init__.py`,
`uv lock`), push, let the workflow create `v0.2.1`, then
`sudo bash deploy/install.sh` once from the checkout (bootstrap), afterwards
`sudo rig-install`. Acceptance: `rigctl version` shows `v0.2.1` for install,
elfs and newest tag; `rigctl selftest rig-a` PASSED on the rebuilt elf;
`sudo systemctl start rig-version-check.service` writes the state file and
sends nothing (tags equal).

## Tests

| Where | What |
|-------|------|
| `tests/test_version.py` | `describe()` on a tmp install dir: no git, with stamps, state file present/absent/newer tag; `rigctl version` exit 0 and prints those lines |
| `tests/test_daemon.py` | startup log line contains `rigd v<version> up` |
| `tests/test_version_check.py` | runs `deploy/rig-version-check` with the env overrides: first run writes state and calls the hook once; second run with the same tag does not call it; hook failing (rc 1) leaves `notified_tag` empty so the next run retries; ls-remote failing keeps the old `latest_tag` |
| manual | section D acceptance on the workstation |

`install.sh` stays untested by pytest (it needs root and the network); `bash -n`
plus the section D run are its test.

## Tasks

1. `rig/daemon.py` startup line + test.
2. `rig/version.py` + `rigctl version` + tests.
3. `deploy/rig-version-check` + units + tests.
4. `deploy/install.sh` rewrite of source, firmware and systemd steps; README
   and `deploy/INSTALL.md` follow (release paragraph, "Firmware bauen" notes
   that install.sh builds it, `rig-install`).
5. Adversarial review of the diff, then section D.
