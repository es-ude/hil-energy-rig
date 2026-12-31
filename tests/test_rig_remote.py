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
from tests._elf import write_elf
from tests.test_ctl import MANIFEST, REG

ROOT = pathlib.Path(__file__).parents[1]
SCRIPT = ROOT / "client" / "rig-remote"
# /bin/bash on macOS is bash 3.2: running the suite there is the 3.2 check.
BASH = os.environ.get("RIG_TEST_BASH") or ("/bin/bash" if os.path.exists("/bin/bash") else "bash")
HOST = "203.0.113.77"           # TEST-NET-3; must never appear in the script's output
USER = pwd.getpwuid(os.getuid()).pw_name
NEW_CONF_DIR = "hil-energy-rig"
NEW_RIGCTL = "/opt/hil-energy-rig/.venv/bin/rigctl"
# Names before v0.5.0, read from the script: they live in its migration code only.
OLD = dict(re.findall(r"^(OLD_[A-Z_]+)=(\S+)$", SCRIPT.read_text(), re.M))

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
# ssh-fail: the kinds of the next failing calls, one letter each, consumed in
# order: c = never connected, d = broke off without a word (ControlMaster died),
# x = the command runs, then the connection breaks off, p = login refused,
# a = too many authentication failures, n = no common host key type,
# o = this call goes through.
kinds=$(cat "$RIG_TEST_DIR/ssh-fail" 2>/dev/null || true)
if [ -n "$kinds" ]; then
    printf '%s' "${kinds#?}" > "$RIG_TEST_DIR/ssh-fail"
fi
if [ -n "$kinds" ] && [ "${kinds#o}" = "$kinds" ]; then
    case $kinds in
        c*) echo "ssh: connect to host $host port 22: Operation timed out" >&2 ;;
        x*) sh -c "$*" ;;
        p*) echo "$host: Permission denied (publickey)." >&2 ;;
        a*) echo "Received disconnect from $host port 22:2: Too many authentication failures" >&2 ;;
        n*) echo "Unable to negotiate with $host port 22: no matching host key type found." >&2 ;;
    esac
    exit 255
fi
[ -f "$RIG_TEST_DIR/ssh-warn" ] && echo "Warning: Permanently added '$host' (ED25519) to the list of known hosts." >&2
[ -f "$RIG_TEST_DIR/ssh-warn-lower" ] && echo "ssh: Could not resolve hostname $(printf '%s' "$host" | tr '[:upper:]' '[:lower:]')" >&2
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


def fail_ssh(w: W, n: int = 0, kinds: str = "") -> None:
    """Fail the next ssh calls with exit 255: n connections that were never made,
    or one per letter of kinds (c = never connected, d = broke off without a
    word from ssh, as when the ControlMaster dies in the background, x = the
    command runs, then the connection breaks off, p = login refused, a = too
    many authentication failures, n = no common host key type, o = this call
    goes through)."""
    (w.tmp / "ssh-fail").write_text(kinds or "c" * n)


# --- help / dispatch ----------------------------------------------------------

def test_help_needs_no_env_file(world):
    r = run(world, "help", env_file=False)
    assert r.returncode == 0
    assert "usage: rig-remote" in r.stdout and "rig.env.example" in r.stdout
    assert f"~/.config}}/{NEW_CONF_DIR}/rig.env" in r.stdout


def test_unknown_command_and_option(world):
    assert run(world, "frobnicate").returncode == 2
    assert run(world, "-x", "doctor").returncode == 2
    assert run(world).returncode == 2


# --- env file lookup ------------------------------------------------------------

def test_lookup_order(world):
    a, b = world.tmp / "a.env", world.tmp / "b.env"
    for p in (a, b):
        p.write_text(world.env_file.read_text())
    cfg = world.home / ".config" / NEW_CONF_DIR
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
    (xdg / NEW_CONF_DIR).mkdir(parents=True)
    (xdg / NEW_CONF_DIR / "rig.env").write_text(world.env_file.read_text())
    r = run(world, "doctor", env_file=False, extra_env={"XDG_CONFIG_HOME": str(xdg)})
    assert f"env file: {xdg / NEW_CONF_DIR / 'rig.env'}" in r.stdout


def test_old_names_are_known():
    assert OLD.keys() == {"OLD_CONF_DIR", "OLD_DEST"}
    assert OLD["OLD_CONF_DIR"] != NEW_CONF_DIR and not NEW_RIGCTL.startswith(OLD["OLD_DEST"] + "/")


@pytest.mark.parametrize("xdg", [False, True])
def test_old_env_file_stops_with_a_move_hint(world, xdg):
    base = world.tmp / "xdg" if xdg else world.home / ".config"
    old, new = base / OLD["OLD_CONF_DIR"] / "rig.env", base / NEW_CONF_DIR / "rig.env"
    old.parent.mkdir(parents=True)
    old.write_text(world.env_file.read_text())
    r = run(world, "doctor", env_file=False, extra_env={"XDG_CONFIG_HOME": str(base)} if xdg else None)
    assert r.returncode == 2
    assert f"found old env file at {old}; move it:" in r.stderr
    assert f'mkdir -p "{new.parent}" && mv "{old}" "{new}"' in r.stderr
    assert ssh_calls(world) == []                      # no silent fallback
    assert not new.exists()                            # nothing moved for the user


def test_old_env_file_is_ignored_once_the_new_one_exists(world):
    base = world.home / ".config"
    for d in (OLD["OLD_CONF_DIR"], NEW_CONF_DIR):
        (base / d).mkdir(parents=True)
        (base / d / "rig.env").write_text(world.env_file.read_text())
    r = run(world, "doctor", env_file=False)
    assert r.returncode == 0, r.stderr
    assert f"env file: {base / NEW_CONF_DIR / 'rig.env'}" in r.stdout
    assert "old env file" not in r.stderr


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
    assert f"{NEW_CONF_DIR}/rig.env" in r.stderr


# --- env file parsing and validation --------------------------------------------

@pytest.mark.parametrize("extra, base, msg", [
    ("RIG_HOTS=x\n", True, "unknown key"),
    ("RIG_USER=other\n", True, "duplicate key RIG_USER"),
    ("RIG_SSH_PORT=22  # default\n", True, "whitespace"),
    ('RIG_SSH_PORT="22\n', True, "unterminated quote"),
    ("just text\n", True, "expected KEY=VALUE"),
    (f"RIG_USER={USER}\n", False, "RIG_HOST is not set"),
    ("RIG_HOST=-oProxyCommand=evil\nRIG_USER=leo\n", False, "RIG_HOST must not"),
    ("RIG_HOST=leo@h\nRIG_USER=leo\n", False, "put the login in RIG_USER"),
    ("RIG_HOST=fe80::1\nRIG_USER=leo\n", False, "alias from ~/.ssh/config"),
    ("RIG_HOST=h:2222\nRIG_USER=leo\n", False, "alias from ~/.ssh/config"),
    ("RIG_HOST=ws.example\nRIG_USER=Leo\n", False, "not a valid rig submitter name"),
    ("RIG_SSH_PORT=70000\n", True, "RIG_SSH_PORT"),
    ("RIG_SSH_PORT=ssh\n", True, "RIG_SSH_PORT"),
    ("RIG_SSH_KEY=/does/not/exist\n", True, "RIG_SSH_KEY not found"),
    ("RIG_HOST=ws.example\nRIG_USER=leo\nRIG_RIGCTL=rigctl\n", False, "RIG_RIGCTL"),
    ("RIG_HOST=ws.example\nRIG_USER=leo\nRIG_SPOOL=/srv/rig spool\n", False, "whitespace"),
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


def test_concurrent_first_runs_with_empty_home(world):
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(2) as ex:
        results = list(ex.map(lambda _: run(world, "doctor"), range(2)))
    assert [r.returncode for r in results] == [0, 0], [r.stderr for r in results]
    assert (world.home / ".ssh").is_dir()


def test_existing_ssh_dir_is_left_untouched(world):
    ssh = world.home / ".ssh"
    ssh.mkdir()
    ssh.chmod(0o755)
    r = run(world, "doctor")
    assert r.returncode == 0, r.stderr
    assert (ssh.stat().st_mode & 0o777) == 0o755


def test_new_ssh_dir_is_mode_700(world):
    r = run(world, "doctor")
    assert r.returncode == 0, r.stderr
    assert ((world.home / ".ssh").stat().st_mode & 0o777) == 0o700


def test_host_equal_to_user_is_redacted_in_doctor(world):
    world.env_file.write_text(
        f"RIG_HOST={USER}\nRIG_USER={USER}\nRIG_RIGCTL={world.tmp / 'rigctl'}\n"
        f"RIG_SPOOL={world.spool.root}\n")
    r = run(world, "doctor")
    assert r.returncode == 0, r.stderr
    assert "RIG_USER=<rig-host>" in r.stdout
    assert f"RIG_USER={USER}" not in r.stdout + r.stderr


def test_doctor_unreachable(world):
    fail_ssh(world, 1)
    r = run(world, "doctor")
    assert r.returncode == 1
    assert "<rig-host>" in r.stderr and "VPN" in r.stderr
    assert "ssh:      FAIL" in r.stdout


def test_default_rigctl_is_the_new_install_path(world):
    world.env_file.write_text(f"RIG_HOST={HOST}\nRIG_USER={USER}\nRIG_SPOOL={world.spool.root}\n")
    r = run(world, "doctor")
    assert any(NEW_RIGCTL in argv for argv in ssh_calls(world))
    if not os.path.exists(NEW_RIGCTL):                 # not on the workstation itself
        assert r.returncode == 1
        assert f"rigctl:   FAIL - {NEW_RIGCTL} did not run" in r.stdout


def test_doctor_fails_on_the_old_rigctl_path(world):
    old = f"{OLD['OLD_DEST']}/.venv/bin/rigctl"
    world.env_file.write_text(f"RIG_HOST={HOST}\nRIG_USER={USER}\nRIG_RIGCTL={old}\n"
                              f"RIG_SPOOL={world.spool.root}\n")
    r = run(world, "doctor")
    assert r.returncode == 1
    assert f"rigctl:   FAIL - RIG_RIGCTL={old} is the install path before v0.5.0" in r.stdout
    assert f"set RIG_RIGCTL={NEW_RIGCTL} in {world.env_file}" in r.stdout
    assert ssh_calls(world) == []                      # checked before any connection


def test_doctor_missing_staging_dir(world):
    (world.spool.staging / USER).rmdir()
    r = run(world, "doctor")
    assert r.returncode == 1
    assert "add-rig-user.sh" in r.stdout


def test_ssh_warning_on_success_is_redacted(world):
    (world.tmp / "ssh-warn").write_text("")
    r = run(world, "doctor")
    assert r.returncode == 0, r.stderr
    assert "Permanently added '<rig-host>'" in r.stderr


def test_redaction_covers_the_lowercased_host(world):
    # ssh prints the host lowercased; the mixed-case RIG_HOST must not leak either way.
    write_env(world, "", base=False)
    world.env_file.write_text(
        f"RIG_HOST=Rig-Host.Example\nRIG_USER={USER}\nRIG_RIGCTL={world.tmp / 'rigctl'}\n"
        f"RIG_SPOOL={world.spool.root}\n")
    (world.tmp / "ssh-warn").write_text("")
    (world.tmp / "ssh-warn-lower").write_text("")
    r = run(world, "doctor")
    assert r.returncode == 0, r.stderr
    assert "Permanently added '<rig-host>'" in r.stderr
    assert "Could not resolve hostname <rig-host>" in r.stderr
    assert "Rig-Host.Example" not in r.stdout + r.stderr
    assert "rig-host.example" not in r.stdout + r.stderr


def test_host_that_is_a_word_is_redacted_only_in_outside_text(world):
    # An alias like "workstation" also occurs in the script's own messages: those
    # must stay readable, while ssh's error text must still hide the alias.
    world.env_file.write_text(
        f"RIG_HOST=workstation\nRIG_USER={USER}\nRIG_RIGCTL={world.tmp / 'rigctl'}\n"
        f"RIG_SPOOL={world.spool.root}\n")
    fail_ssh(world, 1)
    r = run(world, "doctor")
    assert r.returncode == 1
    assert "ssh: connect to host <rig-host> port 22" in r.stderr
    assert "hint: cannot reach the workstation" in r.stderr
    assert "host workstation" not in r.stdout + r.stderr


def test_ssh_keepalive_options_reach_ssh(world):
    r = run(world, "doctor")
    assert r.returncode == 0, r.stderr
    calls = ssh_calls(world)
    assert calls
    for argv in calls:
        assert "ServerAliveInterval=15" in argv and "ServerAliveCountMax=3" in argv
        assert argv[argv.index("ServerAliveInterval=15") - 1] == "-o"
        assert argv[argv.index("ServerAliveCountMax=3") - 1] == "-o"


def test_ssh_login_is_rig_user(world):
    r = run(world, "doctor")
    assert r.returncode == 0, r.stderr
    calls = ssh_calls(world)
    assert calls and all(argv[argv.index("-l") + 1] == USER for argv in calls if "-l" in argv)
    assert all("-l" in argv for argv in calls)


def test_shellcheck_clean():
    import shutil
    if not shutil.which("shellcheck"):
        pytest.skip("shellcheck not installed")
    # -S warning: info/style notes (e.g. SC2015 on `a && b || die`) are not failures.
    r = subprocess.run(["shellcheck", "-s", "bash", "-S", "warning", str(SCRIPT)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


# --- job helpers (spool transitions done directly, like rigd would) ---------------

def staged_bundle(w: W, name="b", where=None) -> pathlib.Path:
    b = (where or w.spool.staging / USER) / name
    b.mkdir(parents=True)
    (b / "manifest.toml").write_text(MANIFEST)
    write_elf(b / "fw.elf")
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


def test_concurrent_submits_of_one_bundle_stay_separate(world):
    import concurrent.futures
    b = local_bundle(world)
    with concurrent.futures.ThreadPoolExecutor(2) as ex:
        results = list(ex.map(lambda _: run(world, "submit", str(b)), range(2)))
    assert [r.returncode for r in results] == [0, 0], [r.stderr for r in results]
    jobs = [r.stdout.strip() for r in results]
    assert len(set(jobs)) == 2
    for job in jobs:
        files = {p.name for p in (world.spool.queue / job).iterdir()} - {"job.toml"}
        assert files == {"manifest.toml", "fw.elf"}
    assert list((world.spool.staging / USER).iterdir()) == []


def test_submit_bundle_path_containing_the_host_is_redacted(world):
    b = local_bundle(world, HOST)               # run() fails on any HOST in the output
    r = run(world, "submit", str(b))
    assert r.returncode == 0, r.stderr
    assert "uploading" in r.stderr and "<rig-host>" in r.stderr


def test_job_id_on_stdout_is_never_redacted(world):
    # Host equal to the login: the host string is a substring of the job id.
    world.env_file.write_text(
        f"RIG_HOST={USER}\nRIG_USER={USER}\nRIG_RIGCTL={world.tmp / 'rigctl'}\n"
        f"RIG_SPOOL={world.spool.root}\n")
    r = run(world, "submit", str(local_bundle(world)))
    assert r.returncode == 0, r.stderr
    job = r.stdout.strip()
    assert re.fullmatch(rf"\d{{8}}-\d{{6}}-{USER}-[0-9a-f]{{4}}", job), r.stdout
    assert (world.spool.queue / job).is_dir()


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
    assert "retrying in" not in r.stderr             # VPN off: fail fast, no retries
    assert r.stdout == ""


@pytest.mark.parametrize("kinds", ["pppp", "aaaa", "nnnn"])
def test_submit_does_not_retry_a_refused_login(world, kinds):
    fail_ssh(world, kinds=kinds)                  # retrying could trip fail2ban
    r = run(world, "submit", str(local_bundle(world)))
    assert r.returncode == 1
    assert "retrying in" not in r.stderr
    assert "broke off" not in r.stderr


def test_submit_stops_retrying_when_the_login_is_refused(world):
    fail_ssh(world, kinds="dp")                   # breaks off, then the key is refused
    r = run(world, "submit", str(local_bundle(world)))
    assert r.returncode == 1
    assert r.stderr.count("retrying in") == 1
    assert "ssh login refused" in r.stderr


def test_submit_retries_an_upload_that_broke_off(world):
    fail_ssh(world, kinds="d")
    r = run(world, "submit", str(local_bundle(world)))
    assert r.returncode == 0, r.stderr
    assert r.stderr.count("retrying in") == 1
    job = r.stdout.strip()
    assert (world.spool.queue / job / "fw.elf").exists()
    targets = re.findall(rf"staging/{USER}/[^]/]+", (world.tmp / "ssh-argv").read_text())
    assert len(targets) == 3 and len(set(targets)) == 1           # both uploads, then submit


def test_submit_retry_drops_files_removed_from_the_bundle_meanwhile(world):
    bundle = local_bundle(world)
    (bundle / "stale.bin").write_text("x")
    # The first upload gets through, then breaks off; the file goes before the retry.
    _exe(world.bin / "sleep", f'#!/bin/sh\nrm -f "{bundle / "stale.bin"}"\n')
    fail_ssh(world, kinds="x")
    r = run(world, "submit", str(bundle))
    assert r.returncode == 0, r.stderr
    assert not (world.spool.queue / r.stdout.strip() / "stale.bin").exists()


def test_submit_retry_tolerates_the_network_still_being_down(world):
    fail_ssh(world, kinds="dc")                   # breaks off, then reconnecting fails once
    r = run(world, "submit", str(local_bundle(world)))
    assert r.returncode == 0, r.stderr
    assert r.stderr.count("retrying in") == 2


def test_submit_gives_up_after_three_retries_and_says_it_broke_off(world):
    fail_ssh(world, kinds="dddd")
    r = run(world, "submit", str(local_bundle(world)))
    assert r.returncode == 1
    assert r.stderr.count("retrying in") == 3
    assert "connection to the workstation broke off" in r.stderr
    assert "run the command again" in r.stderr
    assert "cannot reach" not in r.stderr
    assert "upload failed" in r.stderr and r.stdout == ""


def test_submit_gives_up_with_rerun_advice_when_reconnecting_keeps_failing(world):
    fail_ssh(world, kinds="dccc")                 # broke off, then the VPN stays down
    r = run(world, "submit", str(local_bundle(world)))
    assert r.returncode == 1
    assert r.stderr.count("retrying in") == 3
    assert "run the command again" in r.stderr
    assert f"staging/{USER}/" in r.stderr.split("retrying in")[-1]   # where the broken upload is


def test_submit_queued_before_the_drop_does_not_claim_it_is_still_staged(world):
    fail_ssh(world, kinds="ox")                   # rigctl submit queues it, then the line dies
    r = run(world, "submit", str(local_bundle(world)))
    assert r.returncode == 1
    assert len(list(world.spool.queue.iterdir())) == 1
    assert "may be queued anyway" in r.stderr
    assert "upload stays in" not in r.stderr


def test_submit_step_broke_off_warns_of_a_duplicate_instead_of_rerun(world):
    # Upload fine, then the connection dies around `rigctl submit`: the job may
    # be queued already, so running the command again could submit it twice.
    fail_ssh(world, kinds="od")
    r = run(world, "submit", str(local_bundle(world)))
    assert r.returncode == 1
    assert "connection to the workstation broke off" in r.stderr
    assert "run the command again" not in r.stderr
    assert "rig-remote list" in r.stderr


def test_submit_with_key_path_containing_space(world):
    key = world.home / "my keys" / "id rig"
    key.parent.mkdir()
    key.write_text("key")
    write_env(world, f'RIG_SSH_KEY="{key}"\n')
    r = run(world, "submit", str(local_bundle(world)))
    assert r.returncode == 0, r.stderr
    rsync_call = next(argv for argv in ssh_calls(world) if "--server" in argv)
    assert str(key) in rsync_call                 # reached ssh as ONE argument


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


def test_wait_timeout_is_not_overshot_by_a_long_interval(world):
    job = queued_job(world)
    t0 = time.monotonic()
    r = run(world, "wait", job, "--timeout", "2", "--interval", "30")
    elapsed = time.monotonic() - t0
    assert r.returncode == 1
    assert "timeout" in r.stderr
    assert elapsed < 10, elapsed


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


# --- fetch --------------------------------------------------------------------------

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


# --- config init ----------------------------------------------------------------

def _xdg_env_file(w: W) -> pathlib.Path:
    return w.home / ".config" / NEW_CONF_DIR / "rig.env"


def test_config_init_writes_user_file(world):
    r = run(world, "config", "init", "--host", HOST, "--user", USER, env_file=False)
    assert r.returncode == 0, r.stderr
    f = _xdg_env_file(world)
    text = f.read_text()
    assert f"RIG_HOST={HOST}\n" in text and f"RIG_USER={USER}\n" in text
    assert "RIG_SSH_PORT" not in text and "RIG_SSH_KEY" not in text
    assert f.stat().st_mode & 0o777 == 0o600
    assert "doctor" in r.stderr
    assert not ssh_calls(world)                     # no connection needed
    assert not list(f.parent.glob("*.tmp.*"))


def test_config_init_roundtrip_doctor(world):
    """The written file is accepted by the strict parser of every other command."""
    target = world.tmp / "new.env"
    r = run(world, "-e", str(target), "config", "init", "--host", HOST, "--user", USER,
            "--port", "2222", env_file=False)
    assert r.returncode == 0, r.stderr
    with target.open("a") as f:
        f.write(f"RIG_RIGCTL={world.tmp / 'rigctl'}\nRIG_SPOOL={world.spool.root}\n")
    r = run(world, "-e", str(target), "doctor", env_file=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "2222" in ssh_calls(world)[0]


def test_config_init_key_with_tilde_and_space(world):
    key = world.home / "my keys" / "id_rig"
    key.parent.mkdir()
    key.write_text("x")
    r = run(world, "config", "init", "--host", HOST, "--user", USER,
            "--key", "~/my keys/id_rig", env_file=False)
    assert r.returncode == 0, r.stderr
    assert 'RIG_SSH_KEY="~/my keys/id_rig"\n' in _xdg_env_file(world).read_text()


def test_config_init_honours_rig_env_file(world):
    world.env_file.unlink()
    r = run(world, "config", "init", "--host", HOST, "--user", USER)
    assert r.returncode == 0, r.stderr
    assert f"RIG_USER={USER}" in world.env_file.read_text()
    assert not _xdg_env_file(world).exists()


def test_config_init_refuses_overwrite_without_force(world):
    before = world.env_file.read_text()
    r = run(world, "config", "init", "--host", HOST, "--user", USER)
    assert r.returncode == 2
    assert "exists" in r.stderr and "--force" in r.stderr
    assert world.env_file.read_text() == before
    r = run(world, "config", "init", "--host", HOST, "--user", USER, "--force")
    assert r.returncode == 0, r.stderr
    assert "RIG_SPOOL" not in world.env_file.read_text()


@pytest.mark.parametrize("args, msg", [
    (["--host", HOST, "--user", "Bad.User"], "not a valid rig submitter name"),
    (["--host", HOST, "--user", USER, "--port", "99999"], "RIG_SSH_PORT"),
    (["--host", f"me@{HOST}", "--user", USER], "RIG_USER"),
    (["--host", HOST, "--user", USER, "--key", "/nonexistent/key"], "not found"),
    (["--host", "a b", "--user", USER], "whitespace"),
    (["--host", HOST], "stdin is not a terminal"),
    (["--user", USER, "--bogus"], "usage"),
])
def test_config_init_rejects_bad_values(world, args, msg):
    r = run(world, "config", "init", *args, env_file=False)
    assert r.returncode == 2, r.stderr
    assert msg in r.stderr
    assert not _xdg_env_file(world).exists()


def test_config_needs_subcommand(world):
    r = run(world, "config", env_file=False)
    assert r.returncode == 2 and "config init" in r.stderr


def test_config_init_warns_about_local_rig_env(world):
    cwd = world.tmp / "proj"
    cwd.mkdir()
    (cwd / "rig.env").write_text("")
    r = run(world, "config", "init", "--host", HOST, "--user", USER, env_file=False, cwd=cwd)
    assert r.returncode == 0, r.stderr
    assert "./rig.env" in r.stderr and "precedence" in r.stderr


def test_config_init_asks_on_terminal(world):
    """Missing values are asked for on a terminal; the login defaults to the local one."""
    import pty
    master, slave = pty.openpty()
    os.write(master, f"{HOST}\n\n".encode())
    env = {k: v for k, v in os.environ.items() if not k.startswith("RIG_")}
    env.update(PATH=f"{world.bin}{os.pathsep}{os.environ['PATH']}", HOME=str(world.home),
               TMPDIR=str(world.tmp))
    env.pop("XDG_CONFIG_HOME", None)
    try:
        r = subprocess.run([BASH, str(SCRIPT), "config", "init"], env=env, cwd=world.tmp,
                           stdin=slave, capture_output=True, text=True, timeout=30)
    finally:
        os.close(slave)
        os.close(master)
    assert r.returncode == 0, r.stderr
    assert "workstation address" in r.stderr and f"[{USER}]" in r.stderr
    assert HOST not in r.stdout + r.stderr
    text = _xdg_env_file(world).read_text()
    assert f"RIG_HOST={HOST}\n" in text and f"RIG_USER={USER}\n" in text


# --- update ---------------------------------------------------------------------

GIT_ENV = dict(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def git(cwd, *args) -> str:
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def clones(tmp_path):
    """origin (bare), upstream (where new commits come from), user (the
    submitter's clone, reached through a symlink like ~/.local/bin/rig-remote)."""
    origin, up, user = tmp_path / "origin.git", tmp_path / "upstream", tmp_path / "user"
    git(tmp_path, "init", "-q", "--bare", "-b", "master", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(up))
    (up / "client").mkdir()
    (up / "client" / "rig-remote").write_bytes(SCRIPT.read_bytes())
    (up / "pyproject.toml").write_text('[project]\nversion = "1.0.0"\n')
    git(up, "add", "-A")
    git(up, "commit", "-q", "-m", "v1")
    git(up, "push", "-q", "origin", "master")
    git(tmp_path, "clone", "-q", str(origin), str(user))
    link = tmp_path / "bin" / "rig-remote"
    link.parent.mkdir()
    link.symlink_to(user / "client" / "rig-remote")
    return collections.namedtuple("C", "up user link tmp")(up, user, link, tmp_path)


def push_v2(c):
    (c.up / "pyproject.toml").write_text('[project]\nversion = "1.1.0"\n')
    git(c.up, "commit", "-q", "-am", "v2")
    git(c.up, "push", "-q", "origin", "master")


def run_update(c, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("RIG_")}
    env.update(GIT_ENV, HOME=str(c.tmp), TMPDIR=str(c.tmp))
    return subprocess.run([BASH, str(c.link), "update", *args], env=env, cwd=c.tmp,
                          capture_output=True, text=True, timeout=60)


def test_update_fast_forwards(clones):
    push_v2(clones)
    r = run_update(clones)
    assert r.returncode == 0, r.stderr
    assert git(clones.user, "rev-parse", "HEAD") == git(clones.up, "rev-parse", "HEAD")
    assert "v1.1.0" in r.stderr and "->" in r.stderr


def test_update_up_to_date(clones):
    r = run_update(clones)
    assert r.returncode == 0, r.stderr
    assert "up to date: v1.0.0" in r.stderr


def test_update_check_changes_nothing(clones):
    head = git(clones.user, "rev-parse", "HEAD")
    push_v2(clones)
    r = run_update(clones, "--check")
    assert r.returncode == 0, r.stderr
    assert "update available: 1 new commit" in r.stderr
    assert git(clones.user, "rev-parse", "HEAD") == head


def test_update_refuses_diverged_clone(clones):
    push_v2(clones)
    (clones.user / "mine.txt").write_text("x")
    git(clones.user, "add", "mine.txt")
    git(clones.user, "commit", "-q", "-m", "local")
    head = git(clones.user, "rev-parse", "HEAD")
    r = run_update(clones)
    assert r.returncode == 1
    assert "local commit" in r.stderr
    assert git(clones.user, "rev-parse", "HEAD") == head


def test_update_refuses_conflicting_local_change(clones):
    push_v2(clones)
    (clones.user / "pyproject.toml").write_text("edited\n")
    head = git(clones.user, "rev-parse", "HEAD")
    r = run_update(clones)
    assert r.returncode == 1
    assert "fast-forward failed" in r.stderr
    assert git(clones.user, "rev-parse", "HEAD") == head
    assert (clones.user / "pyproject.toml").read_text() == "edited\n"


def test_update_outside_git_clone(tmp_path):
    copy = tmp_path / "rig-remote"
    copy.write_bytes(SCRIPT.read_bytes())
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(tmp_path.parent)}
    r = subprocess.run([BASH, str(copy), "update"], env=env, capture_output=True, text=True)
    assert r.returncode == 2
    assert "not in a git clone" in r.stderr


def test_update_bad_usage(clones):
    r = run_update(clones, "--now")
    assert r.returncode == 2 and "usage" in r.stderr
