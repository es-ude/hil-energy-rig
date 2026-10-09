# rig-remote: client script for the hil-energy-rig queue

> Names and paths updated to the 0.5.0 naming on 2026-10-09 (spec `docs/superpowers/specs/2026-10-09-uart-control-generic-rig-design.md` §11.3); otherwise this document is historical.

Date: 2026-10-07 · Target repo: `hil-energy-rig` (default branch `master`, v0.3.0 at time of writing)

## 1. Purpose

Submitters (students with an SSH account on the rig workstation) today type four
commands by hand (`deploy/INSTALL.md`):

```sh
rsync -a bundle/ ws:/srv/rig/spool/staging/$USER/bundle/
ssh ws /opt/hil-energy-rig/.venv/bin/rigctl submit /srv/rig/spool/staging/$USER/bundle
ssh ws /opt/hil-energy-rig/.venv/bin/rigctl status <job-id>
rsync -a ws:/srv/rig/spool/done/<job-id>/results/ ./results/
```

This depends on a personal `~/.ssh/config` alias, the venv path and the spool layout.
`rig-remote` wraps the workflow in one script whose host-specific settings live in a
copyable env file that is never committed.

**Success criteria**

- A new submitter goes from zero to a fetched result with: copy `rig.env.example`, fill in
  `RIG_HOST` + `RIG_USER`, `rig-remote doctor`, `rig-remote run <bundle>`.
- The workstation IP/hostname appears nowhere in the repo and nowhere in the script's own
  output.
- Works unchanged on Linux and macOS (bash 3.2, Apple rsync 2.6.9 / openrsync, GNU rsync 3.x).
- Clients still install nothing beyond `ssh` + `rsync` (DESIGN.md §2 stays true).

**Non-goals**

- Secrecy of the host. The goal is keeping it out of git and out of shared logs/screenshots
  of the script's output; ssh/rsync errors are shown with `RIG_HOST` replaced by `<rig-host>`; when `RIG_HOST` is an `~/.ssh/config` alias, ssh may still print the resolved name, which the script cannot know (documented).
- `selftest` (admin command, needs hardware access), `version --install-dir` and other
  admin-side `rigctl` flags.
- Any change to `rigctl`, `rigd` or the spool.

## 2. Facts from the rig repo the design relies on

- `rigctl submit <dir>` **moves** the staging dir into `queue/` (`os.rename`, `rig/spool.py`
  `Spool.submit`); the bundle must be on the spool filesystem and must not contain
  `job.toml`. Every submit therefore needs a fresh upload.
- `deploy/add-rig-user.sh` creates `staging/<user>/` (0700); rsync only has to create one
  directory level below it.
- Submitter names must match `SUBMITTER_RE = [a-z_][a-z0-9_-]{0,31}` (`rig/spool.py`);
  `rigctl` derives the submitter from the remote login (`pwd`), so `RIG_USER` must equal
  the SSH account name.
- Job states: `queued`, `running`, `done`, `failed`. `rigctl status <job>` prints
  `<state> <job_id> <rig_id> <submitter>` on line 1 and `path:      <dir>` on line 2;
  failed jobs also get an `error:` line.
- `ssh host cmd` runs a non-login shell; `/etc/profile.d/hil-energy-rig.sh` is not sourced, so the
  absolute `rigctl` path is needed.
- `rigctl` reads its config from `--config` or `$RIG_CONFIG` (default
  `/etc/hil-energy-rig/rigd.toml`) — used by the tests.

## 3. Files

```
client/rig-remote          the script, executable, #!/usr/bin/env bash
client/rig.env.example     copy template
client/README.md           user documentation
tests/test_rig_remote.py   pytest (subprocess + bash, like tests/test_version_check.py)
.gitignore                 + rig.env, /results/
```

Plus pointer edits: root `README.md` ("Skripte" section, one line), `deploy/INSTALL.md`
(client block: "or use `client/rig-remote`", manual commands stay as fallback),
`docs/DESIGN.md` §2 (one sentence: client is optional, zero-install still holds),
`.github/workflows/release.yml` (macOS job, §8), version bump 0.3.0 → 0.4.0 in
`pyproject.toml` and `rig/__init__.py`.

All text — docs, help, messages — is English.

## 4. Command-line interface

```
rig-remote [-e ENVFILE] <command> [args]

  doctor                       env file found + valid, ssh reachable, rigctl version
  submit <bundle-dir>          upload + submit; prints the job id alone on stdout
  status <job>                 pass-through to rigctl
  check <job>                  pass-through to rigctl
  cancel <job> [--force]       pass-through to rigctl
  list [--limit N]             pass-through to rigctl
  wait <job> [--timeout S] [--interval S]
                               poll until done/failed
  fetch <job> [dest]           copy the job's results to dest (default ./results/<job>/)
  run <bundle-dir> [--interval S]
                               submit → wait → check → fetch
  help                         usage, env-file lookup order, exit codes
```

**submit**

1. Local checks: dir exists, contains `manifest.toml`, does not contain `job.toml`; its
   basename matches `^[A-Za-z0-9._-]+$`.
2. Upload target `"$RIG_SPOOL/staging/$RIG_USER/<basename>-<YYYYmmdd-HHMMSS>/"` — a unique
   name, so leftovers of an aborted earlier upload can never mix into this one.
3. `rsync -a <bundle>/ host:<target>/`, then `ssh host "$RIG_RIGCTL" submit <target>`.
4. stdout: only the job id (scriptable: `job=$(rig-remote submit b)`); progress to stderr.

**fetch** reads the job dir from the `path:` line of `rigctl status` instead of assuming
`done/`, so it also works for `failed/` jobs. For a done job it copies `<path>/results/`;
for a failed job it copies whatever of `<path>/` exists (results may be partial or absent;
`error.txt` is included) and says so on stderr. Exit 0 if something was copied.

**wait** polls `rigctl status` every `--interval` (default 10 s); `--timeout` default 0 =
no timeout. `queued`/`running` → keep polling; `done` → exit 0; `failed` → print the
`error:` line, exit 1; timeout → exit 1 with a resume hint. Up to 3 consecutive ssh
failures (exit 255, e.g. a VPN drop) are tolerated; the 4th ends with exit 1 and
"job keeps running on the rig; resume with `rig-remote wait <job>`". Ctrl-C prints the
same hint. Progress (state changes only, not every poll) goes to stderr.

**run** chains the four steps. On failure it names the step and prints the job id plus the
command to continue by hand (e.g. "check failed for <job>; results not fetched — run
`rig-remote fetch <job>`"). A `check` FAIL still fetches the results (they are what one
needs to debug), but `run` exits 1. Final stdout line: the local results path.

**doctor** reports, one line each, never printing `RIG_HOST`: which env file was used;
that it parsed; ssh connectivity (on failure: "cannot reach the workstation — on the uni
network / VPN?"); output of `rigctl version` (first line); that `staging/$RIG_USER/`
exists and is writable (`test -w`). Exit 0 only if all pass.

**Exit codes**: pass-through commands return `rigctl`'s exit code; ssh transport failure →
255 is mapped to a message and exit 1; configuration / usage / env errors → 2; `wait`
and `run` as described above.

**IP hiding**: the script never echoes `RIG_HOST` — not in progress messages, errors,
`doctor` or `help`. Remote paths may be printed (they are not sensitive). All captured ssh/rsync stderr is printed with `RIG_HOST` literally replaced by `<rig-host>`, on every exit path including successful connections (ssh prints the host in "Permanently added …" warnings).

## 5. Env file

`client/rig.env.example`:

```sh
# Copy to ~/.config/hil-energy-rig/rig.env (or ./rig.env) and fill in.
# Format: KEY=VALUE, one per line. No inline comments. Quotes optional, never expanded.

# IP or hostname of the rig workstation, or an alias from your ~/.ssh/config.
RIG_HOST=
# Your SSH account on the workstation (also your staging directory name).
RIG_USER=

# Optional.
# SSH port; empty = ssh default / your ~/.ssh/config alias (no -p is passed).
# RIG_SSH_PORT=
# Private key to use; empty = ssh default / agent.
# RIG_SSH_KEY=
# RIG_RIGCTL=/opt/hil-energy-rig/.venv/bin/rigctl
# RIG_SPOOL=/srv/rig/spool
```

**Lookup order** (first existing file wins): `-e ENVFILE` → `$RIG_ENV_FILE` → `./rig.env` →
`~/.config/hil-energy-rig/rig.env` (respecting `$XDG_CONFIG_HOME` if set). An explicitly given
file (`-e` / `$RIG_ENV_FILE`) that does not exist is an error, not a fall-through. If none
is found: error listing the paths tried plus the `cp client/rig.env.example …` command.

**Parsing** — the file is read, never `source`d:

- Skip blank lines and lines whose first non-blank character is `#`.
- Every other line must be `KEY=VALUE` with `KEY` in the allowed set
  (`RIG_HOST RIG_USER RIG_SSH_PORT RIG_SSH_KEY RIG_RIGCTL RIG_SPOOL`).
- `VALUE` may be wrapped in one matching pair of `'…'` or `"…"`, which is removed;
  no `$`/backslash/backtick processing.
- Errors (`<file>:<line>: <reason>`, exit 2): unknown key, duplicate key, unquoted value
  containing whitespace (catches `RIG_HOST=1.2.3.4  # ws`), unterminated quote.
- Process environment variables `RIG_*` do **not** override the file (one source of truth).

**Validation** (exit 2):

- `RIG_HOST`, `RIG_USER` required, non-empty.
- `RIG_HOST`: no whitespace, must not start with `-` (ssh option injection).
- `RIG_USER`: `SUBMITTER_RE` — fails locally, before any upload. It is always passed to ssh as `-l` (and thus to rsync's `-e`), overriding a `User` of an ssh-config alias; it must equal the workstation login because rigctl names the submitter after it.
- `RIG_SSH_PORT`: empty (default, no `-p` passed: `-p 22` would override the `Port` of an ssh-config alias) or digits, 1–65535.
- `RIG_SSH_KEY`: leading `~/` expanded; file must exist.
- `RIG_RIGCTL`, `RIG_SPOOL`: absolute paths matching `^/[A-Za-z0-9._/-]+$`.

## 6. Remote execution and robustness

- **No remote quoting, strict validation instead.** ssh concatenates its arguments into a
  string for the remote login shell (bash or zsh). Every value interpolated into a remote
  command — job ids, bundle names, `RIG_SPOOL`, `RIG_RIGCTL` — is validated against
  `^[A-Za-z0-9._/-]+$`-style patterns first; job ids additionally must not start with `-`.
  Anything else is rejected locally (exit 2).
- **ssh options** (one array, reused for rsync's `-e`):
  `-o ConnectTimeout=10 -o ControlMaster=auto -o ControlPersist=60
  -o ControlPath=~/.ssh/rig-remote-%C`, plus `-l "$RIG_USER"` always and `-p`/`-i` when set. No `BatchMode`
  (password users must still work); multiplexing means a password is typed once per
  `wait`/`run`. `%C` (hash) keeps the socket path under macOS's 104-byte limit, which a
  `$TMPDIR` path would not. `~/.ssh` is created with mode 700 if missing.
- **rsync** is called as `rsync -a -e "<ssh cmd>" src dst` only — no `--mkpath`, `--info`,
  `--protect-args` (absent or different in rsync 2.6.9 / openrsync). The ssh command
  string for `-e` quotes `RIG_SSH_KEY` so key paths with spaces work.
- **Portability**: bash 3.2 subset (no associative arrays, `mapfile`, `${v,,}`,
  `declare -n`, `|&`); no GNU-only tools (`readlink -f`, `sed -i`, `getopt`, `timeout`,
  `date -d`); timeouts via `$SECONDS`. `set -euo pipefail` with care around the polling
  loop's expected non-zero exits.
- **Errors** go to stderr prefixed `rig-remote: `; usage errors also print the one-line
  usage of the command.

## 7. Documentation

1. `rig-remote help` and the script's header comment: synopsis, commands, env lookup
   order, exit codes.
2. `client/README.md`:
   - What it is (one paragraph) and what "IP hidden" does and does not mean.
   - Prerequisites: SSH account (admin runs `deploy/add-rig-user.sh`), uni network or VPN,
     `ssh` + `rsync`, an SSH key recommended.
   - Setup in 3 steps: copy the env file, fill in two values, `rig-remote doctor`.
     Optional: symlink into `~/.local/bin`.
   - Typical workflow: `run`, then the same with the individual steps.
   - Command reference (each command, args, exit codes).
   - Troubleshooting: connect timeout (VPN), `Permission denied (publickey)`,
     `submit refused: …` (manifest/registry; link to INTERFACE.md), `check FAILED`
     (what to look at in the fetched results), `invalid submitter name`.
3. Pointers in root `README.md`, `deploy/INSTALL.md`, `docs/DESIGN.md` §2 (see §3).

## 8. Tests

`tests/test_rig_remote.py`, run with the normal `uv run pytest`. No workstation needed,
but **real rsync and real rigctl**:

- A fake `ssh` on `PATH` (test fixture) drops options and host and executes the remote
  command string locally via `sh -c`. Because rsync uses it as its transport (`-e`), real
  rsync runs end to end — the rsync flags are genuinely exercised on each platform.
- `RIG_RIGCTL` points to a wrapper that runs the repo's `rigctl` with `RIG_CONFIG` set to a
  tmp `rigd.toml` whose spool and registry live under the test's tmp dir (reusing the
  registry/bundle fixtures of `tests/test_ctl.py`). `RIG_SPOOL` points at that tmp spool.
- Cases:
  - env: lookup order; explicit missing file; unknown key; duplicate key; inline comment;
    quoted values; unterminated quote; missing required key; host starting with `-`;
    invalid user; bad port; `RIG_*` in process env does not override.
  - submit: job lands in `queue/`; stdout is exactly the job id; bundle with `job.toml`
    refused locally; bundle without `manifest.toml` refused; bad basename refused.
  - status/list/check/cancel: pass-through output and exit codes.
  - wait: done → 0; failed → 1 with error line; timeout → 1 with hint; 3 ssh failures
    tolerated, 4th → 1 with hint (fake ssh fails N times via a counter file). State
    transitions simulated by moving job dirs between spool dirs.
  - fetch: from `done/` (results copied), from `failed/` (partial copy + message),
    unknown job.
  - run: happy path (final stdout line = results path); check FAIL → results fetched, exit
    1, step named, job id printed.
  - doctor: all pass; unreachable host (fake ssh exits 255) → VPN hint, exit 1.
  - **sentinel**: with `RIG_HOST=203.0.113.77` (TEST-NET-3), that string never appears in
    stdout or stderr of any command above, success or failure.
  - `shellcheck client/rig-remote` clean (skipped if shellcheck is not installed).
- CI: `.github/workflows/release.yml` gains a `test-macos` job on `macos-latest`
  (`/bin/bash` 3.2, Apple's rsync) running `tests/test_rig_remote.py` with
  `bash` resolved to `/bin/bash`; the `tag` job needs both test jobs. The existing
  ubuntu job covers GNU rsync + bash 5.

## 9. Open points

None blocking. Decided during brainstorming: location in the rig repo; all five command
groups incl. `run`; env lookup order and strict parsing; English everywhere.
