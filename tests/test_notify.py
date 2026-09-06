import logging

from rig.notify import Notifier


def test_hook_receives_args_and_env(tmp_path):
    out = tmp_path / "out"
    hook = f'sh -c \'echo "$1|$2|$3|$RIG_EVENT|$RIG_RIG" >> {out}\' hook'
    n = Notifier(hook, logging.getLogger("t"))
    assert n.fire("unhealthy", "rig-a", "probe missing") is True
    assert out.read_text().strip() == "unhealthy|rig-a|probe missing|unhealthy|rig-a"


def test_debounce(tmp_path):
    out = tmp_path / "out"
    hook = f"sh -c 'echo x >> {out}' hook"
    n = Notifier(hook, logging.getLogger("t"), debounce_s=3600)
    assert n.fire("unhealthy", "rig-a", "1")
    assert not n.fire("unhealthy", "rig-a", "2")
    assert n.fire("unhealthy", "rig-b", "3")
    assert n.fire("failures", "rig-a", "4")
    assert out.read_text().count("x") == 3


def test_no_hook_is_noop():
    assert Notifier(None, logging.getLogger("t")).fire("e", "r", "t") is False


def test_failing_hook_is_logged_not_raised(caplog):
    n = Notifier("false", logging.getLogger("t"))
    with caplog.at_level(logging.WARNING):
        assert n.fire("e", "r", "t") is True
    assert "exit" in caplog.text


def test_unparsable_hook_is_logged_not_raised(caplog):
    n = Notifier("sh -c 'x", logging.getLogger("t"))
    with caplog.at_level(logging.WARNING):
        assert n.fire("e", "r", "t") is True
    assert "notify hook failed" in caplog.text


def test_failed_hook_does_not_burn_debounce(tmp_path):
    n = Notifier("false", logging.getLogger("t"), debounce_s=3600)
    assert n.fire("unhealthy", "rig-a", "1")
    assert n.fire("unhealthy", "rig-a", "2")


def test_explicit_key_overrides_default(tmp_path):
    out = tmp_path / "out"
    hook = f"sh -c 'echo x >> {out}' hook"
    n = Notifier(hook, logging.getLogger("t"), debounce_s=3600)
    assert n.fire("unhealthy", "rig-a", "1", key="boot")
    assert n.fire("unhealthy", "rig-a", "2", key="probe")
    assert not n.fire("unhealthy", "rig-a", "3", key="boot")
    assert out.read_text().count("x") == 2
