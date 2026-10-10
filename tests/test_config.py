import pathlib
import sys

import pytest

from rig import config
from rig.config import ConfigError, load_config, parse_config

TEXT = '''
spool = "/srv/rig/spool"
registry = "/srv/rig/registry/rigs.toml"
log = "/srv/rig/logs/rigd.log"
poll_s = 0.5
notify_hook = "sendmail -t leo"
'''


def test_parse_defaults():
    c = parse_config(TEXT)
    assert c.spool == pathlib.Path("/srv/rig/spool") and c.poll_s == 0.5
    assert c.health_retry_s == 180.0 and c.fail_streak == 3
    assert c.notify_hook == "sendmail -t leo"
    assert c.rig_run == [sys.executable, "-m", "rig.run"]


def test_parse_rig_run_override():
    c = parse_config(TEXT + '\nrig_run = ["/opt/rig/.venv/bin/rig-run"]\n')
    assert c.rig_run == ["/opt/rig/.venv/bin/rig-run"]


def test_missing_spool():
    with pytest.raises(ConfigError, match="spool"):
        parse_config('registry = "x"\nlog = "y"\n')


@pytest.mark.parametrize("key,value", [("spool", "spool"), ("registry", "registry/rigs.toml"),
                                       ("log", "logs/rigd.log"), ("spool", "~/x")])
def test_relative_path_is_rejected(key, value):
    text = TEXT.replace(next(l for l in TEXT.splitlines() if l.startswith(key + " ")),
                        f'{key} = "{value}"')
    with pytest.raises(ConfigError, match="absolute"):
        parse_config(text)


def test_non_string_path_is_a_config_error():
    with pytest.raises(ConfigError, match="absolute"):
        parse_config(TEXT.replace('spool = "/srv/rig/spool"', "spool = 5"))


def test_load_from_env(tmp_path, monkeypatch):
    p = tmp_path / "rigd.toml"
    p.write_text(TEXT)
    monkeypatch.setenv("RIG_CONFIG", str(p))
    assert load_config().poll_s == 0.5


def test_load_missing(tmp_path):
    with pytest.raises(ConfigError, match="rigd.toml"):
        load_config(tmp_path / "rigd.toml")


def test_rig_run_string_is_rejected():
    with pytest.raises(ConfigError, match="rig_run"):
        parse_config(TEXT + '\nrig_run = "/opt/rig/.venv/bin/rig-run"\n')


def test_rig_run_empty_list_is_rejected():
    with pytest.raises(ConfigError, match="rig_run"):
        parse_config(TEXT + "\nrig_run = []\n")


def test_rig_run_non_string_entry_is_rejected():
    with pytest.raises(ConfigError, match="rig_run"):
        parse_config(TEXT + "\nrig_run = [1, 2]\n")


def test_bad_toml():
    with pytest.raises(ConfigError, match="rigd.toml"):
        parse_config('spool = "unterminated\n')


def test_load_unreadable(tmp_path):
    with pytest.raises(ConfigError, match="rigd.toml"):
        load_config(tmp_path)


def test_trace_retention_default_and_override():
    assert parse_config(TEXT).trace_retention_days == 30.0
    assert parse_config(TEXT + "\ntrace_retention_days = 0\n").trace_retention_days == 0.0
    with pytest.raises(ConfigError, match="trace_retention_days"):
        parse_config(TEXT + "\ntrace_retention_days = -1\n")


def test_default_config_path():
    assert config.DEFAULT_CONFIG == "/etc/hil-energy-rig/rigd.toml"


def test_load_without_env_uses_the_default(tmp_path, monkeypatch):
    p = tmp_path / "rigd.toml"
    p.write_text(TEXT)
    monkeypatch.delenv("RIG_CONFIG", raising=False)
    monkeypatch.setattr(config, "DEFAULT_CONFIG", str(p))
    assert load_config().poll_s == 0.5


def test_missing_default_names_the_path(tmp_path, monkeypatch):
    monkeypatch.delenv("RIG_CONFIG", raising=False)
    monkeypatch.setattr(config, "DEFAULT_CONFIG", str(tmp_path / "nope.toml"))
    with pytest.raises(ConfigError, match="nope.toml"):
        load_config()
