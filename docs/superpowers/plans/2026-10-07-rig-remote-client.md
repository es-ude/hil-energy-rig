# rig-remote Client Implementation Plan

> Names and paths updated to the 0.5.0 naming on 2026-10-09 (spec `docs/superpowers/specs/2026-10-09-uart-control-generic-rig-design.md` §11.3); otherwise this document is historical.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A bash client `client/rig-remote` that lets submitters use the rig queue from their own Linux/macOS machine (doctor, submit, status/check/cancel/list, wait, fetch, run), with the workstation address kept in an uncommitted env file and never printed.

**Architecture:** One self-contained bash script, built up function by function: env lookup + strict parser → ssh/rsync transport layer (stderr captured, host redacted) → one `cmd_<name>` function per command, dispatched from `main`. Tests drive the script as a subprocess with a fake `ssh` on `PATH` that runs the "remote" command locally, so real rsync and the repo's real `rigctl` (on a tmp spool) are exercised end to end.

**Tech Stack:** bash 3.2 subset, ssh, rsync (GNU 3.x / Apple 2.6.9 / openrsync); pytest via `uv run pytest`; GitHub Actions.

**Spec:** `docs/superpowers/specs/2026-10-07-rig-remote-client-design.md`

## Global Constraints

- Repo: the local checkout, branch `feat/rig-remote-client`. Plain git (no jj). Do not push. Commit messages in English, ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- All text — docs, `help`, messages, comments — is English.
- bash 3.2 subset: no associative arrays, `mapfile`/`readarray`, `${v,,}`/`${v^^}`, `declare -n`, `|&`, `;&`, negative array indices. No GNU-only tools: no `readlink -f`, `sed -i`, `getopt`, `timeout`, `date -d`, `grep -P`.
- rsync is only ever called as `rsync -a -e "$RSYNC_E" SRC DST` — no `--mkpath`, `--info`, `--protect-args`.
- The script never prints `RIG_HOST`. Every test call asserts this (sentinel `203.0.113.77`).
- Exit codes: 0 ok; 1 job/check failed, timeout, workstation unreachable; 2 bad env file or usage; pass-through commands return rigctl's code (ssh transport failure → 1).
- Values interpolated into remote commands are validated (`NAME_RE`, `ABS_PATH_RE`), never quoted.
- `set -euo pipefail`. **Gotcha, two of them:** (a) bash drops `errexit` inside `$( )` command substitution (every version, unless `shopt -s inherit_errexit`, which bash 3.2 lacks) — this is what matters for `find_env_file`, `submit_bundle` and `remote` called as `x=$(...)`; (b) bash also ignores `set -e` inside a function called in a `||`, `&&`, `if` or `!` context (`remote`, `wait_job`, `fetch_job`). So these functions check every fallible command explicitly (`|| rc=$?`, `|| die`). Do not "simplify" those checks away in favour of `set -e`.
- Tests run with `/bin/bash` if it exists, else `bash` (`RIG_TEST_BASH` overrides). On macOS that is bash 3.2 — so running the suite on the Mac *is* the bash-3.2 check.

**Spec amendments made by this plan** (the docs task writes them back into the spec):

1. `RIG_SSH_PORT` defaults to *empty* (ssh default / `~/.ssh/config`), not `22`: an explicit `-p 22` would override the `Port` of a config alias used as `RIG_HOST`.
2. ssh/rsync error output is shown with `RIG_HOST` literally replaced by `<rig-host>` (all captured ssh/rsync stderr, on every exit path), instead of the spec's "ssh's own errors still contain the host". Residual leak, documented: when `RIG_HOST` is a `~/.ssh/config` alias, ssh may print the *resolved* name/IP, which the script cannot know.
3. `run` takes `--interval S` (needed by tests, useful for short jobs).
4. `.gitignore` also gets `/results/` (default `fetch` destination when run from the repo root).
5. `RIG_USER` is always passed to ssh as `-l "$RIG_USER"` (and to rsync's `-e`), overriding a `User` of a config alias; it must equal the workstation login because rigctl names the submitter after it.

## Review Focus

Inputs the spec implies but that are easy to leave untested; each has a test in the named task.

1. `RIG_HOST` is an `~/.ssh/config` alias with its own `Port`/`User` → the script must not pass `-p`/`-l` unless set (Task 1: `test_no_port_flag_by_default`).
2. Env file saved by a Windows editor (CRLF) or without a trailing newline → still parsed (Task 1: `test_crlf_and_no_trailing_newline`).
3. Job id containing shell metacharacters (`x;touch pwned`) → rejected locally with exit 2, ssh never called (Task 2: `test_job_id_injection_rejected`).
4. Bundle given as `.` or with a trailing slash → staging name is the real directory name (Task 3: `test_submit_dot_and_trailing_slash`).
5. Ctrl-C during `wait` → exit 130 with the resume hint, no traceback-like noise (Task 4: `test_wait_ctrl_c_prints_resume_hint`).

---

## File Structure

| File | Responsibility |
|---|---|
| `client/rig-remote` | the whole client: env lookup/parse/validate, transport (ssh/rsync + redaction), one `cmd_*` per command, `main` dispatch |
| `client/rig.env.example` | copy template for the env file |
| `client/README.md` | user docs (setup, workflow, reference, troubleshooting) |
| `tests/test_rig_remote.py` | harness (fake ssh, rigctl wrapper, tmp spool) + all client tests |
| `.gitignore` | `rig.env`, `/results/` |
| `README.md`, `deploy/INSTALL.md`, `docs/DESIGN.md` | one pointer each |
| `pyproject.toml`, `rig/__init__.py` | version 0.4.0 |
| `.github/workflows/release.yml` | macOS test job |

Script layout (top to bottom), so every task knows where to put its functions:

```
header comment, set -euo pipefail, constants, globals
say / die / usage / usage_die
# --- env file ---        find_env_file, load_env, validate_env
# --- transport ---       setup_ssh, redact, ssh_hint, rsync_failed, remote
# --- commands ---        check_job, passthrough, cmd_* and their helpers
main, main "$@"
```

New command functions go at the end of the `# --- commands ---` section, i.e. directly above `main()`.

---

### Task 1: Skeleton, env file, transport layer, `doctor`

**Files:**
- Create: `client/rig-remote`, `client/rig.env.example`, `tests/test_rig_remote.py`
- Modify: `.gitignore`

**Interfaces:**
- Produces (bash, used by all later tasks):
  - globals `ENV_FILE`, `RIG_HOST RIG_USER RIG_SSH_PORT RIG_SSH_KEY RIG_RIGCTL RIG_SPOOL`, `SSH_OPTS` (array), `RSYNC_E` (string), `TMP_DIR`, `REMOTE_QUIET` (0/1), `RESUME_HINT`
  - constants `PROG NAME_RE ABS_PATH_RE SUBMITTER_RE`
  - `say MSG...` (stderr, prefixed), `die MSG...` (exit 2), `usage_die SYNOPSIS` (exit 2)
  - `remote ARGS...` → runs on the workstation; stdout streams; returns remote rc, or 255 on ssh failure (reported redacted unless `REMOTE_QUIET=1`)
  - `redact FILE`, `ssh_hint FILE`, `rsync_failed FILE RC`
  - dispatch: `main` calls `cmd_<command> "$@"`; a new command is enabled by adding its name to the allow-list `case` in `main`.
- Produces (Python, test harness used by all later tasks): `world` fixture → `W(tmp, spool, env_file, bin, home)`; `run(w, *args, env_file=True, extra_env=None, cwd=None, timeout=60) -> CompletedProcess` (asserts the sentinel); `HOST`, `USER`, `write_env(w, text)`, `ssh_calls(w) -> list[list[str]]`, `fail_ssh(w, n)`.

- [ ] **Step 1: Write the test harness and the failing tests**

Create `tests/test_rig_remote.py`:

```python
"""client/rig-remote end to end, without a workstation.

A fake `ssh` on PATH drops its options and the host and runs the "remote"
command locally. rsync uses it as transport (-e), so the real rsync of the
platform runs (GNU rsync, Apple rsync or openrsync), and RIG_RIGCTL points at
the repo's real rigctl on a tmp spool. Every call asserts that the host never
shows up in the script's output.
"""
import collections
import os
import pathlib
import pwd
import re
import signal
import subprocess
import sys
import threading
import time

import pytest

from rig.spool import Spool
from tests.test_ctl import MANIFEST, REG

ROOT = pathlib.Path(__file__).parents[1]
SCRIPT = ROOT / "client" / "rig-remote"
# /bin/bash on macOS is bash 3.2: running the suite there is the 3.2 check.
BASH = os.environ.get("RIG_TEST_BASH") or ("/bin/bash" if os.path.exists("/bin/bash") else "bash")
HOST = "203.0.113.77"           # TEST-NET-3; must never appear in the script's output
USER = pwd.getpwuid(os.getuid()).pw_name

FAKE_SSH = r"""#!/bin/sh
# Fake ssh: log argv (one line per call, each argument in [...] so an argument
# containing a space stays recognisable), drop options and host, run the
# "remote" command locally.
for a; do printf '[%s]' "$a"; done >> "$RIG_TEST_DIR/ssh-argv"
echo >> "$RIG_TEST_DIR/ssh-argv"
while [ $# -gt 0 ]; do
    case $1 in
        -o|-p|-i|-l|-O|-F) shift 2 ;;
        -n) exec </dev/null; shift ;;
        -*) shift ;;
        *) break ;;
    esac
done
host=$1; shift
fails=$(cat "$RIG_TEST_DIR/ssh-fail" 2>/dev/null || echo 0)
if [ "$fails" -gt 0 ]; then
    echo $((fails - 1)) > "$RIG_TEST_DIR/ssh-fail"
    echo "ssh: connect to host $host port 22: Operation timed out" >&2
    exit 255
fi
exec sh -c "$*"
"""

# Real rigctl on the tmp spool. RIG_TEST_CHECK_RC stubs `check` (a passing
# check needs real measurement results); unset, the real check runs.
RIGCTL = """#!/bin/sh
if [ "$1" = check ] && [ -n "${{RIG_TEST_CHECK_RC:-}}" ]; then
    echo "check PASSED (stub)"; exit "$RIG_TEST_CHECK_RC"
fi
RIG_CONFIG="{cfg}" PYTHONPATH="{root}" exec "{py}" -c 'import sys; from rig.ctl import main; sys.exit(main(sys.argv[1:]))' "$@"
"""

W = collections.namedtuple("W", "tmp spool env_file bin home")


def _exe(path: pathlib.Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


@pytest.fixture
def world(tmp_path):
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", USER):
        pytest.skip(f"local user {USER!r} is not a valid rig submitter name")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    _exe(bin_ / "ssh", FAKE_SSH)
    (tmp_path / "rigs.toml").write_text(REG)
    cfg = tmp_path / "rigd.toml"
    cfg.write_text(f'spool = "{tmp_path / "spool"}"\nregistry = "{tmp_path / "rigs.toml"}"\n'
                   f'log = "{tmp_path / "rigd.log"}"\n')
    spool = Spool(tmp_path / "spool")
    spool.ensure_layout()
    (spool.staging / USER).mkdir()
    _exe(tmp_path / "rigctl", RIGCTL.format(cfg=cfg, root=ROOT, py=sys.executable))
    home = tmp_path / "home"
    home.mkdir()
    # Not named rig.env: tests run in tmp_path, where ./rig.env would be picked up.
    w = W(tmp_path, spool, tmp_path / "test.env", bin_, home)
    write_env(w, "")
    return w


def write_env(w: W, extra: str, base: bool = True) -> None:
    text = (f"RIG_HOST={HOST}\nRIG_USER={USER}\nRIG_RIGCTL={w.tmp / 'rigctl'}\n"
            f"RIG_SPOOL={w.spool.root}\n") if base else ""
    w.env_file.write_text(text + extra)


def run(w: W, *args, env_file=True, extra_env=None, cwd=None, timeout=60):
    env = {k: v for k, v in os.environ.items() if not k.startswith("RIG_")}
    env.update(PATH=f"{w.bin}{os.pathsep}{os.environ['PATH']}", HOME=str(w.home),
               TMPDIR=str(w.tmp), RIG_TEST_DIR=str(w.tmp))
    env.pop("XDG_CONFIG_HOME", None)
    if env_file:
        env["RIG_ENV_FILE"] = str(w.env_file)
    env.update(extra_env or {})
    r = subprocess.run([BASH, str(SCRIPT), *args], env=env, cwd=cwd or w.tmp,
                       capture_output=True, text=True, timeout=timeout)
    assert HOST not in r.stdout + r.stderr, f"host leaked:\n{r.stdout}\n{r.stderr}"
    return r


def ssh_calls(w: W) -> list[list[str]]:
    f = w.tmp / "ssh-argv"
    lines = f.read_text().splitlines() if f.exists() else []
    return [re.findall(r"\[([^\]]*)\]", line) for line in lines]


def fail_ssh(w: W, n: int) -> None:
    (w.tmp / "ssh-fail").write_text(f"{n}\n")


# --- help / dispatch ----------------------------------------------------------

def test_help_needs_no_env_file(world):
    r = run(world, "help", env_file=False)
    assert r.returncode == 0
    assert "usage: rig-remote" in r.stdout and "rig.env.example" in r.stdout


def test_unknown_command_and_option(world):
    assert run(world, "frobnicate").returncode == 2
    assert run(world, "-x", "doctor").returncode == 2
    assert run(world).returncode == 2


# --- env file lookup ------------------------------------------------------------

def test_lookup_order(world):
    a, b = world.tmp / "a.env", world.tmp / "b.env"
    for p in (a, b):
        p.write_text(world.env_file.read_text())
    cfg = world.home / ".config" / "hil-energy-rig"
    cfg.mkdir(parents=True)
    (cfg / "rig.env").write_text(world.env_file.read_text())
    cwd = world.tmp / "cwd"
    cwd.mkdir()
    (cwd / "rig.env").write_text(world.env_file.read_text())

    r = run(world, "-e", str(a), "doctor", env_file=False, extra_env={"RIG_ENV_FILE": str(b)}, cwd=cwd)
    assert f"env file: {a}" in r.stdout
    r = run(world, "doctor", env_file=False, extra_env={"RIG_ENV_FILE": str(b)}, cwd=cwd)
    assert f"env file: {b}" in r.stdout
    r = run(world, "doctor", env_file=False, cwd=cwd)
    assert "env file: ./rig.env" in r.stdout
    r = run(world, "doctor", env_file=False)
    assert f"env file: {cfg / 'rig.env'}" in r.stdout
    xdg = world.tmp / "xdg"
    (xdg / "hil-energy-rig").mkdir(parents=True)
    (xdg / "hil-energy-rig" / "rig.env").write_text(world.env_file.read_text())
    r = run(world, "doctor", env_file=False, extra_env={"XDG_CONFIG_HOME": str(xdg)})
    assert f"env file: {xdg / 'hil-energy-rig' / 'rig.env'}" in r.stdout


def test_explicit_missing_env_file_is_an_error(world):
    cwd = world.tmp / "cwd"
    cwd.mkdir()
    (cwd / "rig.env").write_text(world.env_file.read_text())   # must NOT be used
    r = run(world, "doctor", env_file=False, extra_env={"RIG_ENV_FILE": str(world.tmp / "nope")}, cwd=cwd)
    assert r.returncode == 2 and "env file not found" in r.stderr


def test_no_env_file_found(world):
    r = run(world, "doctor", env_file=False)
    assert r.returncode == 2
    assert "rig.env.example" in r.stderr and "./rig.env" in r.stderr


# --- env file parsing and validation --------------------------------------------

@pytest.mark.parametrize("extra, base, msg", [
    ("RIG_HOTS=x\n", True, "unknown key"),
    ("RIG_USER=other\n", True, "duplicate key RIG_USER"),
    ("RIG_SSH_PORT=22  # default\n", True, "whitespace"),
    ('RIG_SSH_PORT="22\n', True, "unterminated quote"),
    ("just text\n", True, "expected KEY=VALUE"),
    (f"RIG_USER={USER}\n", False, "RIG_HOST is not set"),
    ("RIG_HOST=-oProxyCommand=evil\nRIG_USER=leo\n", False, "RIG_HOST must not"),
    ("RIG_HOST=h\nRIG_USER=Leo\n", False, "not a valid rig submitter name"),
    ("RIG_SSH_PORT=70000\n", True, "RIG_SSH_PORT"),
    ("RIG_SSH_PORT=ssh\n", True, "RIG_SSH_PORT"),
    ("RIG_SSH_KEY=/does/not/exist\n", True, "RIG_SSH_KEY not found"),
    ("RIG_HOST=h\nRIG_USER=leo\nRIG_RIGCTL=rigctl\n", False, "RIG_RIGCTL"),
    ("RIG_HOST=h\nRIG_USER=leo\nRIG_SPOOL=/srv/rig spool\n", False, "whitespace"),
])
def test_env_errors(world, extra, base, msg):
    write_env(world, extra, base=base)
    r = run(world, "doctor")
    assert r.returncode == 2, r.stderr
    assert msg in r.stderr
    assert str(world.env_file) in r.stderr             # every env error names the file
    assert ssh_calls(world) == []                      # nothing reached the network


def test_quotes_comments_blank_lines(world):
    world.env_file.write_text(
        "# comment\n\n   # indented comment\n"
        f"RIG_HOST='{HOST}'\nRIG_USER=\"{USER}\"\n"
        f"RIG_RIGCTL={world.tmp / 'rigctl'}\nRIG_SPOOL={world.spool.root}\n")
    r = run(world, "doctor")
    assert r.returncode == 0, r.stderr


def test_crlf_and_no_trailing_newline(world):
    text = world.env_file.read_text().replace("\n", "\r\n").rstrip("\r\n")
    world.env_file.write_text(text)                     # CRLF, last line unterminated
    r = run(world, "doctor")
    assert r.returncode == 0, r.stderr


def test_process_env_does_not_override_file(world):
    r = run(world, "doctor", extra_env={"RIG_HOST": "198.51.100.9", "RIG_USER": "nobody"})
    assert r.returncode == 0, r.stderr
    calls = ssh_calls(world)
    assert calls and all(HOST in argv and "198.51.100.9" not in argv for argv in calls)


def test_no_port_flag_by_default(world):
    run(world, "doctor")
    assert ssh_calls(world) and all("-p" not in argv for argv in ssh_calls(world))
    write_env(world, "RIG_SSH_PORT=2222\n")
    run(world, "doctor")
    assert any(argv[argv.index("-p") + 1] == "2222" for argv in ssh_calls(world) if "-p" in argv)


def test_ssh_key_tilde_is_expanded(world):
    (world.home / "id_rig").write_text("key")
    write_env(world, "RIG_SSH_KEY=~/id_rig\n")
    r = run(world, "doctor")
    assert r.returncode == 0, r.stderr
    assert any(str(world.home / "id_rig") in argv for argv in ssh_calls(world))


# --- doctor ---------------------------------------------------------------------

def test_doctor_all_ok(world):
    r = run(world, "doctor")
    assert r.returncode == 0, r.stderr
    assert "ssh:      ok" in r.stdout
    assert "rigctl:   installed v" in r.stdout
    assert "staging:  ok" in r.stdout
    assert (world.home / ".ssh").is_dir()


def test_doctor_unreachable(world):
    fail_ssh(world, 1)
    r = run(world, "doctor")
    assert r.returncode == 1
    assert "<rig-host>" in r.stderr and "VPN" in r.stderr
    assert "ssh:      FAIL" in r.stdout


def test_doctor_missing_staging_dir(world):
    (world.spool.staging / USER).rmdir()
    r = run(world, "doctor")
    assert r.returncode == 1
    assert "add-rig-user.sh" in r.stdout


def test_shellcheck_clean():
    import shutil
    if not shutil.which("shellcheck"):
        pytest.skip("shellcheck not installed")
    # -S warning: info/style notes (e.g. SC2015 on `a && b || die`) are not failures.
    r = subprocess.run(["shellcheck", "-s", "bash", "-S", "warning", str(SCRIPT)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_rig_remote.py -q`
Expected: every test FAILs or errors (script does not exist; `bash: .../client/rig-remote: No such file or directory`), `test_shellcheck_clean` fails or skips.

- [ ] **Step 3: Write the script skeleton**

Create `client/rig-remote` and `chmod +x client/rig-remote`:

```bash
#!/usr/bin/env bash
# rig-remote -- use the hil-energy-rig queue from your own machine.
#
# Wraps the rsync + `ssh <workstation> rigctl ...` workflow of deploy/INSTALL.md.
# The workstation's address lives in an env file that is never committed
# (template: client/rig.env.example) and that this script never prints.
# Runs on Linux and macOS: bash 3.2 subset, needs only ssh and rsync
# (GNU rsync, Apple rsync 2.6.9 or openrsync). User docs: client/README.md.
#
# Usage: rig-remote help
set -euo pipefail

PROG=rig-remote
ENV_KEYS="RIG_HOST RIG_USER RIG_SSH_PORT RIG_SSH_KEY RIG_RIGCTL RIG_SPOOL"
# Same rule as SUBMITTER_RE in rig/spool.py: fail here, before any upload.
SUBMITTER_RE='^[a-z_][a-z0-9_-]{0,31}$'
# Everything put into a remote command is validated against one of these
# instead of quoted: the remote login shell may be bash or zsh.
NAME_RE='^[A-Za-z0-9._-]+$'
ABS_PATH_RE='^/[A-Za-z0-9._/-]+$'

ENV_FILE=""
TMP_DIR=""
REMOTE_QUIET=0
RESUME_HINT=""

say() { echo "$PROG: $*" >&2; }
die() { say "$*"; exit 2; }                 # bad env file or usage
usage_die() { die "usage: $PROG $*"; }

usage() {
    cat <<'EOF'
usage: rig-remote [-e ENVFILE] <command> [args]

commands:
  doctor                       check env file, ssh connection, rigctl, staging dir
  submit <bundle-dir>          upload a bundle and queue it; prints the job id
  status <job>                 state of a job (rigctl status)
  check <job>                  plausibility verdict for a done job (rigctl check)
  cancel <job> [--force]       cancel a queued or running job (rigctl cancel)
  list [--limit N]             recent jobs (rigctl list)
  wait <job> [--timeout S] [--interval S]
                               poll until the job is done (exit 0) or failed (exit 1)
  fetch <job> [dest]           copy the results to dest (default ./results/<job>/)
  run <bundle-dir> [--interval S]
                               submit, wait, check, fetch
  help                         this text

env file (first match wins; KEY=VALUE lines, read but never sourced):
  -e ENVFILE, $RIG_ENV_FILE, ./rig.env, ${XDG_CONFIG_HOME:-~/.config}/hil-energy-rig/rig.env
  template: client/rig.env.example

exit codes: 0 ok; 1 job or check failed, timeout, workstation unreachable;
  2 bad env file or usage; status/check/cancel/list return rigctl's code.
EOF
}

# --- env file -----------------------------------------------------------------

# find_env_file EXPLICIT: print the env file to use. An explicitly named file
# (-e or $RIG_ENV_FILE) must exist; it never falls through to the defaults.
find_env_file() {
    local explicit=${1:-${RIG_ENV_FILE:-}}
    local user_file=${XDG_CONFIG_HOME:-$HOME/.config}/hil-energy-rig/rig.env
    if [ -n "$explicit" ]; then
        [ -f "$explicit" ] || die "env file not found: $explicit"
        echo "$explicit"
    elif [ -f ./rig.env ]; then
        echo ./rig.env
    elif [ -f "$user_file" ]; then
        echo "$user_file"
    else
        die "no env file found (tried ./rig.env and $user_file). Create one:
    mkdir -p \"$(dirname "$user_file")\"
    cp client/rig.env.example \"$user_file\"    # then fill in RIG_HOST and RIG_USER"
    fi
}

# load_env FILE: strict KEY=VALUE parser. Only the keys in ENV_KEYS, each at
# most once; one pair of '...' or "..." is stripped, nothing is expanded.
# RIG_* from the process environment are dropped: the file is the one source.
load_env() {
    local file=$1 line key val n=0 seen=" "
    for key in $ENV_KEYS; do unset "$key"; done
    while IFS= read -r line || [ -n "$line" ]; do
        n=$((n + 1))
        line=${line%$'\r'}
        line=${line#"${line%%[![:space:]]*}"}
        case $line in '' | '#'*) continue ;; esac
        case $line in *=*) ;; *) die "$file:$n: expected KEY=VALUE" ;; esac
        key=${line%%=*}
        val=${line#*=}
        case " $ENV_KEYS " in
            *" $key "*) ;;
            *) die "$file:$n: unknown key '$key' (allowed: $ENV_KEYS)" ;;
        esac
        case $seen in *" $key "*) die "$file:$n: duplicate key $key" ;; esac
        seen="$seen$key "
        case $val in
            \"*)
                [ "${#val}" -ge 2 ] && [ "${val%\"}" != "$val" ] || die "$file:$n: unterminated quote"
                val=${val#\"}; val=${val%\"} ;;
            \'*)
                [ "${#val}" -ge 2 ] && [ "${val%\'}" != "$val" ] || die "$file:$n: unterminated quote"
                val=${val#\'}; val=${val%\'} ;;
            *[[:space:]]*)
                die "$file:$n: value contains whitespace (quote it; comments go on their own line)" ;;
        esac
        printf -v "$key" '%s' "$val"
    done < "$file"
}

# validate_env FILE: required keys, defaults, and the shape of every value.
validate_env() {
    local file=$1
    RIG_SSH_PORT=${RIG_SSH_PORT:-}
    RIG_SSH_KEY=${RIG_SSH_KEY:-}
    RIG_RIGCTL=${RIG_RIGCTL:-/opt/hil-energy-rig/.venv/bin/rigctl}
    RIG_SPOOL=${RIG_SPOOL:-/srv/rig/spool}
    [ -n "${RIG_HOST:-}" ] || die "$file: RIG_HOST is not set"
    [ -n "${RIG_USER:-}" ] || die "$file: RIG_USER is not set"
    case $RIG_HOST in
        -* | *[[:space:]]*) die "$file: RIG_HOST must not start with '-' or contain whitespace" ;;
    esac
    [[ $RIG_USER =~ $SUBMITTER_RE ]] ||
        die "$file: RIG_USER '$RIG_USER' is not a valid rig submitter name (lowercase, [a-z_][a-z0-9_-]*, at most 32)"
    if [ -n "$RIG_SSH_PORT" ]; then
        [[ $RIG_SSH_PORT =~ ^[0-9]{1,5}$ ]] && [ "$RIG_SSH_PORT" -ge 1 ] && [ "$RIG_SSH_PORT" -le 65535 ] ||
            die "$file: RIG_SSH_PORT must be a number 1-65535"
    fi
    if [ -n "$RIG_SSH_KEY" ]; then
        case $RIG_SSH_KEY in '~/'*) RIG_SSH_KEY=$HOME/${RIG_SSH_KEY#'~/'} ;; esac
        case $RIG_SSH_KEY in *"'"*) die "$file: RIG_SSH_KEY must not contain a single quote" ;; esac
        [ -f "$RIG_SSH_KEY" ] || die "$file: RIG_SSH_KEY not found: $RIG_SSH_KEY"
    fi
    [[ $RIG_RIGCTL =~ $ABS_PATH_RE ]] || die "$file: RIG_RIGCTL must be an absolute path (A-Z a-z 0-9 . _ - /)"
    [[ $RIG_SPOOL =~ $ABS_PATH_RE ]] || die "$file: RIG_SPOOL must be an absolute path (A-Z a-z 0-9 . _ - /)"
}

# --- transport ----------------------------------------------------------------

# setup_ssh: SSH_OPTS for ssh, the same options as one string for rsync -e.
setup_ssh() {
    [ -d "$HOME/.ssh" ] || mkdir -m 700 "$HOME/.ssh"
    # One master connection: wait/run poll without reconnecting, and a password
    # is typed once. %C is a hash, so the socket path stays below macOS's
    # 104-byte limit (a $TMPDIR path would not). ssh expands the ~ itself.
    # shellcheck disable=SC2088
    SSH_OPTS=(-o ConnectTimeout=10 -o ControlMaster=auto -o ControlPersist=60
        -o "ControlPath=~/.ssh/rig-remote-%C")
    # No -p/-i unless set: RIG_HOST may be a ~/.ssh/config alias with its own Port.
    [ -z "$RIG_SSH_PORT" ] || SSH_OPTS+=(-p "$RIG_SSH_PORT")
    [ -z "$RIG_SSH_KEY" ] || SSH_OPTS+=(-i "$RIG_SSH_KEY")
    # rsync -e splits its string honoring single quotes (GNU rsync and openrsync);
    # validate_env keeps single quotes out of RIG_SSH_KEY.
    local a
    RSYNC_E=ssh
    for a in "${SSH_OPTS[@]}"; do RSYNC_E="$RSYNC_E '$a'"; done
}

# redact FILE: print captured ssh/rsync stderr with the host replaced.
redact() {
    local raw
    raw=$(cat "$1")
    [ -z "$raw" ] || printf '%s\n' "${raw//"$RIG_HOST"/<rig-host>}" >&2
}

# ssh_hint FILE: one line on what probably went wrong with the connection.
ssh_hint() {
    case $(cat "$1") in
        *"Permission denied (publickey"* | *"Permission denied (password"* | *"Permission denied (keyboard"*)
            say "hint: ssh login refused - check RIG_USER and RIG_SSH_KEY in $ENV_FILE" ;;
        *"Host key verification failed"*)
            say "hint: unknown host key - ssh to the workstation once by hand and accept it" ;;
        *)
            say "hint: cannot reach the workstation - on the uni network / VPN? ($PROG doctor checks the setup)" ;;
    esac
}

# rsync_failed FILE RC: report a failed rsync without the host; add the ssh
# hint when the transport (not rsync itself) failed.
rsync_failed() {
    redact "$1"
    case "$2:$(cat "$1")" in
        255:* | *"ssh: "* | *"Permission denied (publickey"* | *"Host key verification"* | *"connection unexpectedly closed"*)
            ssh_hint "$1" ;;
    esac
}

# remote ARGS...: run ARGS on the workstation. stdout streams through; stderr
# (rigctl's) is passed on after the call. If ssh itself fails (255), its error
# is reported without the host - or not at all with REMOTE_QUIET=1 (wait's
# retries) - and 255 is returned; otherwise the remote exit code.
remote() {
    local rc=0
    ssh -n "${SSH_OPTS[@]}" "$RIG_HOST" "$@" 2>"$TMP_DIR/ssh.err" || rc=$?
    if [ "$rc" -eq 255 ]; then
        if [ "$REMOTE_QUIET" != 1 ]; then
            redact "$TMP_DIR/ssh.err"
            ssh_hint "$TMP_DIR/ssh.err"
        fi
        return 255
    fi
    cat "$TMP_DIR/ssh.err" >&2
    return "$rc"
}

# --- commands -----------------------------------------------------------------

cmd_doctor() {
    [ $# -eq 0 ] || usage_die "doctor"
    local rc=0 out staging=$RIG_SPOOL/staging/$RIG_USER
    echo "env file: $ENV_FILE (ok, RIG_USER=$RIG_USER)"
    remote true || rc=$?
    if [ "$rc" -ne 0 ]; then echo "ssh:      FAIL"; return 1; fi
    echo "ssh:      ok"
    out=$(remote "$RIG_RIGCTL" version) || rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "rigctl:   FAIL - $RIG_RIGCTL did not run (check RIG_RIGCTL)"
        return 1
    fi
    echo "rigctl:   ${out%%$'\n'*}"
    remote test -d "$staging" -a -w "$staging" || rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "staging:  FAIL - $staging missing or not writable; ask a rig admin to run deploy/add-rig-user.sh $RIG_USER"
        return 1
    fi
    echo "staging:  ok"
}

main() {
    local opt_env="" cmd
    while [ $# -gt 0 ]; do
        case $1 in
            -e) [ $# -ge 2 ] || usage_die "-e ENVFILE <command> [args]"; opt_env=$2; shift 2 ;;
            -h | --help) usage; exit 0 ;;
            -*) die "unknown option $1 (see: $PROG help)" ;;
            *) break ;;
        esac
    done
    [ $# -ge 1 ] || { usage >&2; exit 2; }
    cmd=$1
    shift
    case $cmd in
        help) usage; exit 0 ;;
        doctor) ;;
        *) die "unknown command '$cmd' (see: $PROG help)" ;;
    esac
    ENV_FILE=$(find_env_file "$opt_env")
    load_env "$ENV_FILE"
    validate_env "$ENV_FILE"
    setup_ssh
    TMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/rig-remote.XXXXXX")
    trap 'rm -rf "$TMP_DIR"' EXIT
    "cmd_$cmd" "$@"
}

main "$@"
```

Create `client/rig.env.example`:

```sh
# rig-remote settings. Copy this file to ~/.config/hil-energy-rig/rig.env (or to
# ./rig.env in the directory you run rig-remote from) and fill in the values.
# Never commit the filled-in copy: rig.env is in .gitignore.
#
# Format: KEY=VALUE, one per line. Comments only on their own lines.
# Quotes are optional and never expanded ($HOME etc. stay literal).

# IP or hostname of the rig workstation, or an alias from your ~/.ssh/config.
RIG_HOST=
# Your SSH account on the workstation (also the name of your staging directory).
RIG_USER=

# --- optional, defaults shown ---
# SSH port; empty = ssh's default or the Port of your ~/.ssh/config alias.
# RIG_SSH_PORT=
# Private key to log in with; empty = ssh's default / your ssh agent. ~/ works.
# RIG_SSH_KEY=
# rigctl on the workstation.
# RIG_RIGCTL=/opt/hil-energy-rig/.venv/bin/rigctl
# Spool root on the workstation.
# RIG_SPOOL=/srv/rig/spool
```

Append to `.gitignore`:

```
# rig-remote: filled-in env files and fetched results (client/README.md)
rig.env
/results/
```

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/test_rig_remote.py -q`
Expected: all PASS (`test_shellcheck_clean` SKIPPED on a machine without shellcheck). On macOS this ran under `/bin/bash` 3.2.

- [ ] **Step 5: Run the whole suite**

Run: `uv run pytest -q`
Expected: all PASS (nothing else changed).

- [ ] **Step 6: Commit**

```bash
git add client/rig-remote client/rig.env.example tests/test_rig_remote.py .gitignore
git commit -m "rig-remote: env file, ssh transport with host redaction, doctor

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 2: Pass-through commands `status`, `check`, `cancel`, `list`

**Files:**
- Modify: `client/rig-remote` (commands section, `main` allow-list)
- Test: `tests/test_rig_remote.py` (append)

**Interfaces:**
- Consumes: `remote`, `die`, `usage_die`, `NAME_RE`; harness `world`, `run`, `ssh_calls`, `fail_ssh`, `USER`.
- Produces: `check_job JOB` (exit 2 unless a valid job id), `passthrough RIGCTL_ARGS...` (returns rigctl's rc, 255 → 1); test helper `queued_job(w, name="b") -> str` (job id) and `finish(w, job, ok=True, results=True)`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_rig_remote.py`:

```python
# --- job helpers (spool transitions done directly, like rigd would) ---------------

def staged_bundle(w: W, name="b", where=None) -> pathlib.Path:
    b = (where or w.spool.staging / USER) / name
    b.mkdir(parents=True)
    (b / "manifest.toml").write_text(MANIFEST)
    (b / "fw.elf").write_bytes(b"\x7fELF")
    return b


def queued_job(w: W, name="b") -> str:
    return w.spool.submit(staged_bundle(w, name), USER)


def finish(w: W, job: str, ok=True, results=True) -> None:
    w.spool.claim(job, "rig-f", 1)
    if results:
        res = w.spool.running / "rig-f" / job / "results"
        res.mkdir()
        (res / "energy.csv").write_text("schema,2\n")
    w.spool.finish("rig-f", job, ok, None if ok else "flash failed: no probe")


# --- pass-through -----------------------------------------------------------------

def test_status_list_passthrough(world):
    job = queued_job(world)
    r = run(world, "status", job)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split()[:2] == ["queued", job]
    r = run(world, "list", "--limit", "5")
    assert r.returncode == 0 and job in r.stdout


def test_status_unknown_job_keeps_rigctl_rc(world):
    r = run(world, "status", "20260101-000000-nobody-0000")
    assert r.returncode == 1 and "unknown job" in r.stderr


def test_check_on_queued_job(world):
    job = queued_job(world)
    r = run(world, "check", job)
    assert r.returncode == 1 and "job is queued" in r.stdout


def test_cancel_queued(world):
    job = queued_job(world)
    r = run(world, "cancel", job)
    assert r.returncode == 0, r.stderr
    assert "canceled" in r.stdout
    assert run(world, "cancel", job, "--force").returncode == 1     # already failed


def test_passthrough_usage_errors(world):
    for args in (["status"], ["status", "a", "b"], ["cancel", "a", "--now"],
                 ["list", "--limit"], ["list", "--limit", "x"], ["list", "x"]):
        r = run(world, *args)
        assert r.returncode == 2, args
        assert "usage: rig-remote" in r.stderr
    assert ssh_calls(world) == []


def test_job_id_injection_rejected(world):
    for bad in ("x;touch pwned", "$(id)", "-rf", "a b", "../x"):
        r = run(world, "status", bad)
        assert r.returncode == 2, bad
        assert "invalid job id" in r.stderr
    assert ssh_calls(world) == []
    assert not (world.tmp / "pwned").exists()


def test_passthrough_unreachable_is_exit_1_and_redacted(world):
    fail_ssh(world, 1)
    r = run(world, "status", "20260101-000000-nobody-0000")
    assert r.returncode == 1
    assert "ssh: connect to host <rig-host> port 22" in r.stderr
    assert "VPN" in r.stderr
```

`../x` contains `/`, which `NAME_RE` rejects — that is intended (job ids never contain `/`).

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_rig_remote.py -q -k "passthrough or status or check_on or cancel or injection"`
Expected: FAIL — `unknown command 'status'` (exit 2 where 0/1 expected). `test_passthrough_usage_errors` and `test_job_id_injection_rejected` may already pass for the wrong reason (unknown command → 2); they must still pass after Step 3.

- [ ] **Step 3: Implement**

In `client/rig-remote`, add directly above `main()`:

```bash
# check_job JOB: job ids go into a remote command line, so only [A-Za-z0-9._-].
check_job() {
    [[ $1 =~ $NAME_RE ]] && [ "${1#-}" = "$1" ] || die "invalid job id '$1'"
}

# passthrough RIGCTL_ARGS...: rigctl on the workstation, output and exit code
# unchanged; a failed connection (255) becomes 1.
passthrough() {
    local rc=0
    remote "$RIG_RIGCTL" "$@" || rc=$?
    [ "$rc" -ne 255 ] || rc=1
    return "$rc"
}

cmd_status() {
    [ $# -eq 1 ] || usage_die "status <job>"
    check_job "$1"
    passthrough status "$1"
}

cmd_check() {
    [ $# -eq 1 ] || usage_die "check <job>"
    check_job "$1"
    passthrough check "$1"
}

cmd_cancel() {
    case $# in
        1) check_job "$1"; passthrough cancel "$1" ;;
        2)
            [ "$2" = --force ] || usage_die "cancel <job> [--force]"
            check_job "$1"
            passthrough cancel "$1" --force ;;
        *) usage_die "cancel <job> [--force]" ;;
    esac
}

cmd_list() {
    case $# in
        0) passthrough list ;;
        2)
            [ "$1" = --limit ] && [[ $2 =~ ^[0-9]+$ ]] || usage_die "list [--limit N]"
            passthrough list --limit "$2" ;;
        *) usage_die "list [--limit N]" ;;
    esac
}
```

In `main`, change the allow-list line `doctor) ;;` to:

```bash
        doctor | status | check | cancel | list) ;;
```

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/test_rig_remote.py -q`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add client/rig-remote tests/test_rig_remote.py
git commit -m "rig-remote: status, check, cancel, list pass-through with job-id validation

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: `submit`

**Files:**
- Modify: `client/rig-remote`
- Test: `tests/test_rig_remote.py` (append)

**Interfaces:**
- Consumes: `remote`, `rsync_failed`, `RSYNC_E`, `NAME_RE`, `say`, `die`; harness `staged_bundle(w, name, where)`.
- Produces: `submit_bundle DIR` → prints the job id (only) on stdout; returns 0, rigctl's rc on a refused submit, 1 on transport failure; `die`s (exit 2) on local bundle errors. Test helper `local_bundle(w, name="har") -> pathlib.Path`.

- [ ] **Step 1: Write the failing tests**

Append:

```python
def local_bundle(w: W, name="har") -> pathlib.Path:
    return staged_bundle(w, name, where=w.tmp / "bundles")


def test_submit_queues_and_prints_only_the_job_id(world):
    b = local_bundle(world)
    r = run(world, "submit", str(b))
    assert r.returncode == 0, r.stderr
    job = r.stdout.strip()
    assert r.stdout == job + "\n"
    assert re.fullmatch(rf"\d{{8}}-\d{{6}}-{USER}-[0-9a-f]{{4}}", job)
    assert (world.spool.queue / job / "fw.elf").exists()
    assert list((world.spool.staging / USER).iterdir()) == []     # moved, not copied
    assert "uploading" in r.stderr and f"staging/{USER}/har-" in r.stderr
    assert not (b / "job.toml").exists()                          # local bundle untouched


def test_submit_dot_and_trailing_slash(world):
    b = local_bundle(world, "my_bundle.v2")
    r = run(world, "submit", ".", cwd=b)
    assert r.returncode == 0, r.stderr
    assert f"staging/{USER}/my_bundle.v2-" in r.stderr
    r = run(world, "submit", str(b) + "/")
    assert r.returncode == 0, r.stderr
    assert f"staging/{USER}/my_bundle.v2-" in r.stderr


def test_submit_local_refusals(world):
    assert run(world, "submit", str(world.tmp / "missing")).returncode == 2
    b = local_bundle(world)
    (b / "job.toml").write_text("x")
    r = run(world, "submit", str(b))
    assert r.returncode == 2 and "job.toml" in r.stderr
    b2 = local_bundle(world, "no-manifest")
    (b2 / "manifest.toml").unlink()
    r = run(world, "submit", str(b2))
    assert r.returncode == 2 and "manifest.toml" in r.stderr
    b3 = local_bundle(world, "bad name")
    r = run(world, "submit", str(b3))
    assert r.returncode == 2 and "may only contain" in r.stderr
    assert ssh_calls(world) == []


def test_submit_refused_by_rigctl_keeps_rc_and_upload(world):
    b = local_bundle(world)
    (b / "fw.elf").unlink()                       # manifest names fw.elf
    r = run(world, "submit", str(b))
    assert r.returncode == 2
    assert "submit refused" in r.stderr and "stays in" in r.stderr
    assert r.stdout == ""
    assert len(list((world.spool.staging / USER).iterdir())) == 1


def test_submit_unreachable(world):
    fail_ssh(world, 1)                            # rsync's ssh fails
    r = run(world, "submit", str(local_bundle(world)))
    assert r.returncode == 1
    assert "<rig-host>" in r.stderr and "VPN" in r.stderr and "upload failed" in r.stderr
    assert r.stdout == ""


def test_submit_with_key_path_containing_space(world):
    key = world.home / "my keys" / "id rig"
    key.parent.mkdir()
    key.write_text("key")
    write_env(world, f'RIG_SSH_KEY="{key}"\n')
    r = run(world, "submit", str(local_bundle(world)))
    assert r.returncode == 0, r.stderr
    rsync_call = next(argv for argv in ssh_calls(world) if "--server" in argv)
    assert str(key) in rsync_call                 # reached ssh as ONE argument
```

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_rig_remote.py -q -k submit`
Expected: FAIL — `unknown command 'submit'`.

- [ ] **Step 3: Implement**

Add above `main()`:

```bash
# submit_bundle DIR: upload DIR into a fresh staging dir (a unique name, so an
# aborted earlier upload can never mix in), queue it, print the job id.
# rigctl submit moves the staging dir into the queue.
submit_bundle() {
    local dir=$1 name stage job rc=0
    [ -d "$dir" ] || die "not a directory: $dir"
    [ -f "$dir/manifest.toml" ] || die "$dir has no manifest.toml - not a rig bundle (see INTERFACE.md)"
    [ ! -e "$dir/job.toml" ] || die "$dir contains job.toml (left by an earlier submit) - remove it first"
    name=$(CDPATH='' cd "$dir" && basename "$PWD")
    [[ $name =~ $NAME_RE ]] || die "bundle directory name '$name' may only contain A-Z a-z 0-9 . _ -"
    stage=staging/$RIG_USER/$name-$(date +%Y%m%d-%H%M%S)
    say "uploading $dir to $stage"
    rsync -a -e "$RSYNC_E" "$dir/" "$RIG_HOST:$RIG_SPOOL/$stage/" >/dev/null 2>"$TMP_DIR/rsync.err" || rc=$?
    if [ "$rc" -ne 0 ]; then
        rsync_failed "$TMP_DIR/rsync.err" "$rc"
        say "upload failed"
        return 1
    fi
    job=$(remote "$RIG_RIGCTL" submit "$RIG_SPOOL/$stage") || rc=$?
    if [ "$rc" -ne 0 ]; then
        say "submit failed; the upload stays in $stage"
        [ "$rc" -ne 255 ] || rc=1
        return "$rc"
    fi
    [[ $job =~ $NAME_RE ]] || { say "unexpected output from rigctl submit: $job"; return 1; }
    echo "$job"
}

cmd_submit() {
    [ $# -eq 1 ] || usage_die "submit <bundle-dir>"
    submit_bundle "$1"
}
```

In `main`, extend the allow-list: `doctor | status | check | cancel | list | submit) ;;`

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/test_rig_remote.py -q`
Expected: all PASS. If `test_submit_with_key_path_containing_space` fails on Linux only, the local rsync splits `-e` differently from openrsync — stop and report (spec §6 assumption), do not paper over it.

- [ ] **Step 5: Commit**

```bash
git add client/rig-remote tests/test_rig_remote.py
git commit -m "rig-remote: submit (fresh staging dir per upload, job id alone on stdout)

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 4: `wait`

**Files:**
- Modify: `client/rig-remote`
- Test: `tests/test_rig_remote.py` (append)

**Interfaces:**
- Consumes: `remote`, `REMOTE_QUIET`, `redact`, `ssh_hint`, `check_job`; harness `queued_job`, `finish`, `fail_ssh`.
- Produces: `wait_job JOB TIMEOUT INTERVAL` → 0 when done, 1 otherwise; sets global `WAIT_STATE` (last seen state, or empty) and `RESUME_HINT`; `on_int` (INT trap, installed in `main`). Test helper `finish_later(w, delay=1.0, **finish_kwargs) -> threading.Thread`.

- [ ] **Step 1: Write the failing tests**

Append:

```python
def finish_later(w: W, delay=1.0, **kw) -> threading.Thread:
    """Finish the first queued job `delay` s after it shows up (rigd stand-in)."""
    def go():
        end = time.monotonic() + 30
        while time.monotonic() < end:
            jobs = sorted(p.name for p in w.spool.queue.iterdir())
            if jobs:
                time.sleep(delay)
                finish(w, jobs[0], **kw)
                return
            time.sleep(0.05)
    t = threading.Thread(target=go, daemon=True)
    t.start()
    return t


def test_wait_done(world):
    job = queued_job(world)
    finish(world, job)
    r = run(world, "wait", job)
    assert r.returncode == 0, r.stderr
    assert f"{job}: done" in r.stderr


def test_wait_follows_transitions(world):
    job = queued_job(world)
    t = finish_later(world, delay=1.5)
    r = run(world, "wait", job, "--interval", "1")
    t.join()
    assert r.returncode == 0, r.stderr
    assert r.stderr.count(f"{job}: queued") == 1          # state changes only
    assert f"{job}: done" in r.stderr


def test_wait_failed(world):
    job = queued_job(world)
    finish(world, job, ok=False)
    r = run(world, "wait", job)
    assert r.returncode == 1
    assert "error:" in r.stderr and "flash failed" in r.stderr


def test_wait_timeout(world):
    job = queued_job(world)
    r = run(world, "wait", job, "--timeout", "1", "--interval", "1")
    assert r.returncode == 1
    assert "timeout" in r.stderr and f"rig-remote wait {job}" in r.stderr


def test_wait_tolerates_three_ssh_failures(world):
    job = queued_job(world)
    finish(world, job)
    fail_ssh(world, 3)
    r = run(world, "wait", job, "--interval", "1")
    assert r.returncode == 0, r.stderr
    assert r.stderr.count("retrying") == 3


def test_wait_gives_up_after_fourth_ssh_failure(world):
    job = queued_job(world)
    fail_ssh(world, 4)
    r = run(world, "wait", job, "--interval", "1")
    assert r.returncode == 1
    assert "keeps running on the rig" in r.stderr and f"rig-remote wait {job}" in r.stderr
    assert "<rig-host>" in r.stderr


def test_wait_unknown_job(world):
    r = run(world, "wait", "20260101-000000-nobody-0000")
    assert r.returncode == 1 and "unknown job" in r.stderr


def test_wait_usage(world):
    for args in (["wait"], ["wait", "j", "--interval", "0"], ["wait", "j", "--timeout", "x"],
                 ["wait", "j", "k"], ["wait", "j", "--bogus"]):
        assert run(world, *args).returncode == 2, args


def test_wait_ctrl_c_prints_resume_hint(world):
    job = queued_job(world)
    env = {k: v for k, v in os.environ.items() if not k.startswith("RIG_")}
    env.update(PATH=f"{world.bin}{os.pathsep}{os.environ['PATH']}", HOME=str(world.home),
               TMPDIR=str(world.tmp), RIG_TEST_DIR=str(world.tmp), RIG_ENV_FILE=str(world.env_file))
    p = subprocess.Popen([BASH, str(SCRIPT), "wait", job, "--interval", "1"], env=env,
                         cwd=world.tmp, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(2.0)
    p.send_signal(signal.SIGINT)
    out, err = p.communicate(timeout=20)
    assert p.returncode == 130, err
    assert f"interrupted; resume with: rig-remote wait {job}" in err
    assert HOST not in out + err
```

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_rig_remote.py -q -k wait`
Expected: FAIL — `unknown command 'wait'`.

- [ ] **Step 3: Implement**

Add above `main()`:

```bash
WAIT_STATE=""

on_int() {
    [ -z "$RESUME_HINT" ] || say "interrupted; $RESUME_HINT"
    exit 130
}

# wait_job JOB TIMEOUT INTERVAL: poll rigctl status until done (0) or failed,
# timed out, unreachable (1). TIMEOUT 0 = no timeout. Up to 3 ssh failures in
# a row are tolerated (VPN hiccup). State changes only are reported. Sets
# WAIT_STATE to the last state seen.
wait_job() {
    local job=$1 timeout=$2 interval=$3 out state rc fails=0 start=$SECONDS
    WAIT_STATE=""
    RESUME_HINT="resume with: $PROG wait $job"
    while :; do
        rc=0
        out=$(REMOTE_QUIET=1 remote "$RIG_RIGCTL" status "$job") || rc=$?
        if [ "$rc" -eq 255 ]; then
            fails=$((fails + 1))
            if [ "$fails" -gt 3 ]; then
                redact "$TMP_DIR/ssh.err"
                ssh_hint "$TMP_DIR/ssh.err"
                say "the job keeps running on the rig; $RESUME_HINT"
                return 1
            fi
            say "workstation unreachable ($fails/3), retrying"
        elif [ "$rc" -ne 0 ]; then
            return 1                        # unknown job: rigctl said so on stderr
        else
            fails=0
            state=${out%% *}
            [ "$state" = "$WAIT_STATE" ] || say "$job: $state"
            WAIT_STATE=$state
            case $state in
                done) return 0 ;;
                failed)
                    printf '%s\n' "$out" | grep '^error:' >&2 || true
                    return 1 ;;
                queued | running) ;;
                *) say "unexpected output from rigctl status: ${out%%$'\n'*}"; return 1 ;;
            esac
        fi
        if [ "$timeout" -gt 0 ] && [ $((SECONDS - start)) -ge "$timeout" ]; then
            say "timeout after ${timeout}s, $job is ${WAIT_STATE:-unknown}; $RESUME_HINT"
            return 1
        fi
        sleep "$interval"
    done
}

cmd_wait() {
    local job="" timeout=0 interval=10 syn="wait <job> [--timeout S] [--interval S]"
    while [ $# -gt 0 ]; do
        case $1 in
            --timeout)
                [ $# -ge 2 ] && [[ $2 =~ ^[0-9]+$ ]] || usage_die "$syn"
                timeout=$2; shift 2 ;;
            --interval)
                [ $# -ge 2 ] && [[ $2 =~ ^[1-9][0-9]*$ ]] || usage_die "$syn"
                interval=$2; shift 2 ;;
            -*) usage_die "$syn" ;;
            *) [ -z "$job" ] || usage_die "$syn"; job=$1; shift ;;
        esac
    done
    [ -n "$job" ] || usage_die "$syn"
    check_job "$job"
    wait_job "$job" "$timeout" "$interval"
}
```

`REMOTE_QUIET=1 remote ...` as a prefix assignment to a function call: in bash, the assignment is visible inside the function and restored afterwards (POSIX leaves this unspecified, bash 3.2 does it). The `$( )` subshell would contain it anyway.

In `main`: extend the allow-list with `| wait`, and directly after the `trap 'rm -rf "$TMP_DIR"' EXIT` line add:

```bash
    trap on_int INT
```

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/test_rig_remote.py -q`
Expected: all PASS. Slow but not hung: every rigctl call starts Python + numpy (~0.5–1 s), and the wait tests sleep on purpose — the whole file takes 1–3 minutes from here on.

- [ ] **Step 5: Commit**

```bash
git add client/rig-remote tests/test_rig_remote.py
git commit -m "rig-remote: wait (state changes only, 3 ssh retries, resume hint on Ctrl-C)

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 5: `fetch`

**Files:**
- Modify: `client/rig-remote`
- Test: `tests/test_rig_remote.py` (append)

**Interfaces:**
- Consumes: `remote`, `rsync_failed`, `RSYNC_E`, `ABS_PATH_RE`, `check_job`; harness `queued_job`, `finish`.
- Produces: `fetch_job JOB DEST` → copies, prints DEST on stdout, returns 0; returns 1 (with a message) when the job is not finished, unknown, or the copy fails. Never `exit`s, so `run` can name the step.

- [ ] **Step 1: Write the failing tests**

Append:

```python
def test_fetch_done_default_dest(world):
    job = queued_job(world)
    finish(world, job)
    r = run(world, "fetch", job)
    assert r.returncode == 0, r.stderr
    assert r.stdout == f"results/{job}\n"
    assert (world.tmp / "results" / job / "energy.csv").read_text() == "schema,2\n"


def test_fetch_custom_dest(world):
    job = queued_job(world)
    finish(world, job)
    r = run(world, "fetch", job, "out/x")
    assert r.returncode == 0, r.stderr
    assert (world.tmp / "out" / "x" / "energy.csv").exists()


def test_fetch_failed_job_copies_what_exists(world):
    job = queued_job(world)
    finish(world, job, ok=False, results=False)
    r = run(world, "fetch", job)
    assert r.returncode == 0, r.stderr
    assert "failed" in r.stderr
    assert "flash failed" in (world.tmp / "results" / job / "error.txt").read_text()


def test_fetch_not_finished(world):
    job = queued_job(world)
    r = run(world, "fetch", job)
    assert r.returncode == 1
    assert "nothing to fetch yet" in r.stderr and f"rig-remote wait {job}" in r.stderr
    assert not (world.tmp / "results").exists()


def test_fetch_unknown_and_usage(world):
    assert run(world, "fetch", "20260101-000000-nobody-0000").returncode == 1
    assert run(world, "fetch").returncode == 2
    assert run(world, "fetch", "a", "b", "c").returncode == 2
```

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_rig_remote.py -q -k fetch`
Expected: FAIL — `unknown command 'fetch'`.

- [ ] **Step 3: Implement**

Add above `main()`:

```bash
# fetch_job JOB DEST: copy a finished job to DEST and print DEST. The job dir
# comes from rigctl status (done/ or failed/); a failed job is copied whole
# (error.txt, partial results), a done one only results/.
fetch_job() {
    local job=$1 dest=$2 out state path src rc=0
    out=$(remote "$RIG_RIGCTL" status "$job") || rc=$?
    [ "$rc" -eq 0 ] || return 1
    state=${out%% *}
    path=$(printf '%s\n' "$out" | sed -n 's/^path: *//p')
    [[ $path =~ $ABS_PATH_RE ]] || { say "unexpected output from rigctl status for $job"; return 1; }
    case $state in
        done) src=$path/results/ ;;
        failed)
            src=$path/
            say "$job failed; fetching what exists (error.txt, partial results)" ;;
        *)
            say "$job is $state - nothing to fetch yet (try: $PROG wait $job)"
            return 1 ;;
    esac
    mkdir -p "$dest"
    rsync -a -e "$RSYNC_E" "$RIG_HOST:$src" "$dest/" >/dev/null 2>"$TMP_DIR/rsync.err" || rc=$?
    if [ "$rc" -ne 0 ]; then
        rsync_failed "$TMP_DIR/rsync.err" "$rc"
        say "fetch of $job failed"
        return 1
    fi
    say "fetched $job to $dest"
    echo "$dest"
}

cmd_fetch() {
    [ $# -ge 1 ] && [ $# -le 2 ] || usage_die "fetch <job> [dest]"
    check_job "$1"
    fetch_job "$1" "${2:-results/$1}"
}
```

In `main`, extend the allow-list with `| fetch`.

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/test_rig_remote.py -q`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add client/rig-remote tests/test_rig_remote.py
git commit -m "rig-remote: fetch (done: results/, failed: whatever exists)

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 6: `run`

**Files:**
- Modify: `client/rig-remote`
- Test: `tests/test_rig_remote.py` (append)

**Interfaces:**
- Consumes: `submit_bundle`, `wait_job` + `WAIT_STATE`, `fetch_job`, `remote`; harness `local_bundle`, `finish_later`.
- Produces: `cmd_run`. Contract: stdout's last line is the results path on success and after a check FAIL; stderr names the failing step and the job id.

- [ ] **Step 1: Write the failing tests**

Append:

```python
def job_from(stderr: str) -> str:
    return re.search(r"submitted (\S+)", stderr).group(1)


def test_run_happy_path(world):
    t = finish_later(world)
    r = run(world, "run", str(local_bundle(world)), "--interval", "1",
            extra_env={"RIG_TEST_CHECK_RC": "0"})
    t.join()
    assert r.returncode == 0, r.stderr
    job = job_from(r.stderr)
    assert r.stdout.splitlines()[-1] == f"results/{job}"
    assert (world.tmp / "results" / job / "energy.csv").exists()


def test_run_check_fail_still_fetches(world):
    t = finish_later(world)                       # fake results: the real check fails
    r = run(world, "run", str(local_bundle(world)), "--interval", "1")
    t.join()
    assert r.returncode == 1
    job = job_from(r.stderr)
    assert f"check FAILED for {job}" in r.stderr
    assert (world.tmp / "results" / job / "energy.csv").exists()
    assert r.stdout.splitlines()[-1] == f"results/{job}"


def test_run_job_failed_on_rig(world):
    t = finish_later(world, ok=False, results=False)
    r = run(world, "run", str(local_bundle(world)), "--interval", "1")
    t.join()
    assert r.returncode == 1
    job = job_from(r.stderr)
    assert f"job {job} failed on the rig" in r.stderr
    assert (world.tmp / "results" / job / "error.txt").exists()


def test_run_submit_refused(world):
    b = local_bundle(world)
    (b / "fw.elf").unlink()
    r = run(world, "run", str(b), "--interval", "1")
    assert r.returncode == 2
    assert "submit refused" in r.stderr and "submitted" not in r.stderr


def test_run_unreachable_during_wait(world):
    def cut_later():
        end = time.monotonic() + 30
        while time.monotonic() < end and not any(world.spool.queue.iterdir()):
            time.sleep(0.05)
        fail_ssh(world, 99)
    t = threading.Thread(target=cut_later, daemon=True)
    t.start()
    r = run(world, "run", str(local_bundle(world)), "--interval", "1")
    t.join()
    assert r.returncode == 1
    job = job_from(r.stderr)
    assert f"rig-remote wait {job}" in r.stderr and f"rig-remote fetch {job}" in r.stderr


def test_run_usage(world):
    assert run(world, "run").returncode == 2
    assert run(world, "run", "a", "b").returncode == 2
    assert run(world, "run", "a", "--interval", "0").returncode == 2
```

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_rig_remote.py -q -k run_`
Expected: FAIL — `unknown command 'run'`.

- [ ] **Step 3: Implement**

Add above `main()`:

```bash
# cmd_run: submit -> wait -> check -> fetch. A check FAIL still fetches (the
# results are what one debugs with) but exits 1. Every failure names the step
# and how to continue by hand.
cmd_run() {
    local dir="" interval=10 job check_rc=0 syn="run <bundle-dir> [--interval S]"
    while [ $# -gt 0 ]; do
        case $1 in
            --interval)
                [ $# -ge 2 ] && [[ $2 =~ ^[1-9][0-9]*$ ]] || usage_die "$syn"
                interval=$2; shift 2 ;;
            -*) usage_die "$syn" ;;
            *) [ -z "$dir" ] || usage_die "$syn"; dir=$1; shift ;;
        esac
    done
    [ -n "$dir" ] || usage_die "$syn"
    job=$(submit_bundle "$dir")
    say "submitted $job"
    if ! wait_job "$job" 0 "$interval"; then
        if [ "$WAIT_STATE" = failed ]; then
            fetch_job "$job" "results/$job" || true
            say "run: job $job failed on the rig (see error.txt in the fetched files)"
        else
            say "run: step wait stopped for $job; continue with: $PROG wait $job && $PROG check $job; $PROG fetch $job"
        fi
        return 1
    fi
    RESUME_HINT=""
    remote "$RIG_RIGCTL" check "$job" >&2 || check_rc=$?
    if [ "$check_rc" -eq 255 ]; then
        say "run: step check: workstation unreachable; continue with: $PROG check $job; $PROG fetch $job"
        return 1
    fi
    if ! fetch_job "$job" "results/$job"; then
        say "run: step fetch failed for $job; retry with: $PROG fetch $job"
        return 1
    fi
    if [ "$check_rc" -ne 0 ]; then
        say "run: check FAILED for $job - results fetched for debugging"
        return 1
    fi
}
```

`job=$(submit_bundle "$dir")` is a plain assignment under `set -e`: a failing submit ends the script with submit's own code (2 for a refused bundle) and its own message, which names the step already.

The wait-failure hint names both `wait` and `fetch`, which is what `test_run_unreachable_during_wait` checks.

In `main`, extend the allow-list with `| run`. Final allow-list line:

```bash
        doctor | status | check | cancel | list | submit | wait | fetch | run) ;;
```

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/test_rig_remote.py -q`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add client/rig-remote tests/test_rig_remote.py
git commit -m "rig-remote: run (submit, wait, check, fetch; failures name the step)

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 7: Documentation, spec amendments, version 0.4.0

**Files:**
- Create: `client/README.md`
- Modify: `README.md` (table in "## Skripte"), `deploy/INSTALL.md` ("Submitter workflow" block), `docs/DESIGN.md` (§2 paragraph "Clients install nothing"), `docs/superpowers/specs/2026-10-07-rig-remote-client-design.md`, `pyproject.toml`, `rig/__init__.py`

**Interfaces:** none (docs). The README must match `rig-remote help` exactly in command names, options and env-file lookup order.

- [ ] **Step 1: Write `client/README.md`**

```markdown
# rig-remote

Use the energy-rig queue from your own Linux or macOS machine: upload a bundle,
wait for the measurement, check it and fetch the results — one command.

`rig-remote` wraps the manual workflow of `deploy/INSTALL.md` (`rsync` into your
staging directory, `ssh … rigctl submit`, `rsync` the results back). The
workstation's address lives in an env file that you never commit, and the script
never prints it: not in progress messages, not in errors (ssh's and rsync's error
text is shown with the address replaced by `<rig-host>`).

What that does **not** cover: if `RIG_HOST` is an alias from your `~/.ssh/config`,
ssh may print the alias's real hostname or IP in its errors, which the script
cannot know to hide. And anyone with an account on the workstation knows its
address anyway — this is about keeping it out of git, logs and screenshots, not
about secrecy.

## Prerequisites

- An SSH account on the rig workstation. A rig admin creates it and your staging
  directory with `deploy/add-rig-user.sh <login>`.
- Network access to the workstation: the uni network or the VPN.
- `ssh` and `rsync` — preinstalled on macOS and on most Linux distributions.
- Recommended: an SSH key (`ssh-copy-id` it once), so you are not asked for a
  password. With a password, `rig-remote` keeps one connection open per command,
  so `wait` and `run` ask only once.

## Setup

1. Copy the env-file template to your user config:

   ```sh
   mkdir -p ~/.config/hil-energy-rig
   cp client/rig.env.example ~/.config/hil-energy-rig/rig.env
   ```

2. Fill in the two required values (ask a rig admin for the address):

   ```sh
   RIG_HOST=<ip-or-hostname-or-ssh-alias>
   RIG_USER=<your-login-on-the-workstation>
   ```

3. Check the setup:

   ```sh
   client/rig-remote doctor
   ```

   The `ssh` and `staging` lines must say `ok`, and `rigctl` must show the
   installed version. Optional: put it on your PATH,
   `ln -s "$PWD/client/rig-remote" ~/.local/bin/rig-remote`.

### Where the env file is looked up

First match wins:

1. `-e ENVFILE` on the command line
2. `$RIG_ENV_FILE`
3. `./rig.env` in the current directory
4. `${XDG_CONFIG_HOME:-~/.config}/hil-energy-rig/rig.env`

A file named with `-e` or `$RIG_ENV_FILE` must exist — it never silently falls
back to the others. `RIG_*` variables in your shell do not override the file.

### Env-file format

`KEY=VALUE`, one per line; blank lines and lines starting with `#` are ignored.
The file is read, never executed: values are taken literally (`$HOME` stays
`$HOME`, only a leading `~/` in `RIG_SSH_KEY` is expanded). A value may be
wrapped in `'…'` or `"…"`, and must be if it contains spaces. Comments must be
on their own line: `RIG_HOST=10.0.0.5  # ws` is an error, on purpose. Unknown
keys (typos) and duplicate keys are errors too.

| Key | Required | Default | Meaning |
|---|---|---|---|
| `RIG_HOST` | yes | — | IP, hostname or `~/.ssh/config` alias of the workstation |
| `RIG_USER` | yes | — | your login there; also your staging directory name |
| `RIG_SSH_PORT` | no | ssh's / your alias's | SSH port |
| `RIG_SSH_KEY` | no | ssh's default / agent | private key file |
| `RIG_RIGCTL` | no | `/opt/hil-energy-rig/.venv/bin/rigctl` | rigctl on the workstation |
| `RIG_SPOOL` | no | `/srv/rig/spool` | spool root on the workstation |

## Typical workflow

Build your bundle (a directory with `manifest.toml` and the `.elf`, see
`INTERFACE.md`), then:

```sh
rig-remote run path/to/my_bundle
```

This uploads, queues, waits until the rig is done, runs `rigctl check` and copies
the results to `./results/<job-id>/`. Progress goes to stderr; the last line on
stdout is the results directory.

The same in single steps — useful for long queues, scripts, or several jobs:

```sh
job=$(rig-remote submit path/to/my_bundle)   # prints only the job id
rig-remote status "$job"
rig-remote wait "$job"                       # Ctrl-C is safe: the job keeps running
rig-remote check "$job"
rig-remote fetch "$job"                      # -> ./results/<job-id>/
```

## Commands

Global option: `-e ENVFILE` (before the command).

| Command | What it does | Exit code |
|---|---|---|
| `doctor` | env file, ssh connection, rigctl, staging directory | 0 all ok, 1 otherwise |
| `submit <bundle-dir>` | upload into `staging/<user>/<name>-<timestamp>/`, queue it, print the job id | 0; rigctl's code if refused; 1 unreachable |
| `status <job>` | `rigctl status` | rigctl's |
| `check <job>` | `rigctl check`: plausibility verdict for a done job | rigctl's |
| `cancel <job> [--force]` | `rigctl cancel` | rigctl's |
| `list [--limit N]` | `rigctl list` | rigctl's |
| `wait <job> [--timeout S] [--interval S]` | poll until done; default every 10 s, no timeout | 0 done; 1 failed, timeout, unreachable |
| `fetch <job> [dest]` | copy `results/` of a done job (default `./results/<job>/`); for a failed job everything that exists, incl. `error.txt` | 0 copied; 1 not finished or failed copy |
| `run <bundle-dir> [--interval S]` | submit, wait, check, fetch | 0 all ok; 1 job/check failed or unreachable; 2 refused |
| `help` | usage | 0 |

Exit code 2 always means a bad env file or bad usage. When the workstation is
unreachable, every command exits 1 (never ssh's 255).

`wait` survives short connection drops: up to three failed polls in a row are
retried, the fourth ends `wait` with a hint how to resume. The job itself keeps
running on the rig in every case.

## Troubleshooting

**`hint: cannot reach the workstation`** — not on the uni network / VPN, wrong
`RIG_HOST`, or a non-default SSH port (`RIG_SSH_PORT`). The connect timeout is 10 s.

**`hint: ssh login refused`** — `RIG_USER` is not your workstation login, or the
key is not authorized there. Test by hand: `ssh <user>@<host> true`.

**`hint: unknown host key`** — connect once by hand with `ssh` and accept the key.

**`submit refused: …`** — rigctl rejected the bundle: the manifest does not match
`INTERFACE.md` or names a DUT no rig has. The upload stays in your staging
directory; it is harmless and reused by nothing.

**`invalid submitter name`** / **`RIG_USER … is not a valid rig submitter name`**
— logins must be lowercase, `[a-z_][a-z0-9_-]*`, at most 32 characters.

**`check FAILED for <job>`** — the measurement ran but is implausible (marker
counts, UART cross-check, energy balance, loss trend). `run` fetches the results
anyway; start with `meta.toml` and `run.log` in the results directory. See the
README section on `rigctl check` in the benchmark repo for what each check means.

**`staging: FAIL`** in `doctor` — your staging directory does not exist yet; ask
a rig admin to run `deploy/add-rig-user.sh <your-login>`.
```

- [ ] **Step 2: Pointers in existing docs**

`README.md`, table in "## Skripte": add after the `rig-analyze` row:

```markdown
| `client/rig-remote` | client for submitters: submit, wait, check and fetch jobs from your own machine — see `client/README.md` |
```

`deploy/INSTALL.md`: replace the line `Submitter workflow:` with:

```markdown
Submitter workflow — `client/rig-remote` does all of this from the submitter's
machine (`client/README.md`); by hand it is:
```

`docs/DESIGN.md` §2: after the sentence ending `fetch = \`rsync\` from \`done/\`.` insert:

```markdown
`client/rig-remote` wraps exactly these commands in one bash script (ssh +
rsync only), so the client side still installs nothing.
```

- [ ] **Step 3: Write the amendments back into the spec**

In `docs/superpowers/specs/2026-10-07-rig-remote-client-design.md`:

- §1 Non-goals, first bullet: replace "`ssh`'s own error messages still contain it (documented)." with "ssh/rsync errors are shown with `RIG_HOST` replaced by `<rig-host>`; when `RIG_HOST` is an `~/.ssh/config` alias, ssh may still print the resolved name, which the script cannot know (documented)."
- §4 IP hiding paragraph: append "Captured ssh/rsync stderr is printed with `RIG_HOST` literally replaced by `<rig-host>`."
- §4 command list: `run <bundle-dir> [--interval S]`.
- §5 example and validation: `RIG_SSH_PORT` default is empty (no `-p` passed), because `-p 22` would override the `Port` of an ssh-config alias.
- §3: `.gitignore` gets `rig.env` and `/results/`.

- [ ] **Step 4: Version 0.4.0**

`pyproject.toml`: `version = "0.3.0"` → `version = "0.4.0"`.
`rig/__init__.py`: `__version__ = "0.3.0"` → `__version__ = "0.4.0"`.

- [ ] **Step 5: Check docs against the script**

Run: `bash client/rig-remote help`
Expected: every command and option in the output appears in `client/README.md`'s command table with the same spelling, and the env lookup order matches. Fix the README where it differs.

Run: `uv run pytest -q`
Expected: all PASS (no test hard-codes the version; checked when this plan was written).

- [ ] **Step 6: Commit**

```bash
git add client/README.md README.md deploy/INSTALL.md docs/DESIGN.md docs/superpowers/specs/2026-10-07-rig-remote-client-design.md pyproject.toml rig/__init__.py
git commit -m "rig-remote: user docs, pointers, spec amendments; version 0.4.0

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 8: CI — macOS job, shellcheck on Linux

**Files:**
- Modify: `.github/workflows/release.yml`

**Interfaces:** the `tag` job must depend on both test jobs.

- [ ] **Step 1: Add the macOS job**

In `.github/workflows/release.yml`, add after the `test` job (same indentation level as `test:` and `tag:`):

```yaml
  # rig-remote must run on submitters' Macs: /bin/bash 3.2 and Apple's rsync /
  # openrsync. tests/test_rig_remote.py prefers /bin/bash, so this is the check.
  test-macos:
    runs-on: macos-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v6
      - run: /bin/bash --version | head -1 && rsync --version | head -1
      - run: uv run pytest -q tests/test_rig_remote.py
```

Change the `tag` job's `needs: test` to:

```yaml
    needs: [test, test-macos]
```

Cost note: the repo is private, so macOS runner minutes bill at 10× Linux. The workflow only runs on pushes to `master` (release pushes), so this is a handful of minutes per release.

The ubuntu `test` job already runs `tests/test_rig_remote.py` as part of `uv run pytest -q`, and `ubuntu-latest` ships `shellcheck`, so `test_shellcheck_clean` runs there instead of skipping.

- [ ] **Step 2: Validate the workflow file**

Run: `uv run python -c "import sys, yaml" 2>/dev/null || echo "no pyyaml, skip"` — if PyYAML is unavailable, check the indentation by eye against the existing `test:` job; do not add a dependency for this.

Run: `git diff .github/workflows/release.yml`
Expected: only the new job and the `needs` line changed.

- [ ] **Step 3: Shellcheck locally if available**

Run: `command -v shellcheck && shellcheck -s bash -S warning client/rig-remote || echo "shellcheck not installed - CI (ubuntu) will run it"`
Expected: no findings, or the skip message. Fix real findings; for an intentional pattern add a `# shellcheck disable=SCxxxx` comment with a one-line reason (SC2088 for `ControlPath=~/...` is already disabled in Task 1).

- [ ] **Step 4: Full suite, both bashes where possible**

Run: `uv run pytest -q`
Expected: all PASS.
On macOS additionally: `RIG_TEST_BASH="$(command -v bash)" uv run pytest -q tests/test_rig_remote.py` (Homebrew bash 5, if installed) — expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add .github/workflows/release.yml
git commit -m "ci: run rig-remote tests on macOS (bash 3.2, Apple rsync) before tagging

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

## After the last task

Not part of any task, and in this order:

1. **Real-workstation smoke test (blocks any "done" claim).** The test harness proves the script's logic, not that it works against the rig: the fake ssh drops every `-o` option, so `ControlMaster`/`ControlPersist` inside `$( )`, `~` in `ControlPath`, password and host-key prompts, a remote shell rc file that prints to stdout (would break `state=${out%% *}`), and openrsync ↔ remote GNU rsync negotiation are never exercised. On uni network / VPN, with a real `~/.config/hil-energy-rig/rig.env`: `rig-remote doctor`, then `submit` → `wait` → `check` → `fetch` one real bundle (e.g. a bundle built by the benchmark project), then the same via `run`. Needs the user (VPN, rig time); record the outcome.
2. Per the user's global rules: run `/adversarial-review` on the branch diff (`master...feat/rig-remote-client`) and triage every finding before proposing a PR or merge.
3. Do not push; the user decides when (a push to `master` creates the v0.4.0 release).
