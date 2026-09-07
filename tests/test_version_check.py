"""deploy/rig-version-check under its test hooks: no root, no network, no venv."""
import os
import pathlib
import subprocess
import tomllib

import pytest

SCRIPT = pathlib.Path(__file__).parents[1] / "deploy" / "rig-version-check"

LS_REMOTE = """\
aaa\trefs/tags/v0.1.0
bbb\trefs/tags/v0.2.0
ccc\trefs/tags/v0.2.0^{}
ddd\trefs/tags/v0.2.1
eee\trefs/tags/v0.2.1^{}
fff\trefs/tags/v0.10.0
ggg\trefs/tags/experiment
"""


@pytest.fixture
def world(tmp_path):
    env_file = tmp_path / "install.env"
    env_file.write_text(f'ADMIN=leo\nDEST={tmp_path}\n')
    ls = tmp_path / "ls-remote.sh"
    ls.write_text("#!/bin/sh\ncat \"$RIG_TEST_TAGS\"\n")
    ls.chmod(0o755)
    (tmp_path / "tags").write_text(LS_REMOTE)
    hook = tmp_path / "hook.sh"
    hook.write_text('#!/bin/sh\necho "$@" >> "$RIG_TEST_HOOK_LOG"\nexit "${RIG_TEST_HOOK_RC:-0}"\n')
    hook.chmod(0o755)
    return tmp_path


def run(world, installed="0.2.0", hook_rc=0, tags="tags"):
    env = dict(os.environ,
               RIG_VC_ENV=str(world / "install.env"),
               RIG_VC_STATE=str(world / "state.toml"),
               RIG_VC_LS_REMOTE=str(world / "ls-remote.sh"),
               RIG_VC_INSTALLED=installed,
               RIG_VC_HOOK=f"{world / 'hook.sh'} 4711",
               RIG_TEST_TAGS=str(world / tags),
               RIG_TEST_HOOK_LOG=str(world / "hook.log"),
               RIG_TEST_HOOK_RC=str(hook_rc))
    r = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
    state = tomllib.loads((world / "state.toml").read_text()) if (world / "state.toml").exists() else {}
    log = (world / "hook.log").read_text().splitlines() if (world / "hook.log").exists() else []
    return r, state, log


def test_new_tag_writes_state_and_notifies_once(world):
    r, state, log = run(world)
    assert r.returncode == 0, r.stderr
    assert state["latest_tag"] == "v0.10.0" and state["installed"] == "v0.2.0"
    assert state["notified_tag"] == "v0.10.0" and "checked" in state
    assert len(log) == 1 and log[0].startswith("4711 update-available ")
    assert "v0.10.0 on GitHub, installed v0.2.0: sudo rig-install" in log[0]
    r, state, log = run(world)
    assert r.returncode == 0 and len(log) == 1          # same tag: quiet
    assert state["notified_tag"] == "v0.10.0"


def test_installed_is_newest_stays_quiet(world):
    r, state, log = run(world, installed="0.10.0")
    assert r.returncode == 0 and log == []
    assert state["latest_tag"] == "v0.10.0" and "notified_tag" not in state


def test_failed_hook_is_retried_next_run(world):
    r, state, log = run(world, hook_rc=1)
    assert r.returncode == 0 and "notified_tag" not in state and len(log) == 1
    r, state, log = run(world)
    assert len(log) == 2 and state["notified_tag"] == "v0.10.0"


def test_unreachable_github_keeps_previous_tag(world):
    run(world)
    (world / "ls-remote.sh").write_text("#!/bin/sh\nexit 128\n")
    r, state, log = run(world)
    assert r.returncode == 0 and "not reachable" in r.stderr
    assert state["latest_tag"] == "v0.10.0" and len(log) == 1


def test_unreachable_github_on_first_run(world):
    (world / "ls-remote.sh").write_text("#!/bin/sh\nexit 128\n")
    r, state, log = run(world)
    assert r.returncode == 0 and "latest_tag" not in state and log == []
    assert state["installed"] == "v0.2.0"


def test_refuses_without_env_file(world):
    r = subprocess.run(["bash", str(SCRIPT)], env=dict(os.environ, RIG_VC_ENV=str(world / "nope")),
                       capture_output=True, text=True)
    assert r.returncode == 1 and "install.sh" in r.stderr
