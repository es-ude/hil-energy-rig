# UART-controlled measurement and generic signal rig — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The DUT starts and ends the measurement over UART (`!rig,start` / `!rig,end`, bounded by `max_duration_s` and `timeout_s`), and the rig becomes fully generic: no training model, eight equal signals named `signal 0`…`signal 7`, distribution `hil-energy-rig`.

**Architecture:** rig-run becomes a single-threaded state machine fed by two producer threads (UART reader, own PPK2 fetch thread) through one `pump()` helper; UART receive times are mapped to PPK2 sample indices by a lower-envelope offset estimator, cuts are pending until their samples arrived, the span streams to `.npy` files and is analysed in blocks per signal. The profile layer and all training code are removed; rigd gets a two-stage watchdog and non-blocking SIGTERM→SIGKILL.

**Tech Stack:** Python ≥ 3.13 via `uv` (numpy, pyserial, ppk2-api, tomli-w, pytest), C11 firmware (pico-sdk, host backend for tests), bash (installer, rig-remote), systemd, udev.

**Spec:** `docs/superpowers/specs/2026-10-09-uart-control-generic-rig-design.md` — executors read the spec section named in each task before starting.

## Global Constraints

- Python only through `uv`: `uv run pytest …`, `uv run python …`, `uv lock`; never `pip`, `python`, `venv`.
- Control words are exactly `!rig,start` and `!rig,end` (full cleaned line, case-sensitive); every library-emitted record starts with `\r\n`.
- Manifest `[measurement]`: `max_duration_s` mandatory number in (0, 14400]; `timeout_s` mandatory int in (0, 3600]; `start` optional `"uart"` (default) | `"boot"`; `repeats`, `seconds_per_repeat`, `profile`, `n_steps` and any other key are rejected with a message.
- Visible signal names are the strings `signal 0` … `signal 7` (with a space); `D0..D7` / `GPn` only where wiring is described. CSV column names never contain spaces.
- Constants (names and values are binding): `POLL_S = 0.02`, `MAX_POLL_GAP_S = 0.5`, `PRE_START_S = 2.0`, `CUT_WAIT_S = 1.0`, `TAIL_S = 0.3`, `STALL_S = 1.0`, `MAX_OVERRUN_S = 2.0`, `SYNC_WINDOW_S = 2.0`, `OPENOCD_MAX_S = 60`, `BOOT_OFF_S = 0.2`, `BOOT_BANNER_S = 5.0`, `TERM_GRACE_S = 5`, `START_GRACE_S = 60`, `POST_BASE_S = 120`, `POST_FACTOR = 0.25`, `SYNC_TOL_MS = 20`, `ANALYSIS_BLOCK = 10_000_000`, `MAX_EVENTS_IN_META = 100`, `MAX_WARNINGS_IN_META = 20`, `MAX_LINE_BYTES = 4096`, `MAX_EXACT_INTERVALS = 10_000_000`, `SAMPLE_RATE_HZ = 100_000`.
- Distribution name `hil-energy-rig`, version `0.5.0` (pyproject + `rig/__init__.py`); Python package `rig` and CLI names unchanged; paths `/opt/hil-energy-rig`, `/etc/hil-energy-rig`, `~/.config/hil-energy-rig/rig.env`.
- The GitHub URL `git@github.com:es-ude/odt-energy-rig.git` is NOT changed; no other remote URL is invented.
- Do not modify git history or the binary files under `logs/`.
- Comments and docstrings match the surrounding code's density and language; keep existing safety comments (PPK2 output rules) intact where code survives.
- Commit after each task with a message ending in `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`; never `git add -A` (the pre-existing `uv.lock` change is only committed by Task 12).
- Known pre-existing failure, not to be fixed here: `tests/test_version.py::test_describe_uses_git_describe_when_present` (local git config, "fatal: no tag message?").

## Review Focus

1. **UART flood during the span** (firmware prints continuously at full 115200 Bd): reader keeps up, every line lands in uart.csv, no control event is missed, memory stays bounded (lines streamed, events capped). Test owner: Task 2 (Review-Focus step).
2. **Binary garbage / invalid UTF-8 / NUL bytes on the UART** (DUT crash, baud mismatch): no exception, lines decoded with replacement, never a control event unless the cleaned line is exactly the control word. Test owner: Task 2 (Review-Focus step).
3. **Last line without newline when the reader stops** (firmware dies mid-print): the partial line is returned by `stop()` and logged, not dropped. Test owner: Task 2 (Review-Focus step).
4. **Very short span** (`max_duration_s = 0.001`, i.e. 100 samples, or `end` 1 ms after `start`): job succeeds, channels.csv valid with empty medians, duration exact. Test owner: Task 7 (Review-Focus step).
5. **Wall clock jumps during the job** (NTP step): limits and cuts use `time.monotonic()` only; wall time is used for display fields only. Test owner: Task 7 (Review-Focus step).

## Shared interface contract

Every task implements exactly these names; later tasks consume them. Do not rename.

```python
# rig/manifest.py (Task 1)
MAX_DURATION_S = 4 * 3600
MAX_TIMEOUT_S = 3600
START_MODES = ("uart", "boot")
@dataclass(frozen=True)
class Manifest:
    elf: str; git_sha: str; config_id: str; dut: str; rig_id: str | None
    max_duration_s: float; timeout_s: int; start: str = "uart"
def parse_manifest(text: str) -> Manifest; load_manifest(bundle) -> Manifest
def elf_path(bundle, manifest) -> Path; validate_bundle(bundle, registry) -> Manifest

# rig/signals.py (Task 5; existing helpers channel/edges/energy_uJ/high_intervals stay)
N_SIGNALS = 8
def signal_name(n: int) -> str            # "signal 3"

# rig/uart.py (Task 2)
CONTROL_START = "!rig,start"; CONTROL_END = "!rig,end"
def clean(line: str) -> str
def control_event(line: str) -> str | None          # "start" | "end" | None (exact match after clean)
@dataclass(frozen=True)
class FirmwareSpec:
    name: str; chip: str; sys_clk_khz: int; dwt_cyccnt: bool
    signals: frozenset[int]; fields: dict[str, str]; config: str | None = None
def parse_banner(lines: list[str]) -> FirmwareSpec  # last boot + following spec; signals= required
@dataclass(frozen=True)
class UartLine:
    text: str; t_mono: float; t_wall: float
class SerialUart:                                    # context manager
    def drain(self) -> None; def start(self) -> None
    def poll(self) -> list[UartLine]; def stop(self) -> list[UartLine]

# rig/ppk2.py + rig/backends.py (Task 3)
@dataclass(frozen=True)
class Block:                                         # in rig/backends.py
    current_uA: np.ndarray; bits: np.ndarray; t_read: float; n_total: int
class MeterError(RuntimeError)                       # in rig/backends.py
Ppk2Rig.start(); Ppk2Rig.poll() -> list[Block]; Ppk2Rig.stop(); Ppk2Rig.collect(seconds)

# rig/sync.py (Task 4)
class OffsetEstimator:
    def __init__(self, dt_s: float = 1e-5, window_s: float = 2.0)
    def add(self, t_read: float, n_total: int) -> None
    def ready(self, t_event: float) -> bool          # a read with t_read >= t_event exists
    def offset(self, t_event: float) -> float        # min(t_k - n_k*dt) over |t_k - t_event| <= window
    def spread(self, t_event: float) -> float        # max - min of o_k in the window (diagnostic)
    def sample_at(self, t_event: float, tx_s: float = 0.0) -> int
def tx_time_s(line: str, baud: int = 115200) -> float   # (len(line)+4 framing bytes \r\n\r\n) * 10 / baud

# rig/trace.py (Task 4)
class TraceWriter:
    def __init__(self, res_dir: Path)               # creates trace_current_uA.npy, trace_bits.npy
    n: int                                           # samples written
    def append(self, cur: np.ndarray, bits: np.ndarray) -> None
    def truncate(self, n: int) -> None
    def close(self) -> None                          # rewrites headers with final length; idempotent
def open_trace(res_dir: Path) -> tuple[np.ndarray, np.ndarray, list[str]]   # memmaps by file size + notes
TRACE_FILES = ("trace_current_uA.npy", "trace_bits.npy")

# rig/channels.py (Task 5)
SCHEMA = 2
ANALYSIS_BLOCK = 10_000_000; MAX_EXACT_INTERVALS = 10_000_000
COLUMNS = ["schema", "signal", "driven", "edges", "n_high", "t_high_us", "t_high_total_us",
           "e_high_uJ", "e_high_total_uJ", "i_high_uA", "duty_pct", "t_first_rise_us", "t_last_fall_us",
           "e_high_median_approx"]
def analyze_trace(cur, bits, driven: frozenset[int], block: int = ANALYSIS_BLOCK) -> list[dict]
def write_channels_csv(path, rows); def read_channels_csv(path) -> list[dict]

# rig/results.py (Task 7)
class UartCsv:                                       # streamed uart.csv: columns phase,t,line,event
    def __init__(self, path: Path); def write(self, phase: str, line: UartLine, event: str = "") -> None
    def flush(self) -> None; def close(self) -> None
def write_meta(path: Path, meta: dict) -> None       # atomic: temp + os.replace

# rig/flash.py (Task 7)
OpenocdFlasher.detect(budget_s: float, pump) -> str
OpenocdFlasher.program(elf, budget_s: float, pump) -> None
# pump: Callable[[], None], called every POLL_S while openocd runs; may raise (cancel/timeout)

# rig/run.py (Task 7)
class RunError(RuntimeError); class Canceled(RuntimeError)
def run_job(entry, job_dir, backend, log, cancel: threading.Event | None = None) -> None
# meta keys per spec §8.2; end_reason in {"end","max_duration","error","canceled","incomplete"}

# rig/fake.py (Task 6): FakeBackend with Block-streaming FakeMeter and UartLine-emitting FakeUart,
# modes per spec §10, env RIG_FAKE_MODE, RIG_FAKE_LAG_S (default 0.12), RIG_FAKE_OFF_LOG.
# rig/synth.py (Task 6): FRAMES=20, FRAME_MS=100, SYNC_GAP_MS=50, width_ms(n)=n+1,
#   build_selftest_span() -> (cur float32, bits uint8) incl. 50 ms gaps.

# rig/selftest.py (Task 9)
def check_selftest_job(rows: list[dict], meta: dict) -> list[str]
def check_selftest_runs(per_job_e_uJ: list[float], entry: RigEntry) -> list[str]
def selftest_manifest(entry) -> dict ; write_selftest_bundle(dest, elf, entry) -> Path
```

## Task order and dependencies

| Task | Title | Depends on |
|---|---|---|
| 1 | Manifest schema | — |
| 2 | UART protocol + continuous reader | — |
| 3 | PPK2 streaming fetch | — |
| 4 | Offset estimator + trace files | — |
| 5 | Generic streaming channel analysis | 4 |
| 6 | Fake backend + synth | 2, 3, 5 |
| 7 | rig-run state machine, flasher budgets, results writers | 1–6 |
| 8 | rigd watchdog, termination, retention | 7 |
| 9 | Remove profiles; generic check/analyze; selftest + registry | 5, 7 |
| 10 | Firmware: rig_marker API + selftest firmware | 2 |
| 11 | End-to-end through rigd with the fake | 7, 8, 9 |
| 12 | Rename, paths, installer migration, client | 8, 9 |
| 13 | Documentation, hand tools, name allowlist test | 10, 12 |

---

### Task 1: Manifest schema

**Files:**
- Modify: `rig/manifest.py` (replace the whole file)
- Test: `tests/test_manifest.py` (replace the whole file)
- Modify: `tests/test_spool.py`, `tests/test_ctl.py`, `tests/test_daemon.py`. Only the `[measurement]` block of each `MANIFEST` fixture changes. These fixtures fail to parse under the new schema, and `tests/test_rig_remote.py` imports `MANIFEST` from `tests/test_ctl.py`.
- Not modified: `rig/daemon.py`. `_claim` calls `self._spawn(rig_id, info.job_id, m.timeout_s, now)` and `Manifest.timeout_s: int` still exists, so the call site stays valid. Task 8 replaces the deadline with the two-stage watchdog (spec §5.4).
- Not modified, left to their own tasks: `rig/run.py` (Task 7), `rig/selftest.py`, `rig/profiles/`, `rig/capture.py` (Task 9), `rig/fake.py` (Task 6).

**Interfaces:**
- Consumes: `rig.registry.Registry` (unchanged).
- Produces, as in the shared contract:
  ```python
  MAX_DURATION_S = 4 * 3600
  MAX_TIMEOUT_S = 3600
  START_MODES = ("uart", "boot")
  @dataclass(frozen=True)
  class Manifest:
      elf: str; git_sha: str; config_id: str; dut: str; rig_id: str | None
      max_duration_s: float; timeout_s: int; start: str = "uart"
  def parse_manifest(text: str) -> Manifest
  def load_manifest(bundle) -> Manifest
  def elf_path(bundle, manifest) -> Path
  def validate_bundle(bundle, registry) -> Manifest
  ```
  The module keeps `ManifestError`, `MANIFEST_NAME`, `ELF_NAME_RE` and `RESERVED_NAMES`. It adds `MEASUREMENT_KEYS` and `REMOVED_KEYS`. It removes `PROFILE_NAMES`, `DEFAULT_PROFILE`, `MAX_REPEATS` and `MAX_SECONDS_PER_REPEAT`.

- [ ] **Step 1: Write the failing tests**

Replace `tests/test_manifest.py` with:

```python
import pytest

from rig import manifest as M
from rig.manifest import ManifestError, load_manifest, parse_manifest, validate_bundle
from rig.registry import parse_registry

REG = parse_registry('''
[rig-a]
dut = "rp2350"
probe_serial = "P"
ppk2_serial = "K"
wiring = 1
''')

GOOD = '''
[firmware]
elf       = "firmware.elf"
git_sha   = "abc123"
config_id = "my_benchmark"

[rig]
dut = "rp2350"

[measurement]
max_duration_s = 120
timeout_s      = 60
'''


def _set(key_prefix: str, line: str, text: str = GOOD) -> str:
    """GOOD with the line starting with key_prefix replaced by line."""
    return "\n".join(line if l.startswith(key_prefix) else l for l in text.splitlines())


def _add(line: str, text: str = GOOD) -> str:
    return text.replace("[measurement]", f"[measurement]\n{line}")


def test_parse_defaults():
    m = parse_manifest(GOOD)
    assert m == M.Manifest(elf="firmware.elf", git_sha="abc123", config_id="my_benchmark",
                           dut="rp2350", rig_id=None, max_duration_s=120.0, timeout_s=60,
                           start="uart")
    assert isinstance(m.max_duration_s, float) and isinstance(m.timeout_s, int)


def test_constants():
    assert M.MAX_DURATION_S == 14400 and M.MAX_TIMEOUT_S == 3600
    assert M.START_MODES == ("uart", "boot")
    for gone in ("PROFILE_NAMES", "DEFAULT_PROFILE", "MAX_REPEATS", "MAX_SECONDS_PER_REPEAT"):
        assert not hasattr(M, gone), gone


def test_rig_id_fractional_duration_and_boot_mode():
    text = GOOD.replace('dut = "rp2350"', 'dut = "rp2350"\nrig_id = "rig-a"')
    m = parse_manifest(_add('start = "boot"', _set("max_duration_s", "max_duration_s = 0.5", text)))
    assert m.rig_id == "rig-a" and m.max_duration_s == 0.5 and m.start == "boot"


def test_start_uart_explicit():
    assert parse_manifest(_add('start = "uart"')).start == "uart"


@pytest.mark.parametrize("bad", ['"UART"', '"stop"', '""', "1", "true"])
def test_start_mode_rejected(bad):
    with pytest.raises(ManifestError, match=r"start must be one of uart, boot"):
        parse_manifest(_add(f"start = {bad}"))


@pytest.mark.parametrize("line", ["elf ", "git_sha", "config_id", "dut", "max_duration_s", "timeout_s"])
def test_missing_mandatory(line):
    text = "\n".join(l for l in GOOD.splitlines() if not l.startswith(line))
    with pytest.raises(ManifestError, match=f"missing {line.strip()}"):
        parse_manifest(text)


@pytest.mark.parametrize("table", ["firmware", "rig", "measurement"])
def test_missing_table(table):
    text = GOOD.replace(f"[{table}]", "[other]")
    with pytest.raises(ManifestError, match=rf"missing \[{table}\] table"):
        parse_manifest(text)


def test_toml_syntax_error():
    with pytest.raises(ManifestError, match="manifest.toml"):
        parse_manifest(GOOD + "\nthis is = = not toml\n")


@pytest.mark.parametrize("value", ["0", "-1", "0.0", "14400.5", "14401", "nan", "inf",
                                   '"120"', "true"])
def test_max_duration_bounds_and_type(value):
    with pytest.raises(ManifestError, match=r"max_duration_s must be a number in \(0, 14400\]"):
        parse_manifest(_set("max_duration_s", f"max_duration_s = {value}"))


@pytest.mark.parametrize("value,expected", [("14400", 14400.0), ("1e-3", 0.001), ("30", 30.0)])
def test_max_duration_accepted(value, expected):
    assert parse_manifest(_set("max_duration_s", f"max_duration_s = {value}")).max_duration_s == expected


@pytest.mark.parametrize("value", ["0", "-1", "60.0", '"60"', "true"])
def test_timeout_must_be_positive_int(value):
    with pytest.raises(ManifestError, match="timeout_s must be a positive integer"):
        parse_manifest(_set("timeout_s", f"timeout_s = {value}"))


def test_timeout_upper_bound():
    assert parse_manifest(_set("timeout_s", "timeout_s = 3600")).timeout_s == 3600
    with pytest.raises(ManifestError, match="timeout_s > 3600"):
        parse_manifest(_set("timeout_s", "timeout_s = 3601"))


@pytest.mark.parametrize("line,key,hint", [
    ("repeats = 10", "repeats", "one span per job; set max_duration_s"),
    ("seconds_per_repeat = 3.0", "seconds_per_repeat", "one span per job; set max_duration_s"),
    ('profile = "none"', "profile", "analysis profiles were removed; the rig is generic"),
    ("n_steps = 100", "n_steps", "analysis profiles were removed; the rig is generic"),
])
def test_old_keys_rejected_with_hint(line, key, hint):
    with pytest.raises(ManifestError) as e:
        parse_manifest(_add(line))
    assert key in str(e.value) and hint in str(e.value)


def test_old_manifest_names_the_replacement_not_the_missing_key():
    old = '''
[firmware]
elf = "firmware.elf"
git_sha = "abc"
config_id = "c"
[rig]
dut = "rp2350"
[measurement]
n_steps = 100
repeats = 10
timeout_s = 600
'''
    with pytest.raises(ManifestError, match="no longer supported"):
        parse_manifest(old)


@pytest.mark.parametrize("line,key", [("max_duration = 10", "max_duration"),
                                      ("timeout = 60", "timeout"),
                                      ("start_mode = \"boot\"", "start_mode")])
def test_unknown_measurement_key_rejected(line, key):
    with pytest.raises(ManifestError, match=rf"unknown key\(s\) {key};"):
        parse_manifest(_add(line))


def test_unknown_keys_listed_sorted():
    with pytest.raises(ManifestError, match=r"unknown key\(s\) a_typo, z_typo; allowed: "
                                            r"max_duration_s, timeout_s, start"):
        parse_manifest(_add("z_typo = 1\na_typo = 2"))


def test_validate_bundle_ok(tmp_path):
    (tmp_path / "manifest.toml").write_text(GOOD)
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    m = validate_bundle(tmp_path, REG)
    assert m.config_id == "my_benchmark" and m.max_duration_s == 120.0


def test_validate_bundle_rejects_old_manifest(tmp_path):
    (tmp_path / "manifest.toml").write_text(_add("repeats = 10"))
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    with pytest.raises(ManifestError, match="set max_duration_s"):
        validate_bundle(tmp_path, REG)


def test_validate_bundle_missing_elf(tmp_path):
    (tmp_path / "manifest.toml").write_text(GOOD)
    with pytest.raises(ManifestError, match="firmware.elf"):
        validate_bundle(tmp_path, REG)


def test_validate_bundle_unknown_dut(tmp_path):
    (tmp_path / "manifest.toml").write_text(GOOD.replace("rp2350", "nrf52"))
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    with pytest.raises(ManifestError, match="nrf52"):
        validate_bundle(tmp_path, REG)


def test_validate_bundle_unknown_rig_id(tmp_path):
    text = GOOD.replace('dut = "rp2350"', 'dut = "rp2350"\nrig_id = "rig-z"')
    (tmp_path / "manifest.toml").write_text(text)
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    with pytest.raises(ManifestError, match="rig-z"):
        validate_bundle(tmp_path, REG)


def test_validate_bundle_rig_dut_mismatch(tmp_path):
    text = GOOD.replace('dut = "rp2350"', 'dut = "rp2040"\nrig_id = "rig-a"')
    (tmp_path / "manifest.toml").write_text(text)
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    with pytest.raises(ManifestError, match="rp2040"):
        validate_bundle(tmp_path, REG)


@pytest.mark.parametrize("bad", ["../x.elf", "sub/fw.elf", "a b.elf", "fw;shutdown.elf", "{x}.elf"])
def test_elf_must_be_plain_filename(bad):
    with pytest.raises(ManifestError, match="filename"):
        parse_manifest(GOOD.replace("firmware.elf", bad))


def test_bundle_rejects_symlinks(tmp_path):
    (tmp_path / "manifest.toml").write_text(GOOD)
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    (tmp_path / "results").symlink_to(tmp_path.parent)
    with pytest.raises(ManifestError, match="symlink"):
        validate_bundle(tmp_path, REG)


@pytest.mark.parametrize("name", ["results", "job.toml", "cancel.request"])
def test_bundle_rejects_reserved_names(tmp_path, name):
    (tmp_path / "manifest.toml").write_text(GOOD)
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    (tmp_path / name).mkdir() if name == "results" else (tmp_path / name).write_text("x")
    with pytest.raises(ManifestError, match=name):
        validate_bundle(tmp_path, REG)


def test_load_manifest_missing(tmp_path):
    with pytest.raises(ManifestError, match="manifest.toml"):
        load_manifest(tmp_path)


def test_load_manifest_reads_bundle(tmp_path):
    (tmp_path / "manifest.toml").write_text(_add('start = "boot"'))
    assert load_manifest(tmp_path).start == "boot"
```

- [ ] **Step 2: Run the tests and confirm they fail**

Run: `uv run pytest tests/test_manifest.py -q`

Expected: `52 failed, 11 passed`. A scratch-copy run against the current module confirmed this.
- `test_constants` fails with `AssertionError`: the old `MAX_TIMEOUT_S` is 14400 and `MAX_DURATION_S` does not exist.
- Every test that parses the new `GOOD` (defaults, bounds, start mode, `validate_bundle_*`, `bundle_rejects_*`, `load_manifest_reads_bundle`) fails with `ManifestError: [measurement] missing repeats`. In tests that expect a different message, this shows up as an `AssertionError` on the `match=`.
- The old-key and unknown-key tests fail with `Failed: DID NOT RAISE`, or on a message mismatch, because the old parser accepts or ignores those keys.
- The 11 passing tests do not depend on `[measurement]`: the elf filename rules, the missing-table cases, TOML syntax and `load_manifest_missing`.

- [ ] **Step 3: Implement the new schema**

Replace `rig/manifest.py` with:

```python
"""Submitter-authored manifest.toml and bundle validation (spec §3)."""
from __future__ import annotations

import dataclasses
import pathlib
import re
import tomllib

from .registry import Registry

MANIFEST_NAME = "manifest.toml"
ELF_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")     # plain filename: it is interpolated into openocd's Tcl
RESERVED_NAMES = ("results", "job.toml", "error.txt", "cancel.request", "rigd-stdout.log")
MAX_DURATION_S = 4 * 3600       # upper bound of one span, counted from the measurement start
MAX_TIMEOUT_S = 3600            # rig-run start -> measurement start (power, flash, boot, wait)
START_MODES = ("uart", "boot")
MEASUREMENT_KEYS = ("max_duration_s", "timeout_s", "start")
# Keys of the repeat/profile format (<= 0.4): rejected with the replacement
# named, so an old bundle fails with a hint instead of a bare "unknown key".
REMOVED_KEYS = {
    "repeats": "one span per job; set max_duration_s",
    "seconds_per_repeat": "one span per job; set max_duration_s",
    "profile": "analysis profiles were removed; the rig is generic",
    "n_steps": "analysis profiles were removed; the rig is generic",
}


class ManifestError(ValueError):
    pass


@dataclasses.dataclass(frozen=True)
class Manifest:
    elf: str
    git_sha: str
    config_id: str
    dut: str
    rig_id: str | None
    max_duration_s: float
    timeout_s: int
    start: str = "uart"


def _need(table: dict, section: str, key: str):
    if key not in table:
        raise ManifestError(f"[{section}] missing {key}")
    return table[key]


def _positive_int(table: dict, section: str, key: str) -> int:
    v = _need(table, section, key)
    if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
        raise ManifestError(f"[{section}] {key} must be a positive integer")
    return v


def _check_measurement_keys(ms: dict) -> None:
    """Old keys first (they carry a hint), then anything else unknown: a typo
    must not silently become a default."""
    for key in ms:
        if key in REMOVED_KEYS:
            raise ManifestError(f"[measurement] {key} is no longer supported: {REMOVED_KEYS[key]}")
    unknown = sorted(k for k in ms if k not in MEASUREMENT_KEYS)
    if unknown:
        raise ManifestError(f"[measurement] unknown key(s) {', '.join(unknown)}; "
                            f"allowed: {', '.join(MEASUREMENT_KEYS)}")


def parse_manifest(text: str) -> Manifest:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ManifestError(f"manifest.toml: {e}") from None
    fw = data.get("firmware")
    rig = data.get("rig")
    ms = data.get("measurement")
    for name, t in (("firmware", fw), ("rig", rig), ("measurement", ms)):
        if not isinstance(t, dict):
            raise ManifestError(f"missing [{name}] table")
    _check_measurement_keys(ms)
    elf = str(_need(fw, "firmware", "elf"))
    if not ELF_NAME_RE.match(elf):
        raise ManifestError(f"[firmware] elf must be a plain filename (letters, digits, . _ -): {elf!r}")
    max_d = _need(ms, "measurement", "max_duration_s")
    # bool is an int subclass; nan and inf fail the range test
    if not isinstance(max_d, (int, float)) or isinstance(max_d, bool) or not 0 < max_d <= MAX_DURATION_S:
        raise ManifestError(f"[measurement] max_duration_s must be a number in (0, {MAX_DURATION_S}]")
    timeout_s = _positive_int(ms, "measurement", "timeout_s")
    if timeout_s > MAX_TIMEOUT_S:
        raise ManifestError(f"[measurement] timeout_s > {MAX_TIMEOUT_S}")
    start = ms.get("start", "uart")
    if start not in START_MODES:
        raise ManifestError(f"[measurement] start must be one of {', '.join(START_MODES)}: {start!r}")
    return Manifest(
        elf=elf,
        git_sha=str(_need(fw, "firmware", "git_sha")),
        config_id=str(_need(fw, "firmware", "config_id")),
        dut=str(_need(rig, "rig", "dut")),
        rig_id=(str(rig["rig_id"]) if "rig_id" in rig else None),
        max_duration_s=float(max_d),
        timeout_s=timeout_s,
        start=start,
    )


def load_manifest(bundle: pathlib.Path) -> Manifest:
    path = bundle / MANIFEST_NAME
    try:
        return parse_manifest(path.read_text())
    except FileNotFoundError:
        raise ManifestError(f"{MANIFEST_NAME} not found in {bundle}") from None


def elf_path(bundle: pathlib.Path, manifest: Manifest) -> pathlib.Path:
    """Resolved .elf path; refuses paths that escape the bundle."""
    root = bundle.resolve()
    p = (root / manifest.elf).resolve()
    if root not in p.parents:
        raise ManifestError(f"elf must lie inside the bundle: {manifest.elf!r}")
    return p


def validate_bundle(bundle: pathlib.Path, registry: Registry) -> Manifest:
    m = load_manifest(bundle)
    for p in bundle.rglob("*"):
        if p.is_symlink():
            raise ManifestError(f"symlinks are not allowed in a bundle: {p.relative_to(bundle)}")
    for name in RESERVED_NAMES:
        if (bundle / name).exists() or (bundle / name).is_symlink():
            raise ManifestError(f"bundle must not contain {name} (written by the system)")
    p = elf_path(bundle, m)
    if not p.is_file():
        raise ManifestError(f"elf not found in bundle: {m.elf}")
    if m.dut not in registry.duts():
        raise ManifestError(
            f"dut {m.dut!r} unknown; registry knows {sorted(registry.duts())}")
    if m.rig_id is not None:
        entry = registry.get(m.rig_id) if m.rig_id in registry.rigs else None
        if entry is None:
            raise ManifestError(f"rig_id {m.rig_id!r} not in registry")
        if entry.dut != m.dut:
            raise ManifestError(
                f"rig {m.rig_id} is a {entry.dut}, manifest asks for {m.dut}")
    return m
```

- [ ] **Step 4: Run the manifest tests and confirm they pass**

Run: `uv run pytest tests/test_manifest.py -q`

Expected: `63 passed`.

- [ ] **Step 5: Move the shared fixtures to the new schema**

These fixtures only need a valid manifest. Their tests (spool, rigctl submit/status/cancel, rig-remote, rigd queueing) are unrelated to the repeat model, so they should stay green.

`tests/test_spool.py`, inside `MANIFEST`, replace

```
[measurement]
n_steps = 10
repeats = 2
timeout_s = 60
```

with

```
[measurement]
max_duration_s = 10
timeout_s = 60
```

`tests/test_ctl.py`, inside `MANIFEST`, replace

```
[measurement]
n_steps = 10
repeats = 1
timeout_s = 60
```

with

```
[measurement]
max_duration_s = 10
timeout_s = 60
```

`tests/test_rig_remote.py` imports this constant (`from tests.test_ctl import MANIFEST, REG`) and needs no edit.

`tests/test_daemon.py`, inside `MANIFEST` (keep the `{timeout}` format field), replace

```
[measurement]
n_steps = 10
repeats = 2
timeout_s = {timeout}
seconds_per_repeat = 0.3
```

with

```
[measurement]
max_duration_s = 1
timeout_s = {timeout}
```

- [ ] **Step 6: Confirm the suite still imports and the unaffected files pass**

Run: `uv run pytest --co -q | tail -1`

Expected: `428 tests collected` with no collection errors. Every module still imports. `rig/run.py`, `rig/selftest.py`, `rig/capture.py` and `rig/profiles/` only read the removed fields at call time. `rig/selftest.py` imports `MAX_TIMEOUT_S`, which still exists.

Run:

```
uv run pytest -q tests/test_manifest.py tests/test_spool.py tests/test_registry.py tests/test_config.py tests/test_rig_remote.py tests/test_channels.py tests/test_uart.py tests/test_devices.py tests/test_flash.py tests/test_hw.py tests/test_notify.py tests/test_ppk2.py tests/test_results.py tests/test_fake.py tests/test_analysis.py tests/test_check.py tests/test_train_records.py tests/test_rig_marker_host.py tests/test_version_check.py
```

Expected: all pass. `tests/test_rig_remote.py` takes about a minute.

Run the full suite once with `uv run pytest -q`. Expected: `38 failed, 389 passed, 1 skipped`, a scratch-copy run confirmed this. These failures are expected after this task and must not be fixed here. Every one fails because `rig/run.py`, `rig/selftest.py`, `rig/capture.py` or `rig/profiles` still reads `repeats`, `seconds_per_repeat`, `n_steps` or `profile`, or builds a manifest with those keys.

| File | Failing tests | Fixed by |
|---|---|---|
| `tests/test_run.py` | 23 of 27: `test_run_job_writes_results`, `test_run_job_turns_output_off_on_success`, `test_run_job_failure_paths[*]` (5), `test_manifest_pinned_to_other_rig`, `test_main_cli`, `test_main_cli_env_and_failure`, `test_main_corrupt_job_toml_still_runs`, `test_meta_records_config_batch_and_cycles`, `test_meta_without_acc_when_the_firmware_sends_none`, `test_batch_zero_is_rejected`, `test_no_dwt_leaves_cycles_empty`, `test_slow_window_survives_the_d0_guard`, `test_d0_guard_names_the_repeat_length`, `test_uart_csv_keeps_every_line_with_a_timestamp`, `test_run_writes_channels_csv_and_profile_meta`, `test_profile_none_writes_no_energy_csv`, `test_rig_analyze_reproduces_energy_csv`, `test_fake_signature_passes_the_selftest_channel_check`, `test_rig_analyze_unknown_profile_and_broken_trace` | Task 7 |
| `tests/test_e2e_fake.py` | `test_full_chain_done`, `test_full_chain_batch_eight`, `test_full_chain_timeout_and_notify` | Task 11 |
| `tests/test_daemon.py` | `test_claim_run_done`, `test_watchdog_kills_and_turns_off`: the rig-run child exits 1 on `manifest.seconds_per_repeat`, so the second one reports `rig-run exit 1` instead of `timeout` | Tasks 7 and 8 |
| `tests/test_ctl.py` | `test_selftest_passes`, `test_selftest_reports_failed_job`, `test_selftest_default_elf_is_per_dut`, `test_selftest_fails_on_a_swapped_wire`: `write_selftest_bundle` still writes `repeats`/`n_steps` | Task 9 |
| `tests/test_selftest.py` | `test_write_bundle`, `test_bundle_timeout_survives_many_repeats` | Task 9 |
| `tests/test_capture.py` | `test_load_capture_yields_repeats_lazily`, `test_load_capture_refuses_missing_traces` | Task 9 deletes the file |
| `tests/test_profiles.py` | `test_manifest_names_match_profiles` (ImportError on `PROFILE_NAMES` inside the test body, at run time, not at collection) | Task 9 deletes the file |
| `tests/test_version.py` | `test_describe_uses_git_describe_when_present` | pre-existing failure, see Global Constraints |

All other tests in these files pass. If the full run shows a failure outside this list, stop and investigate before committing.

- [ ] **Step 7: Commit**

```bash
git add rig/manifest.py tests/test_manifest.py tests/test_spool.py tests/test_ctl.py tests/test_daemon.py
git commit -m "manifest: one span per job (max_duration_s, timeout_s, start); reject old keys

[measurement] now takes max_duration_s (0, 14400], timeout_s int (0, 3600]
and start = uart|boot. repeats/seconds_per_repeat/profile/n_steps are
rejected with the replacement named, any other unknown key is rejected.
PROFILE_NAMES, DEFAULT_PROFILE, MAX_REPEATS, MAX_SECONDS_PER_REPEAT removed.
run.py, selftest.py, capture.py and profiles still read the removed
fields; their tests fail until Tasks 7/9/11.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

Do not stage `uv.lock`; Task 12 commits it.

**Notes for reviewer:**
- **Watchdog until Task 8:** `rig/daemon.py` is unchanged on purpose. Its single deadline `spawn + timeout_s` now covers only the pre-start phase, so a real job running between this commit and Task 8 would be killed during measurement. In practice no job can run in that window, because rig-run cannot run new manifests until Task 7. Task 8 must replace the deadline (spec §5.4).
- **Lower `MAX_TIMEOUT_S`:** it drops from 14400 to 3600, as the contract requires. Until Task 9 this silently tightens the clamp in `rig/selftest.py::selftest_timeout_s` (`min(MAX_TIMEOUT_S, …)`). Nothing hits it, because the selftest bundle is rejected anyway.
- **Order of checks:** old keys are checked before the "missing max_duration_s" check, so a 0.4 manifest gets the hint and not "missing max_duration_s". When a manifest has several old keys, only the first one in file order is reported.
- **Scope of the unknown-key rejection:** it applies only to `[measurement]`, as the spec says. Unknown keys in `[firmware]` and `[rig]` are still tolerated, as before.
- **Type checks:** `max_duration_s` takes int or float but not bool, and NaN and inf are rejected. `timeout_s` must be a TOML integer, so `60.0` is rejected. That matches "int in (0, 3600]" in Global Constraints, but submitters may find it strict.
- **Fixture coupling:** `tests/test_rig_remote.py` depends on `tests.test_ctl.MANIFEST`. When Task 9 rewrites `test_ctl.py`, it must keep that constant, or update the import.
- **Daemon fixture value:** `max_duration_s = 1` was chosen so Task 8's two-stage watchdog tests have a short measuring stage. Task 8 may change it.
- **Full-suite time:** the full run takes about 145 s after this task instead of about 72 s, because the daemon and e2e tests wait out their timeouts on the failing child. Tasks 7 and 11 bring it back down.

---

### Task 2: UART protocol + continuous reader

Spec: §4.1 (records, control-event rule), §4.3 (detection only; the state table is Task 7), §6 "Fixes (b)" (reader timing), §7.2 (UartLine / UartSource).

**Files:**
- Modify: `rig/uart.py` (complete new content below)
- Test: `tests/test_uart.py` (complete rewrite below; all old channel-name tests are deleted)

**Interfaces:**
- Consumes: nothing new (pyserial `serial.Serial` with `timeout`, `exclusive`, `in_waiting`, `read`, `reset_input_buffer`, `close`).
- Produces (exact contract names):
  ```python
  CONTROL_START = "!rig,start"; CONTROL_END = "!rig,end"
  MAX_LINE_BYTES = 4096; CUT_MARKER = " [cut]"; CUT_PREFIX = "[cut] "
  def clean(line: str) -> str
  def control_event(line: str) -> str | None          # "start" | "end" | None
  @dataclass(frozen=True)
  class FirmwareSpec:
      name: str; chip: str; sys_clk_khz: int; dwt_cyccnt: bool
      signals: frozenset[int]; fields: dict[str, str]; config: str | None = None
  def parse_banner(lines: list[str]) -> FirmwareSpec
  @dataclass(frozen=True)
  class UartLine:
      text: str; t_mono: float; t_wall: float
  class SerialUart:                                    # context manager
      def drain(self) -> None; def start(self) -> None
      def poll(self) -> list[UartLine]; def stop(self) -> list[UartLine]
  ```
  These stay as they are: `SpecError`, `DEFAULT_BAUD`, `parse_tolerant`, `_kv` (Task 9 removes its last user, `rig/profiles/train_steps/records.py`), and the module-level `drain(ser, seconds=0.3)`.
  These are removed: `NAME_RE`, `_RESERVED` (rebuilt with new contents), `parse_channels`, `FirmwareSpec.channels`, `FirmwareSpec.channel_of`, `SerialUart.read_for`, `SerialUart.stamps`, `SerialUart._pump`.
  Semantics that Task 7 relies on:
  - `poll()` raises `RuntimeError("UART reader failed: <err>")` as soon as the reader thread has died, and keeps raising on every later call.
  - `stop()` never raises because of a reader failure. It joins the thread and returns every line not yet polled, including lines read before the failure. An unterminated last line is also returned, with the stamp of the read that delivered its last bytes.
  - `drain()` raises `RuntimeError` while the reader runs.
  - `start()` raises `RuntimeError` while a reader is running, or if the port is not open.
  - Line length is bounded (Review Focus 1/2: a DUT that never sends `\n` must not grow memory). When no newline comes within `MAX_LINE_BYTES` bytes, the first `MAX_LINE_BYTES` bytes are emitted as a `UartLine` whose text ends with `CUT_MARKER` (`" [cut]"`), and reading continues. The rest of that line (every piece up to its newline) starts with `CUT_PREFIX` (`"[cut] "`). Neither can equal a control word after `clean()`, so a cut line never produces an event, while a control word on the next full line still does. Between reads the internal buffer holds at most `MAX_LINE_BYTES` bytes, and at most `MAX_LINE_BYTES` + one read while a read is processed. `stop()` applies the same cap to the unterminated tail it flushes. A line of exactly `MAX_LINE_BYTES` bytes before its `\n` (a trailing `\r` counts) is not cut.

- [ ] **Step 1: Write the failing tests (replace `tests/test_uart.py` entirely)**

```python
import collections
import threading
import time

import pytest

import rig.uart
from rig.uart import (CONTROL_END, CONTROL_START, CUT_MARKER, CUT_PREFIX, MAX_LINE_BYTES,
                      SerialUart, SpecError, UartLine, clean, control_event, parse_banner,
                      parse_tolerant)

B = "boot,fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes"


# -- records ----------------------------------------------------------------

def test_clean_strips_control_chars():
    assert clean("\x00boot,x") == "boot,x"


def test_parse_tolerant():
    parsed, rest = parse_tolerant(["out,1,10,50038", "garbage", "", "\x00boot,a"])
    assert [p["key"] for p in parsed] == ["out", "boot"]
    assert rest == ["garbage"]


@pytest.mark.parametrize("line,event", [
    ("!rig,start", "start"),
    ("!rig,end", "end"),
    ("\x00!rig,start\r", "start"),          # power-on garbage byte, CR left by the reader
    ("  !rig,end  ", "end"),
    ("x!rig,start", None),
    ("!rig,start,1", None),
    ("!rig,started", None),
    ("!RIG,START", None),
    ("!rig,end!rig,start", None),
    ("printf: !rig,end", None),
    ("!rig", None),
    ("", None),
])
def test_control_event_is_exact_match_after_clean(line, event):
    assert control_event(line) == event


def test_control_words():
    assert (CONTROL_START, CONTROL_END) == ("!rig,start", "!rig,end")


def test_parse_banner_ok():
    spec = parse_banner(["stale,1", B, "spec,config=c1,signals=0|1|4,foo=1", "out,0"])
    assert spec.name == "fw" and spec.chip == "rp2350"
    assert spec.sys_clk_khz == 150000 and spec.dwt_cyccnt
    assert spec.signals == frozenset({0, 1, 4})
    assert spec.config == "c1"
    assert spec.fields == {"foo": "1"}


def test_parse_banner_signals_none_is_pure_power_capture():
    spec = parse_banner([B, "spec,config=c,signals=none"])
    assert spec.signals == frozenset()


def test_parse_banner_uses_last_boot():
    old = B.replace("rp2350", "rp2040")
    spec = parse_banner([old, "spec,signals=0", B, "spec,signals=7"])
    assert spec.chip == "rp2350" and spec.signals == frozenset({7})


def test_parse_banner_missing_spec():
    with pytest.raises(SpecError, match="spec"):
        parse_banner([B, "out,0,10,1,1"])


def test_parse_banner_missing_boot():
    with pytest.raises(SpecError, match="boot"):
        parse_banner(["spec,signals=0"])


@pytest.mark.parametrize("spec", ["spec,chan=D0:window|D6:dataload",
                                  "spec,markers=D0:window|D1:forward",
                                  "spec,config=c,chan=D3:only"])
def test_old_chan_or_markers_spec_is_refused(spec):
    with pytest.raises(SpecError, match="older rig_marker; rebuild"):
        parse_banner([B, spec])


def test_chan_next_to_signals_is_not_a_field():
    s = parse_banner([B, "spec,signals=3,chan=D3:x"])
    assert s.signals == frozenset({3}) and s.fields == {}


@pytest.mark.parametrize("spec", ["spec,config=c", "spec,signals=", "spec,config=c,signals="])
def test_missing_signals_is_a_spec_error(spec):
    with pytest.raises(SpecError, match="no signals="):
        parse_banner([B, spec])


@pytest.mark.parametrize("signals", ["8", "0|8", "0|0", "-1", "a", "D0", "0|", "|1",
                                     "NONE", "none|1", " 1"])
def test_bad_signals_are_spec_errors(signals):
    with pytest.raises(SpecError):
        parse_banner([B, f"spec,signals={signals}"])


def test_err_record_instead_of_spec():
    with pytest.raises(SpecError, match="invalid config.*pin_d0"):
        parse_banner([B, "err,signals,pin_d0"])


def test_control_lines_in_the_banner_are_ignored_by_the_parser():
    spec = parse_banner([B, "spec,signals=0", "!rig,start"])
    assert spec.signals == frozenset({0})


def test_parse_banner_malformed_boot():
    with pytest.raises(SpecError, match="malformed banner"):
        parse_banner(["boot,fw,chip=rp2350,sys_clk_khz=fast", "spec,signals=0"])


# -- serial reader ----------------------------------------------------------

class FakeClock:
    """Stands in for the `time` module inside rig.uart: the fake port sets
    `now` to the scripted arrival time of the bytes it returns."""

    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now + 1000.0


class FakeSerial:
    """pyserial stand-in: a script of (arrival time, bytes). read(n) returns at
    most n bytes of the next chunk; idle reads block 1 ms like timeout=0.01."""

    def __init__(self, clock, port, baud, **kw):
        self.clock, self.port, self.baud, self.kw = clock, port, baud, kw
        self.script = collections.deque()
        self.lock = threading.Lock()
        self.reads = []
        self.fail = None
        self.closed = False

    def feed(self, t, data):
        with self.lock:
            self.script.append((t, data))

    @property
    def in_waiting(self):
        with self.lock:
            return len(self.script[0][1]) if self.script else 0

    def read(self, n):
        with self.lock:
            self.reads.append(n)
            if self.script:
                t, data = self.script.popleft()
                if len(data) > n:
                    self.script.appendleft((t, data[n:]))
                self.clock.now = t
                return data[:n]
            if self.fail is not None:
                raise self.fail
        time.sleep(0.001)
        return b""

    def reset_input_buffer(self):
        pass

    def close(self):
        self.closed = True


@pytest.fixture
def port(monkeypatch):
    clock = FakeClock()
    made = []

    def factory(port, baud, **kw):
        s = FakeSerial(clock, port, baud, **kw)
        made.append(s)
        return s

    monkeypatch.setattr("rig.uart.serial.Serial", factory)
    monkeypatch.setattr(rig.uart, "time", clock)       # only rig.uart's clock is faked
    return made


def collect(u, n, timeout=2.0):
    out, t_end = [], time.monotonic() + timeout
    while len(out) < n and time.monotonic() < t_end:
        out += u.poll()
        time.sleep(0.001)
    return out


def test_serial_uart_opens_port_exclusively_with_short_timeout(port):
    """2026-09-06 on the hardware: a second reader on the probe UART made the
    running job die with 'device reports readiness to read but returned no
    data (multiple access on port?)'. TIOCEXCL keeps hand tools out."""
    with SerialUart("/dev/x", 115200):
        pass
    assert port[0].port == "/dev/x" and port[0].baud == 115200
    assert port[0].kw.get("exclusive") is True
    assert port[0].kw.get("timeout") == 0.01
    assert port[0].closed


def test_lines_are_stamped_when_their_newline_arrives(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"a\n")
        port[0].feed(102.5, b"b\n")
        u.start()
        lines = collect(u, 2)
        u.stop()
    assert lines == [UartLine("a", 101.0, 1101.0), UartLine("b", 102.5, 1102.5)]


def test_chunk_with_several_lines_shares_its_read_stamp(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"\r\nboot,x\r\n\r\nspec,signals=0\r\n\x00\r\n\r\n!rig,start\r\n")
        u.start()
        lines = collect(u, 3)
        u.stop()
    # the records' leading \r\n and a lone garbage byte give no lines
    assert [(l.text, l.t_mono) for l in lines] == [
        ("boot,x", 101.0), ("spec,signals=0", 101.0), ("!rig,start", 101.0)]
    assert control_event(lines[2].text) == "start"


def test_reads_take_what_is_waiting_never_a_fixed_4096(port):
    chunk = b"line one\nline two\n"
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, chunk)
        u.start()
        collect(u, 2)
        u.stop()
    assert len(chunk) in port[0].reads
    assert set(port[0].reads) <= {1, len(chunk)}


def test_partial_line_is_stamped_by_the_read_that_completes_it(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"hel")
        port[0].feed(101.2, b"lo\nwor")
        port[0].feed(101.4, b"ld\n")
        u.start()
        lines = collect(u, 2)
        u.stop()
    assert [(l.text, l.t_mono) for l in lines] == [("hello", 101.2), ("world", 101.4)]


def test_stop_returns_unpolled_lines_and_the_unterminated_tail(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"done\n")
        port[0].feed(101.3, b"no newline")
        u.start()
        t_end = time.monotonic() + 2.0
        while port[0].script and time.monotonic() < t_end:
            time.sleep(0.001)
        lines = u.stop()
        assert u.stop() == []                    # second stop: nothing left, no thread
    assert [(l.text, l.t_mono) for l in lines] == [("done", 101.0), ("no newline", 101.3)]


def test_lookalike_lines_are_not_events(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"x!rig,start\n!rig,start,1\n!RIG,START\n!rig,started\n"
                            b"value=3 !rig,end\n\x00!rig,end\r\n")
        u.start()
        lines = collect(u, 6)
        u.stop()
    assert [control_event(l.text) for l in lines] == [None, None, None, None, None, "end"]


def test_reader_error_surfaces_on_poll_and_stop_keeps_the_lines(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"last words\n")
        port[0].fail = OSError("unplugged")
        u.start()
        u._thread.join(1.0)
        assert not u._thread.is_alive()
        with pytest.raises(RuntimeError, match="UART reader failed: unplugged"):
            u.poll()
        with pytest.raises(RuntimeError, match="UART reader failed"):
            u.poll()                             # stays failed
        assert [l.text for l in u.stop()] == ["last words"]


def test_exit_closes_the_port_after_a_reader_error_without_raising(port):
    u = SerialUart("/dev/x")
    with u:
        port[0].fail = OSError("unplugged")
        u.start()
        u._thread.join(1.0)
    assert port[0].closed and u.ser is None and u._thread is None


def test_start_twice_raises_and_restart_after_stop_works(port):
    with SerialUart("/dev/x") as u:
        u.start()
        with pytest.raises(RuntimeError, match="start\\(\\) called while a reader is running"):
            u.start()
        u.stop()
        port[0].feed(101.0, b"again\n")
        u.start()
        assert [l.text for l in collect(u, 1)] == ["again"]


def test_start_before_open_raises():
    with pytest.raises(RuntimeError, match="before the port was opened"):
        SerialUart("/dev/x").start()


def test_drain_only_before_start(port):
    with SerialUart("/dev/x") as u:
        u.start()
        with pytest.raises(RuntimeError, match="drain\\(\\) called while the reader runs"):
            u.drain()


def test_drain_drops_stale_bytes_and_the_partial_buffer(port, monkeypatch):
    monkeypatch.setattr(rig.uart, "time", time)          # drain() loops on the real clock
    with SerialUart("/dev/x") as u:
        u._buf = b"half a li"
        port[0].feed(0.0, b"old image output\n")
        u.drain()
        assert u._buf == b"" and not port[0].script
        port[0].feed(0.0, b"ne\nnew\n")
        u.start()
        assert [l.text for l in collect(u, 2)] == ["ne", "new"]


def test_stop_without_start_returns_nothing(port):
    with SerialUart("/dev/x") as u:
        assert u.poll() == [] and u.stop() == []


# -- line length cap --------------------------------------------------------

def run_until_consumed(port, u, timeout=5.0):
    """Start the reader, poll until the fake port is empty, stop; all lines."""
    u.start()
    got, t_end = [], time.monotonic() + timeout
    while port[0].script and time.monotonic() < t_end:
        got += u.poll()
        time.sleep(0.001)
    return got + u.stop()


def test_line_cap_constants():
    assert MAX_LINE_BYTES == 4096
    assert (CUT_MARKER, CUT_PREFIX) == (" [cut]", "[cut] ")


def test_line_of_exactly_max_bytes_is_not_cut(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"a" * MAX_LINE_BYTES + b"\n" + b"b" * (MAX_LINE_BYTES + 1) + b"\n")
        got = run_until_consumed(port, u)
    assert [g.text for g in got] == ["a" * MAX_LINE_BYTES,
                                     "b" * MAX_LINE_BYTES + CUT_MARKER, CUT_PREFIX + "b"]


def test_megabyte_without_newline_stays_bounded_and_is_cut_into_marked_pieces(port):
    total = 1_000_000
    data = b"x" * total
    with SerialUart("/dev/x") as u:
        for i in range(0, total, 1024):
            port[0].feed(101.0, data[i:i + 1024])
        seen, split = [], u._split

        def spy(*a):                                 # buffer before and after each split
            seen.append(len(u._buf))
            split(*a)
            seen.append(len(u._buf))

        u._split = spy
        got = run_until_consumed(port, u)
    assert max(seen) <= MAX_LINE_BYTES + max(port[0].reads)
    assert max(seen[1::2]) <= MAX_LINE_BYTES          # what stays between reads
    n, rest = divmod(total, MAX_LINE_BYTES)           # 244 full pieces, 576 bytes left
    assert len(got) == n + 1
    assert got[0].text == "x" * MAX_LINE_BYTES + CUT_MARKER
    assert all(g.text == CUT_PREFIX + "x" * MAX_LINE_BYTES + CUT_MARKER for g in got[1:n])
    assert got[n].text == CUT_PREFIX + "x" * rest     # tail flushed by stop()
    assert all(control_event(g.text) is None for g in got)


def test_control_word_after_a_cut_line_is_detected(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"z" * 5000 + b"\r\n\r\n!rig,start\r\n")
        got = run_until_consumed(port, u)
    assert [g.text for g in got] == ["z" * MAX_LINE_BYTES + CUT_MARKER,
                                     CUT_PREFIX + "z" * (5000 - MAX_LINE_BYTES), "!rig,start"]
    assert [control_event(g.text) for g in got] == [None, None, "start"]


def test_continuation_of_a_cut_line_is_never_an_event(port):
    """A cut that lands right before a control word must not turn the tail of
    a long line into a full line: 'qqq...!rig,start' is ordinary output."""
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"q" * MAX_LINE_BYTES + b"!rig,start\r\n!rig,end\r\n")
        got = run_until_consumed(port, u)
    assert [g.text for g in got] == ["q" * MAX_LINE_BYTES + CUT_MARKER,
                                     CUT_PREFIX + "!rig,start", "!rig,end"]
    assert [control_event(g.text) for g in got] == [None, None, "end"]


def test_stop_caps_and_marks_the_unterminated_tail(port):
    with SerialUart("/dev/x") as u:
        u.start()
        u._buf = b"y" * 5000          # the idle reader never touches _buf on an empty read
        got = u.stop()
    assert [g.text for g in got] == ["y" * MAX_LINE_BYTES + CUT_MARKER,
                                     CUT_PREFIX + "y" * (5000 - MAX_LINE_BYTES)]
```

- [ ] **Step 2: Run the tests and confirm they fail**

Run: `uv run pytest tests/test_uart.py -q`
Expected: the module fails at collection with `ImportError: cannot import name 'CONTROL_END' from 'rig.uart'` (`CONTROL_START`, `CUT_MARKER`, `CUT_PREFIX`, `MAX_LINE_BYTES`, `UartLine` and `control_event` fail the same way).

- [ ] **Step 3: Implement (replace `rig/uart.py` entirely)**

```python
"""UART records from the DUT (INTERFACE.md §3) and the serial reader."""
from __future__ import annotations

import collections
import dataclasses
import threading
import time

import serial

DEFAULT_BAUD = 115200
CONTROL_START = "!rig,start"
CONTROL_END = "!rig,end"
# A line longer than this many bytes (without newline) is cut: memory stays
# bounded when a crashed DUT or a baud mismatch never sends '\n'.
MAX_LINE_BYTES = 4096
CUT_MARKER = " [cut]"        # ends every cut piece: never equal to a control word
CUT_PREFIX = "[cut] "        # starts the continuation pieces of a cut line


class SpecError(ValueError):
    pass


def clean(line: str) -> str:
    """Drop control characters: the first byte after power-on often flips."""
    return "".join(c for c in line if c.isprintable()).strip()


def control_event(line: str) -> str | None:
    """'start' / 'end' iff the cleaned line is exactly a control word (spec §4.1).
    'x!rig,start', '!rig,start,1', '!RIG,START' are ordinary output."""
    c = clean(line)
    if c == CONTROL_START:
        return "start"
    if c == CONTROL_END:
        return "end"
    return None


def parse_tolerant(lines: list[str]) -> tuple[list[dict], list[str]]:
    """'key,v1,v2,...' -> dicts; anything else goes to `rest` (never raises)."""
    parsed, rest = [], []
    for line in lines:
        line = clean(line)
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2 or not parts[0]:
            rest.append(line)
            continue
        parsed.append({"key": parts[0], "fields": parts[1:], "raw": line})
    return parsed, rest


def _kv(fields: list[str]) -> dict[str, str]:
    return {k: v for k, _, v in (f.partition("=") for f in fields) if v != ""}


_RESERVED = {"signals", "config", "chan", "markers"}


@dataclasses.dataclass(frozen=True)
class FirmwareSpec:
    """What the firmware says about itself. Signals are numbers only; the host
    names signal n 'signal n'. Every other spec key=value is kept in `fields`."""
    name: str
    chip: str
    sys_clk_khz: int
    dwt_cyccnt: bool
    signals: frozenset[int]        # signals the firmware drives; empty for signals=none
    fields: dict[str, str]         # every other spec key=value
    config: str | None = None      # firmware's config id (spec line), None if unreported


def _parse_signals(text: str) -> frozenset[int]:
    """'0|1|4' -> {0, 1, 4}; 'none' -> {} (pure power capture)."""
    if text == "none":
        return frozenset()
    out: set[int] = set()
    for item in text.split("|"):
        if not item.isdigit() or not 0 <= int(item) <= 7:
            raise SpecError(f"bad signal {item!r} in signals={text} (want 0..7 or 'none')")
        n = int(item)
        if n in out:
            raise SpecError(f"duplicate signal {n} in signals={text}")
        out.add(n)
    return frozenset(out)


def parse_banner(lines: list[str]) -> FirmwareSpec:
    """Firmware self-description: the LAST 'boot' line and the 'spec' after it."""
    parsed, _ = parse_tolerant(lines)
    boot_idx = [i for i, p in enumerate(parsed) if p["key"] == "boot"]
    if not boot_idx:
        raise SpecError("no 'boot' line from the firmware")
    i = boot_idx[-1]
    boot = parsed[i]
    spec = next((p for p in parsed[i + 1:] if p["key"] in ("spec", "err")), None)
    if spec is None:
        raise SpecError("no 'spec' line after the last 'boot' line")
    if spec["key"] == "err":                        # rig_init refused its config
        raise SpecError(f"firmware reports an invalid config: {spec['raw']}")
    b = _kv(boot["fields"][1:])
    s = _kv(spec["fields"])
    if "signals" not in s:
        if "chan" in s or "markers" in s:
            raise SpecError("firmware built against an older rig_marker; rebuild "
                            f"(spec line has chan=/markers= but no signals=: {spec['raw']})")
        raise SpecError(f"no signals= in the spec line: {spec['raw']}")
    try:
        return FirmwareSpec(
            name=boot["fields"][0],
            chip=b["chip"],
            sys_clk_khz=int(b["sys_clk_khz"]),
            dwt_cyccnt=b.get("dwt_cyccnt") == "yes",
            signals=_parse_signals(s["signals"]),
            fields={k: v for k, v in s.items() if k not in _RESERVED},
            config=s.get("config"),
        )
    except (KeyError, ValueError) as e:
        if isinstance(e, SpecError):
            raise
        raise SpecError(f"malformed banner: {e}: {boot['raw']} / {spec['raw']}") from None


# -- serial ---------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class UartLine:
    text: str
    t_mono: float        # time.monotonic() when the line's terminating newline was read
                         # (cut piece: the read that pushed it over MAX_LINE_BYTES)
    t_wall: float        # time.time() at the same moment


def drain(ser: serial.Serial, seconds: float = 0.3) -> int:
    """Discard buffered AND in-flight bytes. reset_input_buffer() alone only
    clears the host side at that instant; the probe's CDC bridge keeps
    delivering what it buffered while nobody was listening."""
    dropped = 0
    t_end = time.monotonic() + seconds
    while time.monotonic() < t_end:
        dropped += len(ser.read(4096))
    ser.reset_input_buffer()
    return dropped


class SerialUart:
    """UartSource over the probe's CDC bridge. One reader thread per job
    (start() .. stop()) stamps every line when its newline arrives; the job
    thread takes them with poll()."""

    def __init__(self, port: str, baud: int = DEFAULT_BAUD):
        self.port, self.baud = port, baud
        self.ser: serial.Serial | None = None
        self._q: collections.deque[UartLine] = collections.deque()
        self._buf = b""                    # never more than MAX_LINE_BYTES between reads
        self._cont = False                 # the next piece continues a cut line
        self._t_last = (0.0, 0.0)          # stamps of the last read that delivered bytes
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: Exception | None = None

    def __enter__(self) -> "SerialUart":
        # exclusive: TIOCEXCL, so a hand tool started mid-job is refused instead
        # of stealing bytes (seen 2026-09-06: the job died with 'multiple access
        # on port?'). The PPK2 side does the same in Ppk2Rig.open.
        # timeout=0.01: a read returns at most 10 ms after the last byte, so a
        # line is stamped close to its arrival (0.2 s stamped up to 200 ms late).
        self.ser = serial.Serial(self.port, self.baud, timeout=0.01, exclusive=True)
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.stop()
        finally:
            if self.ser is not None:
                self.ser.close()
                self.ser = None

    def drain(self) -> None:
        """Stale CDC bytes out, before the reader runs (it would stamp them)."""
        if self._thread is not None:
            raise RuntimeError("SerialUart.drain() called while the reader runs")
        drain(self.ser)
        self._buf = b""
        self._cont = False

    def _read_once(self) -> None:
        # max(1, in_waiting): returns what is there at once, or blocks for at
        # most `timeout` waiting for the first byte. Never waits for 4096 bytes.
        chunk = self.ser.read(max(1, self.ser.in_waiting))
        if not chunk:
            return
        t_mono, t_wall = time.monotonic(), time.time()   # right after the read
        self._t_last = (t_mono, t_wall)
        self._buf += chunk
        self._split(t_mono, t_wall)

    def _split(self, t_mono: float, t_wall: float) -> None:
        """Push every complete line; cut the buffer into MAX_LINE_BYTES pieces
        while no newline comes within MAX_LINE_BYTES. Leaves at most
        MAX_LINE_BYTES bytes behind."""
        buf, pos = self._buf, 0
        while True:
            i = buf.find(b"\n", pos, pos + MAX_LINE_BYTES + 1)
            if i >= 0:
                self._push(buf[pos:i], t_mono, t_wall)
                pos = i + 1
            elif len(buf) - pos > MAX_LINE_BYTES:
                self._push(buf[pos:pos + MAX_LINE_BYTES], t_mono, t_wall, cut=True)
                pos += MAX_LINE_BYTES
            else:
                break
        self._buf = buf[pos:]

    def _push(self, raw: bytes, t_mono: float, t_wall: float, cut: bool = False) -> None:
        text = raw.decode("utf-8", errors="replace").strip()
        cont, self._cont = self._cont, cut
        if cut:
            text += CUT_MARKER
        elif not clean(text):              # the records' leading \r\n gives empty lines
            return
        if cont:                           # rest of a cut line: never a full line, never an event
            text = CUT_PREFIX + text
        self._q.append(UartLine(text, t_mono, t_wall))

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("SerialUart.start() called while a reader is running; call stop() first")
        if self.ser is None:
            raise RuntimeError("SerialUart.start() before the port was opened")
        self._error = None
        self._q.clear()
        self._stop.clear()

        def run():
            try:
                while not self._stop.is_set():
                    self._read_once()
            except Exception as e:
                self._error = e

        self._thread = threading.Thread(target=run, name="uart-reader", daemon=True)
        self._thread.start()

    def _take(self) -> list[UartLine]:
        out = []
        while self._q:
            out.append(self._q.popleft())
        return out

    def poll(self) -> list[UartLine]:
        """Lines completed since the last poll, oldest first. Raises once the
        reader thread died; the lines it read before are left for stop()."""
        if self._error is not None:
            err = self._error
            raise RuntimeError(f"UART reader failed: {err}") from err
        return self._take()

    def stop(self) -> list[UartLine]:
        """Join the reader and return the lines poll() has not returned yet,
        an unterminated last line included (stamped at its last read, cut like
        any other line). Never raises for a reader failure: poll() reports it,
        cleanup must not."""
        if self._thread is None:
            return []
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._thread = None
        if self._buf:
            self._split(*self._t_last)
            if self._buf:
                raw, self._buf = self._buf, b""
                self._push(raw, *self._t_last)
        self._cont = False
        return self._take()
```

- [ ] **Step 4: Run the tests and confirm they pass**

Run: `uv run pytest tests/test_uart.py -q`
Expected: `61 passed` in under 1 s. `test_drain_drops_stale_bytes_and_the_partial_buffer` takes about 0.3 s of real time; the 1 MB cap test takes about 0.05 s. Every other test runs on the fake clock. To check for flakiness, run the command 5 times. It must pass every time.

- [ ] **Step 5: Run the full suite and confirm that only expected failures remain (do not fix them here)**

Run: `uv run pytest -q -rf | grep FAILED`
Expected: the suite stays red, and that is intended. The expected failures are cumulative. A failure is expected when it is in **either** list below:

1. **Every failure that Task 1's full-suite step lists as expected.** Task 1 leaves these red, and this task does not touch them. Do not count them as regressions here, even if they are in files that this task's list also names. Per the plan review, they include `tests/test_selftest.py` (2), the selftest tests in `tests/test_ctl.py` (4), `tests/test_capture.py` (2) and `tests/test_profiles.py` (1). Task 1's own list is the authority.
2. **Failures that this task newly causes.** The causes are the intended API change (`FirmwareSpec.channels` → `signals`, `read_for`/`stamps` removed, `chan=` refused) and the known pre-existing failure. The task named after each item fixes it:
   - `tests/test_run.py` (whole file). `tests/test_daemon.py::test_claim_run_done` and `::test_watchdog_kills_and_turns_off`. `tests/test_e2e_fake.py` (whole file). The cause is that `rig/run.py` uses `spec.channels`, `uart.read_for` and `uart.stamps()`, plus the fake's `chan=` banner. Tasks 6, 7 and 11 fix these.
   - `tests/test_fake.py::test_fake_batch_eight_structure`, `::test_fake_full_cycle_is_deterministic` and `::test_mode_spec_mismatch`. Task 6 fixes these when it rewrites `rig/fake.py`.
   - `tests/test_rig_marker_host.py` (whole file; the firmware still emits `chan=`). Task 10 fixes these.
   - `tests/test_profiles.py::test_triggers`, `tests/test_train_records.py` (whole file) and `tests/test_capture.py` (whole file). Task 9 deletes these.
   - `tests/test_version.py::test_describe_uses_git_describe_when_present`. This is the known pre-existing failure.

Do not check for an absolute pass or fail count. Counts depend on what Task 1 left behind. Check membership instead: every `FAILED` line must be in list 1 or list 2. A failure in any other test is a regression from this task. A failure in another test of a file named above, outside the named tests, is also a regression (for example, a `tests/test_daemon.py` test other than the two named). Fix such a regression in `rig/uart.py` or `tests/test_uart.py` before committing. Never fix one in `rig/run.py`, `rig/fake.py`, `rig/profiles/*`, `rig/selftest.py` or `rig/ctl.py`. Those files belong to later tasks. If a regression can only be fixed there, stop and report it.

- [ ] **Step 6: Commit**

```bash
git add rig/uart.py tests/test_uart.py
git commit -m "uart: exact control events, signals= banner, per-line stamped continuous reader

control_event() matches '!rig,start' / '!rig,end' exactly after clean().
parse_banner() reads signals=<n|n|...|none>, refuses chan=/markers= specs
(firmware built against an older rig_marker) and err records; the channel-name
parser goes away. SerialUart reads max(1, in_waiting) with timeout=0.01 and
stamps each line (monotonic + wall) when its newline was read; poll() raises
once the reader died, stop() joins and returns the rest. Lines are capped at
MAX_LINE_BYTES = 4096: longer input is emitted in pieces marked ' [cut]' /
'[cut] ', which never match a control word; the buffer stays bounded.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

**Notes for reviewer:**
- **Step 5 is now cumulative and has no counts.** The earlier draft gave `46 failed, 381 passed`, and its note said 45. Both numbers came from a clean `HEAD`, not from `HEAD` plus Task 1, and the draft's own list adds up to 47. The counts were inconsistent and would mislead anyone executing the plan in order. Step 5 now checks that each failure is in the union of Task 1's expected list and this task's list. I could not read Task 1's section: the plan file in the tree holds only the header. The Task 1 failures I name (test_selftest 2, test_ctl selftest 4, test_capture 2, test_profiles 1) come from the plan review, so Task 1's own list governs. Whoever assembles the plan should check that Task 1 really publishes such a list.
- **Validation:** I ran this code in a scratch copy of `HEAD`. `tests/test_uart.py` passed 55 of 55 in about 0.35 s, ten times in a row. After the line-cap fix (P1F7), the revised `rig/uart.py` and `tests/test_uart.py` were run standalone (pyserial + pytest only): 61 of 61 in about 0.4 s, five times in a row.
- **The suite stays red after this commit.** The failures in Step 5 remain until Tasks 6, 7, 9, 10 and 11 land. This cannot be avoided, because the contract replaces `FirmwareSpec.channels`. Executors must not patch `rig/run.py`, `rig/fake.py`, `rig/selftest.py`, `rig/ctl.py` or `rig/profiles/*` in this task.
- **`stop()` does not raise; `poll()` does.** The reader error comes out only through `poll()`, so cleanup in Task 7 (`__exit__` → `stop()`) can never hide the job's real error. The catch is that Task 7's `pump()` must call `poll()` regularly. Otherwise a reader failure goes unnoticed. Lines read before the failure are not lost: `stop()` returns them.
- **Unterminated tail:** `stop()` flushes an unterminated tail as a final line, stamped with its last read. The old reader dropped it. The tail goes through the same cap as every other line.
- **Line cap (P1F7):** `MAX_LINE_BYTES = 4096` bounds the bytes before a `\n`; a trailing `\r` counts. Cut pieces end with `" [cut]"`, as the review fix requires. **My addition:** the continuation pieces of a cut line start with `"[cut] "`. Without it, input like `<4096 bytes>!rig,start\r\n`, which is one long line under the exact-match rule (spec §4.1), would yield a bare `!rig,start` piece and a false start event. `test_continuation_of_a_cut_line_is_never_an_event` pins this. A control word on the next real line is still detected (`test_control_word_after_a_cut_line_is_detected`). `_split()` walks the buffer with an offset and slices once, so a large chunk is processed in linear time. The old `split(b"\n", 1)` loop copied the buffer once per line. Cut pieces are stamped with the read that pushed the buffer over the cap. A cut piece made only of control bytes is still logged as `" [cut]"`, so the loss stays visible in uart.csv.
- **One stamp per read:** lines completed by the same read share that read's stamp. That is the most precise time the host can know.
- **`parse_banner` additions that are my interpretation:**
  - `err,...` in place of `spec` raises `SpecError("firmware reports an invalid config: ...")`.
  - An empty `signals=` counts as missing.
  - `chan`/`markers` next to a valid `signals=` are silently left out of `fields`.
- **`rig/backends.py` `UartSource` Protocol** still declares `read_for` and returns `list[str]`. That file is outside this task. Task 6 or 7 should align it with spec §7.2.
- **Docstring:** it now says `INTERFACE.md §3`, ahead of the rename in Task 13.
- **Join timeout:** `stop()` clears `_thread` even if the 2 s join times out. pyserial's `timeout=0.01` bounds each read, so in practice the join cannot time out.
- **Concurrent edits:** the live working tree had a `rig/signals.py` without `has_activity` (another worker may be editing it). For that reason, measure Step 5 on the tree as Task 1 left it.

- [ ] **Review-Focus step (Review Focus 1–3): flood, garbage, partial last line**

Add to `tests/test_uart.py`, using the same fake-serial helper the earlier steps of this task define (`FakeSerial` fed with byte chunks):

```python
def test_flood_every_line_kept_and_events_found(fake_serial_factory):
    lines = [f"dbg,{i},{'x' * 60}" for i in range(5000)]
    lines.insert(2500, "!rig,start")
    payload = ("\r\n".join(lines) + "\r\n").encode()
    ser = fake_serial_factory([payload[i:i + 333] for i in range(0, len(payload), 333)])
    u = ser.uart
    u.start()
    got = []
    deadline = time.monotonic() + 5
    while len(got) < len(lines) and time.monotonic() < deadline:
        got += u.poll()
        time.sleep(0.005)
    got += u.stop()
    assert [g.text for g in got] == lines
    assert [control_event(g.text) for g in got].count("start") == 1


def test_garbage_bytes_never_raise_or_trigger(fake_serial_factory):
    ser = fake_serial_factory([b"\xff\xfe\x00!rig,st\x80art\r\n", b"\x00\x00!rig,start\x00\r\n"])
    u = ser.uart
    u.start()
    time.sleep(0.05)
    got = u.poll() + u.stop()
    assert len(got) == 2
    assert control_event(got[0].text) is None
    # NUL bytes are control characters: clean() drops them, the rest is exact
    assert control_event(got[1].text) == "start"


def test_partial_last_line_returned_by_stop(fake_serial_factory):
    ser = fake_serial_factory([b"boot,a\r\nhalf a li"])
    u = ser.uart
    u.start()
    time.sleep(0.05)
    got = u.poll() + u.stop()
    assert [g.text for g in got] == ["boot,a", "half a li"]
```

If the helper in this task has a different name or shape, adapt only the construction lines; the assertions are the requirement. Implementation: `stop()` flushes a non-empty remaining buffer as a final `UartLine`; decoding uses `errors="replace"`. Run `uv run pytest tests/test_uart.py -v` → PASS, commit with the task's commit.


---

---

### Task 3: PPK2 streaming fetch

**Files:**
- Modify: `rig/backends.py`. The complete new content is in Step 3. It adds `Block` and `MeterError`, changes the `Meter` and `UartSource` Protocols to match spec §7, and removes `read_for`.
- Modify: `rig/ppk2.py`. The complete new content is in Step 4. It adds an own fetch thread and `start/poll/stop/collect`, and `close()` now stops the thread first. Every Regel-1 safety comment and every open/drain/close safety comment stays.
- Test: `tests/test_ppk2.py`. The complete new content is in Step 1. The three existing Regel-1 tests stay unchanged; the streaming tests are new.
- Test, unchanged: `tests/test_hw.py`. `FakeRig` stands in for `Ppk2Rig` there and does not touch the new methods.

**Interfaces:**
- Consumes:
  - `ppk2_api.ppk2_api.PPK2_API.get_data(dev)`: this is `dev.ser.read(dev.ser.in_waiting)` and does not block.
  - `PPK2_API.start_measuring(dev)`: writes only `AVERAGE_START`, so no `PPK_Fetch` is spawned.
  - `PPK2_API.stop_measuring(dev)`: writes only `AVERAGE_STOP`.
  - `dev.get_samples(buf)`: a stateful decoder that keeps `remainder` and runs a rolling spike filter.
  - `rig.signals.SAMPLE_RATE_HZ`.
- Produces (binding contract):
  ```python
  # rig/backends.py
  @dataclass(frozen=True)
  class Block:
      current_uA: np.ndarray; bits: np.ndarray; t_read: float; n_total: int
  class MeterError(RuntimeError)
  # rig/ppk2.py
  Ppk2Rig.start() -> None            # RuntimeError if already started; n_total restarts at 0
  Ppk2Rig.poll() -> list[Block]      # non-blocking; [] when not started; MeterError if the fetch thread died
  Ppk2Rig.stop() -> None             # joins thread, AVERAGE_STOP, discards undelivered data
  Ppk2Rig.collect(seconds: float, grace_s: float = 1.0) -> tuple[np.ndarray, np.ndarray]   # needs start()
  ```
  - The `Meter` Protocol is `__enter__/__exit__/power_on/power_off/start/poll/stop/collect`.
  - The `UartSource` Protocol is `__enter__/__exit__/drain/start/poll -> list[UartLine]/stop -> list[UartLine]`. It imports `UartLine` only under `TYPE_CHECKING`, so this task does not depend on Task 2.

Read spec §6 ("Facts", "Fixes") and §7.1 before you start.

- [ ] **Step 1: Write the failing tests**

Replace `tests/test_ppk2.py` with:

```python
"""Ppk2Rig without hardware: the safety rules and the streaming fetch.

Rule 1 of this rig is "the output starts off and ends off"; the paths that could
silently break it (a failed calibration read during open, a failed OFF during
close) are tested with a call-recording fake device.

The streaming tests (spec §6, §7.1) run the real ppk2_api decoder on a scripted
serial port: pyserial's Serial is replaced, so PPK2_API/_PPK2 construct normally
and get_data()/get_samples() are the library's own code.
"""
import collections
import logging
import threading
import time

import numpy as np
import ppk2_api.ppk2_api as ppk2_api_mod
import pytest

from rig import ppk2
from rig.backends import Block, MeterError


class FakeSer:
    def __init__(self):
        self.in_waiting = 0
        self.closed = False

    def read(self, n):                      # pragma: no cover - in_waiting is always 0
        return b""

    def reset_input_buffer(self):
        pass

    def close(self):
        self.closed = True


class FakeDev:
    """Records every call so the ORDER of open()'s steps can be asserted."""

    modifiers = True
    off_raises = False

    def __init__(self, *args, **kwargs):
        self.ser = FakeSer()
        self.calls = []

    def get_modifiers(self):
        self.calls.append("modifiers")
        return self.modifiers

    def use_source_meter(self):
        self.calls.append("source_meter")

    def set_source_voltage(self, mv):
        self.calls.append(("vdd", mv))

    def toggle_DUT_power(self, state):
        self.calls.append(("power", state))
        if state == "OFF" and self.off_raises:
            raise OSError("write failed: device gone")

    def start_measuring(self):
        self.calls.append("start")

    def stop_measuring(self):
        self.calls.append("stop")


@pytest.fixture
def fake(monkeypatch):
    made = []

    def factory(*args, **kwargs):
        dev = FakeDev(*args, **kwargs)
        made.append(dev)
        return dev

    monkeypatch.setattr(ppk2, "_PPK2", factory)
    return made


def test_open_switches_the_output_off_before_reading_calibration(fake):
    rig = ppk2.Ppk2Rig("/dev/fake").open()
    dev = fake[0]
    assert dev.calls.index(("power", "OFF")) < dev.calls.index("modifiers")
    assert rig.output_on is False
    rig.close()


def test_open_failure_powers_down_and_closes_the_port(fake):
    """A failed calibration read must not leave an already-powered DUT on: force_off
    is open().close(), and a failed __enter__ never reaches __exit__."""
    FakeDev.modifiers = None
    try:
        rig = ppk2.Ppk2Rig("/dev/fake")
        with pytest.raises(RuntimeError, match="Kalibrierdaten"):
            rig.open()
    finally:
        FakeDev.modifiers = True
    dev = fake[0]
    assert ("power", "OFF") in dev.calls
    assert dev.ser.closed is True
    assert rig.dev is None


def test_close_reports_a_failed_output_off(fake, caplog):
    rig = ppk2.Ppk2Rig("/dev/fake").open()
    rig.power_on()
    assert rig.output_on is True
    fake[0].off_raises = True
    with caplog.at_level(logging.WARNING, logger="rig.ppk2"):
        rig.close()                          # teardown continues ...
    assert "OFF failed" in caplog.text       # ... but says so
    assert rig.output_on is True             # the DUT may still be powered
    assert rig.dev is None


# -- streaming fetch ------------------------------------------------------

AVERAGE_START = b"\x06"
AVERAGE_STOP = b"\x07"
POWER_OFF = b"\x0c\x00"


class ScriptSer:
    """Serial port replaying scripted reads in order.

    Each script item is one read: bytes (b"" = an empty read) or an exception
    the read raises. in_waiting announces the next item's length, exactly the
    pair PPK2_API.get_data() uses.
    """

    def __init__(self, *args, **kwargs):
        self.baudrate = None
        self._lock = threading.Lock()
        self._script = collections.deque()
        self.empty_reads = 0
        self.writes = []
        self.closed = False

    def feed(self, *items):
        with self._lock:
            self._script.extend(items)

    def pending(self) -> int:
        with self._lock:
            return len(self._script)

    @property
    def in_waiting(self):
        with self._lock:
            if not self._script:
                return 0
            item = self._script[0]
            return len(item) if isinstance(item, bytes) else 1

    def read(self, n):
        with self._lock:
            item = self._script.popleft() if self._script else b""
            if item == b"":
                self.empty_reads += 1
        if isinstance(item, BaseException):
            raise item
        return item

    def write(self, data):
        self.writes.append(bytes(data))

    def reset_input_buffer(self):
        pass

    def close(self):
        self.closed = True


def words(first: int, count: int) -> bytes:
    """Raw PPK2 samples: ADC bits 0..13, range bits 14..16, logic bits 24..31.
    Sample i carries logic byte i % 256, so bits identify the sample."""
    out = bytearray()
    for i in range(first, first + count):
        out += (((i % 256) << 24) | ((i % 5) << 14) | ((i * 37) % 16384)).to_bytes(4, "little")
    return bytes(out)


@pytest.fixture
def scripted(monkeypatch):
    """Patch pyserial so every PPK2_API built in the test gets a ScriptSer."""
    sers = []

    def serial_factory(*args, **kwargs):
        sers.append(ScriptSer())
        return sers[-1]

    monkeypatch.setattr(ppk2_api_mod.serial, "Serial", serial_factory)
    return sers


@pytest.fixture
def live(scripted):
    """A Ppk2Rig around a real _PPK2 on a scripted port, configured like open()
    leaves it (source meter, 3300 mV) without the calibration handshake."""
    dev = ppk2._PPK2("/dev/fake", timeout=1, write_timeout=1, exclusive=True)
    dev.use_source_meter()
    dev.set_source_voltage(3300)
    ser = scripted[0]
    ser.writes.clear()
    rig = ppk2.Ppk2Rig("/dev/fake")
    rig.dev = dev
    yield rig, ser, dev
    rig.close()                                # also stops a still running fetch thread


def reference(stream: bytes) -> tuple[np.ndarray, np.ndarray]:
    """The same bytes decoded in one call by a fresh decoder (needs `scripted`)."""
    ref = ppk2_api_mod.PPK2_API("/dev/ref")
    ref.use_source_meter()
    ref.set_source_voltage(3300)
    cur, bits = ref.get_samples(stream)
    return np.asarray(cur, dtype=np.float32), np.asarray(bits, dtype=np.uint8)


def poll_until(rig, n: int, timeout: float = 2.0) -> list[Block]:
    blocks: list[Block] = []
    deadline = time.monotonic() + timeout
    while sum(len(b.current_uA) for b in blocks) < n:
        assert time.monotonic() < deadline, f"only {sum(len(b.current_uA) for b in blocks)} of {n} samples"
        blocks += rig.poll()
        time.sleep(0.002)
    return blocks


def wait_consumed(ser, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while ser.pending():
        assert time.monotonic() < deadline, "fetch thread did not read the script"
        time.sleep(0.002)


def fetch_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "ppk2-fetch" and t.is_alive()]


def test_library_fabricates_a_sample_from_an_empty_buffer(scripted):
    """The fact behind 'empty reads are never decoded' (spec §6): if this starts
    failing, ppk2-api fixed it and the guard in Ppk2Rig._decode may be revisited."""
    ref = ppk2_api_mod.PPK2_API("/dev/ref")
    ref.set_source_voltage(3300)
    cur, bits = ref.get_samples(b"")
    assert len(cur) == 1 and len(bits) == 1


def test_start_uses_the_plain_api_and_no_library_fetcher(live):
    rig, ser, dev = live
    rig.start()
    assert ser.writes == [AVERAGE_START]
    assert dev._fetcher is None                # PPK2_MP's PPK_Fetch was never spawned
    assert len(fetch_threads()) == 1


def test_poll_never_decodes_empty_reads_and_matches_one_shot_decoding(live, scripted):
    rig, ser, dev = live
    seen = []
    real_get_samples = dev.get_samples

    def spy(buf):
        seen.append(bytes(buf))
        return real_get_samples(buf)

    dev.get_samples = spy
    stream = words(0, 300)                     # 1200 bytes
    rig.start()
    # empty reads between data, and reads that split samples (2 B, then 797 B, then 1 B)
    ser.feed(stream[:400], b"", b"", stream[400:402], b"", stream[402:1199], b"", stream[1199:])
    blocks = poll_until(rig, 300)
    wait_consumed(ser)

    assert ser.empty_reads >= 4                # the empty reads really happened
    assert seen and all(seen)                  # ... and none reached the decoder
    assert all(len(b) % 4 == 0 for b in seen)  # only whole samples
    cur = np.concatenate([b.current_uA for b in blocks])
    bits = np.concatenate([b.bits for b in blocks])
    assert len(cur) == len(bits) == 300        # not one fabricated sample per empty read
    ref_cur, ref_bits = reference(stream)
    assert cur.dtype == np.float32 and bits.dtype == np.uint8
    assert np.array_equal(cur, ref_cur)
    assert np.array_equal(bits, ref_bits)
    assert np.array_equal(bits, np.arange(300) % 256)


def test_blocks_carry_cumulative_counts_and_read_stamps(live):
    rig, ser, _ = live
    stream = words(0, 300)
    t_before = time.monotonic()
    rig.start()
    ser.feed(stream[:400], b"", stream[400:402], stream[402:1199], stream[1199:])
    blocks = poll_until(rig, 300)
    t_after = time.monotonic()

    # one block per read with whole samples: 100, then 2+797 B -> 199 (3 B carried),
    # then 3+1 B -> 1; the 2-byte read alone yields no block
    assert [b.n_total for b in blocks] == [100, 299, 300]
    prev = 0
    for b in blocks:
        assert b.n_total - prev == len(b.current_uA) == len(b.bits)
        prev = b.n_total
    stamps = [b.t_read for b in blocks]
    assert stamps == sorted(stamps)
    assert t_before <= stamps[0] and stamps[-1] <= t_after


def test_fetch_thread_death_delivers_what_was_read_then_raises(live):
    rig, ser, _ = live
    rig.start()
    ser.feed(words(0, 50), OSError("device gone"))
    blocks = poll_until(rig, 50)               # data read before the failure is not lost
    assert blocks[-1].n_total == 50
    deadline = time.monotonic() + 2.0
    with pytest.raises(MeterError, match="device gone") as exc:
        while True:
            assert time.monotonic() < deadline, "poll() never reported the dead thread"
            rig.poll()
            time.sleep(0.002)
    assert isinstance(exc.value.__cause__, OSError)
    assert not fetch_threads()
    rig.stop()                                 # cleanup path: no second exception
    assert ser.writes[-1] == AVERAGE_STOP
    assert rig.poll() == []


def test_stop_discards_undelivered_data_and_restart_counts_from_zero(live):
    rig, ser, _ = live
    rig.start()
    ser.feed(words(0, 100), words(100, 1)[:2])  # one full read and half a sample
    wait_consumed(ser)
    rig.stop()                                 # joins the thread: everything read is queued
    assert ser.writes == [AVERAGE_START, AVERAGE_STOP]
    assert not fetch_threads()
    assert rig.poll() == []                    # queued reads were discarded

    rig.start()                                # no stale half sample, no stale count
    ser.feed(words(200, 10))
    blocks = poll_until(rig, 10)
    assert [b.n_total for b in blocks] == [10]
    assert np.array_equal(blocks[0].bits, np.arange(200, 210) % 256)


def test_poll_before_start_is_empty_and_double_start_raises(live):
    rig, _, _ = live
    assert rig.poll() == []
    rig.start()
    with pytest.raises(RuntimeError, match="already started"):
        rig.start()
    assert len(fetch_threads()) == 1


def test_close_stops_the_fetch_thread_before_the_port_closes(live):
    rig, ser, _ = live
    rig.start()
    ser.feed(words(0, 20))
    rig.close()
    assert not fetch_threads()
    assert ser.closed is True
    assert ser.writes.index(AVERAGE_STOP) < ser.writes.index(POWER_OFF)   # sampling stops, then Regel 1
    assert rig.dev is None


def test_collect_counts_samples_and_trims_to_the_window(live):
    rig, ser, _ = live
    rig.start()
    stream = words(0, 250)
    ser.feed(stream[:400], b"", stream[400:800], stream[800:])
    cur, bits = rig.collect(0.002)             # 200 samples at 100 kS/s
    assert len(cur) == len(bits) == 200
    assert cur.dtype == np.float64             # hand tools keep float64 as before
    assert np.array_equal(cur, reference(stream)[0][:200].astype(float))
    assert np.array_equal(bits, np.arange(200) % 256)


def test_collect_returns_short_when_samples_are_missing(live):
    rig, ser, _ = live
    rig.start()
    ser.feed(words(0, 50))
    t0 = time.monotonic()
    cur, bits = rig.collect(0.002, grace_s=0.05)
    assert len(cur) == len(bits) == 50
    assert time.monotonic() - t0 < 1.0


def test_collect_without_start_raises(live):
    rig, _, _ = live
    with pytest.raises(RuntimeError, match="start"):
        rig.collect(0.001)
```

- [ ] **Step 2: Run the tests and confirm they fail**

Run: `uv run pytest tests/test_ppk2.py -q`
Expected: a collection error, `ImportError: cannot import name 'Block' from 'rig.backends'`, because neither `Block` nor `MeterError` exists yet.

- [ ] **Step 3: Rewrite `rig/backends.py`**

Complete new content:

```python
"""Device layer behind an interface (spec §7): real hardware or a fake."""
from __future__ import annotations

import dataclasses
import pathlib
from typing import TYPE_CHECKING, Protocol

import numpy as np

from .registry import RigEntry

if TYPE_CHECKING:                        # no import cycle, no runtime dependency on the reader
    from .uart import UartLine


class FlashError(RuntimeError):
    pass


class MeterError(RuntimeError):
    """The meter stopped delivering (its fetch thread died); the job takes the error path."""


@dataclasses.dataclass(frozen=True)
class Block:
    """One raw meter read, decoded. Equal-length arrays, equidistant with DT_S."""

    current_uA: np.ndarray   # float32
    bits: np.ndarray         # uint8, bit n = signal n
    t_read: float            # time.monotonic() right after the raw read
    n_total: int             # cumulative samples since start(), including this block


class Meter(Protocol):
    def __enter__(self) -> "Meter": ...
    def __exit__(self, *exc) -> None: ...
    def power_on(self) -> None: ...
    def power_off(self) -> None: ...
    def start(self) -> None: ...
    def poll(self) -> list[Block]: ...     # non-blocking; raises MeterError if the fetch thread died
    def stop(self) -> None: ...            # discards undelivered data
    def collect(self, seconds: float) -> tuple[np.ndarray, np.ndarray]: ...   # hand tools


class Flasher(Protocol):
    def detect(self) -> str: ...
    def program(self, elf: pathlib.Path) -> None: ...


class UartSource(Protocol):
    def __enter__(self) -> "UartSource": ...
    def __exit__(self, *exc) -> None: ...
    def drain(self) -> None: ...
    def start(self) -> None: ...             # once per job
    def poll(self) -> list[UartLine]: ...    # raises if the reader thread failed
    def stop(self) -> list[UartLine]: ...    # remaining lines; joins the thread


class Backend(Protocol):
    name: str

    def health(self, entry: RigEntry) -> str | None: ...
    def force_off(self, entry: RigEntry) -> None: ...
    def meter(self, entry: RigEntry) -> Meter: ...
    def flasher(self, entry: RigEntry) -> Flasher: ...
    def uart(self, entry: RigEntry) -> UartSource: ...


def get_backend(entry: RigEntry) -> Backend:
    if entry.backend == "fake":
        from .fake import FakeBackend
        return FakeBackend()
    from .hw import Ppk2Backend          # imports ppk2_api/pyserial lazily
    return Ppk2Backend()
```

`Flasher` is left unchanged because Task 7 changes its signature. The Protocols are not checked at runtime, so they add no new import or attribute failure in `rig/run.py` or `rig/fake.py`. Tasks 6 and 7 move those two files over to the new interfaces.

- [ ] **Step 4: Rewrite `rig/ppk2.py`**

Complete new content:

```python
"""Duenner Wrapper um ppk2-api mit den Sicherheitsregeln dieses Rigs.

Regel 1: Der PPK2-Ausgang startet IMMER aus und wird nur explizit
eingeschaltet; der Context-Manager schaltet ihn auf jedem Pfad wieder ab.

Sampling (Spec §6, §7.1): ein eigener Fetch-Thread liest roh mit
PPK2_API.get_data() und stempelt jeden nicht-leeren Read sofort mit
time.monotonic(); poll() dekodiert im aufrufenden Thread. PPK_Fetch aus
PPK2_MP wird bewusst NICHT benutzt: er gibt Daten nur in 0,1-s-Bloecken
ohne Zeitstempel heraus und verwirft still alles, was aelter als 10 s ist.
"""
from __future__ import annotations

import contextlib
import logging
import queue
import threading
import time

import numpy as np
from ppk2_api.ppk2_api import PPK2_API, PPK2_MP

from . import devices
from .backends import Block, MeterError
from .signals import DT_S, SAMPLE_RATE_HZ, channel, edges, energy_mJ  # noqa: F401  (re-exported for drift.py / smoke_ppk2.py)

log = logging.getLogger(__name__)

SAMPLE_BYTES = 4          # ein PPK2-Sample: 32 Bit little endian (ADC, Range, Logic)
FETCH_IDLE_S = 0.001      # Pause des Fetch-Threads nach einem leeren Read
JOIN_S = 2.0              # Obergrenze fuer das Beenden des Fetch-Threads


class _PPK2(PPK2_MP):
    """PPK2_MP ohne Destruktor.

    PPK2_MP.__del__ ruft stop_measuring() auf, was auf den seriellen Port
    schreibt. Laeuft der Destruktor nach unserem close(), schreibt er auf einen
    geschlossenen Port und die Bibliothek loggt einen Fehler auf den
    root-Logger. In einem Messrig ist so eine Meldung schaedlich: sie sieht aus
    wie ein echter Fehler und kann einen verdecken. Der Abbau gehoert
    vollstaendig in Ppk2Rig.close(), das ihn deterministisch und in der
    richtigen Reihenfolge macht.
    """

    def __del__(self):
        pass


class Ppk2Rig:
    """Source-Meter-Betrieb mit garantiert abgeschaltetem Ausgang beim Start."""

    def __init__(self, port: str | None = None, vdd_mv: int = 3300):
        self.port = port or devices.find_ppk2()
        self.vdd_mv = vdd_mv
        self.dev: PPK2_MP | None = None
        self._output_on = False
        # Fetch-Thread (start() .. stop()): er liest nur Bytes; Dekodieren,
        # Ausrichten und Zaehlen passieren in poll() im Thread des Aufrufers.
        self._q: queue.Queue[tuple[float, bytes]] = queue.Queue()
        self._quit = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None
        self._carry = b""                 # angefangenes Sample aus dem letzten Read
        self._n_total = 0                 # dekodierte Samples seit start()

    # -- Lebenszyklus ----------------------------------------------------

    def open(self) -> "Ppk2Rig":
        self.dev = _PPK2(self.port, timeout=1, write_timeout=1, exclusive=True)
        try:
            self._drain()
            # Regel 1 zuerst: das DUT kann aus einer abgebrochenen Sitzung noch
            # versorgt sein. Alles danach (Kalibrierdaten!) darf scheitern, ohne
            # dass es angeschaltet bleibt.
            self.dev.toggle_DUT_power("OFF")
            self._output_on = False
            self._read_modifiers()            # Kalibrierdaten aus dem Geraet holen
            self.dev.use_source_meter()       # Topologie-Entscheidung: Source Meter
            self.dev.toggle_DUT_power("OFF")  # Regel 1: nach dem Topologiewechsel erneut
            self._output_on = False
            self.dev.set_source_voltage(self.vdd_mv)
        except BaseException:                 # auch KeyboardInterrupt: kein offener Port,
            self.close()                      # kein versorgtes DUT, kein __exit__ noetig
            raise
        return self

    def _drain(self) -> None:
        """Geraet anhalten und den seriellen Puffer leerraeumen.

        Bricht eine Sitzung ab, ohne stop_measuring() erreicht zu haben,
        streamt der PPK2 weiter Messwerte. Die naechste Sitzung liest diese
        Binaerbytes dann als Metadaten und stirbt an einem UnicodeDecodeError.
        Deshalb: erst stoppen, dann alles wegwerfen, was noch unterwegs ist.
        """
        with contextlib.suppress(Exception):
            PPK2_MP.stop_measuring(self.dev)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            n = self.dev.ser.in_waiting
            if not n:
                break
            self.dev.ser.read(n)
            time.sleep(0.05)
        with contextlib.suppress(Exception):
            self.dev.ser.reset_input_buffer()

    def _read_modifiers(self, attempts: int = 3) -> None:
        """Kalibrierdaten lesen, mit erneutem Leerraeumen bei Muell im Puffer."""
        last = None
        for i in range(attempts):
            try:
                if self.dev.get_modifiers():
                    return
                last = RuntimeError("get_modifiers() lieferte nichts")
            except (UnicodeDecodeError, ValueError) as e:
                last = e
            self._drain()
            time.sleep(0.2)
        raise RuntimeError(
            f"Kalibrierdaten des PPK2 auf {self.port} nicht lesbar "
            f"(nach {attempts} Versuchen): {last}")

    def close(self) -> None:
        if self.dev is None:
            return
        # Reihenfolge zaehlt: erst den eigenen Fetch-Thread beenden (er liest
        # sonst vom gleich geschlossenen Port) und das Sampling anhalten, dann
        # den Ausgang abschalten, dann den Port zu.
        self._stop_fetch()
        with contextlib.suppress(Exception):
            self.dev.stop_measuring()
        try:
            self.dev.toggle_DUT_power("OFF")
        except Exception as e:                # noqa: BLE001 - Abbau laeuft weiter,
            # aber lautlos darf das nicht sein: beim handgestarteten rig-run merkt
            # sonst niemand, dass das DUT versorgt bleibt. _output_on bleibt stehen.
            log.warning("PPK2 output OFF failed: %s -- DUT may still be powered", e)
        else:
            self._output_on = False
        with contextlib.suppress(Exception):
            self.dev.ser.close()
        self.dev = None

    def __enter__(self) -> "Ppk2Rig":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    # -- Ausgang ---------------------------------------------------------

    @property
    def output_on(self) -> bool:
        return self._output_on

    def power_on(self) -> None:
        """NUR nach ausdruecklicher Freigabe des Nutzers aufrufen."""
        self.dev.toggle_DUT_power("ON")
        self._output_on = True

    def power_off(self) -> None:
        self.dev.toggle_DUT_power("OFF")
        self._output_on = False

    # -- Sampling --------------------------------------------------------

    def start(self) -> None:
        """Sampling starten und den eigenen Fetch-Thread anwerfen.

        Bewusst PPK2_API.start_measuring (schreibt nur AVERAGE_START), nicht
        PPK2_MP.start_measuring: das startete PPK_Fetch, der mit unserem
        Thread um denselben Port konkurriert. n_total zaehlt ab hier von 0.
        """
        if self._thread is not None:
            raise RuntimeError("PPK2 sampling already started")
        with contextlib.suppress(Exception):
            self.dev.ser.reset_input_buffer()     # Reste einer frueheren Messung
        self._reset_stream()
        PPK2_API.start_measuring(self.dev)
        self._quit = threading.Event()
        self._thread = threading.Thread(
            target=self._fetch, args=(self.dev, self._q, self._quit),
            name="ppk2-fetch", daemon=True)
        self._thread.start()

    def _fetch(self, dev: PPK2_API, q: queue.Queue, quit_evt: threading.Event) -> None:
        """Fetch-Thread: rohe Reads, gestempelt direkt nach dem Read.

        Die Queue ist unbegrenzt: der Verbraucher pollt alle 20 ms, ein
        Stillstand wird dort erkannt (Spec §5.1). Leere Reads landen nie in
        der Queue. Eine Exception (Port weg, USB getrennt) wird gemerkt und
        von poll() als MeterError gemeldet.
        """
        try:
            while not quit_evt.is_set():
                buf = PPK2_API.get_data(dev)          # ser.read(in_waiting), blockiert nicht
                if buf:
                    q.put((time.monotonic(), buf))
                else:
                    time.sleep(FETCH_IDLE_S)
        except BaseException as e:                    # noqa: BLE001 - poll() meldet ihn
            self._error = e

    def poll(self) -> list[Block]:
        """Alles seit dem letzten Aufruf Gelesene, dekodiert; blockiert nicht.

        Ein Block je rohem Read. Ist der Fetch-Thread gestorben, kommen erst
        die Daten, die er vorher noch gelesen hat; der naechste Aufruf ohne
        neue Daten wirft MeterError. Ohne laufende Messung: [].
        """
        # Den Fehler VOR dem Leeren lesen: was der Thread vor dem Fehler
        # gelesen hat, steckt dann sicher schon in der Queue.
        err = self._error
        blocks: list[Block] = []
        while True:
            try:
                t_read, buf = self._q.get_nowait()
            except queue.Empty:
                break
            block = self._decode(t_read, buf)
            if block is not None:
                blocks.append(block)
        if err is not None and not blocks:
            raise MeterError(f"PPK2 fetch thread died: {err!r}") from err
        return blocks

    def _decode(self, t_read: float, buf: bytes) -> Block | None:
        """Einen Read dekodieren, nur ganze Samples.

        get_samples(b'') erfindet ein Sample aus dem leeren Puffer, und ein Rest
        unter 4 Bytes (mit dem gemerkten Rest der Bibliothek) ergibt ebenfalls
        ein falsches Sample. Deshalb bekommt get_samples nur 4-Byte-ausgerichtete,
        nicht-leere Puffer; ein angefangenes Sample wartet in _carry auf den
        naechsten Read.
        """
        data = self._carry + buf
        n = len(data) - len(data) % SAMPLE_BYTES
        self._carry = data[n:]
        if not n:
            return None
        cur, bits = self.dev.get_samples(data[:n])
        if not cur:
            return None
        self._n_total += len(cur)
        return Block(current_uA=np.asarray(cur, dtype=np.float32),
                     bits=np.asarray(bits, dtype=np.uint8),
                     t_read=t_read, n_total=self._n_total)

    def stop(self) -> None:
        """Sampling anhalten. Noch nicht abgeholte Daten werden verworfen."""
        self._stop_fetch()
        if self.dev is None:
            return
        PPK2_API.stop_measuring(self.dev)
        # Nach AVERAGE_STOP koennen noch Bytes unterwegs sein; start() raeumt
        # den Port vor der naechsten Messung ein zweites Mal leer.
        with contextlib.suppress(Exception):
            self.dev.ser.reset_input_buffer()
        self._reset_stream()

    def _stop_fetch(self) -> None:
        thread = self._thread
        if thread is None:
            return
        self._quit.set()
        thread.join(JOIN_S)
        if thread.is_alive():             # read() mit in_waiting blockiert nicht; nur zur Sicherheit
            log.warning("PPK2 fetch thread did not end within %.0f s", JOIN_S)
        self._thread = None

    def _reset_stream(self) -> None:
        """Queue, Ausrichtung, Zaehler und Fehler einer Messung verwerfen."""
        self._q = queue.Queue()
        self._carry = b""
        self._n_total = 0
        self._error = None
        # Der Dekoder der Bibliothek merkt sich ein angefangenes Sample; ein
        # Rest aus der letzten Messung verschoebe jedes folgende Sample.
        self.dev.remainder = {"sequence": b"", "len": 0}

    def collect(self, seconds: float,
                grace_s: float = 1.0) -> tuple[np.ndarray, np.ndarray]:
        """Sammelt `seconds` Messzeit und liefert (strom_uA, digital_bits).

        Setzt ein laufendes Sampling voraus (start()); fuer die Handwerkzeuge
        smoke_ppk2.py und drift.py. rig-run benutzt poll().

        Gezaehlt wird in Samples, nicht nach Wanduhr: Daten kommen in Reads
        unterschiedlicher Groesse, ein Abbruch nach Wanduhr verloere
        systematisch den noch nicht abgeholten Rest.

        `grace_s` begrenzt die Wartezeit, falls das Geraet wirklich Samples
        verliert; dann kommt eben ein kuerzeres Array zurueck, statt dass der
        Aufruf haengt.

        digital_bits ist ein uint8-Array; Bit n entspricht PPK2-Logic-Kanal Dn.
        Beide Arrays sind gleich lang und aequidistant mit DT_S.
        """
        if self._thread is None:
            raise RuntimeError("collect() needs a running measurement: call start() first")
        target = int(round(seconds * SAMPLE_RATE_HZ))
        cur: list[np.ndarray] = []
        bits: list[np.ndarray] = []
        n = 0
        deadline = time.monotonic() + seconds + grace_s
        while n < target and time.monotonic() < deadline:
            blocks = self.poll()
            for b in blocks:
                cur.append(b.current_uA)
                bits.append(b.bits)
                n += len(b.current_uA)
            if not blocks:
                time.sleep(0.002)
        if not cur:
            return np.zeros(0, dtype=float), np.zeros(0, dtype=np.uint8)
        # Auf die angeforderte Fensterlaenge kuerzen: der letzte Block laeuft
        # in der Regel darueber hinaus, und ein exaktes Fenster ist fuer die
        # Integrale sauberer als ein zufaellig langes.
        return (np.concatenate(cur)[:target].astype(float),
                np.concatenate(bits)[:target])
```

- [ ] **Step 5: Run the tests and confirm they pass**

Run: `uv run pytest tests/test_ppk2.py tests/test_hw.py -q`
Expected: `17 passed` in under 2 s. That is 14 tests in `test_ppk2.py` and 3 in `test_hw.py`.

Run: `uv run pytest -q`
Expected: no new failures beyond those already present when Tasks 1 and 2 finished. The full suite is not green at this point. These files were already red after Tasks 1 and 2, and Tasks 6 and 7 bring them back:
- `tests/test_run.py`
- `tests/test_daemon.py`
- `tests/test_e2e_fake.py`
- `tests/test_fake.py`
- `tests/test_rig_marker_host.py`
- `tests/test_selftest.py`
- `tests/test_ctl.py`
- `tests/test_capture.py`
- `tests/test_profiles.py`
- the known `tests/test_version.py::test_describe_uses_git_describe_when_present`

To check, compare the failing test IDs against a run on the Task-2 commit, for example `uv run pytest -q -rf | grep FAILED`. Every failing ID after this task must already have failed at the Task-2 commit. Every file outside the list above must pass, and that includes `tests/test_ppk2.py`, `tests/test_hw.py` and `tests/test_signals.py`.

- [ ] **Step 6: Commit**

```bash
git add rig/ppk2.py rig/backends.py tests/test_ppk2.py
git commit -m "ppk2: own fetch thread with stamped raw reads, Block/MeterError, poll()

Ppk2Rig no longer uses PPK2_MP's PPK_Fetch (0.1 s chunks, silent drop of
data older than 10 s, no timestamps). A daemon thread reads PPK2_API.get_data
raw, stamps each non-empty read with time.monotonic() and queues it; poll()
decodes only whole, non-empty samples via get_samples and returns Blocks with
cumulative n_total; a dead fetch thread surfaces as MeterError after its data.
stop() discards undelivered data; close() stops the thread before the port.
collect() is rebuilt on poll() for the hand tools. Meter/UartSource protocols
follow spec section 7 (read_for removed).

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

**Notes for reviewer:**
- **What was actually tested:**
  - I ran the three files above in a scratch copy of the repo without Tasks 1 and 2, using the project venv. `tests/test_ppk2.py` plus `tests/test_hw.py` gave 17 passed in 0.8 s. `tests/test_ppk2.py` on its own passed 15 times in a row.
  - The 322 passes I saw in the rest of the suite came from that copy without Tasks 1 and 2. They do not show the state after Task 2, so Step 5 now asks only for no new failures against the Task-2 commit.
  - I did not run the suite on the real checkout. The list of files that are red after Task 2 comes from the plan review and was not run by me.
- **`rig/run.py` and `rig/fake.py` still call the old interface.** Before Tasks 6 and 7 they still call `read_for` and `collect()`. This task does not claim that `rig-run` works end to end in this state. It only adds no new import errors, because the Protocols are not checked at runtime.
- **Samples are aligned before decoding.** `get_samples()` also breaks on reads that are not empty. If the library's stored remainder plus a new read is under 4 bytes, it decodes the short word as a sample and stores a negative remainder length. `_decode()` therefore keeps its own `_carry` and passes only whole 4-byte samples, which is stricter than just skipping empty buffers. The tests cover reads of 2, 797 and 1 bytes.
- **How `poll()` behaves:**
  - It returns `[]` before `start()` and after `stop()`.
  - After the fetch thread dies, it first returns the data already read. The next call with no new data raises `MeterError`, chained from the original exception.
  - `stop()` clears a stored error.
- **The port is flushed twice.** `stop()` calls `reset_input_buffer()` after `AVERAGE_STOP`, and `start()` calls it again before `AVERAGE_START`. Both also reset `dev.remainder`.
- **`collect()` changes in two ways:**
  - It raises `RuntimeError` if `start()` was not called. Before, it returned empty arrays without an error. Every caller already calls `start()` first.
  - It still returns float64 current, but the values now pass through float32 in `Block`. That changes them by about 1e-7 relative.
- **Serial port access from two threads:** the fetch thread reads while the main thread writes (`power_on` after `start()`). On POSIX, pyserial is normally safe with one reader and one writer, but this still needs a check on real hardware (§12.2).
- **Errors the library hides:**
  - `PPK2_API._write_serial` swallows write errors, so a failed `AVERAGE_START` or `AVERAGE_STOP` never raises. Only the stall detector in Task 7 (`STALL_S`) would catch a meter that never starts.
  - `_handle_raw_data` can drop a sample ("Measurement outside of range!"), which would shift `n_total` against the real stream. This is not handled here.
- **CPU load:** `get_samples` is pure Python. Decoding about 100k samples/s in the poll thread costs the same as the old `collect()` did. Load over a run of 1 h or more needs checking on hardware (§12.2).
- **`FETCH_IDLE_S` (1 ms) sets how fine `t_read` can be.** It is a private module constant and not in the shared constant list.
- **Task 6 must update `FakeMeter`:** it needs `poll()` returning `Block` and the `start`/`stop` behaviour described above.

---

### Task 4: Offset estimator + trace files (`rig/sync.py`, `rig/trace.py`)

Spec: §5.3 "Robust traces", §6 "Mapping" (estimator only; pending-cut logic is Task 7), §8 trace files. New files only. No existing test is touched or broken.

**Files:**
- Create: `rig/sync.py`
- Create: `rig/trace.py`
- Test: `tests/test_sync.py`
- Test: `tests/test_trace.py`

**Interfaces:**
- Consumes: nothing from other tasks. Uses numpy (`numpy.lib.format.read_magic`, `read_array_header_1_0`, `read_array_header_2_0`, `MAGIC_PREFIX`).
- Produces (exactly as in the Shared interface contract):
  ```python
  # rig/sync.py
  class OffsetEstimator:
      def __init__(self, dt_s: float = 1e-5, window_s: float = 2.0)
      def add(self, t_read: float, n_total: int) -> None
      def ready(self, t_event: float) -> bool
      def offset(self, t_event: float) -> float
      def spread(self, t_event: float) -> float
      def sample_at(self, t_event: float, tx_s: float = 0.0) -> int
  def tx_time_s(line: str, baud: int = 115200) -> float
  # rig/trace.py
  TRACE_FILES = ("trace_current_uA.npy", "trace_bits.npy")
  class TraceWriter:
      def __init__(self, res_dir: Path); n: int
      def append(self, cur: np.ndarray, bits: np.ndarray) -> None
      def truncate(self, n: int) -> None
      def close(self) -> None
  def open_trace(res_dir: Path) -> tuple[np.ndarray, np.ndarray, list[str]]
  ```
  Additional public names (not in the contract, consumed by nobody yet): `rig.trace.HEADER_LEN = 128`, `rig.trace.MAX_SAMPLES = 10**12 - 1`, `rig.sync.UART_FRAME_BITS = 10`.
- Error behaviour Task 7 relies on:
  - `OffsetEstimator.offset/spread/sample_at` raise `ValueError("no meter read within ±… s …")` when the window has no reads.
  - `OffsetEstimator.add` raises `ValueError` if the stamp or the count goes backwards.
  - `TraceWriter.append/truncate` raise `ValueError` after `close()` or after an earlier write failure. An `OSError` (ENOSPC) from `append` propagates unchanged.

- [ ] **Step 1: Write the failing estimator tests**

Create `tests/test_sync.py`:

```python
import numpy as np
import pytest

from rig.sync import OffsetEstimator, tx_time_s

DT = 1e-5
O_TRUE = 100.0          # monotonic time of sample 0


def _stream(est, rng, t_from, t_to, lat_min, lat_max, lost=0, o_true=O_TRUE):
    """Raw reads every 1..20 ms; each read holds the samples acquired up to
    t - latency (latency uniform in [lat_min, lat_max]). `lost` samples were
    dropped before t_from. A read whose latency jumped up delivers nothing new
    (the count never goes backwards). Returns the latencies used."""
    t, lats, last = t_from, [], 0
    while t < t_to:
        lat = rng.uniform(lat_min, lat_max)
        last = max(last, int(np.floor((t - lat - o_true) / DT)) - lost)
        est.add(t, last)
        lats.append((t, lat))
        t += rng.uniform(0.001, 0.020)
    return lats


def test_offset_is_upper_bound_within_min_latency_plus_dt():
    rng = np.random.default_rng(1)
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    lats = _stream(est, rng, O_TRUE + 1.0, O_TRUE + 10.0, 0.0005, 0.030)
    t_e = O_TRUE + 5.0
    lat_min = min(lat for t, lat in lats if abs(t - t_e) <= 2.0)
    o = est.offset(t_e)
    assert o >= O_TRUE                              # never earlier than the truth
    assert o - O_TRUE <= lat_min + DT + 1e-9
    assert 0 < est.spread(t_e) <= 0.030 + DT


def test_sample_at_maps_event_to_its_sample():
    rng = np.random.default_rng(2)
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    lats = _stream(est, rng, O_TRUE + 0.5, O_TRUE + 8.0, 0.0002, 0.010)
    s_true = 400_000                                # the DUT called rig_measure_start() here
    tx = tx_time_s("!rig,start")
    t_e = O_TRUE + s_true * DT + tx                 # last byte received, no CDC latency
    lat_min = min(lat for t, lat in lats if abs(t - t_e) <= 2.0)
    s = est.sample_at(t_e, tx)
    # early by the smallest read latency in the window (+ one sample of rounding)
    assert s_true - (lat_min + DT) / DT - 1 <= s <= s_true
    assert s_true - s < 0.001 / DT                  # well under a millisecond here


def test_event_sample_ahead_of_samples_received():
    """The pending-cut case: the line arrives before the samples of its moment
    were read, so the mapped index is beyond n_total of the last read."""
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    lat = 0.120                                     # fake backend's delivery lag
    for k in range(100):
        t = O_TRUE + 1.0 + k * 0.1
        est.add(t, round((t - lat - O_TRUE) / DT))
    t_e = O_TRUE + 5.05
    n_at_arrival = round((O_TRUE + 5.0 - lat - O_TRUE) / DT)    # last read before t_e
    s = est.sample_at(t_e)
    assert s == round((t_e - lat - O_TRUE) / DT)    # constant latency is not removable
    assert s > n_at_arrival


def test_exact_when_a_read_has_no_latency():
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    for k in range(50):
        t = O_TRUE + 1.0 + k * 0.01
        est.add(t, round((t - O_TRUE) / DT) - (0 if k == 20 else 300))
    assert est.offset(O_TRUE + 1.2) == pytest.approx(O_TRUE, abs=1e-9)
    assert est.sample_at(O_TRUE + 1.25) == 125_000


def test_lost_samples_raise_the_offset_after_the_gap():
    rng = np.random.default_rng(3)
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    _stream(est, rng, O_TRUE + 1.0, O_TRUE + 6.0, 0.0005, 0.002)
    _stream(est, rng, O_TRUE + 6.02, O_TRUE + 12.0, 0.0005, 0.002, lost=500)   # 5 ms lost
    gap = est.offset(O_TRUE + 10.0) - est.offset(O_TRUE + 3.0)
    assert gap == pytest.approx(0.005, abs=0.0015)


def test_window_bounds_the_reads_used():
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    est.add(O_TRUE + 1.0, round(1.0 / DT))          # o_k = O_TRUE (exact read)
    est.add(O_TRUE + 4.0, round(3.99 / DT))         # o_k = O_TRUE + 10 ms
    assert est.offset(O_TRUE + 5.0) == pytest.approx(O_TRUE + 0.01)   # first read outside
    assert est.offset(O_TRUE + 3.0) == pytest.approx(O_TRUE)          # both inside
    assert est.spread(O_TRUE + 3.0) == pytest.approx(0.01)
    with pytest.raises(ValueError, match="no meter read"):
        est.offset(O_TRUE + 7.0)


def test_ready_needs_a_read_at_or_after_the_event():
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    assert not est.ready(1.0)
    est.add(0.5, 0)
    assert not est.ready(1.0)
    est.add(1.0, 1000)
    assert est.ready(1.0)
    assert est.ready(0.2)


def test_old_reads_are_pruned():
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    for k in range(2001):
        t = O_TRUE + k * 0.01                       # 20 s of reads
        est.add(t, round((t - O_TRUE) / DT))
    assert len(est._reads) <= 4 * 2.0 / 0.01 + 1    # 4 windows retained
    assert est.offset(O_TRUE + 19.0) == pytest.approx(O_TRUE)
    with pytest.raises(ValueError):
        est.offset(O_TRUE + 5.0)                    # its reads are gone


def test_add_rejects_time_or_count_going_backwards():
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    est.add(2.0, 100)
    est.add(2.0, 100)                               # equal stamps are fine
    with pytest.raises(ValueError, match="stamp"):
        est.add(1.9, 200)
    with pytest.raises(ValueError, match="count"):
        est.add(2.1, 50)


def test_tx_time_counts_crlf_framing():
    assert tx_time_s("!rig,start") == pytest.approx((10 + 4) * 10 / 115200)
    assert tx_time_s("!rig,end", baud=9600) == pytest.approx((8 + 4) * 10 / 9600)
```

- [ ] **Step 2: Run the tests and confirm they fail**

Run: `uv run pytest tests/test_sync.py -q`
Expected: a collection error, not a test failure: `ERROR tests/test_sync.py` with `ModuleNotFoundError: No module named 'rig.sync'`.

- [ ] **Step 3: Implement `rig/sync.py`**

Create `rig/sync.py`:

```python
"""Map host monotonic times (UART receive stamps, t_on) to PPK2 sample indices
(spec §6).

The PPK2 has no per-sample timestamp. For every raw read k the host knows its
monotonic stamp t_k (taken right after the read) and the cumulative sample
count N_k after it. Every sample was acquired before it was read, so
o_k = t_k - N_k * dt is an upper bound of the stream's start offset (the
monotonic time of sample 0). The lower envelope min(o_k) over a window around
an event is the estimate; its error is the smallest read latency in the window
(one-sided, early) plus read granularity.
"""
from __future__ import annotations

from collections import deque

# Reads older than this many windows behind the newest read are dropped. An
# event is mapped within a few seconds of its arrival (its own ±window plus the
# CUT_WAIT_S = 1 s bound), so 4 windows (8 s at the default) keep every read a
# pending cut can still ask for, while the deque stays bounded on a 4 h span.
_RETAIN_WINDOWS = 4

UART_FRAME_BITS = 10              # 8N1: start + 8 data + stop


class OffsetEstimator:
    def __init__(self, dt_s: float = 1e-5, window_s: float = 2.0):      # 1e-5 = signals.DT_S
        if dt_s <= 0 or window_s <= 0:
            raise ValueError("dt_s and window_s must be > 0")
        self.dt_s = dt_s
        self.window_s = window_s
        self._reads: deque[tuple[float, float]] = deque()    # (t_k, o_k)
        self._last_n = 0

    def add(self, t_read: float, n_total: int) -> None:
        """One raw meter read: its monotonic stamp and the cumulative sample
        count after it. Stamps and counts never go backwards."""
        if self._reads and t_read < self._reads[-1][0]:
            raise ValueError(f"meter read stamp went backwards: {t_read} < {self._reads[-1][0]}")
        if n_total < self._last_n:
            raise ValueError(f"meter sample count went backwards: {n_total} < {self._last_n}")
        self._last_n = n_total
        self._reads.append((t_read, t_read - n_total * self.dt_s))
        horizon = t_read - _RETAIN_WINDOWS * self.window_s
        while self._reads[0][0] < horizon:
            self._reads.popleft()

    def ready(self, t_event: float) -> bool:
        """A read stamped at or after the event exists, so samples acquired
        after the event constrain the estimate."""
        return bool(self._reads) and self._reads[-1][0] >= t_event

    def _window(self, t_event: float) -> list[float]:
        lo, hi = t_event - self.window_s, t_event + self.window_s
        offs = [o for t, o in self._reads if lo <= t <= hi]
        if not offs:
            raise ValueError(f"no meter read within ±{self.window_s} s of t={t_event:.3f} "
                             f"(meter stalled, or the event is older than the retained reads)")
        return offs

    def offset(self, t_event: float) -> float:
        """Monotonic time of sample 0, estimated from the reads around t_event."""
        return min(self._window(t_event))

    def spread(self, t_event: float) -> float:
        """max - min of o_k in the window: read latency jitter plus any lost
        samples. Diagnostic only."""
        offs = self._window(t_event)
        return max(offs) - min(offs)

    def sample_at(self, t_event: float, tx_s: float = 0.0) -> int:
        """Stream index of the sample taken when the event happened on the
        DUT: the receive stamp minus the line's transmission time tx_s. May be
        negative or beyond the samples received so far; the caller clamps."""
        return round((t_event - tx_s - self.offset(t_event)) / self.dt_s)


def tx_time_s(line: str, baud: int = 115200) -> float:
    """Time on the wire of a control record: the line plus its leading and
    trailing CRLF, 10 bit times per byte. The reader stamps the line when its
    last byte arrived, the DUT called the API before the first."""
    return (len(line.encode("utf-8", "replace")) + 4) * UART_FRAME_BITS / baud
```

- [ ] **Step 4: Run the estimator tests and confirm they pass**

Run: `uv run pytest tests/test_sync.py -q`
Expected: `10 passed`.

- [ ] **Step 5: Write the failing trace tests**

Create `tests/test_trace.py`:

```python
import pathlib
import subprocess
import sys

import numpy as np
import pytest
from numpy.lib import format as npy_format

from rig.trace import HEADER_LEN, TRACE_FILES, TraceWriter, _header, open_trace

REPO = pathlib.Path(__file__).resolve().parents[1]


def _blocks(seed=0, sizes=(1000, 1, 2500, 7)):
    rng = np.random.default_rng(seed)
    return [(rng.uniform(0, 5e4, k).astype(np.float32),
             rng.integers(0, 256, k, dtype=np.uint8)) for k in sizes]


def _header_len(path):
    with path.open("rb") as fh:
        npy_format.read_magic(fh)
        npy_format.read_array_header_1_0(fh)
        return fh.tell()


def test_header_has_fixed_length_up_to_12_digits():
    for dt in (np.dtype("<f4"), np.dtype("|u1")):
        assert len(_header(dt, 0)) == len(_header(dt, 10**12 - 1)) == HEADER_LEN
    with pytest.raises(ValueError):
        _header(np.dtype("<f4"), 10**12)


def test_new_writer_files_are_valid_empty_arrays(tmp_path):
    w = TraceWriter(tmp_path)
    for name, dt in zip(TRACE_FILES, ("<f4", "|u1")):
        p = tmp_path / name
        assert p.stat().st_size == HEADER_LEN
        a = np.load(p)
        assert a.shape == (0,) and a.dtype == np.dtype(dt)
    w.close()


def test_close_rewrites_header_and_np_load_matches(tmp_path):
    blocks = _blocks()
    w = TraceWriter(tmp_path)
    for c, b in blocks:
        w.append(c, b)
    assert w.n == 3508
    w.close()
    cur = np.load(tmp_path / TRACE_FILES[0])
    bits = np.load(tmp_path / TRACE_FILES[1])
    np.testing.assert_array_equal(cur, np.concatenate([c for c, _ in blocks]))
    np.testing.assert_array_equal(bits, np.concatenate([b for _, b in blocks]))
    assert cur.dtype == np.float32 and bits.dtype == np.uint8
    for name in TRACE_FILES:
        assert _header_len(tmp_path / name) == HEADER_LEN
    assert (tmp_path / TRACE_FILES[0]).stat().st_size == HEADER_LEN + 4 * 3508
    c2, b2, notes = open_trace(tmp_path)
    assert notes == []
    np.testing.assert_array_equal(c2, cur)
    np.testing.assert_array_equal(b2, bits)


def test_append_converts_dtypes(tmp_path):
    w = TraceWriter(tmp_path)
    w.append(np.array([1.5, 2.5]), np.array([3, 255]))     # float64, int64
    w.close()
    assert np.load(tmp_path / TRACE_FILES[0]).tolist() == [1.5, 2.5]
    assert np.load(tmp_path / TRACE_FILES[1]).tolist() == [3, 255]


def test_append_rejects_length_mismatch_without_writing(tmp_path):
    w = TraceWriter(tmp_path)
    with pytest.raises(ValueError, match="differ"):
        w.append(np.zeros(3, np.float32), np.zeros(2, np.uint8))
    assert w.n == 0
    assert (tmp_path / TRACE_FILES[0]).stat().st_size == HEADER_LEN
    w.close()


def test_truncate_then_append(tmp_path):
    (c1, b1), (c2, b2) = _blocks(sizes=(1000, 100))
    w = TraceWriter(tmp_path)
    w.append(c1, b1)
    w.truncate(600)
    assert w.n == 600
    w.append(c2, b2)
    w.close()
    np.testing.assert_array_equal(np.load(tmp_path / TRACE_FILES[0]),
                                  np.concatenate([c1[:600], c2]))
    np.testing.assert_array_equal(np.load(tmp_path / TRACE_FILES[1]),
                                  np.concatenate([b1[:600], b2]))


def test_truncate_bounds(tmp_path):
    w = TraceWriter(tmp_path)
    w.append(np.zeros(10, np.float32), np.zeros(10, np.uint8))
    with pytest.raises(ValueError):
        w.truncate(11)
    with pytest.raises(ValueError):
        w.truncate(-1)
    w.truncate(0)
    w.close()
    assert np.load(tmp_path / TRACE_FILES[0]).shape == (0,)
    c, b, notes = open_trace(tmp_path)
    assert len(c) == len(b) == 0 and notes == []


def test_close_is_idempotent_and_final(tmp_path):
    w = TraceWriter(tmp_path)
    w.append(np.ones(5, np.float32), np.ones(5, np.uint8))
    w.close()
    w.close()
    with pytest.raises(ValueError, match="closed"):
        w.append(np.ones(1, np.float32), np.ones(1, np.uint8))
    with pytest.raises(ValueError, match="closed"):
        w.truncate(0)
    assert np.load(tmp_path / TRACE_FILES[0]).shape == (5,)


def test_failed_write_poisons_writer_and_close_cuts_back(tmp_path):
    """ENOSPC on the bits file after the current block went out: n stays at the
    last complete block, close() drops the half-written one."""
    w = TraceWriter(tmp_path)
    w.append(np.ones(10, np.float32), np.ones(10, np.uint8))

    class Full:
        def __init__(self, fh):
            self.fh = fh

        def write(self, data):
            raise OSError(28, "No space left on device")

        def __getattr__(self, name):
            return getattr(self.fh, name)

    w._files[1] = Full(w._files[1])
    with pytest.raises(OSError):
        w.append(np.full(4, 2, np.float32), np.full(4, 2, np.uint8))
    assert w.n == 10
    with pytest.raises(ValueError, match="failed earlier"):
        w.append(np.ones(1, np.float32), np.ones(1, np.uint8))
    w._files[1] = w._files[1].fh
    w.close()
    cur = np.load(tmp_path / TRACE_FILES[0])
    assert cur.tolist() == [1.0] * 10
    assert np.load(tmp_path / TRACE_FILES[1]).shape == (10,)


def test_unclosed_trace_is_readable_by_size(tmp_path):
    blocks = _blocks(seed=4)
    w = TraceWriter(tmp_path)
    for c, b in blocks:
        w.append(c, b)
    # no close(): header still says 0 samples
    cur, bits, notes = open_trace(tmp_path)
    np.testing.assert_array_equal(cur, np.concatenate([c for c, _ in blocks]))
    np.testing.assert_array_equal(bits, np.concatenate([b for _, b in blocks]))
    assert len(notes) == 2
    assert all("header says 0 samples, file holds 3508" in n for n in notes)
    with pytest.raises(ValueError):
        cur[0] = 1.0                                         # read-only memmap
    w.close()


def test_readable_after_sigkill(tmp_path):
    """A real SIGKILL between appends: nothing but the OS has the data."""
    code = (
        "import os, signal, sys, numpy as np\n"
        "from rig.trace import TraceWriter\n"
        "w = TraceWriter(sys.argv[1])\n"
        "for k in range(3):\n"
        "    w.append(np.arange(1000, dtype=np.float32) + k * 1000,\n"
        "             np.full(1000, k, np.uint8))\n"
        "os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code, str(tmp_path)], cwd=REPO, timeout=60)
    assert proc.returncode == -9
    cur, bits, notes = open_trace(tmp_path)
    np.testing.assert_array_equal(cur, np.arange(3000, dtype=np.float32))
    np.testing.assert_array_equal(bits, np.repeat(np.arange(3, dtype=np.uint8), 1000))
    assert any("header says 0 samples" in n for n in notes)


def test_open_trace_uses_shorter_file_and_notes_stray_bytes(tmp_path):
    w = TraceWriter(tmp_path)
    w.append(np.arange(100, dtype=np.float32), np.arange(100, dtype=np.uint8))
    w.close()
    with (tmp_path / TRACE_FILES[0]).open("ab") as fh:     # half a float, as a kill mid-write
        fh.write(b"\x00\x00")
    with (tmp_path / TRACE_FILES[1]).open("ab") as fh:     # 5 extra bits samples
        fh.write(bytes(5))
    cur, bits, notes = open_trace(tmp_path)
    assert len(cur) == len(bits) == 100
    assert any("trace_current_uA.npy" in n and "2 stray bytes" in n for n in notes)
    assert any("trace_bits.npy: header says 100 samples, file holds 105" in n for n in notes)
    assert any("length mismatch" in n and "using 100" in n for n in notes)


def test_open_trace_rejects_foreign_dtype(tmp_path):
    np.save(tmp_path / TRACE_FILES[0], np.zeros(4, np.float64))
    np.save(tmp_path / TRACE_FILES[1], np.zeros(4, np.uint8))
    with pytest.raises(ValueError, match="<f4"):
        open_trace(tmp_path)


def test_open_trace_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        open_trace(tmp_path)
```

- [ ] **Step 6: Run the trace tests and confirm they fail**

Run: `uv run pytest tests/test_trace.py -q`
Expected: a collection error: `ERROR tests/test_trace.py` with `ModuleNotFoundError: No module named 'rig.trace'`.

- [ ] **Step 7: Implement `rig/trace.py`**

Create `rig/trace.py`:

```python
"""Span trace streamed to disk as two .npy files (spec §5.3, §8).

The writer starts each file with a fixed-length .npy v1.0 header (shape
(0,)), appends raw samples and rewrites the header with the final length on
close(). The header never changes size, so the rewrite is a plain overwrite
in place. A process killed before close() leaves files whose header still says
0 samples; open_trace() therefore takes the length from the file size, not
from the header.
"""
from __future__ import annotations

import os
import pathlib

import numpy as np
from numpy.lib import format as npy_format

TRACE_FILES = ("trace_current_uA.npy", "trace_bits.npy")
_DTYPES = (np.dtype("<f4"), np.dtype("|u1"))

# magic (6) + version (2) + header length (2) + dict, padded with spaces and a
# final newline to a multiple of 64 bytes as numpy writes it. 128 bytes hold
# the dict with a 12-digit length; a 4 h span is 1.44e9 samples (10 digits).
HEADER_LEN = 128
MAX_SAMPLES = 10**12 - 1


def _header(dtype: np.dtype, n: int) -> bytes:
    if not 0 <= n <= MAX_SAMPLES:
        raise ValueError(f"trace length {n} does not fit the fixed .npy header")
    d = "{'descr': %r, 'fortran_order': False, 'shape': (%d,), }" % (dtype.str, n)
    body = d.encode("latin1")
    pad = HEADER_LEN - len(npy_format.MAGIC_PREFIX) - 2 - 2 - len(body) - 1
    hdr = (npy_format.MAGIC_PREFIX + bytes([1, 0])
           + (HEADER_LEN - 10).to_bytes(2, "little") + body + b" " * pad + b"\n")
    assert len(hdr) == HEADER_LEN
    return hdr


class TraceWriter:
    """Append-only writer for the span. Not thread-safe: rig-run's state
    machine is its only user. Files are unbuffered: every append is in the OS
    when it returns, so a SIGKILL right after still leaves the samples."""

    def __init__(self, res_dir: pathlib.Path):
        self.n = 0
        self._closed = False
        self._failed: BaseException | None = None
        self._files = []
        try:
            for name, dt in zip(TRACE_FILES, _DTYPES):
                fh = (pathlib.Path(res_dir) / name).open("wb", buffering=0)
                self._files.append(fh)
                _write_all(fh, _header(dt, 0))
        except BaseException:
            for fh in self._files:
                fh.close()
            raise

    def _check(self) -> None:
        if self._closed:
            raise ValueError("trace writer is closed")
        if self._failed is not None:
            raise ValueError(f"trace writer failed earlier: {self._failed}")

    def append(self, cur: np.ndarray, bits: np.ndarray) -> None:
        """Append one block. On an OSError (ENOSPC) the writer refuses further
        writes; n stays at the samples completely written to both files and
        close() cuts a half-written block away."""
        self._check()
        c = np.ascontiguousarray(cur, dtype=_DTYPES[0]).reshape(-1)
        b = np.ascontiguousarray(bits, dtype=_DTYPES[1]).reshape(-1)
        if len(c) != len(b):
            raise ValueError(f"current and bits differ in length: {len(c)} != {len(b)}")
        if not len(c):
            return
        if self.n + len(c) > MAX_SAMPLES:
            raise ValueError(f"trace longer than {MAX_SAMPLES} samples")
        try:
            for fh, arr in zip(self._files, (c, b)):
                _write_all(fh, memoryview(arr).cast("B"))
        except BaseException as exc:
            self._failed = exc
            raise
        self.n += len(c)

    def truncate(self, n: int) -> None:
        """Cut the trace back to its first n samples (the end cut)."""
        self._check()
        if not 0 <= n <= self.n:
            raise ValueError(f"cannot truncate a {self.n}-sample trace to {n}")
        try:
            for fh, dt in zip(self._files, _DTYPES):
                fh.truncate(HEADER_LEN + n * dt.itemsize)
                fh.seek(0, os.SEEK_END)        # truncate() does not move the position
        except BaseException as exc:
            self._failed = exc
            raise
        self.n = n

    def close(self) -> None:
        """Cut both files to n and rewrite the headers with the final length.
        Idempotent; both files are closed even if one fails, the first error
        is raised."""
        if self._closed:
            return
        self._closed = True
        first: BaseException | None = None
        for fh, dt in zip(self._files, _DTYPES):
            try:
                fh.truncate(HEADER_LEN + self.n * dt.itemsize)
                fh.seek(0)
                _write_all(fh, _header(dt, self.n))
            except BaseException as exc:
                first = first or exc
            finally:
                try:
                    fh.close()
                except BaseException as exc:
                    first = first or exc
        if first is not None:
            raise first


def _write_all(fh, data) -> None:
    """Unbuffered writes may be short; loop until everything is written."""
    mv = memoryview(data)
    while mv:
        mv = mv[fh.write(mv):]


def _read_one(path: pathlib.Path, want: np.dtype) -> tuple[int, int, int, int]:
    """(header_len, header length in samples, samples by size, stray bytes)."""
    with path.open("rb") as fh:
        version = npy_format.read_magic(fh)
        if version == (1, 0):
            shape, _fortran, dtype = npy_format.read_array_header_1_0(fh)
        elif version == (2, 0):
            shape, _fortran, dtype = npy_format.read_array_header_2_0(fh)
        else:
            raise ValueError(f"{path.name}: unsupported .npy version {version}")
        header_len = fh.tell()
    if dtype != want or len(shape) != 1:
        raise ValueError(f"{path.name}: expected a 1-D {want.str} array, "
                         f"header says {dtype.str} {shape}")
    data = path.stat().st_size - header_len
    return header_len, shape[0], data // want.itemsize, data % want.itemsize


def open_trace(res_dir: pathlib.Path) -> tuple[np.ndarray, np.ndarray, list[str]]:
    """Read-only memmaps of current (µA) and bits, length taken from the file
    sizes (the shorter file wins), plus notes on anything that disagreed."""
    res_dir = pathlib.Path(res_dir)
    notes: list[str] = []
    info = []
    for name, dt in zip(TRACE_FILES, _DTYPES):
        header_len, n_hdr, n_size, stray = _read_one(res_dir / name, dt)
        if n_hdr != n_size or stray:
            notes.append(f"{name}: header says {n_hdr} samples, file holds {n_size}"
                         + (f" plus {stray} stray bytes" if stray else "")
                         + " (not finalized; process killed?)")
        info.append((header_len, n_size))
    n = min(n_size for _, n_size in info)
    if info[0][1] != info[1][1]:
        notes.append(f"length mismatch: {TRACE_FILES[0]} {info[0][1]} samples, "
                     f"{TRACE_FILES[1]} {info[1][1]}; using {n}")
    arrays = []
    for name, dt, (header_len, _) in zip(TRACE_FILES, _DTYPES, info):
        if n == 0:
            arrays.append(np.empty(0, dtype=dt))     # mmap cannot map zero bytes
        else:
            arrays.append(np.memmap(res_dir / name, dtype=dt, mode="r",
                                    offset=header_len, shape=(n,)))
    return arrays[0], arrays[1], notes
```

- [ ] **Step 8: Run both test files and confirm they pass**

Run: `uv run pytest tests/test_sync.py tests/test_trace.py -q`
Expected: `24 passed` in well under 1 s. The SIGKILL subprocess takes about 0.1 s.

Then run the full suite: `uv run pytest -q`
Expected: the same result as before this task, plus the 24 new tests. The only known failure is `tests/test_version.py::test_describe_uses_git_describe_when_present`, which is pre-existing.

- [ ] **Step 9: Commit**

```bash
git add rig/sync.py rig/trace.py tests/test_sync.py tests/test_trace.py
git commit -m "$(cat <<'EOF'
sync + trace: lower-envelope offset estimator, streamed .npy trace files

OffsetEstimator maps monotonic event stamps to PPK2 sample indices from the
min of t_k - N_k*dt over +-window (spec §6). TraceWriter streams the span to
fixed-header .npy files and rewrites the length on close; open_trace reads
by file size so a killed job leaves a readable trace (spec §5.3, §8).

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
EOF
)"
```

**Notes for reviewer:**
- **Task 7 must store the start offset.** Reads older than `4 × window_s` (8 s) behind the newest read are pruned to keep memory bounded. On any span longer than about 8 s, `offset(t_start)` therefore raises `ValueError` at the end cut. Task 7 has to capture `offset()` and `spread()` when it resolves the start cut, and compute `stream_gap_ms = o_end − o_start` from the stored value.
- **When to resolve a cut is Task 7's decision.** `ready()` is only the contract's minimum (a read stamped at or after the event exists). Reads arriving later in `[t_e, t_e + window]` can only lower the estimate. Whether to resolve at `ready()` or wait longer is up to Task 7; the estimator is correct either way.
- **`offset`, `spread` and `sample_at` raise `ValueError` when the window has no reads.** That means a stalled meter or a pruned event. Task 7 should treat it as an error, or let the stall detection, which fires first, win.
- **`add()` refuses stamps or counts that go backwards.** A broken meter or fake then fails the job loudly instead of producing a silently wrong cut. Task 6's fake must deliver monotonic `t_read` and `n_total`; equal stamps are allowed.
- **The accuracy test bound is the exact one.** The task text says "within max(dt, min latency)". The test asserts `0 ≤ o − o_true ≤ lat_min(window) + dt`, because the floor of the sample count adds up to one `dt` on top of the latency. This is the true bound, not a looser one.
- **"Flush regularly" is met by unbuffered files.** The trace files are opened with `buffering=0`, so every `append` is in the OS when it returns; the real SIGKILL test proves it. The cost is one syscall per file per append, at about 50 appends/s, which is negligible. There is no `fsync`, since the spec covers process kills, not power loss.
- **ENOSPC handling.**
  - The first `OSError` in `append` or `truncate` blocks every later write to the writer.
  - `n` stays at the last block written completely to both files.
  - `close()` truncates both files to `n` before rewriting the headers, which removes a half-written block.
  - `close()` always closes both handles and re-raises the first error.
- **Header format.** The header is hand-written as .npy v1.0, 128 bytes, padded to 64-byte alignment as numpy does it, for up to 12-digit lengths. It was checked against `np.load` and `read_array_header_1_0` on numpy 2.5.2.
- **`open_trace` details.**
  - It accepts v1.0 and v2.0 headers.
  - It rejects any dtype other than `<f4` / `|u1` and anything that is not 1-D, with `ValueError`.
  - A missing file raises `FileNotFoundError`; `rigctl check` (Task 9) turns that into "required file missing".
  - With zero samples it returns plain empty arrays, because mmap cannot map 0 bytes.
- **`tx_time_s` counts UTF-8 bytes**, which equals `len(line)` for the ASCII control words. `"!rig,start"` gives 1.215 ms; the spec says "~1.1 ms".
- **Tests use private names on purpose:** `_header`, `w._files` (ENOSPC injection) and `est._reads` (pruning bound). They are not API.
- **The SIGKILL test needs `rig` to be importable.** It runs `sys.executable -c …` with `cwd` set to the repo root, so `rig` comes from the cwd or from the editable install in the uv venv. Both hold for `uv run pytest`.
- **No existing tests or files are touched.** Nothing imports the new modules until Tasks 5 and 7.

---

### Task 5: Generic streaming channel analysis

Spec: §8.1 (channels.csv schema 2), §8 (results), §11.2 (signal names). Read both before you start.

**Files:**
- Modify: `rig/signals.py`. Add `N_SIGNALS` and `signal_name`, remove `has_activity`, and make the module docstring and the `high_intervals` comment generic.
- Modify: `rig/channels.py`. Replace the whole file with schema 2, `ANALYSIS_BLOCK`, `MAX_EXACT_INTERVALS`, the energy histogram constants and the streaming `analyze_trace`. Remove `channel_rows`, `aggregate_rows`, `N_CHANNELS` and the `repeat`/`ch`/`name` columns.
- Test: `tests/test_channels.py`. Replace the whole file. The six old `channel_rows`/`aggregate_rows` tests are deleted, not rewritten. The `high_intervals` linearity test is kept and only reworded.

**Interfaces:**
- Consumes: `rig.signals.DT_S` and `VDD_V`. The tests' reference implementation also uses `channel`, `edges`, `energy_uJ` and `high_intervals`.
- Produces (binding names from the contract):
  - `rig/signals.py`:
    - `N_SIGNALS = 8`
    - `def signal_name(n: int) -> str` returns e.g. `"signal 3"` and raises `ValueError` outside 0..7.
    - The helpers `channel`, `edges`, `energy_uJ`, `energy_mJ` and `high_intervals` stay unchanged.
    - `has_activity` is removed.
  - `rig/channels.py`:
    - `SCHEMA = 2`
    - `ANALYSIS_BLOCK = 10_000_000`
    - `MAX_EXACT_INTERVALS = 10_000_000`. This is per signal. Up to this many complete intervals, a signal keeps its per-interval energies exactly as float32. Beyond it, the signal switches to a fixed log-spaced energy histogram.
    - `E_HIST_MIN_UJ = 1e-6`, `E_HIST_MAX_UJ = 1e9`, `E_HIST_PER_DECADE = 64`. That gives 960 log bins plus one underflow bin and one overflow bin, 962 `int64` in total, about 7.7 kB per signal.
    - `COLUMNS = ["schema", "signal", "driven", "edges", "n_high", "t_high_us", "t_high_total_us", "e_high_uJ", "e_high_total_uJ", "i_high_uA", "duty_pct", "t_first_rise_us", "t_last_fall_us", "e_high_median_approx"]`
      - `e_high_median_approx` is the last column. It is `"no"` when `e_high_uJ` is the exact median and `"yes"` when it comes from the histogram.
      - It is `""` when `n_high == 0` (no median) and in the `total` row.
    - `def analyze_trace(cur, bits, driven: frozenset[int], block: int = ANALYSIS_BLOCK) -> list[dict]`
    - `def write_channels_csv(path, rows)`
    - `def read_channels_csv(path) -> list[dict]`
  - **`ANALYSIS_BLOCK` lives in `rig/channels.py`.** Tasks 7 and 9 import it from there and must not define it again.
  - **Contract update required.** The `COLUMNS` list in the plan header's "Shared interface contract" (`# rig/channels.py (Task 5)`) must end with `"e_high_median_approx"`, and `MAX_EXACT_INTERVALS = 10_000_000` must be added there next to `SCHEMA`.
    - Spec §8.1 must also be updated: add the column to the list, and replace "medians are exact … 4 B per pulse" with the exact-up-to-the-limit-then-histogram rule.
    - The header and spec are outside this section, so update them alongside it.

**Breakage this task causes, on purpose.** These modules use the removed names and stay broken until later tasks replace them:
- **`rig/run.py`.** Line 19 imports `aggregate_rows, channel_rows` and line 26 imports `has_activity`. This makes `rig-run` unimportable. Task 7 rewrites `run.py`.
- **`rig/profiles/train_steps/analysis.py`.** Line 9 imports `has_activity`. Through `rig/profiles/__init__.py` this breaks `rig.profiles`, then `rig/ctl.py` (`from .profiles import get_profile`) and `rig/analyze.py`. `rigctl` and `rig-analyze` become unimportable. Task 9 deletes `rig/profiles/` and rewrites `ctl.py`, `analyze.py` and `selftest.py`.
- **`rig/selftest.py`.** It does not import any removed name, so it still imports. It does use `channel_rows` as a parameter name (lines 35, 36, 72), and `check_channels` reads the schema 1 columns `repeat`/`ch` at lines 76 and 81. Fed schema 2 rows, it fails at runtime with a `KeyError`. Task 9 rewrites it.
- **Test collection.** I measured this on the base commit with only this task applied: 11 test modules fail collection.
  - Through `rig.profiles` or `has_activity`: `test_analysis`, `test_check`, `test_profiles`, `test_train_records`, `test_results`, `test_fake`, `test_rig_marker_host`.
  - Through `rig.ctl`: `test_ctl`, and `test_rig_remote` (which does `from tests.test_ctl import MANIFEST, REG`).
  - Through `rig.run`: `test_run`, `test_e2e_fake`.
- **Who fixes it.** Tasks 6, 7, 9, 10 and 11 replace or delete these modules according to their own sections. Tasks 1–4 may already have broken some of them.
- **The pass gate for this task is `tests/test_channels.py` only.** The full suite stays red until Task 7 (run/e2e) and Task 9 (profiles/ctl/analyze/selftest). Do not try to make the full suite pass here, and do not add shims.

- [ ] **Step 1: Write the failing tests.** Replace `tests/test_channels.py` with:

```python
import numpy as np
import pytest

from rig import channels as C
from rig import signals as S
from rig.signals import DT_S, channel, edges, energy_uJ, high_intervals

US = DT_S * 1e6
NAMES = [f"signal {n}" for n in range(8)]
BIN_REL = 10 ** (1 / 64) - 1          # relative width of one energy histogram bin


def _reference(cur, bits, driven):
    """In-memory definition of channels.csv schema 2 on the whole trace
    (exact medians; valid while no signal exceeds MAX_EXACT_INTERVALS)."""
    cur = np.asarray(cur, dtype=np.float64)
    bits = np.asarray(bits)
    rows = []
    for n in range(8):
        ch = channel(bits, n)
        rise, fall = edges(ch)
        iv = high_intervals(ch)
        r = {c: "" for c in C.COLUMNS}
        r.update(schema=2, signal=f"signal {n}", driven="yes" if n in driven else "no",
                 edges=int(len(rise) + len(fall)), n_high=len(iv),
                 duty_pct=100.0 * float(ch.mean()) if len(ch) else "")
        if len(rise):
            r["t_first_rise_us"] = float(rise[0]) * US
        if len(fall):
            r["t_last_fall_us"] = float(fall[-1]) * US
        if iv:
            w = [b - a for a, b in iv]
            e = [energy_uJ(cur[a:b]) for a, b in iv]
            r.update(t_high_us=float(np.median(w)) * US, t_high_total_us=float(sum(w)) * US,
                     e_high_uJ=float(np.median(e)), e_high_total_uJ=float(sum(e)),
                     i_high_uA=float(np.concatenate([cur[a:b] for a, b in iv]).mean()),
                     e_high_median_approx="no")
        rows.append(r)
    tot = {c: "" for c in C.COLUMNS}
    tot.update(schema=2, signal="total", e_high_total_uJ=energy_uJ(cur),
               t_high_total_us=len(cur) * US, i_high_uA=float(cur.mean()) if len(cur) else "")
    rows.append(tot)
    return rows


def _assert_rows_equal(got, want, skip=()):
    assert [r["signal"] for r in got] == [r["signal"] for r in want]
    for g, w in zip(got, want):
        assert list(g) == C.COLUMNS
        for k in C.COLUMNS:
            if k in skip:
                continue
            if isinstance(w[k], float):
                assert g[k] == pytest.approx(w[k], rel=1e-6, abs=1e-9), (w["signal"], k)
            else:
                assert g[k] == w[k], (w["signal"], k)
                assert type(g[k]) is type(w[k]), (w["signal"], k)


def _pulse_train(rng, n):
    """Independent random run lengths per signal (1..40 samples), so pulses
    start, end and straddle at arbitrary block borders, plus random current."""
    bits = np.zeros(n, dtype=np.uint8)
    for sig in range(8):
        level, i = int(rng.integers(0, 2)), 0
        while i < n:
            run = int(rng.integers(1, 41))
            if level:
                bits[i:i + run] |= np.uint8(1 << sig)
            level ^= 1
            i += run
    cur = rng.uniform(50.0, 5000.0, n).astype(np.float32)
    return cur, bits


def _trace():
    # 1000 samples; signal 0 high [100,300) and [500,700); signal 5 high
    # [200,210) once; signal 7 high from 900 to the end (clipped).
    bits = np.zeros(1000, dtype=np.uint8)
    bits[100:300] |= 1; bits[500:700] |= 1
    bits[200:210] |= 1 << 5
    bits[900:] |= 1 << 7
    cur = np.full(1000, 1000.0, dtype=np.float32)
    cur[100:300] = 3000.0
    return cur, bits


def _comb(n_pulses, width=2, period=4, start=1):
    """Level array with n_pulses complete pulses of `width` samples."""
    ch = np.zeros(start + n_pulses * period + 1, dtype=np.uint8)
    for k in range(n_pulses):
        a = start + k * period
        ch[a:a + width] = 1
    return ch


def test_signal_helpers():
    assert S.N_SIGNALS == 8
    assert [S.signal_name(n) for n in range(8)] == NAMES
    with pytest.raises(ValueError):
        S.signal_name(8)
    with pytest.raises(ValueError):
        S.signal_name(-1)
    assert not hasattr(S, "has_activity")


def test_rows_columns_and_names():
    cur, bits = _trace()
    rows = C.analyze_trace(cur, bits, frozenset({0, 3}))
    assert C.SCHEMA == 2 and C.ANALYSIS_BLOCK == 10_000_000
    assert C.MAX_EXACT_INTERVALS == 10_000_000
    assert C.COLUMNS[-1] == "e_high_median_approx" and len(C.COLUMNS) == 14
    assert [r["signal"] for r in rows] == NAMES + ["total"]
    assert all(list(r) == C.COLUMNS and r["schema"] == 2 for r in rows)
    assert [r["driven"] for r in rows] == ["yes", "no", "no", "yes", "no", "no", "no", "no", ""]
    assert [r["e_high_median_approx"] for r in rows] == \
        ["no", "", "", "", "", "no", "", "", ""]
    assert "repeat" not in C.COLUMNS
    assert not hasattr(C, "channel_rows") and not hasattr(C, "aggregate_rows")


def test_complete_intervals_energy_first_rise_last_fall():
    cur, bits = _trace()
    s0 = C.analyze_trace(cur, bits, frozenset())[0]
    assert s0["edges"] == 4 and s0["n_high"] == 2
    assert s0["t_high_us"] == pytest.approx(200 * US)
    assert s0["t_high_total_us"] == pytest.approx(400 * US)
    e1, e2 = energy_uJ(cur[100:300]), energy_uJ(cur[500:700])
    assert s0["e_high_uJ"] == pytest.approx((e1 + e2) / 2)
    assert s0["e_high_total_uJ"] == pytest.approx(e1 + e2)
    assert s0["e_high_median_approx"] == "no"
    assert s0["i_high_uA"] == pytest.approx(2000.0)
    assert s0["duty_pct"] == pytest.approx(40.0)
    assert s0["t_first_rise_us"] == pytest.approx(100 * US)
    assert s0["t_last_fall_us"] == pytest.approx(700 * US)


def test_exact_integer_median_of_even_count():
    bits = np.zeros(100, dtype=np.uint8)
    bits[10:13] = 1; bits[20:24] = 1          # widths 3 and 4 -> median 3.5 samples
    rows = C.analyze_trace(np.ones(100, np.float32), bits, frozenset({0}), block=7)
    assert rows[0]["t_high_us"] == 3.5 * US
    assert rows[0]["n_high"] == 2 and isinstance(rows[0]["n_high"], int)


def test_signal_never_high():
    cur, bits = _trace()
    s1 = C.analyze_trace(cur, bits, frozenset({1}))[1]
    assert s1["driven"] == "yes"
    assert s1["edges"] == 0 and s1["n_high"] == 0 and s1["duty_pct"] == 0.0
    for k in ("t_high_us", "t_high_total_us", "e_high_uJ", "e_high_total_uJ", "i_high_uA",
              "t_first_rise_us", "t_last_fall_us", "e_high_median_approx"):
        assert s1[k] == "", k


@pytest.mark.parametrize("block", [1, 7, 64, 10**6])
def test_clipped_at_both_span_ends_not_counted(block):
    # signal 2: high at sample 0 (clipped), one complete pulse, high at the end (clipped);
    # signal 4: high for the whole span (no edge at all).
    bits = np.zeros(100, dtype=np.uint8)
    bits[0:10] |= 1 << 2; bits[20:30] |= 1 << 2; bits[90:] |= 1 << 2
    bits[:] |= 1 << 4
    cur = np.full(100, 500.0, dtype=np.float32)
    rows = C.analyze_trace(cur, bits, frozenset({2, 4}), block=block)
    s2, s4 = rows[2], rows[4]
    assert s2["edges"] == 4 and s2["n_high"] == 1
    assert s2["t_high_us"] == pytest.approx(10 * US)
    assert s2["e_high_uJ"] == pytest.approx(energy_uJ(cur[20:30]))
    assert s2["duty_pct"] == pytest.approx(30.0)
    assert s2["t_first_rise_us"] == pytest.approx(20 * US)
    assert s2["t_last_fall_us"] == pytest.approx(30 * US)
    assert s4["edges"] == 0 and s4["n_high"] == 0 and s4["duty_pct"] == pytest.approx(100.0)
    assert s4["t_high_us"] == "" and s4["t_first_rise_us"] == ""


def test_total_row():
    cur = np.full(1000, 1000.0, dtype=np.float32)    # 1 mA for 10 ms at 3.3 V = 33 µJ
    bits = np.zeros(1000, dtype=np.uint8)
    tot = C.analyze_trace(cur, bits, frozenset(range(8)), block=64)[-1]
    assert tot["signal"] == "total" and tot["schema"] == 2
    assert tot["e_high_total_uJ"] == pytest.approx(33.0)
    assert tot["t_high_total_us"] == pytest.approx(10_000.0)
    assert tot["i_high_uA"] == pytest.approx(1000.0)
    for k in ("driven", "edges", "n_high", "t_high_us", "e_high_uJ", "duty_pct",
              "t_first_rise_us", "t_last_fall_us", "e_high_median_approx"):
        assert tot[k] == "", k


def test_empty_trace():
    rows = C.analyze_trace(np.empty(0, np.float32), np.empty(0, np.uint8), frozenset({0}))
    assert [r["signal"] for r in rows] == NAMES + ["total"]
    s0, tot = rows[0], rows[-1]
    assert s0["driven"] == "yes" and s0["edges"] == 0 and s0["n_high"] == 0
    assert s0["duty_pct"] == "" and s0["t_high_us"] == ""
    assert tot["e_high_total_uJ"] == 0.0 and tot["t_high_total_us"] == 0.0
    assert tot["i_high_uA"] == ""
    _assert_rows_equal(rows, _reference(np.empty(0, np.float32), np.empty(0, np.uint8),
                                        frozenset({0})))


@pytest.mark.parametrize("seed", [0, 1, 2])
@pytest.mark.parametrize("block", [1, 7, 64, 10**6])
def test_streaming_equals_in_memory_reference(seed, block):
    rng = np.random.default_rng(seed)
    cur, bits = _pulse_train(rng, 400 if block == 1 else 5000)
    driven = frozenset({0, 2, 7})
    _assert_rows_equal(C.analyze_trace(cur, bits, driven, block=block),
                       _reference(cur, bits, driven))


def test_streaming_over_memmaps(tmp_path):
    cur, bits = _pulse_train(np.random.default_rng(7), 20_000)
    np.save(tmp_path / "cur.npy", cur)
    np.save(tmp_path / "bits.npy", bits)
    mc = np.load(tmp_path / "cur.npy", mmap_mode="r")
    mb = np.load(tmp_path / "bits.npy", mmap_mode="r")
    _assert_rows_equal(C.analyze_trace(mc, mb, frozenset(), block=4096),
                       _reference(cur, bits, frozenset()))


def test_pulse_spanning_many_blocks():
    bits = np.zeros(10_000, dtype=np.uint8)
    bits[5:9_990] = 1 << 6                            # one pulse across ~1400 blocks of 7
    cur = np.random.default_rng(3).uniform(1.0, 2.0, 10_000).astype(np.float32)
    s6 = C.analyze_trace(cur, bits, frozenset(), block=7)[6]
    assert s6["n_high"] == 1 and s6["edges"] == 2
    assert s6["t_high_us"] == pytest.approx(9_985 * US)
    assert s6["e_high_uJ"] == pytest.approx(energy_uJ(cur[5:9_990].astype(np.float64)), rel=1e-6)


@pytest.mark.parametrize("block", [7, 10**6])
def test_energy_median_exact_up_to_the_limit_then_approx(monkeypatch, block):
    # signal 0: exactly MAX_EXACT_INTERVALS pulses -> exact; signal 1: one more -> histogram.
    monkeypatch.setattr(C, "MAX_EXACT_INTERVALS", 100)
    s0, s1 = _comb(100), _comb(101)
    bits = np.zeros(len(s1), dtype=np.uint8)
    bits[:len(s0)] |= s0
    bits |= s1 << 1
    cur = np.full(len(bits), 1000.0, dtype=np.float32)
    rows = C.analyze_trace(cur, bits, frozenset({0, 1}), block=block)
    assert rows[0]["n_high"] == 100 and rows[0]["e_high_median_approx"] == "no"
    assert rows[1]["n_high"] == 101 and rows[1]["e_high_median_approx"] == "yes"
    assert rows[0]["e_high_uJ"] == pytest.approx(energy_uJ(cur[1:3]))
    assert rows[1]["e_high_uJ"] == pytest.approx(energy_uJ(cur[1:3]), rel=BIN_REL)
    assert rows[1]["e_high_uJ"] != pytest.approx(energy_uJ(cur[1:3]), rel=1e-6)
    assert rows[1]["t_high_us"] == 2 * US                       # widths stay exact
    assert rows[-1]["e_high_median_approx"] == ""


@pytest.mark.parametrize("seed", [0, 1])
@pytest.mark.parametrize("block", [64, 10**6])
def test_histogram_median_within_one_bin_width_everything_else_exact(monkeypatch, seed, block):
    cur, bits = _pulse_train(np.random.default_rng(seed), 20_000)   # ~490 intervals/signal
    want = _reference(cur, bits, frozenset({3}))
    monkeypatch.setattr(C, "MAX_EXACT_INTERVALS", 100)
    got = C.analyze_trace(cur, bits, frozenset({3}), block=block)
    _assert_rows_equal(got, want, skip=("e_high_uJ", "e_high_median_approx"))
    for g, w in zip(got[:8], want[:8]):
        assert w["n_high"] > 100
        assert g["e_high_median_approx"] == "yes"
        assert abs(g["e_high_uJ"] - w["e_high_uJ"]) <= w["e_high_uJ"] * BIN_REL, g["signal"]
        assert g["t_high_us"] == w["t_high_us"]                 # exact, not approx
    assert got[-1]["e_high_median_approx"] == ""


@pytest.mark.parametrize("block", [7, 10**6])
def test_switch_keeps_the_exact_energies_seen_so_far(monkeypatch, block):
    # 150 pulses at 3 mA, then 100 at 1 mA: median is a 3 mA pulse. Dropping
    # the exact values at the switch would leave 50 high vs 100 low -> 1 mA.
    monkeypatch.setattr(C, "MAX_EXACT_INTERVALS", 100)
    ch = _comb(250, width=4, period=8)
    cur = np.full(len(ch), 1000.0, dtype=np.float32)
    cur[:1 + 150 * 8] = 3000.0
    s = C.analyze_trace(cur, ch, frozenset({0}), block=block)[0]
    assert s["n_high"] == 250 and s["e_high_median_approx"] == "yes"
    high = energy_uJ(np.full(4, 3000.0))
    assert abs(s["e_high_uJ"] - high) <= high * BIN_REL
    assert s["e_high_total_uJ"] == pytest.approx(150 * high + 100 * energy_uJ(np.full(4, 1000.0)))


def test_histogram_memory_is_bounded_and_zero_energy_underflows(monkeypatch):
    monkeypatch.setattr(C, "MAX_EXACT_INTERVALS", 100)
    ch = _comb(1000).astype(np.int8)
    acc = C._Signal()
    zero = np.zeros(len(ch) + 1)                      # cumsum of zero current
    for s in range(0, len(ch), 64):
        acc.feed(ch[s:s + 64], zero[s:s + 65] - zero[s], s)
    assert acc.n_high == 1000 and acc.energies == []
    assert acc.e_hist.shape == (C._E_NBINS,) and int(acc.e_hist.sum()) == 1000
    assert int(acc.e_hist[0]) == 1000                 # 0 µJ -> underflow bin
    r = acc.row("signal 0", True, len(ch))
    assert r["e_high_uJ"] == 0.0 and r["e_high_median_approx"] == "yes"


def test_bad_input_is_rejected():
    with pytest.raises(ValueError, match="length"):
        C.analyze_trace(np.zeros(10, np.float32), np.zeros(9, np.uint8), frozenset())
    with pytest.raises(ValueError, match="block"):
        C.analyze_trace(np.zeros(10, np.float32), np.zeros(10, np.uint8), frozenset(), block=0)


def test_csv_roundtrip(tmp_path):
    cur, bits = _trace()
    rows = C.analyze_trace(cur, bits, frozenset({5}))
    p = tmp_path / "channels.csv"
    C.write_channels_csv(p, rows)
    back = C.read_channels_csv(p)
    assert p.read_text().splitlines()[0] == ",".join(C.COLUMNS)
    assert back[5]["signal"] == "signal 5" and back[5]["driven"] == "yes"
    assert back[5]["n_high"] == 1 and back[5]["schema"] == 2
    assert back[5]["e_high_median_approx"] == "no"
    assert back[-1]["signal"] == "total" and back[-1]["edges"] == ""


def test_high_intervals_is_linear_and_matches_the_definition():
    """searchsorted instead of fall[fall > r] per rise: same pairs, also for a
    signal that starts high (fall before the first rise) and ends high."""
    import time
    ch = np.zeros(20, dtype=np.uint8)
    ch[0:3] = 1; ch[5:8] = 1; ch[10:11] = 1; ch[15:] = 1
    assert high_intervals(ch) == [(5, 8), (10, 11)]
    assert high_intervals(ch, offset=100) == [(105, 108), (110, 111)]
    fast = np.tile(np.array([0, 1], dtype=np.uint8), 300_000)     # 300k pulses
    t = time.perf_counter()
    assert len(high_intervals(fast)) == 299_999
    assert time.perf_counter() - t < 2.0
```

- [ ] **Step 2: Run the tests and confirm they fail.**

Run: `uv run pytest tests/test_channels.py -q`

Expected: `36 failed, 1 passed`.
- The module imports fine, because it only uses names that already exist.
- Each failing test fails on its own with one of:
  - `AttributeError: module 'rig.signals' has no attribute 'N_SIGNALS'`
  - `AttributeError: module 'rig.channels' has no attribute 'analyze_trace'`
  - for the 9 histogram tests, from `monkeypatch.setattr`: `AttributeError: <module 'rig.channels' …> has no attribute 'MAX_EXACT_INTERVALS'`
- Only `test_high_intervals_is_linear_and_matches_the_definition` passes, because that helper is unchanged.

- [ ] **Step 3: Replace `rig/signals.py` with:**

```python
"""Sample constants and signal/edge/energy helpers. Eight equal signals,
named `signal 0` ... `signal 7`; nothing here knows what a signal means."""
from __future__ import annotations

import numpy as np

SAMPLE_RATE_HZ = 100_000          # PPK2, fixed
DT_S = 1.0 / SAMPLE_RATE_HZ
VDD_V = 3.3
N_SIGNALS = 8                     # PPK2 logic port D0..D7 = bit n of the bits byte


def signal_name(n: int) -> str:
    """The visible name of signal n (CSV, meta, CLI output)."""
    if not 0 <= n < N_SIGNALS:
        raise ValueError(f"signal index {n} outside 0..{N_SIGNALS - 1}")
    return f"signal {n}"


def channel(bits: np.ndarray, n: int) -> np.ndarray:
    return ((bits >> n) & 1).astype(np.uint8)


def edges(chan: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    d = np.diff(chan.astype(np.int8))
    return np.flatnonzero(d > 0) + 1, np.flatnonzero(d < 0) + 1


def energy_uJ(current_uA: np.ndarray, vdd_v: float = VDD_V, dt_s: float = DT_S) -> float:
    return float(vdd_v * np.sum(current_uA) * 1e-6 * dt_s * 1e6)


def energy_mJ(current_uA: np.ndarray, vdd_v: float = VDD_V, dt_s: float = DT_S) -> float:
    return energy_uJ(current_uA, vdd_v, dt_s) / 1e3


def high_intervals(chan: np.ndarray, offset: int = 0) -> list[tuple[int, int]]:
    """(start, end) of complete high phases; clipped ones are dropped."""
    rise, fall = edges(chan)
    # First fall after each rise; linear (a fast signal has 10^5+ pulses).
    idx = np.searchsorted(fall, rise, side="right")
    ok = idx < len(fall)
    return [(offset + int(r), offset + int(f)) for r, f in zip(rise[ok], fall[idx[ok]])]
```

- [ ] **Step 4: Replace `rig/channels.py` with:**

```python
"""channels.csv schema 2: the same statistics for every signal 0..7 plus a
`total` row (spec §8.1). Nothing here knows what a signal means.

The analysis streams over the (memory-mapped) trace in blocks of `block`
samples; per signal it carries the last level and the open high interval
(start index + current sum so far) across block borders, so the result does
not depend on the block size. Widths are integer sample counts kept as a
histogram (exact median, memory ∝ distinct widths). Per-interval energies are
kept exactly as float32 (4 B per pulse) up to MAX_EXACT_INTERVALS per signal;
beyond that the signal switches to a fixed log-spaced energy histogram
(E_HIST_PER_DECADE bins per decade, E_HIST_MIN_UJ..E_HIST_MAX_UJ), its
e_high_uJ median is then accurate to one bin width and the row says
e_high_median_approx = yes. Totals and widths stay exact in both cases."""
from __future__ import annotations

import csv
import pathlib

import numpy as np

from .signals import DT_S, N_SIGNALS, VDD_V, signal_name

SCHEMA = 2
ANALYSIS_BLOCK = 10_000_000
MAX_EXACT_INTERVALS = 10_000_000  # per signal; 40 MB of float32 energies at the limit
E_HIST_MIN_UJ = 1e-6
E_HIST_MAX_UJ = 1e9
E_HIST_PER_DECADE = 64            # one bin = 10**(1/64) - 1 ≈ 3.7 % relative width
COLUMNS = ["schema", "signal", "driven", "edges", "n_high", "t_high_us", "t_high_total_us",
           "e_high_uJ", "e_high_total_uJ", "i_high_uA", "duty_pct", "t_first_rise_us",
           "t_last_fall_us", "e_high_median_approx"]
_US = DT_S * 1e6                  # one sample in µs
_UJ = VDD_V * DT_S                # µA · samples -> µJ
# Bin 0: underflow (< E_HIST_MIN_UJ, incl. 0 and negative); 1.._E_NBINS-2: log
# bins; _E_NBINS-1: overflow (>= E_HIST_MAX_UJ). 962 int64 = 7.7 kB per signal.
_E_NBINS = round(np.log10(E_HIST_MAX_UJ / E_HIST_MIN_UJ)) * E_HIST_PER_DECADE + 2


def _row(signal: str, **vals) -> dict:
    r = {c: "" for c in COLUMNS}
    r.update(schema=SCHEMA, signal=signal, **vals)
    return r


def _median_of_histogram(hist: dict[int, int], k: int) -> float:
    """Exact median of k integers given as {value: count}."""
    vals = np.array(sorted(hist), dtype=np.int64)
    cum = np.cumsum([hist[int(v)] for v in vals])
    lo = vals[np.searchsorted(cum, (k - 1) // 2, side="right")]
    hi = vals[np.searchsorted(cum, k // 2, side="right")]
    return (int(lo) + int(hi)) / 2


def _energy_bins(e: np.ndarray) -> np.ndarray:
    """Histogram bin index of each energy in µJ (see _E_NBINS)."""
    e = np.asarray(e, dtype=np.float64)
    idx = np.zeros(len(e), dtype=np.int64)
    pos = e >= E_HIST_MIN_UJ
    k = np.floor(np.log10(e[pos] / E_HIST_MIN_UJ) * E_HIST_PER_DECADE).astype(np.int64) + 1
    idx[pos] = np.minimum(k, _E_NBINS - 1)
    return idx


def _energy_bin_value(i: int) -> float:
    """Representative energy of bin i: the geometric bin centre."""
    if i == 0:
        return 0.0
    if i == _E_NBINS - 1:
        return E_HIST_MAX_UJ
    return E_HIST_MIN_UJ * 10 ** ((i - 0.5) / E_HIST_PER_DECADE)


def _median_of_energy_bins(counts: np.ndarray, k: int) -> float:
    cum = np.cumsum(counts)
    lo = int(np.searchsorted(cum, (k - 1) // 2, side="right"))
    hi = int(np.searchsorted(cum, k // 2, side="right"))
    return (_energy_bin_value(lo) + _energy_bin_value(hi)) / 2


class _Signal:
    """Running statistics of one signal across blocks."""

    def __init__(self) -> None:
        self.last: int | None = None           # level of the previous sample
        self.open_start: int | None = None     # global index of a rise not yet fallen
        self.open_sum = 0.0                    # current sum from open_start to the block start
        self.edges = 0
        self.high = 0                          # high samples, clipped intervals included
        self.first_rise: int | None = None
        self.last_fall: int | None = None
        self.n_high = 0
        self.widths: dict[int, int] = {}       # width in samples -> count
        self.energies: list[np.ndarray] = []   # float32 µJ per complete interval, while exact
        self.e_hist: np.ndarray | None = None  # energy bin counts once n_high > MAX_EXACT_INTERVALS
        self.width_total = 0
        self.sum_total = 0.0                   # µA · samples, float64, not from the float32 list

    def feed(self, lvl: np.ndarray, cs: np.ndarray, s: int) -> None:
        """lvl: 0/1 int8 of this block; cs: float64 cumsum of the block's
        current with a leading 0 (len(lvl) + 1); s: global index of lvl[0]."""
        n = len(lvl)
        if self.last is None:
            d, base = np.diff(lvl), 1          # no edge can be seen at sample 0
        else:
            d, base = np.diff(lvl, prepend=np.int8(self.last)), 0
        rise = np.flatnonzero(d > 0) + base    # local index of the first high sample
        fall = np.flatnonzero(d < 0) + base    # local index of the first low sample
        self.edges += len(rise) + len(fall)
        self.high += int(np.count_nonzero(lvl))
        if self.first_rise is None and len(rise):
            self.first_rise = s + int(rise[0])
        if len(fall):
            self.last_fall = s + int(fall[-1])
        if self.open_start is not None:
            if len(fall):                      # edges alternate: fall[0] < every rise
                f0 = int(fall[0])
                self._add(np.array([s + f0 - self.open_start]),
                          np.array([self.open_sum + cs[f0]]))
                fall = fall[1:]
                self.open_start = None
            else:
                self.open_sum += float(cs[n])
        # A fall before the first rise ends an interval clipped at the span
        # start (or the one just closed above); searchsorted skips it.
        idx = np.searchsorted(fall, rise, side="right")
        ok = idx < len(fall)
        r, f = rise[ok], fall[idx[ok]]
        if len(r):
            self._add(f - r, cs[f] - cs[r])
        if len(rise) and not ok[-1]:           # the last rise is still high at the block end
            self.open_start = s + int(rise[-1])
            self.open_sum = float(cs[n] - cs[rise[-1]])
        self.last = int(lvl[-1])

    def _add(self, widths: np.ndarray, sums: np.ndarray) -> None:
        for w, c in zip(*(a.tolist() for a in np.unique(widths, return_counts=True))):
            self.widths[w] = self.widths.get(w, 0) + c
        e = (sums * _UJ).astype(np.float32)
        self.n_high += len(widths)
        self.width_total += int(widths.sum())
        self.sum_total += float(sums.sum())
        if self.e_hist is not None:
            self.e_hist += np.bincount(_energy_bins(e), minlength=_E_NBINS)
            return
        self.energies.append(e)
        if self.n_high > MAX_EXACT_INTERVALS:  # switch: move every exact value into the histogram
            self.e_hist = np.zeros(_E_NBINS, dtype=np.int64)
            for chunk in self.energies:
                self.e_hist += np.bincount(_energy_bins(chunk), minlength=_E_NBINS)
            self.energies = []

    def row(self, name: str, driven: bool, n_samples: int) -> dict:
        vals: dict = {"driven": "yes" if driven else "no", "edges": self.edges,
                      "n_high": self.n_high,
                      "duty_pct": 100.0 * self.high / n_samples if n_samples else ""}
        if self.first_rise is not None:
            vals["t_first_rise_us"] = self.first_rise * _US
        if self.last_fall is not None:
            vals["t_last_fall_us"] = self.last_fall * _US
        if self.n_high:
            if self.e_hist is None:
                # Fresh copy from concatenate, so the in-place partition is safe.
                e = np.concatenate(self.energies)
                e_med, approx = float(np.median(e, overwrite_input=True)), "no"
            else:
                e_med, approx = _median_of_energy_bins(self.e_hist, self.n_high), "yes"
            vals.update(t_high_us=_median_of_histogram(self.widths, self.n_high) * _US,
                        t_high_total_us=self.width_total * _US,
                        e_high_uJ=e_med,
                        e_high_total_uJ=self.sum_total * _UJ,
                        i_high_uA=self.sum_total / self.width_total,
                        e_high_median_approx=approx)
        return _row(name, **vals)


def analyze_trace(cur, bits, driven: frozenset[int], block: int = ANALYSIS_BLOCK) -> list[dict]:
    """One row per signal 0..7 plus `total`. Times are relative to sample 0
    (the measurement start); intervals clipped at the span ends are not
    counted. `cur`/`bits` may be memmaps; at most `block` samples of each are
    read into memory at a time."""
    if len(cur) != len(bits):
        raise ValueError(f"trace length mismatch: {len(cur)} current vs {len(bits)} bits samples")
    if block < 1:
        raise ValueError(f"block must be >= 1, got {block}")
    n_samples = len(cur)
    sig = [_Signal() for _ in range(N_SIGNALS)]
    total = 0.0
    for s in range(0, n_samples, block):
        c = np.asarray(cur[s:s + block])
        b = np.asarray(bits[s:s + block], dtype=np.uint8)
        # One float64 prefix sum per block, shared by all eight signals:
        # interval sum = cs[end] - cs[start].
        cs = np.empty(len(c) + 1, dtype=np.float64)
        cs[0] = 0.0
        np.cumsum(c, dtype=np.float64, out=cs[1:])
        total += float(cs[-1])
        for n, acc in enumerate(sig):
            acc.feed(((b >> n) & 1).astype(np.int8), cs, s)
    rows = [acc.row(signal_name(n), n in driven, n_samples) for n, acc in enumerate(sig)]
    rows.append(_row("total", e_high_total_uJ=total * _UJ,
                     t_high_total_us=n_samples * _US,
                     i_high_uA=total / n_samples if n_samples else ""))
    return rows


def write_channels_csv(path: pathlib.Path, rows: list[dict]) -> None:
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)


def _typed(v: str):
    if v == "":
        return ""
    for cast in (int, float):
        try:
            return cast(v)
        except ValueError:
            pass
    return v


def read_channels_csv(path: pathlib.Path) -> list[dict]:
    with path.open(newline="") as fh:
        return [{k: _typed(v) for k, v in r.items()} for r in csv.DictReader(fh)]
```

- [ ] **Step 5: Run the tests and confirm they pass.**

Run: `uv run pytest tests/test_channels.py -q`

Expected: `37 passed` in under 2 s.

- [ ] **Step 6: Confirm the breakage is only the expected one.**

First check collection.

Run: `uv run pytest --co -q 2>&1 | grep -E "^ERROR|ImportError: cannot import"`

Expected:
- Every `ImportError` names only `has_activity` (from `rig.signals`) or `aggregate_rows`/`channel_rows` (from `rig.channels`), or is an error that Tasks 1–4 already caused.
- The `ERROR` lines are a subset of: `test_analysis`, `test_check`, `test_ctl`, `test_e2e_fake`, `test_fake`, `test_profiles`, `test_results`, `test_rig_marker_host`, `test_rig_remote`, `test_run`, `test_train_records`.

Then check which files still use the removed names.

Run: `grep -rln "has_activity\|channel_rows\|aggregate_rows\|N_CHANNELS" rig tests`

Expected: exactly these seven files.

| File | Why it matches | Fixed by |
|---|---|---|
| `rig/run.py` | imports the removed names | Task 7 rewrites it |
| `rig/profiles/train_steps/analysis.py` | imports `has_activity` | Task 9 deletes it |
| `rig/selftest.py` | `channel_rows` parameter name in `run_selftest`/`check_channels` (lines 35, 36, 72); no import | Task 9 rewrites it |
| `tests/test_ctl.py` | uses the removed names | Task 9 rewrites it |
| `tests/test_fake.py` | uses the removed names | Task 6 replaces it |
| `tests/test_analysis.py` | uses the removed names | Task 9 deletes it |
| `tests/test_channels.py` | the new negative `hasattr` checks in `test_signal_helpers` and `test_rows_columns_and_names`; intended | stays |

`rig/signals.py` and `rig/channels.py` must no longer appear. Do not fix any of the files above here.

- [ ] **Step 7: Commit.**

```bash
git add rig/signals.py rig/channels.py tests/test_channels.py
git commit -m "$(cat <<'EOF'
channels: schema 2 streaming analysis per signal 0..7 plus total

analyze_trace streams over (memmapped) traces in blocks with carry-over of
the last level and the open interval; exact integer-width medians, float32
per-interval energies up to MAX_EXACT_INTERVALS per signal, then a fixed
log energy histogram (64 bins/decade, flagged by the new last column
e_high_median_approx); t_last_fall_us, driven column. Drops channel_rows,
aggregate_rows, the repeat column and signals.has_activity; adds N_SIGNALS
and signal_name. run.py, rig.profiles and selftest stay broken until Tasks 7/9.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
EOF
)"
```

**Notes for reviewer:**
- **Critic issue fixed.** I checked against the repo: `rig/selftest.py` matches the Step 6 grep through its `channel_rows` parameter (lines 35, 36, 72). It is now in the expected list.
  - Selftest also breaks at runtime on schema 2 rows (`r["repeat"]`, `r["ch"]` at lines 76, 81). That is now listed under Breakage, with Task 9 as the fix.
  - While checking, I found the grep also hits the new `tests/test_channels.py` itself, through the negative `hasattr` strings. It is in the list as intended.
  - The grep now uses `-l` with an exact file list, so an unexpected hit is easy to spot.
- **Tested before writing (P1F2 revision).** I applied the code above to a scratch export of `HEAD`, outside the repo.
  - `tests/test_channels.py` gave 36 failed and 1 passed before the change, and 37 passed in about 1.0 s after it.
  - Mutations caught by the new tests:
    - Dropping the exact values at the switch (not binning them): 8 tests fail.
    - Switching at `>=` instead of `>`, so exactly `MAX_EXACT_INTERVALS` intervals is no longer exact: 2 tests fail.
  - The earlier mutations are still covered: dropping the open-interval carry, and dropping the previous-level `prepend`.
  - Performance on 2·10⁷ samples with all eight signals pulsing (5·10⁶ pulses per signal): about 2.1 s on the exact path and 1.9 s on the histogram path.
    - The histogram median differed from the exact one by 1.1 %, inside one bin (3.7 %).
    - In this worst case, 4 h (1.44·10⁹ samples) is about 150 s. Sparse signals are much faster: the earlier figure was 0.3 s per 2·10⁷ samples.
- **Exact up to a limit, then histogram (user decision, P1F2).**
  - **How it switches.** Each signal keeps float32 energies exactly while `n_high <= MAX_EXACT_INTERVALS` (10⁷). On the `_add` that crosses the limit, every stored value is binned into a fixed log histogram, and the list is freed. From then on, each new interval is binned directly.
  - **Memory.**
    - Exact path: at most about 40 MB of float32 per signal, plus one copy while taking the median.
    - In the worst case, all 8 signals sit just under the limit: about 320 MB plus 40 MB for that copy.
    - After the switch: 962 `int64` (7.7 kB) per signal.
  - **Bins.** 1e-6 µJ to 1e9 µJ, 64 per decade (fixed, because min/max cannot be known in a stream).
    - The underflow bin covers < 1e-6 µJ, which includes 0 and negative sums from PPK2 offset noise. It is reported as `0.0`.
    - The overflow bin covers ≥ 1e9 µJ, which is physically unreachable within 4 h. It is reported as `1e9`.
    - Log bins report their geometric centre. For an even count, the two middle ranks' bin values are averaged, the same rule as the width median.
  - **What stays exact.** `t_high_us` stays exact in both regimes (integer `{width: count}` dict). `n_high`, `t_high_total_us`, `e_high_total_uJ` and `i_high_uA` also stay exact, because they come from float64 running sums, not from the energy store.
  - **Flag.** `e_high_median_approx` is the new last column: `"yes"`/`"no"` per signal with `n_high > 0`, and `""` otherwise and in `total`. `read_channels_csv` returns it as a str.
  - **Tests patch the limit.** They use `monkeypatch.setattr(C, "MAX_EXACT_INTERVALS", 100)`. `_Signal._add` reads the module global at call time, so the patch takes effect.
- **Downstream impact of the new column (outside this section).**
  - The plan header contract `COLUMNS` must end with `"e_high_median_approx"`. Add `MAX_EXACT_INTERVALS` there too.
  - Spec §8.1: update the column list and the "medians are exact; 4 B per pulse" bullet.
  - Task 9's selftest fixture builds rows from `COLUMNS`, so it is unaffected. Optionally, the selftest could require `"no"`, since 20 frames never reach the limit.
  - Task 13's documentation of the channels.csv columns (German docs) must list the new column.
- **Edge semantics are unchanged from schema 1.**
  - An edge at sample 0 cannot be seen.
  - A fall that ends an interval clipped at the span start counts in `edges` and sets `t_last_fall_us`, but is not in `n_high`.
  - `duty_pct` includes clipped high samples.
  - The in-memory reference uses the same definitions.
- **Total row and empty trace.**
  - The total row leaves `driven`, `edges`, `n_high`, `duty_pct`, the timestamps and `e_high_median_approx` empty.
  - For an empty trace, `e_high_total_uJ` and `t_high_total_us` are `0.0`, and `i_high_uA` and every signal's `duty_pct` are `""`.
- **`signal_name` raises `ValueError` outside 0..7.** The contract does not require this, but it does not conflict with it.
- **The full suite is red between this task and Tasks 7/9, by design.** On the base commit, a full `uv run pytest` takes about 2.5 min, mostly `test_rig_remote` and `test_e2e_fake`. Executors should gate this task on `tests/test_channels.py` only.
- **`ANALYSIS_BLOCK` is defined in `rig/channels.py`.** Task 7 (run.py, meta `energy_uJ`/`i_mean_uA` from the `total` row) and Task 9 (`rig-analyze`, `rigctl check`, selftest) must import it and `analyze_trace` from there.

---

---

### Task 6: Fake backend + synth

**Files:**
- Modify (full rewrite): `rig/synth.py`
- Modify (full rewrite): `rig/fake.py`
- Test (full rewrite): `tests/test_fake.py`

**Interfaces:**
- Consumes (from Tasks 2–5, names as in the Shared interface contract):
  - `rig.backends`: `Block(current_uA, bits, t_read, n_total)`, `MeterError`, `FlashError`
  - `rig.uart`: `UartLine(text, t_mono, t_wall)`. The tests also use `control_event`.
  - `rig.signals`: `DT_S`, `N_SIGNALS`, `SAMPLE_RATE_HZ`, `VDD_V`. The tests also use `energy_uJ`.
  - `rig.sync` (tests only): `OffsetEstimator`, `tx_time_s`
- Produces:
  - `rig/synth.py`:
    - Contract names: `FRAMES = 20`, `FRAME_MS = 100`, `SYNC_GAP_MS = 50`, `width_ms(n) -> n+1`, `build_selftest_span(frames=FRAMES, idle_uA=IDLE_UA, load_uA=LOAD_UA) -> (cur float32, bits uint8)`. The span runs from the sample where the start line goes out to the sample where the end line goes out.
    - Additive names: `BOOT_DELAY_MS = 100`, `IDLE_UA`, `LOAD_UA`, `span_samples(frames)`, `frame_rises(frames)`, `expected_e_high_uJ(n)`, `expected_span_uJ(frames)`.
  - `rig/fake.py`:
    - `FakeBackend(clock=None)` with `name`, `health`, `force_off`, `meter`, `flasher`, `uart`.
    - `FakeMeter` (a context manager): `power_on()`, `power_off()`, `start()`, `poll() -> list[Block]`, `stop()`, `collect(seconds)`.
    - `FakeUart` (a context manager): `drain()`, `start()`, `poll() -> list[UartLine]`, `stop() -> list[UartLine]`.
    - `FakeFlasher`: `detect(budget_s: float, pump) -> str`, `program(elf, budget_s: float, pump) -> None`.
    - `MODES`.
    - Env vars: `RIG_FAKE_MODE`, `RIG_FAKE_LAG_S` (default 0.12), `RIG_FAKE_OFF_LOG`, `RIG_FAKE_FRAMES`, `RIG_FAKE_HANG_AT` (`measure`|`setup`).
    - Ground truth for tests: `FakeBackend._st(entry).truth` returns `{"power_on_sample", "boot_samples", "start_sample", "end_sample", "events"}`. `_st(entry).unhang` is a `threading.Event`.
  - Failure types that Task 7 must handle:
    - `hw-fail`: `MeterError` from `FakeMeter.poll()`.
    - `uart-fail`: `RuntimeError("UART reader failed: fake (RIG_FAKE_MODE=uart-fail)")` from `FakeUart.poll()`. This is the same type and message prefix that Task 2's `SerialUart.poll` raises.
    - Budget exhausted: `FlashError` from `detect`/`program`, after `pump()` has been called every `PUMP_S`.

Read before starting: spec §4.1, §4.3, §5.1–§5.2, §6, §7, §9 (selftest firmware), §10.

- [ ] **Step 1: Write the failing tests**

Replace `tests/test_fake.py` with:

```python
import threading

import numpy as np
import pytest

import rig.synth as S
from rig import fake as F
from rig.backends import FlashError, MeterError, get_backend
from rig.registry import RigEntry
from rig.signals import DT_S, energy_uJ
from rig.sync import OffsetEstimator, tx_time_s
from rig.uart import control_event

ENTRY = RigEntry("rig-f", "rp2350", "P", "K", 1, {}, backend="fake")
BUDGET = 60.0


class ManualClock:
    """Fake time: sleep() advances it, nothing blocks."""

    def __init__(self, t: float = 1000.0):
        self.t = t

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += max(s, 0.0)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    monkeypatch.setenv("RIG_FAKE_OFF_LOG", str(tmp_path / "off.log"))
    for k in ("RIG_RUN_FAST", "RIG_FAKE_LAG_S", "RIG_FAKE_FRAMES", "RIG_FAKE_HANG_AT"):
        monkeypatch.delenv(k, raising=False)
    yield tmp_path / "off.log"


@pytest.fixture
def elf(tmp_path):
    (tmp_path / "manifest.toml").write_text('[firmware]\nconfig_id = "cfg1"\n')
    p = tmp_path / "firmware.elf"
    p.write_bytes(b"\x7fELF")
    return p


class Rig:
    """Drives the fake like rig-run's uart mode (spec §5.1), on a ManualClock."""

    def __init__(self, elf, frames: int = 3):
        self.clock = ManualClock()
        self.be = F.FakeBackend(clock=self.clock)
        self.st = self.be._st(ENTRY)
        self.st.frames = frames                     # short span keeps the tests fast
        self.m, self.u = self.be.meter(ENTRY), self.be.uart(ENTRY)
        self.fl = self.be.flasher(ENTRY)
        self.elf = elf
        self.blocks, self.batches, self.polls = [], [], 0

    @property
    def lines(self):
        return [ln for b in self.batches for ln in b]

    def pump(self):
        self.polls += 1
        self.blocks += self.m.poll()
        got = self.u.poll()
        if got:
            self.batches.append(got)

    def wait(self, s: float):
        end = self.clock.now() + s
        while self.clock.now() < end:
            self.pump()
            self.clock.sleep(F.PUMP_S)
        self.pump()

    def setup(self, program: bool = True):
        self.m.power_off()
        self.u.drain()
        self.u.start()
        self.m.start()
        self.m.power_on()
        self.wait(0.05)
        assert self.fl.detect(BUDGET, self.pump) == "rp2350"
        self.t_flash = self.clock.now()
        if program:
            self.fl.program(self.elf, BUDGET, self.pump)
        return self

    def samples(self):
        cur = np.concatenate([b.current_uA for b in self.blocks])
        bits = np.concatenate([b.bits for b in self.blocks])
        return cur, bits

    def mapped(self, text: str, nth: int = 0) -> int:
        """Sample the host maps the nth exact `text` line to (spec §6)."""
        est = OffsetEstimator()
        for b in self.blocks:
            est.add(b.t_read, b.n_total)
        ln = [ln for ln in self.lines if ln.text == text][nth]
        assert est.ready(ln.t_mono)
        return est.sample_at(ln.t_mono, tx_time_s(ln.text))


def fresh(r: Rig):
    return [ln.text for ln in r.lines if ln.t_mono >= r.t_flash]


# -- synth ---------------------------------------------------------------------

def test_synth_has_no_training_names():
    for old in ("PHASE_US", "MARKERS", "Levels", "build_period", "expected_phase_uJ", "NAMES"):
        assert not hasattr(S, old)


def test_selftest_span_layout():
    cur, bits = S.build_selftest_span()
    assert cur.dtype == np.float32 and bits.dtype == np.uint8
    assert S.FRAMES == 20 and S.FRAME_MS == 100 and S.SYNC_GAP_MS == 50
    assert len(cur) == len(bits) == S.span_samples() == (50 + 19 * 100 + 8 + 50) * 100
    rises = list(S.frame_rises())
    assert rises[0] == 5000 and rises[-1] == 5000 + 19 * 10000
    for n in range(8):
        ch = (bits >> n) & 1
        r = np.flatnonzero(np.diff(ch.astype(np.int8)) > 0) + 1
        f = np.flatnonzero(np.diff(ch.astype(np.int8)) < 0) + 1
        assert list(r) == rises                                   # all eight rise together
        assert list(f - r) == [S.width_ms(n) * 100] * 20         # signal n: n+1 ms
    assert not bits[:5000].any() and not bits[rises[-1] + 800:].any()
    assert len(cur) - (rises[-1] + 800) == 5000                   # end 50 ms after last fall
    load = np.flatnonzero(cur == S.LOAD_UA)
    assert np.array_equal(load, np.flatnonzero((bits >> 7) & 1))  # load while signal 7 high
    assert set(np.unique(cur)) == {S.IDLE_UA, S.LOAD_UA}


def test_selftest_span_energies():
    cur, bits = S.build_selftest_span()
    r = 5000
    for n in range(8):
        e = energy_uJ(cur[r:r + S.width_ms(n) * 100])
        assert e == pytest.approx(S.expected_e_high_uJ(n), rel=1e-6)
    assert energy_uJ(cur) == pytest.approx(S.expected_span_uJ(), rel=1e-6)
    assert S.expected_e_high_uJ(7) == pytest.approx(3.3 * 26000 * 8e-3)
    with pytest.raises(ValueError):
        S.build_selftest_span(0)


# -- backend basics ----------------------------------------------------------------

def test_get_backend_selects_fake():
    assert isinstance(get_backend(ENTRY), F.FakeBackend)


def test_modes_cover_the_spec(monkeypatch):
    assert set(F.MODES) == {
        "ok", "no-start", "no-end", "early-start", "end-first", "dup-start", "lookalike",
        "stale-image", "partial-line", "reboot", "bad-spec", "old-spec", "boot-silent",
        "boot-silent-after-cycle", "hw-fail", "meter-stall", "uart-fail", "hang",
        "unhealthy", "wrong-chip", "config-mismatch", "quiet"}
    monkeypatch.setenv("RIG_FAKE_MODE", "no-d0")
    with pytest.raises(ValueError, match="RIG_FAKE_MODE"):
        F.FakeBackend()._st(ENTRY)


def test_bad_env_rejected(monkeypatch):
    monkeypatch.setenv("RIG_FAKE_HANG_AT", "later")
    with pytest.raises(ValueError, match="RIG_FAKE_HANG_AT"):
        F.FakeBackend()._st(ENTRY)


def test_run_fast_shortens_timeline_not_clock(monkeypatch):
    st = F.FakeBackend()._st(ENTRY)
    assert (st.frames, st.detect_s, st.flash_s) == (S.FRAMES, F.DETECT_S, F.FLASH_S)
    monkeypatch.setenv("RIG_RUN_FAST", "1")
    st = F.FakeBackend()._st(ENTRY)
    assert (st.frames, st.detect_s, st.flash_s) == (F.FAST_FRAMES, F.FAST_DETECT_S, F.FAST_FLASH_S)
    assert isinstance(st.clock, F._Clock)
    monkeypatch.setenv("RIG_FAKE_FRAMES", "20")      # selftest-shaped run under RIG_RUN_FAST
    assert F.FakeBackend()._st(ENTRY).frames == 20


def test_off_log_written(_env):
    be = F.FakeBackend(clock=ManualClock())
    with be.meter(ENTRY) as m:
        m.power_on()
    assert not be._st(ENTRY).powered
    be.force_off(ENTRY)
    assert _env.read_text().splitlines() == ["off rig-f", "off rig-f"]


def test_flasher_needs_power_and_elf(tmp_path, elf):
    be = F.FakeBackend(clock=ManualClock())
    fl = be.flasher(ENTRY)
    with pytest.raises(FlashError, match="powered"):
        fl.detect(BUDGET, lambda: None)
    be.meter(ENTRY).power_on()
    with pytest.raises(FlashError, match="not found"):
        fl.program(tmp_path / "missing.elf", BUDGET, lambda: None)


def test_flasher_pumps_and_honours_budget(elf):
    clock = ManualClock()
    be = F.FakeBackend(clock=clock)
    be.meter(ENTRY).power_on()
    calls = []
    t0 = clock.now()
    be.flasher(ENTRY).program(elf, BUDGET, lambda: calls.append(clock.now()))
    assert clock.now() - t0 == pytest.approx(F.FLASH_S)
    assert len(calls) >= F.FLASH_S / F.PUMP_S
    assert max(np.diff(calls)) <= F.PUMP_S + 1e-9                 # no gap in the pumping
    t0 = clock.now()
    with pytest.raises(FlashError, match="budget"):
        be.flasher(ENTRY).program(elf, 0.1, lambda: None)
    assert clock.now() - t0 == pytest.approx(0.1)


def test_pump_exception_propagates(elf):
    be = F.FakeBackend(clock=ManualClock())
    be.meter(ENTRY).power_on()

    def pump():
        raise RuntimeError("cancel")
    with pytest.raises(RuntimeError, match="cancel"):
        be.flasher(ENTRY).detect(BUDGET, pump)


# -- ok: lines, blocks, truth ------------------------------------------------------

def test_ok_lines_in_order_and_fresh(elf):
    r = Rig(elf).setup()
    r.wait(0.6)
    assert fresh(r) == ["boot,rig_fake,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes",
                        "spec,config=cfg1,signals=0|1|2|3|4|5|6|7",
                        "fake app ready", "!rig,start", "!rig,end", "fake app done"]
    assert all(ln.t_mono >= r.t_flash for ln in r.lines)          # old image is silent
    stamps = [ln.t_mono for ln in r.lines]
    assert stamps == sorted(stamps)
    assert all(ln.t_wall == pytest.approx(r.st.wall(ln.t_mono)) for ln in r.lines)


def test_ok_truth_matches_lines_and_samples(elf):
    r = Rig(elf).setup()
    r.wait(0.8)
    t = r.st.truth
    assert t["start_sample"] is not None and t["end_sample"] - t["start_sample"] == S.span_samples(3)
    # the stamp is the arrival of the record's last byte
    start = next(ln for ln in r.lines if ln.text == "!rig,start")
    assert start.t_mono == pytest.approx(
        r.st.t_stream0 + t["start_sample"] * DT_S + tx_time_s("!rig,start"), abs=1e-9)
    # the host's mapping (spec §6) lands exactly on the truth
    assert r.mapped("!rig,start") == t["start_sample"]
    assert r.mapped("!rig,end") == t["end_sample"]
    cur, bits = r.samples()
    span_cur, span_bits = S.build_selftest_span(3)
    a, b = t["start_sample"], t["end_sample"]
    assert np.array_equal(bits[a:b], span_bits) and np.array_equal(cur[a:b], span_cur)
    assert not bits[:a].any() and not bits[b:].any()
    assert t["boot_samples"] == [t["events"][0][0]] and [e for _, e in t["events"]] == [
        "boot", "spec", "start", "end"]


def test_blocks_size_order_and_delivery_lag(elf):
    r = Rig(elf).setup()
    r.wait(0.6)
    assert {len(b.bits) for b in r.blocks} == {F.BLOCK}
    assert [b.n_total for b in r.blocks] == [F.BLOCK * (k + 1) for k in range(len(r.blocks))]
    t0 = r.st.t_stream0
    for k, b in enumerate(r.blocks):
        assert b.t_read == pytest.approx(t0 + b.n_total * DT_S + F.READ_LAT_S[k % 5])
    # at the moment the start line arrives its sample has not been delivered yet
    start = next(ln for ln in r.lines if ln.text == "!rig,start")
    seen = [b.n_total for b in r.blocks if b.t_read + r.st.lag <= start.t_mono]
    assert max(seen) <= r.st.truth["start_sample"]


def test_first_block_waits_for_lag(monkeypatch):
    monkeypatch.setenv("RIG_FAKE_LAG_S", "0.5")
    clock = ManualClock()
    m = F.FakeBackend(clock=clock).meter(ENTRY)
    m.start()
    clock.sleep(0.1 + 0.49)
    assert m.poll() == []
    clock.sleep(0.02)
    got = m.poll()
    assert [b.n_total for b in got] == [F.BLOCK]


def test_some_polls_are_empty_without_losing_samples():
    clock = ManualClock()
    m = F.FakeBackend(clock=clock).meter(ENTRY)
    m.start()
    clock.sleep(5.0)                     # 50 Blocks due
    got = [m.poll() for _ in range(F.EMPTY_POLL_EVERY)]
    assert got[-1] == [] and sum(len(g) for g in got) == len(got[0]) > 40
    clock.sleep(0.1)
    assert m.poll()[0].n_total == got[0][-1].n_total + F.BLOCK
    m.stop()
    clock.sleep(1.0)
    assert m.poll() == []


def test_samples_follow_power(elf):
    r = Rig(elf).setup(program=False)
    r.m.power_off()
    t_off = r.clock.now()
    r.wait(0.4)
    cur, _ = r.samples()
    on = r.st.truth["power_on_sample"]
    off = round((t_off - r.st.t_stream0) / DT_S)
    assert not cur[:on].any() and (cur[on:off] == S.IDLE_UA).all() and not cur[off:].any()


def test_collect_for_hand_tools():
    clock = ManualClock()
    be = F.FakeBackend(clock=clock)
    m = be.meter(ENTRY)
    m.power_on()
    cur, bits = m.collect(0.25)
    assert len(cur) == len(bits) == 25000 and (cur == S.IDLE_UA).all()


def test_uart_start_twice_raises_and_stop_returns_rest(elf):
    r = Rig(elf).setup()
    with pytest.raises(RuntimeError):
        r.u.start()
    r.clock.sleep(0.05)
    rest = r.u.stop()
    assert [ln.text for ln in rest][:2] == ["boot,rig_fake,chip=rp2350,sys_clk_khz=150000,"
                                            "dwt_cyccnt=yes", "spec,config=cfg1,signals=0|1|2|3|4|5|6|7"]
    assert r.u.poll() == []


def test_power_off_cuts_the_firmware(elf):
    r = Rig(elf).setup()
    r.wait(0.05)                         # banner out, start not yet
    r.m.power_off()
    r.wait(0.5)
    assert "!rig,start" not in fresh(r) and r.st.truth["start_sample"] is None
    assert not r.samples()[1].any()


# -- modes ---------------------------------------------------------------------

def _mode(monkeypatch, mode):
    monkeypatch.setenv("RIG_FAKE_MODE", mode)


def test_stale_image_lines_precede_t_flash(monkeypatch, elf):
    _mode(monkeypatch, "stale-image")
    r = Rig(elf).setup()
    r.wait(0.6)
    old = [ln.text for ln in r.lines if ln.t_mono < r.t_flash]
    assert old == ["boot,old_fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes",
                   "spec,config=old_cfg,signals=0", "!rig,start", "!rig,end"]
    assert fresh(r)[:2] == ["boot,rig_fake,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes",
                            "spec,config=cfg1,signals=0|1|2|3|4|5|6|7"]
    t = r.st.truth                       # truth is the new image only
    assert r.mapped("!rig,start", nth=1) == t["start_sample"]
    assert r.mapped("!rig,end", nth=1) == t["end_sample"]


def test_stale_image_cdc_bytes_dropped_by_drain(monkeypatch):
    _mode(monkeypatch, "stale-image")
    clock = ManualClock()
    be = F.FakeBackend(clock=clock)
    u = be.uart(ENTRY)
    u.start()                                    # no drain(): stale bytes come out
    assert [ln.text for ln in u.poll()] == ["!rig,end", "!rig,start", "boot,old_fw"]
    u2 = F.FakeBackend(clock=clock).uart(ENTRY)
    u2.drain()
    u2.start()
    assert u2.poll() == []


def test_partial_line_and_garbage_byte(monkeypatch, elf):
    _mode(monkeypatch, "partial-line")
    r = Rig(elf).setup()
    r.wait(0.6)
    texts = fresh(r)
    assert texts[0] == "\x00" and texts[1].startswith("boot,")
    i = texts.index("!rig,start")
    assert texts[i - 1] == "progress 1/3"        # terminated by the record's leading CRLF
    assert r.mapped("!rig,start") == r.st.truth["start_sample"]


def test_lookalike_only_exact_lines_are_control(monkeypatch, elf):
    _mode(monkeypatch, "lookalike")
    r = Rig(elf).setup()
    r.wait(0.6)
    texts = fresh(r)
    assert texts.count("x!rig,start") == 2 and "!RIG,START" in texts
    events = [control_event(t) for t in texts if control_event(t)]
    assert events == ["start", "end"]
    t = r.st.truth
    assert r.mapped("!rig,start") == t["start_sample"] and r.mapped("!rig,end") == t["end_sample"]


def test_early_start_same_read_as_spec(monkeypatch, elf):
    _mode(monkeypatch, "early-start")
    r = Rig(elf).setup()
    r.wait(0.6)
    batch = next(b for b in r.batches if any(ln.text.startswith("spec,") for ln in b))
    assert [ln.text for ln in batch][1:3] == ["spec,config=cfg1,signals=0|1|2|3|4|5|6|7",
                                             "!rig,start"]
    t = r.st.truth
    spec_at, start_at = t["events"][1][0], t["events"][2][0]
    assert start_at - spec_at == F._wire_samples(F._rec("spec,config=cfg1,signals=0|1|2|3|4|5|6|7"))
    assert r.mapped("!rig,start") == t["start_sample"]


def test_end_first(monkeypatch, elf):
    _mode(monkeypatch, "end-first")
    r = Rig(elf).setup()
    r.wait(0.8)
    ctl = [t for t in fresh(r) if control_event(t)]
    assert ctl == ["!rig,end", "!rig,start", "!rig,end"]
    tags = [e for _, e in r.st.truth["events"]]
    assert tags == ["boot", "spec", "end", "start", "end"]


def test_dup_start(monkeypatch, elf):
    _mode(monkeypatch, "dup-start")
    r = Rig(elf).setup()
    r.wait(0.6)
    assert [t for t in fresh(r) if control_event(t)] == ["!rig,start", "!rig,start", "!rig,end"]
    t = r.st.truth
    assert r.mapped("!rig,start") == t["start_sample"]
    assert r.mapped("!rig,start", nth=1) == t["start_sample"] + 2000
    assert t["end_sample"] - t["start_sample"] == S.span_samples(3)


def test_no_start(monkeypatch, elf):
    _mode(monkeypatch, "no-start")
    r = Rig(elf).setup()
    r.wait(1.0)
    assert fresh(r)[:3] == ["boot,rig_fake,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes",
                            "spec,config=cfg1,signals=0|1|2|3|4|5|6|7", "fake app ready"]
    assert not any(control_event(t) for t in fresh(r))
    assert r.st.truth["start_sample"] is None and not r.samples()[1].any()


def test_no_end(monkeypatch, elf):
    _mode(monkeypatch, "no-end")
    r = Rig(elf).setup()
    r.wait(1.0)
    assert [t for t in fresh(r) if control_event(t)] == ["!rig,start"]
    t = r.st.truth
    assert t["start_sample"] is not None and t["end_sample"] is None
    assert r.samples()[1][t["start_sample"]:].any()


def test_reboot_restarts_firmware(monkeypatch, elf):
    _mode(monkeypatch, "reboot")
    r = Rig(elf).setup()
    r.wait(1.0)
    texts = fresh(r)
    assert sum(t.startswith("boot,") for t in texts) == 2
    assert [t for t in texts if control_event(t)] == ["!rig,start", "!rig,start", "!rig,end"]
    t = r.st.truth
    boot2 = t["boot_samples"][1]
    assert t["start_sample"] < boot2 < t["end_sample"]
    # second run: new origin, same timeline from its boot on
    starts = [s for s, e in t["events"] if e == "start"]
    assert starts[1] - boot2 == starts[0] - t["boot_samples"][0]
    _, bits = r.samples()
    s0 = starts[0]
    assert bits[s0 + 15000] == 0xFF                       # frame 1 rose
    assert bits[boot2 - 1] == 0 and not bits[boot2:starts[1]].any()   # reset mid-frame
    assert r.mapped("!rig,end") == t["end_sample"]


def test_bad_spec_and_old_spec(monkeypatch, elf):
    _mode(monkeypatch, "bad-spec")
    r = Rig(elf).setup()
    r.wait(0.2)
    assert fresh(r)[1] == "err,signals,range"
    _mode(monkeypatch, "old-spec")
    r = Rig(elf).setup()
    r.wait(0.2)
    spec = fresh(r)[1]
    assert spec == "spec,config=cfg1,chan=D0:a|D1:b" and "signals=" not in spec


def test_config_mismatch_and_wrong_chip(monkeypatch, elf):
    _mode(monkeypatch, "config-mismatch")
    r = Rig(elf).setup()
    r.wait(0.1)
    assert fresh(r)[1] == "spec,config=stale_cfg1,signals=0|1|2|3|4|5|6|7"
    _mode(monkeypatch, "wrong-chip")
    be = F.FakeBackend(clock=ManualClock())
    be.meter(ENTRY).power_on()
    assert be.flasher(ENTRY).detect(BUDGET, lambda: None) == "rp2040"


def test_unhealthy_is_read_live(monkeypatch):
    be = F.FakeBackend()
    assert be.health(ENTRY) is None
    _mode(monkeypatch, "unhealthy")
    assert "unhealthy" in be.health(ENTRY)


def test_quiet_signal_never_toggles(monkeypatch, elf):
    _mode(monkeypatch, "quiet")
    r = Rig(elf).setup()
    r.wait(0.8)
    t = r.st.truth
    _, bits = r.samples()
    span = bits[t["start_sample"]:t["end_sample"]]
    assert not ((span >> F.QUIET_SIGNAL) & 1).any()
    assert all(((span >> n) & 1).any() for n in range(8) if n != F.QUIET_SIGNAL)
    assert "signals=0|1|2|3|4|5|6|7" in fresh(r)[1]           # still declared as driven


def test_boot_silent(monkeypatch, elf):
    _mode(monkeypatch, "boot-silent")
    r = Rig(elf).setup()
    r.wait(1.0)
    assert r.lines == [] and not r.samples()[1].any()


def test_power_cycle_restarts_firmware(elf):
    """Boot mode: off -> on boots the new image again, new origin (spec §5.2)."""
    r = Rig(elf).setup()
    r.wait(0.05)
    r.m.power_off()
    r.wait(0.2)
    t_on = r.clock.now()
    r.m.power_on()
    r.wait(0.8)
    t = r.st.truth
    assert t["power_on_sample"] == round((t_on - r.st.t_stream0) / DT_S)
    assert t["boot_samples"] == [t["power_on_sample"] + F.BANNER_AT]
    assert t["start_sample"] - t["power_on_sample"] == F.BANNER_AT + S.BOOT_DELAY_MS * 100
    after = [ln.text for ln in r.lines if ln.t_mono >= t_on]
    assert after[:2] == ["boot,rig_fake,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes",
                         "spec,config=cfg1,signals=0|1|2|3|4|5|6|7"]
    assert r.mapped("!rig,start") == t["start_sample"]      # the first run never sent one


def test_boot_silent_after_cycle(monkeypatch, elf):
    _mode(monkeypatch, "boot-silent-after-cycle")
    r = Rig(elf).setup()
    r.wait(0.05)
    assert fresh(r)[0].startswith("boot,")               # post-flash run talks
    r.m.power_off()
    t_on = r.clock.now()
    r.m.power_on()
    r.wait(0.8)
    assert [ln for ln in r.lines if ln.t_mono >= t_on] == []
    assert r.st.truth["start_sample"] is None


def test_meter_stall(monkeypatch, elf):
    _mode(monkeypatch, "meter-stall")
    r = Rig(elf).setup()
    r.wait(0.2)
    t_start = next(ln for ln in r.lines if ln.text == "!rig,start").t_mono
    r.wait(t_start + F.TROUBLE_AFTER_S - r.clock.now())
    n = len(r.blocks)
    r.wait(2.0)
    assert len(r.blocks) == n and n > 0


def test_hw_fail_raises_meter_error(monkeypatch, elf):
    _mode(monkeypatch, "hw-fail")
    r = Rig(elf).setup()
    r.wait(0.2)
    assert any(ln.text == "!rig,start" for ln in r.lines)
    with pytest.raises(MeterError, match="hw-fail"):
        r.wait(1.0)


def test_uart_fail_raises(monkeypatch, elf):
    _mode(monkeypatch, "uart-fail")
    r = Rig(elf).setup()
    r.wait(0.2)
    assert any(ln.text == "!rig,start" for ln in r.lines)
    with pytest.raises(RuntimeError, match="UART reader failed") as exc:
        r.wait(1.0)
    assert not isinstance(exc.value, MeterError)         # a UART fault, not a meter fault


def _blocked(fn, *args):
    """Run fn in a thread; returns (thread, errors raised by fn)."""
    errs = []

    def target():
        try:
            fn(*args)
        except MeterError as e:
            errs.append(e)
    th = threading.Thread(target=target, daemon=True)
    th.start()
    return th, errs


def test_hang_while_measuring_blocks_poll(monkeypatch, elf):
    _mode(monkeypatch, "hang")
    r = Rig(elf).setup()
    r.wait(0.2)
    assert any(ln.text == "!rig,start" for ln in r.lines)
    r.clock.sleep(1.0)
    th, errs = _blocked(r.m.poll)
    th.join(0.2)
    assert th.is_alive()                 # wedged: neither pump nor cancel get a turn
    r.st.unhang.set()
    th.join(2.0)
    assert not th.is_alive() and len(errs) == 1


def test_hang_at_setup_blocks_program(monkeypatch, elf):
    _mode(monkeypatch, "hang")
    monkeypatch.setenv("RIG_FAKE_HANG_AT", "setup")
    r = Rig(elf).setup(program=False)
    th, errs = _blocked(r.fl.program, r.elf, BUDGET, r.pump)
    th.join(0.2)
    assert th.is_alive()
    r.st.unhang.set()
    th.join(2.0)
    assert not th.is_alive() and len(errs) == 1
```

- [ ] **Step 2: Run the tests and check they fail**

Run: `uv run pytest tests/test_fake.py -q`

Expected: FAIL. Most tests error with one of these:
- `TypeError: FakeBackend.__init__() got an unexpected keyword argument 'clock'`
- `AttributeError: module 'rig.synth' has no attribute 'span_samples'` (also `frame_rises`, `LOAD_UA`)

`test_synth_has_no_training_names` fails because `PHASE_US` still exists. Collection itself succeeds, because Tasks 2–4 already provide `control_event`, `MeterError` and `rig.sync`.

- [ ] **Step 3: Rewrite `rig/synth.py`**

Replace the whole file with:

```python
"""The selftest firmware's pattern as a synthetic trace (spec §9).

Sample 0 of the span is the sample at which `!rig,start` goes out; the span
ends where `!rig,end` goes out. In between: SYNC_GAP_MS idle, FRAMES frames
of FRAME_MS (all eight signals rise together, signal n falls after n+1 ms,
load current while signal 7 is high), SYNC_GAP_MS idle after the last fall.
"""
from __future__ import annotations

import numpy as np

from .signals import N_SIGNALS, SAMPLE_RATE_HZ, VDD_V

FRAMES = 20
FRAME_MS = 100
SYNC_GAP_MS = 50        # start -> first rise, last fall -> end
BOOT_DELAY_MS = 100     # rig_init banner -> rig_measure_start()
IDLE_UA = 20000.0
LOAD_UA = 26000.0
_MS = SAMPLE_RATE_HZ // 1000


def width_ms(n: int) -> int:
    """High time of signal n in every frame."""
    return n + 1


def span_samples(frames: int = FRAMES) -> int:
    last_fall_ms = SYNC_GAP_MS + (frames - 1) * FRAME_MS + width_ms(N_SIGNALS - 1)
    return (last_fall_ms + SYNC_GAP_MS) * _MS


def frame_rises(frames: int = FRAMES) -> np.ndarray:
    """Sample index (in the span) of every frame's common rise."""
    return (SYNC_GAP_MS + np.arange(frames) * FRAME_MS) * _MS


def build_selftest_span(frames: int = FRAMES, idle_uA: float = IDLE_UA,
                        load_uA: float = LOAD_UA) -> tuple[np.ndarray, np.ndarray]:
    """(current µA float32, bits uint8) from the start line to the end line."""
    if frames < 1:
        raise ValueError(f"frames must be >= 1, got {frames}")
    cur = np.full(span_samples(frames), idle_uA, dtype=np.float32)
    bits = np.zeros(span_samples(frames), dtype=np.uint8)
    for r in frame_rises(frames):
        for n in range(N_SIGNALS):
            bits[r:r + width_ms(n) * _MS] |= np.uint8(1 << n)
        cur[r:r + width_ms(N_SIGNALS - 1) * _MS] = load_uA   # the load ends with signal 7
    return cur, bits


def expected_e_high_uJ(n: int, load_uA: float = LOAD_UA) -> float:
    """Energy of one high interval of signal n (the load runs during all of them)."""
    return VDD_V * load_uA * width_ms(n) * 1e-3


def expected_span_uJ(frames: int = FRAMES, idle_uA: float = IDLE_UA,
                     load_uA: float = LOAD_UA) -> float:
    load_s = frames * width_ms(N_SIGNALS - 1) * 1e-3
    idle_s = span_samples(frames) / SAMPLE_RATE_HZ - load_s
    return VDD_V * (idle_uA * idle_s + load_uA * load_s)
```

- [ ] **Step 4: Rewrite `rig/fake.py`**

Replace the whole file with:

```python
"""FakeBackend: a rig without hardware, on the real clock (spec §10).

Meter: from start() on, a 100 kS/s sample stream; a 10 000-sample Block is
handed out RIG_FAKE_LAG_S after its last sample was taken, but stamped with
the read time (sample time + a small cyclic latency that is 0 every fifth
block), so the offset estimate stays exact while cuts are pending as on
hardware. Every EMPTY_POLL_EVERY-th poll is empty.

DUT: whenever it is powered it runs the image in flash -- an old image until
program(), then the selftest pattern of rig.synth. A power cycle (boot mode)
or a reset restarts the firmware: new banner, new time origin. UART output is
a byte stream at 115200 Bd, records with leading CRLF, split into lines like
the real reader: a line is stamped when its own '\\n' arrived.
`_State.truth` gives the stream sample of every record the new image sent.

RIG_RUN_FAST shortens the firmware timeline (FAST_FRAMES frames, short detect
and flash), never the clock: rig-run compares UART stamps with its own
time.monotonic() (t_flash, t_on, deadlines) and maps them at a fixed 10 us.

Modes (env RIG_FAKE_MODE): see MODES and the spec. Other env: RIG_FAKE_LAG_S,
RIG_FAKE_FRAMES, RIG_FAKE_HANG_AT (measure|setup), RIG_FAKE_OFF_LOG.
"""
from __future__ import annotations

import dataclasses
import functools
import math
import os
import pathlib
import threading
import time
import tomllib

import numpy as np

from .backends import Block, FlashError, MeterError
from .registry import RigEntry
from .signals import DT_S, N_SIGNALS, SAMPLE_RATE_HZ
from .synth import BOOT_DELAY_MS, FRAMES, IDLE_UA, build_selftest_span, frame_rises, span_samples
from .uart import UartLine

MODES = ("ok", "no-start", "no-end", "early-start", "end-first", "dup-start",
         "lookalike", "stale-image", "partial-line", "reboot", "bad-spec", "old-spec",
         "boot-silent", "boot-silent-after-cycle", "hw-fail", "meter-stall",
         "uart-fail", "hang", "unhealthy", "wrong-chip", "config-mismatch", "quiet")
HANG_AT = ("measure", "setup")
MS = SAMPLE_RATE_HZ // 1000      # samples per ms
BLOCK = 10_000                  # samples per Block
DEFAULT_LAG_S = 0.12            # Block delivery behind the UART (spec §10)
READ_LAT_S = (0.0, 0.003, 0.001, 0.004, 0.002)    # per Block, cyclic
EMPTY_POLL_EVERY = 7
BAUD = 115200
BYTE_S = 10 / BAUD              # 8N1
BANNER_AT = 200                 # samples after reset: rig_init's boot + spec
OUT_AFTER = 1000                # ordinary output 10 ms after banner / end line
TROUBLE_AFTER_S = 0.3           # hw-fail, meter-stall, uart-fail, hang: after the start line
STALL_GIVE_UP_S = 1.0           # collect(): no new Block this long -> MeterError
DETECT_S, FLASH_S = 0.3, 1.0
FAST_DETECT_S, FAST_FLASH_S = 0.05, 0.05   # detect >= 50 ms: stale-image lines precede t_flash
FAST_FRAMES = 3
PUMP_S = 0.02                   # pump() cadence while the fake openocd "runs"
QUIET_SIGNAL = 3
LOOKALIKES = ("x!rig,start", "!rig,start,1", "!rig,started", "!RIG,START",
              "!rig,end!", "log: !rig,end")
SIGNALS_ALL = "|".join(str(n) for n in range(N_SIGNALS))


def _mode() -> str:
    m = os.environ.get("RIG_FAKE_MODE", "ok")
    if m not in MODES:
        raise ValueError(f"RIG_FAKE_MODE={m!r}; valid: {MODES}")
    return m


def _log_off(entry: RigEntry) -> None:
    path = os.environ.get("RIG_FAKE_OFF_LOG")
    if path:
        with open(path, "a") as fh:
            fh.write(f"off {entry.rig_id}\n")


def _wire_samples(raw: str) -> int:
    """Samples the record occupies on the wire (rounded up)."""
    return -(-len(raw) * 10 * SAMPLE_RATE_HZ // BAUD)


def _rec(text: str) -> str:
    return f"\r\n{text}\r\n"           # rig_marker records (spec §4.1)


@functools.lru_cache(maxsize=4)
def _span(frames: int) -> tuple[np.ndarray, np.ndarray]:
    return build_selftest_span(frames)


class _Clock:
    """time.monotonic / time.sleep; tests pass an object with now() and sleep()."""

    @staticmethod
    def now() -> float:
        return time.monotonic()

    @staticmethod
    def sleep(s: float) -> None:
        time.sleep(max(s, 0.0))


@dataclasses.dataclass
class _Run:
    """One firmware run: from a power-on or reset to a power-off, halt or reset."""
    image: str                                  # "old" | "new"
    session: int                                # power-on count when it booted
    t_boot: float
    emissions: list[tuple[float, str, str]]     # (t_emit, raw, tag), serialized on the wire
    anchor: int | None                          # samples after boot: span sample 0 (start line)
    mask: int = 0xFF
    t_end: float = math.inf

    def emitted(self) -> list[tuple[float, str, str]]:
        return [e for e in self.emissions if e[0] < self.t_end]


class _Wire:
    """Serializes records: one starts when the previous one is out."""

    def __init__(self):
        self.items: list[tuple[int, str, str]] = []
        self.free = 0

    def send(self, items: list[tuple[int, str, str]]) -> None:
        for at, raw, tag in sorted(items, key=lambda i: i[0]):     # stable
            off = max(at, self.free)
            self.free = off + _wire_samples(raw)
            self.items.append((off, raw, tag))

    def first(self, tag: str) -> int | None:
        return next((off for off, _, t in self.items if t == tag), None)


class _State:
    """One fake rig: power, flash contents, firmware runs, stream origin."""

    def __init__(self, entry: RigEntry, clock=None):
        self.entry = entry
        self.mode = _mode()
        self.clock = clock or _Clock()
        fast = bool(os.environ.get("RIG_RUN_FAST"))
        self.lag = float(os.environ.get("RIG_FAKE_LAG_S", DEFAULT_LAG_S))
        self.frames = int(os.environ.get("RIG_FAKE_FRAMES", FAST_FRAMES if fast else FRAMES))
        self.hang_at = os.environ.get("RIG_FAKE_HANG_AT", "measure")
        if self.lag < 0 or self.frames < 1 or self.hang_at not in HANG_AT:
            raise ValueError(f"fake: bad RIG_FAKE_LAG_S={self.lag}, RIG_FAKE_FRAMES="
                             f"{self.frames} or RIG_FAKE_HANG_AT={self.hang_at!r}")
        self.detect_s, self.flash_s = (FAST_DETECT_S, FAST_FLASH_S) if fast else (DETECT_S, FLASH_S)
        self.chip = entry.dut
        self.config = ""                       # program() echoes the manifest's config id
        self.image = "old"
        self.powered = False
        self.session = 0
        self.program_session: int | None = None
        self.power: list[list[float]] = []     # [t_on, t_off]
        self.runs: list[_Run] = []
        self.t_stream0: float | None = None
        self.trouble_at: float | None = None
        self.unhang = threading.Event()
        # stale-image: bytes the CDC buffered from the old image; drain() drops them
        self.stale_cdc = ("!rig,end\r\n!rig,start\r\nboot,old_fw\r\n"
                          if self.mode == "stale-image" else "")
        self.mono0, self.wall0 = self.clock.now(), time.time()

    # -- time ------------------------------------------------------------------
    def grid(self, t: float) -> float:
        """Next sample time at or after t (records and boots sit on the grid)."""
        if self.t_stream0 is None:
            return t
        return self.t_stream0 + math.ceil((t - self.t_stream0) / DT_S - 1e-6) * DT_S

    def index(self, t: float) -> int:
        return round((t - self.t_stream0) / DT_S)

    def wall(self, t_mono: float) -> float:
        return self.wall0 + (t_mono - self.mono0)

    def clk_khz(self) -> int:
        return 150000 if self.chip == "rp2350" else 125000

    # -- power and firmware ------------------------------------------------------
    def power_on(self) -> None:
        if self.powered:
            return
        t = self.grid(self.clock.now())
        self.powered = True
        self.session += 1
        self.power.append([t, math.inf])
        self.boot(t)

    def power_off(self) -> None:
        if not self.powered:
            return
        t = self.grid(self.clock.now())
        self.cut(t)
        self.powered = False
        self.power[-1][1] = t

    def cut(self, t: float) -> None:
        """Stop the running firmware at t (power off, SWD halt); drop scheduled runs."""
        self.runs = [r for r in self.runs if r.t_boot < t]
        for r in self.runs:
            r.t_end = min(r.t_end, t)

    def boot(self, t: float, reboot: bool = False) -> None:
        run = self._run(t, reboot)
        self.runs.append(run)
        if run.image != "new" or run.anchor is None:
            return
        t_start = t + run.anchor * DT_S
        if self.trouble_at is None:
            self.trouble_at = t_start + TROUBLE_AFTER_S
        if self.mode == "reboot" and not reboot:     # watchdog reset 20 ms into frame 1
            t_reset = t_start + (int(frame_rises(self.frames)[min(1, self.frames - 1)]) + 20 * MS) * DT_S
            run.t_end = t_reset
            self.boot(t_reset, reboot=True)

    def _run(self, t: float, reboot: bool) -> _Run:
        clk, w = self.clk_khz(), _Wire()
        if self.image == "old":
            if self.mode == "stale-image":
                w.send([(MS, _rec(f"boot,old_fw,chip={self.chip},sys_clk_khz={clk},dwt_cyccnt=yes"), "boot"),
                        (MS, _rec("spec,config=old_cfg,signals=0"), "spec"),
                        (MS, _rec("!rig,start"), "start"),
                        (MS, _rec("!rig,end"), "end")])
            return self._mk("old", t, w, None)
        mode = "ok" if reboot else self.mode
        if mode == "boot-silent" or (mode == "boot-silent-after-cycle"
                                     and self.session != self.program_session):
            return self._mk("new", t, w, None)
        b = BANNER_AT
        spec = {"bad-spec": "err,signals,range",
                "old-spec": f"spec,config={self.config},chan=D0:a|D1:b"}.get(
            mode, f"spec,config={self.config},signals={SIGNALS_ALL}")
        start_at = {"early-start": b, "end-first": b + (BOOT_DELAY_MS + 50) * MS}.get(
            mode, b + BOOT_DELAY_MS * MS)
        pre = [(b, _rec(f"boot,rig_fake,chip={self.chip},sys_clk_khz={clk},dwt_cyccnt=yes"), "boot"),
               (b, _rec(spec), "err" if mode == "bad-spec" else "spec")]
        if mode == "partial-line":
            pre += [(0, "\x00", "out"),                      # garbage byte at power-on
                    (start_at - MS, "progress 1/3", "out")]   # printf without newline
        if mode == "end-first":
            pre.append((b + BOOT_DELAY_MS * MS, _rec("!rig,end"), "end"))
        if mode == "lookalike":
            pre += [(b + 50 * MS, s + "\r\n", "out") for s in LOOKALIKES]
        if mode != "no-start":
            pre.append((start_at, _rec("!rig,start"), "start"))
        pre.append((b + OUT_AFTER, "fake app ready\r\n", "out"))
        w.send(pre)
        a = w.first("start")
        if a is None:
            return self._mk("new", t, w, None)
        n = span_samples(self.frames)
        post = []
        if mode == "dup-start":
            post.append((a + 20 * MS, _rec("!rig,start"), "start"))
        if mode == "lookalike":
            post += [(a + 25 * MS, s + "\r\n", "out") for s in LOOKALIKES]
        if mode != "no-end":
            post.append((a + n, _rec("!rig,end"), "end"))
        post.append((a + n + OUT_AFTER, "fake app done\r\n", "out"))
        w.send(post)
        mask = 0xFF & ~(1 << QUIET_SIGNAL) if mode == "quiet" else 0xFF
        return self._mk("new", t, w, a, mask)

    def _mk(self, image: str, t: float, w: _Wire, anchor: int | None, mask: int = 0xFF) -> _Run:
        em = [(t + off * DT_S, raw, tag) for off, raw, tag in w.items]
        return _Run(image, self.session, t, em, anchor, mask)

    def program(self, config: str) -> None:
        self.config = ("stale_" if self.mode == "config-mismatch" else "") + config
        self.image = "new"
        self.program_session = self.session
        self.boot(self.grid(self.clock.now()))     # openocd's final 'reset'

    def hang(self) -> None:
        """Wedged like a stuck USB read: no pump, no cancel; only SIGKILL ends it.
        Tests set `unhang` to let the thread go."""
        self.unhang.wait()
        raise MeterError("fake: released from hang")

    # -- samples -----------------------------------------------------------------
    def samples(self, a: int, b: int) -> tuple[np.ndarray, np.ndarray]:
        """Stream samples [a, b): 0 while unpowered, idle while powered, the
        selftest span of each run from its start line on."""
        cur = np.zeros(b - a, dtype=np.float32)
        bits = np.zeros(b - a, dtype=np.uint8)

        def rng(t0: float, t1: float) -> tuple[int, int]:
            lo = max(a, self.index(t0))
            hi = b if t1 == math.inf else min(b, self.index(t1))
            return lo, hi

        for t_on, t_off in self.power:
            lo, hi = rng(t_on, t_off)
            cur[max(lo - a, 0):max(hi - a, 0)] = IDLE_UA
        for run in self.runs:
            if run.anchor is None:
                continue
            s_cur, s_bits = _span(self.frames)
            s0 = self.index(run.t_boot) + run.anchor
            lo, hi = rng(run.t_boot, run.t_end)
            lo, hi = max(lo, s0), min(hi, s0 + len(s_cur))
            if lo >= hi:
                continue
            cur[lo - a:hi - a] = s_cur[lo - s0:hi - s0]
            bits[lo - a:hi - a] = s_bits[lo - s0:hi - s0] & run.mask
        return cur, bits

    # -- ground truth for tests ---------------------------------------------------
    @property
    def truth(self) -> dict:
        """Stream sample indices (None before meter.start()) of the latest
        power-on and of every record the new image sent in this power session.
        start_sample is the first start, end_sample the first end after it.
        Records scheduled but not yet sent are included until a cut drops them."""
        if self.t_stream0 is None or not self.power:
            return {"power_on_sample": None, "boot_samples": [], "start_sample": None,
                    "end_sample": None, "events": []}
        events = [(self.index(t), tag) for r in self.runs
                  if r.image == "new" and r.session == self.session
                  for t, _, tag in r.emitted() if tag != "out"]
        start = next((s for s, tag in events if tag == "start"), None)
        end = next((s for s, tag in events if tag == "end" and start is not None and s > start), None)
        return {"power_on_sample": self.index(self.power[-1][0]),
                "boot_samples": [s for s, tag in events if tag == "boot"],
                "start_sample": start, "end_sample": end, "events": events}

    def trouble(self) -> bool:
        return self.trouble_at is not None and self.clock.now() >= self.trouble_at


class FakeMeter:
    def __init__(self, st: _State):
        self.st = st
        self._running = False
        self._n = 0                 # samples handed out
        self._k = 0                 # Blocks handed out
        self._polls = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._running = False
        self.st.power_off()
        _log_off(self.st.entry)

    def power_on(self):
        self.st.power_on()

    def power_off(self):
        self.st.power_off()

    def start(self):
        self.st.t_stream0 = self.st.clock.now()
        self._running, self._n, self._k, self._polls = True, 0, 0, 0

    def stop(self):
        self._running = False       # undelivered samples are gone, as on the PPK2

    def poll(self) -> list[Block]:
        st = self.st
        if not self._running:
            return []
        if st.trouble():
            if st.mode == "hw-fail":
                raise MeterError("fake: PPK2 fetch thread died (RIG_FAKE_MODE=hw-fail)")
            if st.mode == "hang" and st.hang_at == "measure":
                st.hang()
            if st.mode == "meter-stall":
                return []
        self._polls += 1
        if self._polls % EMPTY_POLL_EVERY == 0:
            return []
        now, out = st.clock.now(), []
        while True:
            n = self._n + BLOCK
            t_read = st.t_stream0 + n * DT_S + READ_LAT_S[self._k % len(READ_LAT_S)]
            if t_read + st.lag > now:
                break
            cur, bits = st.samples(self._n, n)
            out.append(Block(cur, bits, t_read, n))
            self._n, self._k = n, self._k + 1
        return out

    def collect(self, seconds: float) -> tuple[np.ndarray, np.ndarray]:
        """Hand tools: `seconds` of samples, built on poll() like Ppk2Rig."""
        want = int(round(seconds * SAMPLE_RATE_HZ))
        own = not self._running
        if own:
            self.start()
        cur, bits, got = [], [], 0
        last = self.st.clock.now()
        try:
            while got < want:
                blocks = self.poll()
                for blk in blocks:
                    cur.append(blk.current_uA)
                    bits.append(blk.bits)
                    got += len(blk.bits)
                if blocks:
                    last = self.st.clock.now()
                elif self.st.clock.now() - last > self.st.lag + STALL_GIVE_UP_S:
                    raise MeterError("fake: no samples (RIG_FAKE_MODE=meter-stall?)")
                else:
                    self.st.clock.sleep(PUMP_S)
        finally:
            if own:
                self.stop()
        return np.concatenate(cur)[:want], np.concatenate(bits)[:want]


class FakeFlasher:
    def __init__(self, st: _State):
        self.st = st

    def _busy(self, what: str, dur: float, budget_s: float, pump) -> None:
        """openocd running: pump() every PUMP_S; killed when the budget is spent."""
        clock = self.st.clock
        end = clock.now() + min(dur, budget_s)
        while True:
            pump()
            left = end - clock.now()
            if left <= 0:
                break
            clock.sleep(min(PUMP_S, left))
        if dur > budget_s:
            raise FlashError(f"fake: openocd {what} killed after its budget of {budget_s:.2f} s")

    def detect(self, budget_s: float, pump) -> str:
        self._busy("detect", self.st.detect_s, budget_s, pump)
        if not self.st.powered:
            raise FlashError("fake: no known chip behind the probe: is the DUT powered?")
        if self.st.mode == "wrong-chip":
            return "rp2040" if self.st.chip == "rp2350" else "rp2350"
        return self.st.chip

    def program(self, elf: pathlib.Path, budget_s: float, pump) -> None:
        elf = pathlib.Path(elf)
        if not elf.is_file():
            raise FlashError(f"fake: elf not found: {elf}")
        if not self.st.powered:
            raise FlashError("fake: no known chip behind the probe: is the DUT powered?")
        if self.st.mode == "hang" and self.st.hang_at == "setup":
            self.st.hang()
        self.st.cut(self.st.grid(self.st.clock.now()))     # openocd halts the old core first
        self._busy("program", self.st.flash_s, budget_s, pump)
        try:                                   # echo the submitter's config id like a
            m = tomllib.loads((elf.parent / "manifest.toml").read_text())   # real build
            cid = m["firmware"]["config_id"]
        except (OSError, ValueError, KeyError):
            cid = "unknown"
        self.st.program(cid)


class FakeUart:
    def __init__(self, st: _State):
        self.st = st
        self._running = False
        self._t_start = 0.0
        self._buf = ""                  # bytes of the line not yet terminated
        self._run, self._em, self._ch = 0, 0, 0    # cursor in st.runs

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._running = False

    def drain(self):
        """Like reset_input_buffer(): everything received so far is dropped."""
        self.st.stale_cdc = ""
        self._advance(self.st.clock.now())
        self._buf = ""

    def start(self):
        if self._running:
            raise RuntimeError("fake: UART reader already running")
        self._running = True
        self._t_start = self.st.clock.now()

    def poll(self) -> list[UartLine]:
        if not self._running:
            return []
        if self.st.mode == "uart-fail" and self.st.trouble():
            # same type and prefix as SerialUart.poll when its reader thread dies
            raise RuntimeError("UART reader failed: fake (RIG_FAKE_MODE=uart-fail)")
        return self._advance(self.st.clock.now())

    def stop(self) -> list[UartLine]:
        if not self._running:
            return []
        lines = self._advance(self.st.clock.now())
        self._running = False
        return lines

    def _line(self, out: list[UartLine], t: float) -> None:
        text, self._buf = self._buf.rstrip("\r"), ""
        if text:
            t = max(t, self._t_start)              # bytes buffered before start(): read then
            out.append(UartLine(text, t, self.st.wall(t)))

    def _advance(self, now: float) -> list[UartLine]:
        out: list[UartLine] = []
        st = self.st
        if st.stale_cdc:
            for c in st.stale_cdc:
                if c == "\n":
                    self._line(out, self._t_start)
                else:
                    self._buf += c
            st.stale_cdc = ""
        while self._run < len(st.runs):
            run = st.runs[self._run]
            if run.t_boot > now:
                break
            while self._em < len(run.emissions):
                t_emit, raw, _ = run.emissions[self._em]
                if t_emit >= run.t_end:            # cut: the rest was never sent
                    self._em = len(run.emissions)
                    break
                if t_emit > now:
                    return out
                while self._ch < len(raw):
                    t = t_emit + (self._ch + 1) * BYTE_S
                    if t > now:
                        return out
                    c = raw[self._ch]
                    self._ch += 1
                    if c == "\n":
                        self._line(out, t)
                    else:
                        self._buf += c
                self._em, self._ch = self._em + 1, 0
            if run.t_end > now:                    # may still be cut or send more
                return out
            self._run, self._em, self._ch = self._run + 1, 0, 0
        return out


class FakeBackend:
    name = "fake"

    def __init__(self, clock=None):
        self._clock = clock
        self._states: dict[str, _State] = {}

    def _st(self, entry: RigEntry) -> _State:
        if entry.rig_id not in self._states:
            self._states[entry.rig_id] = _State(entry, self._clock)
        return self._states[entry.rig_id]

    def health(self, entry: RigEntry) -> str | None:
        return "fake: unhealthy (RIG_FAKE_MODE)" if _mode() == "unhealthy" else None

    def force_off(self, entry: RigEntry) -> None:
        if entry.rig_id in self._states:
            self._states[entry.rig_id].power_off()
        _log_off(entry)

    def meter(self, entry: RigEntry) -> FakeMeter:
        return FakeMeter(self._st(entry))

    def flasher(self, entry: RigEntry) -> FakeFlasher:
        return FakeFlasher(self._st(entry))

    def uart(self, entry: RigEntry) -> FakeUart:
        return FakeUart(self._st(entry))
```

- [ ] **Step 5: Run the tests and check they pass**

Run: `uv run pytest tests/test_fake.py -q`

Expected: `42 passed` in under about 2 s. Nothing sleeps for real, because every test uses `ManualClock`. The two hang tests each block a daemon thread for 0.2 s before `unhang` releases it.

Then run `grep -n "serial" rig/fake.py tests/test_fake.py`. It must print nothing. Neither file imports pyserial any more.

- [ ] **Step 6: Check that the remaining red tests are the expected ones**

Run: `uv run pytest tests -q --continue-on-collection-errors`

Every failure or error must fall into one of the groups below. Anything else is a regression from this task, and you must fix it before you commit.

| Group | Tests | Why they fail | Fixed by |
|---|---|---|---|
| Collection errors | `tests/test_analysis.py`, `tests/test_results.py`, `tests/test_ctl.py` | `ImportError: cannot import name 'MARKERS'` / `'build_period'` / `'NAMES'` from `rig.synth`. These are training tests or fixtures that spec §11.1 removes. | Task 9 rewrites or deletes them |
| Collection errors | `tests/test_rig_remote.py` | Its line 23 imports from `tests.test_ctl`, so it fails along with that file. | Task 9 / Task 12 |
| Failures | `tests/test_run.py` | The old `run.py` drives the fake through `read_for()`, `collect()` and `detect()` without a budget. | Task 7 |
| Failures | `tests/test_daemon.py`, `tests/test_e2e_fake.py` | The rig-run child process runs the old `run.py` against the new fake. | Tasks 7, 8, 11 |
| Pre-existing | `tests/test_version.py::test_describe_uses_git_describe_when_present` | Known failure, see Global Constraints. | — |
| Earlier tasks | Whatever Tasks 2–5 declare red until Task 7 | Already red before this task. | As those tasks say |

Then run `grep -rnE "rig\.synth|from \.synth|RIG_FAKE_BATCH" rig tests`. The only files it may list are `rig/fake.py`, `tests/test_fake.py` and the test modules in the table above.

- [ ] **Step 7: Commit**

```bash
git add rig/fake.py rig/synth.py tests/test_fake.py
git commit -m "$(cat <<'EOF'
fake + synth: block-streaming fake meter, byte-level fake UART, selftest pattern

synth reproduces the selftest firmware's span (FRAMES=20 x 100 ms, signal n
high n+1 ms, load while signal 7 high, 50 ms sync gaps); the training synth
is gone. The fake meter streams 10 000-sample Blocks with delivery lag
RIG_FAKE_LAG_S and exact read stamps; the fake UART emits records as bytes
with leading CRLF, keyed to the same clock; _State.truth gives the exact
stream sample of every record. Modes per spec §10; flasher takes
(budget_s, pump); uart-fail raises RuntimeError("UART reader failed: ...")
like SerialUart.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
EOF
)"
```

**Notes for reviewer:**
- **Speed knob (differs from the task text).** The task asked for a sample clock driven by `time.monotonic()` and scaled by `RIG_RUN_FAST` or a FAKE_SPEED. The fake does not scale its clock, for two reasons:
  - rig-run stamps `t_flash`, `t_on` and its deadlines with the real `time.monotonic()`, so a scaled clock would break the freshness checks.
  - `OffsetEstimator` maps at a fixed 10 µs, so a scaled clock would push the offset estimate off.

  Instead, `RIG_RUN_FAST` shortens the fake firmware to `FAST_FRAMES = 3` frames, a 50 ms detect and a 50 ms flash. `RIG_FAKE_FRAMES=20` restores a full selftest-shaped span, and Task 11 (or any selftest check run through the fake) must set it. `tests/test_fake.py` stays fast by injecting a `ManualClock` through `FakeBackend(clock=...)`.
- **Lag versus `t_read`.** `Block.t_read` is the time the block's last sample was taken, plus a cyclic 0–4 ms latency that is 0 on every fifth block. `RIG_FAKE_LAG_S` only delays when `poll()` hands the block out. This keeps the envelope estimate exact while cuts are pending. If the lag were part of `t_read`, every cut would land 120 ms early.
- **Truth semantics.** In `truth`, `start_sample` is the sample where the start record begins on the wire. A UART line is stamped when its own `\n` arrives, at `t_emit + tx_time_s(text)`. The mapping is therefore exact as long as `tx_time_s` = (len + 4) × 10 / 115200, as in the contract. Records go out one after another, so in `early-start` the start record begins only once spec has finished transmitting, and the span pattern is anchored at that point.
- **uart-fail exception (revised).** `FakeUart.poll` now raises `RuntimeError("UART reader failed: fake (RIG_FAKE_MODE=uart-fail)")`. That matches Task 2's `SerialUart.poll` and Task 7's `pytest.raises(RuntimeError)`. The `serial` import has been dropped from both `rig/fake.py` and the test.
  - The contract header only fixes `SerialUart.poll`'s signature, not its exception, so the type follows Task 2's text as the critic quoted it. If Task 2 changes, update this raise as well.
  - `MeterError` is also a `RuntimeError`. If Task 7 needs to tell UART failures from meter failures, it must catch `MeterError` first or match on the "UART reader failed" prefix. The fake test checks that the error is not a `MeterError`.
- **`bad-spec`.** It sends `err,signals,range` (spec §4.1) in place of the spec line and still sends a start. rig-run fails it either through "start before a valid spec line" or by treating the err record as an invalid spec.
- **`hang` has two sites.**
  - By default it blocks in `meter.poll()` 0.3 s after the start line (watchdog stage 2).
  - With `RIG_FAKE_HANG_AT=setup` it blocks in `program()` instead (stage 1).

  Neither site calls `pump`, so only SIGKILL ends the process.
- **Removed modes and env var.** `no-d0`, `spec-mismatch`, `slow-window`, `no-acc` and `RIG_FAKE_BATCH` are gone. Tasks 7, 8 and 11 rewrite the tests that use them.
- **Stale Protocols.** The `Flasher`, `Meter` and `UartSource` Protocols in `rig/backends.py` keep their old signatures unless Tasks 3 and 7 update them. This task leaves them alone on purpose, to avoid conflicts.
- **Validation.** The earlier draft passed 42 tests in 0.6 s, but only in a scratch copy against stubs of the Task 2–5 names shaped like the contract, not the real modules. A real-clock smoke run with `RIG_RUN_FAST` also mapped both start and end exactly onto `truth`. The uart-fail revision has not been re-run. Re-run Step 5 against the real modules before you commit.

---

### Task 7: rig-run state machine, flasher budgets, result writers

Spec: §4.3 (the whole table), §5–§5.3, §6, §8, §8.1 and §8.2. Read them before you start.

**Files:**
- Modify: `rig/results.py`. Rewrite it: add `UartCsv`, `iso_ms` and an atomic `write_meta`. Remove `write_trace` and `write_uart_csv`.
- Modify: `rig/flash.py`. Rewrite it so openocd runs through `Popen` under a time budget with a pump callback. Add `FlashTimeout`. Detection runs `init; reset halt; shutdown`, so the old image stays halted until `program` (spec §4.3). The positional signatures that the root `flash.py` hand tool uses keep working.
- Modify: `rig/backends.py`. Change only the `Flasher` Protocol and add one import.
- Modify: `rig/fake.py` (from Task 6). `FakeFlasher._busy` raises `rig.flash.FlashTimeout(step, 1, 1, budget_s)` with step `"detect"` or `"flash"`. Before this it raised a plain `FlashError`. `FlashTimeout` does not exist while Task 6 runs, so this change belongs here.
- Create: `rig/session.py`. The §4.3/§6 state machine: `Session`, `RunError`, `Canceled`, `check_spec`, `no_start_message`, `MAX_EVENTS_IN_META`, `MAX_WARNINGS_IN_META`.
- Modify: `rig/run.py`. Rewrite it: `Job`, `run_job`, `main`, signal handling, cleanup and analysis.
- Test: `tests/test_results.py` (rewrite), `tests/test_flash.py` (rewrite), `tests/test_fake.py` (one test changes), `tests/test_session.py` (new), `tests/test_run.py` (rewrite).
- Delete: `tests/test_capture.py`. It imports `R.write_trace` and `R.write_uart_csv`, which this task removes. It tests the repeat model, and Task 9 removes `rig/capture.py`.

**Interfaces:**
- Consumes (exact contract names):
  - `rig.manifest`: `Manifest` (`max_duration_s`, `timeout_s`, `start`), `load_manifest`, `elf_path`.
  - `rig.uart`: `CONTROL_START`, `CONTROL_END`, `clean`, `control_event`, `parse_banner`, `FirmwareSpec(name, chip, sys_clk_khz, dwt_cyccnt, signals, fields, config)`, `SpecError`, `UartLine(text, t_mono, t_wall)`. `SerialUart.stop()` returns `[]` when no reader is running.
  - `rig.backends`: `Block(current_uA, bits, t_read, n_total)`, `FlashError`, `get_backend`, `Backend`.
  - `rig.sync`: `OffsetEstimator(dt_s, window_s)` with `.add`, `.ready`, `.offset`, `.spread` and `.sample_at`; and `tx_time_s`.
  - `rig.trace`: `TraceWriter(res_dir)` with `.n`, `.append`, `.truncate` and `.close`; and `open_trace(res_dir) -> (cur, bits, notes)`.
  - `rig.channels`: `SCHEMA`, `analyze_trace(cur, bits, driven)`, `write_channels_csv`, `read_channels_csv`.
  - `rig.signals`: `N_SIGNALS`, `signal_name`, `SAMPLE_RATE_HZ`, `DT_S`, `VDD_V`.
  - `rig.synth`: `FRAMES` (= 20), `build_selftest_span()`.
  - `rig.fake.FakeBackend` (Task 6), all modes of §10, and these environment variables:
    - `RIG_FAKE_MODE` and `RIG_FAKE_LAG_S` (default 0.12).
    - `RIG_FAKE_OFF_LOG`: the meter's `__exit__` and `force_off` append `off <rig_id>`.
    - `RIG_RUN_FAST`: detect and flash take 0.05 s each instead of 0.3 s and 1.0 s, and the fake plays `FAST_FRAMES = 3` frames.
    - `RIG_FAKE_FRAMES`: overrides the frame count. The tests set it to `20` so that `build_selftest_span()` stays the reference.
- What these tests take from the Task 6 draft (`FakeFlasher` was checked against that draft):
  1. `FakeFlasher.detect(budget_s, pump) -> str` and `FakeFlasher.program(elf, budget_s, pump)`. `_busy` calls `pump()` every `PUMP_S`, starting before the first sleep, and lets its exceptions through. `program()` checks the elf and the power, then runs `_busy`.
  2. In ok mode, with `RIG_FAKE_FRAMES = FRAMES`, the samples between the firmware's `!rig,start` and `!rig,end` are exactly `synth.build_selftest_span()`. All eight signals are driven.
  3. Blocks hold 10 000 samples (0.1 s). Each is stamped with its read time and delivered `RIG_FAKE_LAG_S` later.
  4. A UART line's `t_mono` is the moment its own `\n` arrived, which is the event plus `tx_time_s(line)`.
  5. In boot mode, `power_off`/`power_on` restarts the fake firmware, which then emits boot, spec, start and end again.
- Produces:
  - `rig/results.py`:
    - `UartCsv(path)` with `.write(phase, line, event="")`, `.flush()` and `.close()`.
    - `write_meta(path, meta)`: atomic, and drops `None` values at every level.
    - `iso_ms(t_wall) -> str`.
  - `rig/flash.py`:
    - Constants `OPENOCD_MAX_S = 60`, `POLL_S` and `RETRY_PAUSE_S`.
    - `FlashTimeout(FlashError)` with `.step`, `.attempt`, `.attempts` and `.budget_s`.
    - `detect_chip(probe_serial, khz=…, log=None, budget_s=OPENOCD_MAX_S, pump=None)`. Each target is probed with `init; reset halt; shutdown`.
    - `program(elf, probe_serial, target, khz=…, retries=2, log=None, verify=True, reset=True, budget_s=OPENOCD_MAX_S, pump=None)`.
    - `OpenocdFlasher.detect(budget_s, pump) -> str` and `OpenocdFlasher.program(elf, budget_s, pump) -> None`.
  - `rig/session.py`:
    - `RunError`, `Canceled`, `check_spec`, `no_start_message(manifest) -> str`, `MAX_EVENTS_IN_META = 100`, `MAX_WARNINGS_IN_META = 20`, `WARN_LOG_FIRST = 10`, `WARN_LOG_EVERY = 1000`, and the states `WAIT`, `MEASURING`, `DRAIN` and `DONE`.
    - `Session(manifest, entry, uart_csv, log, new_writer, *, pre_start_s, sync_window_s, deadline=math.inf, wall_minus_mono=None)` with `.handle_line`, `.add_blocks`, `.resolve(now, cut_wait_s)`, `.begin_at(t_on)`, `.end_by_wall_clock()` and `.meta()`. `deadline` is the monotonic `t0 + timeout_s`: a `start` stamped after it, or a `t_on` after it, is not accepted.
    - Warnings are aggregated: `.warning_counts` (a `Counter` per kind), `.warnings` (the first `MAX_WARNINGS_IN_META` distinct messages), `.warnings_total`. Each kind is logged the first `WARN_LOG_FIRST` times, then every `WARN_LOG_EVERY`th time with its count.
  - `rig/run.py`:
    - `run_job(entry, job_dir, backend, log, cancel: threading.Event | None = None) -> None`.
    - Re-exports `RunError`, `Canceled` and `check_spec`, so `rig.run.RunError` is still the public name.
    - All the binding constants.
    - `install_cancel_handlers(cancel) -> dict`.
  - `results/.measuring` is a TOML file with three keys:
    - `t_mono`: a float, the `CLOCK_MONOTONIC` time of the measurement start (the start line's stamp, or `t_on` in boot mode).
    - `t_wall`: an ISO string with milliseconds.
    - `max_duration_s`.
    
    The provisional `meta.toml` is written first, then the marker. The marker is **not** removed at the end, because rigd §5.4 chooses its kill deadline by whether the marker exists (Task 8 reads it).
  - Exit codes of `rig-run`:
    - `0`: the measurement ended by `end` or `max_duration`.
    - `1`: any error. That means `RuntimeError`, `ValueError` (including Manifest, Registry and Spec errors) and `OSError` (including ENOSPC).
    - `3`: `DeviceNotFound`.
    - `130`: `Canceled` (SIGTERM, SIGINT or a cancel event) and `KeyboardInterrupt`.

- [ ] **Step 1: Write the failing tests for the result writers**

Replace `tests/test_results.py` completely. The profile tests that used to be in it (energy rows, schema 1) go away together with the profile layer.

```python
import csv
import tomllib

import pytest

from rig import results as R
from rig.uart import UartLine

T = 1_791_000_000.0      # a wall clock (time.time())


def _rows(path):
    with path.open(newline="") as fh:
        return list(csv.reader(fh))


def test_uart_csv_columns_and_quoting(tmp_path):
    p = tmp_path / "uart.csv"
    u = R.UartCsv(p)
    u.write("pre", UartLine("boot,fw,chip=rp2350", 1.0, T))
    u.write("pre", UartLine("!rig,start", 1.1, T + 0.1234), "start")
    u.write("measure", UartLine("junk, with, commas", 1.2, T + 0.2))
    u.close()
    rows = _rows(p)
    assert rows[0] == ["phase", "t", "line", "event"]
    assert rows[1] == ["pre", R.iso_ms(T), "boot,fw,chip=rp2350", ""]
    assert rows[2][2:] == ["!rig,start", "start"]
    assert rows[3][2] == "junk, with, commas"
    assert p.read_text().splitlines()[3].endswith('"junk, with, commas",')


def test_iso_ms_has_milliseconds():
    s = R.iso_ms(T + 0.25)
    assert s.endswith(".250") and "T" in s


def test_uart_csv_is_readable_before_close(tmp_path):
    """Streamed: a job killed mid-span still leaves what the DUT said."""
    u = R.UartCsv(tmp_path / "uart.csv")
    u.write("preflash", UartLine("old image", 0.5, T))
    u.flush()
    assert _rows(tmp_path / "uart.csv")[1][:1] == ["preflash"]
    u.close()


def test_uart_csv_drops_control_characters(tmp_path):
    """A NUL from a power-on glitch would make csv readers fail ('line contains NUL')."""
    u = R.UartCsv(tmp_path / "uart.csv")
    u.write("pre", UartLine("\x00\x07boot,fw\r", 0.5, T))
    u.close()
    assert _rows(tmp_path / "uart.csv")[1][2] == "boot,fw"


def test_uart_csv_close_is_idempotent_and_final(tmp_path):
    u = R.UartCsv(tmp_path / "uart.csv")
    u.close()
    u.close()
    with pytest.raises(ValueError, match="closed"):
        u.write("post", UartLine("x", 0.0, T))


def test_write_meta_drops_none_at_every_level(tmp_path):
    p = tmp_path / "meta.toml"
    R.write_meta(p, {"chip": "rp2350", "wiring": 1, "band": None,
                     "signals": {"signal 0": {"ppk2": "D0", "gpio": None, "driven": True}},
                     "events": [{"t": "x", "action": "start"}]})
    assert tomllib.loads(p.read_text()) == {
        "chip": "rp2350", "wiring": 1,
        "signals": {"signal 0": {"ppk2": "D0", "driven": True}},
        "events": [{"t": "x", "action": "start"}]}


def test_write_meta_is_atomic(tmp_path, monkeypatch):
    p = tmp_path / "meta.toml"
    R.write_meta(p, {"end_reason": "incomplete"})

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(R.os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        R.write_meta(p, {"end_reason": "end"})
    assert tomllib.loads(p.read_text()) == {"end_reason": "incomplete"}
    assert sorted(x.name for x in tmp_path.iterdir()) == ["meta.toml"]   # no temp left


def test_write_meta_unserializable_keeps_the_old_file(tmp_path):
    p = tmp_path / "meta.toml"
    R.write_meta(p, {"a": 1})
    with pytest.raises(TypeError):
        R.write_meta(p, {"a": {1, 2}})
    assert tomllib.loads(p.read_text()) == {"a": 1}


def test_repeat_era_writers_are_gone():
    assert not hasattr(R, "write_trace") and not hasattr(R, "write_uart_csv")
```

- [ ] **Step 2: Run the tests and confirm they fail**

Run: `uv run pytest tests/test_results.py -q`
Expected: FAIL with `AttributeError: module 'rig.results' has no attribute 'UartCsv'` (and `iso_ms`). `test_repeat_era_writers_are_gone` fails as well.

- [ ] **Step 3: Implement `rig/results.py` and delete the repeat-era capture test**

Replace `rig/results.py` completely:

```python
"""Result files the core writes into <job>/results/ (spec §8)."""
from __future__ import annotations

import csv
import datetime as dt
import os
import pathlib

import tomli_w

from .uart import UartLine, clean

UART_COLUMNS = ("phase", "t", "line", "event")


def iso_ms(t_wall: float) -> str:
    """Wall clock (time.time()) as local ISO 8601 with milliseconds."""
    return dt.datetime.fromtimestamp(t_wall).isoformat(timespec="milliseconds")


class UartCsv:
    """uart.csv, streamed: one row per UART line as it arrives -- phase
    (preflash/pre/measure/post), receive time, line, control event or '' --
    so a killed job still leaves what the DUT said. rig-run flushes once per
    poll, not per line."""

    def __init__(self, path: pathlib.Path):
        self.path = pathlib.Path(path)
        self._fh = self.path.open("w", newline="")
        self._w = csv.writer(self._fh)
        self._w.writerow(UART_COLUMNS)
        self._fh.flush()

    def write(self, phase: str, line: UartLine, event: str = "") -> None:
        if self._fh is None:
            raise ValueError("uart.csv is closed")
        # clean(): a NUL from a power-on glitch would break every csv reader
        self._w.writerow([phase, iso_ms(line.t_wall), clean(line.text), event])

    def flush(self) -> None:
        if self._fh is not None:
            self._fh.flush()

    def close(self) -> None:
        """Flush and close; idempotent."""
        if self._fh is None:
            return
        fh, self._fh = self._fh, None
        fh.close()


def _drop_none(v):
    if isinstance(v, dict):
        return {k: _drop_none(x) for k, x in v.items() if x is not None}
    if isinstance(v, list):
        return [_drop_none(x) for x in v if x is not None]
    return v


def write_meta(path: pathlib.Path, meta: dict) -> None:
    """meta.toml atomically (temp file + os.replace): rigd, rigctl check or a
    kill mid-write see the previous or the new file, never half of one.
    None values are dropped at every level (TOML has no null)."""
    path = pathlib.Path(path)
    text = tomli_w.dumps(_drop_none(meta))          # TypeError before any file is touched
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        with tmp.open("w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
```

Delete the repeat-model test, which imports the removed writers.

Run: `git rm tests/test_capture.py`

- [ ] **Step 4: Run the tests and confirm they pass**

Run: `uv run pytest tests/test_results.py -q`
Expected: PASS (9 passed).

- [ ] **Step 5: Write the failing flasher tests**

Replace `tests/test_flash.py` completely:

```python
import logging
import subprocess
import time

import pytest

from rig import flash as F
from rig.backends import FlashError


class FakePopen:
    """Scripted openocd: each process pops (rc, output, run_s) from `script`;
    run_s None = never finishes on its own (hung SWD)."""
    script: list = []
    procs: list = []

    def __init__(self, cmd, stdout=None, stderr=None, text=None):
        assert stdout is subprocess.PIPE and stderr is subprocess.STDOUT and text
        self.cmd = cmd
        self.rc, self.out, run_s = FakePopen.script.pop(0)
        self.t_end = None if run_s is None else time.monotonic() + run_s
        self.killed = False
        self.returncode = None
        FakePopen.procs.append(self)

    def _done(self):
        return self.t_end is not None and time.monotonic() >= self.t_end

    def communicate(self, timeout=None):
        if not self.killed and not self._done():
            if timeout is None:
                raise AssertionError("unbounded wait on a running openocd")
            wait = timeout if self.t_end is None else min(timeout, self.t_end - time.monotonic())
            time.sleep(max(wait, 0.0))
            if not self._done():
                raise subprocess.TimeoutExpired(self.cmd, timeout)
        self.returncode = -9 if self.killed else self.rc
        return self.out, None

    def kill(self):
        self.killed = True


@pytest.fixture
def popen(monkeypatch):
    monkeypatch.setattr(F, "openocd_bin", lambda: "openocd")
    monkeypatch.setattr(F.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(F, "RETRY_PAUSE_S", 0.0)
    FakePopen.script, FakePopen.procs = [], []
    return FakePopen


@pytest.fixture
def elf(tmp_path):
    p = tmp_path / "a.elf"
    p.write_bytes(b"x")
    return p


def test_openocd_cmd_pins_adapter_serial(monkeypatch):
    monkeypatch.setattr(F, "openocd_bin", lambda: "/usr/bin/openocd")
    cmd = F.openocd_cmd("E664", "rp2350", 5000, ["init; shutdown"])
    assert cmd[:5] == ["/usr/bin/openocd", "-f", "interface/cmsis-dap.cfg",
                       "-c", "adapter serial E664"]
    assert "target/rp2350.cfg" in cmd and "adapter speed 5000" in cmd
    assert cmd[-1] == "init; shutdown"


def test_detect_chip_second_target(popen):
    popen.script = [(1, "Failed to connect multidrop", 0),
                    (0, "Info : [rp2040.core0] Cortex-M0+ r0p1 processor detected", 0)]
    assert F.detect_chip("E664") == "rp2040"
    assert "target/rp2350.cfg" in popen.procs[0].cmd and "target/rp2040.cfg" in popen.procs[1].cmd


def test_detect_halts_the_old_image(popen):
    """Spec §4.3: detection leaves the old image halted until program, so it
    cannot print a fresh-looking banner after t_flash."""
    popen.script = [(0, "Info : [rp2350.cm0] processor detected", 0)]
    assert F.detect_chip("E664") == "rp2350"
    assert "reset halt" in popen.procs[0].cmd[-1]
    assert popen.procs[0].cmd[-1] == "init; reset halt; shutdown"


def test_detect_chip_none(popen):
    popen.script = [(1, "no device found", 0), (1, "unable to open CMSIS-DAP device E664", 0)]
    with pytest.raises(FlashError, match="powered") as exc:
        F.detect_chip("E664")
    # openocd's text tells "DUT unpowered" apart from "wrong probe serial".
    assert "unable to open CMSIS-DAP device E664" in str(exc.value)


def test_program_retries_then_fails(popen, elf):
    popen.script = [(1, "x", 0), (1, "y", 0), (1, "z", 0)]
    with pytest.raises(FlashError, match="z") as exc:
        F.program(elf, "E664", "rp2350", retries=2)
    assert not isinstance(exc.value, F.FlashTimeout)
    assert len(popen.procs) == 3
    assert f"program {{{elf}}} verify reset exit" in popen.procs[0].cmd


def test_program_success_first_try(popen, elf):
    popen.script = [(0, "ok", 0)]
    F.program(elf, "E664", "rp2350")
    assert len(popen.procs) == 1


def test_program_without_verify_and_reset(popen, elf):
    """Hand tool only (flash.py --no-verify/--no-reset): flash and stay halted
    so a debugger can attach. rig-run never passes these."""
    popen.script = [(0, "ok", 0)]
    F.program(elf, "E664", "rp2350", verify=False, reset=False)
    assert popen.procs[0].cmd[-1] == f"program {{{elf}}} exit"


def test_hand_tool_positional_signatures_still_work(popen, elf):
    """Root flash.py calls detect_chip(serial, khz, log) and
    program(elf, serial, target, khz, retries, log, verify=, reset=)."""
    popen.script = [(0, "Info : [rp2350.cm0] processor detected", 0), (0, "ok", 0)]
    log = logging.getLogger("t")
    assert F.detect_chip("E664", 5000, log) == "rp2350"
    F.program(elf, "E664", "rp2350", 5000, 2, log, verify=True, reset=True)


def test_budget_kills_a_hanging_openocd(popen, elf):
    popen.script = [(0, "", None)]
    t = time.monotonic()
    with pytest.raises(F.FlashTimeout) as exc:
        F.program(elf, "E664", "rp2350", budget_s=0.2)
    assert time.monotonic() - t < 1.0
    assert popen.procs[0].killed
    assert (exc.value.step, exc.value.attempt, exc.value.attempts) == ("flash", 1, 3)
    assert "attempt 1/3" in str(exc.value)


def test_exhausted_budget_starts_no_openocd(popen):
    with pytest.raises(F.FlashTimeout, match="detect"):
        F.detect_chip("E664", budget_s=0)
    assert popen.procs == []


def test_retries_share_one_budget(popen, elf):
    popen.script = [(1, "x", 0.15), (1, "y", None)]
    with pytest.raises(F.FlashTimeout) as exc:
        F.program(elf, "E664", "rp2350", budget_s=0.3)
    assert exc.value.attempt == 2 and popen.procs[1].killed
    assert len(popen.procs) == 2


def test_pump_runs_while_openocd_works(popen, elf):
    popen.script = [(0, "ok", 0.3)]
    stamps = []
    F.program(elf, "E664", "rp2350", pump=lambda: stamps.append(time.monotonic()))
    assert len(stamps) >= 5
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert max(gaps) < 0.1           # far below rig-run's MAX_POLL_GAP_S = 0.5


def test_pump_exception_kills_openocd(popen):
    popen.script = [(0, "", None)]

    def cancel():
        raise RuntimeError("canceled")

    with pytest.raises(RuntimeError, match="canceled"):
        F.detect_chip("E664", pump=cancel)
    assert popen.procs[0].killed


def test_retry_pause_keeps_pumping(popen, elf, monkeypatch):
    monkeypatch.setattr(F, "RETRY_PAUSE_S", 0.1)
    popen.script = [(1, "x", 0), (0, "ok", 0)]
    calls = []
    F.program(elf, "E664", "rp2350", pump=lambda: calls.append(1))
    assert len(calls) >= 3           # the pause between attempts went through pump


def test_flasher_passes_budget_and_pump(monkeypatch, elf):
    seen = {}

    def fake_detect(serial, khz, log=None, **kw):
        seen["detect"] = kw
        return "rp2350"

    def fake_program(elf_, serial, target, khz, log=None, **kw):
        seen["flash"] = kw

    monkeypatch.setattr(F, "detect_chip", fake_detect)
    monkeypatch.setattr(F, "program", fake_program)
    fl = F.OpenocdFlasher("E664", "rp2350")
    p = lambda: None  # noqa: E731
    assert fl.detect(budget_s=12.5, pump=p) == "rp2350"
    fl.program(elf, budget_s=7.0, pump=p)
    assert seen == {"detect": {"budget_s": 12.5, "pump": p},
                    "flash": {"budget_s": 7.0, "pump": p}}
```

- [ ] **Step 6: Run the tests and confirm they fail**

Run: `uv run pytest tests/test_flash.py -q`
Expected: FAIL. The errors include `AttributeError: module 'rig.flash' has no attribute 'FlashTimeout'` and `TypeError: ... unexpected keyword argument 'budget_s'`. The tests with the scripted `Popen` also fail, because the old code calls `subprocess.run` and never reaches `FakePopen`.

- [ ] **Step 7: Implement `rig/flash.py` and the `Flasher` Protocol**

Replace `rig/flash.py` completely:

```python
"""openocd over the Debug Probe, pinned to one probe by `adapter serial`.

Every openocd call runs under a time budget (spec §5.1): Popen, waited on in
POLL_S steps that call the caller's pump (rig-run keeps polling meter and
UART and notices a cancel), killed when the budget runs out or the pump
raises. Retries share the step's budget. The hand tool flash.py calls the
same functions without a pump and with the default budget."""
from __future__ import annotations

import logging
import pathlib
import shutil
import subprocess
import time
from collections.abc import Callable

from .backends import FlashError

DEFAULT_ADAPTER_KHZ = 5000
TARGETS = ("rp2350", "rp2040")      # detection order
OPENOCD_MAX_S = 60                  # one detect or flash step, all attempts (spec §5.1)
POLL_S = 0.02                       # same cadence as rig-run's pump (run.POLL_S)
RETRY_PAUSE_S = 0.5                 # between flash attempts, inside the budget
_log = logging.getLogger(__name__)

Pump = Callable[[], None]


class FlashTimeout(FlashError):
    """openocd ran out of its budget and was killed. step/attempt/attempts
    let rig-run say what timeout_s was spent on."""

    def __init__(self, step: str, attempt: int, attempts: int, budget_s: float):
        super().__init__(f"openocd {step} ran out of its {max(budget_s, 0.0):.1f} s budget "
                         f"(attempt {attempt}/{attempts}); killed")
        self.step, self.attempt, self.attempts, self.budget_s = step, attempt, attempts, budget_s


def openocd_bin() -> str:
    exe = shutil.which("openocd")
    if not exe:
        raise FlashError("openocd not in PATH")
    return exe


def openocd_cmd(probe_serial: str, target: str, khz: int, commands: list[str]) -> list[str]:
    cmd = [openocd_bin(), "-f", "interface/cmsis-dap.cfg",
           "-c", f"adapter serial {probe_serial}",
           "-f", f"target/{target}.cfg",
           "-c", f"adapter speed {khz}"]
    for c in commands:
        cmd += ["-c", c]
    return cmd


def _run(cmd: list[str], budget_s: float, pump: Pump | None,
         step: str, attempt: int, attempts: int) -> tuple[int, str]:
    """openocd under a budget. pump() runs every POLL_S while it works; when
    the budget runs out or pump raises (cancel, stall, invalid banner),
    openocd is killed and reaped before the exception leaves."""
    if budget_s <= 0:
        raise FlashTimeout(step, attempt, attempts, budget_s)
    deadline = time.monotonic() + budget_s
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        while True:
            try:
                out, _ = proc.communicate(timeout=POLL_S)
                return proc.returncode, out or ""
            except subprocess.TimeoutExpired:
                pass                    # communicate() keeps what it read so far
            if time.monotonic() >= deadline:
                raise FlashTimeout(step, attempt, attempts, budget_s)
            if pump is not None:
                pump()
    except BaseException:
        proc.kill()
        proc.communicate()              # reap: no zombie, pipes closed
        raise


def _pause(seconds: float, pump: Pump | None) -> None:
    """Sleep that keeps pumping (rig-run's meter must not starve)."""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        if pump is not None:
            pump()
        time.sleep(min(POLL_S, left))


def detect_chip(probe_serial: str, khz: int = DEFAULT_ADAPTER_KHZ, log=None,
                budget_s: float = OPENOCD_MAX_S, pump: Pump | None = None) -> str:
    """Which target script talks to the chip behind this probe.

    RP2350 answers SWD DPv3, RP2040 DPv2 multidrop; the wrong script fails with
    'Failed to connect multidrop', which does not look like 'wrong chip'.
    All targets share one budget.

    `reset halt` (spec §4.3): the old image stays halted from detection until
    program, so it cannot print a fresh-looking banner after t_flash. Residual
    risk: whether the halt persists after openocd's shutdown is a hardware
    check (spec §12). If it does not, an old image that reboots by itself
    between t_flash and program's own halt could still emit a banner that
    looks fresh."""
    log = log or _log
    deadline = time.monotonic() + budget_s
    out = ""
    for i, tgt in enumerate(TARGETS, 1):
        rc, out = _run(openocd_cmd(probe_serial, tgt, khz, ["init; reset halt; shutdown"]),
                       deadline - time.monotonic(), pump, "detect", i, len(TARGETS))
        if rc == 0:
            core = next((l.split("]", 1)[-1].strip() for l in out.splitlines()
                         if "processor detected" in l), "?")
            log.info("chip detected: %s (%s)", tgt, core)
            return tgt
        log.info("  %s does not answer", tgt)
    raise FlashError(f"no known chip behind probe {probe_serial}: is the DUT "
                     f"powered and SWD connected?\n{out}")


def program(elf: pathlib.Path, probe_serial: str, target: str,
            khz: int = DEFAULT_ADAPTER_KHZ, retries: int = 2, log=None,
            verify: bool = True, reset: bool = True,
            budget_s: float = OPENOCD_MAX_S, pump: Pump | None = None) -> None:
    """verify/reset off is for the hand tool (flash.py) only, e.g. to attach a
    debugger to the freshly flashed, still halted chip. rig-run keeps both.
    All attempts and the pauses between them share budget_s."""
    log = log or _log
    tcl = (f"program {{{elf}}} " + ("verify " if verify else "")     # Tcl braces:
           + ("reset " if reset else "") + "exit")                    # no substitution
    cmd = openocd_cmd(probe_serial, target, khz, [tcl])
    deadline = time.monotonic() + budget_s
    attempts = retries + 1
    out = ""
    for attempt in range(1, attempts + 1):
        rc, out = _run(cmd, deadline - time.monotonic(), pump, "flash", attempt, attempts)
        if rc == 0:
            log.info("flashed %s via probe %s (%s)", elf.name, probe_serial, target)
            return
        log.warning("openocd failed (attempt %d/%d)", attempt, attempts)
        if attempt < attempts:
            _pause(min(RETRY_PAUSE_S, max(0.0, deadline - time.monotonic())), pump)
    raise FlashError(f"flashing {elf.name} failed after {attempts} attempts:\n{out}")


class OpenocdFlasher:
    def __init__(self, probe_serial: str, target: str,
                 khz: int = DEFAULT_ADAPTER_KHZ, log=None):
        self.probe_serial, self.target, self.khz, self.log = probe_serial, target, khz, log

    def detect(self, budget_s: float = OPENOCD_MAX_S, pump: Pump | None = None) -> str:
        return detect_chip(self.probe_serial, self.khz, self.log, budget_s=budget_s, pump=pump)

    def program(self, elf: pathlib.Path, budget_s: float = OPENOCD_MAX_S,
                pump: Pump | None = None) -> None:
        program(elf, self.probe_serial, self.target, self.khz, log=self.log,
                budget_s=budget_s, pump=pump)
```

In `rig/backends.py`, add `from collections.abc import Callable` next to the existing `import pathlib`. Then replace this `Flasher` Protocol block:

```python
class Flasher(Protocol):
    def detect(self) -> str: ...
    def program(self, elf: pathlib.Path) -> None: ...
```

with this one:

```python
class Flasher(Protocol):
    # budget_s: wall time for the whole step incl. retries (rig-run passes
    # min(OPENOCD_MAX_S, what timeout_s has left)); pump: called every POLL_S
    # while openocd runs and may raise -- openocd is killed then.
    def detect(self, budget_s: float, pump: Callable[[], None] | None) -> str: ...
    def program(self, elf: pathlib.Path, budget_s: float,
                pump: Callable[[], None] | None) -> None: ...
```

- [ ] **Step 8: Run the tests and confirm they pass**

Run: `uv run pytest tests/test_flash.py -q`
Expected: PASS (15 passed).

- [ ] **Step 9: Write the failing fake-flasher budget test**

The fake openocd has to fail the way the real one does, so that rig-run's timeout_s handling (`Job._openocd`) can be tested on the fake. In `tests/test_fake.py`, add one import after `from rig.backends import FlashError, MeterError, get_backend`:

```python
from rig.flash import FlashTimeout
```

Then replace `test_flasher_pumps_and_honours_budget` completely with:

```python
def test_flasher_pumps_and_honours_budget(elf):
    clock = ManualClock()
    be = F.FakeBackend(clock=clock)
    be.meter(ENTRY).power_on()
    calls = []
    t0 = clock.now()
    be.flasher(ENTRY).program(elf, BUDGET, lambda: calls.append(clock.now()))
    assert clock.now() - t0 == pytest.approx(F.FLASH_S)
    assert len(calls) >= F.FLASH_S / F.PUMP_S
    assert max(np.diff(calls)) <= F.PUMP_S + 1e-9                 # no gap in the pumping
    t0 = clock.now()
    with pytest.raises(FlashTimeout, match="budget") as exc:
        be.flasher(ENTRY).program(elf, 0.1, lambda: None)
    assert clock.now() - t0 == pytest.approx(0.1)
    assert isinstance(exc.value, FlashError)                      # callers catching FlashError still do
    assert (exc.value.step, exc.value.attempt, exc.value.attempts) == ("flash", 1, 1)
    assert exc.value.budget_s == 0.1
    with pytest.raises(FlashTimeout) as exc:
        be.flasher(ENTRY).detect(0.1, lambda: None)               # DETECT_S = 0.3 > 0.1
    assert exc.value.step == "detect"
```

- [ ] **Step 10: Run the test and confirm it fails**

Run: `uv run pytest tests/test_fake.py::test_flasher_pumps_and_honours_budget -q`
Expected: FAIL. The fake still raises a plain `FlashError("fake: openocd program killed after its budget ...")`, which `pytest.raises(FlashTimeout)` does not catch.

- [ ] **Step 11: Make `FakeFlasher` raise `FlashTimeout`**

In `rig/fake.py`, add one import after `from .backends import Block, FlashError, MeterError`:

```python
from .flash import FlashTimeout
```

Replace `FakeFlasher._busy` completely:

```python
    def _busy(self, step: str, dur: float, budget_s: float, pump) -> None:
        """openocd running: pump() every PUMP_S; killed when the budget is spent.
        Raises rig.flash.FlashTimeout like the real flasher (one attempt), so
        rig-run can tell 'timeout_s ran out during <step>' from a flash error."""
        clock = self.st.clock
        end = clock.now() + min(dur, budget_s)
        while True:
            pump()
            left = end - clock.now()
            if left <= 0:
                break
            clock.sleep(min(PUMP_S, left))
        if dur > budget_s:
            raise FlashTimeout(step, 1, 1, budget_s)
```

In `FakeFlasher.program`, change this call:

```python
        self._busy("program", self.st.flash_s, budget_s, pump)
```

to:

```python
        self._busy("flash", self.st.flash_s, budget_s, pump)
```

`FakeFlasher.detect` keeps `self._busy("detect", self.st.detect_s, budget_s, pump)`. There is no import cycle: `rig.flash` imports only `rig.backends`, and `rig.backends` imports `rig.fake` lazily inside `get_backend`.

- [ ] **Step 12: Run the fake tests and confirm they pass**

Run: `uv run pytest tests/test_fake.py -q`
Expected: PASS (all of them, including `test_pump_exception_propagates`).

- [ ] **Step 13: Write the failing `Session` tests (§4.3 table and pending cuts, no backend)**

Create `tests/test_session.py`:

```python
"""Session: the §4.3 event table and pending cuts (§6) with synthetic UART
lines and meter reads -- no backend, no sleeping."""
import csv
import dataclasses
import datetime as dt
import logging
import math

import numpy as np
import pytest

from rig.backends import Block
from rig.manifest import Manifest
from rig.registry import RigEntry
from rig.results import UartCsv, iso_ms
from rig.session import (DONE, DRAIN, MAX_EVENTS_IN_META, MAX_WARNINGS_IN_META, MEASURING,
                         WAIT, WARN_LOG_EVERY, WARN_LOG_FIRST, RunError, Session, check_spec)
from rig.signals import DT_S
from rig.sync import tx_time_s
from rig.trace import TraceWriter, open_trace
from rig.uart import CONTROL_END, CONTROL_START, FirmwareSpec, UartLine

ENTRY = RigEntry("rig-f", "rp2350", "P", "K", 1,
                 {f"d{n}": f"GP{n + 2}" for n in range(8)}, backend="fake")
MANIFEST = Manifest(elf="fw.elf", git_sha="abc", config_id="c", dut="rp2350",
                    rig_id=None, max_duration_s=10.0, timeout_s=60)
BOOT = "boot,fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes"
SPEC = "spec,config=c,signals=0|1"
O = 100.0                    # monotonic time of PPK2 sample 0
WALL = 1_791_000_000.0       # wall clock minus monotonic clock
BLOCK = 1000                 # samples per meter read (10 ms)
CUT_WAIT = 1.0
DEADLINE = O + 5.0           # t0 + timeout_s on the monotonic clock
TX_START, TX_END = tx_time_s(CONTROL_START), tx_time_s(CONTROL_END)
LOOKALIKES = ["x!rig,start", "!rig,start,1", "!rig,started", "!RIG,START",
              "log: !rig,end", "!rig, end"]


def L(text, t):
    return UartLine(text, t, WALL + t)


def at(sample):
    """Monotonic time at which PPK2 sample `sample` was taken."""
    return O + sample * DT_S


class Stream:
    """Synthetic PPK2 reads: sample i carries the current value i. Read k ends
    at sample (k+1)*BLOCK and is stamped latency(k) after its last sample; the
    session only sees it `lag` s after the stamp (the fetch queue)."""

    def __init__(self, lag=0.12, latency=lambda k: 0.0 if k % 5 == 0 else 0.003):
        self.k, self.lag, self.latency = 0, lag, latency

    def due(self, now):
        out = []
        while True:
            n_total = (self.k + 1) * BLOCK
            t_read = at(n_total) + self.latency(self.k)
            if t_read + self.lag > now:
                return out
            first = n_total - BLOCK
            out.append(Block(np.arange(first, n_total, dtype=np.float32),
                             np.zeros(BLOCK, np.uint8), t_read, n_total))
            self.k += 1


def make(tmp_path, pre_start_s=2.0, deadline=math.inf, **manifest):
    s = Session(dataclasses.replace(MANIFEST, **manifest), ENTRY,
                UartCsv(tmp_path / "uart.csv"), logging.getLogger("test-session"),
                lambda: TraceWriter(tmp_path), pre_start_s=pre_start_s,
                sync_window_s=2.0, deadline=deadline, wall_minus_mono=WALL)
    s.t_flash = O + 0.05
    return s


def drive(s, stream, lines, until, now=O, step=0.01):
    """Virtual clock in rig-run's pump order: due meter reads, then the UART
    lines whose delivery time passed (a line, or (deliver_at, line) for one
    read late), then resolve."""
    queue = sorted(((x if isinstance(x, tuple) else (x.t_mono, x)) for x in lines),
                   key=lambda p: p[0])
    while now <= until:
        s.add_blocks(stream.due(now))
        while queue and queue[0][0] <= now:
            s.handle_line(queue.pop(0)[1])
        s.resolve(now, CUT_WAIT)
        now += step
    return s


def banner(t, spec=SPEC):
    return [L(BOOT, t), L(spec, t + 0.001)]


def rows(s, tmp_path):
    s.uart_csv.close()
    with (tmp_path / "uart.csv").open(newline="") as fh:
        return list(csv.DictReader(fh))


# -- pending cuts (§6) ----------------------------------------------------

def test_cuts_are_exact_under_delivery_lag(tmp_path):
    s = make(tmp_path)
    lines = banner(O + 0.1) + [L(CONTROL_START, at(50_000) + TX_START), L("hello", O + 0.7),
                               L(CONTROL_END, at(100_000) + TX_END), L("bye", O + 1.3)]
    drive(s, Stream(lag=0.12), lines, O + 1.5)
    assert s.state == DONE and s.end_reason == "end"
    assert s.start_sample == 50_000 and s.writer.n == 50_000
    s.writer.close()
    cur, _, notes = open_trace(tmp_path)
    assert notes == [] and cur[0] == 50_000 and cur[-1] == 99_999
    assert [(r["phase"], r["line"], r["event"]) for r in rows(s, tmp_path)] == [
        ("pre", BOOT, ""), ("pre", SPEC, ""), ("pre", CONTROL_START, "start"),
        ("measure", "hello", ""), ("measure", CONTROL_END, "end"), ("post", "bye", "")]
    m = s.meta()
    assert m["start_sample"] == 50_000 and m["duration_s"] == 0.5 and m["end_reason"] == "end"
    assert m["events_total"] == 2 and [e["action"] for e in m["events"]] == ["start", "end"]
    t0 = dt.datetime.fromisoformat(m["measurement_start"]).timestamp()
    assert t0 == pytest.approx(WALL + at(50_000), abs=0.002)
    assert abs(m["stream_gap_ms"]) < 1e-6


def test_start_cut_is_pending_until_a_later_read_arrives(tmp_path):
    s = make(tmp_path)
    stream = Stream()
    t_start = at(50_000) + TX_START
    drive(s, stream, banner(O + 0.1) + [L(CONTROL_START, t_start)], t_start + 0.05)
    assert s.state == MEASURING and s.start_sample is None       # reads lag 0.12 s
    s.add_blocks(stream.due(t_start + 0.2))
    s.resolve(t_start + 0.2, CUT_WAIT)
    assert s.start_sample == 50_000


def test_max_duration_is_sample_exact(tmp_path):
    s = make(tmp_path, max_duration_s=0.3)
    drive(s, Stream(), banner(O + 0.1) + [L(CONTROL_START, at(50_000) + TX_START),
                                          L("late", O + 1.2)], O + 1.5)
    assert s.state == DONE and s.end_reason == "max_duration" and s.writer.n == 30_000
    s.writer.close()
    cur, _, _ = open_trace(tmp_path)
    assert cur[0] == 50_000 and cur[-1] == 79_999
    assert rows(s, tmp_path)[-1]["phase"] == "post"


def test_end_beyond_the_limit_ends_by_max_duration(tmp_path):
    """The end line arrives before the lagging samples reach max_duration, but
    its sample lies beyond the limit: the smaller index wins and names it."""
    s = make(tmp_path, max_duration_s=0.3)
    drive(s, Stream(lag=0.12), banner(O + 0.1) + [L(CONTROL_START, at(50_000) + TX_START),
                                                  L(CONTROL_END, at(81_000) + TX_END)], O + 1.5)
    assert s.end_reason == "max_duration" and s.writer.n == 30_000
    assert [r["event"] for r in rows(s, tmp_path) if r["line"] == CONTROL_END] == ["end"]


def test_start_older_than_the_pre_start_ring_is_clamped(tmp_path):
    s = make(tmp_path, pre_start_s=0.01)
    t_start = at(50_000) + TX_START
    late = (t_start + 0.3, L(CONTROL_START, t_start))       # read 0.3 s after its stamp
    drive(s, Stream(lag=0.0), banner(O + 0.1) + [late], t_start + 0.4)
    assert s.start_cut_clamped_ms > 250
    assert s.start_sample > 50_000
    s.writer.close()
    cur, _, _ = open_trace(tmp_path)
    assert cur[0] == s.start_sample
    assert s.meta()["start_cut_clamped_ms"] == s.start_cut_clamped_ms


def test_end_cut_waits_at_most_cut_wait_then_clamps(tmp_path):
    """The meter stops delivering right after the end line: after CUT_WAIT
    the end cut clamps to what arrived and records by how much."""
    s = make(tmp_path)
    t = at(90_000) + 0.05
    drive(s, Stream(), banner(O + 0.1) + [L(CONTROL_START, at(50_000) + TX_START),
                                          L(CONTROL_END, at(90_000) + TX_END)], t)
    assert s.state == DRAIN
    n = s.writer.n
    s.resolve(t + 0.5, CUT_WAIT)                 # no more reads: only the clock moves
    assert s.state == DRAIN
    s.resolve(t + CUT_WAIT + 0.1, CUT_WAIT)
    assert s.state == DONE and s.end_reason == "end" and s.writer.n == n
    assert s.end_cut_clamped_ms == pytest.approx((40_000 - n) * DT_S * 1e3, abs=0.02)


def test_wall_clock_backstop_ends_with_what_arrived(tmp_path):
    s = make(tmp_path, max_duration_s=0.3)
    drive(s, Stream(), banner(O + 0.1) + [L(CONTROL_START, at(50_000) + TX_START)], O + 0.7)
    n = s.writer.n
    assert s.state == MEASURING and 0 < n < 30_000
    s.end_by_wall_clock()
    assert s.state == DONE and s.end_reason == "max_duration" and s.ended_by_wall_clock
    assert s.writer.n == n and s.meta()["ended_by_wall_clock"] is True


def test_boot_mode_cut_lands_on_t_on(tmp_path):
    s = make(tmp_path, start="boot", max_duration_s=0.2)
    stream = Stream()
    drive(s, stream, banner(O + 0.1), O + 0.3)
    assert s.banner_ok
    s.begin_at(at(40_000))
    drive(s, stream, [], O + 1.0, now=O + 0.3)
    assert s.state == DONE and s.start_sample == 40_000 and s.writer.n == 20_000


@pytest.mark.parametrize("spec,ok", [(SPEC, True), ("spec,config=other,signals=0", False)])
def test_boot_mode_banner_after_the_span_is_still_validated(tmp_path, spec, ok):
    """§5.2: the span may end before the measured banner arrives; rig-run keeps
    reading UART until t_on + BOOT_BANNER_S, so the session must still parse
    a fresh banner in DRAIN/DONE (rows stay 'post')."""
    s = make(tmp_path, start="boot", max_duration_s=0.2)
    stream = Stream()
    drive(s, stream, banner(O + 0.1), O + 0.3)
    s.begin_at(at(40_000))
    drive(s, stream, [], O + 1.0, now=O + 0.3)
    assert s.state == DONE and s.end_reason == "max_duration" and not s.measured_banner_ok
    s.handle_line(L("tail of the cut run", at(40_000) - 0.01))    # before t_on: never parsed
    s.handle_line(L(BOOT, O + 1.01))
    if ok:
        s.handle_line(L(spec, O + 1.02))
        assert s.measured_banner_ok and s.reboots == 0 and s.warnings == []
    else:
        with pytest.raises(RunError, match="invalid banner"):
            s.handle_line(L(spec, O + 1.02))
        assert not s.measured_banner_ok
    assert s.state == DONE
    assert [r["phase"] for r in rows(s, tmp_path)][-3:] == ["post", "post", "post"]


def test_boot_mode_early_end_without_banner_leaves_it_pending(tmp_path):
    """`end` counts from t_on on with or without a measured banner; the
    banner is then still outstanding (rig-run's tail decides)."""
    s = make(tmp_path, start="boot")
    stream = Stream()
    drive(s, stream, banner(O + 0.1), O + 0.3)
    s.begin_at(at(40_000))
    drive(s, stream, [L(CONTROL_END, at(60_000) + TX_END)], O + 1.0, now=O + 0.3)
    assert s.state == DONE and s.end_reason == "end" and not s.measured_banner_ok
    for i, text in enumerate([BOOT, SPEC]):
        s.handle_line(L(text, O + 1.01 + i * 0.01))
    assert s.measured_banner_ok


# -- §4.3 table -----------------------------------------------------------

def test_lines_before_t_flash_are_never_parsed(tmp_path):
    s = make(tmp_path)
    for text in (BOOT, SPEC, CONTROL_START, CONTROL_END):
        s.handle_line(L(text, O + 0.01))                # before t_flash = O + 0.05
    s.handle_line(L(CONTROL_START, O + 0.06))           # after the flash, no fresh boot yet
    assert s.state == WAIT and not s.banner_ok
    assert [(r["phase"], r["event"]) for r in rows(s, tmp_path)] == [
        ("preflash", ""), ("preflash", ""), ("preflash", "ignored:before flash"),
        ("preflash", "ignored:before flash"), ("pre", "ignored:no fresh boot")]


def test_spec_and_start_in_one_read_start_the_measurement(tmp_path):
    s = make(tmp_path)
    for line in (L(BOOT, O + 0.2), L(SPEC, O + 0.2), L(CONTROL_START, O + 0.2)):
        s.handle_line(line)
    assert s.state == MEASURING and s.spec.signals == frozenset({0, 1})


@pytest.mark.parametrize("delta,accepted", [(-0.001, True), (0.0, True), (0.001, False)])
def test_start_is_accepted_only_up_to_the_deadline(tmp_path, delta, accepted):
    """§4.3: the start's own stamp decides, not when the line was read."""
    s = make(tmp_path, deadline=DEADLINE)
    for line in banner(DEADLINE - 0.5):
        s.handle_line(line)
    start = L(CONTROL_START, DEADLINE + delta)
    if accepted:
        s.handle_line(start)
        assert s.state == MEASURING
        assert rows(s, tmp_path)[-1]["event"] == "start"
    else:
        with pytest.raises(RunError, match="no measurement start within timeout_s=60"):
            s.handle_line(start)
        assert s.state == WAIT and s.writer is None
        assert rows(s, tmp_path)[-1]["event"] == "ignored:after timeout"


@pytest.mark.parametrize("delta,accepted", [(-0.001, True), (0.0, True), (0.001, False)])
def test_boot_mode_t_on_is_accepted_only_up_to_the_deadline(tmp_path, delta, accepted):
    """§5.2: timeout_s covers everything up to t_on."""
    s = make(tmp_path, start="boot", deadline=DEADLINE)
    for line in banner(O + 0.1):
        s.handle_line(line)
    if accepted:
        s.begin_at(DEADLINE + delta)
        assert s.state == MEASURING and s.t_on == DEADLINE + delta
    else:
        with pytest.raises(RunError, match="timeout_s=60 exhausted during boot power cycle"):
            s.begin_at(DEADLINE + delta)
        assert s.state == WAIT and s.t_on is None and s.writer is None


@pytest.mark.parametrize("lines,msg,event", [
    ([BOOT, CONTROL_START], "start before a valid spec line", "error:start before spec"),
    ([BOOT, SPEC, CONTROL_END], "end before start", "error:end before start"),
])
def test_protocol_errors_fail_at_once(tmp_path, lines, msg, event):
    s = make(tmp_path)
    with pytest.raises(RunError, match=msg):
        for i, text in enumerate(lines):
            s.handle_line(L(text, O + 0.1 + i * 0.01))
    assert rows(s, tmp_path)[-1]["event"] == event


@pytest.mark.parametrize("boot,spec,msg", [
    ("boot,fw,chip=rp2040,sys_clk_khz=125000,dwt_cyccnt=no", SPEC, "invalid banner.*rp2040"),
    (BOOT, "spec,config=other,signals=0", "invalid banner.*config other"),
    (BOOT, "err,signals,range", "invalid banner.*rejected its signal config"),
    (BOOT, "spec,config=c,chan=D0:window", "older rig_marker"),
])
def test_invalid_fresh_banner_fails_at_once(tmp_path, boot, spec, msg):
    s = make(tmp_path)
    s.handle_line(L(boot, O + 0.1))
    with pytest.raises(RunError, match=msg):
        s.handle_line(L(spec, O + 0.11))


def test_while_measuring_duplicate_start_and_reboot_only_warn(tmp_path):
    s = make(tmp_path)
    for i, text in enumerate([BOOT, SPEC, CONTROL_START, CONTROL_START, BOOT,
                              "spec,config=other,signals=0"]):
        s.handle_line(L(text, O + 0.1 + i * 0.01))
    assert s.state == MEASURING and s.reboots == 1 and s.spec.config == "c"
    assert any("duplicate start" in w for w in s.warnings)
    assert any("reset" in w for w in s.warnings) and any("invalid" in w for w in s.warnings)
    assert [r["event"] for r in rows(s, tmp_path)] == [
        "", "", "start", "ignored:duplicate start", "reboot", ""]


def test_lookalikes_are_ordinary_output(tmp_path):
    s = make(tmp_path)
    for line in banner(O + 0.1):
        s.handle_line(line)
    for text in LOOKALIKES:
        s.handle_line(L(text, O + 0.2))
    assert s.state == WAIT and s.events_total == 0
    assert [r["line"] for r in rows(s, tmp_path)][2:] == LOOKALIKES


def test_empty_lines_are_skipped(tmp_path):
    s = make(tmp_path)
    for text in ("", "\r", "  ", "\x00"):
        s.handle_line(L(text, O + 0.1))
    assert rows(s, tmp_path) == []


def test_boot_mode_events(tmp_path):
    s = make(tmp_path, start="boot")
    for i, text in enumerate([BOOT, SPEC, CONTROL_START, CONTROL_END]):   # unmeasured run
        s.handle_line(L(text, O + 0.1 + i * 0.01))
    assert s.banner_ok and s.state == WAIT
    t_on = O + 0.5
    s.begin_at(t_on)
    s.handle_line(L("tail of the cut run", t_on - 0.01))                 # stamped before t_on
    for i, text in enumerate([BOOT, SPEC, CONTROL_START, CONTROL_END]):   # measured cold boot
        s.handle_line(L(text, t_on + 0.1 + i * 0.01))
    assert s.measured_banner_ok and s.reboots == 0 and s.warnings == []
    assert s.state == DRAIN
    assert [(r["phase"], r["event"]) for r in rows(s, tmp_path)] == [
        ("pre", ""), ("pre", ""), ("pre", "ignored:before measurement"),
        ("pre", "ignored:before measurement"), ("pre", ""),
        ("measure", ""), ("measure", ""), ("measure", "ignored:boot mode"), ("measure", "end")]


def test_boot_mode_invalid_measured_banner_fails(tmp_path):
    s = make(tmp_path, start="boot")
    for line in banner(O + 0.1):
        s.handle_line(line)
    s.begin_at(O + 0.5)
    s.handle_line(L(BOOT, O + 0.6))
    with pytest.raises(RunError, match="invalid banner"):
        s.handle_line(L("spec,config=other,signals=0", O + 0.61))


def test_lines_after_an_error_are_post(tmp_path):
    s = make(tmp_path)
    s.closed = True
    s.handle_line(L(BOOT, O + 0.1))
    s.handle_line(L(CONTROL_START, O + 0.2))
    s.handle_line(L(CONTROL_START, O + 0.01))         # stamped before t_flash: still preflash
    assert s.state == WAIT
    assert [(r["phase"], r["event"]) for r in rows(s, tmp_path)] == [
        ("post", ""), ("post", ""), ("preflash", "ignored:before flash")]


def test_meta_caps_events(tmp_path):
    s = make(tmp_path)
    for _ in range(MAX_EVENTS_IN_META + 50):
        s.handle_line(L(CONTROL_START, O + 0.01))
    m = s.meta()
    assert m["events_total"] == MAX_EVENTS_IN_META + 50
    assert len(m["events"]) == MAX_EVENTS_IN_META
    assert m["events"][0] == {"t": iso_ms(WALL + O + 0.01), "phase": "preflash",
                              "line": CONTROL_START, "action": "ignored:before flash"}


def test_warning_flood_stays_bounded(tmp_path, caplog):
    """A firmware that prints !rig,start in a loop: meta, memory and run.log
    stay bounded, the counter stays exact."""
    s = make(tmp_path)
    for i, text in enumerate([BOOT, SPEC, CONTROL_START]):
        s.handle_line(L(text, O + 0.1 + i * 0.01))
    n = 100_000
    with caplog.at_level(logging.WARNING, logger="test-session"):
        for _ in range(n):
            s.handle_line(L(CONTROL_START, O + 0.2))
    s.uart_csv.close()
    m = s.meta()
    assert s.warning_counts["duplicate start"] == n and s.warnings_total == n
    assert m["warnings_total"] == n
    assert m["warnings"] == ["duplicate start ignored (measurement already running)"]
    assert m["events_total"] == n + 1 and len(m["events"]) == MAX_EVENTS_IN_META
    logged = [r.getMessage() for r in caplog.records if "duplicate start" in r.getMessage()]
    assert len(logged) == WARN_LOG_FIRST + n // WARN_LOG_EVERY          # 10 + 100
    assert f"{n} times" in logged[-1]


def test_warnings_in_meta_are_distinct_and_capped(tmp_path):
    s = make(tmp_path)
    extra = 10
    for i in range(MAX_WARNINGS_IN_META + extra):
        for _ in range(2):                                   # each message twice
            s._warn("end cut clamped", f"end cut clamped by {i}.0 ms")
    m = s.meta()
    assert m["warnings"] == [f"end cut clamped by {i}.0 ms" for i in range(MAX_WARNINGS_IN_META)]
    assert m["warnings_total"] == 2 * (MAX_WARNINGS_IN_META + extra)
    assert s.warning_counts == {"end cut clamped": 2 * (MAX_WARNINGS_IN_META + extra)}


# -- check_spec -----------------------------------------------------------

def _spec(**kw):
    base = dict(name="fw", chip="rp2350", sys_clk_khz=150000, dwt_cyccnt=True,
                signals=frozenset({0, 7}), fields={}, config="c")
    return FirmwareSpec(**{**base, **kw})


@pytest.mark.parametrize("kw,msg", [
    ({"chip": "rp2040"}, "chip rp2040"),
    ({"config": "other"}, "config other"),
    ({"sys_clk_khz": 200000}, "sys_clk 200000"),
])
def test_check_spec_rejects(kw, msg):
    with pytest.raises(RunError, match=msg):
        check_spec(_spec(**kw), MANIFEST, ENTRY)


def test_check_spec_signal_outside_logic_map():
    entry = dataclasses.replace(ENTRY, logic_map={"d0": "GP2"})
    with pytest.raises(RunError, match="signal 7.*D7"):
        check_spec(_spec(), MANIFEST, entry)


def test_check_spec_accepts_unreported_config_and_empty_logic_map():
    check_spec(_spec(config=None), MANIFEST, dataclasses.replace(ENTRY, logic_map={}))
```

- [ ] **Step 14: Run the tests and confirm they fail**

Run: `uv run pytest tests/test_session.py -q`
Expected: FAIL at collection with `ModuleNotFoundError: No module named 'rig.session'`.

- [ ] **Step 15: Implement `rig/session.py`**

Create `rig/session.py`:

```python
"""rig-run's state machine (spec §4.3, §5, §6).

rig-run's pump feeds it in arrival order -- meter blocks (add_blocks), UART
lines (handle_line), then resolve(now). No device I/O, no sleeping and no
clock of its own: stamps come with the data and `now` from the caller, so
the tests drive it with synthetic lines and reads.

Cuts are pending targets (§6). An event's sample index is computed once the
meter delivered a read stamped after the event; it is normally ahead of the
samples received when the line arrives. The start cut takes its samples from
the pre-start ring or discards incoming ones up to its index; the end cut
keeps appending up to its index and then truncates.

Warnings are aggregated (§5.3): counted per kind, the first
MAX_WARNINGS_IN_META distinct messages kept for meta, logging rate-limited --
a firmware that floods a warning condition cannot grow meta, memory or
run.log without bound.
"""
from __future__ import annotations

import collections
import logging
import math
import time
from collections.abc import Callable, Iterable

import numpy as np

from .backends import Block
from .manifest import Manifest
from .registry import RigEntry
from .results import UartCsv, iso_ms
from .signals import DT_S, SAMPLE_RATE_HZ
from .sync import OffsetEstimator, tx_time_s
from .trace import TraceWriter
from .uart import (CONTROL_END, CONTROL_START, FirmwareSpec, SpecError, UartLine,
                   clean, control_event, parse_banner)

EXPECTED_SYS_CLK_KHZ = {"rp2350": 150000, "rp2040": 125000}
MAX_EVENTS_IN_META = 100        # [[events]] in meta.toml; uart.csv keeps all of them
MAX_WARNINGS_IN_META = 20       # distinct warning messages in meta.toml (+ warnings_total)
WARN_LOG_FIRST = 10             # each warning kind: log the first N occurrences,
WARN_LOG_EVERY = 1000           # then every Nth with its count

# WAIT: before the measurement; MEASURING: span running; DRAIN: end decided,
# waiting for the end sample; DONE: trace cut, later lines are 'post'.
WAIT, MEASURING, DRAIN, DONE = "wait", "measuring", "drain", "done"


class RunError(RuntimeError):
    pass


class Canceled(RuntimeError):
    """SIGTERM/SIGINT or a cancel request; rig-run's pump raises it at a safe point."""


def check_spec(spec: FirmwareSpec, manifest: Manifest, entry: RigEntry) -> None:
    """Manifest = submitter's claim; spec line = flashed firmware's truth."""
    if spec.chip != entry.dut:
        raise RunError(f"firmware reports chip {spec.chip}, rig {entry.rig_id} is {entry.dut}")
    if spec.config is not None and spec.config != manifest.config_id:
        raise RunError(f"firmware config {spec.config} but manifest config_id "
                       f"{manifest.config_id}: wrong or stale .elf?")
    exp = EXPECTED_SYS_CLK_KHZ.get(entry.dut)
    if exp and abs(spec.sys_clk_khz - exp) > exp * 0.01:
        raise RunError(f"sys_clk {spec.sys_clk_khz} kHz, expected {exp} kHz for {entry.dut}")
    for n in sorted(spec.signals):
        if entry.logic_map and f"d{n}" not in entry.logic_map:
            raise RunError(f"firmware drives signal {n} but rig {entry.rig_id} has no "
                           f"D{n} wired (logic_map)")


def no_start_message(manifest: Manifest) -> str:
    """One message for both ways WAIT_START fails: the deadline passed, or a
    start stamped after it arrived (§4.3)."""
    return (f"no measurement start within timeout_s={manifest.timeout_s} "
            f"(no valid {CONTROL_START} from the firmware; see uart.csv)")


class Session:
    def __init__(self, manifest: Manifest, entry: RigEntry, uart_csv: UartCsv,
                 log: logging.Logger, new_writer: Callable[[], TraceWriter], *,
                 pre_start_s: float, sync_window_s: float, deadline: float = math.inf,
                 wall_minus_mono: float | None = None):
        self.manifest, self.entry, self.uart_csv, self.log = manifest, entry, uart_csv, log
        self._new_writer = new_writer
        self.deadline = deadline        # monotonic t0 + timeout_s: last stamp a start / t_on may carry
        self.mode = manifest.start
        self.n_max = round(manifest.max_duration_s * SAMPLE_RATE_HZ)
        self.est = OffsetEstimator(DT_S, sync_window_s)
        self._pre_start_n = round(pre_start_s * SAMPLE_RATE_HZ)
        self._wall = (time.time() - time.monotonic()) if wall_minus_mono is None else wall_minus_mono
        self.state = WAIT
        self.closed = False             # after an error / at cleanup: lines are only logged
        self.t_flash: float | None = None
        self.t_on: float | None = None
        # banner of the current fresh boot (§4.3)
        self._boot: str | None = None
        self._reboot = False            # current boot line came while measuring
        self.banner_ok = False          # current fresh boot has a valid spec
        self.spec: FirmwareSpec | None = None      # banner of the measured image
        self.measured_banner_ok = False            # boot mode: banner after t_on validated
        self.events: list[dict] = []
        self.events_total = 0
        self.reboots = 0
        self.warning_counts: collections.Counter[str] = collections.Counter()   # per kind
        self.warnings: list[str] = []   # first MAX_WARNINGS_IN_META distinct messages
        self.warnings_total = 0
        # stream
        self.n_seen = 0
        self._ring: collections.deque[tuple[int, np.ndarray, np.ndarray]] = collections.deque()
        self._ring_n = 0
        self.writer: TraceWriter | None = None
        # cuts
        self.t_start: float | None = None          # stamp of the start event, or t_on
        self._start_ev: tuple[float, float] | None = None   # (stamp, tx) while pending
        self.start_sample: int | None = None
        self._o_start: float | None = None
        self._spread: float | None = None
        self.start_cut_clamped_ms: float | None = None
        self._end_ev: tuple[float, float] | None = None
        self._end_target: int | None = None        # trace length to cut to
        self.end_reason: str | None = None
        self._drain_t0: float | None = None
        self.end_cut_clamped_ms: float | None = None
        self.ended_by_wall_clock = False
        self.stream_gap_ms: float | None = None

    # -- UART -------------------------------------------------------------

    def handle_line(self, line: UartLine) -> None:
        """One line, strictly in arrival order. Raises RunError for the
        §4.3 failures, after the line is in uart.csv."""
        text = clean(line.text)
        if not text:
            return                      # the leading \r\n of every record
        ev = control_event(text)
        t = line.t_mono
        if self.t_flash is None or t < self.t_flash:
            # old image or stale CDC bytes: logged only, never parsed
            return self._row(line, "preflash", "ignored:before flash" if ev else "")
        if self.closed or self.state in (DRAIN, DONE):
            self._row(line, "post")
            if (not self.closed and self.mode == "boot" and not self.measured_banner_ok
                    and self.t_on is not None and t >= self.t_on and ev is None):
                # §5.2: the span ended before the measured banner validated;
                # rig-run keeps reading until t_on + BOOT_BANNER_S for it
                key = text.partition(",")[0]
                if key == "boot":
                    self._on_boot(text, reboot=False)
                elif key in ("spec", "err"):
                    self._on_spec(text, key)
            return
        if self.t_on is not None and t < self.t_on:
            # the unmeasured post-flash run, read after the power cycle
            return self._row(line, "pre", "ignored:before measurement" if ev else "")
        phase = "measure" if self.state == MEASURING else "pre"
        if ev is not None:
            return self._control(line, ev, phase)
        key = text.partition(",")[0]
        if key == "boot":
            reboot = phase == "measure" and self._boot is not None
            self._row(line, phase, "reboot" if reboot else "")
            self._on_boot(text, reboot)
        elif key in ("spec", "err"):
            self._row(line, phase)
            self._on_spec(text, key)
        else:
            self._row(line, phase)

    def _control(self, line: UartLine, ev: str, phase: str) -> None:
        if self.mode == "boot":
            if phase == "pre":
                return self._row(line, phase, "ignored:before measurement")
            if ev == "start":
                return self._row(line, phase, "ignored:boot mode")
            self._row(line, phase, "end")
            return self._request_end(line)
        if self._boot is None:
            return self._row(line, phase, "ignored:no fresh boot")
        if self.state == MEASURING:
            if ev == "start":
                self._warn("duplicate start", "duplicate start ignored (measurement already running)")
                return self._row(line, phase, "ignored:duplicate start")
            self._row(line, phase, "end")
            return self._request_end(line)
        if ev == "end":
            self._row(line, phase, "error:end before start")
            raise RunError("firmware sent end before start")
        if line.t_mono > self.deadline:
            # the stamp decides, not when the line was read (§4.3)
            self._row(line, phase, "ignored:after timeout")
            raise RunError(no_start_message(self.manifest))
        if not self.banner_ok:
            self._row(line, phase, "error:start before spec")
            raise RunError("start before a valid spec line")
        self._row(line, phase, "start")
        self._begin(line.t_mono, tx_time_s(CONTROL_START))

    def _on_boot(self, text: str, reboot: bool) -> None:
        if reboot:
            self.reboots += 1
            self._warn("reboot", "DUT reset during the measurement (boot line); measurement continues")
        self._boot, self._reboot, self.banner_ok = text, reboot, False

    def _on_spec(self, text: str, key: str) -> None:
        if self._boot is None:
            return                      # no fresh boot: e.g. the tail of a cut line
        try:
            if key == "err":
                raise RunError(f"firmware rejected its signal config: {text}")
            spec = parse_banner([self._boot, text])
            check_spec(spec, self.manifest, self.entry)
        except (SpecError, RunError) as e:
            if self._reboot:
                self._warn("reboot banner", f"banner after the reset is invalid: {e}")
                return
            raise RunError(f"invalid banner: {e}") from e
        if self._reboot:
            if self.spec is not None and spec != self.spec:
                self._warn("reboot banner",
                           f"banner after the reset differs: {spec.name} config={spec.config} "
                           f"signals={sorted(spec.signals)}")
            return
        self.banner_ok = True
        self.spec = spec
        if self.t_on is not None:       # boot mode: only lines stamped >= t_on get here
            self.measured_banner_ok = True

    def _row(self, line: UartLine, phase: str, event: str = "") -> None:
        self.uart_csv.write(phase, line, event)
        if event:
            self.events_total += 1
            if len(self.events) < MAX_EVENTS_IN_META:
                self.events.append({"t": iso_ms(line.t_wall), "phase": phase,
                                    "line": clean(line.text), "action": event})

    def _warn(self, kind: str, msg: str) -> None:
        """Counted per kind; the first MAX_WARNINGS_IN_META distinct messages
        go to meta; each kind is logged WARN_LOG_FIRST times, then every
        WARN_LOG_EVERY-th time with its count (§5.3: bounded under a flood)."""
        self.warning_counts[kind] += 1
        self.warnings_total += 1
        c = self.warning_counts[kind]
        if c <= WARN_LOG_FIRST:
            self.log.warning("%s", msg)
        elif c % WARN_LOG_EVERY == 0:
            self.log.warning("%s (%d times so far)", msg, c)
        if len(self.warnings) < MAX_WARNINGS_IN_META and msg not in self.warnings:
            self.warnings.append(msg)

    # -- measurement boundaries -------------------------------------------

    def _begin(self, t: float, tx: float) -> None:
        self.state = MEASURING
        self.t_start = t
        self._start_ev = (t, tx)
        self.writer = self._new_writer()

    def begin_at(self, t_on: float) -> None:
        """Boot mode: the measurement starts at the sample mapped from t_on,
        taken right before the measured power_on() (§5.2). timeout_s covers
        everything up to t_on, so a t_on after the deadline is refused."""
        if t_on > self.deadline:
            raise RunError(f"timeout_s={self.manifest.timeout_s} exhausted during boot power "
                           f"cycle (t_on {(t_on - self.deadline) * 1e3:.0f} ms after the deadline)")
        self.t_on = t_on
        self._boot, self._reboot, self.banner_ok = None, False, False
        self._begin(t_on, 0.0)

    def _request_end(self, line: UartLine) -> None:
        self.state = DRAIN
        self._end_ev = (line.t_mono, tx_time_s(CONTROL_END))

    # -- meter ------------------------------------------------------------

    def add_blocks(self, blocks: Iterable[Block]) -> None:
        for b in blocks:
            k = len(b.current_uA)
            self.est.add(b.t_read, b.n_total)
            self.n_seen = b.n_total
            if not k or self.state == DONE:
                continue
            first = b.n_total - k
            if self.start_sample is not None:
                self._append(first, b.current_uA, b.bits)
                continue
            self._ring.append((first, b.current_uA, b.bits))     # pre-start ring
            self._ring_n += k
            while self._ring and self._ring_n - len(self._ring[0][1]) >= self._pre_start_n:
                self._ring_n -= len(self._ring.popleft()[1])

    def _append(self, first: int, cur: np.ndarray, bits: np.ndarray) -> None:
        lo = self.start_sample - first
        if lo >= len(cur):
            return                      # still before the start sample: discarded
        lo = max(lo, 0)
        self.writer.append(cur[lo:], bits[lo:])

    def resolve(self, now: float, cut_wait_s: float) -> None:
        """Turn pending cuts into sample indices and end the span once its
        last sample is in the trace (or the bounded wait expired)."""
        if self._start_ev is not None:
            self._resolve_start(now, cut_wait_s)
        if self.start_sample is None or self.state not in (MEASURING, DRAIN):
            return
        n = self.writer.n
        if self.state == MEASURING:
            if n < self.n_max:
                return
            self.state = DRAIN          # max_duration_s reached; later lines are 'post'
        if self._drain_t0 is None:
            self._drain_t0 = now
        if self._end_target is None:
            if self._end_ev is None:
                self._set_target(self.n_max, "max_duration")
            elif self.est.ready(self._end_ev[0]):
                t, tx = self._end_ev
                self._set_target(self.est.sample_at(t, tx) - self.start_sample, "end")
        if self._end_target is not None and n >= self._end_target:
            self._finish(self._end_target)
        elif now - self._drain_t0 > cut_wait_s:
            if self._end_target is None:    # no read after the end: map with the start offset
                t, tx = self._end_ev
                self._set_target(round((t - tx - self._o_start) / DT_S) - self.start_sample, "end")
            if self._end_target <= n:
                self._finish(self._end_target)
                return
            self.end_cut_clamped_ms = (self._end_target - n) * DT_S * 1e3
            self._warn("end cut clamped",
                       f"end cut clamped by {self.end_cut_clamped_ms:.1f} ms: the meter did "
                       f"not deliver the end sample within {cut_wait_s:g} s")
            self._finish(n)

    def _resolve_start(self, now: float, cut_wait_s: float) -> None:
        t, tx = self._start_ev
        if not self.est.ready(t):
            if now - t > cut_wait_s:
                raise RunError(f"no meter data within {cut_wait_s:g} s after the measurement start")
            return
        s = self.est.sample_at(t, tx)
        self._o_start = self.est.offset(t)
        self._spread = self.est.spread(t)
        floor = self._ring[0][0] if self._ring else self.n_seen
        if s < floor:
            self.start_cut_clamped_ms = (floor - s) * DT_S * 1e3
            self._warn("start cut clamped",
                       f"start cut clamped by {self.start_cut_clamped_ms:.1f} ms "
                       "(older than the pre-start ring)")
            s = floor
        self._start_ev = None
        self.start_sample = s
        ring, self._ring, self._ring_n = self._ring, collections.deque(), 0
        for first, cur, bits in ring:
            self._append(first, cur, bits)
        self.log.info("measurement start at sample %d", s)

    def _set_target(self, rel: int, reason: str) -> None:
        rel = max(rel, 0)
        if rel > self.n_max:            # both limits: the smaller index wins and names the reason
            rel, reason = self.n_max, "max_duration"
        self._end_target, self.end_reason = rel, reason

    def _finish(self, n: int) -> None:
        self.writer.truncate(n)
        self.state = DONE
        self._ring.clear()
        try:                            # lost samples raise the offset estimate (§6)
            t_end = self._o_start + (self.start_sample + n) * DT_S
            self.stream_gap_ms = (self.est.offset(t_end) - self._o_start) * 1e3
        except ValueError:
            self.stream_gap_ms = None
        self.log.info("measurement end: %s after %d samples (%.3f s)",
                      self.end_reason, n, n / SAMPLE_RATE_HZ)

    def end_by_wall_clock(self) -> None:
        """Backstop (§5.1): max_duration_s + MAX_OVERRUN_S passed on the wall
        clock with a short trace -- the stream lost samples."""
        if self.start_sample is None:
            raise RunError("measurement start was never mapped to a sample (no meter data)")
        self.ended_by_wall_clock = True
        self.end_reason = "max_duration"
        n = min(self.writer.n, self.n_max)
        self._warn("wall clock end",
                   f"max_duration_s ended by the wall clock with {n} of {self.n_max} samples")
        self._finish(n)

    # -- results ----------------------------------------------------------

    def meta(self) -> dict:
        """The span's part of meta.toml (§8.2); rig-run adds the rest."""
        m: dict = {"start_mode": self.mode, "events_total": self.events_total,
                   "events": list(self.events)}
        if self.start_sample is not None:
            t0 = self._o_start + self.start_sample * DT_S + self._wall
            n = self.writer.n
            m.update(start_sample=self.start_sample, duration_s=n / SAMPLE_RATE_HZ,
                     measurement_start=iso_ms(t0), measurement_end=iso_ms(t0 + n * DT_S),
                     offset_spread_ms=self._spread * 1e3)
        if self.state == DONE:
            m["end_reason"] = self.end_reason
        for key in ("start_cut_clamped_ms", "end_cut_clamped_ms", "stream_gap_ms"):
            if getattr(self, key) is not None:
                m[key] = getattr(self, key)
        if self.ended_by_wall_clock:
            m["ended_by_wall_clock"] = True
        if self.reboots:
            m["reboots"] = self.reboots
        if self.warnings_total:
            m["warnings"] = list(self.warnings)             # capped, distinct
            m["warnings_total"] = self.warnings_total
        return m
```

- [ ] **Step 16: Run the tests and confirm they pass**

Run: `uv run pytest tests/test_session.py -q`
Expected: PASS (39 passed).

- [ ] **Step 17: Write the failing rig-run tests (FakeBackend, every mode)**

Replace `tests/test_run.py` completely:

```python
"""rig-run end to end on the FakeBackend: both end paths, every fake mode,
cancel and signals in each state, cleanup order, preflight. Cut accuracy is
checked against the selftest span the fake plays between its start and end
lines. RIG_RUN_FAST shortens the fake's detect/flash to 50 ms each;
RIG_FAKE_FRAMES=20 keeps the span equal to synth.build_selftest_span()."""
import csv
import dataclasses
import errno
import logging
import os
import signal
import threading
import time
import types

import numpy as np
import pytest
import tomllib

from rig import run as RUN
from rig.channels import SCHEMA, read_channels_csv
from rig.devices import DeviceNotFound
from rig.fake import FakeBackend
from rig.flash import FlashTimeout
from rig.registry import RigEntry
from rig.results import UartCsv
from rig.signals import N_SIGNALS, SAMPLE_RATE_HZ, signal_name
from rig.synth import FRAMES, build_selftest_span
from rig.trace import TraceWriter, open_trace
from rig.uart import CONTROL_START, clean

ENTRY = RigEntry("rig-f", "rp2350", "P", "K", 1,
                 {f"d{n}": f"GP{n + 2}" for n in range(8)}, backend="fake")
REG = '''
[rig-f]
dut = "rp2350"
probe_serial = "P"
ppk2_serial = "K"
wiring = 1
backend = "fake"
'''
TOL = 100                    # samples = 1 ms: required cut accuracy on the fake
PHASES = ("preflash", "pre", "measure", "post")


def write_manifest(job, max_duration_s=10, timeout_s=5, start=None):
    (job / "manifest.toml").write_text(
        '[firmware]\nelf = "fw.elf"\ngit_sha = "abc"\nconfig_id = "c"\n'
        '[rig]\ndut = "rp2350"\n'
        f'[measurement]\nmax_duration_s = {max_duration_s}\ntimeout_s = {timeout_s}\n'
        + (f'start = "{start}"\n' if start else ""))


@pytest.fixture(autouse=True)
def fast(monkeypatch, tmp_path):
    monkeypatch.setattr(RUN, "SETTLE_S", 0.0)
    monkeypatch.setenv("RIG_RUN_FAST", "1")                 # fake detect/flash: 50 ms each
    monkeypatch.setenv("RIG_FAKE_FRAMES", str(FRAMES))     # span == build_selftest_span()
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    monkeypatch.delenv("RIG_FAKE_LAG_S", raising=False)
    monkeypatch.setenv("RIG_FAKE_OFF_LOG", str(tmp_path / "off.log"))


@pytest.fixture
def job(tmp_path):
    d = tmp_path / "job"
    d.mkdir()
    write_manifest(d)
    (d / "fw.elf").write_bytes(b"\x7fELF")
    (d / "job.toml").write_text('job_id = "j1"\nsubmitter = "leo"\n')
    return d


@pytest.fixture
def reg(tmp_path):
    p = tmp_path / "rigs.toml"
    p.write_text(REG)
    return p


def run(job, backend=None, cancel=None):
    RUN.run_job(ENTRY, job, backend or FakeBackend(), logging.getLogger("t"), cancel)


def meta(job):
    return tomllib.loads((job / "results" / "meta.toml").read_text())


def uart_rows(job):
    with (job / "results" / "uart.csv").open(newline="") as fh:
        return list(csv.DictReader(fh))


def powered_off(tmp_path):
    p = tmp_path / "off.log"
    return p.exists() and "off rig-f" in p.read_text()


def first_rise(bits, n):
    ch = ((np.asarray(bits) >> n) & 1).astype(np.int8)
    return int(np.flatnonzero(np.diff(ch) > 0)[0] + 1)


def when_measuring(job, action, timeout=10.0):
    """Run `action` in a thread once rig-run wrote results/.measuring."""
    def watch():
        marker = job / "results" / ".measuring"
        end = time.monotonic() + timeout
        while not marker.exists() and time.monotonic() < end:
            time.sleep(0.01)
        action()
    th = threading.Thread(target=watch, daemon=True)
    th.start()
    return th


class Wrap:
    """FakeBackend with the meter, the flasher or the UART wrapped by a test double."""
    name = "fake"

    def __init__(self, meter=None, flasher=None, uart=None):
        self.inner = FakeBackend()
        self._meter, self._flasher, self._uart = meter, flasher, uart

    def health(self, entry):
        return self.inner.health(entry)

    def force_off(self, entry):
        return self.inner.force_off(entry)

    def meter(self, entry):
        m = self.inner.meter(entry)
        return self._meter(m) if self._meter else m

    def flasher(self, entry):
        f = self.inner.flasher(entry)
        return self._flasher(f) if self._flasher else f

    def uart(self, entry):
        u = self.inner.uart(entry)
        return self._uart(u) if self._uart else u


class MeterProxy:
    def __init__(self, inner):
        self._inner = inner

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, *exc):
        return self._inner.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class UartProxy(MeterProxy):
    """The same delegation for the UART; subclasses override poll()."""


class LateStart(UartProxy):
    """Restamps the firmware's start line 10 s later: after t0 + timeout_s."""

    def poll(self):
        return [dataclasses.replace(l, t_mono=l.t_mono + 10.0)
                if clean(l.text) == CONTROL_START else l for l in self._inner.poll()]


class DropMeasuredSpec(UartProxy):
    """Boot mode: drops the spec line of the measured (second) boot, so the
    span ends by `end` before a measured banner validated."""
    boots = 0

    def poll(self):
        out = []
        for l in self._inner.poll():
            text = clean(l.text)
            if text.startswith("boot,"):
                self.boots += 1
            if not (self.boots >= 2 and text.startswith("spec,")):
                out.append(l)
        return out


class StopBeforeEnd(MeterProxy):
    """No meter data from MARGIN samples before the firmware's end record on
    (the fake's ground truth): the end cut can never be mapped by a read."""
    MARGIN = 30_000                  # 0.3 s: < STALL_S while MEASURING
    stopped = False

    def poll(self):
        if self.stopped:
            return []
        blocks = self._inner.poll()
        end = self._inner.st.truth["end_sample"]
        if end is None:
            return blocks
        keep = [b for b in blocks if b.n_total <= end - self.MARGIN]
        self.stopped = len(keep) < len(blocks)
        return keep


class BudgetFlasher:
    """Records the budgets rig-run hands out; program() 'times out'."""

    def __init__(self, inner, seen):
        self.inner, self.seen = inner, seen

    def detect(self, budget_s, pump):
        self.seen.append(("detect", budget_s))
        return self.inner.detect(budget_s=budget_s, pump=pump)

    def program(self, elf, budget_s, pump):
        self.seen.append(("flash", budget_s))
        raise FlashTimeout("flash", 2, 3, budget_s)


class CancelInOpenocd:
    """Sets `cancel` as openocd starts `step`: the fake openocd's first pump()
    must raise Canceled from inside the call. `hit` records that it did."""

    def __init__(self, inner, cancel, step, hit):
        self.inner, self.cancel, self.step, self.hit = inner, cancel, step, hit

    def _call(self, step, fn):
        if step == self.step:
            self.cancel.set()
        try:
            return fn()
        except RUN.Canceled:
            self.hit.append(step)
            raise

    def detect(self, budget_s, pump):
        return self._call("detect", lambda: self.inner.detect(budget_s=budget_s, pump=pump))

    def program(self, elf, budget_s, pump):
        return self._call("flash", lambda: self.inner.program(elf, budget_s=budget_s, pump=pump))


def cancel_at_power_cycle(cancel, hit):
    """Meter wrapper: the 2nd power_off (the boot-mode power cycle; the 1st is
    the setup's) sets `cancel`, so it lands in the BOOT_OFF_S wait."""
    class CycleCancel(MeterProxy):
        n_off = 0

        def power_off(self):
            self._inner.power_off()
            self.n_off += 1
            if self.n_off == 2:
                hit.append("boot cycle")
                cancel.set()
    return CycleCancel


# -- both end paths ---------------------------------------------------------

@pytest.mark.parametrize("lag", ["0.12", "0.4"])
def test_end_path(job, tmp_path, monkeypatch, lag):
    monkeypatch.setenv("RIG_FAKE_LAG_S", lag)
    run(job)
    res = job / "results"
    m = meta(job)
    assert (m["end_reason"], m["job_status"], m["start_mode"]) == ("end", "ok", "uart")
    cur, bits, notes = open_trace(res)
    ref_cur, ref_bits = build_selftest_span()
    assert notes == []
    assert abs(len(cur) - len(ref_cur)) <= TOL                       # end cut
    assert abs(first_rise(bits, 0) - first_rise(ref_bits, 0)) <= TOL  # start cut
    assert m["duration_s"] == len(cur) / SAMPLE_RATE_HZ
    assert "start_cut_clamped_ms" not in m and "end_cut_clamped_ms" not in m
    assert abs(m["stream_gap_ms"]) < 5
    rows = read_channels_csv(res / "channels.csv")
    assert [r["signal"] for r in rows] == [signal_name(n) for n in range(N_SIGNALS)] + ["total"]
    assert all(r["schema"] == SCHEMA for r in rows)
    assert all(r["n_high"] == FRAMES and r["driven"] == "yes" for r in rows[:N_SIGNALS])
    assert m["energy_uJ"] == pytest.approx(rows[-1]["e_high_total_uJ"]) and m["i_mean_uA"] > 0
    assert m["rig_id"] == "rig-f" and m["backend"] == "fake" and m["job_id"] == "j1"
    assert m["max_duration_s"] == 10 and m["timeout_s"] == 5 and m["sample_rate_hz"] == 100000
    assert m["chip"] == "rp2350" and m["config"] == "c"
    assert set(m["setup_s"]) == {"settle", "detect", "flash", "wait_start"}
    assert isinstance(m["start_sample"], int) and m["measurement_start"] < m["measurement_end"]
    assert m["signals"]["signal 0"] == {"ppk2": "D0", "gpio": "GP2", "driven": True}
    assert [e["action"] for e in m["events"]] == ["start", "end"] and m["events_total"] == 2
    urows = uart_rows(job)
    order = [PHASES.index(r["phase"]) for r in urows]
    assert order == sorted(order)
    assert [(r["phase"], r["event"]) for r in urows if r["event"]] == [("pre", "start"),
                                                                       ("measure", "end")]
    assert (res / ".measuring").exists() and powered_off(tmp_path)


def test_max_duration_path_is_sample_exact(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "no-end")
    write_manifest(job, max_duration_s=0.5)
    run(job)
    m = meta(job)
    cur, _, _ = open_trace(job / "results")
    assert (m["end_reason"], m["job_status"]) == ("max_duration", "ok")
    assert len(cur) == 50_000 and m["duration_s"] == 0.5
    assert "ended_by_wall_clock" not in m and powered_off(tmp_path)


def test_wall_clock_backstop(job, monkeypatch):
    """MAX_OVERRUN_S < 0 fires the backstop at t_start + 0.4 s: the start cut
    is mapped by then (first read after the start arrives <= ~0.23 s later),
    but with 0.12 s lag at most ~28 000 of 50 000 samples are in. To rig-run
    this looks like a stream that lost samples."""
    monkeypatch.setattr(RUN, "MAX_OVERRUN_S", -0.1)
    write_manifest(job, max_duration_s=0.5)
    run(job)
    m = meta(job)
    assert m["end_reason"] == "max_duration" and m["ended_by_wall_clock"] is True
    assert 0 < m["duration_s"] < 0.5 and m["job_status"] == "ok"


def test_missing_start_fails_within_timeout(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "no-start")
    write_manifest(job, timeout_s=1)
    t = time.monotonic()
    with pytest.raises(RUN.RunError, match=r"no measurement start within timeout_s=1"):
        run(job)
    assert time.monotonic() - t < 1 + 1.5
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("error", "error") and "timeout_s=1" in m["error"]
    assert any(r["line"].startswith("boot,") for r in uart_rows(job))     # uart.csv kept
    assert not (job / "results" / ".measuring").exists() and powered_off(tmp_path)


def test_start_stamped_after_timeout_s_is_not_accepted(job, tmp_path):
    """§4.3: the start's stamp decides. Stamped after t0 + timeout_s, it fails
    the job at once with the no-start message."""
    write_manifest(job, timeout_s=1)
    t = time.monotonic()
    with pytest.raises(RUN.RunError, match=r"no measurement start within timeout_s=1"):
        run(job, Wrap(uart=LateStart))
    assert time.monotonic() - t < 1.0                   # at the line, not at the deadline
    assert [r["event"] for r in uart_rows(job)
            if r["line"] == CONTROL_START] == ["ignored:after timeout"]
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("error", "error")
    assert not (job / "results" / ".measuring").exists() and powered_off(tmp_path)


def test_meter_silent_in_drain_clamps_instead_of_stalling(job, tmp_path):
    """No samples from 0.3 s before the end line on. STALL_S would run out
    ~0.8 s after the end line, before CUT_WAIT_S; in DRAIN only CUT_WAIT_S
    bounds the pending end cut -> clamp, job ok (§5.1 step 6)."""
    run(job, Wrap(meter=StopBeforeEnd))
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("end", "ok")
    assert 250 < m["end_cut_clamped_ms"] < 450          # 0.3-0.4 s: block granularity 0.1 s
    assert any("end cut clamped" in w for w in m["warnings"])
    assert "error" not in m and powered_off(tmp_path)


# -- protocol noise -----------------------------------------------------------

@pytest.mark.parametrize("mode", ["stale-image", "partial-line"])
def test_noise_before_the_banner_is_harmless(job, monkeypatch, mode):
    monkeypatch.setenv("RIG_FAKE_MODE", mode)
    write_manifest(job, max_duration_s=0.5)
    run(job)
    m, rows = meta(job), uart_rows(job)
    assert (m["end_reason"], m["job_status"]) == ("max_duration", "ok")
    assert [r["event"] for r in rows
            if r["event"] and not r["event"].startswith("ignored:")] == ["start"]
    if mode == "stale-image":
        stale = [r for r in rows if r["phase"] == "preflash"]
        assert {r["event"] for r in stale if r["line"].startswith("!rig,")} == {"ignored:before flash"}
        assert any(r["line"].startswith("boot,") for r in stale)


@pytest.mark.parametrize("mode", ["early-start", "lookalike", "dup-start", "reboot"])
def test_protocol_noise_during_the_job(job, monkeypatch, mode):
    monkeypatch.setenv("RIG_FAKE_MODE", mode)
    run(job)
    m, rows = meta(job), uart_rows(job)
    assert (m["end_reason"], m["job_status"]) == ("end", "ok")
    assert [r["event"] for r in rows if r["event"] in ("start", "end")] == ["start", "end"]
    _, bits, _ = open_trace(job / "results")
    _, ref_bits = build_selftest_span()
    assert abs(first_rise(bits, 0) - first_rise(ref_bits, 0)) <= TOL
    if mode == "lookalike":
        assert any("!rig" in r["line"].lower() and r["event"] == "" for r in rows)
    if mode == "dup-start":
        assert [r["event"] for r in rows].count("ignored:duplicate start") >= 1
        assert any("duplicate start" in w for w in m["warnings"])
    if mode == "reboot":
        assert any(r["event"] == "reboot" and r["phase"] == "measure" for r in rows)
        assert m["reboots"] == 1


@pytest.mark.parametrize("mode,msg", [
    ("wrong-chip", "detected chip rp2040"),
    ("config-mismatch", "config"),
    ("bad-spec", "invalid banner"),
    ("old-spec", "older rig_marker"),
    ("end-first", "end before start"),
    ("meter-stall", "meter stalled"),
])
def test_failure_modes(job, tmp_path, monkeypatch, mode, msg):
    monkeypatch.setenv("RIG_FAKE_MODE", mode)
    with pytest.raises(RUN.RunError, match=msg):
        run(job)
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("error", "error") and m["error"]
    assert (job / "results" / "uart.csv").exists() and powered_off(tmp_path)


def test_hw_fail_keeps_a_readable_partial_trace(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "hw-fail")
    with pytest.raises(RuntimeError):
        run(job)
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("error", "error")
    cur, bits, notes = open_trace(job / "results")
    assert len(cur) > 0 and len(cur) == len(bits) and notes == []
    assert m["duration_s"] == len(cur) / SAMPLE_RATE_HZ and "start_sample" in m
    assert not (job / "results" / "channels.csv").exists() and powered_off(tmp_path)


def test_uart_failure_is_an_error(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "uart-fail")
    with pytest.raises(RuntimeError):
        run(job)
    assert meta(job)["job_status"] == "error" and powered_off(tmp_path)


def test_unhealthy_fails_before_the_meter_opens(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "unhealthy")
    with pytest.raises(RUN.RunError, match="unhealthy"):
        run(job)
    assert meta(job)["end_reason"] == "error" and not powered_off(tmp_path)


def test_quiet_driven_signal_is_not_an_error(job, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "quiet")
    write_manifest(job, max_duration_s=0.5)
    run(job)
    rows = read_channels_csv(job / "results" / "channels.csv")
    assert meta(job)["job_status"] == "ok"
    assert any(r["driven"] == "yes" and r["edges"] == 0 for r in rows[:N_SIGNALS])


# -- boot mode ----------------------------------------------------------------

def test_boot_mode_measures_the_cold_boot(job, tmp_path):
    write_manifest(job, start="boot")
    run(job)
    m, rows = meta(job), uart_rows(job)
    assert (m["start_mode"], m["end_reason"], m["job_status"]) == ("boot", "end", "ok")
    measured = [r for r in rows if r["phase"] == "measure"]
    assert measured[0]["line"].startswith("boot,")        # measured from power-on on
    assert any(r["event"] == "ignored:boot mode" for r in measured)
    assert any(r["phase"] == "pre" and r["line"].startswith("spec,") for r in rows)  # pre-check
    assert "reboots" not in m and powered_off(tmp_path)


def test_boot_mode_silent_image_fails_in_the_pre_check(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "boot-silent")
    write_manifest(job, timeout_s=1, start="boot")
    with pytest.raises(RUN.RunError,
                       match="no valid banner from the flashed image within timeout_s=1"):
        run(job)
    assert not (job / "results" / ".measuring").exists() and powered_off(tmp_path)


def test_boot_mode_banner_bound_after_power_on(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "boot-silent-after-cycle")
    monkeypatch.setattr(RUN, "BOOT_BANNER_S", 0.5)
    write_manifest(job, start="boot")
    with pytest.raises(RUN.RunError, match=r"BOOT_BANNER_S=0.5 s after power-on"):
        run(job)
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("error", "error")
    cur, _, notes = open_trace(job / "results")
    assert len(cur) > 0 and notes == [] and powered_off(tmp_path)


def test_boot_mode_banner_bound_holds_after_a_short_span(job, tmp_path, monkeypatch):
    """§5.2: the span (5 000 samples) ends long before BOOT_BANNER_S; rig-run
    keeps reading UART until t_on + BOOT_BANNER_S, then fails the job. The
    span's end_reason stays, job_status is error."""
    monkeypatch.setenv("RIG_FAKE_MODE", "boot-silent-after-cycle")
    monkeypatch.setattr(RUN, "BOOT_BANNER_S", 0.5)
    write_manifest(job, max_duration_s=0.05, start="boot")
    t = time.monotonic()
    with pytest.raises(RUN.RunError, match=r"boot mode: no valid banner within "
                                           r"BOOT_BANNER_S=0.5 s after power-on"):
        run(job)
    assert time.monotonic() - t > 0.5                   # waited past the span for the banner
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("max_duration", "error")
    assert "BOOT_BANNER_S" in m["error"]
    cur, _, notes = open_trace(job / "results")
    assert len(cur) == 5_000 and notes == [] and powered_off(tmp_path)


def test_boot_mode_early_end_without_banner_fails(job, tmp_path, monkeypatch):
    """`end` ends the span (~0.3 s, 3 frames) before any measured banner;
    the tail waits until t_on + BOOT_BANNER_S for it, then fails."""
    monkeypatch.setenv("RIG_FAKE_FRAMES", "3")
    monkeypatch.setattr(RUN, "BOOT_BANNER_S", 1.5)
    write_manifest(job, start="boot")
    with pytest.raises(RUN.RunError, match=r"BOOT_BANNER_S=1.5 s after power-on"):
        run(job, Wrap(uart=DropMeasuredSpec))
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("end", "error")
    rows = uart_rows(job)
    assert [r["event"] for r in rows if r["event"] == "end"] == ["end"]
    assert any(r["phase"] == "post" for r in rows)
    assert powered_off(tmp_path)


# -- cancel and signals -------------------------------------------------------

@pytest.mark.parametrize("state", ["settle", "detect", "flash", "wait_start", "boot cycle"])
def test_cancel_before_measuring(job, tmp_path, monkeypatch, state):
    """A cancel in every pre-measurement state ends the job within a poll:
    during openocd the pump raises inside detect/program (the real flasher
    then kills openocd, see test_flash), during the boot-mode power cycle it
    cuts the BOOT_OFF_S wait short."""
    cancel = threading.Event()
    hit = []
    backend = None
    if state == "settle":
        monkeypatch.setattr(RUN, "SETTLE_S", 3.0)
        threading.Timer(0.3, cancel.set).start()
    elif state == "wait_start":
        monkeypatch.setenv("RIG_FAKE_MODE", "no-start")
        threading.Timer(0.3, cancel.set).start()          # detect + flash take 0.1 s
    elif state in ("detect", "flash"):
        backend = Wrap(flasher=lambda f: CancelInOpenocd(f, cancel, state, hit))
    else:
        write_manifest(job, start="boot")
        monkeypatch.setattr(RUN, "BOOT_OFF_S", 3.0)
        backend = Wrap(meter=cancel_at_power_cycle(cancel, hit))
    t = time.monotonic()
    with pytest.raises(RUN.Canceled):
        run(job, backend, cancel)
    assert time.monotonic() - t < 1.5
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("canceled", "canceled")
    assert ("wait_start" if state == "boot cycle" else state) in m["setup_s"]
    assert not (job / "results" / ".measuring").exists() and powered_off(tmp_path)
    if state in ("detect", "flash", "boot cycle"):
        assert hit == [state]


def test_cancel_while_measuring(job, tmp_path):
    cancel = threading.Event()
    seen = {}

    def grab_and_cancel():
        seen["meta"] = meta(job)
        seen["marker"] = tomllib.loads((job / "results" / ".measuring").read_text())
        cancel.set()

    th = when_measuring(job, grab_and_cancel)
    with pytest.raises(RUN.Canceled):
        run(job, cancel=cancel)
    th.join(1)
    assert seen["meta"]["end_reason"] == "incomplete" and "job_status" not in seen["meta"]
    assert seen["marker"]["t_mono"] > 0 and seen["marker"]["max_duration_s"] == 10
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("canceled", "canceled")
    cur, _, notes = open_trace(job / "results")
    assert notes == [] and m.get("duration_s", 0) == len(cur) / SAMPLE_RATE_HZ
    assert powered_off(tmp_path)


def test_sigterm_while_measuring_exits_130_and_ignores_a_second_one(job, tmp_path, reg,
                                                                    monkeypatch):
    seen = []
    orig = RUN.results.write_meta

    def spy(path, data):
        if path.name == "meta.toml" and data.get("end_reason") != "incomplete":
            seen.append(signal.getsignal(signal.SIGTERM))
            os.kill(os.getpid(), signal.SIGTERM)          # second SIGTERM during cleanup
        orig(path, data)

    monkeypatch.setattr(RUN.results, "write_meta", spy)
    before = signal.getsignal(signal.SIGTERM)
    when_measuring(job, lambda: os.kill(os.getpid(), signal.SIGTERM))
    assert RUN.main(["--rig", "rig-f", "--registry", str(reg), str(job)]) == 130
    assert seen == [signal.SIG_IGN]
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("canceled", "canceled")
    assert signal.getsignal(signal.SIGTERM) == before and powered_off(tmp_path)


def test_sigint_while_waiting_for_start_exits_130(job, tmp_path, reg, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "no-start")
    before = signal.getsignal(signal.SIGINT)
    threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGINT)).start()
    assert RUN.main(["--rig", "rig-f", "--registry", str(reg), str(job)]) == 130
    assert meta(job)["end_reason"] == "canceled"
    assert signal.getsignal(signal.SIGINT) == before and powered_off(tmp_path)


# -- cleanup ------------------------------------------------------------------

def test_cleanup_order_and_cleanup_errors(job, tmp_path, monkeypatch):
    calls = []

    class RecWriter(TraceWriter):
        def close(self):
            calls.append("trace")
            super().close()
            raise OSError("disk gone")

    class RecCsv(UartCsv):
        def close(self):
            calls.append("uart.csv")
            super().close()

    class ExitRecorder(MeterProxy):
        def __exit__(self, *exc):
            calls.append("devices")
            return super().__exit__(*exc)

    orig = RUN.results.write_meta

    def spy(path, data):
        calls.append(path.name)
        orig(path, data)

    monkeypatch.setattr(RUN, "TraceWriter", RecWriter)
    monkeypatch.setattr(RUN, "UartCsv", RecCsv)
    monkeypatch.setattr(RUN.results, "write_meta", spy)
    write_manifest(job, max_duration_s=0.3)
    with pytest.raises(OSError, match="disk gone"):
        run(job, Wrap(meter=ExitRecorder))
    assert calls[-4:] == ["devices", "trace", "uart.csv", "meta.toml"]
    assert calls.index("meta.toml") < calls.index(".measuring")   # provisional meta first
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("max_duration", "error")
    assert m["error"] == "disk gone" and m["cleanup_errors"] == ["trace: disk gone"]
    assert not (job / "results" / "channels.csv").exists() and powered_off(tmp_path)


def test_first_error_wins_over_cleanup_errors(job, monkeypatch):
    class BadClose(TraceWriter):
        def close(self):
            super().close()
            raise OSError("disk gone")

    monkeypatch.setattr(RUN, "TraceWriter", BadClose)
    monkeypatch.setenv("RIG_FAKE_MODE", "hw-fail")
    with pytest.raises(RuntimeError) as exc:
        run(job)
    assert "disk gone" not in str(exc.value)
    m = meta(job)
    assert m["cleanup_errors"] == ["trace: disk gone"] and m["error"] == str(exc.value)


def test_enospc_while_measuring_keeps_what_was_written(job, monkeypatch):
    class FullDisk(TraceWriter):
        def append(self, cur, bits):
            if self.n >= 20_000:
                raise OSError(errno.ENOSPC, "No space left on device")
            super().append(cur, bits)

    monkeypatch.setattr(RUN, "TraceWriter", FullDisk)
    with pytest.raises(OSError) as exc:
        run(job)
    assert exc.value.errno == errno.ENOSPC
    cur, _, notes = open_trace(job / "results")
    assert meta(job)["end_reason"] == "error" and len(cur) >= 20_000 and notes == []


def test_meter_is_polled_without_gaps(job, monkeypatch):
    stamps = []

    class PollRecorder(MeterProxy):
        def poll(self):
            stamps.append(time.monotonic())
            return self._inner.poll()

    monkeypatch.setattr(RUN, "SETTLE_S", 0.3)
    write_manifest(job, max_duration_s=0.3)
    run(job, Wrap(meter=PollRecorder))
    assert len(stamps) > 20 and float(np.diff(stamps).max()) < RUN.MAX_POLL_GAP_S


# -- preflight and openocd budgets ------------------------------------------

def test_disk_space_preflight(job, tmp_path, monkeypatch):
    monkeypatch.setattr(RUN.shutil, "disk_usage",
                        lambda path: types.SimpleNamespace(total=10**12, used=0, free=10**6))
    with pytest.raises(RUN.RunError, match=r"free disk space.*1 MB free, \d+ MB needed"):
        run(job)
    assert meta(job)["end_reason"] == "error" and not powered_off(tmp_path)


@pytest.mark.parametrize("delta,ok", [(1, True), (-1, False)])
def test_disk_space_formula(job, monkeypatch, delta, ok):
    write_manifest(job, max_duration_s=0.3)
    need = 0.3 * 100_000 * 5 * 1.1 + 100_000_000
    monkeypatch.setattr(RUN.shutil, "disk_usage",
                        lambda path: types.SimpleNamespace(free=int(need) + delta))
    if ok:
        run(job)
    else:
        with pytest.raises(RUN.RunError, match="free disk space"):
            run(job)


def test_openocd_budget_is_what_timeout_s_has_left(job):
    seen = []
    write_manifest(job, timeout_s=2)
    with pytest.raises(RUN.RunError, match=r"timeout_s=2 exhausted during flash, attempt 2/3"):
        run(job, Wrap(flasher=lambda f: BudgetFlasher(f, seen)))
    (_, b_detect), (_, b_flash) = seen
    assert 1.0 < b_detect <= 2 and b_flash <= b_detect


def test_fake_openocd_out_of_timeout_s_names_the_step(job, monkeypatch):
    """The fake flasher itself runs out of budget (flash takes 1.0 s without
    RIG_RUN_FAST, timeout_s=1 leaves less): FlashTimeout -> RunError."""
    monkeypatch.delenv("RIG_RUN_FAST")
    write_manifest(job, timeout_s=1)
    with pytest.raises(RUN.RunError, match=r"timeout_s=1 exhausted during flash, attempt 1/1"):
        run(job)
    assert meta(job)["job_status"] == "error"


def test_openocd_budget_is_capped_by_openocd_max_s(job, monkeypatch):
    monkeypatch.setattr(RUN, "OPENOCD_MAX_S", 0.5)
    seen = []
    with pytest.raises(FlashTimeout):          # openocd's own limit: the flasher's message stands
        run(job, Wrap(flasher=lambda f: BudgetFlasher(f, seen)))
    assert [b for _, b in seen] == [0.5, 0.5]
    assert meta(job)["job_status"] == "error"


def test_settle_past_timeout_s_fails_naming_the_step(job, monkeypatch):
    monkeypatch.setattr(RUN, "SETTLE_S", 1.2)
    write_manifest(job, timeout_s=1)
    with pytest.raises(RUN.RunError, match="timeout_s=1 exhausted during settle"):
        run(job)


def test_manifest_pinned_to_other_rig(job, tmp_path):
    text = (job / "manifest.toml").read_text()
    (job / "manifest.toml").write_text(text.replace('dut = "rp2350"', 'dut = "rp2350"\nrig_id = "rig-x"'))
    with pytest.raises(RUN.RunError, match="rig-x"):
        run(job)
    assert meta(job)["end_reason"] == "error" and not powered_off(tmp_path)


def test_results_symlink_is_refused(job, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (job / "results").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(RUN.RunError, match="symlink"):
        run(job)
    assert list((tmp_path / "elsewhere").iterdir()) == []


def test_corrupt_job_toml_still_runs(job):
    """job.toml is submitter-written; a broken one costs the job_id, not the run."""
    (job / "job.toml").write_text("job_id = [unclosed\n")
    write_manifest(job, max_duration_s=0.3)
    run(job)
    assert "job_id" not in meta(job)


# -- main ---------------------------------------------------------------------

def test_main_cli_ok(job, reg):
    write_manifest(job, max_duration_s=0.3)
    assert RUN.main(["--rig", "rig-f", "--registry", str(reg), str(job)]) == 0
    assert "measurement end: max_duration" in (job / "results" / "run.log").read_text()


def test_main_cli_env_and_failure(job, reg, monkeypatch):
    monkeypatch.setenv("RIG_ID", "rig-f")
    monkeypatch.setenv("RIG_REGISTRY", str(reg))
    monkeypatch.setenv("RIG_FAKE_MODE", "wrong-chip")
    assert RUN.main([str(job)]) == 1
    assert "rp2040" in (job / "results" / "run.log").read_text()


@pytest.mark.parametrize("exc,rc", [
    (RuntimeError("UART reader failed: unplugged"), 1),
    (OSError(errno.ENOSPC, "No space left on device"), 1),
    (DeviceNotFound("no probe with serial P"), 3),     # a RuntimeError: its clause stays first
    (RUN.Canceled("canceled by SIGTERM/SIGINT or cancel request"), 130),
])
def test_main_exit_codes(job, reg, monkeypatch, exc, rc):
    def boom(*a, **kw):
        raise exc

    monkeypatch.setattr(RUN, "run_job", boom)
    assert RUN.main(["--rig", "rig-f", "--registry", str(reg), str(job)]) == rc
    assert str(exc) in (job / "results" / "run.log").read_text()


def test_main_unknown_rig(job, reg):
    assert RUN.main(["--rig", "nope", "--registry", str(reg), str(job)]) == 1


def test_file_logger_does_not_propagate(job):
    assert RUN._setup_log(job).propagate is False
```

- [ ] **Step 18: Run the tests and confirm they fail**

Run: `uv run pytest tests/test_run.py -q`
Expected: FAIL. Either collection fails or every test errors, because the old `rig/run.py` imports names that Tasks 2–6 removed, for example `ImportError: cannot import name 'aggregate_rows' from 'rig.channels'`. Another possible message is `AttributeError: module 'rig.run' has no attribute 'Canceled'`.

- [ ] **Step 19: Implement `rig/run.py`**

Replace `rig/run.py` completely:

```python
"""rig-run: (rig-id, job-dir) -> measurement -> results/ (spec §5).

Knows nothing about the queue. Hand-invocable:
    uv run rig-run --rig rig-a --registry /srv/rig/registry/rigs.toml <job-dir>

One thread runs the job. The UART reader and the PPK2 fetch thread only fill
queues; every wait -- settle, openocd, boot-off pause, waiting for start and
end -- goes through Job._wait/_pump, which polls meter and UART every POLL_S,
feeds the Session (rig/session.py) and checks cancel and stall. SIGTERM and
SIGINT only set the cancel event; _pump raises Canceled at the next safe point.

Exit codes: 0 span ended by `end` or max_duration_s, 1 any error, 3 device
not found, 130 canceled (SIGTERM/SIGINT/cancel request).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import logging
import os
import pathlib
import shutil
import signal
import sys
import threading
import time
from collections.abc import Callable

from . import __version__, results
from .backends import Backend, get_backend
from .channels import analyze_trace, write_channels_csv
from .devices import DeviceNotFound
from .flash import OPENOCD_MAX_S, FlashTimeout
from .logging_setup import file_logger
from .manifest import elf_path, load_manifest
from .registry import RigEntry, load_registry
from .results import UartCsv, iso_ms
# RunError, Canceled and check_spec live in session.py (the state machine
# raises them) and are re-exported here: rig.run.RunError is the public name.
from .session import (DONE, DRAIN, MAX_EVENTS_IN_META, MEASURING, WAIT,  # noqa: F401
                      Canceled, RunError, Session, check_spec, no_start_message)
from .signals import N_SIGNALS, SAMPLE_RATE_HZ, VDD_V, signal_name
from .spool import read_job
from .trace import TraceWriter, open_trace
from .uart import CONTROL_START

POLL_S = 0.02             # pump cadence
MAX_POLL_GAP_S = 0.5      # longest gap between meter polls after meter.start()
SETTLE_S = 1.0            # power-on -> SWD; shorter fails with 'multidrop' errors
PRE_START_S = 2.0         # meter data kept before the start cut
CUT_WAIT_S = 1.0          # bound for a pending end cut (and an unmapped start)
TAIL_S = 0.3              # UART after the end cut, logged as phase 'post'
STALL_S = 1.0             # no new samples this long = meter stall
MAX_OVERRUN_S = 2.0       # wall-clock backstop beyond max_duration_s
SYNC_WINDOW_S = 2.0       # offset estimator window around an event (§6)
BOOT_OFF_S = 0.2          # boot mode: off time of the power cycle
BOOT_BANNER_S = 5.0       # boot mode: the measured boot's banner must validate within this
TRACE_BYTES_PER_SAMPLE = 5            # float32 current + uint8 bits
DISK_MARGIN = 1.1
DISK_RESERVE_B = 100_000_000
DEFAULT_REGISTRY = "/srv/rig/registry/rigs.toml"
if os.environ.get("RIG_RUN_FAST"):    # tests only: skip the hardware settle wait
    SETTLE_S = 0.0
_STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def _now() -> str:
    return dt.datetime.now().replace(microsecond=0).isoformat()


def _set_handlers(handler) -> dict:
    """signal.signal works in the main thread only; run_job in a test thread
    simply runs without handlers (rigd signals the process, not a thread)."""
    if threading.current_thread() is not threading.main_thread():
        return {}
    return {sig: signal.signal(sig, handler) for sig in _STOP_SIGNALS}


def _restore_handlers(old: dict) -> None:
    for sig, handler in old.items():
        signal.signal(sig, signal.SIG_DFL if handler is None else handler)


def install_cancel_handlers(cancel: threading.Event) -> dict:
    """SIGTERM/SIGINT only set `cancel`: no exception from inside a handler;
    the pump raises Canceled at a safe point (spec §5.3)."""
    return _set_handlers(lambda signum, frame: cancel.set())


class Job:
    """One rig-run: preflight, setup, WAIT_START, MEASURING, DRAIN/POST,
    cleanup. The attributes hold what cleanup needs on every exit path."""

    def __init__(self, entry: RigEntry, job_dir: pathlib.Path, backend: Backend,
                 log: logging.Logger, cancel: threading.Event):
        self.entry, self.backend, self.log, self.cancel = entry, backend, log, cancel
        self.job_dir = pathlib.Path(job_dir)
        self.res = self.job_dir / "results"
        self.t0 = time.monotonic()                  # base of timeout_s (§5.1)
        self.deadline = float("inf")
        self.manifest = None
        self.elf: pathlib.Path | None = None
        self.meta: dict = {}
        self.setup_s: dict[str, float] = {}
        self.csv: UartCsv | None = None
        self.session: Session | None = None
        self.meter = self.uart = None
        self.meter_started = self.uart_started = False
        self._devices = contextlib.ExitStack()
        self._marked = False
        self._last_poll = self._last_data = 0.0
        self.error: BaseException | None = None
        self.analysis_failed = False
        self.cleanup_errors: list[str] = []

    def run(self) -> None:
        if self.res.is_symlink():
            raise RunError("results/ is a symlink; refusing to write through it")
        self.res.mkdir(exist_ok=True)
        self.meta = self._base_meta()
        self.csv = UartCsv(self.res / "uart.csv")
        try:
            self._preflight()
            self._measure()
        except BaseException as e:      # noqa: BLE001 - cleanup runs on every path
            self.error = e
        self._cleanup()
        if self.error is not None:
            raise self.error

    # -- 1. preflight -------------------------------------------------------

    def _base_meta(self) -> dict:
        e = self.entry
        try:                                    # ValueError: broken job.toml (TOMLDecodeError)
            job_id = read_job(self.job_dir).get("job_id")
        except (OSError, ValueError):
            job_id = None
        meta = {"job_id": job_id, "rig_id": e.rig_id, "dut": e.dut, "wiring": e.wiring,
                "probe_serial": e.probe_serial, "ppk2_serial": e.ppk2_serial,
                "backend": self.backend.name, "rigd_version": __version__,
                "sample_rate_hz": SAMPLE_RATE_HZ, "vdd_v": VDD_V, "started": _now()}
        if e.logic_map:                         # wiring at the time of the job
            meta["logic_map"] = dict(e.logic_map)
        try:
            from importlib.metadata import version
            meta["ppk2_api_version"] = version("ppk2-api")
        except Exception:                       # noqa: BLE001 - fake backends need none
            pass
        return meta

    def _preflight(self) -> None:
        m = self.manifest = load_manifest(self.job_dir)
        self.meta.update(elf=m.elf, git_sha=m.git_sha, config_id=m.config_id,
                         start_mode=m.start, max_duration_s=m.max_duration_s,
                         timeout_s=m.timeout_s)
        if m.rig_id and m.rig_id != self.entry.rig_id:
            raise RunError(f"job pinned to {m.rig_id}, running on {self.entry.rig_id}")
        if m.dut != self.entry.dut:
            raise RunError(f"job wants {m.dut}, rig {self.entry.rig_id} is {self.entry.dut}")
        self.elf = elf_path(self.job_dir, m)
        self.deadline = self.t0 + m.timeout_s
        err = self.backend.health(self.entry)
        if err:
            raise RunError(f"preflight: {err}")
        need = (m.max_duration_s * SAMPLE_RATE_HZ * TRACE_BYTES_PER_SAMPLE * DISK_MARGIN
                + DISK_RESERVE_B)
        free = shutil.disk_usage(self.res).free
        if free < need:
            raise RunError(f"preflight: not enough free disk space for max_duration_s="
                           f"{m.max_duration_s:g}: {free / 1e6:.0f} MB free, "
                           f"{need / 1e6:.0f} MB needed on {self.res}")
        self.session = Session(m, self.entry, self.csv, self.log, lambda: TraceWriter(self.res),
                               pre_start_s=PRE_START_S, sync_window_s=SYNC_WINDOW_S,
                               deadline=self.deadline)
        if self.cancel.is_set():
            raise Canceled("canceled before the rig was powered")

    # -- 2.-6. devices, flash, start, span, tail --------------------------

    def _measure(self) -> None:
        m, s = self.manifest, self.session
        self.meter = self._devices.enter_context(self.backend.meter(self.entry))
        self.uart = self._devices.enter_context(self.backend.uart(self.entry))
        self.meter.power_off()
        self.uart.drain()                       # stale CDC bytes, before the reader runs
        self.uart.start()                       # the one reader of this job
        self.uart_started = True
        self.meter.start()
        self.meter_started = True
        self._last_poll = self._last_data = time.monotonic()
        self.log.info("power on, settle %.1f s", SETTLE_S)
        self.meter.power_on()
        self._timed("settle", lambda: self._wait(time.monotonic() + SETTLE_S))
        self._check_deadline("settle")
        flasher = self.backend.flasher(self.entry)
        chip = self._timed("detect", lambda: self._openocd(
            "detect", lambda budget: flasher.detect(budget_s=budget, pump=self._pump)))
        if chip != self.entry.dut:
            raise RunError(f"detected chip {chip}, registry says {self.entry.rig_id} "
                           f"is {self.entry.dut}")
        s.t_flash = time.monotonic()            # openocd halts the old core first (§4.3)
        self._timed("flash", lambda: self._openocd(
            "flash", lambda budget: flasher.program(self.elf, budget_s=budget, pump=self._pump)))
        self.log.info("flashed %s", self.elf.name)
        self._timed("wait_start", self._boot_start if m.start == "boot" else self._wait_start)
        self._measuring()
        self._tail()
        self.meter_started = False
        self.meter.stop()                       # discards undelivered data: only now

    def _timed(self, name: str, fn):
        t = time.monotonic()
        try:
            return fn()
        finally:
            self.setup_s[name] = round(time.monotonic() - t, 3)

    def _check_deadline(self, step: str) -> None:
        if time.monotonic() >= self.deadline:
            raise RunError(f"timeout_s={self.manifest.timeout_s} exhausted during {step}")

    def _openocd(self, step: str, call):
        """One openocd step under min(OPENOCD_MAX_S, what timeout_s has left)."""
        self._check_deadline(step)
        left = self.deadline - time.monotonic()
        try:
            return call(min(OPENOCD_MAX_S, left))
        except FlashTimeout as e:
            if left <= OPENOCD_MAX_S:          # timeout_s was the binding limit
                raise RunError(f"timeout_s={self.manifest.timeout_s} exhausted during "
                               f"{e.step}, attempt {e.attempt}/{e.attempts}") from e
            raise

    def _wait(self, until: float, done: Callable[[], bool] | None = None) -> bool:
        """Pump until done() or monotonic `until`; True if done() became true."""
        while True:
            self._pump()
            if done is not None and done():
                return True
            left = until - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(POLL_S, left))

    def _pump(self) -> None:
        """One poll of meter and UART into the session (§5). Raises Canceled
        or RunError (stall, protocol) at this safe point."""
        s = self.session
        now = time.monotonic()
        if self.meter_started:
            if now - self._last_poll > MAX_POLL_GAP_S:
                self.log.warning("meter not polled for %.2f s", now - self._last_poll)
            blocks = self.meter.poll()          # raises if the fetch thread died
            self._last_poll = now
            if any(len(b.current_uA) for b in blocks):
                self._last_data = now
            s.add_blocks(blocks)
        lines = self.uart.poll() if self.uart_started else []
        for i, line in enumerate(lines):        # strictly in arrival order (§4.3)
            try:
                s.handle_line(line)
            except BaseException:
                s.closed = True                 # the rest of this read is only logged
                for rest in lines[i + 1:]:
                    s.handle_line(rest)
                raise
        s.resolve(now, CUT_WAIT_S)
        self.csv.flush()
        if s.state != WAIT and not self._marked:
            self._mark_measuring()
        if self.cancel.is_set():
            raise Canceled("canceled by SIGTERM/SIGINT or cancel request")
        # Not in DRAIN: the pending end cut is bounded by CUT_WAIT_S (clamp and
        # record end_cut_clamped_ms, §5.1 step 6), not by the stall check.
        if (self.meter_started and s.state not in (DRAIN, DONE)
                and now - self._last_data > STALL_S):
            raise RunError(f"meter stalled: no new samples for {now - self._last_data:.1f} s "
                           f"(STALL_S={STALL_S:g})")

    def _mark_measuring(self) -> None:
        """Provisional meta first, then the marker rigd's watchdog keys on
        (§5.4). The marker stays after the job: removing it during analysis
        would put rigd back on the pre-measurement deadline."""
        self._marked = True
        self._write_meta(provisional=True)
        t = self.session.t_start
        results.write_meta(self.res / ".measuring", {
            "t_mono": t, "t_wall": iso_ms(t + time.time() - time.monotonic()),
            "max_duration_s": self.manifest.max_duration_s})

    def _wait_start(self) -> None:
        self.log.info("waiting for %s (timeout_s=%d)", CONTROL_START, self.manifest.timeout_s)
        s = self.session
        if self._wait(self.deadline, lambda: s.state != WAIT):
            return
        # The start's stamp decides (§4.3): one last poll for a start stamped
        # <= deadline that still sat in the reader's queue. A later stamp
        # raises the same message inside the session ('ignored:after timeout').
        self._pump()
        if s.state == WAIT:
            raise RunError(no_start_message(self.manifest))

    def _boot_start(self) -> None:
        """Pre-check the unmeasured post-flash run, then power-cycle: the
        measurement starts at power-on (cold boot, §5.2)."""
        if not self._wait(self.deadline, lambda: self.session.banner_ok):
            raise RunError(f"boot mode: no valid banner from the flashed image within "
                           f"timeout_s={self.manifest.timeout_s}")
        self.meter.power_off()
        self._wait(time.monotonic() + BOOT_OFF_S)
        self._check_deadline("boot power cycle")
        t_on = time.monotonic()
        self.session.begin_at(t_on)             # refuses a t_on after the deadline
        self.meter.power_on()
        self.log.info("power cycled: measurement starts at power-on")

    def _boot_banner_error(self, detail: str = "") -> RunError:
        return RunError(f"boot mode: no valid banner within BOOT_BANNER_S={BOOT_BANNER_S:g} s "
                        f"after power-on{detail}")

    def _tail(self) -> None:
        """UART after the end cut (phase 'post') for TAIL_S. Boot mode: if the
        span ended before the measured banner validated, keep reading until
        t_on + BOOT_BANNER_S at most; still no valid banner -> the job fails,
        end_reason stays the span's (§5.2)."""
        s = self.session
        until = time.monotonic() + TAIL_S
        if self.manifest.start == "boot" and not s.measured_banner_ok:
            if not self._wait(s.t_on + BOOT_BANNER_S, lambda: s.measured_banner_ok):
                raise self._boot_banner_error(f" (the span ended by {s.end_reason} first)")
        self._wait(until)

    def _measuring(self) -> None:
        s, m = self.session, self.manifest
        backstop = s.t_start + m.max_duration_s + MAX_OVERRUN_S
        while s.state != DONE:
            self._pump()
            now = time.monotonic()
            # Backstop only once the start cut is mapped: before that the
            # session's own CUT_WAIT_S bound (no meter data) applies.
            if s.state == MEASURING and s.start_sample is not None and now >= backstop:
                s.end_by_wall_clock()
            elif (m.start == "boot" and s.state != DONE and not s.measured_banner_ok
                  and now >= s.t_on + BOOT_BANNER_S):
                raise self._boot_banner_error()
            if s.state != DONE:
                time.sleep(POLL_S)

    # -- cleanup (§5.3) -----------------------------------------------------

    def _cleanup(self) -> None:
        """Devices off and closed before any slow I/O, then trace, uart.csv,
        analysis (success only), meta. Each step on its own; the first
        exception overall is the job's error, cleanup failures go to meta."""
        old = _set_handlers(signal.SIG_IGN)     # a second signal must not cut power-off or meta
        try:
            self._cleanup_step("meter", self._stop_meter)
            self._cleanup_step("uart", self._stop_uart)
            self._cleanup_step("devices", self._devices.close)    # output off, ports closed
            if self.session is not None and self.session.writer is not None:
                self._cleanup_step("trace", self.session.writer.close)
            if self.csv is not None:
                self._cleanup_step("uart.csv", self.csv.close)
            if self.error is None:
                self._analyze()
            self._cleanup_step("meta", lambda: self._write_meta(provisional=False))
        finally:
            _restore_handlers(old)

    def _cleanup_step(self, name: str, fn) -> None:
        try:
            fn()
        except Exception as e:                  # noqa: BLE001 - every step must run
            self.log.error("cleanup: %s failed: %s", name, e)
            self.cleanup_errors.append(f"{name}: {e}")
            if self.error is None:
                self.error = e

    def _stop_meter(self) -> None:
        if self.meter_started:
            self.meter_started = False
            self.meter.stop()

    def _stop_uart(self) -> None:
        if not self.uart_started:
            return
        self.uart_started = False
        self.session.closed = True
        for line in self.uart.stop():           # joins the reader thread
            self.session.handle_line(line)

    def _analyze(self) -> None:
        """channels.csv from the finished trace (§8.1). A failure keeps every
        other result and makes the job analysis_error."""
        s = self.session
        try:
            cur, bits, notes = open_trace(self.res)
            rows = analyze_trace(cur, bits, s.spec.signals if s.spec else frozenset())
            write_channels_csv(self.res / "channels.csv", rows)
            total = next(r for r in rows if r["signal"] == "total")
        except Exception as e:                  # noqa: BLE001
            self.log.error("analysis failed: %s", e)
            self.analysis_failed = True
            self.error = RunError(f"analysis failed: {e}")
            return
        for key, col in (("energy_uJ", "e_high_total_uJ"), ("i_mean_uA", "i_high_uA")):
            if total[col] != "":
                self.meta[key] = float(total[col])
        if notes:
            self.meta["trace_notes"] = notes
        self.log.info("span analysed: E=%s uJ, I=%s uA",
                      self.meta.get("energy_uJ"), self.meta.get("i_mean_uA"))

    def _spec_meta(self, spec) -> dict:
        signals = {signal_name(n): {"ppk2": f"D{n}", "gpio": self.entry.logic_map.get(f"d{n}"),
                                    "driven": n in spec.signals}
                   for n in range(N_SIGNALS)}
        return {"chip": spec.chip, "sys_clk_khz": spec.sys_clk_khz,
                "dwt_cyccnt": spec.dwt_cyccnt, "firmware": spec.name,
                "config": spec.config, "signals": signals}

    def _outcome(self) -> dict:
        e, s = self.error, self.session
        measured = s.end_reason if s is not None and s.state == DONE else None
        if isinstance(e, Canceled):
            return {"end_reason": "canceled", "job_status": "canceled", "error": str(e)}
        if self.analysis_failed:
            return {"end_reason": measured, "job_status": "analysis_error", "error": str(e)}
        if e is not None:
            return {"end_reason": measured or "error", "job_status": "error",
                    "error": str(e) or type(e).__name__}
        return {"end_reason": measured, "job_status": "ok"}

    def _write_meta(self, provisional: bool) -> None:
        meta = dict(self.meta)
        if self.setup_s:
            meta["setup_s"] = dict(self.setup_s)
        s = self.session
        if s is not None:
            meta.update(s.meta())
            if s.spec is not None:
                meta.update(self._spec_meta(s.spec))
        if provisional:
            meta["end_reason"] = "incomplete"       # what a SIGKILL leaves behind (§5.3)
        else:
            meta.update(self._outcome())
            meta["finished"] = _now()
            if self.cleanup_errors:
                meta["cleanup_errors"] = list(self.cleanup_errors)
        results.write_meta(self.res / "meta.toml", meta)


def run_job(entry: RigEntry, job_dir: pathlib.Path, backend: Backend,
            log: logging.Logger, cancel: threading.Event | None = None) -> None:
    """Measure one job into <job>/results/. Returns when the span ended by
    `end` or max_duration_s; otherwise raises the job's first error (Canceled
    for a cancel) after cleanup wrote meta.toml."""
    Job(entry, job_dir, backend, log,
        cancel if cancel is not None else threading.Event()).run()


def _setup_log(job_dir: pathlib.Path) -> logging.Logger:
    if (job_dir / "results").is_symlink():
        raise RunError("results/ is a symlink; refusing to write through it")
    (job_dir / "results").mkdir(exist_ok=True)
    return file_logger("rig-run", job_dir / "results" / "run.log")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rig-run", description=__doc__)
    ap.add_argument("job_dir", type=pathlib.Path)
    ap.add_argument("--rig", default=os.environ.get("RIG_ID"), help="rig id (env RIG_ID)")
    ap.add_argument("--registry", type=pathlib.Path,
                    default=pathlib.Path(os.environ.get("RIG_REGISTRY", DEFAULT_REGISTRY)))
    args = ap.parse_args(argv)
    if not args.rig:
        ap.error("--rig or RIG_ID required")
    log = logging.getLogger("rig-run")      # until _setup_log attaches the job log
    cancel = threading.Event()
    old = install_cancel_handlers(cancel)   # from here on SIGTERM only sets the flag
    try:
        log = _setup_log(args.job_dir)
        entry = load_registry(args.registry).get(args.rig)
        run_job(entry, args.job_dir, get_backend(entry), log, cancel)
        return 0
    except DeviceNotFound as e:             # a RuntimeError: must stay above the broad clause
        log.error("device not found: %s", e)
        return 3
    except Canceled as e:                   # also a RuntimeError
        log.error("%s", e)
        return 130
    # RuntimeError: RunError/FlashError/MeterError/SpoolError and bare hardware
    # errors; ValueError: ManifestError/RegistryError/SpecError; OSError: ENOSPC.
    except (RuntimeError, ValueError, OSError) as e:
        log.error("%s", e)
        return 1
    except KeyboardInterrupt:
        log.error("interrupted")
        return 130
    finally:
        _restore_handlers(old)


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 20: Run this task's tests and confirm they pass**

Run: `uv run pytest tests/test_results.py tests/test_flash.py tests/test_fake.py tests/test_session.py tests/test_run.py -q`
Expected: PASS. The fake is real-time, but `RIG_RUN_FAST` cuts detect and flash to 50 ms. About ten tests play the full ~2.3 s selftest span (the meter-silent-in-DRAIN test adds the 1 s `CUT_WAIT_S`); the boot-mode tail tests wait up to `BOOT_BANNER_S` (patched to 0.5 s and 1.5 s); the rest end after `max_duration_s` of 0.3–0.5 s, a cancel or `timeout_s=1`. `tests/test_run.py` takes about 30–50 s.

Then run the full suite: `uv run pytest -q`
Expected: the five files above are green. Other failures are allowed only in these places:
- `tests/test_daemon.py`: rewritten by Task 8.
- `tests/test_e2e_fake.py`: rewritten by Task 11.
- `tests/test_analysis.py`, `tests/test_check.py`, `tests/test_profiles.py`, `tests/test_train_records.py`, `tests/test_selftest.py` and `tests/test_ctl.py`: Task 9 rewrites or deletes these.
- `tests/test_rig_remote.py`: a collection error since Task 5 (`tests.test_ctl` → `rig.ctl` → `rig.profiles` → `has_activity`). Fixed by Task 9.
- `tests/test_rig_marker_host.py`: broken since Task 2 (the `chan=` banner format, and the `rig.profiles` imports). Fixed by Task 10.
- `tests/test_version.py::test_describe_uses_git_describe_when_present`: the known failure.

Any other failure is a regression introduced by this task.

- [ ] **Step 21: Commit**

```bash
git add rig/results.py rig/flash.py rig/backends.py rig/fake.py rig/session.py rig/run.py \
        tests/test_results.py tests/test_flash.py tests/test_fake.py tests/test_session.py \
        tests/test_run.py
git rm --cached --ignore-unmatch tests/test_capture.py
git commit -m "rig-run: UART-controlled state machine, openocd budgets, streamed results

Single-threaded Session (spec 4.3/6) with pending start/end cuts via the
offset estimator, max_duration sample-exact, wall-clock backstop, stall
(not in DRAIN: CUT_WAIT_S clamps there), start and t_on accepted only up to
t0 + timeout_s by their stamps, boot mode pre-check/power-cycle/banner bound
(the tail waits until t_on + BOOT_BANNER_S when the span ended first),
warnings counted per kind, capped in meta and rate-limited in the log;
detect halts the old image (reset halt); pump() polls meter and UART
during every wait incl. openocd (Popen, killed on budget); SIGTERM/SIGINT
set a cancel event, SIG_IGN during cleanup; cleanup order with first-error-
wins and cleanup_errors; atomic meta.toml, provisional meta + .measuring,
streamed uart.csv. Exit codes 0/1/3/130. The fake flasher raises
FlashTimeout like the real one.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

**Notes for reviewer:**
- **Task 6 alignment.**
  - These behaviours were checked against the Task 6 draft:
    - the `FakeFlasher` signatures;
    - `_busy` pumping before its first sleep;
    - `RIG_RUN_FAST` setting detect and flash to 0.05 s and frames to `FAST_FRAMES = 3`;
    - `RIG_FAKE_FRAMES` overriding the frame count;
    - 10 000-sample blocks with a default lag of 0.12 s.
  - Two things are still assumptions:
    - In ok mode the span is exactly `build_selftest_span()` when `RIG_FAKE_FRAMES=20`.
    - The fake stamps a line with emit time + `tx_time_s`. Without the tx time, the ±1 ms (`TOL = 100`) cut checks land about 1.2 ms early.
- **`rig/fake.py` changes in this task.**
  - `_busy` now raises `FlashTimeout(step, 1, 1, budget_s)`, and the program step is named `"flash"` (it was `"program"`).
  - `FlashTimeout` subclasses `FlashError`, so any Task 6 code that catches `FlashError` still works.
  - Only `test_fake.test_flasher_pumps_and_honours_budget` changes. It now also covers the detect timeout.
  - `test_run.test_fake_openocd_out_of_timeout_s_names_the_step` exercises the `FlashTimeout` → `RunError` path on the fake. It unsets `RIG_RUN_FAST` so that flash takes 1.0 s.
- **Backstop gate.**
  - `Job._measuring` fires the wall-clock backstop only when `s.start_sample is not None`. An unmapped start is left to the session's `CUT_WAIT_S` bound, which raises "no meter data". This fixes the race in which a negative test overrun hit `end_by_wall_clock` before the start was mapped.
  - The test now uses `MAX_OVERRUN_S = -0.1`, which puts the backstop at 0.4 s. The start is mapped by about 0.23 s, and at most about 28 000 samples have arrived by then.
- **Cancel in each state.**
  - `test_cancel_before_measuring` covers settle, detect, flash, wait_start and the boot-mode power cycle. Measuring is covered by `test_cancel_while_measuring` and the SIGTERM test, and a second SIGTERM during cleanup is covered too. A signal only sets the cancel event, so each cancel-event case is also the signal path for its state.
  - On the fake, "openocd killed" means the pump's `Canceled` propagates out of `_busy`. The real `kill` + reap is covered by `test_flash.test_pump_exception_kills_openocd`.
  - The boot power cycle is timed under `setup_s.wait_start`, because §8.2 fixes the `setup_s` keys to `{settle, detect, flash, wait_start}`.
- **Exit codes.**
  - 130 covers SIGTERM, SIGINT and an in-process cancel, as `KeyboardInterrupt` already did. rigd (Task 8) keeps its own stored reason, so I see no need for a separate 143.
  - `OSError` was added to the clause for exit code 1. Before this, ENOSPC escaped as a traceback.
- **`.measuring`.** It is TOML with `t_mono` (a system-wide `CLOCK_MONOTONIC` value), `t_wall` and `max_duration_s`. It is written after the provisional meta and is deliberately never deleted. Task 8 must read this format.
- **Stall check scope.**
  - The stall check runs from `meter.start()` through WAIT and MEASURING, not only while MEASURING. The spec lists it under MEASURING, but a meter that dies during WAIT would otherwise surface later only as a confusing cut error.
  - It does not run in DRAIN. There the pending end cut is bounded by `CUT_WAIT_S` alone and clamps (`end_cut_clamped_ms`, §5.1 step 6). Otherwise a meter that stops shortly before the end line would hit `STALL_S` before `CUT_WAIT_S` expires and fail a span whose end is known. `test_run.test_meter_silent_in_drain_clamps_instead_of_stalling` covers this through `Job._pump`/`_measuring`; with the old condition (`state != DONE`) it fails with "meter stalled".
- **Boot-mode control words.**
  - Before `t_on`, every control word gets `ignored:before measurement`, even without a fresh boot. The boot-mode row of the §4.3 table takes precedence over `ignored:no fresh boot`.
  - From `t_on` on, `end` counts with or without a measured banner ("end counts from t_on on").
  - A span that ends (by `end` or `max_duration`) before the measured banner validated does not make the job successful (§5.2). `Job._tail` keeps pumping until `t_on + BOOT_BANNER_S` at most. Still no valid banner: `RunError("boot mode: no valid banner within BOOT_BANNER_S=… s after power-on (the span ended by … first)")`; `end_reason` stays the span's reason and `job_status` becomes `error`.
  - For this the session still parses fresh `boot`/`spec`/`err` lines stamped ≥ `t_on` in DRAIN/DONE while `measured_banner_ok` is false (boot mode only; the rows stay phase `post`, an invalid banner fails at once). This deviates on purpose from the §4.3 row "anything after the end cut: uart.csv only". `measured_banner_ok` is now set for any valid banner stamped ≥ `t_on`, not only in phase `measure`.
- **Meta on failure.**
  - `meta.toml` is written on every exit once `results/` exists, including preflight failures (health, disk, wrong pin). Today's code writes no meta on failure.
  - If only a cleanup step fails after a completed span, `end_reason` stays `end`/`max_duration` and `job_status` becomes `error`.
- **Meta keys beyond §8.2.**
  - Added keys: `offset_spread_ms` (the §6 "envelope spread"), `warnings`, `warnings_total`, `reboots`, `trace_notes`, `error`, `cleanup_errors` and `finished`.
  - `warnings` holds at most `MAX_WARNINGS_IN_META = 20` distinct messages; `warnings_total` counts all of them. Both appear only when a warning occurred.
  - `end_cut_clamped_ms` and `ended_by_wall_clock` appear only when set.
  - Task 9's `rigctl check` may rely on these names.
- **`tests/test_capture.py`.**
  - Deleted here, because `write_trace`/`write_uart_csv` are gone.
  - Task 9 still has to delete `rig/capture.py` and update `rig/analyze.py`.
  - `rig/analyze.py` keeps importing `results.write_meta`, which stays.
- **Duplicated constants.**
  - `POLL_S` exists in both `rig/flash.py` and `rig/run.py`, because `flash` cannot import `run` without a cycle.
  - `OPENOCD_MAX_S` is defined in `flash.py` and re-bound in `run.py`, so `monkeypatch RUN.OPENOCD_MAX_S` works.
- **Signal handlers.** They are installed and restored only in the main thread, so `run_job` called from a test thread runs without them. `main()` restores the original handlers on return, and the SIGTERM/SIGINT tests check this so the pytest process stays intact.
- **Warnings under a flood (§5.3).** `Session._warn(kind, msg)` counts per kind (`warning_counts`), keeps the first 20 distinct messages and logs each kind the first `WARN_LOG_FIRST = 10` times, then every `WARN_LOG_EVERY = 1000`th time with its count. `test_session.test_warning_flood_stays_bounded` sends 100 000 duplicate starts: one message in meta, `warnings_total` exact, 110 log records. Kinds: `duplicate start`, `reboot`, `reboot banner`, `start cut clamped`, `end cut clamped`, `wall clock end`.
- **Deadline by stamp (§4.3).**
  - `Session(…, deadline=…)` gets `Job.deadline` (`t0 + timeout_s`, monotonic). A `start` stamped after it is logged `ignored:after timeout` and fails the job at once with `no_start_message(manifest)`, the same text `_wait_start` raises at the deadline. Stamped exactly at the deadline is accepted (`<=`).
  - `_wait_start` pumps once more after the deadline, so a start stamped ≤ deadline that still sat in the reader's queue is not lost.
  - Boot mode: `Session.begin_at(t_on)` refuses `t_on > deadline` ("timeout_s=… exhausted during boot power cycle"). `Job._check_deadline("boot power cycle")` before the power cycle stays.
- **Detect halts the old image (user decision).** `detect_chip` runs `init; reset halt; shutdown` for each target, so the old image is halted from detection until `program`. Residual risk, documented in the docstring: whether the halt persists after openocd exits is a hardware check (spec §12). The fake does not model this halt; its stale-image mode emits its records 1 ms after power-on, before detect.
- **Corrected test counts.** results 9, flash 15, session 39.

- [ ] **Review-Focus step (Review Focus 4–5): very short span, wall-clock jump**

Add to `tests/test_run.py` (same fixtures/helpers as the earlier steps of this task: fake backend, `RIG_RUN_FAST`, a job dir writer taking manifest overrides):

```python
def test_tiny_max_duration_succeeds(job_factory, run_fake):
    job = job_factory(max_duration_s=0.001, mode="no-end")
    run_fake(job)
    meta = tomllib.loads((job / "results" / "meta.toml").read_text())
    assert meta["end_reason"] == "max_duration"
    assert meta["duration_s"] == pytest.approx(0.001, abs=1e-9)
    rows = read_channels_csv(job / "results" / "channels.csv")
    assert [r["signal"] for r in rows] == [f"signal {n}" for n in range(8)] + ["total"]


def test_wall_clock_jump_does_not_move_limits(job_factory, run_fake, monkeypatch):
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3600.0)   # NTP step forward
    job = job_factory(max_duration_s=0.5, mode="no-end")
    run_fake(job)
    meta = tomllib.loads((job / "results" / "meta.toml").read_text())
    assert meta["end_reason"] == "max_duration"
    assert meta["duration_s"] == pytest.approx(0.5, abs=1e-5)
```

If the fixtures of this task are named differently, adapt only the setup lines. Grep `rig/run.py` (and `rig/session.py` if split) for `time.time(`: allowed only for wall-clock display fields. Run `uv run pytest tests/test_run.py -v` → PASS, commit with the task's commit.

---

### Task 8: rigd: two-stage watchdog, non-blocking SIGTERM→SIGKILL, shared shutdown grace, retention of `.npy` and `.npz`

Read spec §5.3 (the "rigd stopping a job" bullet), §5.4 and §8 (retention) before you start.

**Files:**
- Modify: `rig/spool.py`
  - `TRACE_GLOB` becomes `TRACE_GLOBS`.
  - Add `MEASURING_MARKER` and `Spool.measuring_age`.
  - `prune_traces` loops over both globs; update its docstring.
- Modify: `rig/daemon.py` (complete new content below)
- Modify: `rig/run.py`. This is only the marker path. The literal `results/.measuring` that Task 7 hardcoded becomes `MEASURING_MARKER` from `rig.spool`.
- Modify: `deploy/systemd/rigd.service`. Change only `TimeoutStopSec=30` to `60` and add a comment with the formula. The `odt-*` paths and the Description belong to Task 12.
- Test: `tests/test_daemon.py` (complete rewrite below)
- Test: `tests/test_spool.py` (MANIFEST, import, retention tests, new marker tests)

**Interfaces:**
- Consumes:
  - From Task 1: `rig.manifest.Manifest.max_duration_s: float`, `Manifest.timeout_s: int` and `load_manifest(bundle) -> Manifest`.
  - From Task 7, spec §5.1 step 5: rig-run writes `results/.measuring` when MEASURING starts. The content is the keys `t_mono`, `t_wall` and `max_duration_s`.
  - From Task 7, spec §5.3: rig-run treats SIGTERM as a cancel and exits by itself, writing meta `end_reason = "canceled"`.
  - From Task 6: fake mode `no-start`. `FakeMeter.__exit__` writes `off <rig>` to `RIG_FAKE_OFF_LOG`.
- Produces (new names; the shared contract defines none of them):
  - `rig/spool.py`:
    - `TRACE_GLOBS = ("results/trace_*.npy", "results/trace_*.npz")`
    - `MEASURING_MARKER = "results/.measuring"`. From this task on, `rig/run.py` imports it, so writer and reader share one path.
    - `Spool.measuring_age(job_dir: Path, now: float | None = None) -> float | None`
  - `rig/daemon.py`:
    - constants `TERM_GRACE_S = 5`, `KILL_WAIT_S = 5`, `START_GRACE_S = 60`, `POST_BASE_S = 120`, `POST_FACTOR = 0.25`
    - `Running(job_id, rig_id, proc, job_dir, spawned_at, timeout_s, max_duration_s, measuring_since=None, term_sent_at=None, stop_reason=None, kill_sent_at=None, kill_logged=False)`, with the method `Running.deadline() -> float`
    - `measuring_start(now: float, spawned_at: float, age_s: float) -> float`
    - `Daemon._spawn(rig_id, job_id, m: Manifest, now) -> bool`
    - `Daemon._outcome(r, rc) -> tuple[bool, str | None]`. This is the job's result from its return code and stored stop reason, shared by `_reap` and `shutdown`.
    - `Daemon._file(r, ok, error) -> str | None`. It does `spool.finish`, frees the rig and does the streak bookkeeping. It does no power-off and sends no notification. It returns the text of a due `failures` notification.
    - `Daemon._notify_streak(rig_id, text: str | None) -> None`
    - `Daemon._record_failure` now returns the due notification text (`str | None`) instead of firing it itself.
  - Removed: `Daemon._kill`, `spool.TRACE_GLOB`, and `Running.deadline` as a field.

**Marker format (as Task 7 writes it; rigd reads only the mtime):**
- Task 7's rig-run writes `results/.measuring` once, when MEASURING starts, with the keys `t_mono`, `t_wall` and `max_duration_s`. `tests/test_run.py::test_cancel_while_measuring` asserts those keys. This task does not change the content.
- **rigd never parses the content.** rig-run's `t_mono` is another process's monotonic clock and means nothing to rigd. rigd reads only the file's `st_mtime` (wall clock), through `Spool.measuring_age()`.
- When rigd first sees the marker, `measuring_start()` converts the age to rigd's own monotonic clock. The age is clamped to `[0, now − spawned_at]`, so a wall-clock step can move the start neither into the future nor before the spawn.
- Task 7 ran first, so it hardcoded the path. Step 7 makes `rig/run.py` import `MEASURING_MARKER` from `rig.spool`; `run.py` already imports `read_job` from there. `test_rig_run_uses_the_shared_marker_path` keeps the two in step.

**End-of-job order (normal tick and shutdown):**
- **Order.** Every job end follows the same order: `force_off` first, then `spool.finish`, then the failure-streak notification.
- **Normal tick.** The old `_finish` already had this order: `_off`, then `spool.finish`, then `_record_failure` → `notifier.fire`. It is now explicit: `_finish` = `_off` + `_file` + `_notify_streak`. `test_tick_powers_off_and_files_before_the_streak_notification` pins it. Notifications on a normal tick stay synchronous.
- **`shutdown()`** goes in four steps:
  1. Every child is reaped or given up on: one shared grace, SIGKILL to the survivors, one shared kill wait.
  2. `force_off` runs for **every** rig that had a job, each in its own `try` (`_off`).
  3. `spool.finish` runs for each **reaped** job.
  4. Only then are the streak notifications fired.
- `TimeoutStopSec` covers steps 1–3 only. A slow notify hook (the real `Notifier` allows it 60 s) can delay only the message, never a power-off or a spool move.
- **A child that survives SIGKILL.** Its wait times out.
  - On shutdown, rigd still attempts `force_off` for its rig. It does **not** call `spool.finish`: the job stays in `running/` with an error log, and `recover()` fails it at the next start.
  - In ticks, the job stays in `running/` and in `self.running`, and rigd sends SIGKILL again on every tick until the child is reaped.

---

- [ ] **Step 1: Write the failing spool tests**

In `tests/test_spool.py`, make three changes.

(a) Replace the import line `from rig.spool import Spool, SpoolError, make_job_id, read_job` with:

```python
from rig.spool import MEASURING_MARKER, TRACE_GLOBS, Spool, SpoolError, make_job_id, read_job
```

(b) Replace the whole `MANIFEST = '''…'''` constant with the version below. Task 1 rejects the old `n_steps`/`repeats` keys. If Task 1 already rewrote the constant, make it equal to this.

```python
MANIFEST = '''
[firmware]
elf = "fw.elf"
git_sha = "abc"
config_id = "c"
[rig]
dut = "rp2350"
[measurement]
max_duration_s = 10
timeout_s = 60
'''
```

(c) Replace everything from the line `# -- retention: raw traces are the only thing that grows ----------------------` to the end of the file with:

```python
# -- retention: raw traces are the only thing that grows ----------------------

TRACES = ("trace_current_uA.npy", "trace_bits.npy", "trace_0.npz")   # .npz: results before 0.5.0
KEPT = {"channels.csv", "meta.toml", "uart.csv", "run.log"}


def _traces(d):
    return sorted(f.name for f in (d / "results").iterdir() if f.name.startswith("trace_"))


def test_trace_globs_cover_npy_and_legacy_npz():
    assert TRACE_GLOBS == ("results/trace_*.npy", "results/trace_*.npz")


def _finished_job(spool, name, state, age_s):
    jid = spool.submit(make_bundle(spool.root, name), "leo",
                       NOW + dt.timedelta(seconds=len(name)))
    spool.claim(jid, "rig-a", wiring=1)
    d = spool.finish("rig-a", jid, ok=(state == "done"), error=None if state == "done" else "x")
    res = d / "results"
    res.mkdir()
    for f in (*TRACES, *KEPT):
        (res / f).write_bytes(b"x")
    old = 1_700_000_000.0 - age_s
    for f in res.iterdir():
        os.utime(f, (old, old))
    return d


def test_prune_traces_deletes_only_old_raw_traces(spool):
    old_done = _finished_job(spool, "a", "done", age_s=40 * 86400)
    old_failed = _finished_job(spool, "bb", "failed", age_s=40 * 86400)
    fresh = _finished_job(spool, "ccc", "done", age_s=1 * 86400)
    n = spool.prune_traces(max_age_s=30 * 86400, now=1_700_000_000.0)
    assert n == 2 * len(TRACES)
    for d in (old_done, old_failed):
        assert _traces(d) == []
        assert {f.name for f in (d / "results").iterdir()} == KEPT
    assert _traces(fresh) == sorted(TRACES)
    assert spool.prune_traces(max_age_s=30 * 86400, now=1_700_000_000.0) == 0


def test_prune_traces_ignores_running_and_queued(spool):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    run_dir = spool.claim(jid, "rig-a", wiring=1)
    (run_dir / "results").mkdir()
    for f in TRACES:
        (run_dir / "results" / f).write_bytes(b"x")
        os.utime(run_dir / "results" / f, (0, 0))
    assert spool.prune_traces(max_age_s=1, now=1_700_000_000.0) == 0
    assert _traces(run_dir) == sorted(TRACES)


# -- results/.measuring: watchdog stage 2 (spec §5.4) ----------------------------

# what rig-run writes (Task 7); rigd reads the mtime only, never this content
MARKER_TEXT = 't_mono = 12345.678\nt_wall = "2026-10-09T10:00:01.234"\nmax_duration_s = 100\n'


def test_measuring_age_from_marker_mtime(spool):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    run_dir = spool.claim(jid, "rig-a", wiring=1)
    assert spool.measuring_age(run_dir) is None            # no results/ yet
    (run_dir / "results").mkdir()
    assert spool.measuring_age(run_dir) is None            # results/, no marker
    marker = run_dir / MEASURING_MARKER
    marker.write_text(MARKER_TEXT)
    os.utime(marker, (1_700_000_000.0, 1_700_000_000.0))
    assert spool.measuring_age(run_dir, now=1_700_000_012.5) == 12.5


def test_measuring_age_ignores_a_symlink_or_directory(spool, tmp_path):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    run_dir = spool.claim(jid, "rig-a", wiring=1)
    (run_dir / "results").mkdir()
    target = tmp_path / "elsewhere"
    target.write_text(MARKER_TEXT)
    (run_dir / MEASURING_MARKER).symlink_to(target)
    assert spool.measuring_age(run_dir) is None
    (run_dir / MEASURING_MARKER).unlink()
    (run_dir / MEASURING_MARKER).mkdir()
    assert spool.measuring_age(run_dir) is None
```

- [ ] **Step 2: Write the failing daemon tests (complete new `tests/test_daemon.py`)**

```python
import dataclasses
import datetime as dt
import logging
import os
import pathlib
import re
import signal
import subprocess
import sys
import time
import tomllib

import pytest

from rig import daemon
from rig.config import Config
from rig.daemon import Daemon, measuring_start
from rig.fake import FakeBackend
from rig.registry import parse_registry
from rig.spool import MEASURING_MARKER, Spool, read_job

ROOT = pathlib.Path(__file__).resolve().parents[1]
REG = '''
[rig-f]
dut = "rp2350"
probe_serial = "P"
ppk2_serial = "K"
wiring = 4
backend = "fake"
[rig-g]
dut = "rp2040"
probe_serial = "Q"
ppk2_serial = "L"
wiring = 1
backend = "fake"
'''
MANIFEST = '''
[firmware]
elf = "fw.elf"
git_sha = "abc"
config_id = "c"
[rig]
dut = "{dut}"
[measurement]
max_duration_s = {max_duration}
timeout_s = {timeout}
'''
MARKER_TEXT = 't_mono = 12345.678\nt_wall = "2026-10-09T10:00:01.234"\nmax_duration_s = 100\n'
# Stand-in for rig-run where a test is about rigd's process handling, not about
# rig-run: -c swallows the appended "--rig ... <job-dir>" into sys.argv. The mode
# comes from TEST_CHILD_<RIG> (e.g. TEST_CHILD_RIG_F), else TEST_CHILD:
# exit<n> = exit at once with n; sleep = default SIGTERM; stuck = ignores SIGTERM.
# It never opens the fake meter, so off.log holds rigd's force_off lines only.
CHILD = """
import os, pathlib, signal, sys, time
rig = os.environ["RIG_ID"].replace("-", "_").upper()
mode = os.environ.get("TEST_CHILD_" + rig, os.environ.get("TEST_CHILD", "sleep"))
if mode.startswith("exit"):
    sys.exit(int(mode[4:]))
if mode == "stuck":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
pathlib.Path("child.ready").touch()
time.sleep(600)
"""


class Hook:
    def __init__(self):
        self.events = []

    def fire(self, event, rig, text, key=None):
        self.events.append((event, rig, text, key))
        return True


class Unkillable:
    """A child in uninterruptible sleep (hung USB device): poll() never sees it exit
    and wait() always times out, SIGKILL or not. No real process behind it."""
    pid = 999_999
    returncode = None

    def poll(self):
        return None

    def wait(self, timeout=None):
        raise subprocess.TimeoutExpired("rig-run", timeout)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    monkeypatch.setenv("RIG_FAKE_OFF_LOG", str(tmp_path / "off.log"))
    # make the child fast: rig-run reads these to shorten fixed waits
    monkeypatch.setenv("RIG_RUN_FAST", "1")
    # teardown's shutdown() must not spend the real 5 s on a child that ignores SIGTERM
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 0.5)
    reg_path = tmp_path / "rigs.toml"
    reg_path.write_text(REG)
    spool = Spool(tmp_path / "spool")
    spool.ensure_layout()
    cfg = Config(spool=spool.root, registry=reg_path, log=tmp_path / "rigd.log",
                 poll_s=0.05, health_retry_s=0.2, fail_streak=2)
    hook = Hook()
    d = Daemon(cfg, parse_registry(REG), spool, logging.getLogger("rigd-test"),
               backend_for=lambda e: FakeBackend(), notifier=hook)
    yield d, spool, hook, tmp_path
    d.shutdown("teardown")          # no test may leak a rig-run child into the next one


def submit(spool, name="b", timeout=60, max_duration=10, dut="rp2350", now=None):
    b = spool.staging / "leo" / name
    b.mkdir(parents=True)
    (b / "manifest.toml").write_text(
        MANIFEST.format(dut=dut, timeout=timeout, max_duration=max_duration))
    (b / "fw.elf").write_bytes(b"\x7fELF")
    return spool.submit(b, "leo", now)      # now: FIFO order is the job id, second by second


def use_child(d, monkeypatch, mode):
    monkeypatch.setenv("TEST_CHILD", mode)
    d.cfg = dataclasses.replace(d.cfg, rig_run=[sys.executable, "-c", CHILD])


def adopt_unkillable(d, spool, now=1000.0):
    """Claim a job on rig-f and track it as if rigd had spawned an Unkillable child."""
    jid = submit(spool, "w")
    job_dir = spool.claim(jid, "rig-f", wiring=4)
    r = daemon.Running(jid, "rig-f", Unkillable(), job_dir, spawned_at=now,
                       timeout_s=600, max_duration_s=10)
    d.running["rig-f"] = r
    return jid, r


def record_killpg(monkeypatch):
    """Signals rigd sends, instead of sending them (Unkillable has no real pid)."""
    sent = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: sent.append((pid, sig)))
    return sent


def record_force_off(d, calls):
    """Wrap backend_for so every force_off appends ("off", rig, t_mono) to calls."""
    inner = d.backend_for

    def recording(entry):
        b = inner(entry)
        off = b.force_off
        b.force_off = lambda e: (calls.append(("off", e.rig_id, time.monotonic())), off(e))[1]
        return b

    d.backend_for = recording


def wait_ready(job_dir, timeout=10.0):
    """The child has installed its SIGTERM disposition (stuck) or is plainly asleep."""
    t_end = time.monotonic() + timeout
    while not (job_dir / "child.ready").exists():
        assert time.monotonic() < t_end, f"child in {job_dir} never got ready"
        time.sleep(0.01)


def run_until(d, pred, timeout=20.0, now=None):
    """Tick until pred(); now: a fixed fake tick time (None = the real clock)."""
    t_end = time.monotonic() + timeout
    while time.monotonic() < t_end:
        d.tick(now)
        if pred():
            return True
        time.sleep(0.05)
    return False


def timed_tick(d, now):
    t = time.monotonic()
    d.tick(now)
    return time.monotonic() - t


def off_lines(tmp):
    p = tmp / "off.log"
    return p.read_text().splitlines() if p.exists() else []


def test_binding_constants():
    # no world fixture here, so TERM_GRACE_S is the shipped value, not the test one
    assert (daemon.TERM_GRACE_S, daemon.KILL_WAIT_S) == (5, 5)
    assert (daemon.START_GRACE_S, daemon.POST_BASE_S, daemon.POST_FACTOR) == (60, 120, 0.25)


def test_rig_run_uses_the_shared_marker_path():
    """Writer (rig-run) and reader (rigd) of results/.measuring share one constant."""
    import rig.run
    assert rig.run.MEASURING_MARKER is MEASURING_MARKER
    assert ".measuring" not in (ROOT / "rig" / "run.py").read_text()


def test_rigd_unit_stop_timeout_covers_shutdown():
    unit = (ROOT / "deploy" / "systemd" / "rigd.service").read_text()
    m = re.search(r"^TimeoutStopSec=(\d+)$", unit, re.M)
    assert m and int(m.group(1)) == 60
    # one shared grace + kill wait + force_off (<= 10 s) for 4 rigs, serially; the
    # streak notifications come after all of that and are deliberately not counted
    assert int(m.group(1)) >= 5 + daemon.KILL_WAIT_S + 4 * 10


def test_claim_run_done(world):
    d, spool, hook, tmp = world
    jid = submit(spool)
    d.tick()
    assert spool.find(jid).state == "running" and "rig-f" in d.running
    assert run_until(d, lambda: spool.find(jid).state == "done", timeout=30)
    res = spool.done / jid / "results"
    assert (res / "channels.csv").exists() and (res / "meta.toml").exists()
    assert read_job(spool.done / jid)["wiring"] == 4
    assert d.running == {}
    # the real rig-run's FakeMeter logs its own "off rig-f" on exit; rigd's force_off is last
    assert off_lines(tmp)[-1] == "off rig-f"


def test_running_stores_manifest_limits(world, monkeypatch):
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "sleep")
    submit(spool, timeout=42, max_duration=7.5)
    d.tick(now=1000.0)
    r = d.running["rig-f"]
    assert (r.timeout_s, r.max_duration_s, r.spawned_at) == (42, 7.5, 1000.0)
    assert r.measuring_since is None and r.term_sent_at is None


def test_two_rigs_run_in_parallel(world, monkeypatch):
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "sleep")
    a = submit(spool, "a", dut="rp2350")
    b = submit(spool, "b", dut="rp2040")
    d.tick()
    assert {r.job_id for r in d.running.values()} == {a, b}


def test_dut_matching_leaves_job_queued(world):
    d, spool, hook, _ = world
    j = submit(spool, "n", dut="nrf52")
    d.tick()
    assert spool.find(j).state == "queued"


# -- watchdog, two stages (spec §5.4) -------------------------------------------

def test_watchdog_stage1_without_measurement_start(world, monkeypatch):
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "sleep")
    t0 = time.monotonic()
    jid = submit(spool, timeout=10, max_duration=5)
    d.tick(now=t0)
    r = d.running["rig-f"]
    limit = t0 + 10 + daemon.START_GRACE_S
    assert r.deadline() == pytest.approx(limit)
    d.tick(now=limit - 0.5)
    assert r.term_sent_at is None
    d.tick(now=limit + 0.5)
    assert r.term_sent_at == limit + 0.5
    assert run_until(d, lambda: spool.find(jid).state == "failed", now=limit + 1)
    err = (spool.failed / jid / "error.txt").read_text()
    assert "watchdog" in err and "timeout_s=10" in err
    assert off_lines(tmp) == ["off rig-f"]


def test_watchdog_stage2_runs_from_the_measuring_marker(world, monkeypatch):
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "sleep")
    t0 = time.monotonic()
    jid = submit(spool, timeout=10, max_duration=100)
    d.tick(now=t0)
    r = d.running["rig-f"]
    marker = spool.running / "rig-f" / jid / MEASURING_MARKER
    marker.parent.mkdir(exist_ok=True)
    marker.write_text(MARKER_TEXT)
    w = time.time() - 3                         # rig-run started measuring 3 s ago
    os.utime(marker, (w, w))
    d.tick(now=t0 + 5)
    assert r.measuring_since == pytest.approx(t0 + 2, abs=0.5)
    allowance = 100 + daemon.POST_BASE_S + daemon.POST_FACTOR * 100       # 245 s
    assert r.deadline() == pytest.approx(r.measuring_since + allowance)
    d.tick(now=t0 + 10 + daemon.START_GRACE_S + 1)                        # stage 1 is over
    assert r.term_sent_at is None
    d.tick(now=r.deadline() - 0.5)
    assert r.term_sent_at is None
    d.tick(now=r.deadline() + 0.5)
    assert r.term_sent_at is not None and "max_duration_s=100" in r.stop_reason
    assert run_until(d, lambda: spool.find(jid).state == "failed", now=r.deadline() + 1)
    assert "watchdog" in (spool.failed / jid / "error.txt").read_text()
    assert off_lines(tmp) == ["off rig-f"]


def test_marker_seen_late_is_back_dated_once(world, monkeypatch):
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "sleep")
    t0 = time.monotonic()
    jid = submit(spool, timeout=10, max_duration=100)
    d.tick(now=t0)
    r = d.running["rig-f"]
    marker = spool.running / "rig-f" / jid / MEASURING_MARKER
    marker.parent.mkdir(exist_ok=True)
    marker.write_text(MARKER_TEXT)
    d.tick(now=t0 + 20)
    first = r.measuring_since
    assert first == pytest.approx(t0 + 20, abs=0.5)
    w = time.time() + 1000                      # rewritten marker, clock jump: ignored
    os.utime(marker, (w, w))
    d.tick(now=t0 + 30)
    assert r.measuring_since == first


@pytest.mark.parametrize("age, expected", [
    (3.0, 97.0),          # normal: back-dated by the age
    (-50.0, 100.0),       # wall clock stepped back: not in the future
    (1e6, 90.0),          # wall clock stepped forward: not before the spawn
])
def test_measuring_start_clamps_the_wall_clock_age(age, expected):
    assert measuring_start(now=100.0, spawned_at=90.0, age_s=age) == expected


# -- two-phase stop (spec §5.3) --------------------------------------------------

def test_cancel_request_terminates(world, monkeypatch):
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "sleep")
    jid = submit(spool, timeout=600)
    d.tick()
    spool.request_cancel(jid, "leo asked")
    assert run_until(d, lambda: spool.find(jid).state == "failed", timeout=10)
    assert "canceled: leo asked" in (spool.failed / jid / "error.txt").read_text()
    assert off_lines(tmp) == ["off rig-f"]


def test_stuck_child_is_killed_after_grace_without_blocking_another_rig(world, monkeypatch):
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "exit0")
    monkeypatch.setenv("TEST_CHILD_RIG_F", "stuck")
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 5)       # fake tick times: costs nothing
    t0 = time.monotonic()
    a = submit(spool, "a", dut="rp2350")
    d.tick(now=t0)
    wait_ready(spool.running / "rig-f" / a)
    r = d.running["rig-f"]
    spool.request_cancel(a, "leo asked")
    assert timed_tick(d, t0 + 1) < 0.5                    # SIGTERM sent, nothing waited on
    assert (r.term_sent_at, r.stop_reason) == (t0 + 1, "canceled: leo asked")
    # rig-g keeps working while rig-f sits in its grace
    b = submit(spool, "b", dut="rp2040")
    assert run_until(d, lambda: spool.find(b).state == "done", now=t0 + 2)
    assert r.proc.poll() is None and r.kill_sent_at is None   # SIGTERM ignored, no KILL yet
    assert spool.find(a).state == "running"
    assert timed_tick(d, t0 + 1 + 5 - 0.1) < 0.5
    assert r.kill_sent_at is None
    assert timed_tick(d, t0 + 1 + 5) < 0.5
    assert r.kill_sent_at == t0 + 1 + 5
    assert run_until(d, lambda: spool.find(a).state == "failed", timeout=10, now=t0 + 7)
    assert r.proc.returncode == -signal.SIGKILL
    assert "canceled: leo asked" in (spool.failed / a / "error.txt").read_text()
    assert d.running == {}
    assert sorted(off_lines(tmp)) == ["off rig-f", "off rig-g"]


def test_job_is_finished_only_after_the_child_was_reaped(world, monkeypatch):
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "stuck")
    t0 = time.monotonic()
    jid = submit(spool, timeout=600)
    d.tick(now=t0)
    wait_ready(spool.running / "rig-f" / jid)
    spool.request_cancel(jid, "x")
    for k in range(1, 4):                       # inside the grace: still running, no force_off
        d.tick(now=t0 + k * 0.1)
    assert spool.find(jid).state == "running" and "rig-f" in d.running
    assert off_lines(tmp) == []


def test_unreaped_child_stays_running_and_gets_sigkill_every_tick(world, monkeypatch, caplog):
    """A child that survives SIGKILL (D state) is never filed while it lives: the job
    stays in running/, the rig stays occupied, and every tick sends SIGKILL again."""
    d, spool, hook, tmp = world
    sent = record_killpg(monkeypatch)
    t0 = 1000.0
    jid, r = adopt_unkillable(d, spool, now=t0)
    spool.request_cancel(jid, "leo asked")
    d.tick(now=t0 + 1)                          # SIGTERM; fixture grace is 0.5 s
    assert sent == [(Unkillable.pid, signal.SIGTERM)]
    with caplog.at_level(logging.ERROR, logger="rigd-test"):
        for t in (1.5, 2, 4, 7, 8):             # first SIGKILL at +1.5, then every tick
            d.tick(now=t0 + t)
    assert sent[1:] == [(Unkillable.pid, signal.SIGKILL)] * 5
    assert r.kill_sent_at == t0 + 1.5
    assert caplog.text.count("did not die after SIGKILL") == 1   # said once, at +7 (>= KILL_WAIT_S)
    assert spool.find(jid).state == "running" and d.running["rig-f"] is r
    assert off_lines(tmp) == []                 # no force_off while the child may hold the PPK2
    assert not [e for e in hook.events if e[0] == "failures"]
    d.running.clear()                           # no real process: nothing for teardown to stop


def test_first_stop_reason_wins(world, monkeypatch):
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "stuck")
    t0 = time.monotonic()
    jid = submit(spool, timeout=1)
    d.tick(now=t0)
    wait_ready(spool.running / "rig-f" / jid)
    spool.request_cancel(jid, "leo asked")
    d.tick(now=t0 + 1)
    d.tick(now=t0 + 1 + daemon.START_GRACE_S + 1)       # watchdog would fire now
    assert d.running["rig-f"].stop_reason == "canceled: leo asked"


def test_shutdown_shares_one_grace_across_stuck_children(world, monkeypatch):
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "stuck")
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 1.0)
    a = submit(spool, "a", dut="rp2350")
    b = submit(spool, "b", dut="rp2040")
    d.tick()
    wait_ready(spool.running / "rig-f" / a)
    wait_ready(spool.running / "rig-g" / b)
    procs = [r.proc for r in d.running.values()]
    t = time.monotonic()
    d.shutdown("test")
    took = time.monotonic() - t
    assert 1.0 <= took < 1.8                    # one shared grace; per child would be >= 2.0
    assert [p.returncode for p in procs] == [-signal.SIGKILL] * 2
    for jid in (a, b):
        assert spool.find(jid).state == "failed"
        assert "rigd stopped (test)" in (spool.failed / jid / "error.txt").read_text()
    assert sorted(off_lines(tmp)) == ["off rig-f", "off rig-g"]
    assert d.running == {}


def test_shutdown_powers_off_every_rig_before_any_notification(world, monkeypatch):
    """force_off for all rigs and the spool moves come first; a slow notify hook runs
    only after them, so it is not part of what TimeoutStopSec has to cover."""
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "stuck")
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 0.5)
    monkeypatch.setattr(daemon, "KILL_WAIT_S", 0.5)
    a = submit(spool, "a", dut="rp2350")
    b = submit(spool, "b", dut="rp2040")
    d.tick()
    wait_ready(spool.running / "rig-f" / a)
    wait_ready(spool.running / "rig-g" / b)
    calls = []
    record_force_off(d, calls)

    class SlowHook(Hook):
        def fire(self, event, rig, text, key=None):
            calls.append(("notify", rig, time.monotonic(),
                          (spool.find(a).state, spool.find(b).state)))
            time.sleep(0.3)                     # the real hook may take up to 60 s
            return super().fire(event, rig, text, key)

    d.notifier = SlowHook()
    d.fail_streak = {"rig-f": 1, "rig-g": 1}    # this failure completes a streak on both rigs
    t = time.monotonic()
    d.shutdown("test")
    assert [c[0] for c in calls] == ["off", "off", "notify", "notify"]
    assert {c[1] for c in calls if c[0] == "off"} == {"rig-f", "rig-g"}
    last_off = max(c[2] for c in calls if c[0] == "off")
    assert last_off - t < daemon.TERM_GRACE_S + daemon.KILL_WAIT_S + 0.5
    assert all(c[3] == ("failed", "failed") for c in calls if c[0] == "notify")
    assert {e[1] for e in d.notifier.events if e[0] == "failures"} == {"rig-f", "rig-g"}
    assert d.running == {}


def test_shutdown_leaves_a_child_that_survives_sigkill_in_running(world, monkeypatch, caplog):
    """No spool.finish for a job whose child is still alive: recover() at the next
    start fails it. force_off is still attempted, the DUT must not stay powered."""
    d, spool, hook, tmp = world
    sent = record_killpg(monkeypatch)
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 0.2)
    monkeypatch.setattr(daemon, "KILL_WAIT_S", 0.2)
    jid, r = adopt_unkillable(d, spool, now=time.monotonic())
    d.fail_streak = {"rig-f": 5}                 # a filed failure would notify at once
    with caplog.at_level(logging.ERROR, logger="rigd-test"):
        d.shutdown("test")
    assert [s for _, s in sent] == [signal.SIGTERM, signal.SIGKILL]
    assert off_lines(tmp) == ["off rig-f"]
    assert spool.find(jid).state == "running"
    assert "did not die after SIGKILL" in caplog.text and jid in caplog.text
    assert not [e for e in hook.events if e[0] == "failures"]
    assert d.running == {}                      # rigd exits; nothing is tracked any more
    d.recover()                                 # the next start
    assert spool.find(jid).state == "failed"
    assert "restart" in (spool.failed / jid / "error.txt").read_text()


def test_shutdown_finishes_children_that_obey_sigterm_at_once(world, monkeypatch):
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "sleep")
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 5)
    jid = submit(spool, timeout=600)
    d.tick()
    wait_ready(spool.running / "rig-f" / jid)
    t = time.monotonic()
    d.shutdown("test")
    assert time.monotonic() - t < 2.0           # no full grace for a child already gone
    assert spool.find(jid).state == "failed"


@pytest.mark.parametrize("end", ["exit0", "exit3", "cancel", "watchdog", "kill", "shutdown"])
def test_force_off_after_every_end(world, monkeypatch, end):
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, {"exit0": "exit0", "exit3": "exit3", "kill": "stuck"}.get(end, "sleep"))
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 0.2)
    t0 = time.monotonic()
    jid = submit(spool, timeout=5)
    d.tick(now=t0)
    job_dir = spool.running / "rig-f" / jid
    if end in ("cancel", "kill"):
        wait_ready(job_dir)
        spool.request_cancel(jid, "x")
    if end == "shutdown":
        d.shutdown("test")
    else:
        later = t0 + 5 + daemon.START_GRACE_S + 1 if end == "watchdog" else None
        assert run_until(d, lambda: spool.find(jid).state in ("done", "failed"), now=later)
    assert spool.find(jid).state == ("done" if end == "exit0" else "failed")
    assert off_lines(tmp) == ["off rig-f"]          # CHILD never opens the meter: rigd's line only
    assert d.running == {}


def test_cancel_reaches_rig_run_which_exits_within_grace(world, monkeypatch):
    """Real rig-run: SIGTERM sets its cancel flag, it cleans up and exits by itself."""
    d, spool, hook, tmp = world
    monkeypatch.setenv("RIG_FAKE_MODE", "no-start")
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 5)
    jid = submit(spool, timeout=60)
    d.tick()
    r = d.running["rig-f"]
    uart = spool.running / "rig-f" / jid / "results" / "uart.csv"
    t_end = time.monotonic() + 20
    while not (uart.exists() and "spec," in uart.read_text()):   # WAIT_START reached
        assert time.monotonic() < t_end and r.proc.poll() is None
        time.sleep(0.05)
    spool.request_cancel(jid, "leo asked")
    assert run_until(d, lambda: spool.find(jid).state == "failed", timeout=20)
    assert r.kill_sent_at is None                 # exited inside the grace, no SIGKILL
    meta = tomllib.loads((spool.failed / jid / "results" / "meta.toml").read_text())
    assert meta["end_reason"] == "canceled"
    assert "canceled: leo asked" in (spool.failed / jid / "error.txt").read_text()
    # the real rig-run's FakeMeter logs its own "off rig-f" on exit; rigd's force_off is last
    assert off_lines(tmp)[-1] == "off rig-f"


# -- health, claim, recovery -----------------------------------------------------

def test_unhealthy_rig_notifies_once_and_keeps_job_queued(world, monkeypatch):
    d, spool, hook, _ = world
    monkeypatch.setenv("RIG_FAKE_MODE", "unhealthy")
    use_child(d, monkeypatch, "sleep")
    jid = submit(spool)
    d.tick(); d.tick(); d.tick()
    assert spool.find(jid).state == "queued"
    assert [e[0] for e in hook.events].count("unhealthy") >= 1
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    time.sleep(0.25)                       # health_retry_s
    d.tick()
    assert spool.find(jid).state == "running"
    assert ("healthy", "rig-f") in [(e[0], e[1]) for e in hook.events]


def test_failure_streak_notifies(world, monkeypatch):
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "exit3")
    a = submit(spool, "a"); b = submit(spool, "b")
    assert run_until(d, lambda: spool.find(a).state == "failed" and spool.find(b).state == "failed")
    assert "rig-run exit 3" in (spool.failed / a / "error.txt").read_text()
    assert any(e[0] == "failures" and e[1] == "rig-f" for e in hook.events)


def test_tick_powers_off_and_files_before_the_streak_notification(world, monkeypatch):
    """Normal ticks notify synchronously, but only after force_off and spool.finish."""
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "exit3")
    seen = []

    class CheckingHook(Hook):
        def fire(self, event, rig, text, key=None):
            seen.append((event, rig, off_lines(tmp), spool.find(jid).state))
            return super().fire(event, rig, text, key)

    d.notifier = CheckingHook()
    d.fail_streak = {"rig-f": 1}                # this failure completes the streak
    jid = submit(spool)
    assert run_until(d, lambda: spool.find(jid).state == "failed")
    assert seen == [("failures", "rig-f", ["off rig-f"], "failed")]


def test_invalid_queued_manifest_is_failed_not_skipped(world):
    d, spool, hook, _ = world
    jid = submit(spool)
    (spool.queue / jid / "manifest.toml").write_text("this is = not toml")
    d.tick()
    assert spool.find(jid).state == "failed"
    assert "invalid manifest" in (spool.failed / jid / "error.txt").read_text()


def test_spawn_failure_fails_job_instead_of_stranding(world):
    d, spool, hook, _ = world
    d.cfg = dataclasses.replace(d.cfg, rig_run=["/nonexistent/rig-run"])
    jid = submit(spool)
    d.tick()
    assert spool.find(jid).state == "failed" and d.running == {}
    assert "cannot start" in (spool.failed / jid / "error.txt").read_text()


def test_recover_moves_stale_running_to_failed(world, tmp_path):
    d, spool, hook, tmp = world
    jid = submit(spool)
    spool.claim(jid, "rig-f", wiring=4)
    d.recover()
    assert spool.find(jid).state == "failed"
    assert "restart" in (spool.failed / jid / "error.txt").read_text()
    assert "off rig-f" in (tmp / "off.log").read_text()


def test_recover_moves_a_job_without_job_toml_to_failed(world, caplog):
    """A crash between write_job and rename leaves no readable job.toml; recover must
    still empty running/, or the ghost keeps its rig busy across every restart."""
    d, spool, hook, tmp = world
    bad = submit(spool, "bad")
    good = submit(spool, "good")
    spool.claim(bad, "rig-f", wiring=4)
    spool.claim(good, "rig-g", wiring=1)
    (spool.running / "rig-f" / bad / "job.toml").unlink()
    with caplog.at_level(logging.INFO, logger="rigd-test"):
        d.recover()                        # must not raise: one bad job, one good one
    assert spool.find(good).state == "failed"
    assert spool.find(bad).state == "failed"
    assert "recover" in caplog.text


def test_recover_survives_an_unmovable_job(world, caplog):
    d, spool, hook, tmp = world
    bad = submit(spool, "bad")
    good = submit(spool, "good")
    spool.claim(bad, "rig-f", wiring=4)
    spool.claim(good, "rig-g", wiring=1)
    (spool.failed / bad).mkdir()           # rename onto a non-empty dir: ENOTEMPTY
    (spool.failed / bad / "leftover").write_text("x")
    with caplog.at_level(logging.INFO, logger="rigd-test"):
        d.recover()                        # must not raise: one stuck job, one good one
    assert spool.find(good).state == "failed"
    assert "recover" in caplog.text


def test_health_sweep_checks_every_rig_without_queued_jobs(world, monkeypatch):
    d, spool, hook, _ = world
    monkeypatch.setenv("RIG_FAKE_MODE", "unhealthy")
    d.health_sweep()
    assert set(d.unhealthy) == {"rig-f", "rig-g"}
    assert {e[1] for e in hook.events if e[0] == "unhealthy"} == {"rig-f", "rig-g"}


def test_repeated_unhealthy_transitions_use_distinct_keys(world, monkeypatch):
    d, spool, hook, _ = world
    monkeypatch.setenv("RIG_FAKE_MODE", "unhealthy")
    d.health_sweep()
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    time.sleep(0.25)                       # health_retry_s
    d.health_sweep()
    monkeypatch.setenv("RIG_FAKE_MODE", "unhealthy")
    d.health_sweep()
    down = [e for e in hook.events if e[:2] == ("unhealthy", "rig-f")]
    assert len(down) == 2 and down[0][3] != down[1][3]
    assert ("healthy", "rig-f") in [e[:2] for e in hook.events]


def test_spawn_failure_counts_toward_failure_streak(world):
    d, spool, hook, _ = world
    d.cfg = dataclasses.replace(d.cfg, rig_run=["/nonexistent/rig-run"])
    submit(spool, "a"); submit(spool, "b")
    d.tick(); d.tick()
    assert any(e[0] == "failures" and e[1] == "rig-f" for e in hook.events)


def test_finish_survives_a_deleted_job_toml(world, monkeypatch, caplog):
    """A job whose metadata vanished (deleted job.toml, ENOSPC in write_job) must
    still leave running/ -- otherwise tick() raises on every poll forever."""
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "sleep")
    jid = submit(spool, timeout=600)
    d.tick()
    (spool.running / "rig-f" / jid / "job.toml").unlink()
    spool.request_cancel(jid, "leo asked")
    assert run_until(d, lambda: spool.find(jid).state == "failed", timeout=10)
    assert d.running == {}
    assert "leo asked" in (spool.failed / jid / "error.txt").read_text()


def test_finish_error_does_not_wedge_the_rig(world, monkeypatch, caplog):
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "sleep")
    submit(spool)
    d.tick()
    monkeypatch.setattr(spool, "finish",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("ENOSPC")))
    r = d.running["rig-f"]
    with caplog.at_level(logging.ERROR, logger="rigd-test"):
        d._finish(r, False, "boom")
    assert d.running == {}                      # the rig is free for the next job
    assert "ENOSPC" in caplog.text
    os.killpg(r.proc.pid, signal.SIGKILL)       # untracked now: the fixture cannot stop it
    r.proc.wait(timeout=5)


def test_tick_sweeps_health_with_an_empty_queue(world, monkeypatch):
    """Spec §3: a rig unplugged while nothing is queued must be noticed too."""
    d, spool, hook, _ = world
    monkeypatch.setenv("RIG_FAKE_MODE", "unhealthy")
    probes = []
    inner = d.backend_for

    def counting(entry):
        b = inner(entry)
        health = b.health
        b.health = lambda e: (probes.append(e.rig_id), health(e))[1]
        return b

    d.backend_for = counting
    d.tick(now=100.0)
    assert {e[1] for e in hook.events if e[0] == "unhealthy"} == {"rig-f", "rig-g"}
    n = len(probes)
    d.tick(now=100.1)                           # < health_retry_s (0.2): no re-probe
    assert len(probes) == n
    d.tick(now=100.5)
    assert len(probes) > n


def test_unclaimable_job_is_failed_and_the_next_one_runs(world, monkeypatch):
    """Kimi K0: a corrupt job.toml in the OLDEST queued job blocked the rig forever."""
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "sleep")
    a = submit(spool, "a", now=dt.datetime(2026, 9, 5, 12, 0, 0))
    b = submit(spool, "b", now=dt.datetime(2026, 9, 5, 12, 0, 1))
    (spool.queue / a / "job.toml").write_text("x = [")
    d.tick()                                    # a is refused ...
    d.tick()                                    # ... and b takes the rig
    assert spool.find(a).state == "failed"
    assert "claim failed" in (spool.failed / a / "error.txt").read_text()
    assert spool.find(b).state == "running" and d.running["rig-f"].job_id == b


# -- retention ---------------------------------------------------------------------

def _old_traces(spool, name="old"):
    jid = submit(spool, name)
    spool.claim(jid, "rig-f", wiring=1)
    d = spool.finish("rig-f", jid, ok=True)
    (d / "results").mkdir()
    paths = [d / "results" / f for f in
             ("trace_current_uA.npy", "trace_bits.npy", "trace_0.npz", "channels.csv")]
    for p in paths:
        p.write_bytes(b"x")
        os.utime(p, (0, 0))
    return paths


def test_health_sweep_prunes_old_npy_and_legacy_npz_traces(world):
    d, spool, hook, _ = world
    cur, bits, legacy, channels = _old_traces(spool)
    d.health_sweep()
    assert not cur.exists() and not bits.exists() and not legacy.exists()
    assert channels.exists()


def test_retention_zero_keeps_traces(world):
    d, spool, hook, _ = world
    d.cfg = dataclasses.replace(d.cfg, trace_retention_days=0)
    paths = _old_traces(spool)
    d.health_sweep()
    assert all(p.exists() for p in paths)


def test_run_logs_its_version_at_startup(world, caplog):
    import rig
    d, spool, hook, tmp = world
    d._stop = True                          # run() logs "up", then leaves the loop at once
    with caplog.at_level(logging.INFO, logger="rigd-test"):
        d.run()
    assert f"rigd v{rig.__version__} up: 2 rigs" in caplog.text
```

Changes from the old file:
- The stage-1 and stage-2 tests replace `test_watchdog_kills_and_turns_off`. With `timeout=1`, that test would now take 61 s of real time.
- `test_cancel_request_kills` is now `test_cancel_request_terminates`.
- Two shutdown tests replace `test_shutdown_kills_children`.
- `test_claim_run_done` asserts `channels.csv`/`meta.toml` instead of `energy.csv`. Its off-log check is `off_lines(tmp)[-1]`, because the real rig-run's FakeMeter also writes `off rig-f`.
- `test_finish_error_does_not_wedge_the_rig` no longer calls `d._kill`.
- Every test that only needs a long-running child uses the `CHILD` stand-in instead of the fake's `hang` mode. What `hang` means after Task 6 is up to rig-run. `CHILD` never opens the meter, so those tests can assert `off_lines(tmp) == [...]` exactly.
- `_old_trace` is now `_old_traces` and covers `.npy` and the legacy `.npz`.
- New: `test_rig_run_uses_the_shared_marker_path`.
- New, for the end-of-job order:
  - `test_shutdown_powers_off_every_rig_before_any_notification`;
  - `test_tick_powers_off_and_files_before_the_streak_notification`.
- New, for children that survive SIGKILL. Both use the `Unkillable` Popen stub, whose `poll()` never returns a code and whose `wait()` raises `TimeoutExpired`, with `os.killpg` recorded instead of called:
  - `test_unreaped_child_stays_running_and_gets_sigkill_every_tick`;
  - `test_shutdown_leaves_a_child_that_survives_sigkill_in_running`.
- New helpers: `Unkillable`, `adopt_unkillable`, `record_killpg` and `record_force_off`. `subprocess` is imported for `TimeoutExpired`.

- [ ] **Step 3: Run the tests and see them fail**

Run: `uv run pytest tests/test_spool.py tests/test_daemon.py -q`

Expected: both files fail at collection with `ImportError: cannot import name 'MEASURING_MARKER' from 'rig.spool'`.

The failure moves as you implement:
- After Step 4, `test_daemon.py` still fails at collection, now with `ImportError: cannot import name 'measuring_start' from 'rig.daemon'`.
- After Step 6, the only failure is `test_rig_run_uses_the_shared_marker_path`, with `AttributeError: module 'rig.run' has no attribute 'MEASURING_MARKER'`. Step 7 fixes it.

- [ ] **Step 4: Implement the spool changes in `rig/spool.py`**

Replace the line `TRACE_GLOB = "results/trace_*.npz"` with:

```python
#: Raw traces, pruned by retention: the .npy span files (spec 2026-10-09 §8) and the
#: per-repeat .npz files of results written before 0.5.0, which still sit in done/.
TRACE_GLOBS = ("results/trace_*.npy", "results/trace_*.npz")
#: Written by rig-run when the measurement starts (spec §5.4; t_mono, t_wall,
#: max_duration_s). rigd reads only its mtime (watchdog stage 2): rig-run's t_mono
#: is another process's clock. rig/run.py imports this, so both use one path.
MEASURING_MARKER = "results/.measuring"
```

Replace the whole `prune_traces` method with:

```python
    def prune_traces(self, max_age_s: float, now: float | None = None) -> int:
        """Delete raw PPK2 traces older than max_age_s from done/ and failed/.

        The trace is the only thing that grows (~1.8 GB per hour of span at
        100 kS/s); channels.csv, meta.toml, uart.csv and run.log stay, so a job
        remains inspectable after its evidence is gone. Age = file mtime, i.e.
        when rig-run last wrote it. running/ and queue/ are never touched."""
        now = time.time() if now is None else now
        n = 0
        for base in (self.done, self.failed):
            for glob in TRACE_GLOBS:
                for p in base.glob("*/" + glob):
                    try:
                        if p.is_file() and not p.is_symlink() and now - p.stat().st_mtime > max_age_s:
                            p.unlink()
                            n += 1
                    except OSError:
                        continue
        return n
```

Append this after `cancel_requested`, at the end of class `Spool`:

```python

    def measuring_age(self, job_dir: pathlib.Path, now: float | None = None) -> float | None:
        """Seconds since rig-run started measuring, from the mtime of
        results/.measuring; None while there is no such regular file. Wall clock
        on both sides, so rigd needs no clock shared with the rig-run process."""
        now = time.time() if now is None else now
        try:
            st = os.lstat(job_dir / MEASURING_MARKER)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):          # a symlink or directory is no marker
            return None
        return now - st.st_mtime
```

`rig/spool.py` already imports `os`, `stat` and `time`.

- [ ] **Step 5: Run the spool tests and see them pass**

Run: `uv run pytest tests/test_spool.py -q`

Expected: all pass (29 tests, if Task 1 added none to this file).

- [ ] **Step 6: Implement rigd (complete new `rig/daemon.py`)**

```python
"""rigd: consumes the queue, one job per rig, no database (spec §5).

Stopping a job (cancel, watchdog, shutdown) is two-phase and never blocks a tick
(spec 2026-10-09 §5.3): SIGTERM to the process group now, SIGKILL on a later tick
once TERM_GRACE_S passed (and again on every tick until the child is gone), and
_finish only after the child has been reaped. Every job end runs in one order:
force_off, then spool.finish, then the failure-streak notification.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import logging
import math
import os
import pathlib
import signal
import subprocess
import sys
import time

from . import __version__
from .backends import get_backend
from .config import Config, ConfigError, load_config
from .logging_setup import file_logger
from .manifest import Manifest, ManifestError, load_manifest
from .notify import Notifier
from .registry import Registry, RegistryError, load_registry
from .spool import Spool, SpoolError

STDOUT_LOG = "rigd-stdout.log"
TERM_GRACE_S = 5          # SIGTERM -> SIGKILL; rig-run's cleanup (power off, meta) fits easily
KILL_WAIT_S = 5           # SIGKILL -> reaped: shutdown waits this long, ticks log after it
# Watchdog (spec §5.4), the last resort: rig-run enforces timeout_s and max_duration_s
# itself, where the data is saved. Stage 1 until results/.measuring exists:
#   spawn + timeout_s + START_GRACE_S
# stage 2 from the measurement start (drain, cleanup and analysis grow with the span):
#   measuring + max_duration_s + POST_BASE_S + POST_FACTOR * max_duration_s
START_GRACE_S = 60
POST_BASE_S = 120
POST_FACTOR = 0.25
# deploy/systemd/rigd.service TimeoutStopSec=60 has to cover shutdown() up to the point
# where every rig is off and every reaped job is filed: one shared TERM_GRACE_S (5) +
# KILL_WAIT_S (5) + force_off per rig, serially (PPK2 open + output off, <= 10 s each,
# 4 rigs: 40) = 50 s, plus 10 s margin (the spool moves are renames). Change both
# together. The failure-streak notifications come after all of that and are NOT in the
# formula: if a slow hook (Notifier allows 60 s) runs into systemd's SIGKILL, only the
# message is lost, never a power-off.


@dataclasses.dataclass
class Running:
    job_id: str
    rig_id: str
    proc: subprocess.Popen
    job_dir: pathlib.Path
    spawned_at: float                       # rigd's monotonic clock, as every time below
    timeout_s: int                          # from the manifest, read at claim time
    max_duration_s: float
    measuring_since: float | None = None    # from results/.measuring, see measuring_start()
    term_sent_at: float | None = None
    stop_reason: str | None = None          # stored with the SIGTERM, reported by _finish
    kill_sent_at: float | None = None       # the first SIGKILL; later ones are not recorded
    kill_logged: bool = False

    def deadline(self) -> float:
        """Stage 1 until rig-run reports measuring, stage 2 after (spec §5.4)."""
        if self.measuring_since is None:
            return self.spawned_at + self.timeout_s + START_GRACE_S
        return (self.measuring_since + self.max_duration_s
                + POST_BASE_S + POST_FACTOR * self.max_duration_s)


def measuring_start(now: float, spawned_at: float, age_s: float) -> float:
    """rigd-monotonic time of the measurement start, from the marker's age.

    The marker's mtime is wall clock, rigd's deadlines are monotonic: convert via the
    age, clamped to [0, now - spawned_at]. A wall-clock step (NTP) can then neither
    date the start before the spawn nor into the future."""
    return now - min(max(age_s, 0.0), max(now - spawned_at, 0.0))


class Daemon:
    def __init__(self, cfg: Config, registry: Registry, spool: Spool, log: logging.Logger,
                 backend_for=get_backend, notifier: Notifier | None = None):
        self.cfg, self.registry, self.spool, self.log = cfg, registry, spool, log
        self.backend_for = backend_for
        self.notifier = notifier or Notifier(cfg.notify_hook, log)
        self.running: dict[str, Running] = {}
        self.unhealthy: dict[str, float] = {}
        self.fail_streak: dict[str, int] = {}
        self._last_sweep = -math.inf
        self._transitions = 0
        self._stop = False

    # -- helpers -----------------------------------------------------------

    def _off(self, rig_id: str) -> None:
        # Its own try per rig: one PPK2 that fails to open must not keep the others on.
        # Bounded by the backend (PPK2 open + output off, <= 10 s, see TimeoutStopSec).
        entry = self.registry.get(rig_id)
        try:
            self.backend_for(entry).force_off(entry)
        except Exception as e:                    # noqa: BLE001
            self.log.error("%s: force_off failed: %s", rig_id, e)

    def _signal(self, r: Running, sig: int) -> None:
        # The group, not the pid: openocd and anything else rig-run started goes too.
        # Only while the leader is unreaped, which keeps its pid (= pgid) from reuse;
        # poll() reaps an exited leader, and _reap finishes the job on the next tick.
        if r.proc.poll() is not None:
            return
        try:
            os.killpg(r.proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            # Exited between poll() and killpg; macOS answers EPERM, not ESRCH,
            # for a group whose only member is a zombie.
            pass

    def _stop_job(self, r: Running, reason: str, now: float) -> None:
        """Phase 1: SIGTERM and return. The first reason wins: a job canceled by its
        user stays 'canceled' even if the watchdog or a shutdown comes along later."""
        if r.term_sent_at is not None:
            return
        self.log.warning("%s: stopping %s: %s", r.rig_id, r.job_id, reason)
        r.term_sent_at, r.stop_reason = now, reason
        self._signal(r, signal.SIGTERM)

    def _escalate(self, r: Running, now: float) -> None:
        """Phase 2, on later ticks: SIGKILL once the grace is over, then again on every
        tick until the child is reaped (_reap files the job then). Never waits."""
        if r.kill_sent_at is None:
            if now - r.term_sent_at < TERM_GRACE_S:
                return
            self.log.warning("%s: %s ignored SIGTERM for %.1f s; SIGKILL",
                             r.rig_id, r.job_id, now - r.term_sent_at)
            r.kill_sent_at = now
        elif not r.kill_logged and now - r.kill_sent_at >= KILL_WAIT_S:
            # Uninterruptible sleep on a hung USB device: the job stays in running/ and
            # the rig occupied until the child is gone; that needs a human, so say it
            # once, loudly. SIGKILL is pending already, resending it is harmless.
            self.log.error("%s: child %d of %s did not die after SIGKILL; retrying every"
                           " tick, the rig stays occupied", r.rig_id, r.proc.pid, r.job_id)
            r.kill_logged = True
        self._signal(r, signal.SIGKILL)

    @staticmethod
    def _outcome(r: Running, rc: int) -> tuple[bool, str | None]:
        """(ok, error) of a reaped job: stopped by us means failed, whatever rc says."""
        if r.stop_reason is not None:
            return False, r.stop_reason
        return rc == 0, None if rc == 0 else f"rig-run exit {rc}"

    def _record_failure(self, rig_id: str, job_id: str, error: str | None) -> str | None:
        """Streak bookkeeping for every way a job can fail, spawn included. Returns the
        text of a due 'failures' notification; the caller fires it via _notify_streak
        once the rig is off and the job is filed, never before."""
        self.log.warning("%s: %s failed: %s", rig_id, job_id, error)
        n = self.fail_streak[rig_id] = self.fail_streak.get(rig_id, 0) + 1
        if n >= self.cfg.fail_streak:
            return f"{n} consecutive failed jobs, last: {job_id}: {error}"
        return None

    def _notify_streak(self, rig_id: str, text: str | None) -> None:
        if text is not None:
            # default key: an hourly debounce is what we want for a standing streak.
            self.notifier.fire("failures", rig_id, text)

    def _file(self, r: Running, ok: bool, error: str | None) -> str | None:
        """Move the job out of running/, free the rig, keep the streak. No power-off,
        no notification: the callers order those (see _finish and shutdown)."""
        try:
            self.spool.finish(r.rig_id, r.job_id, ok, error)
        except (SpoolError, OSError, ValueError) as e:
            # Whatever went wrong with the job's files: the rig must be freed, or the
            # slot stays occupied and tick() raises on every poll from here on.
            self.log.error("finish %s: %s", r.job_id, e)
        finally:
            self.running.pop(r.rig_id, None)
        if ok:
            self.fail_streak[r.rig_id] = 0
            self.log.info("%s: %s done", r.rig_id, r.job_id)
            return None
        return self._record_failure(r.rig_id, r.job_id, error)

    def _finish(self, r: Running, ok: bool, error: str | None) -> None:
        """One reaped job on a normal tick: power off, file it, then notify -- a slow
        notify hook may hold up this tick, but never the power-off or the spool move."""
        self._off(r.rig_id)                       # DUT unpowered between jobs, always
        self._notify_streak(r.rig_id, self._file(r, ok, error))

    # -- startup -----------------------------------------------------------

    def recover(self) -> None:
        """Anything in running/ at startup is dead by definition."""
        for info in self.spool.running_jobs():
            self.log.warning("recover: %s on %s -> failed", info.job_id, info.rig_id)
            try:
                if info.rig_id in self.registry.rigs:
                    self._off(info.rig_id)
                self.spool.finish(info.rig_id, info.job_id, ok=False,
                                  error="rigd restart during run; resubmit")
            except (SpoolError, OSError, ValueError) as e:
                # One unreadable job.toml (crash between write_job and rename) must not
                # abort startup: the remaining stale rigs would stay powered forever.
                self.log.error("recover: %s on %s failed: %s", info.job_id, info.rig_id, e)

    def health_sweep(self, now: float | None = None) -> None:
        """Health at daemon start and every health_retry_s, not only before a claim
        (spec §3): a PPK2 unplugged while the queue is empty must be noticed too."""
        now = time.monotonic() if now is None else now
        self._last_sweep = now
        for rig_id in sorted(self.registry.rigs):
            if rig_id in self.running:
                continue          # health() opens the PPK2; never touch a rig mid-run
            self._healthy(rig_id, now)
        self._prune_traces()

    def _prune_traces(self) -> None:
        """Retention rides on the health sweep: same cadence, same 'nothing
        else to do' moment, no extra timer to deploy."""
        days = self.cfg.trace_retention_days
        if days <= 0:
            return
        try:
            n = self.spool.prune_traces(days * 86400)
        except OSError as e:
            self.log.error("trace retention sweep failed: %s", e)
            return
        if n:
            self.log.info("retention: removed %d raw traces older than %g days", n, days)

    # -- one iteration -----------------------------------------------------

    def _reap(self) -> None:
        for r in list(self.running.values()):
            rc = r.proc.poll()
            if rc is None:
                continue                          # alive (or wedged): stays in running/
            self._finish(r, *self._outcome(r, rc))

    def _watchdog_reason(self, r: Running) -> str:
        if r.measuring_since is None:
            return (f"watchdog: no measurement start within timeout_s={r.timeout_s}"
                    f" + {START_GRACE_S} s")
        return (f"watchdog: measurement exceeded max_duration_s={r.max_duration_s:g}"
                f" + {POST_BASE_S + POST_FACTOR * r.max_duration_s:g} s for drain and analysis")

    def _watchdog(self, now: float) -> None:
        for r in list(self.running.values()):
            if r.term_sent_at is not None:
                self._escalate(r, now)
                continue
            note = self.spool.cancel_requested(r.job_dir)
            if note is not None:
                self._stop_job(r, f"canceled: {note}", now)
                continue
            if r.measuring_since is None:
                age = self.spool.measuring_age(r.job_dir)
                if age is not None:
                    r.measuring_since = measuring_start(now, r.spawned_at, age)
                    self.log.info("%s: %s measuring; watchdog stage 2 (%.0f s left)",
                                  r.rig_id, r.job_id, r.deadline() - now)
            if now > r.deadline():
                self._stop_job(r, self._watchdog_reason(r), now)

    def _healthy(self, rig_id: str, now: float) -> bool:
        last = self.unhealthy.get(rig_id)
        if last is not None and now - last < self.cfg.health_retry_s:
            return False
        entry = self.registry.get(rig_id)
        err = self.backend_for(entry).health(entry)
        if err:
            if last is None:
                self.log.error("%s unhealthy: %s", rig_id, err)
                self._notify_transition("unhealthy", rig_id, err)
            self.unhealthy[rig_id] = now
            return False
        if last is not None:
            self.log.info("%s healthy again", rig_id)
            self._notify_transition("healthy", rig_id, "rig is back")
            del self.unhealthy[rig_id]
        return True

    def _notify_transition(self, event: str, rig_id: str, text: str) -> None:
        """Notifier debounces per event:rig for an hour, which would swallow a second
        healthy->unhealthy flip. A transition is news every time, so key it with a
        counter (bounded growth, unlike a timestamp) instead of the default key."""
        self._transitions += 1
        self.notifier.fire(event, rig_id, text, key=f"{event}:{rig_id}:{self._transitions}")

    def _spawn(self, rig_id: str, job_id: str, m: Manifest, now: float) -> bool:
        """Claim + start rig-run. False if the job vanished (canceled meanwhile)."""
        entry = self.registry.get(rig_id)
        try:
            job_dir = self.spool.claim(job_id, rig_id, entry.wiring)
        except SpoolError as e:
            self.log.info("%s: %s not claimed: %s", rig_id, job_id, e)
            if (self.spool.queue / job_id).is_dir():
                # Still queued, so this was no lost rename race against rigctl cancel:
                # the job itself is broken and would be retried forever, blocking the rig.
                self.log.error("%s: %s is unclaimable: %s", rig_id, job_id, e)
                with contextlib.suppress(SpoolError):
                    self.spool.cancel_queued(job_id, f"claim failed: {e}")
            return False
        cmd = list(self.cfg.rig_run) + ["--rig", rig_id, "--registry",
                                        str(self.cfg.registry), str(job_dir)]
        env = dict(os.environ, RIG_ID=rig_id, RIG_REGISTRY=str(self.cfg.registry))
        try:
            with open(job_dir / STDOUT_LOG, "ab") as out:
                proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT,
                                        env=env, start_new_session=True, cwd=job_dir)
        except OSError as e:                      # a claimed job must never sit in running/ untracked
            self.log.error("%s: cannot start rig-run for %s: %s", rig_id, job_id, e)
            error = f"cannot start rig-run: {e}"
            try:
                self.spool.finish(rig_id, job_id, ok=False, error=error)
            except SpoolError as se:
                self.log.error("finish %s: %s", job_id, se)
            # a broken rig_run must get noticed; filed first, then the notification
            self._notify_streak(rig_id, self._record_failure(rig_id, job_id, error))
            return True
        self.running[rig_id] = Running(job_id, rig_id, proc, job_dir, spawned_at=now,
                                       timeout_s=m.timeout_s, max_duration_s=m.max_duration_s)
        self.log.info("%s: started %s (pid %d, timeout_s %d, max_duration_s %g)",
                      rig_id, job_id, proc.pid, m.timeout_s, m.max_duration_s)
        return True

    def _claim(self, now: float) -> None:
        queued = self.spool.queued()
        if not queued:
            return
        manifests = {}
        for info in list(queued):
            try:
                manifests[info.job_id] = load_manifest(info.path)
            except ManifestError as e:            # edited after submit: fail it, do not skip forever
                self.log.warning("%s: invalid manifest: %s", info.job_id, e)
                with contextlib.suppress(SpoolError):
                    self.spool.cancel_queued(info.job_id, f"invalid manifest: {e}")
                queued.remove(info)
        for rig_id in sorted(self.registry.rigs):
            if rig_id in self.running:
                continue
            entry = self.registry.get(rig_id)
            for info in list(queued):
                m = manifests[info.job_id]
                if m.dut != entry.dut or (m.rig_id and m.rig_id != rig_id):
                    continue
                if not self._healthy(rig_id, now):
                    break
                self._spawn(rig_id, info.job_id, m, now)
                queued.remove(info)
                break

    def tick(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._reap()
        self._watchdog(now)
        if now - self._last_sweep >= self.cfg.health_retry_s:
            self.health_sweep(now)
        self._claim(now)

    # -- lifecycle ---------------------------------------------------------

    def shutdown(self, reason: str) -> None:
        """Bounded part first, best-effort part last (TimeoutStopSec, see the constants):
        1. SIGTERM to every job still alive, ONE shared TERM_GRACE_S, SIGKILL to the
           survivors, ONE shared KILL_WAIT_S for reaping them;
        2. force_off every rig that had a job, each in its own try (_off), also for a
           child that survived SIGKILL: the DUT must not stay powered;
        3. file each reaped job (failed, with its stored reason; a job that had exited
           before by itself keeps its rc). A child that survived SIGKILL is NOT filed:
           its job stays in running/ and recover() fails it at the next start;
        4. only then the failure-streak notifications."""
        now = time.monotonic()
        jobs = list(self.running.values())
        for r in jobs:
            if r.proc.poll() is None:              # one that exited already keeps its rc
                self._stop_job(r, f"rigd stopped ({reason}); resubmit", now)
        t_end = now + TERM_GRACE_S
        while any(r.proc.poll() is None for r in jobs) and time.monotonic() < t_end:
            time.sleep(0.05)
        for r in jobs:
            if r.proc.poll() is None:
                self.log.warning("%s: %s ignored SIGTERM; SIGKILL", r.rig_id, r.job_id)
                self._signal(r, signal.SIGKILL)
        t_end = time.monotonic() + KILL_WAIT_S
        reaped = []
        for r in jobs:
            try:
                rc = r.proc.wait(timeout=max(0.0, t_end - time.monotonic()))
            except subprocess.TimeoutExpired:
                # rigd exits anyway; systemd's final SIGKILL (KillMode=mixed) is next.
                self.log.error("%s: child %d of %s did not die after SIGKILL; %s stays in"
                               " running/, recover() fails it at the next start",
                               r.rig_id, r.proc.pid, r.job_id, r.job_id)
                continue
            reaped.append((r, rc))
        for r in jobs:
            self._off(r.rig_id)
        due = [(r.rig_id, self._file(r, *self._outcome(r, rc))) for r, rc in reaped]
        self.running.clear()                       # wedged ones too: rigd is going away
        for rig_id, text in due:
            self._notify_streak(rig_id, text)

    def run(self) -> None:
        def stop(signum, frame):
            self._stop = True
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        self.recover()
        self.health_sweep()
        self.log.info("rigd v%s up: %d rigs, spool %s", __version__, len(self.registry.rigs), self.spool.root)
        while not self._stop:
            try:
                self.tick()
            except Exception:                    # noqa: BLE001 - keep the loop alive
                self.log.exception("tick failed")
            time.sleep(self.cfg.poll_s)
        self.shutdown("signal")


def _setup_log(path: pathlib.Path) -> logging.Logger:
    return file_logger("rigd", path)             # console + one file, no root propagation


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rigd")
    ap.add_argument("--config", type=pathlib.Path, default=None)
    ap.add_argument("--once", action="store_true",
                    help="recover stale jobs + health check, then exit")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
        registry = load_registry(cfg.registry)
    except (ConfigError, RegistryError) as e:
        print(str(e), file=sys.stderr)
        return 2
    spool = Spool(cfg.spool)
    spool.ensure_layout()
    d = Daemon(cfg, registry, spool, _setup_log(cfg.log))
    if args.once:
        d.recover()          # never claims: an --once tick would orphan the child it spawned
        d.health_sweep()
        return 0
    d.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 7: Make rig-run write the marker through `MEASURING_MARKER` (`rig/run.py`)**

Run: `grep -n '\.measuring' rig/run.py`

Expected: exactly one hit. It is the path where Task 7 writes the marker as MEASURING starts, for example `job_dir / "results" / ".measuring"` or `job_dir / "results/.measuring"`.

Make two changes:
1. Replace the import line `from .spool import read_job` with:

   ```python
   from .spool import MEASURING_MARKER, read_job
   ```

2. Replace the path expression on that hit with `job_dir / MEASURING_MARKER`. If the job directory has another local name at that spot (e.g. `jd`), use that name. Change only the path. Leave the content (`t_mono`, `t_wall`, `max_duration_s`) and the way it is written exactly as Task 7 left them.

Run: `grep -n '\.measuring' rig/run.py`

Expected: no output. The test checks for the bare string `.measuring` in `run.py`, so the comment next to the write must say "the MEASURING_MARKER file" rather than spell out the file name.

- [ ] **Step 8: Raise the systemd stop timeout in `deploy/systemd/rigd.service`**

Replace the line `TimeoutStopSec=30`, which comes directly after `KillMode=mixed`, with:

```ini
# Covers rigd's shutdown() until every rig is off and every reaped job filed: SIGTERM
# to every rig-run, one shared TERM_GRACE_S (5 s), SIGKILL, KILL_WAIT_S (5 s), then
# force_off per rig, serially (PPK2 open + output off, <= 10 s each, 4 rigs: 40 s)
# = 50 s, plus 10 s margin. Failure notifications come last and are not counted: if
# this timeout cuts them short, only the message is lost. Keep in step with rig/daemon.py.
TimeoutStopSec=60
```

Leave every other line of the unit unchanged. Task 12 owns the paths and the Description.

- [ ] **Step 9: Run the tests and see them pass**

Run: `uv run pytest tests/test_spool.py tests/test_daemon.py tests/test_run.py -q`

Expected: all three files pass, in about 5–10 s for spool and daemon.
- The slowest daemon tests are these four:
  - `test_shutdown_shares_one_grace_across_stuck_children` (about 1.1 s);
  - `test_shutdown_powers_off_every_rig_before_any_notification` (about 1.2 s: 0.5 s grace plus two 0.3 s hook sleeps);
  - `test_claim_run_done` and `test_cancel_reaches_rig_run_which_exits_within_grace`, which both run the real rig-run on the fake.
- `tests/test_run.py`, Task 7's file, must stay green after the Step 7 path change. In particular `test_cancel_while_measuring` must still find the marker with its keys.

Then run: `uv run pytest -q`

Expected: `test_spool.py`, `test_daemon.py` and `test_run.py` are green. The remaining failures are exactly Task 7's end-state list and nothing new. Tasks 9–11 fix them:
- collection errors through `rig.profiles`: `tests/test_ctl.py` and `tests/test_rig_remote.py`;
- failing until Task 9: `tests/test_analysis.py`, `tests/test_check.py`, `tests/test_profiles.py`, `tests/test_train_records.py` and `tests/test_selftest.py`;
- failing until Tasks 10/11: `tests/test_e2e_fake.py` and `tests/test_rig_marker_host.py`;
- pre-existing: `tests/test_version.py::test_describe_uses_git_describe_when_present`.

If any other test fails, it is a regression from this task.

- [ ] **Step 10: Commit**

```bash
git add rig/daemon.py rig/spool.py rig/run.py deploy/systemd/rigd.service tests/test_daemon.py tests/test_spool.py
git commit -m "rigd: two-stage watchdog, non-blocking SIGTERM->SIGKILL, shared shutdown grace, .npy retention

Running stores timeout_s/max_duration_s from the manifest at claim time.
Stage 1 kills at spawn + timeout_s + START_GRACE_S; stage 2 starts at the
mtime of results/.measuring (converted to rigd's monotonic clock, clamped
to [spawn, now]) and allows max_duration_s + POST_BASE_S + POST_FACTOR *
max_duration_s. The marker path is spool.MEASURING_MARKER, shared with
rig-run. Cancel, watchdog and shutdown send SIGTERM to the process group
and return; a later tick sends SIGKILL after TERM_GRACE_S and again on
every tick until the child is reaped, and the job is finished (force_off
first) only after the child was reaped, with the stored reason.
shutdown() shares one grace and one kill wait across all children, then
powers off every rig, then files the reaped jobs, and only then fires
failure-streak notifications; a child that survives SIGKILL leaves its
job in running/ for recover(). Retention prunes trace_*.npy and legacy
trace_*.npz. rigd.service TimeoutStopSec=60 with the formula.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

**Notes for reviewer:**
- **Dry run.** I ran the earlier draft in a scratch copy of the repo, with a stubbed `Manifest.max_duration_s` standing in for Task 1:
  - 40 of 42 daemon tests passed, five times in a row, in about 4.3 s.
  - All 29 spool tests passed.
  - Not run: `test_claim_run_done` and `test_cancel_reaches_rig_run_which_exits_within_grace`, which need Task 6/7's rig-run and fake.
  - Not run either, since Task 7's code is not in the tree yet: `test_rig_run_uses_the_shared_marker_path` and Step 7.
  - Not part of that dry run: the end-of-job-order revision (`_outcome`/`_file`/`_notify_streak`, the new `shutdown()`, SIGKILL on every tick) and its four new tests. They were written against the code above but not executed.
- **Off-log in the real rig-run tests.** In `test_claim_run_done` and `test_cancel_reaches_rig_run_which_exits_within_grace`, both the real rig-run's `FakeMeter.__exit__` and rigd's `force_off` write `off rig-f`. Those two tests therefore assert `off_lines(tmp)[-1] == "off rig-f"`. The tests that use `CHILD` never open the meter, so their exact `==` is valid.
- **macOS finding.** On macOS, `os.killpg` on a group whose leader is a zombie raises `PermissionError` (EPERM), not `ProcessLookupError`. The dry run hit this. `_signal` now calls `proc.poll()` before `killpg`, so the group is signalled only while its leader is unreaped, and it suppresses both errors.
- **Marker coupling with Task 7.**
  - rigd reads only the mtime, so Task 7's content (`t_mono`, `t_wall`, `max_duration_s`) does not matter to it. `t_mono` cannot be used, because it is another process's clock.
  - The marker must be written once, when MEASURING starts. Rewriting it later is harmless, because rigd takes the start only on first sight.
  - Step 7 assumes Task 7 wrote the path as one literal containing `.measuring` in `rig/run.py`. If Task 7 put it in a helper module instead, apply Step 7 there, and point the second assert of `test_rig_run_uses_the_shared_marker_path` at that file.
- **Dependencies on Tasks 6/7:**
  - `test_claim_run_done` needs `channels.csv` and `meta.toml` in the fake's `ok` mode.
  - `test_cancel_reaches_rig_run_which_exits_within_grace` makes four assumptions:
    - fake mode `no-start` exists;
    - `uart.csv` is streamed and contains the `spec,` line while in WAIT_START;
    - rig-run exits on SIGTERM within 5 s and writes `end_reason = "canceled"`;
    - `RIG_RUN_FAST` does not shrink `timeout_s=60` below the time this test needs.
- **End-of-job order.**
  - **Normal ticks** already ran `force_off` → `spool.finish` → notification inside the old `_finish`. The split into `_off` + `_file` + `_notify_streak` keeps that order explicitly and pins it with a test. Those notifications stay synchronous, so a slow hook can delay one tick, never a power-off.
  - **`shutdown()`** used to call `_finish` per job, which put job k's notification (hook timeout 60 s) before job k+1's `force_off`. Now all `force_off` calls come first, then all spool moves, then the notifications.
  - **Defer, not drop.** Streak notifications are deferred to the end of `shutdown()`, not dropped. A failure streak that completes during a shutdown still gets reported. If systemd's `TimeoutStopSec` kills rigd while a notification is running, only that message is lost.
  - The alternative was to skip notifications during shutdown and only log them. It is simpler, but a streak that completes at shutdown would never be reported. Deferring keeps the message, and it is also the variant the order test describes.
- **Behaviour changes:**
  - **A wedged child keeps its rig occupied.** If a child survives SIGKILL (D state on a hung USB device):
    - rigd keeps the job in `running/` and resends SIGKILL on every tick, logging once after `KILL_WAIT_S`. The rig stays occupied until the child is reaped; then `_reap` files the job as usual, `force_off` first.
    - On shutdown, rigd attempts `force_off` for that rig but does not move the job, and `recover()` fails it at the next start.
    - Before, rigd finished the job after 5 s while the process was still alive. This follows the spec ("_finish only after reaped"), but such a rig now needs a human.
    - Caveat: if the wedged process outlives the rigd restart, `recover()` fails the job and frees the rig while the process may still hold the PPK2. The next claim's health check is the guard; a stuck PPK2 shows as unhealthy.
  - **First stop reason wins.** A canceled job that the watchdog or a shutdown catches later keeps "canceled: …".
  - **No `killpg` after reaping.** Because of pid reuse, rigd never signals the group once the leader is reaped. This includes the SIGKILL that is resent on every tick, which `_signal`'s `poll()` guard stops. If rig-run exits on SIGTERM but leaves an orphaned openocd in its group, rig-run's own cleanup has to kill it (Task 7, the spec §5.1 `Popen` + kill).
  - **A job that exited by itself just before shutdown** keeps its own result: `done` on rc 0, else `rig-run exit <rc>`, through `_outcome`. That matches what the old `_reap()` call at the top of `shutdown()` did. That call is gone, because it notified before the other rigs were off.
- **Stop-timeout assumption.**
  - The formula behind `TimeoutStopSec=60` assumes `force_off` takes at most 10 s per rig and that there are at most 4 rigs. It covers shutdown steps 1–3 only; the notifications are deliberately outside it.
  - `test_rigd_unit_stop_timeout_covers_shutdown` checks both the unit value and the inequality.
  - `test_shutdown_powers_off_every_rig_before_any_notification` checks that the last `force_off` ends within grace + kill wait + 0.5 s even with a slow hook.
- **Test manifests.** The MANIFEST constants in both test files are rewritten here for Task 1's schema. If Task 1 already changed them, the step still applies: make them equal to the text above.

---

---

### Task 9: Remove profiles; generic check/analyze; selftest + registry

Spec: §8.1, §8.2, §9, §11.1 (read before starting). Depends on Tasks 5 (`rig/channels.py`, `rig/signals.py`), 6 (`rig/synth.py`), 4 (`rig/trace.py`) and 7 (`rig/results.py`, `rig/run.py` no longer importing `rig.profiles` / `rig.capture`).

**Files:**
- Create: `rig/check.py` (generic verdict, shared by `rigctl check` and the selftest)
- Create: `tests/_results.py` (test helper, not collected: builds a finished `results/` dir from the synthetic selftest span)
- Create: `tests/test_analyze.py`
- Modify (full rewrite): `rig/analyze.py`, `rig/ctl.py`, `rig/selftest.py`, `rig/registry.py`, `deploy/rigs.toml.example`
- Modify (full rewrite): `tests/test_selftest.py`, `tests/test_ctl.py`, `tests/test_registry.py`
- Delete: `rig/profiles/` (whole package: `__init__.py`, `none.py`, `train_steps/{__init__,analysis,check,energy,records}.py`), `rig/capture.py`, `tests/test_train_records.py`, `tests/test_analysis.py`, `tests/test_check.py`, `tests/test_profiles.py`, `tests/test_capture.py` (all seven paths exist at `c213f3c`; Step 12 re-verifies)

**Interfaces:**
- Consumes (contract): `rig.channels.SCHEMA`, `analyze_trace(cur, bits, driven, block=ANALYSIS_BLOCK) -> list[dict]`, `write_channels_csv`, `read_channels_csv`; `rig.signals.N_SIGNALS`, `signal_name(n)`; `rig.trace.TraceWriter`, `open_trace(res_dir) -> (cur, bits, notes)`, `TRACE_FILES`; `rig.results.UartCsv`, `write_meta` (atomic); `rig.uart.UartLine`; `rig.synth.FRAMES`, `FRAME_MS`, `SYNC_GAP_MS`, `width_ms(n)`, `build_selftest_span()`; `rig.manifest.validate_bundle`, `load_manifest`; the meta keys of spec §8.2 that Task 7 writes: `end_reason`, `job_status`, `duration_s`, `stream_gap_ms`, `start_cut_clamped_ms` / `end_cut_clamped_ms` (only when clamped), `ended_by_wall_clock`, `signals."signal n".driven`, `energy_uJ`, `i_mean_uA`, and the first error's message under `error`; uart.csv columns `phase,t,line,event`.
- Produces (contract): `rig.selftest.check_selftest_job(rows: list[dict], meta: dict) -> list[str]`, `check_selftest_runs(per_job_e_uJ: list[float], entry: RigEntry) -> list[str]`, `selftest_manifest(entry) -> dict`, `write_selftest_bundle(dest, elf, entry) -> Path`, constant `SYNC_TOL_MS = 20`; `RigEntry.selftest_e_frame_uJ: tuple[float, float] | None`.
- Produces (new, additive): `rig.selftest.sync_errors_ms(rows) -> tuple[float, float] | None`, `frame_energy_uJ(rows) -> float | None`, `spread_pct(values) -> float`, `SPREAD_TOL_PCT = 0.5`; `rig.check.NotCheckable`, `check_results(res) -> tuple[list[str], list[str]]` (problems, notes), `incomplete_message(res) -> str`, `stream_gap_tol_ms(duration_s) -> float`, `stream_gap_problem(meta) -> str | None`, `clamp_problems(meta) -> list[str]`, `as_float(v) -> float | None`; `rig.analyze.driven_signals(meta) -> frozenset[int]`; `rigctl selftest <rig> [--elf] [--runs N=5] [--wait S=900]` (`--repeats` removed → argparse exit 2); `rig-analyze <job-dir>` (`--profile` removed → argparse exit 2).

**Sync error definition (binding for code, tests and INTERFACE.md in Task 13).**

Convention: **signed, in ms; positive = the host's cut lies LATER than the firmware's request.** This reads as a latency. The largest term in spec §6 is the probe's CDC latency, and it can only make the cut late, so most hardware values should be positive.

Derivation:
- Let `T_s` be the instant the firmware calls `rig_measure_start()` and `T_e` the instant it calls `rig_measure_end()`.
- The selftest firmware raises its first edge at `T_s + SYNC_GAP_MS` and its last fall is at `T_e − SYNC_GAP_MS` (`SYNC_GAP_MS = 50`, `rig.synth`).
- The host's start cut lies at `T_s + e_s` and its end cut at `T_e + e_e`. Times in channels.csv are relative to the start cut.

This gives:
- `t_first_rise = (T_s + 50) − (T_s + e_s) = 50 − e_s`  ⇒  **`sync_start_error_ms = SYNC_GAP_MS − t_first_rise_ms`**
- `duration = (T_e + e_e) − (T_s + e_s)` and `t_last_fall = (T_e − 50) − (T_s + e_s)`, so `duration − t_last_fall = 50 + e_e`  ⇒  **`sync_end_error_ms = (duration_ms − t_last_fall_ms) − SYNC_GAP_MS`**

All three inputs come from channels.csv:
- `t_first_rise_ms` = the smallest `t_first_rise_us` over the eight signals, divided by 1000.
- `t_last_fall_ms` = the largest `t_last_fall_us` over the eight signals (signal 7's last fall), divided by 1000.
- `duration_ms` = `t_high_total_us` of the `total` row (the span duration, spec §8.1), divided by 1000.

Transmission time:
- rig-run already maps each control line to the start of its transmission: `sample_at(t_event, tx_s=tx_time_s(line))` (Task 7), which is spec §6's `round((t_e − TX_S − o) / DT)`.
- The firmware's `SYNC_GAP_MS` counts from the call. The 14-byte `\r\n!rig,start\r\n` fits the 32-byte UART TX FIFO, so the call returns without waiting for the bytes to go out.
- **So the check has no tx term.** Subtracting `tx_time_s` again would shift both errors by ~1.1 ms.

Limit: `|error| ≤ SYNC_TOL_MS = 20` passes; anything beyond fails.

- [ ] **Step 1: Record what still imports the code this task deletes**

Run:
```bash
git grep -n -E "rig\.profiles|from \.profiles|rig\.capture|from \.capture|train_steps|read_energy_csv|check_channels|check_selftest\(|selftest_e_step_uJ|selftest_timeout_s|rig\.analyze|analyze_main" -- rig tests drift.py pyproject.toml
```
Expected hits after Tasks 1–8:
- Files this task rewrites or deletes: `rig/analyze.py`, `rig/ctl.py`, `rig/selftest.py`, `rig/registry.py`, `rig/profiles/**`, `rig/capture.py` and the test files listed under **Files**.
- Files later tasks rewrite: `tests/test_e2e_fake.py` (Task 11), `tests/test_rig_marker_host.py` (Task 10, if it has not landed yet) and `drift.py` (Task 13).
- `pyproject.toml` (`rig-analyze = "rig.analyze:main"`, which stays).

If `tests/test_run.py` references `rig.analyze`, it must use the new interface: `rig-analyze <job-dir>`, no `--profile`, no profile files. Task 7's version does not reference it. If a reference is there anyway (for example, Task 7 kept tests from the pre-rewrite file), rewrite it in this task:
- the success call checks the new behaviour (exit 0, `channels.csv` recomputed);
- the `--profile` call becomes `pytest.raises(SystemExit)` with code 2, or is deleted because `tests/test_analyze.py::test_profile_option_is_gone` covers it.

A profile or capture hit in `rig/run.py`, `rig/fake.py`, `rig/manifest.py`, `rig/uart.py`, `tests/test_run.py`, `tests/test_fake.py` or `tests/test_results.py` means an earlier task is incomplete. Stop and report it instead of deleting anything.

- [ ] **Step 2: Registry — failing tests**

Replace `tests/test_registry.py` completely:

```python
import pathlib
import pytest

from rig.registry import RegistryError, load_registry, parse_registry

GOOD = '''
[rig-a]
dut          = "rp2040"
probe_serial = "E6647C740353882E"
ppk2_serial  = "D1B1D4A83E57"
wiring       = 1
logic_map    = { d0 = "GP2", d1 = "GP3", d2 = "GP4", d3 = "GP5", d4 = "GP6", d5 = "GP7", d6 = "GP8", d7 = "GP9" }
notes        = "connected 2026-09-15"
selftest_spread_pct = 0.5

[rig-b]
dut          = "rp2350"
probe_serial = "E664A836A367AF37"
ppk2_serial  = "AAAA"
wiring       = 3
logic_map    = { d0 = "GP2" }
backend      = "fake"
selftest_e_frame_uJ = [100.0, 200.0]
'''
EXAMPLE = pathlib.Path(__file__).resolve().parent.parent / "deploy" / "rigs.toml.example"


def test_parse_two_rigs():
    reg = parse_registry(GOOD)
    a = reg.get("rig-a")
    assert a.dut == "rp2040" and a.wiring == 1 and a.backend == "ppk2"
    assert a.logic_map["d1"] == "GP3"
    assert a.selftest_e_frame_uJ is None and a.selftest_spread_pct == 0.5
    b = reg.get("rig-b")
    assert b.backend == "fake" and b.selftest_e_frame_uJ == (100.0, 200.0)
    assert b.selftest_spread_pct is None


def test_old_band_key_is_rejected():
    """The band of the previous selftest firmware (energy per step) does not
    carry over to the frame energy of signal 7: refuse it, never reinterpret it."""
    with pytest.raises(RegistryError, match="renamed selftest_e_frame_uJ; recalibrate"):
        parse_registry(GOOD.replace("selftest_e_frame_uJ", "selftest_e_step_uJ"))


@pytest.mark.parametrize("band", ["[100.0]", "150.0", "[200.0, 100.0]", '["a", "b"]'])
def test_bad_frame_band_raises(band):
    with pytest.raises(RegistryError, match="selftest_e_frame_uJ"):
        parse_registry(GOOD.replace("[100.0, 200.0]", band))


def test_bad_spread_raises():
    with pytest.raises(RegistryError, match="selftest_spread_pct"):
        parse_registry(GOOD.replace("selftest_spread_pct = 0.5", "selftest_spread_pct = 0"))


def test_example_registry_parses_without_bands():
    """deploy/rigs.toml.example is what install.sh copies to a fresh rig: it
    must load, and carry no selftest numbers until measured on the new firmware."""
    reg = load_registry(EXAMPLE)
    assert sorted(reg.rigs) == ["rig-a", "rig-b", "rig-c", "rig-d"]
    for r in reg.rigs.values():
        assert r.selftest_e_frame_uJ is None and r.selftest_spread_pct is None
        assert r.logic_map["d0"] == "GP2" and r.logic_map["d7"] == "GP9"


def test_duts_and_matching():
    reg = parse_registry(GOOD)
    assert reg.duts() == {"rp2350", "rp2040"}
    assert [r.rig_id for r in reg.matching("rp2350")] == ["rig-b"]
    assert reg.matching("nrf52") == []


def test_unknown_rig_raises():
    with pytest.raises(RegistryError, match="rig-z"):
        parse_registry(GOOD).get("rig-z")


@pytest.mark.parametrize("missing", ["dut", "probe_serial", "ppk2_serial", "wiring"])
def test_missing_field_raises(missing):
    text = "\n".join(l for l in GOOD.splitlines() if not l.startswith(missing))
    with pytest.raises(RegistryError, match=missing):
        parse_registry(text)


def test_bad_backend_raises():
    with pytest.raises(RegistryError, match="backend"):
        parse_registry(GOOD.replace('backend      = "fake"', 'backend = "usb"'))


def test_load_from_file(tmp_path: pathlib.Path):
    p = tmp_path / "rigs.toml"
    p.write_text(GOOD)
    assert load_registry(p).get("rig-a").ppk2_serial == "D1B1D4A83E57"


def test_load_missing_file(tmp_path):
    with pytest.raises(RegistryError, match="rigs.toml"):
        load_registry(tmp_path / "rigs.toml")
```

- [ ] **Step 3: Run — expect FAIL**

Run: `uv run pytest tests/test_registry.py -q`

Expected: FAIL.
- `AttributeError: 'RigEntry' object has no attribute 'selftest_e_frame_uJ'` in `test_parse_two_rigs` and `test_example_registry_parses_without_bands`.
- `DID NOT RAISE` in `test_old_band_key_is_rejected` and in the `test_bad_frame_band_raises` cases.

- [ ] **Step 4: Registry — implement**

Replace `rig/registry.py` completely:

```python
"""Rig registry: which node is wired how. Single source of truth (spec §3)."""
from __future__ import annotations

import dataclasses
import pathlib
import tomllib

BACKENDS = ("ppk2", "fake")


class RegistryError(ValueError):
    pass


@dataclasses.dataclass(frozen=True)
class RigEntry:
    rig_id: str
    dut: str
    probe_serial: str
    ppk2_serial: str
    wiring: int
    logic_map: dict[str, str]                  # physical keys d0..d7 -> GPn (spec §9)
    notes: str = ""
    backend: str = "ppk2"
    selftest_e_frame_uJ: tuple[float, float] | None = None   # signal 7 e_high band; selftest.py
    selftest_spread_pct: float | None = None   # per-rig spread limit across runs; default in selftest.py


@dataclasses.dataclass
class Registry:
    rigs: dict[str, RigEntry]

    def get(self, rig_id: str) -> RigEntry:
        try:
            return self.rigs[rig_id]
        except KeyError:
            raise RegistryError(
                f"unknown rig {rig_id!r}; known: {sorted(self.rigs)}") from None

    def duts(self) -> set[str]:
        return {r.dut for r in self.rigs.values()}

    def matching(self, dut: str) -> list[RigEntry]:
        return sorted((r for r in self.rigs.values() if r.dut == dut),
                      key=lambda r: r.rig_id)


def _frame_band(rig_id: str, raw: dict) -> tuple[float, float] | None:
    if "selftest_e_step_uJ" in raw:
        # Calibrated on the previous selftest firmware (energy per step); the
        # frame energy of signal 7 is a different quantity, nothing carries over.
        raise RegistryError(f"[{rig_id}] selftest_e_step_uJ was renamed selftest_e_frame_uJ; "
                            "recalibrate with rigctl selftest on the new firmware")
    band = raw.get("selftest_e_frame_uJ")
    if band is None:
        return None
    if not isinstance(band, list) or len(band) != 2:
        raise RegistryError(f"[{rig_id}] selftest_e_frame_uJ needs [lo, hi]")
    try:
        lo, hi = float(band[0]), float(band[1])
    except (TypeError, ValueError):
        raise RegistryError(f"[{rig_id}] selftest_e_frame_uJ needs two numbers [lo, hi]") from None
    if lo > hi:
        raise RegistryError(f"[{rig_id}] selftest_e_frame_uJ needs lo <= hi, got [{lo}, {hi}]")
    return lo, hi


def _entry(rig_id: str, raw: dict) -> RigEntry:
    for key in ("dut", "probe_serial", "ppk2_serial", "wiring"):
        if key not in raw:
            raise RegistryError(f"[{rig_id}] missing {key}")
    backend = raw.get("backend", "ppk2")
    if backend not in BACKENDS:
        raise RegistryError(f"[{rig_id}] backend must be one of {BACKENDS}")
    band = _frame_band(rig_id, raw)
    spread = raw.get("selftest_spread_pct")
    if spread is not None:
        spread = float(spread)
        if spread <= 0:
            raise RegistryError(f"[{rig_id}] selftest_spread_pct must be > 0")
    return RigEntry(
        rig_id=rig_id,
        dut=str(raw["dut"]),
        probe_serial=str(raw["probe_serial"]),
        ppk2_serial=str(raw["ppk2_serial"]),
        wiring=int(raw["wiring"]),
        logic_map={str(k): str(v) for k, v in raw.get("logic_map", {}).items()},
        notes=str(raw.get("notes", "")),
        backend=backend,
        selftest_e_frame_uJ=band,
        selftest_spread_pct=spread,
    )


def parse_registry(text: str) -> Registry:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise RegistryError(f"rigs.toml: {e}") from None
    rigs = {}
    for rig_id, raw in data.items():
        if not isinstance(raw, dict):
            raise RegistryError(f"[{rig_id}] must be a table")
        rigs[rig_id] = _entry(rig_id, raw)
    return Registry(rigs)


def load_registry(path: pathlib.Path) -> Registry:
    try:
        return parse_registry(path.read_text())
    except FileNotFoundError:
        raise RegistryError(f"rigs.toml not found: {path}") from None
```

Replace `deploy/rigs.toml.example` completely. The wiring comments stay. The bands and per-rig spread limits go, because both were measured with the previous selftest firmware (spec §9 / §12.4):

```toml
# Rig-Registry dieser Workstation, neu aufgebaut ab 2026-09-15: vier Pico-Boards,
# je Board eine Debug Probe und ein PPK2. Verdrahtung ueberall gleich:
# 3V3 Pin 36 -> PPK2 VOUT + Logic-Port VCC, GP2..GP5 (Pins 4-7) -> D0..D3,
# GP6..GP9 (Pins 9-12, Pin 8 ist GND) -> D4..D7, GND gemeinsam, USB-Buchse des
# Pico leer. signal n der Firmware ist GPIO pin_d0 + n und liegt auf PPK2 Dn;
# logic_map haelt die physische Zuordnung, meta.toml uebernimmt sie je Signal.
# Seriennummern sind die echten Geraete; bei Abweichung bricht rig-run den Job ab.
#
# Namen in Anschlussreihenfolge: rig-a Pico (RP2040), rig-b Pico 2 (RP2350),
# rig-c Pico W (RP2040), rig-d Pico 2 W (RP2350). Achtung beim Lesen alter
# Ergebnisse: Jobs in done/ von vor dem 2026-09-15 mit rig_id "rig-a" stammen
# vom Pico 2 (dut rp2350, Probe E664A836A367AF37, PPK2 E0BC5A859854);
# meta.toml traegt dut und Seriennummern, danach richten.
#
# dut kennt nur "rp2040" und "rp2350" (flash.py TARGETS, run.py
# EXPECTED_SYS_CLK_KHZ, rig_selftest-<dut>.elf). Die W-Boards tragen dieselbe
# dut wie ihr Basis-Board; ein Job ohne rig_id im Manifest landet auf dem
# ersten freien Rig mit passender dut, also je nach Auslastung auf dem W- oder
# dem Basis-Board. Vergleichbare Messreihen pinnen rig_id.
#
# W-Boards blinken beim Boot nicht (LED am CYW43, der stromlos bleibt) --
# Lebenszeichen ist die UART-boot-Zeile.
#
# Selbsttest (rigctl selftest <rig> --runs N): optional je Rig
#   selftest_e_frame_uJ = [lo, hi]   Band fuer den Median von e_high_uJ des
#                                    signal 7 (Last eines Frames) ueber die Laeufe
#   selftest_spread_pct = x          Grenze der Streuung ueber die Laeufe
#                                    (Default 0.5 %)
# Beide werden erst nach Messung mit der aktuellen rig_selftest-Firmware
# eingetragen. Die Baender der frueheren Firmware (selftest_e_step_uJ) gelten
# nicht mehr; der alte Schluessel wird beim Laden abgelehnt.

[rig-a]
dut          = "rp2040"
probe_serial = "E6647C740353882E"
ppk2_serial  = "D1B1D4A83E57"
wiring       = 1
logic_map    = { d0 = "GP2", d1 = "GP3", d2 = "GP4", d3 = "GP5", d4 = "GP6", d5 = "GP7", d6 = "GP8", d7 = "GP9" }
notes        = "Pico (RP2040). 3V3 pin 36 -> PPK2 VOUT + logic VCC; GP2..GP5 = pins 4-7 -> D0..D3, GP6..GP9 = pins 9-12 -> D4..D7 (pin 8 = GND). Connected 2026-09-15."

[rig-b]
dut          = "rp2350"
probe_serial = "E664A836A367AF37"
ppk2_serial  = "E0BC5A859854"
wiring       = 1
logic_map    = { d0 = "GP2", d1 = "GP3", d2 = "GP4", d3 = "GP5", d4 = "GP6", d5 = "GP7", d6 = "GP8", d7 = "GP9" }
notes        = "Pico 2 (RP2350), the board that was rig-a until 2026-09-15 (same probe and PPK2). 3V3 pin 36 -> PPK2 VOUT + logic VCC; GP2..GP5 = pins 4-7 -> D0..D3, GP6..GP9 = pins 9-12 -> D4..D7 (pin 8 = GND). Rewired and connected 2026-09-15."

[rig-c]
dut          = "rp2040"
probe_serial = "E665B8388720A133"
ppk2_serial  = "EFFD7DC1394B"
wiring       = 1
logic_map    = { d0 = "GP2", d1 = "GP3", d2 = "GP4", d3 = "GP5", d4 = "GP6", d5 = "GP7", d6 = "GP8", d7 = "GP9" }
notes        = "Pico W (RP2040 + CYW43; no LED blink, LED sits on the CYW43 which stays unpowered). 3V3 pin 36 -> PPK2 VOUT + logic VCC; GP2..GP5 = pins 4-7 -> D0..D3, GP6..GP9 = pins 9-12 -> D4..D7 (pin 8 = GND). Connected 2026-09-15."

[rig-d]
dut          = "rp2350"
probe_serial = "E665B838874C7D2E"
ppk2_serial  = "ED1AA90394DC"
wiring       = 1
logic_map    = { d0 = "GP2", d1 = "GP3", d2 = "GP4", d3 = "GP5", d4 = "GP6", d5 = "GP7", d6 = "GP8", d7 = "GP9" }
notes        = "Pico 2 W (RP2350 + CYW43; no LED blink, LED sits on the CYW43 which stays unpowered). 3V3 pin 36 -> PPK2 VOUT + logic VCC; GP2..GP5 = pins 4-7 -> D0..D3, GP6..GP9 = pins 9-12 -> D4..D7 (pin 8 = GND). Connected 2026-09-15."
```

Run: `uv run pytest tests/test_registry.py -q`

Expected: PASS (17 tests incl. parametrized).

- [ ] **Step 5: Selftest checks — failing tests**

Replace `tests/test_selftest.py` completely:

```python
import functools
import os
import stat

import pytest

from rig.channels import COLUMNS, analyze_trace
from rig.manifest import validate_bundle
from rig.registry import Registry, RigEntry
from rig.selftest import (SELFTEST_MAX_DURATION_S, SELFTEST_TIMEOUT_S, SPREAD_TOL_PCT,
                          SYNC_TOL_MS, check_selftest_job, check_selftest_runs,
                          frame_energy_uJ, selftest_manifest, spread_pct, sync_errors_ms,
                          write_selftest_bundle)
from rig.signals import N_SIGNALS, signal_name
from rig.synth import FRAME_MS, FRAMES, SYNC_GAP_MS, build_selftest_span, width_ms

ENTRY = RigEntry("rig-a", "rp2350", "P", "K", 1, {})
BAND = RigEntry("rig-a", "rp2350", "P", "K", 1, {}, selftest_e_frame_uJ=(100.0, 200.0))
LOOSE = RigEntry("rig-a", "rp2040", "P", "K", 1, {}, selftest_spread_pct=1.0)
REGISTRY = Registry({"rig-a": ENTRY})
META = {"end_reason": "end", "job_status": "ok", "stream_gap_ms": 0.3, "duration_s": 2.0}


def ideal_rows(start_late_ms: float = 0.0, end_late_ms: float = 0.0,
               e7: float = 150.0) -> list[dict]:
    """channels.csv rows of a selftest span whose start cut lies start_late_ms
    after the firmware's !rig,start and whose end cut lies end_late_ms after its
    !rig,end (negative = early). Times relative to the start cut."""
    rise0 = (SYNC_GAP_MS - start_late_ms) * 1000.0
    rows, last_fall = [], 0.0
    for n in range(N_SIGNALS):
        w = width_ms(n) * 1000.0
        fall = rise0 + (FRAMES - 1) * FRAME_MS * 1000.0 + w
        last_fall = max(last_fall, fall)
        r = {c: "" for c in COLUMNS}
        r.update(schema=2, signal=signal_name(n), driven="yes", edges=2 * FRAMES,
                 n_high=FRAMES, t_high_us=w, t_high_total_us=FRAMES * w,
                 e_high_uJ=e7 if n == 7 else 10.0 * (n + 1), e_high_total_uJ=0.0,
                 i_high_uA=1000.0, duty_pct=1.0, t_first_rise_us=rise0, t_last_fall_us=fall)
        rows.append(r)
    total = {c: "" for c in COLUMNS}
    total.update(schema=2, signal="total",
                 t_high_total_us=last_fall + (SYNC_GAP_MS + end_late_ms) * 1000.0,
                 e_high_total_uJ=5000.0, i_high_uA=900.0)
    rows.append(total)
    return rows


def with_(rows: list[dict], signal: str, **vals) -> list[dict]:
    return [dict(r, **vals) if r["signal"] == signal else dict(r) for r in rows]


@functools.cache
def synth_rows() -> tuple:
    cur, bits = build_selftest_span()
    return tuple(analyze_trace(cur, bits, frozenset(range(N_SIGNALS))))


def test_constants():
    assert SYNC_TOL_MS == 20 and SPREAD_TOL_PCT == 0.5


def test_ideal_rows_pass():
    assert check_selftest_job(ideal_rows(), META) == []
    assert sync_errors_ms(ideal_rows()) == pytest.approx((0.0, 0.0))


def test_synthetic_span_passes_with_zero_sync_error():
    """build_selftest_span() is what the fake backend measures: SYNC_GAP_MS of
    idle before the first rise and after the last fall, i.e. ideal cuts."""
    rows = list(synth_rows())
    assert check_selftest_job(rows, META) == []
    assert sync_errors_ms(rows) == pytest.approx((0.0, 0.0), abs=0.01)


def test_sync_sign_convention_positive_is_late():
    assert sync_errors_ms(ideal_rows(start_late_ms=5.0, end_late_ms=-3.0)) == pytest.approx((5.0, -3.0))
    assert check_selftest_job(ideal_rows(start_late_ms=5.0, end_late_ms=-3.0), META) == []


def test_sync_at_the_limit_passes():
    assert check_selftest_job(ideal_rows(start_late_ms=20.0, end_late_ms=-20.0), META) == []


@pytest.mark.parametrize("start, end, msg", [
    (25.0, 0.0, "sync start error +25.0 ms"),
    (-21.0, 0.0, "sync start error -21.0 ms"),
    (0.0, 21.0, "sync end error +21.0 ms"),
    (0.0, -25.0, "sync end error -25.0 ms"),
])
def test_sync_beyond_limit_fails(start, end, msg):
    probs = check_selftest_job(ideal_rows(start_late_ms=start, end_late_ms=end), META)
    assert any(msg in p for p in probs), probs


@pytest.mark.parametrize("n_high", [FRAMES - 1, FRAMES + 1, 0])
def test_pulse_count_must_be_exact(n_high):
    probs = check_selftest_job(with_(ideal_rows(), "signal 3", n_high=n_high), META)
    assert any(f"signal 3: {n_high} complete pulses, expected {FRAMES}" in p for p in probs)


def test_swapped_signals_5_and_6_fail():
    rows = with_(with_(ideal_rows(), "signal 5", t_high_us=7000.0), "signal 6", t_high_us=6000.0)
    probs = check_selftest_job(rows, META)
    assert any(p.startswith("signal 5: pulse") for p in probs)
    assert any(p.startswith("signal 6: pulse") for p in probs)


@pytest.mark.parametrize("n, width_us, ok", [
    (0, 1019.0, True), (0, 1021.0, False),        # 1 ms: 1 % = 10 us < 20 us floor
    (7, 8079.0, True), (7, 8081.0, False),        # 8 ms: 1 % = 80 us
])
def test_width_tolerance(n, width_us, ok):
    probs = check_selftest_job(with_(ideal_rows(), signal_name(n), t_high_us=width_us), META)
    assert (probs == []) is ok, probs


def test_rises_not_together_fail():
    rise0 = ideal_rows()[0]["t_first_rise_us"]
    assert check_selftest_job(with_(ideal_rows(), "signal 4", t_first_rise_us=rise0 + 10.0), META) == []
    probs = check_selftest_job(with_(ideal_rows(), "signal 4", t_first_rise_us=rise0 + 20.0), META)
    assert any("common rise" in p for p in probs)


def test_undriven_and_missing_signals_fail():
    probs = check_selftest_job(with_(ideal_rows(), "signal 2", driven="no"), META)
    assert any("signal 2" in p and "not driven" in p for p in probs)
    rows = [r for r in ideal_rows() if r["signal"] != "signal 6"]
    assert any("signal 6: no row" in p for p in check_selftest_job(rows, META))


def test_end_reason_clamp_and_stream_gap_fail():
    probs = check_selftest_job(ideal_rows(), META | {"end_reason": "max_duration"})
    assert any("end_reason = max_duration" in p for p in probs)
    probs = check_selftest_job(ideal_rows(), META | {"end_cut_clamped_ms": 2.0})
    assert any("end cut clamped by 2.0 ms" in p for p in probs)
    probs = check_selftest_job(ideal_rows(), META | {"stream_gap_ms": 21.0})
    assert any("stream gap +21.0 ms" in p for p in probs)


def test_frame_energy_is_signal_7_median():
    assert frame_energy_uJ(ideal_rows(e7=123.0)) == 123.0
    assert frame_energy_uJ(with_(ideal_rows(), "signal 7", e_high_uJ="")) is None


def test_runs_pass():
    assert check_selftest_runs([150.0, 150.1, 149.9], ENTRY) == []


def test_spread_default_limit():
    e = [150.0 * (1 + 0.012 * (i % 2)) for i in range(10)]        # 0.596 %
    assert spread_pct(e) == pytest.approx(0.596, abs=0.001)
    probs = check_selftest_runs(e, ENTRY)
    assert any("spread" in p and "0.5 %" in p for p in probs)
    e2 = [150.0 * (1 + 0.008 * (i % 2)) for i in range(10)]       # 0.398 %
    assert check_selftest_runs(e2, ENTRY) == []


def test_spread_limit_per_rig():
    e = [150.0 * (1 + 0.012 * (i % 2)) for i in range(10)]        # 0.596 %
    assert check_selftest_runs(e, LOOSE) == []


def test_frame_band():
    assert check_selftest_runs([150.0, 150.0, 150.0], BAND) == []
    probs = check_selftest_runs([250.0, 250.0, 250.0], BAND)
    assert any("outside band [100.0, 200.0]" in p for p in probs)


def test_single_run_checks_band_but_not_spread():
    assert check_selftest_runs([150.0], ENTRY) == []
    assert any("outside band" in p for p in check_selftest_runs([250.0], BAND))


def test_no_energy_at_all_fails():
    assert check_selftest_runs([], ENTRY) == ["no run delivered a signal 7 energy"]


def _bundle(tmp_path):
    elf = tmp_path / "rig_selftest.elf"
    elf.write_bytes(b"\x7fELF")
    (tmp_path / "staging").mkdir()
    dest = tmp_path / "staging" / "leo" / "selftest-x"
    return write_selftest_bundle(dest, elf, ENTRY)


def test_manifest_is_one_span():
    m = selftest_manifest(ENTRY)
    assert m["measurement"] == {"max_duration_s": SELFTEST_MAX_DURATION_S,
                                "timeout_s": SELFTEST_TIMEOUT_S}
    assert m["rig"] == {"dut": "rp2350", "rig_id": "rig-a"}
    assert m["firmware"]["elf"] == "rig_selftest.elf" and m["firmware"]["config_id"] == "rig_selftest"


def test_write_bundle(tmp_path):
    b = _bundle(tmp_path)
    text = (b / "manifest.toml").read_text()
    assert "repeats" not in text and "n_steps" not in text
    assert (b / "rig_selftest.elf").read_bytes() == b"\x7fELF"
    m = validate_bundle(b, REGISTRY)         # the daemon must accept what we write
    assert m.rig_id == "rig-a" and m.start == "uart"
    assert m.max_duration_s == 10 and m.timeout_s == 60


def test_staging_user_dir_is_private(tmp_path):
    old = os.umask(0o022)
    try:
        _bundle(tmp_path)
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(tmp_path / "staging" / "leo").st_mode) == 0o700
```

- [ ] **Step 6: Run — expect FAIL**

Run: `uv run pytest tests/test_selftest.py -q`

Expected: FAIL at collection with `ImportError: cannot import name 'SELFTEST_MAX_DURATION_S' from 'rig.selftest'`. Once the new module's import line is reached, `ModuleNotFoundError: No module named 'rig.check'` follows.

- [ ] **Step 7: Implement `rig/check.py` and `rig/selftest.py`**

Create `rig/check.py`:

```python
"""rigctl check: the generic verdict on a finished job's results (spec §9).
Problems fail the check; notes (quiet signals, ignored control words, reboots,
trace-file remarks) are printed but do not. Nothing here knows what a signal
means; the selftest reuses the meta checks."""
from __future__ import annotations

import collections
import csv
import pathlib
import tomllib

from .channels import SCHEMA, read_channels_csv
from .signals import N_SIGNALS, signal_name
from .trace import TRACE_FILES, open_trace

REQUIRED_FILES = ("meta.toml", "channels.csv", "uart.csv", *TRACE_FILES)
OK_END_REASONS = ("end", "max_duration")
CLAMP_KEYS = ("start_cut_clamped_ms", "end_cut_clamped_ms")
# Lost USB samples raise the offset estimate between the two cuts (spec §6).
# Below ~20 ms the estimator cannot tell a gap from read jitter; beyond that,
# more than 100 ppm of the span is more than PPK2-vs-host drift.
STREAM_GAP_MIN_MS = 20.0
STREAM_GAP_PPM = 100.0


class NotCheckable(Exception):
    """The result cannot be judged: written by an earlier rig version, or left
    incomplete by a killed rig-run."""


def as_float(v) -> float | None:
    """A channels.csv / meta cell as float; empty cells are None."""
    return None if v is None or v == "" else float(v)


def stream_gap_tol_ms(duration_s: float) -> float:
    return max(STREAM_GAP_MIN_MS, STREAM_GAP_PPM * 1e-6 * duration_s * 1e3)


def stream_gap_problem(meta: dict) -> str | None:
    gap, duration = meta.get("stream_gap_ms"), meta.get("duration_s")
    if gap is None or duration is None:
        return "meta.toml has no stream_gap_ms / duration_s"
    tol = stream_gap_tol_ms(float(duration))
    # Signed (o_end - o_start); a large negative value is no less suspect.
    if abs(float(gap)) > tol:
        return (f"stream gap {float(gap):+.1f} ms over the span (limit +-{tol:.1f} ms): "
                "the PPK2 stream lost samples")
    return None


def clamp_problems(meta: dict) -> list[str]:
    return [f"{key.split('_')[0]} cut clamped by {float(meta[key]):.1f} ms"
            for key in CLAMP_KEYS if key in meta]


def incomplete_message(res: pathlib.Path) -> str:
    try:
        cur, _, _ = open_trace(res)
        readable = f"trace readable up to {len(cur)} samples"
    except (OSError, ValueError) as e:
        readable = f"trace not readable: {e}"
    return f"incomplete (process killed); {readable}"


def _channel_findings(rows: list[dict]) -> tuple[list[str], list[str]]:
    schemas = sorted({str(r.get("schema")) for r in rows})
    if schemas != [str(SCHEMA)]:
        return [f"channels.csv schema {', '.join(schemas) or 'none'}, expected {SCHEMA}"], []
    names = sorted(str(r.get("signal")) for r in rows)
    expected = sorted([signal_name(n) for n in range(N_SIGNALS)] + ["total"])
    problems = [] if names == expected else [f"channels.csv rows {names}, expected {expected}"]
    notes = [f"{r['signal']}: driven but no edges" for r in rows
             if r.get("signal") != "total" and r.get("driven") == "yes"
             and not as_float(r.get("edges"))]
    return problems, notes


def _event_notes(path: pathlib.Path) -> list[str]:
    counts: collections.Counter[str] = collections.Counter()
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            event = row.get("event") or ""
            if event.startswith("ignored:") or event == "reboot":
                counts[event] += 1
    return [f"uart: {event} x{n}" + (" -- the DUT reset during the span" if event == "reboot" else "")
            for event, n in sorted(counts.items())]


def check_results(res: pathlib.Path) -> tuple[list[str], list[str]]:
    """(problems, notes) for <job>/results. Raises NotCheckable for results of
    an earlier rig version and for incomplete ones."""
    if not (res / "meta.toml").is_file():
        return ["results/meta.toml missing"], []
    meta = tomllib.loads((res / "meta.toml").read_text())
    if "end_reason" not in meta:
        raise NotCheckable("result from an earlier rig version; not checkable")
    if meta["end_reason"] == "incomplete":
        raise NotCheckable(incomplete_message(res))
    problems = [f"results/{name} missing" for name in REQUIRED_FILES if not (res / name).is_file()]
    notes: list[str] = []
    reason = meta["end_reason"]
    if reason not in OK_END_REASONS:
        problems.append(f"end_reason = {reason}" + (f": {meta['error']}" if meta.get("error") else ""))
    if meta.get("job_status") != "ok":
        problems.append(f"job_status = {meta.get('job_status')}")
    if meta.get("ended_by_wall_clock"):
        problems.append("ended by the wall-clock backstop: the PPK2 stream lost samples")
    problems += clamp_problems(meta)
    if gap := stream_gap_problem(meta):
        problems.append(gap)
    if (res / "channels.csv").is_file():
        p, n = _channel_findings(read_channels_csv(res / "channels.csv"))
        problems += p
        notes += n
    if (res / "uart.csv").is_file():
        notes += _event_notes(res / "uart.csv")
    if all((res / name).is_file() for name in TRACE_FILES):
        notes += open_trace(res)[2]
    return problems, notes
```

Replace `rig/selftest.py` completely:

```python
"""The rig_selftest firmware as canonical reference job (spec §9).

The firmware drives all eight signals: rig_measure_start(), SYNC_GAP_MS, then
FRAMES frames of FRAME_MS in which all eight rise in one register write and
signal n falls after width_ms(n) = n+1 ms (signal 7 ends with the load);
SYNC_GAP_MS after the last fall rig_measure_end(). One job is judged from its
channels.csv and meta.toml; the frame energy of signal 7 across jobs.

Sync errors, signed ms, positive = the host's cut lies LATER than the
firmware's request. rig-run maps each control line to the start of its
transmission (tx_time_s, spec §6) and the firmware counts SYNC_GAP_MS from the
call, so no transmission term appears here:
    start: first rise at SYNC_GAP_MS - e_s  ->  e_s = SYNC_GAP_MS - t_first_rise
    end:   duration = t_last_fall + SYNC_GAP_MS + e_e
           ->  e_e = (duration - t_last_fall) - SYNC_GAP_MS
"""
from __future__ import annotations

import pathlib
import shutil
import statistics
import subprocess

import tomli_w

from .check import as_float, clamp_problems, stream_gap_problem
from .registry import RigEntry
from .signals import N_SIGNALS, signal_name
from .synth import FRAMES, SYNC_GAP_MS, width_ms

SELFTEST_ELF = "rig_selftest.elf"
SELFTEST_CONFIG_ID = "rig_selftest"       # the firmware's spec line echoes it
# The span is ~2 s (50 ms + 20 frames of 100 ms + 50 ms); max_duration_s only
# bounds a firmware that never sends !rig,end, which then fails on end_reason.
SELFTEST_MAX_DURATION_S = 10
SELFTEST_TIMEOUT_S = 60
SYNC_TOL_MS = 20
WIDTH_TOL_PCT = 1.0
WIDTH_TOL_MIN_US = 20.0       # two samples at 100 kHz
COMMON_EDGE_US = 10.0         # one sample: all eight rise in one register write
FRAME_SIGNAL = 7              # high exactly while the frame's load runs
# Default; the registry overrides it per rig (selftest_spread_pct). The spread
# across separate jobs (reflash and power cycle each) is still to be measured
# on hardware (spec §12.4); in-job repeats of the previous firmware spread
# 0.03-0.20 %.
SPREAD_TOL_PCT = 0.5


def _by_signal(rows: list[dict]) -> dict[str, dict]:
    return {str(r.get("signal")): r for r in rows}


def _column(rows: list[dict], col: str) -> list[float]:
    by = _by_signal(rows)
    vals = (as_float(by.get(signal_name(n), {}).get(col)) for n in range(N_SIGNALS))
    return [v for v in vals if v is not None]


def sync_errors_ms(rows: list[dict]) -> tuple[float, float] | None:
    """(start, end) error in ms, positive = cut late; None without edges."""
    rises, falls = _column(rows, "t_first_rise_us"), _column(rows, "t_last_fall_us")
    duration = as_float(_by_signal(rows).get("total", {}).get("t_high_total_us"))
    if not rises or not falls or duration is None:
        return None
    start = SYNC_GAP_MS - min(rises) / 1000.0
    end = (duration - max(falls)) / 1000.0 - SYNC_GAP_MS
    return start, end


def frame_energy_uJ(rows: list[dict]) -> float | None:
    return as_float(_by_signal(rows).get(signal_name(FRAME_SIGNAL), {}).get("e_high_uJ"))


def spread_pct(values: list[float]) -> float:
    med = statistics.median(values)
    return 100.0 * statistics.pstdev(values) / med if med else float("inf")


def check_selftest_job(rows: list[dict], meta: dict) -> list[str]:
    """One selftest job: every signal FRAMES complete pulses of its width, a
    common rise, both cuts within SYNC_TOL_MS, ended by !rig,end, no clamp,
    no stream gap. A swapped or dead wire on any of D0..D7 fails."""
    problems: list[str] = []
    by = _by_signal(rows)
    rises = []
    for n in range(N_SIGNALS):
        name = signal_name(n)
        row = by.get(name)
        if row is None:
            problems.append(f"{name}: no row in channels.csv")
            continue
        if row.get("driven") != "yes":
            problems.append(f"{name}: not driven according to the spec line -- wrong firmware?")
        k = int(as_float(row.get("n_high")) or 0)
        if k != FRAMES:
            problems.append(f"{name}: {k} complete pulses, expected {FRAMES} -- wire swapped or dead?")
        t = as_float(row.get("t_high_us"))
        exp = width_ms(n) * 1000.0
        tol = max(exp * WIDTH_TOL_PCT / 100, WIDTH_TOL_MIN_US)
        if t is not None and abs(t - exp) > tol:
            problems.append(f"{name}: pulse {t:.0f} us, expected {exp:.0f} us (+-{tol:.0f} us) "
                            "-- wire swapped or dead?")
        r = as_float(row.get("t_first_rise_us"))
        if r is not None:
            rises.append(r)
    if len(rises) == N_SIGNALS and max(rises) - min(rises) > COMMON_EDGE_US:
        problems.append("no common rise of all eight signals (first rises "
                        + ", ".join(f"{x:.0f}" for x in rises) + " us)")
    sync = sync_errors_ms(rows)
    if sync is None:
        problems.append("sync errors not measurable: no edges or no total row")
    else:
        for label, err in zip(("start", "end"), sync):
            if abs(err) > SYNC_TOL_MS:
                problems.append(f"sync {label} error {err:+.1f} ms, limit +-{SYNC_TOL_MS} ms "
                                "(positive = cut late)")
    reason = meta.get("end_reason")
    if reason != "end":
        problems.append(f"end_reason = {reason}, expected end -- the firmware's !rig,end was not used")
    problems += clamp_problems(meta)
    if gap := stream_gap_problem(meta):
        problems.append(gap)
    return problems


def check_selftest_runs(per_job_e_uJ: list[float], entry: RigEntry) -> list[str]:
    """Across jobs: median frame energy of signal 7 in the registry band (if
    set) and its spread within the rig's limit. One value: band only."""
    if not per_job_e_uJ:
        return ["no run delivered a signal 7 energy"]
    problems: list[str] = []
    med = statistics.median(per_job_e_uJ)
    if len(per_job_e_uJ) >= 2:
        spread = spread_pct(per_job_e_uJ)
        tol = entry.selftest_spread_pct or SPREAD_TOL_PCT
        if spread > tol:
            problems.append(f"signal 7 e_high spread {spread:.3f} % over {len(per_job_e_uJ)} runs "
                            f"(limit {tol} %)")
    if entry.selftest_e_frame_uJ:
        lo, hi = entry.selftest_e_frame_uJ
        if not lo <= med <= hi:
            problems.append(f"signal 7 e_high {med:.2f} uJ outside band [{lo}, {hi}] uJ "
                            "(selftest_e_frame_uJ)")
    return problems


def _git_sha() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def selftest_manifest(entry: RigEntry) -> dict:
    return {
        "firmware": {"elf": SELFTEST_ELF, "git_sha": _git_sha(),
                     "config_id": SELFTEST_CONFIG_ID},
        "rig": {"dut": entry.dut, "rig_id": entry.rig_id},
        "measurement": {"max_duration_s": SELFTEST_MAX_DURATION_S,
                        "timeout_s": SELFTEST_TIMEOUT_S},
    }


def write_selftest_bundle(dest: pathlib.Path, elf: pathlib.Path,
                          entry: RigEntry) -> pathlib.Path:
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)   # staging/<user> is 0700
    dest.mkdir()
    shutil.copy2(elf, dest / SELFTEST_ELF)
    (dest / "manifest.toml").write_text(tomli_w.dumps(selftest_manifest(entry)))
    return dest
```

Run: `uv run pytest tests/test_selftest.py -q`

Expected: PASS.

If only `test_synthetic_span_passes_with_zero_sync_error` fails, `build_selftest_span()` (Task 6) does not put exactly `SYNC_GAP_MS` of idle before the first rise and after the last fall. Fix the generator in `rig/synth.py`, not the check: the fake must measure what the firmware emits (spec §9).

- [ ] **Step 8: rig-analyze — failing tests**

Create `tests/_results.py`. It is a helper; the leading underscore keeps pytest from collecting it:

```python
"""A finished job's results/ as rig-run leaves it (spec §8), built from the
synthetic selftest span: for the rigctl check / selftest / rig-analyze tests."""
from __future__ import annotations

import functools
import pathlib

import numpy as np

from rig.channels import analyze_trace, write_channels_csv
from rig.results import UartCsv, write_meta
from rig.signals import N_SIGNALS, signal_name
from rig.synth import build_selftest_span
from rig.trace import TraceWriter
from rig.uart import UartLine

ALL = frozenset(range(N_SIGNALS))
EVENTS = (("pre", "!rig,start", "start"), ("measure", "!rig,end", "end"))


@functools.cache
def span() -> tuple[np.ndarray, np.ndarray]:
    return build_selftest_span()


@functools.cache
def _span_rows(driven: frozenset[int]) -> tuple[dict, ...]:
    # The default span is analysed once per driven set: keeps the suite fast.
    return tuple(analyze_trace(*span(), driven))


def write_result(res: pathlib.Path, *, driven: frozenset[int] = ALL, meta: dict | None = None,
                 events=EVENTS, cur: np.ndarray | None = None,
                 bits: np.ndarray | None = None) -> dict:
    """Trace files, channels.csv, uart.csv and meta.toml; `meta` overrides keys."""
    default = cur is None
    if default:
        cur, bits = span()
    cur, bits = np.asarray(cur, dtype=np.float32), np.asarray(bits, dtype=np.uint8)
    res.mkdir(parents=True, exist_ok=True)
    tw = TraceWriter(res)
    tw.append(cur, bits)
    tw.close()
    rows = (list(_span_rows(frozenset(driven))) if default
            else analyze_trace(cur, bits, frozenset(driven)))
    write_channels_csv(res / "channels.csv", rows)
    total = next(r for r in rows if r["signal"] == "total")
    m = {"start_mode": "uart", "end_reason": "end", "job_status": "ok",
         "duration_s": len(cur) * 1e-5, "max_duration_s": 10, "timeout_s": 60,
         "stream_gap_ms": 0.4, "energy_uJ": float(total["e_high_total_uJ"]),
         "i_mean_uA": float(total["i_high_uA"]), "events_total": len(events),
         "signals": {signal_name(n): {"ppk2": f"D{n}", "gpio": f"GP{2 + n}",
                                      "driven": n in driven} for n in range(N_SIGNALS)}}
    m.update(meta or {})
    write_meta(res / "meta.toml", m)
    u = UartCsv(res / "uart.csv")
    for i, (phase, line, event) in enumerate(events):
        u.write(phase, UartLine(line, float(i), 1.79e9 + i), event)
    u.close()
    return m
```

Create `tests/test_analyze.py`:

```python
import tomllib

import pytest

from rig.analyze import main
from rig.channels import analyze_trace, read_channels_csv
from tests._results import ALL, span, write_result


def _job(tmp_path, **kw):
    job = tmp_path / "job"
    write_result(job / "results", **kw)
    (job / "results" / "channels.csv").unlink()      # prove it is recomputed
    return job


def _meta(job) -> dict:
    return tomllib.loads((job / "results" / "meta.toml").read_text())


def test_recomputes_channels_csv_and_meta_energy(tmp_path, capsys):
    job = _job(tmp_path, meta={"energy_uJ": 0.0, "i_mean_uA": 0.0})
    assert main([str(job)]) == 0
    assert "channels.csv" in capsys.readouterr().out
    expected = {r["signal"]: r for r in analyze_trace(*span(), ALL)}
    got = {r["signal"]: r for r in read_channels_csv(job / "results" / "channels.csv")}
    assert set(got) == set(expected)
    for name, row in expected.items():
        if name != "total":
            assert got[name]["n_high"] == row["n_high"] and got[name]["edges"] == row["edges"]
    meta = _meta(job)
    assert meta["energy_uJ"] == pytest.approx(float(expected["total"]["e_high_total_uJ"]))
    assert meta["i_mean_uA"] == pytest.approx(float(expected["total"]["i_high_uA"]))
    assert not (job / "results" / "channels.csv.tmp").exists()


def test_driven_set_comes_from_meta(tmp_path):
    job = _job(tmp_path, driven=frozenset({0, 7}))
    assert main([str(job)]) == 0
    got = {r["signal"]: r for r in read_channels_csv(job / "results" / "channels.csv")}
    assert got["signal 0"]["driven"] == "yes" and got["signal 7"]["driven"] == "yes"
    assert got["signal 3"]["driven"] == "no"


def test_incomplete_result_is_reanalysable(tmp_path):
    job = _job(tmp_path, meta={"end_reason": "incomplete", "job_status": "error"})
    assert main([str(job)]) == 0
    assert (job / "results" / "channels.csv").exists()
    meta = _meta(job)
    assert meta["end_reason"] == "incomplete" and meta["job_status"] == "error"


def test_analysis_error_recovers_to_ok(tmp_path, capsys):
    job = _job(tmp_path, meta={"job_status": "analysis_error"})
    assert main([str(job)]) == 0
    assert _meta(job)["job_status"] == "ok"
    assert "analysis_error -> ok" in capsys.readouterr().out


def test_earlier_version_is_refused(tmp_path, capsys):
    res = tmp_path / "job" / "results"
    res.mkdir(parents=True)
    (res / "meta.toml").write_text('profile = "none"\nsys_clk_khz = 150000\n')
    (res / "trace_0.npz").write_bytes(b"")
    assert main([str(tmp_path / "job")]) == 1
    assert "earlier rig version; not re-analysable" in capsys.readouterr().err
    assert not (res / "channels.csv").exists()


def test_missing_meta_or_trace_is_a_message(tmp_path, capsys):
    assert main([str(tmp_path / "nojob")]) == 1
    assert "rig-analyze:" in capsys.readouterr().err
    job = _job(tmp_path)
    (job / "results" / "trace_bits.npy").unlink()
    assert main([str(job)]) == 1
    assert "trace files missing: trace_bits.npy" in capsys.readouterr().err


def test_profile_option_is_gone(tmp_path):
    with pytest.raises(SystemExit) as e:
        main([str(tmp_path), "--profile", "none"])
    assert e.value.code == 2
```

Run: `uv run pytest tests/test_analyze.py -q`

Expected: FAIL, in one of two ways:
- an `ImportError` from the old module's imports (`rig.capture`, `rig.profiles`, `rig.uart.SpecError`, as Tasks 2/7 left them), or
- assertion failures: the old `rig-analyze` accepts `--profile` (no `SystemExit`), hands the job to a profile that cannot read the `.npy` layout (exit 1 instead of 0), and prints no "earlier rig version" message.

- [ ] **Step 9: rig-analyze — implement**

Replace `rig/analyze.py` completely:

```python
"""rig-analyze: recompute a job's channels.csv from its stored trace (spec §9).
    uv run rig-analyze <job-dir>
Generic: the driven signals come from meta.toml ([signals."signal n"].driven);
energy_uJ and i_mean_uA in meta follow the new total row. Works on incomplete
results (a killed rig-run leaves a readable trace) and is the recovery path for
job_status = "analysis_error". Results of rig versions before 0.5.0 (repeat
traces, no end_reason in meta) are not re-analysable."""
from __future__ import annotations

import argparse
import os
import pathlib
import sys
import tomllib

from .channels import analyze_trace, write_channels_csv
from .check import as_float
from .results import write_meta
from .signals import N_SIGNALS, signal_name
from .trace import TRACE_FILES, open_trace

EARLIER_VERSION = "result from an earlier rig version; not re-analysable (rerun the job)"


def driven_signals(meta: dict) -> frozenset[int]:
    table = meta.get("signals")
    if not isinstance(table, dict):
        raise ValueError("meta.toml has no [signals] table")
    return frozenset(n for n in range(N_SIGNALS)
                     if table.get(signal_name(n), {}).get("driven") is True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rig-analyze", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job_dir", type=pathlib.Path)
    args = ap.parse_args(argv)
    res = args.job_dir / "results"
    try:
        meta = tomllib.loads((res / "meta.toml").read_text())
    except (OSError, ValueError) as e:
        print(f"rig-analyze: {e}", file=sys.stderr)
        return 1
    if "end_reason" not in meta:
        print(f"rig-analyze: {args.job_dir}: {EARLIER_VERSION}", file=sys.stderr)
        return 1
    missing = [name for name in TRACE_FILES if not (res / name).is_file()]
    if missing:
        print(f"rig-analyze: trace files missing: {', '.join(missing)} "
              "(pruned by trace retention?)", file=sys.stderr)
        return 1
    try:
        driven = driven_signals(meta)
        cur, bits, notes = open_trace(res)
        for note in notes:
            print(f"warning: {note}", file=sys.stderr)
        rows = analyze_trace(cur, bits, driven)
        # Temp + replace: an interrupted run must not leave half a channels.csv.
        tmp = res / "channels.csv.tmp"
        write_channels_csv(tmp, rows)
        os.replace(tmp, res / "channels.csv")
        total = next(r for r in rows if r["signal"] == "total")
        for key, col in (("energy_uJ", "e_high_total_uJ"), ("i_mean_uA", "i_high_uA")):
            value = as_float(total.get(col))
            if value is None:
                meta.pop(key, None)
            else:
                meta[key] = value
        if meta.get("job_status") == "analysis_error":
            # The span was measured fine, only the analysis failed: recovered.
            meta["job_status"] = "ok"
            print("job_status: analysis_error -> ok")
        write_meta(res / "meta.toml", meta)
    except (OSError, ValueError, KeyError, StopIteration) as e:
        print(f"rig-analyze: {e}", file=sys.stderr)
        return 1
    print(f"channels.csv: {res / 'channels.csv'} ({len(cur)} samples)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

Run: `uv run pytest tests/test_analyze.py -q`

Expected: PASS (7 tests).

- [ ] **Step 10: rigctl — failing tests**

Replace `tests/test_ctl.py` completely. Tests that don't change are kept verbatim; the selftest and check tests are rewritten for the generic model:

```python
import os
import pathlib
import pwd

import numpy as np
import pytest

from rig import ctl
from rig.channels import read_channels_csv, write_channels_csv
from rig.check import stream_gap_tol_ms
from rig.manifest import load_manifest
from rig.spool import Spool
from tests._results import span, write_result

REG = '''
[rig-f]
dut = "rp2350"
probe_serial = "P"
ppk2_serial = "K"
wiring = 1
backend = "fake"
'''
MANIFEST = '''
[firmware]
elf = "fw.elf"
git_sha = "abc"
config_id = "c"
[rig]
dut = "rp2350"
[measurement]
max_duration_s = 10
timeout_s = 60
'''


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "rigs.toml").write_text(REG)
    cfg = tmp_path / "rigd.toml"
    cfg.write_text(f'spool = "{tmp_path / "spool"}"\nregistry = "{tmp_path / "rigs.toml"}"\n'
                   f'log = "{tmp_path / "rigd.log"}"\n')
    monkeypatch.setenv("RIG_CONFIG", str(cfg))
    monkeypatch.setattr(ctl, "current_user", lambda: "leo")
    spool = Spool(tmp_path / "spool")
    spool.ensure_layout()
    return spool


def bundle(spool: Spool, name="b") -> pathlib.Path:
    b = spool.staging / "leo" / name
    b.mkdir(parents=True)
    (b / "manifest.toml").write_text(MANIFEST)
    (b / "fw.elf").write_bytes(b"\x7fELF")
    return b


def test_submit_and_list(env, capsys):
    b = bundle(env)
    assert ctl.main(["submit", str(b)]) == 0
    jid = capsys.readouterr().out.strip()
    assert jid.split("-")[2] == "leo"
    assert (env.queue / jid / "fw.elf").exists()
    assert ctl.main(["list"]) == 0
    out = capsys.readouterr().out
    assert "queued" in out and jid in out


def test_submit_invalid(env, capsys):
    b = bundle(env)
    (b / "fw.elf").unlink()
    assert ctl.main(["submit", str(b)]) == 2
    assert "fw.elf" in capsys.readouterr().err
    assert b.exists()                       # nothing moved


def test_status_and_cancel_queued(env, capsys):
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    assert ctl.main(["status", jid]) == 0
    assert "queued" in capsys.readouterr().out
    assert ctl.main(["cancel", jid]) == 0
    assert (env.failed / jid / "error.txt").exists()
    assert ctl.main(["status", jid]) == 0
    out = capsys.readouterr().out
    assert "failed" in out and "canceled" in out


def test_cancel_running_writes_request(env, capsys):
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    run_dir = env.claim(jid, "rig-f", wiring=1)
    assert ctl.main(["cancel", jid]) == 0
    assert env.cancel_requested(run_dir) is not None


def test_cancel_foreign_job_needs_force(env, capsys, monkeypatch):
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    monkeypatch.setattr(ctl, "current_user", lambda: "someone")
    assert ctl.main(["cancel", jid]) == 1
    assert "leo" in capsys.readouterr().err
    assert ctl.main(["cancel", "--force", jid]) == 0


def test_status_unknown(env, capsys):
    assert ctl.main(["status", "nope"]) == 1


def _fake_daemon(spool: Spool, ok=True, results=write_result):
    """One spool transition per (monkeypatched) sleep, one job at a time like
    rigd on a single rig: finish the running job, else claim the next."""
    def step(_seconds):
        if running := spool.running_jobs():
            job = running[0]
            if ok:
                results(job.path / "results")
            spool.finish("rig-f", job.job_id, ok, None if ok else "flash failed")
        elif queued := spool.queued():
            spool.claim(queued[0].job_id, "rig-f", wiring=1)
    return step


def _elf(tmp_path) -> str:
    p = tmp_path / "rig_selftest.elf"
    p.write_bytes(b"\x7fELF")
    return str(p)


def test_selftest_passes(env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "3"]) == 0
    out = capsys.readouterr().out
    assert "PASSED" in out and "rig-f" in out
    assert "run 3/3" in out and out.count("sync start ") == 3
    assert "positive = the cut lies later" in out
    assert len(list(env.done.iterdir())) == 3


def test_selftest_default_is_five_runs(env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path)]) == 0
    assert len(list(env.done.iterdir())) == 5


def test_selftest_runs_are_pinned_single_span_jobs(env, tmp_path, capsys):
    """--wait 0: nothing runs; the queue shows what was submitted."""
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "2",
                     "--wait", "0"]) == 1
    assert "gave up after 0s" in capsys.readouterr().err
    queued = env.queued()
    assert len(queued) == 2
    for info in queued:
        m = load_manifest(info.path)
        assert m.rig_id == "rig-f" and m.max_duration_s == 10 and m.timeout_s == 60


def test_selftest_reports_failed_jobs(env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env, ok=False))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "2"]) == 1
    out = capsys.readouterr().out
    assert "FAILED" in out and "job failed: flash failed" in out
    assert "no run delivered a signal 7 energy" in out


def test_selftest_rejects_bad_runs(env, tmp_path, capsys):
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "0"]) == 2
    assert "--runs" in capsys.readouterr().err


def test_selftest_repeats_option_is_gone(env, tmp_path):
    with pytest.raises(SystemExit) as e:
        ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--repeats", "2"])
    assert e.value.code == 2


def test_selftest_single_run_skips_the_spread(env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "1"]) == 0
    assert "spread not checked" in capsys.readouterr().out


def test_selftest_unknown_rig_and_missing_elf(env, tmp_path, capsys):
    assert ctl.main(["selftest", "nope", "--elf", _elf(tmp_path)]) == 2
    assert "nope" in capsys.readouterr().err
    assert ctl.main(["selftest", "rig-f", "--elf", str(tmp_path / "gone.elf")]) == 2
    assert "not found" in capsys.readouterr().err


def test_selftest_unwritable_staging_is_refused(env, tmp_path, capsys):
    env.staging.chmod(0o500)                 # bundle build must not traceback
    try:
        assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path)]) == 2
    finally:
        env.staging.chmod(0o700)
    assert "refused" in capsys.readouterr().err


def test_selftest_aborted_submit_cancels_queued_runs(env, tmp_path, capsys, monkeypatch):
    """All runs or none: a failure on run 2 takes run 1 back out of the queue."""
    real = ctl.write_selftest_bundle
    calls = []

    def flaky(dest, elf, entry):
        calls.append(dest)
        if len(calls) == 2:
            raise OSError("disk full")
        return real(dest, elf, entry)
    monkeypatch.setattr(ctl, "write_selftest_bundle", flaky)
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "3"]) == 2
    assert "disk full" in capsys.readouterr().err
    assert env.queued() == []
    failed = list(env.failed.iterdir())
    assert len(failed) == 1
    assert "selftest submit aborted" in (failed[0] / "error.txt").read_text()


def test_selftest_fails_on_a_swapped_wire(env, tmp_path, capsys, monkeypatch):
    """channels.csv decides: signal 5 and 6 widths swapped -> FAILED naming both."""
    def swapped(res):
        write_result(res)
        rows = read_channels_csv(res / "channels.csv")
        by = {r["signal"]: r for r in rows}
        by["signal 5"]["t_high_us"], by["signal 6"]["t_high_us"] = (
            by["signal 6"]["t_high_us"], by["signal 5"]["t_high_us"])
        write_channels_csv(res / "channels.csv", rows)
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env, results=swapped))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "2"]) == 1
    out = capsys.readouterr().out
    assert "FAILED" in out and "signal 5: pulse" in out and "signal 6: pulse" in out


def test_selftest_fails_on_spread_across_runs(env, tmp_path, capsys, monkeypatch):
    factors = iter([1.0, 1.02, 0.98])
    cur, bits = span()

    def scaled(res):
        write_result(res, cur=cur * np.float32(next(factors)), bits=bits)
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env, results=scaled))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "3"]) == 1
    out = capsys.readouterr().out
    assert "FAILED" in out and "signal 7 e_high spread" in out


def test_current_user_ignores_spoofed_environment(monkeypatch):
    """The name becomes the job dir and part of the elf path rig-run hands to
    openocd's Tcl, so it must come from pwd, never from $USER/$LOGNAME."""
    real = pwd.getpwuid(os.getuid()).pw_name
    monkeypatch.setenv("LOGNAME", "pwn}; puts HACKED; {")
    monkeypatch.setenv("USER", "pwn}; puts HACKED; {")
    monkeypatch.setenv("LNAME", "pwn}; puts HACKED; {")
    assert ctl.current_user() == real


def test_status_labels_notes_on_done_jobs_as_note_not_error(env, capsys):
    """spool.finish writes error.txt for a successful job too when it has
    something to note (job.toml lost mid-run). That is a note, not a failure."""
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    run_dir = env.claim(jid, "rig-f", wiring=1)
    (run_dir / "job.toml").unlink()
    env.finish("rig-f", jid, ok=True)
    assert ctl.main(["status", jid]) == 0
    out = capsys.readouterr().out
    assert out.startswith("done") and "note:" in out and "error:" not in out


def test_status_labels_failed_jobs_as_error(env, capsys):
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    env.claim(jid, "rig-f", wiring=1)
    env.finish("rig-f", jid, ok=False, error="flash failed")
    assert ctl.main(["status", jid]) == 0
    out = capsys.readouterr().out
    assert "error:     flash failed" in out and "note:" not in out


def test_selftest_default_elf_is_per_dut(env, tmp_path, capsys, monkeypatch):
    """No --elf: rig_selftest-<dut>.elf from the build dir. A bare
    rig_selftest.elf is not accepted (two DUT types share the bench); the error
    names what was looked for, a run prints which elf it flashes."""
    build = tmp_path / "build"
    monkeypatch.setattr(ctl, "DEFAULT_SELFTEST_DIR", build)
    assert ctl.main(["selftest", "rig-f"]) == 2
    assert "rig_selftest-rp2350.elf" in capsys.readouterr().err
    build.mkdir()
    (build / "rig_selftest.elf").write_bytes(b"\x7fELF")
    assert ctl.main(["selftest", "rig-f"]) == 2
    capsys.readouterr()
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env))
    (build / "rig_selftest-rp2350.elf").write_bytes(b"\x7fELF2")
    (build / "rig_selftest-rp2350.elf.stamp").write_text("v0.2.9 2026-09-15T12:00:00\n")
    assert ctl.main(["selftest", "rig-f", "--runs", "2"]) == 0
    out = capsys.readouterr().out
    assert "selftest elf " in out and "v0.2.9 2026-09-15T12:00:00" in out
    done = list(env.done.iterdir())
    assert len(done) == 2
    assert all((d / "rig_selftest.elf").read_bytes() == b"\x7fELF2" for d in done)


def test_spool_permission_error_is_a_message_not_a_traceback(env, capsys):
    """A user not (yet) in rigusers gets told what to do, exit 2."""
    env.queue.chmod(0o000)
    try:
        assert ctl.main(["list"]) == 2
    finally:
        env.queue.chmod(0o700)
    assert "rigusers" in capsys.readouterr().err


def _finished_job(env, capsys, name="b", ok=True) -> tuple[str, pathlib.Path]:
    ctl.main(["submit", str(bundle(env, name))])
    jid = capsys.readouterr().out.strip()
    env.claim(jid, "rig-f", wiring=1)
    return jid, env.finish("rig-f", jid, ok=ok, error=None if ok else "x")


def test_check_passes_on_done_job(env, capsys):
    jid, d = _finished_job(env, capsys)
    write_result(d / "results")
    assert ctl.main(["check", jid]) == 0
    out = capsys.readouterr().out
    assert "check PASSED" in out and "note:" not in out


def test_check_reports_problems_and_unknown(env, capsys):
    assert ctl.main(["check", "nope"]) == 2
    jid, _ = _finished_job(env, capsys, ok=False)
    assert ctl.main(["check", jid]) == 1
    assert "job is failed" in capsys.readouterr().out


def test_check_incomplete_failed_job_names_the_readable_length(env, capsys):
    jid, d = _finished_job(env, capsys, ok=False)
    write_result(d / "results", meta={"end_reason": "incomplete", "job_status": "error"})
    assert ctl.main(["check", jid]) == 1
    out = capsys.readouterr().out
    assert "job is failed" in out
    assert f"incomplete (process killed); trace readable up to {len(span()[0])} samples" in out


def test_check_earlier_version_is_not_checkable(env, capsys):
    jid, d = _finished_job(env, capsys)
    (d / "results").mkdir(exist_ok=True)
    (d / "results" / "meta.toml").write_text('profile = "none"\nsteps_per_window = 10\n')
    assert ctl.main(["check", jid]) == 1
    assert "result from an earlier rig version; not checkable" in capsys.readouterr().out


def test_check_lists_problems_of_a_bad_span(env, capsys):
    jid, d = _finished_job(env, capsys)
    write_result(d / "results", meta={"end_reason": "error", "job_status": "error",
                                      "error": "meter stalled", "start_cut_clamped_ms": 3.5,
                                      "stream_gap_ms": 25.0})
    assert ctl.main(["check", jid]) == 1
    out = capsys.readouterr().out
    assert f"check FAILED for {jid}:" in out
    for msg in ("end_reason = error: meter stalled", "job_status = error",
                "start cut clamped by 3.5 ms", "stream gap +25.0 ms"):
        assert msg in out


def test_check_stream_gap_tolerance_grows_with_the_span(env, capsys):
    assert stream_gap_tol_ms(2.0) == 20.0 and stream_gap_tol_ms(3600.0) == pytest.approx(360.0)
    jid, d = _finished_job(env, capsys)
    write_result(d / "results", meta={"stream_gap_ms": -25.0})
    assert ctl.main(["check", jid]) == 1
    assert "stream gap -25.0 ms" in capsys.readouterr().out


def test_check_missing_files_and_old_channels_schema(env, capsys):
    jid, d = _finished_job(env, capsys)
    res = d / "results"
    write_result(res)
    (res / "uart.csv").unlink()
    rows = read_channels_csv(res / "channels.csv")
    for r in rows:
        r["schema"] = 1
    write_channels_csv(res / "channels.csv", rows)
    assert ctl.main(["check", jid]) == 1
    out = capsys.readouterr().out
    assert "results/uart.csv missing" in out and "channels.csv schema 1, expected 2" in out


def test_check_notes_do_not_fail(env, capsys):
    """A driven signal without edges, an ignored duplicate start and a reboot
    are worth a look, not a failed check (spec §8.1, §9)."""
    jid, d = _finished_job(env, capsys)
    cur, bits = span()
    write_result(d / "results", cur=cur, bits=bits & np.uint8(0xFF ^ (1 << 3)),
                 events=(("pre", "!rig,start", "start"),
                         ("measure", "!rig,start", "ignored:duplicate start"),
                         ("measure", "boot,rig_selftest,chip=rp2350", "reboot"),
                         ("measure", "!rig,end", "end")))
    assert ctl.main(["check", jid]) == 0
    out = capsys.readouterr().out
    assert "check PASSED" in out
    assert "note: signal 3: driven but no edges" in out
    assert "note: uart: ignored:duplicate start x1" in out and "note: uart: reboot x1" in out


def test_check_on_corrupt_results_is_a_message_not_a_traceback(env, capsys):
    """Same norm as the spool permission error: a broken results file must not
    escape as a traceback."""
    jid, d = _finished_job(env, capsys)
    write_result(d / "results")
    (d / "results" / "meta.toml").write_text("end_reason = \n")
    assert ctl.main(["check", jid]) == 1
    assert "cannot read results" in capsys.readouterr().err
```

Run: `uv run pytest tests/test_ctl.py -q`

Expected: FAIL with a collection error from the old `rig/ctl.py`. Its `from .profiles…` / `from .selftest import check_selftest` imports raise `ImportError: cannot import name 'check_selftest' from 'rig.selftest'`.

- [ ] **Step 11: rigctl — implement**

Replace `rig/ctl.py` completely:

```python
"""rigctl: the submitter's view of the queue. Reads the filesystem only."""
from __future__ import annotations

import argparse
import contextlib
import csv
import datetime as dt
import os
import pathlib
import pwd
import sys
import time
import tomllib

from . import version
from .channels import read_channels_csv
from .check import NotCheckable, check_results, incomplete_message
from .config import ConfigError, load_config
from .manifest import ManifestError, validate_bundle
from .registry import RegistryError, load_registry
from .selftest import (check_selftest_job, check_selftest_runs, frame_energy_uJ, spread_pct,
                       sync_errors_ms, write_selftest_bundle)
from .spool import ERROR_FILE, Spool, SpoolError

#: rigctl selftest without --elf looks here for rig_selftest-<dut>.elf (one
#: job checks all eight signals). deploy/install.sh builds and copies
#: it per DUT (firmware/build*/ is not in git). No dut-agnostic fallback: two
#: DUT types share the bench.
DEFAULT_SELFTEST_DIR = pathlib.Path(__file__).resolve().parent.parent / "firmware" / "build"
SELFTEST_POLL_S = 2.0         # spool poll while rigctl selftest waits for its runs


def default_selftest_elf(dut: str, build_dir: pathlib.Path | None = None
                         ) -> tuple[pathlib.Path | None, list[pathlib.Path]]:
    build_dir = build_dir or DEFAULT_SELFTEST_DIR
    candidates = [build_dir / f"rig_selftest-{dut}.elf"]
    return next((c for c in candidates if c.is_file()), None), candidates


def current_user() -> str:
    """pwd, not getpass: getpass.getuser() trusts $LOGNAME/$USER, and this name
    becomes the job id, the job directory and thus part of the elf path that
    rig-run interpolates into openocd's Tcl."""
    return pwd.getpwuid(os.getuid()).pw_name


def _fmt(info) -> str:
    return (f"{info.state:<8} {info.job_id:<32} {info.rig_id or '-':<8} "
            f"{info.job.get('submitter', '?')}")


def _error_line(job_dir: pathlib.Path) -> str:
    err = job_dir / ERROR_FILE
    if not err.exists():
        return ""
    lines = err.read_text().strip().splitlines()
    return lines[0] if lines else ""


def cmd_submit(args, cfg, spool) -> int:
    bundle = pathlib.Path(args.bundle).resolve()
    try:
        validate_bundle(bundle, load_registry(cfg.registry))
        job_id = spool.submit(bundle, current_user())
    except (ManifestError, RegistryError, SpoolError, OSError) as e:
        print(f"submit refused: {e}", file=sys.stderr)
        return 2
    print(job_id)
    return 0


def cmd_list(args, cfg, spool) -> int:
    for info in spool.queued() + spool.running_jobs() + spool.finished(args.limit):
        print(_fmt(info))
    return 0


def cmd_status(args, cfg, spool) -> int:
    info = spool.find(args.job_id)
    if info is None:
        print(f"unknown job {args.job_id}", file=sys.stderr)
        return 1
    print(_fmt(info))
    print(f"path:      {info.path}")
    for key in ("submitted", "started", "finished"):
        if key in info.job:
            print(f"{key + ':':<10} {info.job[key]}")
    err = info.path / ERROR_FILE
    if err.exists():
        # spool.finish writes error.txt for a successful job too when it has
        # something to note (job.toml lost mid-run): a note, not a failure.
        label = "error:" if info.state == "failed" else "note: "
        print(f"{label}     " + err.read_text().strip().splitlines()[0])
    return 0


def cmd_cancel(args, cfg, spool) -> int:
    info = spool.find(args.job_id)
    if info is None:
        print(f"unknown job {args.job_id}", file=sys.stderr)
        return 1
    owner = info.job.get("submitter")
    me = current_user()
    if owner != me and not args.force:
        print(f"{args.job_id} belongs to {owner}, not {me}; use --force", file=sys.stderr)
        return 1
    note = f"canceled by {me}"
    try:
        if info.state == "queued":
            spool.cancel_queued(args.job_id, note)
        elif info.state == "running":
            spool.request_cancel(args.job_id, note)
        else:
            print(f"{args.job_id} already {info.state}", file=sys.stderr)
            return 1
    except SpoolError as e:
        print(str(e), file=sys.stderr)
        return 1
    print(f"{args.job_id}: {'canceled' if info.state == 'queued' else 'cancel requested'}")
    return 0


def _pending(infos: dict) -> list[str]:
    return [j for j, i in infos.items() if i is not None and i.state in ("queued", "running")]


def cmd_selftest(args, cfg, spool) -> int:
    if args.runs < 1:
        print(f"--runs must be >= 1, not {args.runs}", file=sys.stderr)
        return 2
    try:
        reg = load_registry(cfg.registry)
        entry = reg.get(args.rig_id)
    except RegistryError as e:
        print(str(e), file=sys.stderr)
        return 2
    elf = args.elf
    if elf is None:
        elf, tried = default_selftest_elf(entry.dut, DEFAULT_SELFTEST_DIR)
        if elf is None:
            print("selftest elf not found, tried: " + ", ".join(map(str, tried))
                  + " (rerun deploy/install.sh, or pass --elf)", file=sys.stderr)
            return 2
    elif not elf.is_file():
        print(f"selftest elf not found: {elf}", file=sys.stderr)
        return 2
    stamp = elf.with_name(elf.name + ".stamp")     # which firmware a FAIL refers to
    print(f"selftest elf {elf}" + (f" ({stamp.read_text().strip()})" if stamp.is_file() else ""))
    user = current_user()
    now = dt.datetime.now()
    job_ids: list[str] = []
    for i in range(1, args.runs + 1):
        # One single-span job per run; the suffix keeps the names apart within a second.
        dest = spool.staging / user / f"selftest-{now:%Y%m%d-%H%M%S}-{i}"
        try:
            write_selftest_bundle(dest, elf, entry)
            validate_bundle(dest, reg)
            job_ids.append(spool.submit(dest, user))
        except (ManifestError, RegistryError, SpoolError, OSError) as e:
            print(f"selftest submit refused: {e}", file=sys.stderr)
            # All runs or none: a partial series has no spread to judge.
            for jid in job_ids:
                with contextlib.suppress(SpoolError, OSError):
                    spool.cancel_queued(jid, "selftest submit aborted")
            return 2
    for i, jid in enumerate(job_ids, 1):
        print(f"selftest run {i}/{args.runs}: job {jid}")
    print(f"selftest: {args.runs} run(s) pinned to {entry.rig_id}, waiting up to {args.wait}s ...")
    t_end = time.monotonic() + args.wait
    infos = {jid: spool.find(jid) for jid in job_ids}
    while _pending(infos) and time.monotonic() < t_end:
        time.sleep(SELFTEST_POLL_S)
        infos = {jid: spool.find(jid) for jid in job_ids}
    if left := _pending(infos):
        print(f"selftest gave up after {args.wait}s: "
              + ", ".join(f"{j} is {infos[j].state}" for j in left), file=sys.stderr)
        return 1
    print("sync errors: positive = the cut lies later than the firmware's request")
    problems: list[str] = []
    energies: list[float] = []
    for i, jid in enumerate(job_ids, 1):
        info = infos[jid]
        tag = f"run {i} ({jid})"
        if info is None or info.state != "done":
            state = info.state if info else "missing"
            detail = _error_line(info.path) if info else ""
            problems.append(f"{tag}: job {state}" + (f": {detail}" if detail else ""))
            continue
        res = info.path / "results"
        try:
            rows = read_channels_csv(res / "channels.csv")
            meta = tomllib.loads((res / "meta.toml").read_text())
            job_problems = check_selftest_job(rows, meta)
        except (OSError, csv.Error, ValueError, TypeError, KeyError) as e:
            problems.append(f"{tag}: cannot read results: {e}")
            continue
        problems += [f"{tag}: {p}" for p in job_problems]
        sync, e_frame = sync_errors_ms(rows), frame_energy_uJ(rows)
        print(f"{tag}: "
              + (f"sync start {sync[0]:+.1f} ms, end {sync[1]:+.1f} ms" if sync
                 else "sync not measurable")
              + (f", signal 7 e_high {e_frame:.2f} uJ" if e_frame is not None else ""))
        if e_frame is not None:
            energies.append(e_frame)
    if len(energies) >= 2:
        print(f"signal 7 e_high over {len(energies)} runs: spread {spread_pct(energies):.3f} %")
    elif len(energies) == 1:
        print("note: spread not checked, it needs two runs")
    problems += check_selftest_runs(energies, entry)
    if problems:
        print(f"selftest FAILED on {entry.rig_id} (wiring {entry.wiring}):")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"selftest PASSED on {entry.rig_id} (wiring {entry.wiring}): {args.runs} run(s)")
    return 0


def cmd_check(args, cfg, spool) -> int:
    info = spool.find(args.job_id)
    if info is None:
        print(f"unknown job {args.job_id}", file=sys.stderr)
        return 2
    res = info.path / "results"
    if info.state != "done":
        print(f"check: job is {info.state}: {_error_line(info.path)}")
        if info.state == "failed":
            # A killed rig-run leaves a provisional meta; say how much trace survived.
            with contextlib.suppress(OSError, ValueError):
                if tomllib.loads((res / "meta.toml").read_text()).get("end_reason") == "incomplete":
                    print(f"check: {incomplete_message(res)}")
        return 1
    try:
        problems, notes = check_results(res)
    except NotCheckable as e:
        print(f"check: {args.job_id}: {e}")
        return 1
    except (OSError, csv.Error, ValueError, TypeError, KeyError) as e:
        # A corrupt results file is a message, not a traceback.
        print(f"check: cannot read results of {args.job_id}: {e}", file=sys.stderr)
        return 1
    if problems:
        print(f"check FAILED for {args.job_id}:")
        for p in problems:
            print(f"  - {p}")
    else:
        print(f"check PASSED: {info.path}")
    for n in notes:
        print(f"  note: {n}")
    return 1 if problems else 0


def cmd_version(args, cfg, spool) -> int:
    for line in version.describe(args.install_dir, args.state):
        print(line)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="rigctl")
    ap.add_argument("--config", type=pathlib.Path, default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("submit"); p.add_argument("bundle"); p.set_defaults(fn=cmd_submit)
    p = sub.add_parser("list"); p.add_argument("--limit", type=int, default=20); p.set_defaults(fn=cmd_list)
    p = sub.add_parser("status"); p.add_argument("job_id"); p.set_defaults(fn=cmd_status)
    p = sub.add_parser("cancel"); p.add_argument("job_id"); p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_cancel)
    p = sub.add_parser("selftest", help="N single-span selftest jobs pinned to a rig, checked "
                                        "each and across runs")
    p.add_argument("rig_id")
    p.add_argument("--elf", type=pathlib.Path, default=None,
                   help=f"default: rig_selftest-<dut>.elf in {DEFAULT_SELFTEST_DIR}")
    p.add_argument("--runs", type=int, default=5, help="jobs to submit (default 5)")
    p.add_argument("--wait", type=int, default=900, help="seconds to wait for all runs")
    p.set_defaults(fn=cmd_selftest)
    p = sub.add_parser("check", help="generic verdict on a finished job's results")
    p.add_argument("job_id"); p.set_defaults(fn=cmd_check)
    p = sub.add_parser("version", help="installed version, selftest elfs, newest tag on GitHub")
    p.add_argument("--install-dir", type=pathlib.Path, default=version.DEFAULT_INSTALL_DIR)
    p.add_argument("--state", type=pathlib.Path, default=version.DEFAULT_STATE,
                   help="state file written by rig-version-check")
    p.set_defaults(fn=cmd_version)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(str(e), file=sys.stderr)
        return 2
    try:
        return args.fn(args, cfg, Spool(cfg.spool))
    except PermissionError as e:
        # Spool dirs are 2770 root:rigusers (spec §7). Not being in the group
        # yet (or a login older than the usermod) is the everyday cause.
        print(f"no access to the spool: {e}\n"
              "you need to be in group rigusers (ask the admin), and the group only "
              "applies to sessions started after that: log out and back in.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
```

Run: `uv run pytest tests/test_ctl.py tests/test_selftest.py tests/test_analyze.py tests/test_registry.py -q`

Expected: PASS.

- [ ] **Step 12: Delete the profile layer and the repeat-model tests**

Run, one at a time:
```bash
ls rig/profiles rig/capture.py tests/test_train_records.py tests/test_analysis.py tests/test_check.py tests/test_profiles.py tests/test_capture.py
git rm -r -q rig/profiles rig/capture.py tests/test_train_records.py tests/test_analysis.py tests/test_check.py tests/test_profiles.py tests/test_capture.py
rm -rf rig/profiles
```
- `ls` must list all seven paths. If one is already gone, drop it from the `git rm` line.
- The `rm -rf` removes the untracked `__pycache__` that `git rm` leaves behind. Without it, `import rig.profiles` would still succeed as a namespace package.

Then re-run the grep of Step 1:
```bash
git grep -n -E "rig\.profiles|from \.profiles|rig\.capture|from \.capture|train_steps|read_energy_csv|check_channels|check_selftest\(|selftest_e_step_uJ|selftest_timeout_s|rig\.analyze|analyze_main" -- rig tests drift.py pyproject.toml
```
Only these hits are expected:
- `rig/registry.py` (the rejection message) and `tests/test_registry.py` (the rejection test).
- `pyproject.toml` and `tests/test_analyze.py` for `rig.analyze`.
- `tests/test_e2e_fake.py` (Task 11) and `drift.py` (Task 13).
- `tests/test_rig_marker_host.py`, but only if Task 10 has not landed.

If `tests/test_run.py` shows up for `rig.analyze`, it must already use the new interface (Step 1). Task 7's version does not reference it.

Any other hit under `rig/` or `tests/` is a missed importer. If it is in one of this task's files, fix it here; otherwise stop and report.

Run: `uv run python -c "import rig.ctl, rig.analyze, rig.selftest, rig.check, rig.run, rig.daemon"`

Expected: no output, exit 0.

Run: `uv run pytest -q`

Expected: all tests pass, with these exceptions:
- the known failure `tests/test_version.py::test_describe_uses_git_describe_when_present`;
- collection errors in `tests/test_e2e_fake.py` (rewritten by Task 11), and in `tests/test_rig_marker_host.py` if Task 10 has not landed. Both still import `rig.profiles`.

Any other failure is a bug in this task.

- [ ] **Step 13: Commit**

```bash
git add rig/check.py rig/analyze.py rig/ctl.py rig/selftest.py rig/registry.py deploy/rigs.toml.example tests/_results.py tests/test_analyze.py tests/test_selftest.py tests/test_ctl.py tests/test_registry.py
git commit -m "Remove analysis profiles; generic rigctl check / rig-analyze; selftest over N single-span runs

- rig/profiles/ and rig/capture.py removed with their tests (spec §11.1)
- rigctl check: generic verdict (files, end_reason, job_status, clamps,
  stream gap, channels.csv schema 2) with notes; earlier-version and
  incomplete results get a clear message (spec §9)
- rig-analyze recomputes channels.csv from the stored trace, driven signals
  from meta; no --profile
- rigctl selftest --runs N (default 5): per-job pulse/width/common-rise/sync
  checks (positive sync error = cut late), signal 7 frame-energy spread and
  band across runs; --repeats removed
- registry: selftest_e_frame_uJ; selftest_e_step_uJ rejected (recalibrate);
  example bands removed until measured

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```
The `git rm` from Step 12 is already staged and goes into this commit. If Step 1 required an edit to `tests/test_run.py`, add it to the `git add` line. `uv.lock` stays unstaged.

**Notes for reviewer:**
- **Sync sign convention.** Positive means the cut is late, at both ends. So `sync_start_error_ms = 50 − t_first_rise_ms` (not `t_first_rise_ms − 50`) and `sync_end_error_ms = (duration_ms − t_last_fall_ms) − 50`.
  - Task 13 must document the same convention in INTERFACE.md.
  - Task 10's firmware must start its 50 ms timer when `rig_measure_start()` / `rig_measure_end()` is called, with no `uart_tx_wait_blocking` before the gap. If it waits for the transmission to finish, the start error picks up a ~+1.2 ms bias and the end error a ~−1.0 ms bias. That is well inside ±20 ms but visible in the §12.1 numbers.
- **Tx time** is assumed to be subtracted exactly once, in rig-run's cut (Task 7, `sample_at(t, tx_time_s(line))`). If Task 7 does not subtract it, fix it there, not in the selftest.
- **Dependencies on Tasks 5 and 6.** `test_synthetic_span_passes_with_zero_sync_error` and every ctl/analyze test assume:
  - `build_selftest_span()` (Task 6) puts exactly `SYNC_GAP_MS` of idle before the first rise and after the last fall, with all eight signals rising together;
  - `analyze_trace` (Task 5) produces `t_last_fall_us`, and the `total` row's `t_high_total_us` equals the span duration.
- **Meta key for the first error message** is assumed to be `error`; spec §5.3 doesn't name it. Only `rigctl check` shows it, so a different name just drops that detail.
- **`rigctl check` is stricter than the spec's literal list** in two ways. It fails on `ended_by_wall_clock = true` (the stream lost samples). It also compares `stream_gap_ms` by absolute value, where the spec says `>`, because a large negative offset change is just as implausible.
- **`rig-analyze`** flips `job_status = "analysis_error"` to `"ok"` after a successful recompute, which makes it the recovery path. It requires the `[signals]` table in meta, which rig-run's provisional meta writes (Task 7).
- **`rigctl selftest` edge cases:**
  - `--runs 1` is allowed: the band is checked and the spread is skipped with a note. `--runs 0` exits 2.
  - A submit failure on any run cancels the runs already queued.
  - On `--wait` timeout, queued and running runs stay in the queue (as before) and nothing is checked.
- **Deployment risk:** the live `/srv/rig/registry/rigs.toml` on the workstation still has `selftest_e_step_uJ` lines. After the upgrade, `load_registry` rejects it, and rigd/rigctl stop until the admin deletes those lines. Task 12 (installer migration) or Task 13 (INSTALL.md upgrade notes) should cover this; this task does not edit live files.
- **`tests/test_run.py` (critic issue applied).** Task 7's version has no `rig-analyze` call, so Steps 1 and 12 no longer expect a hit there; they only say what to do if one turns up. Why keep that check at all: at `c213f3c` the file does import `from rig.analyze import main as analyze_main` (lines 8, 266, 291, 295, including a `--profile` call). If Task 7 kept any of those tests, the stale call would otherwise only show up in the full-suite run.
- Deleting `rig/profiles` leaves three files importing it until their tasks land: `drift.py` (Task 13), `tests/test_e2e_fake.py` (Task 11) and possibly `tests/test_rig_marker_host.py` (Task 10). Step 12 lists them as expected failures.
- The old per-rig `selftest_spread_pct` values (0.2 / 0.5) were removed from the example along with the bands. They were measured on in-job repeats of the previous firmware. The 0.5 % default applies until §12.4 is done.

---

### Task 10: Firmware: generic rig_marker API, control words and the new selftest firmware

Spec: §4.1 (records, leading CRLF), §4.2 (firmware API), §6 (the timing the sync measurement relies on), §9 (selftest firmware), §12 (the pico build is a hardware check).

**Files:**
- Modify (full rewrite): `firmware/rig_marker/rig_marker.h`
- Modify (full rewrite): `firmware/rig_marker/rig_marker.c`
- Modify (full rewrite): `firmware/rig_marker/rig_hw.h`
- Modify (full rewrite): `firmware/rig_marker/rig_hw_host.c`
- Modify (full rewrite): `firmware/rig_marker/rig_hw_pico.c`
- Modify (first comment line only): `firmware/rig_marker/CMakeLists.txt`
- Modify (full rewrite): `firmware/rig_selftest.c`
- Unchanged, checked: `firmware/CMakeLists.txt`. The `RIG_WORK_INT` cache variable and `target_compile_definitions` stay as they are. The file contains no old names (`git grep -ni 'odt\|ondevicetraining\|INTERFACE-419\|train' firmware/CMakeLists.txt` finds nothing), and its comments are German like the rest of the file.
- Test (full rewrite): `tests/test_rig_marker_host.py`

**Interfaces:**
- Produces (C, spec §4.2, verbatim):
  ```c
  typedef struct {
      const char *name, *config_id, *extra_boot, *extra_spec;
      uint32_t    sys_clk_khz;
      uint8_t     pin_d0;          /* signal n = GPIO pin_d0 + n = PPK2 Dn; 2..22 */
      uint8_t     signals;         /* bit n: firmware drives signal n; default 0xFF */
  } rig_config_t;
  #define RIG_CONFIG_DEFAULTS { ..., .pin_d0 = 2, .signals = 0xFF }
  void rig_init(const rig_config_t *cfg);
  void rig_signal_set(uint8_t n, int level);
  void rig_signal_put(uint8_t mask, uint8_t value);
  void rig_measure_start(void);   /* "\r\n!rig,start\r\n", once */
  void rig_measure_end(void);     /* "\r\n!rig,end\r\n", once, only after start */
  const char *rig_chip_name(void);
  ```
  Records: `boot,…`, `spec,config=<id>,signals=<n>|…|none[,<extra>]`, `err,signals,<pin_d0|long>`, `!rig,start`, `!rig,end`. Each record goes out as `\r\n<record>\r\n` in one UART write, at most 255 bytes including both CRLFs. Records that are too long are cut differently depending on their type:
  - The spec line is never cut inside `config=…,signals=…`. `extra_spec` follows only as complete fields that fit after that part, or not at all.
  - Every other record is cut back to its last `,`.
- Produces (hardware seam `rig_hw.h`): `rig_hw_signal_init(uint8_t pin_d0, uint8_t mask)` and `rig_hw_signal_put(uint8_t mask, uint8_t value)` replace `rig_hw_chan_init` and `rig_hw_chan_put`. `rig_hw_now_us` and `rig_hw_cycles` are removed because nothing uses them any more.
- Produces (host trace, env `RIG_HOST_TRACE`): `sig_init,<pin_d0 decimal>,<mask hex>` and `sig,<mask>,<value&mask>,<level>` (hex, each line ending `\r\n`).
- Consumes (Task 2, `rig/uart.py`):
  - `parse_banner(lines: list[str]) -> FirmwareSpec`, with `FirmwareSpec.signals: frozenset[int]`, `.config`, `.fields`, `.name`, `.chip`, `.sys_clk_khz`, `.dwt_cyccnt`. `signals=none` gives `frozenset()`.
  - When an `err` record sits in the spec slot, `parse_banner` raises Task 2's `SpecError` with the message `firmware reports an invalid config: <err line>`. Task 2's own `test_err_record_instead_of_spec` matches `invalid config.*pin_d0`, and this task uses the same pattern.
  - `control_event(line: str) -> str | None`.

- [ ] **Step 1: Write the failing tests (full rewrite of `tests/test_rig_marker_host.py`)**

The old file imports `rig.profiles.train_steps`, which Task 9 deletes. It also tests `rig_window_*`, `rig_phase_*`, `rig_chan_*`, `chan=` and the `win` records. This task removes all of them. Replace the whole file with:

```python
"""Compiles rig_marker with the host backend and checks the exact UART bytes;
runs the selftest firmware against a fake pico clock and checks its timing.
Needs a C compiler; skipped where none is on PATH. The pico build itself is a
hardware check (spec §12)."""
import os
import pathlib
import shutil
import subprocess

import pytest

from rig.uart import control_event, parse_banner

ROOT = pathlib.Path(__file__).resolve().parent.parent
LIB = ROOT / "firmware" / "rig_marker"
SELFTEST = ROOT / "firmware" / "rig_selftest.c"
CFLAGS = ["-std=c11", "-Wall", "-Wextra", "-Werror"]
PLAIN = {k: v for k, v in os.environ.items() if k != "RIG_HOST_TRACE"}
TRACE = {**PLAIN, "RIG_HOST_TRACE": "1"}

ALL = "0|1|2|3|4|5|6|7"
BOOT = "\r\nboot,host_test,chip=host,sys_clk_khz=0,dwt_cyccnt=no\r\n"
START = "\r\n!rig,start\r\n"
END = "\r\n!rig,end\r\n"


def compiler() -> str:
    cc = shutil.which("cc") or shutil.which("gcc")
    if not cc:
        pytest.skip("no C compiler")
    return cc


def build_and_run(d, name, program, env=PLAIN):
    """Compile one program against the library and return its raw stdout."""
    src = d / f"{name}.c"
    src.write_text(program)
    subprocess.run([compiler(), *CFLAGS, f"-I{LIB}", str(src), str(LIB / "rig_marker.c"),
                    str(LIB / "rig_hw_host.c"), "-o", str(d / name)], check=True)
    # bytes, not text=True: universal newlines would turn \r\n into \n
    return subprocess.run([str(d / name)], capture_output=True, check=True, env=env,
                          timeout=10).stdout.decode()


def program(setup: str = "", body: str = "") -> str:
    return f'''
#include "rig_marker.h"
int main(void) {{
    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "host_test"; cfg.config_id = "cfg_x";
    {setup}
    rig_init(&cfg);
    {body}
    return 0;
}}
'''


MAIN = program(
    setup='cfg.extra_spec = "k=1,idle_ms=2";',
    body='''
    rig_measure_end();              /* before start: nothing */
    rig_measure_start();
    rig_measure_start();            /* duplicate: nothing */
    rig_signal_put(0x81, 0xFF);     /* signals 0 and 7 in one write */
    rig_signal_set(0, 0);
    rig_signal_set(9, 1);           /* no signal 9: ignored */
    rig_measure_end();
    rig_measure_end();              /* duplicate: nothing */
    rig_measure_start();            /* after end: nothing */
''')
MAIN_SPEC = f"\r\nspec,config=cfg_x,signals={ALL},k=1,idle_ms=2\r\n"


@pytest.fixture(scope="module")
def main_output(tmp_path_factory):
    return build_and_run(tmp_path_factory.mktemp("rig_main"), "main", MAIN)


@pytest.fixture(scope="module")
def main_traced(tmp_path_factory):
    return build_and_run(tmp_path_factory.mktemp("rig_main_trace"), "main", MAIN, env=TRACE)


def test_exact_bytes_with_leading_crlf_and_idempotent_control_words(main_output):
    assert main_output == BOOT + MAIN_SPEC + START + END


def test_signal_writes_are_single_masked_writes(main_traced):
    assert main_traced == ("sig_init,2,ff\r\n" + BOOT + MAIN_SPEC + START
                           + "sig,81,81,81\r\n"      # 0 and 7 up together
                           + "sig,01,00,80\r\n"      # 0 down, 7 stays
                           + END)


def test_host_parser_accepts_the_banner(main_output):
    spec = parse_banner(main_output.splitlines())
    assert (spec.name, spec.chip, spec.sys_clk_khz, spec.dwt_cyccnt) == ("host_test", "host", 0, False)
    assert spec.config == "cfg_x" and spec.signals == frozenset(range(8))
    assert spec.fields["k"] == "1" and spec.fields["idle_ms"] == "2"


def test_control_words_are_detected_as_events(main_output):
    events = [control_event(line) for line in main_output.splitlines()]
    assert [e for e in events if e] == ["start", "end"]


def test_extra_boot_and_empty_extra_spec(tmp_path):
    """The other branch of both optional fields: boot gets a suffix, an empty
    extra_spec adds no trailing comma."""
    out = build_and_run(tmp_path, "extras", program(
        setup='cfg.config_id = "cfg_b"; cfg.extra_boot = "git=deadbeef"; cfg.extra_spec = "";'))
    assert out == ("\r\nboot,host_test,chip=host,sys_clk_khz=0,dwt_cyccnt=no,git=deadbeef\r\n"
                   f"\r\nspec,config=cfg_b,signals={ALL}\r\n")
    assert parse_banner(out.splitlines()).config == "cfg_b"


def test_only_driven_signals_are_configured_and_written(tmp_path):
    out = build_and_run(tmp_path, "mask", program(
        setup="cfg.signals = 0x05; cfg.pin_d0 = 22;",      # 22: highest valid pin_d0
        body='''
    rig_signal_put(0xFF, 0xFF);     /* only 0 and 2 */
    rig_signal_set(1, 1);           /* not driven: no write */
    rig_signal_set(2, 0);
    rig_signal_put(0x0A, 0x0A);     /* nothing driven in the mask: no write */
'''), env=TRACE)
    assert out == ("sig_init,22,05\r\n" + BOOT + "\r\nspec,config=cfg_x,signals=0|2\r\n"
                   + "sig,05,05,05\r\n" + "sig,04,00,01\r\n")
    assert parse_banner(out.splitlines()).signals == frozenset({0, 2})


def test_no_driven_signals_is_a_pure_power_capture(tmp_path):
    out = build_and_run(tmp_path, "none", program(
        setup="cfg.signals = 0;", body="rig_signal_put(0xFF, 0xFF); rig_measure_start();"),
        env=TRACE)
    assert out == BOOT + "\r\nspec,config=cfg_x,signals=none\r\n" + START
    assert parse_banner(out.splitlines()).signals == frozenset()


BAD_CONFIGS = {
    "pin_d0_high": ("cfg.pin_d0 = 23;", "pin_d0"),             # signal 7 past GP29
    "pin_d0_uart": ("cfg.pin_d0 = 1;", "pin_d0"),              # GP1 is the UART
    "long": ('cfg.config_id = "' + "c" * 216 + '";', "long"),  # one past the limit
}


@pytest.mark.parametrize("bad", sorted(BAD_CONFIGS))
def test_bad_config_emits_err_instead_of_spec_and_drives_no_pin(tmp_path, bad):
    setup, reason = BAD_CONFIGS[bad]
    out = build_and_run(tmp_path, bad, program(
        setup=setup,
        body="rig_signal_put(0xFF, 0xFF); rig_signal_set(3, 1); "
             "rig_measure_start(); rig_measure_end();"), env=TRACE)
    # no sig_init, no sig writes; start/end still go out so the host fails at once
    assert out == BOOT + f"\r\nerr,signals,{reason}\r\n" + START + END
    # Task 2's SpecError: "firmware reports an invalid config: err,signals,<reason>"
    with pytest.raises(Exception, match=f"invalid config.*{reason}"):
        parse_banner(out.splitlines())


def test_longest_config_id_still_fits(tmp_path):
    """215 bytes of config_id: the fixed spec line is exactly the 255-byte record."""
    out = build_and_run(tmp_path, "edge", program(setup='cfg.config_id = "' + "c" * 215 + '";'))
    spec = f"\r\nspec,config={'c' * 215},signals={ALL}\r\n"
    assert out == BOOT + spec and len(spec) == 255


def test_overlong_extra_spec_is_cut_at_a_field_boundary(tmp_path):
    """Far past the record buffer: the spec line keeps config and signals=,
    ends after a COMPLETE extra field, keeps its CRLF, and the next record
    stands on its own line."""
    extra = ",".join(f"p{i:02d}=123456" for i in range(30))
    out = build_and_run(tmp_path, "overlong", program(
        setup=f'cfg.extra_spec = "{extra}";', body="rig_measure_start();"))
    spec = (f"\r\nspec,config=cfg_x,signals={ALL},"
            + ",".join(f"p{i:02d}=123456" for i in range(19)) + "\r\n")
    assert out == BOOT + spec + START
    assert len(spec) <= 255
    banner = parse_banner(out.splitlines())
    assert banner.signals == frozenset(range(8)) and banner.fields["p18"] == "123456"
    assert "p19" not in banner.fields


@pytest.mark.parametrize("config_len,extra", [
    (215, "k=1"),               # fixed part is the whole record: no room at all
    (210, "long_field=1"),      # 5 bytes of room, but the first field needs 13
])
def test_extra_spec_that_does_not_fit_is_dropped_never_cuts_signals(tmp_path, config_len, extra):
    """The generic cut-back-to-',' would land on the ',' before signals= and
    send a spec line without its signal list. The fixed part is never cut;
    an extra field that does not fit whole behind it is dropped."""
    cid = "c" * config_len
    out = build_and_run(tmp_path, f"nofit{config_len}", program(
        setup=f'cfg.config_id = "{cid}"; cfg.extra_spec = "{extra}";',
        body="rig_measure_start();"))
    spec = f"\r\nspec,config={cid},signals={ALL}\r\n"
    assert out == BOOT + spec + START
    banner = parse_banner(out.splitlines())
    assert banner.config == cid and banner.signals == frozenset(range(8))
    assert extra.split("=")[0] not in banner.fields


def test_extra_spec_keeps_the_complete_fields_that_fit_after_signals(tmp_path):
    """200-byte config_id: 15 bytes of room behind signals=. ",a=1,bb=22"
    (10) fits, ",ccc=333" would make it 18, so ccc is dropped whole."""
    cid = "c" * 200
    out = build_and_run(tmp_path, "partial", program(
        setup=f'cfg.config_id = "{cid}"; cfg.extra_spec = "a=1,bb=22,ccc=333";',
        body="rig_measure_start();"))
    spec = f"\r\nspec,config={cid},signals={ALL},a=1,bb=22\r\n"
    assert out == BOOT + spec + START and len(spec) == 250
    banner = parse_banner(out.splitlines())
    assert banner.signals == frozenset(range(8))
    assert banner.fields["a"] == "1" and banner.fields["bb"] == "22"
    assert "ccc" not in banner.fields


# -- selftest firmware on a fake pico clock --------------------------------

# Only what rig_selftest.c uses. Virtual time: sleeps jump, each load
# iteration (time_reached) costs FAKE_ITER_US; the idle loop ends the program.
FAKE_STDLIB = r'''
#ifndef FAKE_PICO_STDLIB_H
#define FAKE_PICO_STDLIB_H
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
typedef uint64_t absolute_time_t;
extern uint64_t fake_now_us;
#define FAKE_ITER_US 3u
#define FAKE_END_US  10000000u
static inline absolute_time_t get_absolute_time(void) { return fake_now_us; }
static inline absolute_time_t delayed_by_ms(absolute_time_t t, uint32_t ms) {
    return t + 1000u * (uint64_t)ms;
}
static inline bool time_reached(absolute_time_t t) {
    fake_now_us += FAKE_ITER_US;
    return fake_now_us >= t;
}
static inline void fake_advance(uint64_t t) {
    if (t > fake_now_us) fake_now_us = t;
    if (fake_now_us > FAKE_END_US) exit(0);
}
static inline void sleep_until(absolute_time_t t) { fake_advance(t); }
static inline void sleep_ms(uint32_t ms) { fake_advance(fake_now_us + 1000u * (uint64_t)ms); }
#endif
'''
# rig_hw seam that stamps every write with the virtual time.
FAKE_HW = r'''
#include <stdio.h>
#include "pico/stdlib.h"
#include "rig_hw.h"
uint64_t fake_now_us;
void rig_hw_init(const rig_config_t *cfg) { (void)cfg; }
void rig_hw_signal_init(uint8_t pin_d0, uint8_t mask) {
    printf("%llu init %u %02x\n", (unsigned long long)fake_now_us, (unsigned)pin_d0, mask);
}
void rig_hw_signal_put(uint8_t mask, uint8_t value) {
    printf("%llu sig %02x %02x\n", (unsigned long long)fake_now_us, mask, value);
}
int rig_hw_dwt_available(void) { return 0; }
uint32_t rig_hw_sys_clk_khz(void) { return 0; }
const char *rig_hw_chip_name(void) { return "host"; }
void rig_hw_uart_write(const char *buf, size_t n) {
    printf("%llu uart ", (unsigned long long)fake_now_us);
    for (size_t i = 0; i < n; i++) {
        if (buf[i] == '\r') fputs("\\r", stdout);
        else if (buf[i] == '\n') fputs("\\n", stdout);
        else putchar(buf[i]);
    }
    putchar('\n');
}
'''
ITER_US = 3
T_START = 100_000                       # rig_init + 100 ms
FIRST_RISE = T_START + 50_000
RISES = [FIRST_RISE + k * 100_000 for k in range(20)]
T_END = RISES[-1] + 8_000 + 50_000


def run_selftest(d, work_int: int) -> list[tuple[int, str, str]]:
    (d / "pico").mkdir()
    (d / "pico" / "stdlib.h").write_text(FAKE_STDLIB)
    (d / "fake_hw.c").write_text(FAKE_HW)
    exe = d / "selftest"
    subprocess.run([compiler(), *CFLAGS, f"-DRIG_WORK_INT={work_int}", f"-I{d}", f"-I{LIB}",
                    str(SELFTEST), str(LIB / "rig_marker.c"), str(d / "fake_hw.c"),
                    "-o", str(exe)], check=True)
    out = subprocess.run([str(exe)], capture_output=True, check=True, timeout=30).stdout.decode()
    events = []
    for line in out.splitlines():
        t, kind, rest = line.split(" ", 2)
        events.append((int(t), kind, rest))
    return events


@pytest.mark.parametrize("work_int,work", [(0, "float32"), (1, "int32")])
def test_selftest_firmware_timing(tmp_path, work_int, work):
    ev = run_selftest(tmp_path, work_int)
    uart = [(t, rest.replace("\\r", "\r").replace("\\n", "\n")) for t, k, rest in ev if k == "uart"]
    assert uart == [
        (0, f"\r\nboot,rig_selftest,chip=host,sys_clk_khz=0,dwt_cyccnt=no,work={work}\r\n"),
        (0, f"\r\nspec,config=rig_selftest,signals={ALL},frames=20,frame_ms=100,sync_gap_ms=50\r\n"),
        (T_START, START),
        (T_END, END),
    ]
    assert T_END - T_START == 2_008_000                 # the measured span
    spec = parse_banner([line for _, text in uart for line in text.splitlines()])
    assert spec.signals == frozenset(range(8)) and spec.config == "rig_selftest"

    assert [(t, rest) for t, k, rest in ev if k == "init"] == [(0, "2 ff")]
    sig = [(t, rest) for t, k, rest in ev if k == "sig"]
    assert len(sig) == 20 * 9
    assert [t for t, rest in sig if rest == "ff ff"] == RISES     # one write, exact times
    for n in range(8):
        falls = [t for t, rest in sig if rest == f"{1 << n:02x} 00"]
        assert len(falls) == 20
        for rise, fall in zip(RISES, falls):
            assert 0 <= fall - (rise + (n + 1) * 1000) < ITER_US, (n, rise, fall)
    assert all(T_START < t < T_END - 50_000 + ITER_US for t, _ in sig)
```

- [ ] **Step 2: Run the tests and confirm they fail**

Run: `uv run pytest tests/test_rig_marker_host.py -q`

Expected: FAIL. Every test errors in `build_and_run` or `run_selftest` with a `subprocess.CalledProcessError` from the C compile, and the compiler output names the old API:
- For the test programs: `error: no member named 'signals' in 'rig_config_t'`.
- For the programs and for `rig_selftest.c`: `call to undeclared function 'rig_measure_start'` or `rig_signal_put`.
- The current `rig_selftest.c` also fails on `rig_phase_t` and `rig_window_begin` against the fake `pico/stdlib.h`.

The two `extra_spec` fit tests (`test_extra_spec_that_does_not_fit_is_dropped_never_cuts_signals`, `test_extra_spec_keeps_the_complete_fields_that_fit_after_signals`) also guard against a subtler failure. A library that sends the spec line through the generic `emit()` cut compiles, but it fails them: with a 215-byte `config_id` and `extra_spec = "k=1"` the cut falls back to the `,` before `signals=`, and the line goes out as `spec,config=ccc…` with no signal list.

If Task 2 is not merged yet, collection fails earlier with `ImportError: cannot import name 'control_event' from 'rig.uart'`. Task 2 is a prerequisite of this test file (see the reviewer notes).

- [ ] **Step 3: Replace `firmware/rig_marker/rig_marker.h` (full file)**

```c
/* rig_marker -- talk to the HIL energy rig from firmware (INTERFACE.md).
 *
 * Eight equal signals on the PPK2 logic port: signal n = GPIO pin_d0 + n =
 * PPK2 Dn (GP2..GP9 on the rig). cfg.signals says which ones the firmware
 * drives (bit n = signal n); only those GPIOs are configured and written, so
 * pins the application uses otherwise are never touched.
 *
 * UART records, each sent as "\r\n<record>\r\n". The leading CRLF ends any
 * partial line before it (a printf without newline, a line cut by the SWD
 * halt, a garbage byte at power-on), so a record always stands on its own:
 *   boot,<name>,chip=<c>,sys_clk_khz=<n>,dwt_cyccnt=<yes|no>[,<extra_boot>]
 *   spec,config=<id>,signals=<n>|<n>|...[,<extra_spec>]    (signals=none: none driven)
 *   err,signals,<reason>      instead of spec; the host then refuses the job
 *   !rig,start                rig_measure_start(): the host starts measuring
 *   !rig,end                  rig_measure_end(): the host ends the measurement
 * Lines starting with "!rig," are reserved for this library.
 *
 * err reasons: "pin_d0" (outside 2..22: GP0/GP1 are the UART, signal 7 must
 * not lie past GP29) and "long" (config_id too long for the fixed part of the
 * spec line). "range" is not emitted: signals is an 8-bit mask, so no signal
 * number can be out of range.
 *
 * UART costs current: call rig_measure_start() before the measured work and
 * rig_measure_end() after it, and do not print during the span when its
 * energy matters. The host cuts the span at the UART receive time (a few ms,
 * INTERFACE.md); for a sample-exact span drive one of your own signals at
 * start and end and evaluate its edges. */
#ifndef RIG_MARKER_H
#define RIG_MARKER_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#if defined(PICO_RP2350)
#define RIG_DEFAULT_SYS_CLK_KHZ 150000u
#elif defined(PICO_RP2040)
#define RIG_DEFAULT_SYS_CLK_KHZ 125000u
#else
#define RIG_DEFAULT_SYS_CLK_KHZ 0u          /* host: no clock to set */
#endif

typedef struct {
    const char *name;        /* boot line: firmware name */
    const char *config_id;   /* spec line: "my_benchmark", "rig_selftest", ... */
    const char *extra_boot;  /* optional "key=value,..." appended to the boot line, or NULL */
    const char *extra_spec;  /* optional "key=value,..." appended to the spec line, or NULL */
    uint32_t    sys_clk_khz; /* rig_init calls set_sys_clock_khz(sys_clk_khz, true) if != 0 */
    uint8_t     pin_d0;      /* signal n = GPIO pin_d0 + n = PPK2 Dn; 2..22 */
    uint8_t     signals;     /* bit n: firmware drives signal n; default 0xFF */
} rig_config_t;

/* Designated initializers: C (any of C99/C11) or C++20 and later. A C++17
 * caller has to fill rig_config_t field by field instead. */
#define RIG_CONFIG_DEFAULTS { \
    .name = "rig", .config_id = "unknown", .extra_boot = 0, .extra_spec = 0, \
    .sys_clk_khz = RIG_DEFAULT_SYS_CLK_KHZ, .pin_d0 = 2, .signals = 0xFF }

/* Clock, UART, boot + spec lines (or err), driven GPIOs output low. */
void rig_init(const rig_config_t *cfg);
/* One signal, or several in ONE register write (they switch in the same
 * clock cycle). Signals > 7 and signals outside cfg.signals are ignored.
 * Main loop only: on the RP2040 the write is a read-modify-write of GPIO_OUT,
 * not safe against an ISR or the other core touching the same pins. */
void rig_signal_set(uint8_t n, int level);
void rig_signal_put(uint8_t mask, uint8_t value);
/* "\r\n!rig,start\r\n", once; later calls emit nothing. */
void rig_measure_start(void);
/* "\r\n!rig,end\r\n", once and only after rig_measure_start(); else nothing. */
void rig_measure_end(void);
const char *rig_chip_name(void);        /* "rp2350" | "rp2040" | "host" */

#ifdef __cplusplus
}
#endif
#endif /* RIG_MARKER_H */
```

- [ ] **Step 4: Replace `firmware/rig_marker/rig_hw.h` (full file)**

```c
/* Hardware seam of rig_marker: one implementation per platform. */
#ifndef RIG_HW_H
#define RIG_HW_H
#include <stddef.h>
#include <stdint.h>
#include "rig_marker.h"

void     rig_hw_init(const rig_config_t *cfg);     /* clock, UART, LED off, DWT */
/* GPIO pin_d0 + n for every bit n in mask: output, low. Other pins untouched. */
void     rig_hw_signal_init(uint8_t pin_d0, uint8_t mask);
void     rig_hw_signal_put(uint8_t mask, uint8_t value); /* one register write */
int      rig_hw_dwt_available(void);
uint32_t rig_hw_sys_clk_khz(void);                 /* the clock actually running */
const char *rig_hw_chip_name(void);
void     rig_hw_uart_write(const char *buf, size_t n);
#endif
```

- [ ] **Step 5: Replace `firmware/rig_marker/rig_marker.c` (full file)**

```c
#include "rig_marker.h"

#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#include "rig_hw.h"

static uint8_t g_mask;             /* driven signals; 0 after an invalid config */
static int     g_started, g_ended; /* control words already sent */

/* Every record goes out as "\r\n<body>\r\n" in ONE UART write; EMIT_MAX is
 * the longest record with both CRLFs. The spec line is the longest one:
 * config plus the signals= list (at most 15 bytes) plus the caller's
 * extra_spec. */
#define EMIT_MAX 255
#define BODY_MAX (EMIT_MAX - 4)
#define SPEC_FIXED "spec,config=%s,signals=%s"

static char g_buf[EMIT_MAX + 1];   /* "\r\n" + body (+ NUL of the format) + "\r\n" */

/* Frames the body at g_buf + 2 (len bytes, len <= BODY_MAX) with CRLF on
 * both sides and sends it in one write. */
static void send_record(size_t len) {
    g_buf[0] = '\r'; g_buf[1] = '\n';
    g_buf[2 + len] = '\r'; g_buf[3 + len] = '\n';
    rig_hw_uart_write(g_buf, len + 4);
}

/* All records but spec. vsnprintf reports the length that WOULD have been
 * needed; clamp before the write or the UART streams memory garbage into the
 * measurement log. A cut record still gets its closing "\r\n": it must stay a
 * SHORT line the host parser rejects, never one that swallows the next
 * record. The cut goes back to the last ',' so the line ends after a COMPLETE
 * field: "acc=61/64" cut to "acc=6" would read as a number, not as damage. */
static void emit(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void emit(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(g_buf + 2, BODY_MAX + 1, fmt, ap);
    va_end(ap);
    if (n < 0) return;
    size_t len = (size_t)n;
    if (len > BODY_MAX) {
        len = BODY_MAX;
        while (len > 0 && g_buf[2 + len - 1] != ',') len--;
        if (len > 0) len--;                      /* drop the ',' too */
    }
    send_record(len);
}

/* The spec line. The generic cut of emit() would fall back to the last ','
 * inside the record buffer, and with a long config_id that ',' lies BEFORE
 * signals= -- the host would then see a spec line without its signal list.
 * So the fixed part (config + signals=, rig_init checked that it fits) is
 * never cut; extra_spec follows only in COMPLETE fields that fit behind it,
 * and is dropped entirely when not even its first field fits. */
static void emit_spec(const char *config_id, const char *list, const char *extra) {
    char *body = g_buf + 2;
    int n = snprintf(body, BODY_MAX + 1, SPEC_FIXED, config_id, list);
    if (n < 0 || n > BODY_MAX) return;          /* rig_init emitted err instead */
    size_t len = (size_t)n;
    if (extra && *extra) {
        size_t room = BODY_MAX - len;           /* for ',' + whole fields of extra */
        size_t keep = 0, i = 0;
        for (;;) {
            while (extra[i] && extra[i] != ',') i++;   /* i: end of this field */
            if (1 + i > room) break;
            keep = i;
            if (!extra[i]) break;
            i++;
        }
        if (keep) {
            body[len++] = ',';
            memcpy(body + len, extra, keep);
            len += keep;
        }
    }
    send_record(len);
}

const char *rig_chip_name(void) { return rig_hw_chip_name(); }

/* "0|1|4" for the driven signals, "none" for a pure power capture. */
static const char *signal_list(uint8_t mask, char out[16]) {
    size_t len = 0;
    for (int n = 0; n < 8; n++) {
        if (!(mask & (1u << n))) continue;
        if (len) out[len++] = '|';
        out[len++] = (char)('0' + n);
    }
    out[len] = '\0';
    return len ? out : "none";
}

void rig_init(const rig_config_t *cfg) {
    char buf[16];
    const char *list = signal_list(cfg->signals, buf);
    const char *bad = 0;
    /* GP0/GP1 are the UART; signal 7 must not lie past GP29. */
    if (cfg->pin_d0 < 2 || cfg->pin_d0 > 22)
        bad = "pin_d0";
    /* The fixed part of the spec line must fit one record whole: emit_spec
     * never cuts it (a long config_id). extra_spec may be shortened or
     * dropped, it comes last. */
    else if (snprintf(NULL, 0, SPEC_FIXED, cfg->config_id, list) > BODY_MAX)
        bad = "long";
    g_started = g_ended = 0;
    g_mask = bad ? 0 : cfg->signals;   /* invalid: the pins stay untouched (pin_d0 may be wrong) */
    rig_hw_init(cfg);
    if (g_mask)
        rig_hw_signal_init(cfg->pin_d0, g_mask);
    int has_boot = cfg->extra_boot && *cfg->extra_boot;
    emit("boot,%s,chip=%s,sys_clk_khz=%lu,dwt_cyccnt=%s%s%s",
         cfg->name, rig_hw_chip_name(), (unsigned long)rig_hw_sys_clk_khz(),
         rig_hw_dwt_available() ? "yes" : "no",
         has_boot ? "," : "", has_boot ? cfg->extra_boot : "");
    if (bad) {                         /* no spec line: the host refuses the job */
        emit("err,signals,%s", bad);
        return;
    }
    emit_spec(cfg->config_id, list, cfg->extra_spec);
}

void rig_signal_put(uint8_t mask, uint8_t value) {
    mask &= g_mask;
    if (mask) rig_hw_signal_put(mask, (uint8_t)(value & mask));
}

void rig_signal_set(uint8_t n, int level) {
    if (n > 7) return;
    uint8_t bit = (uint8_t)(1u << n);
    rig_signal_put(bit, level ? bit : 0);
}

/* Not tied to a valid config: after an err line the start still goes out,
 * so the host fails at once ("start before a valid spec line") instead of
 * waiting for timeout_s. */
void rig_measure_start(void) {
    if (g_started) return;
    g_started = 1;
    emit("!rig,start");
}

void rig_measure_end(void) {
    if (!g_started || g_ended) return;
    g_ended = 1;
    emit("!rig,end");
}
```

- [ ] **Step 6: Replace `firmware/rig_marker/rig_hw_host.c` (full file)**

`rig_hw_now_us` is gone. `_POSIX_C_SOURCE` and `<time.h>` were there only for its `clock_gettime`, so they go too.

```c
/* Host backend: signals are no-ops, records go to stdout. Exists so
 * application code runs on the host and tests can check the exact bytes;
 * the rig never sees it. */
#include <stdio.h>
#include <stdlib.h>

#include "rig_hw.h"

/* RIG_HOST_TRACE set: GPIO setup as "sig_init,<pin_d0>,<mask>" and every
 * signal write as "sig,<mask>,<value>,<level>" (hex), so tests can see which
 * pins are configured and that each call is one masked write. */
static uint8_t g_level;

void rig_hw_init(const rig_config_t *cfg) { (void)cfg; }

void rig_hw_signal_init(uint8_t pin_d0, uint8_t mask) {
    g_level = 0;
    if (getenv("RIG_HOST_TRACE")) {
        printf("sig_init,%u,%02x\r\n", (unsigned)pin_d0, mask);
        fflush(stdout);
    }
}

void rig_hw_signal_put(uint8_t mask, uint8_t value) {
    g_level = (uint8_t)((g_level & ~mask) | (value & mask));
    if (getenv("RIG_HOST_TRACE")) {
        printf("sig,%02x,%02x,%02x\r\n", mask, value & mask, g_level);
        fflush(stdout);
    }
}

int rig_hw_dwt_available(void) { return 0; }
uint32_t rig_hw_sys_clk_khz(void) { return 0; }
const char *rig_hw_chip_name(void) { return "host"; }

void rig_hw_uart_write(const char *buf, size_t n) {
    fwrite(buf, 1, n, stdout);
    fflush(stdout);
}
```

- [ ] **Step 7: Replace `firmware/rig_marker/rig_hw_pico.c` (full file)**

```c
/* Pico backend of the rig_marker hardware seam: RP2040 and RP2350. */
#include "rig_hw.h"

#include "hardware/clocks.h"
#include "hardware/gpio.h"
#include "hardware/uart.h"
#include "pico/stdlib.h"

#define UART_ID     uart0
#define UART_TX_PIN 0
#define UART_RX_PIN 1
#define UART_BAUD   115200

/* Absolute addresses instead of the CMSIS structs: the DWT definitions differ
 * between ARMv6-M and ARMv8-M, the addresses do not (INTERFACE.md §4). */
#define DEMCR       (*(volatile uint32_t *)0xE000EDFCu)
#define DWT_CTRL    (*(volatile uint32_t *)0xE0001000u)
#define DWT_CYCCNT  (*(volatile uint32_t *)0xE0001004u)
#define DEMCR_TRCENA       (1u << 24)
#define DWT_CTRL_NOCYCCNT  (1u << 25)   /* 1 = no cycle counter present */
#define DWT_CTRL_CYCCNTENA (1u << 0)

static int g_dwt;

static void dwt_probe(void) {
    DEMCR |= DEMCR_TRCENA;
    DWT_CTRL |= DWT_CTRL_CYCCNTENA;
    DWT_CYCCNT = 0;
    /* Two criteria: the NOCYCCNT bit AND whether the counter really runs. */
    uint32_t a = DWT_CYCCNT;
    busy_wait_us(100);
    uint32_t b = DWT_CYCCNT;
    g_dwt = !(DWT_CTRL & DWT_CTRL_NOCYCCNT) && (b != a);
}

void rig_hw_init(const rig_config_t *cfg) {
    if (cfg->sys_clk_khz) {
        set_sys_clock_khz(cfg->sys_clk_khz, true);
    }
    uart_init(UART_ID, UART_BAUD);
    gpio_set_function(UART_TX_PIN, GPIO_FUNC_UART);
    gpio_set_function(UART_RX_PIN, GPIO_FUNC_UART);
    uart_set_format(UART_ID, 8, 1, UART_PARITY_NONE);
    uart_set_hw_flow(UART_ID, false, false);

#ifdef PICO_DEFAULT_LED_PIN
    /* One 200 ms sign of life, then off for good: measured on the Pico 1 on
     * 2026-09-01 the onboard LED draws 2.63 mA and shifted the energy of a
     * measured interval by 10.5 %. In the trace that looks like scatter but
     * is a bimodal distribution -- every consumer that switches independently
     * of the measured work corrupts the energy figures. */
    gpio_init(PICO_DEFAULT_LED_PIN);
    gpio_set_dir(PICO_DEFAULT_LED_PIN, GPIO_OUT);
    gpio_put(PICO_DEFAULT_LED_PIN, 1);
    sleep_ms(200);
    gpio_put(PICO_DEFAULT_LED_PIN, 0);
#endif
    dwt_probe();
}

static uint8_t g_pin_d0;

/* Only the pins of the driven signals: the application may use the others. */
void rig_hw_signal_init(uint8_t pin_d0, uint8_t mask) {
    uint32_t m = (uint32_t)mask << pin_d0;   /* rig_init checked pin_d0 <= 22 */
    g_pin_d0 = pin_d0;
    gpio_init_mask(m);
    gpio_clr_mask(m);
    gpio_set_dir_out_masked(m);
}

/* One write to GPIO_OUT: every signal in mask switches in the same cycle. */
void rig_hw_signal_put(uint8_t mask, uint8_t value) {
    gpio_put_masked((uint32_t)mask << g_pin_d0, (uint32_t)value << g_pin_d0);
}
int rig_hw_dwt_available(void) { return g_dwt; }
uint32_t rig_hw_sys_clk_khz(void) { return clock_get_hz(clk_sys) / 1000u; }

const char *rig_hw_chip_name(void) {
#if PICO_RP2350
    return "rp2350";
#else
    return "rp2040";
#endif
}

void rig_hw_uart_write(const char *buf, size_t n) {
    uart_write_blocking(UART_ID, (const uint8_t *)buf, n);
}
```

- [ ] **Step 8: Neutral wording in `firmware/rig_marker/CMakeLists.txt`**

Replace only line 1:

```cmake
# rig_marker: firmware side of the ODT energy rig protocol (INTERFACE-419.md).
```

with:

```cmake
# rig_marker: firmware side of the HIL energy rig protocol (INTERFACE.md).
```

Leave the rest of the file as it is, including the backend selection and the `FATAL_ERROR` order guard.

- [ ] **Step 9: Replace `firmware/rig_selftest.c` (full file; the comments stay German, like the existing file and `firmware/CMakeLists.txt`)**

```c
/*
 * rig_selftest -- validiert das Energie-Messrig gegen bekannte Sollwerte.
 *
 * Alle acht Signale des PPK2-Logic-Ports (GP2..GP9 -> D0..D7), jedes mit
 * eigener Pulsbreite, damit ein vertauschter oder toter Draht auffaellt.
 * Die Messung steuert die Firmware selbst ueber UART (!rig,start / !rig,end).
 *
 * Zeitstruktur (spec §9; die Zahlen sind die Referenzwahrheit, gegen die der
 * Host seine Auswertung und die UART-Schnittgenauigkeit prueft):
 *
 *   rig_init | 100 ms | start | 50 ms | 20 Frames a 100 ms | 50 ms | end | idle
 *
 *   Frame: alle acht Signale steigen mit EINEM Registerschreibzugriff, Last
 *   laeuft, Signal n faellt nach (n+1) ms (Signal 7 nach 8 ms, die Last endet
 *   mit ihm), Ruhe bis 100 ms.
 *
 * Bezugspunkt fuer start/end ist der BEGINN der UART-Uebertragung: der Host
 * rechnet die Uebertragungszeit der Zeile heraus. uart_write_blocking kehrt
 * zurueck, sobald die 14 Bytes im 32-Byte-FIFO liegen, die Uebertragung
 * beginnt also beim Aufruf. Alle Zeitpunkte sind absolut (sleep_until auf
 * geplante Zeiten), damit sich keine Verzoegerungen aufsummieren:
 *   erste Flanke  = t_start + 50 ms
 *   Frame k steigt bei t_start + 50 ms + k * 100 ms
 *   end           = Fall von Signal 7 im letzten Frame + 50 ms
 *                 = t_start + 50 ms + 19 * 100 ms + 8 ms + 50 ms
 * Gemessene Spanne also 2008 ms.
 *
 * Kein Teil eines Benchmarks: hier geht es ausschliesslich darum, den
 * Host-Pfad gegen bekannte Sollwerte auszumessen.
 */

#include <stdint.h>

#include "pico/stdlib.h"

#include "rig_marker.h"

/* --- Referenzwahrheit ---------------------------------------------------- */
#define FRAMES        20
#define FRAME_MS     100
#define SYNC_GAP_MS   50   /* start -> erste Flanke, letzte Flanke -> end */
#define PRE_START_MS 100   /* rig_init -> start */
#define N_SIGNALS      8   /* Signal n faellt nach (n+1) ms */

#define STR_(x) #x
#define STR(x) STR_(x)
#define SPEC_EXTRA "frames=" STR(FRAMES) ",frame_ms=" STR(FRAME_MS) \
                   ",sync_gap_ms=" STR(SYNC_GAP_MS)

/* --- Last ---------------------------------------------------------------- */
/* Rechentyp zur Uebersetzungszeit waehlbar: -DRIG_WORK_INT=1 fuer Integer.
 * Damit lassen sich zwei Messpunkte bauen, die sich NUR in der Art der Arbeit
 * unterscheiden -- gleiche Pulsbreiten, anderer Strom. Nur die gewaehlte
 * Variante wird uebersetzt (keine unbenutzte static-Funktion).
 *
 * Die Arbeit prueft ihre Frist nach JEDER Iteration. Ein Block von 50
 * Iterationen dauert auf dem M0+ (Software-Float) rund 100 us; mit
 * blockweiser Pruefung ueberzog der RP2040 am 2026-09-15 um 40..110 us, der
 * RP2350 mit FPU nicht messbar. Eine Iteration kostet auf dem M0+ ~2 us, das
 * ist der maximale Ueberhang je Flanke -- unter 1 % auch des 1-ms-Pulses. */
#ifndef RIG_WORK_INT
#define RIG_WORK_INT 0
#endif
#if RIG_WORK_INT
#define WORK_NAME "int32"
static volatile uint32_t i_sink;

static void work(absolute_time_t end) {        /* Integer -- deutlich guenstiger */
    uint32_t x = i_sink | 1u;
    do { x = x * 1664525u + 1013904223u; } while (!time_reached(end));
    i_sink = x;
}
#else
#define WORK_NAME "float32"
static volatile float f_sink;

static void work(absolute_time_t end) {        /* Float -- auf M0+ Software-Emulation */
    float a = 1.000001f, b = 0.999999f, acc = 1.0f;
    do { acc = acc * a + b; acc = acc * b + a; } while (!time_reached(end));
    f_sink = acc;
}
#endif

/* Ein Frame ab `rise`: gemeinsame Flanke, dann faellt Signal n bei
 * rise + (n+1) ms. Zeitgebunden, nicht iterationsgebunden -- damit die
 * Pulsbreiten auf RP2040 und RP2350 identisch sind, obwohl nur einer eine
 * FPU hat. */
static void frame(absolute_time_t rise) {
    sleep_until(rise);
    rig_signal_put(0xFF, 0xFF);
    for (uint8_t n = 0; n < N_SIGNALS; n++) {
        work(delayed_by_ms(rise, n + 1u));
        rig_signal_set(n, 0);
    }
}

int main(void) {
    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "rig_selftest";
    cfg.config_id = "rig_selftest";
    cfg.extra_boot = "work=" WORK_NAME;
    cfg.extra_spec = SPEC_EXTRA;
    cfg.signals = 0xFF;                       /* alle acht */
    rig_init(&cfg);

    absolute_time_t t_start = delayed_by_ms(get_absolute_time(), PRE_START_MS);
    sleep_until(t_start);
    rig_measure_start();

    absolute_time_t rise = delayed_by_ms(t_start, SYNC_GAP_MS);
    for (int k = 0; k < FRAMES; k++) {
        frame(rise);
        if (k < FRAMES - 1) rise = delayed_by_ms(rise, FRAME_MS);
    }
    /* rise ist jetzt der Anstieg des letzten Frames, Signal 7 fiel 8 ms danach. */
    sleep_until(delayed_by_ms(rise, N_SIGNALS + SYNC_GAP_MS));
    rig_measure_end();

    while (true) {
        sleep_ms(1000);                       /* Ruhe, gleichmaessiger Strom */
    }
}
```

- [ ] **Step 10: Run the tests and confirm they pass, then run the name sweep and the optional cross-compile**

Run: `uv run pytest tests/test_rig_marker_host.py -q`
Expected: `17 passed`, in about 5 s. The selftest test builds once per `RIG_WORK_INT` variant, and each build runs only briefly in virtual time.

Run: `git grep -niE 'odt|ondevicetraining|INTERFACE-419|train_steps|rig_chan_|rig_window_|rig_phase_|err,chan' -- firmware tests/test_rig_marker_host.py`
Expected: no output. Task 13's allowlist test greps every tracked file, so the firmware must already be clean.

Optional, only where `arm-none-eabi-gcc` is installed. This checks that GCC for Cortex-M0+ accepts the sources under `-Werror`; it does not link and does not use the pico SDK:
`arm-none-eabi-gcc -mcpu=cortex-m0plus -mthumb -std=c11 -Wall -Wextra -Werror -Ifirmware/rig_marker -c firmware/rig_marker/rig_marker.c -o /dev/null`
Expected: no output, exit 0.

Two things are **hardware checks (spec §12)** and cannot run here, because there is no `PICO_SDK_PATH`:
- the real pico build of `rig_selftest` (cmake with `PICO_SDK_PATH`, `-DPICO_BOARD=pico` or `pico2`, `-DRIG_WORK_INT=0|1`);
- the run on a rig.

The fake-clock test in Step 1 covers:
- that `rig_selftest.c` compiles in both `RIG_WORK_INT` variants against the real `rig_marker.c`;
- the exact schedule;
- the one-write common rise;
- the record bytes.

It does not cover:
- `rig_hw_pico.c` (`gpio_*_mask`, `uart_write_blocking`, DWT);
- the real SDK headers;
- the real `sleep_until` wake latency;
- the UART FIFO behaviour.

Record in the branch summary that the hardware run of the new selftest (§12 items 1 and 4) is still open.

- [ ] **Step 11: Commit**

```bash
git add firmware/rig_marker/rig_marker.h firmware/rig_marker/rig_marker.c firmware/rig_marker/rig_hw.h firmware/rig_marker/rig_hw_host.c firmware/rig_marker/rig_hw_pico.c firmware/rig_marker/CMakeLists.txt firmware/rig_selftest.c tests/test_rig_marker_host.py
git commit -m "firmware: generic rig_marker (signals, !rig,start/end, CRLF-framed records) and UART-controlled selftest

rig_config_t gets pin_d0 + signals mask; rig_window_*/rig_phase_*/rig_chan_*
and the win record are removed. Every record goes out as \\r\\n<record>\\r\\n
in one write; start/end are idempotent in the library. The selftest firmware
follows spec §9 on absolute times (100 ms, start, 50 ms, 20 x 100 ms frames,
50 ms, end). The spec line is never cut into config/signals=: extra_spec
follows only in complete fields that fit behind it. Host tests check exact
bytes, masking, err records, truncation and the selftest schedule on a fake
pico clock.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

**Notes for reviewer:**
- **Revision: the err-record assertion now matches Task 2's message.** `test_bad_config_emits_err_instead_of_spec_and_drives_no_pin` expects `match=f"invalid config.*{reason}"`. That fits Task 2's `SpecError("firmware reports an invalid config: err,signals,<reason>")` and its own `test_err_record_instead_of_spec` (`invalid config.*pin_d0`). Task 2's message is unchanged.
  - The test catches `Exception`, not `ValueError`, because the shared contract does not name `SpecError` or its base class. The match on the message is what keeps the check tight.
  - If Task 2 exports `SpecError` in the contract, the test should use `pytest.raises(SpecError, ...)` instead.
- **The err reasons differ from spec §4.1.** The library emits only two reasons:
  - `pin_d0`: outside 2..22, unchanged from the old library and the §4.2 struct comment.
  - `long`: the fixed spec body is over 251 bytes, which means a `config_id` longer than 215 bytes when all eight signals are driven.

  `range` cannot happen because `signals` is an 8-bit mask. Task 13 (INTERFACE.md) should list `err,signals,<pin_d0|long>`, or keep `range` marked as reserved. The host treats any `err` line as "no valid spec".
- **Task 2 must be merged before this test file runs.** The test imports `control_event` and `parse_banner` with the Task 2 shape (`FirmwareSpec.signals: frozenset`, `signals=none` → `frozenset()`). It asserts only the `fields` keys it sets itself.
- **Ordering with Task 9.** The current `tests/test_rig_marker_host.py` imports `rig.profiles.train_steps`. If Task 9 runs before Task 10, this file breaks at collection, so Task 9 should not touch it.
- **The host trace has a new `sig_init,<pin_d0>,<mask>` line.** The task text asked only for `sig,<mask>,<value>,<level>`. The extra line lets the tests check the §4.2 rule that only GPIOs in the mask are configured.
- **`rig_measure_start()` still emits after an `err` config.** The host then fails at once ("start before a valid spec line") instead of waiting for `timeout_s`. A test pins this behaviour.
- **One UART write per record; the spec line has its own truncation.** `emit()` and `emit_spec()` both fill one shared buffer and send it through `send_record()`, which adds the leading and trailing CRLF and does one UART write.
  - `emit()` (boot, err, control words) keeps the old rule: clamp the length, cut back to the last `,`, always close with CRLF.
  - **Revision: `emit_spec()` never cuts into the fixed part.** The old rule applied to the spec line could land on the `,` before `signals=`. With a 215-byte `config_id` and `extra_spec = "k=1"`, the old library sent `spec,config=ccc…` with no signal list; this was reproduced in a scratch copy. `emit_spec()` writes `SPEC_FIXED` whole; `rig_init` has already checked that it fits, otherwise it emits `err,signals,long`. It then appends `,` plus the longest prefix of `extra_spec` that ends at a field boundary and fits in the remaining `BODY_MAX - L_fixed` bytes. If not even the first field fits, `extra_spec` is dropped entirely.
  - Tests:
    - p00..p18 survive the overlong case. The number is the same as under the old rule, because `config_id` is short there.
    - 215 + `k=1` and 210 + `long_field=1` give the bare fixed line.
    - 200 + `a=1,bb=22,ccc=333` keeps `a` and `bb`, drops `ccc`, and the record is 250 bytes.
  - A trailing `,` in `extra_spec` is passed through when the whole string fits, as before.
- **Selftest timing: cross-check it against Task 6 and Task 9.**
  - `t_start` is the `sleep_until` target directly before `rig_measure_start()`.
  - Each frame rises at `t_start + 50 ms + k·100 ms`. Signal n falls at rise + (n+1) ms, at most one load iteration late (about 2 µs on the M0+).
  - `end` comes at the last rise + 58 ms (`rise_19 + 8 ms + 50 ms`), so the measured span is **2008 ms**.
  - Task 6 `build_selftest_span()` and the Task 9 sync checks must match these numbers.
  - The spec line carries `frames=20,frame_ms=100,sync_gap_ms=50` as extra fields, and `config_id` stays `rig_selftest`.
- **Idle current has changed.** Idle now uses `sleep_until` / `sleep_ms` instead of the old pause plus busy work. The per-frame energy (`selftest_e_frame_uJ`) has to be calibrated on hardware anyway (§12 item 4).
- **The fake-clock stub assumes `absolute_time_t` is `uint64_t`.** Only the stub relies on that. The firmware uses SDK functions only and does no arithmetic on `absolute_time_t`, so it is safe under `PICO_OPAQUE_ABSOLUTE_TIME_T`.
- **The old documentation still describes the removed API.** README.md and INTERFACE-419.md still mention `rig_chan_*`, `rig_window_*`, the `chan,` trace lines and `err,chan`. Task 13 updates them; this task does not.
- **How the earlier draft was checked.**
  - All of its code was compiled and run in a scratch copy with Apple clang under `-Werror`, against a stand-in for the Task 2 parser: 14 passed.
  - `rig_marker.c`, `rig_hw_host.c` and `rig_selftest.c` also compiled with `arm-none-eabi-gcc -mcpu=cortex-m0plus -Werror`.
  - `rig_hw_pico.c` was not compiled, because there is no pico SDK here.
  - The `pytest.raises` line was checked by reading against the critic's quote of Task 2's message, because Task 2's section is not yet in the plan file.
  - The `emit_spec()` revision was checked in a scratch copy with Apple clang under `-Werror`. The scratch copy contained all files exactly as written in this section: the test file and Steps 3–6 and 9. They ran against a stand-in for the Task 2 parser, with this result: `17 passed`.
  - The old `rig_marker.c` was run against the same checks and failed the 215 + `k=1` case: no `signals=`.
  - After this revision the arm-none-eabi-gcc build was not re-run.

---

### Task 11: End-to-end through rigd with the fake backend

**Spec:** §1 (success criteria), §5.1, §5.3, §8, §10 (e2e item). Read `tests/test_e2e_fake.py` (current harness) before starting.

**Files:**
- Modify (full rewrite): `tests/test_e2e_fake.py`
- Test: `tests/test_e2e_fake.py`

No production code changes. Tasks 1–9 build every piece this test needs. If a test fails here, the root cause is in the task that owns that piece (table in Step 3). Fix it there and leave the test assertions as they are.

**Interfaces:**
- Consumes:
  - `rig.channels.read_channels_csv(path) -> list[dict]` and `rig.channels.SCHEMA == 2` (Task 5)
  - `rig.signals.signal_name(n: int) -> str` and `rig.signals.N_SIGNALS == 8` (Task 5)
  - `rig.trace.open_trace(res_dir: Path) -> tuple[np.ndarray, np.ndarray, list[str]]` and `rig.trace.TRACE_FILES` (Task 4)
  - `rig.fake` modes `ok`, `no-end`, `no-start` and `unhealthy` through env `RIG_FAKE_MODE`; `RIG_FAKE_OFF_LOG` lines `off <rig_id>`; `RIG_RUN_FAST` (Task 6)
  - rig-run writing `results/.measuring`, `results/meta.toml` (keys `end_reason`, `job_status`, `start_mode`, `duration_s`, `backend`, `signals`, `events[].action`, optional `ended_by_wall_clock`), `results/uart.csv` and `results/run.log`; the error text "no measurement start within timeout_s=…"; SIGTERM giving `end_reason = "canceled"` (Task 7)
  - rigd two-phase cancel (SIGTERM, then SIGKILL after `TERM_GRACE_S`), `_finish` with the stored reason `canceled: <note>`, and `force_off` after every end (Task 8)
  - manifest rejection messages "one span per job; set max_duration_s" and "analysis profiles were removed; the rig is generic" (Task 1, spec §3); `rigctl check` generic verdict (Task 9)
- Produces: nothing new (test only).

**Harness decisions (binding for this file):**
- rigd passes its own environment to rig-run (`dict(os.environ, …)` in `Daemon._spawn`). The fake mode therefore has to change between jobs without restarting rigd: a restart resets `Daemon.running` and would prove nothing about the rig becoming available again. `rigd.toml`'s `rig_run` takes any argv, so the fixture sets it to a `sh -c` wrapper. The wrapper reads `RIG_FAKE_MODE` from a mode file at each spawn and then `exec`s `python -m rig.run`. rigd's own env keeps `RIG_FAKE_MODE=ok` because `_healthy()` calls the fake's `health()` inside the rigd process.
- `rigd.toml` is written with `tomli_w`. The wrapper script contains `"` characters, and hand-escaped TOML would break.
- Waits poll the spool directories directly (`wait_for`). `rigctl` subprocesses are used only for the commands under test (`submit`, `cancel`, `check`, `status`, `list`). This keeps the file well under 60 s.

---

- [ ] **Step 1: Confirm the current file is red**

Run: `uv run pytest tests/test_e2e_fake.py -q`

Expected: FAIL at collection with `ModuleNotFoundError: No module named 'rig.profiles'`. Task 9 removed `rig/profiles/`, and the old file imports `rig.profiles.train_steps.energy.read_energy_csv`. If Task 9 already deleted the file, pytest reports `file or directory not found`. That also counts as the red state.

- [ ] **Step 2: Rewrite `tests/test_e2e_fake.py`**

What happens to the old tests:
- `test_full_chain_done`, `test_full_chain_timeout_and_notify`: replaced by the tests below. The old timeout test relied on rigd's watchdog with `hang`. Under the two-stage watchdog (`spawn + timeout_s + START_GRACE_S = 60`) that takes more than 60 s. The `timeout_s` path now belongs to rig-run (`no-start`), and the notify-on-failure check moves into that test.
- `test_full_chain_batch_eight`: deleted (it tests training batches and the D0 warmup, which no longer exist).
- `test_full_chain_health_notify`: kept and switched to the new manifest.

Complete new file content:

```python
"""rigctl submit -> rigd claims -> rig-run (fake backend) -> done/ | failed/,
without hardware (spec §1 success criteria, §10)."""
import os
import shlex
import signal
import subprocess
import sys
import time
import tomllib

import pytest
import tomli_w

from rig.channels import SCHEMA, read_channels_csv
from rig.signals import N_SIGNALS, signal_name
from rig.trace import TRACE_FILES, open_trace

REG = '''
[rig-f]
dut = "rp2350"
probe_serial = "P"
ppk2_serial = "K"
wiring = 2
backend = "fake"
'''
MANIFEST = '''
[firmware]
elf = "fw.elf"
git_sha = "deadbeef"
config_id = "e2e_cfg"
[rig]
dut = "rp2350"
[measurement]
{measurement}
'''
SIGNALS = [signal_name(n) for n in range(N_SIGNALS)]
RIG = "rig-f"


@pytest.fixture
def world(tmp_path):
    spool = tmp_path / "spool"
    (tmp_path / "rigs.toml").write_text(REG)
    hook_out = tmp_path / "hook.log"
    mode_file = tmp_path / "fake.mode"
    mode_file.write_text("ok")
    # rig-run inherits rigd's environment, so a per-job fake mode needs a level
    # of indirection: the wrapper reads the mode file at every spawn. "$0" is
    # this interpreter, "$@" the --rig/--registry/job-dir arguments rigd appends.
    wrapper = (f'RIG_FAKE_MODE="$(cat {shlex.quote(str(mode_file))})" '
               'exec "$0" -m rig.run "$@"')
    cfg = tmp_path / "rigd.toml"
    cfg.write_text(tomli_w.dumps({
        "spool": str(spool),
        "registry": str(tmp_path / "rigs.toml"),
        "log": str(tmp_path / "rigd.log"),
        "poll_s": 0.1,
        "health_retry_s": 0.3,
        "fail_streak": 1,
        "notify_hook": f"sh -c 'echo $1 $2 >> {hook_out}' hook",
        "rig_run": ["sh", "-c", wrapper, sys.executable],
    }))
    # RIG_FAKE_MODE here is rigd's own (health sweep); rig-run gets the file's.
    env = dict(os.environ, RIG_CONFIG=str(cfg), RIG_FAKE_MODE="ok",
               RIG_RUN_FAST="1", RIG_FAKE_OFF_LOG=str(tmp_path / "off.log"))
    return tmp_path, spool, env, hook_out


def set_mode(tmp, mode):
    """Fake mode of the NEXT rig-run spawn (read at claim time)."""
    (tmp / "fake.mode").write_text(mode)


def rigctl(env, *args):
    return subprocess.run([sys.executable, "-m", "rig.ctl", *args], env=env,
                          capture_output=True, text=True)


def start_rigd(env):
    # No PIPEs: a chatty daemon would otherwise wedge on a full, unread pipe.
    return subprocess.Popen([sys.executable, "-m", "rig.daemon"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def stop_rigd(d):
    # 20 s: a test failing mid-job leaves a child that rigd's shutdown gives
    # TERM_GRACE_S before SIGKILL; teardown must not time out on top of that.
    d.send_signal(signal.SIGTERM)
    try:
        d.wait(timeout=20)
    except subprocess.TimeoutExpired:
        d.kill()
        d.wait()


def wait_for(pred, timeout=30.0, what="condition"):
    t_end = time.monotonic() + timeout
    while time.monotonic() < t_end:
        if pred():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out after {timeout:g} s waiting for {what}")


def wait_ready(spool, timeout=10.0):
    """Block until rigd's ensure_layout() has created the spool directories."""
    wait_for(lambda: (spool / "queue").is_dir(), timeout, "rigd spool layout")


def contents(path):
    """Text of path, or "" if it was never created -- keeps the real assert visible."""
    return path.read_text() if path.exists() else ""


def measurement(max_duration_s=10, timeout_s=30, **extra):
    vals = dict(max_duration_s=max_duration_s, timeout_s=timeout_s, **extra)
    return "\n".join(f"{k} = {v!r}" for k, v in vals.items())


def bundle(spool, name="b", **ms):
    b = spool / "staging" / "leo" / name
    b.mkdir(parents=True)
    (b / "manifest.toml").write_text(MANIFEST.format(measurement=measurement(**ms)))
    (b / "fw.elf").write_bytes(b"\x7fELF")
    return b


def submit(env, b):
    r = rigctl(env, "submit", str(b))
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def wait_finished(spool, jid, state, timeout=30.0):
    wait_for(lambda: (spool / state / jid).is_dir(), timeout, f"{jid} in {state}/")
    return spool / state / jid


def rig_jobs(spool):
    """Job dirs still under running/<rig>/ -- empty means the rig is free."""
    d = spool / "running" / RIG
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


def meta_of(job_dir):
    return tomllib.loads((job_dir / "results" / "meta.toml").read_text())


def assert_generic_results(job_dir):
    """channels.csv + meta speak the generic signal names, all eight, consistently."""
    rows = read_channels_csv(job_dir / "results" / "channels.csv")
    assert [r["signal"] for r in rows] == SIGNALS + ["total"]
    assert {r["schema"] for r in rows} == {SCHEMA}
    meta = meta_of(job_dir)
    assert set(meta["signals"]) == set(SIGNALS)
    driven_csv = {r["signal"]: r["driven"] == "yes" for r in rows if r["signal"] != "total"}
    assert driven_csv == {k: v["driven"] for k, v in meta["signals"].items()}
    assert rows[-1]["e_high_total_uJ"] != ""            # total row always filled (§8.1)
    return rows, meta


def test_generic_job_ends_by_end_request(world):
    tmp, spool, env, _ = world
    d = start_rigd(env)
    try:
        wait_ready(spool)
        jid = submit(env, bundle(spool, max_duration_s=10, timeout_s=30))
        job = wait_finished(spool, jid, "done")
        rows, meta = assert_generic_results(job)
        assert meta["end_reason"] == "end"
        assert meta["job_status"] == "ok"
        assert meta["start_mode"] == "uart"
        assert meta["backend"] == "fake"
        assert 0 < meta["duration_s"] < 10
        actions = [e["action"] for e in meta["events"]]
        assert "start" in actions and "end" in actions
        assert actions.index("start") < actions.index("end")
        assert (job / "results" / "uart.csv").is_file()
        assert rigctl(env, "status", jid).stdout.startswith("done")
        r = rigctl(env, "check", jid)
        assert r.returncode == 0, r.stdout + r.stderr
        assert f"off {RIG}" in contents(tmp / "off.log")
        assert rig_jobs(spool) == []
    finally:
        stop_rigd(d)


def test_no_end_ends_by_max_duration(world):
    tmp, spool, env, _ = world
    set_mode(tmp, "no-end")
    d = start_rigd(env)
    try:
        wait_ready(spool)
        jid = submit(env, bundle(spool, max_duration_s=1.0, timeout_s=30))
        job = wait_finished(spool, jid, "done")
        rows, meta = assert_generic_results(job)
        assert meta["end_reason"] == "max_duration"
        assert meta["job_status"] == "ok"
        assert not meta.get("ended_by_wall_clock", False)
        # The max_duration_s end is sample-exact (§5.1): 1.0 s = 100 000 samples.
        assert meta["duration_s"] == pytest.approx(1.0, abs=1e-5)
        cur, bits, _ = open_trace(job / "results")
        assert len(cur) == len(bits) == 100_000
        assert rows[-1]["t_high_total_us"] == pytest.approx(1_000_000.0)
        r = rigctl(env, "check", jid)
        assert r.returncode == 0, r.stdout + r.stderr
        assert f"off {RIG}" in contents(tmp / "off.log")
        assert rig_jobs(spool) == []
    finally:
        stop_rigd(d)


def test_no_start_fails_within_timeout_then_rig_runs_next_job(world):
    tmp, spool, env, hook_out = world
    set_mode(tmp, "no-start")
    timeout_s = 2
    d = start_rigd(env)
    try:
        wait_ready(spool)
        t_submit = time.monotonic()
        jid = submit(env, bundle(spool, "nostart", max_duration_s=10, timeout_s=timeout_s))
        job = wait_finished(spool, jid, "failed", timeout=timeout_s + 10)
        # Ended by rig-run's own deadline, not rigd's watchdog (timeout_s + 60 s):
        # small bounded overhead = interpreter start, claim poll, cleanup.
        assert time.monotonic() - t_submit < timeout_s + 6
        assert f"no measurement start within timeout_s={timeout_s}" in \
            contents(job / "results" / "run.log")
        meta = meta_of(job)
        assert meta["end_reason"] == "error"
        assert meta["job_status"] == "error"
        assert (job / "results" / "uart.csv").is_file()        # kept for diagnosis (§1)
        assert "boot," in contents(job / "results" / "uart.csv")
        assert f"off {RIG}" in contents(tmp / "off.log")
        assert rig_jobs(spool) == []
        wait_for(lambda: f"failures {RIG}" in contents(hook_out), 5.0,
                 "failure notification")                      # fail_streak = 1

        # Same rigd, same rig: the next job is claimed and runs to done.
        set_mode(tmp, "ok")
        jid2 = submit(env, bundle(spool, "next", max_duration_s=10, timeout_s=30))
        job2 = wait_finished(spool, jid2, "done")
        assert meta_of(job2)["end_reason"] == "end"
        assert rig_jobs(spool) == []
    finally:
        stop_rigd(d)


def test_cancel_mid_measure(world):
    tmp, spool, env, _ = world
    set_mode(tmp, "no-end")
    d = start_rigd(env)
    try:
        wait_ready(spool)
        jid = submit(env, bundle(spool, max_duration_s=60, timeout_s=30))
        res = spool / "running" / RIG / jid / "results"
        wait_for(lambda: (res / ".measuring").is_file(), 30.0, "measurement start")
        # >= 32k float32 samples on disk: the partial trace below is non-trivial.
        cur_file = res / TRACE_FILES[0]
        wait_for(lambda: cur_file.is_file() and cur_file.stat().st_size > 128 * 1024,
                 10.0, "trace data")
        (tmp / "off.log").write_text("")      # every 'off' from here on is the cancel's
        r = rigctl(env, "cancel", jid)
        assert r.returncode == 0, r.stderr
        assert "cancel requested" in r.stdout
        job = wait_finished(spool, jid, "failed", timeout=20)
        assert "canceled" in contents(job / "error.txt")
        meta = meta_of(job)
        # rig-run handled SIGTERM itself; a SIGKILL would have left "incomplete".
        assert meta["end_reason"] == "canceled"
        assert meta["job_status"] == "canceled"
        assert f"off {RIG}" in contents(tmp / "off.log")
        cur, bits, _ = open_trace(job / "results")
        assert len(cur) == len(bits) > 0
        assert rig_jobs(spool) == []
        assert rigctl(env, "status", jid).stdout.startswith("failed")
    finally:
        stop_rigd(d)


@pytest.mark.parametrize("extra, hint", [
    ({"repeats": 2, "seconds_per_repeat": 2.0}, "one span per job; set max_duration_s"),
    ({"n_steps": 10}, "analysis profiles were removed; the rig is generic"),
    ({"profile": "none"}, "analysis profiles were removed; the rig is generic"),
])
def test_submit_refuses_old_manifest(world, extra, hint):
    tmp, spool, env, _ = world
    b = spool / "staging" / "leo" / "old"
    b.mkdir(parents=True)
    if "repeats" in extra:
        # The pre-0.5 format verbatim: no max_duration_s at all. The rejected
        # key must win over "missing max_duration_s" (spec §3: name the replacement).
        ms = "\n".join(f"{k} = {v!r}" for k, v in dict(timeout_s=60, **extra).items())
    else:
        ms = measurement(max_duration_s=10, timeout_s=60, **extra)
    (b / "manifest.toml").write_text(MANIFEST.format(measurement=ms))
    (b / "fw.elf").write_bytes(b"\x7fELF")
    r = rigctl(env, "submit", str(b))           # validate_bundle refuses before the spool
    assert r.returncode == 2
    assert r.stderr.startswith("submit refused:")
    assert hint in r.stderr
    assert b.is_dir() and not (b / "job.toml").exists()       # bundle untouched
    assert list((spool / "queue").glob("*")) == []


def test_full_chain_health_notify(world):
    tmp, spool, env, hook_out = world
    env = dict(env, RIG_FAKE_MODE="unhealthy")
    d = start_rigd(env)
    try:
        wait_ready(spool)
        jid = submit(env, bundle(spool))
        # Genuine wall-clock wait: the startup health sweep plus at least one
        # health_retry_s (0.3 s) retry must have come and gone by now.
        time.sleep(1.0)
        assert rigctl(env, "status", jid).stdout.startswith("queued")
        # Exactly once thanks to _healthy's `last is None` gate in rigd -- the
        # Notifier does not debounce it, transition events use a unique key.
        assert contents(hook_out).count(f"unhealthy {RIG}") == 1
    finally:
        stop_rigd(d)
```

- [ ] **Step 3: Run the rewritten file**

Run: `uv run pytest tests/test_e2e_fake.py -v --durations=0`

Expected: 8 passed (5 tests, one of them parametrized ×3), total wall time well under 60 s. Rough figures: about 3–6 s per rigd test and under 1 s per refused submit.

If a test fails, find the root cause in the owning task. Do not weaken an assertion:

| Failing assertion | Owning task |
|---|---|
| `submit refused` hint text, or the old format not refused first | Task 1 (`parse_manifest`: check rejected keys before mandatory ones) |
| `channels.csv` signal order/schema, or the `driven` mismatch between CSV and meta | Task 5 (`analyze_trace`) / Task 7 (meta `signals` table) |
| fake never emits `!rig,start`/`!rig,end`, wrong mode behaviour, missing `off rig-f` | Task 6 (`rig/fake.py`) |
| `end_reason`, `job_status`, `duration_s`, `events`, `.measuring`, run.log text, cancel not `canceled` | Task 7 (`rig/run.py`) |
| job not leaving `running/`, missing `canceled` in error.txt, next job not claimed, no `off` after cancel | Task 8 (`rig/daemon.py`) |
| `rigctl check` rc ≠ 0 on a done fake job | Task 9 (`rigctl check` generic verdict) |

- [ ] **Step 4: Run the full suite**

Run: `uv run pytest -q`

Expected: everything passes except the known pre-existing failure `tests/test_version.py::test_describe_uses_git_describe_when_present`.

- [ ] **Step 5: Commit**

```bash
git add tests/test_e2e_fake.py
git commit -m "$(cat <<'EOF'
test(e2e): generic job through rigd with the fake: end and max_duration paths, no-start timeout and rig reuse, cancel mid-measure, old manifest refused

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
EOF
)"
```

**Notes for reviewer:**
- **Mode-file wrapper.** The tests set rigd's `rig_run` to an `sh -c` wrapper so the fake mode can change per job under one rigd. This assumes rigd still runs `cfg.rig_run + [--rig, …, job_dir]` with `start_new_session=True`. Because of the `exec`, rigd's `killpg(SIGTERM)` reaches the Python rig-run directly. If Task 8 signals only the pid and not the process group, the `exec` still makes the cancel work.
- **What the tests expect from the fake (Task 6):**
  - `ok` emits `end` well within 10 s of `start`. `duration_s` is checked only as `0 < d < 10`.
  - `no-start` emits a banner (asserted through `boot,` in uart.csv).
  - `RIG_RUN_FAST` does not change the sample rate. The `no-end` test relies on exactly 100 000 samples for `max_duration_s = 1.0`.
  - `RIG_FAKE_OFF_LOG` keeps the line format `off <rig_id>`.
- **Unverified meta key names.** The test uses the spec §8.2 names: `events[].action`, `signals.<name>.driven` (bool), `ended_by_wall_clock`. The key holding the error message is not named in the spec, so the `no-start` timeout text is checked in `run.log` instead. rigd's `error.txt` says only `rig-run exit 1` unless Task 8 changes that.
- **Old-manifest precedence.** The `repeats` case uses the real pre-0.5 manifest, which has no `max_duration_s`. It requires Task 1 to report the rejected key before "missing max_duration_s". Spec §3 implies this, but the test pins it down.
- **Timing.** The `no-start` upper bound is `timeout_s + 6 s`, measured from submit. It separates rig-run's deadline from rigd's watchdog (`timeout_s + 60`). On a heavily loaded CI machine Python start-up could eat into the margin. There is no lower bound because `RIG_RUN_FAST` might scale rig-run's waits.
- **Dropped scenarios:**
  - The old rigd-watchdog `hang` scenario is gone. Waiting out `START_GRACE_S = 60` breaks the < 60 s budget, so Task 8's unit tests (fake clock) must cover the two-stage watchdog.
  - The old `batch=8` test is deleted together with the training model.

---

### Task 12: Rename, paths, installer migration, client

Spec: §2 (Name, Paths), §9 (registry: `selftest_e_step_uJ` rejected), §11.2, §11.3, §11.4. Read them before you start. **Depends on Task 9.** Task 9 makes `load_registry` reject `selftest_e_step_uJ`, and that is the reason this task needs a registry migration.

**Files:**
- Modify: `pyproject.toml`, `rig/__init__.py`, `uv.lock` (regenerated by `uv lock`; this also commits the uv.lock change that was already in the working tree), `rig/config.py`
- Rename: `deploy/odt-rig.sh` → `deploy/hil-energy-rig.sh` (`git mv`, new content)
- Rename: `udev/70-odt-rig.rules` → `udev/70-hil-energy-rig.rules` (`git mv`, comments without the old name)
- Modify: `deploy/install.sh` (full new content), `deploy/rig-telegram`, `deploy/rig-version-check`, `deploy/rigd.toml.example` (full new content), `deploy/systemd/rigd.service` (exact line replacements only), `deploy/systemd/rig-notify@.service`, `deploy/systemd/rig-version-check.service`, `deploy/systemd/rig-version-check.timer`
- Modify: `client/rig-remote` (exact replacements), `client/rig.env.example` (full new content)
- Create: `deploy/migrate_registry.py` (registry migration, stdlib only, run by `install.sh` stage 2 with the new venv's interpreter)
- Create test: `tests/test_install.py`
- Modify tests: `tests/test_rig_remote.py`, `tests/test_config.py`, `tests/test_version.py`
- Checked, no change needed: `deploy/add-rig-user.sh` and `deploy/rig-mail` (neither names an old path). `deploy/rigs.toml.example` belongs to Task 9 (bands removed there).

**Interfaces:**
- Consumes: `rig.registry.parse_registry(text) -> Registry` and `rig.config.load_config()` / `Config.registry`, both unchanged in signature. After Task 9, `parse_registry` raises `RegistryError` on `selftest_e_step_uJ`. The global constraints are binding: distribution `hil-energy-rig` at `0.5.0`, paths `/opt/hil-energy-rig`, `/etc/hil-energy-rig`, `~/.config/hil-energy-rig/rig.env`, and `REPO=git@github.com:es-ude/odt-energy-rig.git` stays unchanged.
- Produces:
  - `rig.config.DEFAULT_CONFIG = "/etc/hil-energy-rig/rigd.toml"`
  - `deploy/install.sh`, which can be sourced when `RIG_INSTALL_LIB=1`. Sourcing it defines:
    - `DEST`, `CONF`, `REGISTRY`, `REPO`, `OLD_DEST`, `OLD_CONF`, `OLD_FILES`, `HERE` (the resolved directory of the script)
    - `install_stage STAGE SCRIPT DEST`, which prints `1` or `2`
    - `migrate_old_install ROOT`
    - `migrate_registry ROOT PYTHON`, which runs `PYTHON -I "$HERE/migrate_registry.py" "$ROOT$REGISTRY"` when that file exists and returns the script's exit status

    ROOT is a path prefix: `""` in production, a tmp dir in tests. PYTHON is `"$DEST/.venv/bin/python"` in production, the test venv's `sys.executable` in tests.
  - `deploy/migrate_registry.py RIGS_TOML` (stdlib only, runs under `python -I`): exit 0 when it commented out every `selftest_e_step_uJ` statement or found none (silent then), exit 1 with the reason on stderr and the file untouched, exit 2 on a usage error. Module-level `KEY`, `PREFIX = "# removed in v0.5.0, recalibrate: "`, `comment_out(text) -> (text, n)`, `migrate(path, today) -> (backup | None, n)`.
  - `client/rig-remote` top-level variables `DEFAULT_RIGCTL`, `OLD_CONF_DIR`, `OLD_DEST`. The tests read the old names from the script, so the old names appear only in migration code (spec §11.4).

---

- [ ] **Step 1: Write the failing tests for distribution name, lock and config default**

Append to `tests/test_version.py`, after `test_pyproject_version_matches_package`:

```python
def test_distribution_name_and_description():
    import tomllib
    from pathlib import Path
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]
    assert project["name"] == "hil-energy-rig"
    assert project["description"] == ("Host-side spooler and executor for a hardware-in-the-loop "
                                      "energy and latency rig")


def test_uv_lock_matches_pyproject():
    # A forgotten `uv lock` after a rename or version bump leaves the old entry here.
    import tomllib
    from pathlib import Path
    root = Path(__file__).parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    lock = tomllib.loads((root / "uv.lock").read_text())
    own = [p for p in lock["package"] if p.get("source") == {"editable": "."}]
    assert [(p["name"], p["version"]) for p in own] == [(project["name"], project["version"])]
```

In `tests/test_config.py`, replace the import line `from rig.config import ConfigError, load_config, parse_config` with:

```python
from rig import config
from rig.config import ConfigError, load_config, parse_config
```

Then append:

```python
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
```

- [ ] **Step 2: Run them and confirm the expected failures**

Run: `uv run pytest -q tests/test_version.py tests/test_config.py`

Expected:
- FAIL `test_distribution_name_and_description`: `'odt-energy-rig' == 'hil-energy-rig'`.
- FAIL `test_default_config_path`: `'/etc/odt-rig/rigd.toml' == '/etc/hil-energy-rig/rigd.toml'`.
- PASS `test_uv_lock_matches_pyproject` for now, because lock and pyproject both still carry the old name. It guards Step 3.
- PASS `test_load_without_env_uses_the_default` and `test_missing_default_names_the_path`, because they patch the constant.
- The known pre-existing failure `test_describe_uses_git_describe_when_present` also shows up. Ignore it.

- [ ] **Step 3: Rename the distribution, bump the version, regenerate the lock, change the config default**

`pyproject.toml`: replace these three lines:

```toml
name = "odt-energy-rig"
version = "0.4.1"
description = "Host-side spooler and executor for the OnDeviceTraining HIL energy rig"
```

with:

```toml
name = "hil-energy-rig"
version = "0.5.0"
description = "Host-side spooler and executor for a hardware-in-the-loop energy and latency rig"
```

`rig/__init__.py`, whole file:

```python
__version__ = "0.5.0"
```

Run: `uv run pytest -q tests/test_version.py::test_uv_lock_matches_pyproject`

Expected: FAIL with `[('odt-energy-rig', '0.4.1')] == [('hil-energy-rig', '0.5.0')]`. This shows the guard works. `uv run` may already re-lock on its own; if the test passes here, continue.

Run: `uv lock`

Expected output includes `Added hil-energy-rig v0.5.0` and `Removed odt-energy-rig v0.4.1`. Then run `grep -n -A1 'name = "hil-energy-rig"' uv.lock`; the next line should show `version = "0.5.0"`.

`rig/config.py`: replace

```python
DEFAULT_CONFIG = "/etc/odt-rig/rigd.toml"
```

with

```python
DEFAULT_CONFIG = "/etc/hil-energy-rig/rigd.toml"
```

- [ ] **Step 4: Run the Step 1 tests and confirm they pass**

Run: `uv run pytest -q tests/test_version.py tests/test_config.py`

Expected: everything passes except the known pre-existing `test_describe_uses_git_describe_when_present`.

- [ ] **Step 5: Write the failing installer and deploy-file tests**

Create `tests/test_install.py`:

```python
"""deploy/install.sh: the stage gate and the one-time migration (spec §11.3).

The script is sourced with RIG_INSTALL_LIB=1, which defines the functions and
returns before the root check; nothing here runs stage 1 (it would clone into
the real DEST) or needs root. Old names are read from the script itself, so
they stay in the migration code only (spec §11.4).
"""
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tomllib

import pytest

ROOT = pathlib.Path(__file__).parents[1]
INSTALL = ROOT / "deploy" / "install.sh"
MIGRATE = ROOT / "deploy" / "migrate_registry.py"
# /bin/bash on macOS is bash 3.2; the functions stay in that subset.
BASH = os.environ.get("RIG_TEST_BASH") or ("/bin/bash" if os.path.exists("/bin/bash") else "bash")


def lib(snippet: str, *args: str) -> subprocess.CompletedProcess:
    """Run `snippet` in bash after sourcing install.sh (definitions only); args are $1..."""
    return subprocess.run([BASH, "-c", f'RIG_INSTALL_LIB=1 . "$0"; {snippet}', str(INSTALL), *args],
                          capture_output=True, text=True, timeout=30)


def var(name: str) -> str:
    r = lib(f'printf "%s" "${name}"')
    assert r.returncode == 0, r.stderr
    return r.stdout


def stage(env: str, script: pathlib.Path, dest: pathlib.Path) -> str:
    r = lib('install_stage "$1" "$2" "$3"', env, str(script), str(dest))
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_constants():
    assert var("DEST") == "/opt/hil-energy-rig"
    assert var("CONF") == "/etc/hil-energy-rig"
    assert var("REGISTRY") == "/srv/rig/registry/rigs.toml"
    assert var("REPO") == "git@github.com:es-ude/odt-energy-rig.git"     # repo not renamed
    assert var("OLD_DEST") not in ("", var("DEST"))
    assert var("OLD_CONF") not in ("", var("CONF"))


def test_sourcing_stops_before_the_root_check():
    r = lib("echo sourced")
    assert r.returncode == 0 and r.stdout == "sourced\n" and "run as root" not in r.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="the root check passes as root")
def test_running_it_still_needs_root():
    r = subprocess.run([BASH, str(INSTALL)], capture_output=True, text=True, timeout=30,
                       env={k: v for k, v in os.environ.items() if k != "RIG_INSTALL_LIB"})
    assert r.returncode == 1 and "run as root" in r.stderr


@pytest.fixture
def trees(tmp_path):
    """New and old checkouts, each with deploy/install.sh."""
    new, old = tmp_path / "opt" / "new", tmp_path / "opt" / "old"
    for d in (new, old):
        (d / "deploy").mkdir(parents=True)
        (d / "deploy" / "install.sh").write_text("#!/bin/bash\n")
    return new, old


def test_gate_stage2_only_from_the_new_dest(trees):
    new, old = trees
    assert stage("2", new / "deploy" / "install.sh", new) == "2"
    assert stage("", new / "deploy" / "install.sh", new) == "1"
    assert stage("1", new / "deploy" / "install.sh", new) == "1"


def test_gate_handover_from_an_old_install_lands_in_stage1(trees):
    # An installer before v0.5.0 execs the new script from its own DEST with
    # RIG_INSTALL_STAGE=2: stage 1 must run (clone into the new DEST, re-exec).
    new, old = trees
    assert stage("2", old / "deploy" / "install.sh", new) == "1"


def test_gate_resolves_symlinks_on_both_sides(trees, tmp_path):
    new, _ = trees
    (tmp_path / "opt-link").symlink_to(tmp_path / "opt")
    linked = tmp_path / "opt-link" / "new"
    assert stage("2", new / "deploy" / "install.sh", linked) == "2"
    assert stage("2", linked / "deploy" / "install.sh", new) == "2"
    # rig-install is a symlink in /usr/local/bin: its dirname is not DEST/deploy,
    # so it starts in stage 1 (which is what an unset RIG_INSTALL_STAGE does anyway).
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "rig-install").symlink_to(new / "deploy" / "install.sh")
    assert stage("2", tmp_path / "bin" / "rig-install", new) == "1"


def test_gate_missing_dest_is_stage1(trees, tmp_path):
    new, _ = trees
    assert stage("2", new / "deploy" / "install.sh", tmp_path / "nowhere") == "1"


def test_script_order_gate_migrations_config_check_restart():
    text = INSTALL.read_text()
    assert 'install_stage "${RIG_INSTALL_STAGE:-}" "$0" "$DEST")" != 2 ]' in text
    assert 'RIG_INSTALL_STAGE=2 exec bash "$DEST/deploy/install.sh" "$REF"' in text
    order = [text.index(s) for s in (
        'install_stage "${RIG_INSTALL_STAGE:-}"',
        'migrate_old_install ""',
        'step "config (existing',
        '"$UV" sync --no-dev',
        'migrate_registry "" "$DEST/.venv/bin/python" || {',   # needs the new venv; stops on failure
        'load_registry(load_config().registry)',      # the config check with the new venv
        'step "systemd',                               # units swapped only after it passed
        "systemctl restart rigd",
    )]
    assert order == sorted(order)
    assert 'ln -sfn "$DEST/deploy/install.sh" /usr/local/bin/rig-install' in text
    assert 'ln -sfn "$DEST/.venv/bin/rigctl" /usr/local/bin/rigctl' in text
    assert 'install -m 644 "$SRC/udev/70-hil-energy-rig.rules"' in text
    assert 'install -m 644 "$SRC/deploy/hil-energy-rig.sh" /etc/profile.d/hil-energy-rig.sh' in text


def test_bash_syntax():
    r = subprocess.run([BASH, "-n", str(INSTALL)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_shellcheck_clean():
    if not shutil.which("shellcheck"):
        pytest.skip("shellcheck not installed")
    r = subprocess.run(["shellcheck", "-s", "bash", "-S", "warning", str(INSTALL)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


# --- migration ------------------------------------------------------------------

@pytest.fixture
def old_root(tmp_path):
    """A filesystem root with an install from before v0.5.0."""
    root = tmp_path / "root"
    old_conf = root / var("OLD_CONF").lstrip("/")
    old_conf.mkdir(parents=True)
    old_dest = var("OLD_DEST")
    (old_conf / "rigd.toml").write_text(
        f'spool = "/srv/rig/spool"\nnotify_hook = "/usr/local/bin/rig-telegram 4711"\n'
        f'rig_run = ["{old_dest}/.venv/bin/rig-run"]\n')
    (old_conf / "rigd.toml").chmod(0o644)
    (old_conf / "telegram.token").write_text("123:abc\n")
    (old_conf / "telegram.token").chmod(0o640)
    (old_conf / "install.env").write_text(f"ADMIN=leo\nDEST={old_dest}\nREF=v0.4.1\n")
    for f in var("OLD_FILES").split():
        p = root / f.lstrip("/")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("old\n")
    (root / old_dest.lstrip("/") / ".venv").mkdir(parents=True)
    return root


def migrate(root: pathlib.Path) -> subprocess.CompletedProcess:
    r = lib('migrate_old_install "$1"', str(root))
    assert r.returncode == 0, r.stderr
    return r


def test_migration_copies_config_and_token(old_root):
    r = migrate(old_root)
    conf = old_root / "etc" / "hil-energy-rig"
    toml = (conf / "rigd.toml").read_text()
    assert 'rig_run = ["/opt/hil-energy-rig/.venv/bin/rig-run"]' in toml
    assert var("OLD_DEST") not in toml
    assert 'notify_hook = "/usr/local/bin/rig-telegram 4711"' in toml
    assert (conf / "rigd.toml").stat().st_mode & 0o777 == 0o644
    assert (conf / "telegram.token").read_text() == "123:abc\n"
    assert (conf / "telegram.token").stat().st_mode & 0o777 == 0o640   # owner: only as root, untested
    assert not (conf / "install.env").exists()       # written fresh by the installer, not copied
    assert not list(conf.glob("*.tmp"))
    assert "copied" in r.stdout and "remove it by hand" in r.stdout


def test_migration_removes_old_profile_and_udev_files(old_root):
    r = migrate(old_root)
    for f in var("OLD_FILES").split():
        assert not (old_root / f.lstrip("/")).exists(), f
        assert f"removed {f}" in r.stdout


def test_migration_leaves_the_old_install_in_place(old_root):
    old_conf = old_root / var("OLD_CONF").lstrip("/")
    before = (old_conf / "rigd.toml").read_text()
    migrate(old_root)
    assert (old_conf / "rigd.toml").read_text() == before
    assert (old_conf / "telegram.token").exists()
    assert (old_root / var("OLD_DEST").lstrip("/") / ".venv").is_dir()


def test_migration_is_idempotent_and_keeps_later_edits(old_root):
    migrate(old_root)
    new = old_root / "etc" / "hil-energy-rig" / "rigd.toml"
    new.write_text(new.read_text() + "poll_s = 1.0\n")      # the admin edits the new file
    r = migrate(old_root)
    assert "poll_s = 1.0" in new.read_text()
    assert "copied" not in r.stdout and "removed" not in r.stdout


def test_migration_never_overwrites_existing_new_files(old_root):
    conf = old_root / "etc" / "hil-energy-rig"
    conf.mkdir(parents=True)
    (conf / "rigd.toml").write_text('spool = "/elsewhere"\n')
    r = migrate(old_root)
    assert (conf / "rigd.toml").read_text() == 'spool = "/elsewhere"\n'
    assert (conf / "telegram.token").read_text() == "123:abc\n"       # this one was missing
    assert re.search(r"copied \S+/telegram\.token", r.stdout)
    assert not re.search(r"copied \S+/rigd\.toml", r.stdout)


def test_migration_on_a_fresh_host_is_quiet(tmp_path):
    r = migrate(tmp_path)
    assert r.stdout == ""
    assert (tmp_path / "etc" / "hil-energy-rig").is_dir()


# --- registry migration (selftest_e_step_uJ is rejected from v0.5.0 on) -----------

PREFIX = "# removed in v0.5.0, recalibrate: "

OLD_REGISTRY = """\
# selftest_e_step_uJ stammt aus den ersten rigctl-selftest-Laeufen je Rig
[rig-a]
dut          = "rp2040"
probe_serial = "P1"
ppk2_serial  = "K1"
wiring       = 1
logic_map    = { d0 = "GP2", d7 = "GP9" }
# rigctl selftest: E_step median must fall in this band.
selftest_e_step_uJ = [404.0, 422.0]
selftest_spread_pct = 0.5

[rig-b]
dut          = "rp2350"
probe_serial = "P2"
ppk2_serial  = "K2"
wiring       = 1
  selftest_e_step_uJ=[
    293.0,
    303.0,
  ]
selftest_spread_pct = 0.2
"""


@pytest.fixture
def registry(tmp_path):
    p = tmp_path / var("REGISTRY").lstrip("/")
    p.parent.mkdir(parents=True)
    p.write_text(OLD_REGISTRY)
    p.chmod(0o644)
    return p


def migrate_reg(root: pathlib.Path) -> subprocess.CompletedProcess:
    # install.sh passes "$DEST/.venv/bin/python"; the test venv's interpreter stands in for it.
    r = lib('migrate_registry "$1" "$2"', str(root), sys.executable)
    assert r.returncode == 0, r.stderr
    return r


def migrate_file(path: pathlib.Path) -> subprocess.CompletedProcess:
    """deploy/migrate_registry.py on one file, the way migrate_registry runs it."""
    return subprocess.run([sys.executable, "-I", str(MIGRATE), str(path)],
                          capture_output=True, text=True, timeout=30)


def commented(old: str, new: str) -> list[int]:
    """0-based numbers of the lines that got the prefix; every other line must be unchanged."""
    a, b = old.split("\n"), new.split("\n")
    assert len(a) == len(b)
    assert all(y in (x, PREFIX + x) for x, y in zip(a, b))
    return [i for i, (x, y) in enumerate(zip(a, b)) if x != y]


def test_registry_bands_are_commented_out(tmp_path, registry):
    r = migrate_reg(tmp_path)
    text = registry.read_text()
    data = tomllib.loads(text)                         # still valid TOML, multi-line array included
    assert "selftest_e_step_uJ" not in data["rig-a"] and "selftest_e_step_uJ" not in data["rig-b"]
    assert data["rig-a"]["selftest_spread_pct"] == 0.5 and data["rig-b"]["selftest_spread_pct"] == 0.2
    assert data["rig-a"]["logic_map"] == {"d0": "GP2", "d7": "GP9"}
    assert PREFIX + "selftest_e_step_uJ = [404.0, 422.0]\n" in text
    for line in ("  selftest_e_step_uJ=[", "    293.0,", "    303.0,", "  ]"):
        assert f"{PREFIX}{line}\n" in text                # old numbers stay readable
    assert registry.stat().st_mode & 0o777 == 0o644
    assert not list(registry.parent.glob("*.tmp"))
    (backup,) = registry.parent.glob("rigs.toml.bak-*")
    assert backup.read_text() == OLD_REGISTRY
    assert "commented out 2 selftest_e_step_uJ band(s)" in r.stdout and backup.name in r.stdout
    assert "rigctl selftest" in r.stdout and "selftest_e_frame_uJ" in r.stdout


def test_registry_migration_keeps_every_other_line(tmp_path, registry):
    migrate_reg(tmp_path)
    assert commented(OLD_REGISTRY, registry.read_text()) == [8, 16, 17, 18, 19]


def test_registry_migration_is_idempotent(tmp_path, registry):
    migrate_reg(tmp_path)
    once = registry.read_text()
    r = migrate_reg(tmp_path)
    assert registry.read_text() == once and r.stdout == "" and r.stderr == ""
    assert len(list(registry.parent.glob("rigs.toml.bak-*"))) == 1     # no second backup


def test_registry_without_bands_or_missing_is_left_alone(tmp_path):
    assert migrate_reg(tmp_path).stdout == ""         # fresh host: the config step installs it later
    p = tmp_path / var("REGISTRY").lstrip("/")
    p.parent.mkdir(parents=True)
    clean = "[rig-a]\ndut = \"rp2040\"\n# selftest_e_step_uJ = [1.0, 2.0]\nselftest_e_frame_uJ = [1.0, 2.0]\n"
    p.write_text(clean)
    assert migrate_reg(tmp_path).stdout == ""
    assert p.read_text() == clean
    assert [q.name for q in p.parent.iterdir()] == ["rigs.toml"]


def test_migrated_registry_loads_with_the_new_code(tmp_path, registry):
    # The point of the migration: rigd's load_registry must accept the result
    # (Task 9 rejects selftest_e_step_uJ, so without the migration this raises).
    from rig.registry import RegistryError, parse_registry
    with pytest.raises(RegistryError, match="selftest_e_frame_uJ"):
        parse_registry(OLD_REGISTRY)
    migrate_reg(tmp_path)
    reg = parse_registry(registry.read_text())
    assert sorted(reg.rigs) == ["rig-a", "rig-b"]


def test_single_line_array_with_brackets_in_its_comment(tmp_path):
    p = tmp_path / "rigs.toml"
    old = ('[rig-a]\ndut = "rp2040"\n'
           'selftest_e_step_uJ = [404.0, 422.0]   # warm median 414, band [404, 422]\n'
           'selftest_spread_pct = 0.5\n')
    p.write_text(old)
    r = migrate_file(p)
    assert r.returncode == 0, r.stderr
    assert commented(old, p.read_text()) == [2]
    assert tomllib.loads(p.read_text()) == {"rig-a": {"dut": "rp2040", "selftest_spread_pct": 0.5}}


def test_multi_line_array_with_brackets_in_comments(tmp_path):
    # A line-based "ends at the first ]" rule stops in the first comment and
    # leaves `404.0,` behind as broken TOML.
    p = tmp_path / "rigs.toml"
    old = ("[rig-a]\n"
           "selftest_e_step_uJ = [   # was [400.0, 420.0] before 2026-09-15\n"
           "    404.0,   # cold ]\n"
           "    # [x, y] = [cold, warm]\n"
           "    422.0,\n"
           "]  # end [\n"
           "selftest_spread_pct = 0.5\n")
    p.write_text(old)
    r = migrate_file(p)
    assert r.returncode == 0, r.stderr
    assert commented(old, p.read_text()) == [1, 2, 3, 4, 5]
    assert tomllib.loads(p.read_text()) == {"rig-a": {"selftest_spread_pct": 0.5}}


def test_brackets_in_strings_and_a_look_alike_inside_a_string(tmp_path):
    p = tmp_path / "rigs.toml"
    old = ('[rig-a]\n'
           'notes = "band ] closed [ here"\n'
           'selftest_e_step_uJ = [\n'
           "    'x]',\n"
           '    "y]\\"[",\n'
           '    404.0,\n'
           ']\n'
           'info = """\n'
           'selftest_e_step_uJ = [1.0, 2.0]\n'
           ']"""\n'
           "selftest_spread_pct = 0.5\n")
    p.write_text(old)
    r = migrate_file(p)
    assert r.returncode == 0, r.stderr
    assert commented(old, p.read_text()) == [2, 3, 4, 5, 6]     # the string body stays as it is
    rig = tomllib.loads(p.read_text())["rig-a"]
    assert rig == {"notes": "band ] closed [ here",
                   "info": "selftest_e_step_uJ = [1.0, 2.0]\n]", "selftest_spread_pct": 0.5}


def test_crlf_line_endings_survive(tmp_path):
    p = tmp_path / "rigs.toml"
    old = '[rig-a]\r\nselftest_e_step_uJ = [\r\n  1.0,\r\n  2.0,\r\n]\r\nwiring = 1\r\n'
    p.write_bytes(old.encode())
    assert migrate_file(p).returncode == 0
    assert commented(old, p.read_bytes().decode()) == [1, 2, 3, 4]    # read_text() would drop the \r


@pytest.mark.parametrize("text, reason", [
    # inline table and dotted key: not a plain assignment line, so the admin edits it
    ('[rigs]\nrig-a = { dut = "rp2040", selftest_e_step_uJ = [1.0, 2.0] }\n', "by hand"),
    ('[rig-a]\nlimits.selftest_e_step_uJ = [1.0, 2.0]\n', "by hand"),
    ('[rig-a]\nselftest_e_step_uJ = [1.0,\n', "not valid TOML"),
])
def test_failure_leaves_the_file_untouched(tmp_path, text, reason):
    p = tmp_path / var("REGISTRY").lstrip("/")
    p.parent.mkdir(parents=True)
    p.write_text(text)
    p.chmod(0o640)
    r = lib('migrate_registry "$1" "$2" || { echo "stopped with $?"; exit 1; }; echo "went on"',
            str(tmp_path), sys.executable)
    assert r.returncode == 1 and r.stdout == "stopped with 1\n"   # install.sh stops here
    assert reason in r.stderr and f"{p} is unchanged" in r.stderr
    assert p.read_text() == text and p.stat().st_mode & 0o777 == 0o640
    assert [q.name for q in p.parent.iterdir()] == ["rigs.toml"]   # no backup, no temp file


# --- the files the installer deploys ------------------------------------------------

NEW_PATH_FILES = [
    "deploy/hil-energy-rig.sh", "deploy/rig-telegram", "deploy/rig-version-check",
    "deploy/rigd.toml.example", "deploy/systemd/rigd.service", "deploy/systemd/rig-notify@.service",
    "deploy/systemd/rig-version-check.service", "deploy/systemd/rig-version-check.timer",
    "udev/70-hil-energy-rig.rules", "client/rig.env.example", "rig/config.py",
    "deploy/migrate_registry.py",
]


@pytest.mark.parametrize("rel", NEW_PATH_FILES)
def test_deployed_files_name_no_old_path(rel):
    text = (ROOT / rel).read_text()
    for old in (var("OLD_DEST"), var("OLD_CONF")):
        assert old not in text, f"{rel} still names {old}"


def test_renamed_files():
    assert {p.name for p in (ROOT / "udev").iterdir()} == {"70-hil-energy-rig.rules"}
    assert {p.name for p in (ROOT / "deploy").glob("*.sh")} == {"install.sh", "add-rig-user.sh",
                                                                 "hil-energy-rig.sh"}


def test_deployed_files_use_the_new_paths():
    def read(rel):
        return (ROOT / rel).read_text()
    assert "PATH=\"$PATH:/opt/hil-energy-rig/.venv/bin\"" in read("deploy/hil-energy-rig.sh")
    assert "RIG_TELEGRAM_TOKEN_FILE:-/etc/hil-energy-rig/telegram.token}" in read("deploy/rig-telegram")
    assert "RIG_VC_ENV:-/etc/hil-energy-rig/install.env}" in read("deploy/rig-version-check")
    assert 'rig_run = ["/opt/hil-energy-rig/.venv/bin/rig-run"]' in read("deploy/rigd.toml.example")
    rigd = read("deploy/systemd/rigd.service")
    assert "Description=hil-energy-rig job spooler" in rigd
    assert "Environment=RIG_CONFIG=/etc/hil-energy-rig/rigd.toml" in rigd
    assert "WorkingDirectory=/opt/hil-energy-rig\n" in rigd
    assert "ExecStart=/opt/hil-energy-rig/.venv/bin/rigd\n" in rigd
    notify = read("deploy/systemd/rig-notify@.service")
    assert "Environment=RIG_CONFIG=/etc/hil-energy-rig/rigd.toml" in notify
    assert "ExecStart=/opt/hil-energy-rig/.venv/bin/python -c " in notify
    assert ("Description=hil-energy-rig: compare installed version with newest GitHub tag"
            in read("deploy/systemd/rig-version-check.service"))
    assert "Description=Daily check for a newer hil-energy-rig release" in read("deploy/systemd/rig-version-check.timer")
    assert "# RIG_RIGCTL=/opt/hil-energy-rig/.venv/bin/rigctl" in read("client/rig.env.example")
    assert "~/.config/hil-energy-rig/rig.env" in read("client/rig.env.example")
```

`test_migrated_registry_loads_with_the_new_code` assumes Task 9's rejection message contains `selftest_e_frame_uJ`, as spec §9 says: "renamed selftest_e_frame_uJ; recalibrate". If Task 9 worded it differently, change the `match=` to that wording. Do not drop the `raises`.

The registry tests run `deploy/migrate_registry.py` with the test venv's interpreter (`sys.executable`) and `-I`, exactly as `migrate_registry` runs it with `"$DEST/.venv/bin/python"` on the workstation. `test_multi_line_array_with_brackets_in_comments` is the case a line-based "the statement ends at the first `]`" rule gets wrong: it stops in the first comment and leaves `404.0,` behind as broken TOML.

- [ ] **Step 6: Run them and confirm they fail**

Run: `uv run pytest -q tests/test_install.py`

Expected: on a non-root user, only `test_running_it_still_needs_root` and `test_bash_syntax` pass. `test_shellcheck_clean` is skipped when shellcheck is not installed. Everything else fails or errors:
- The current installer has no `RIG_INSTALL_LIB` guard, so sourcing it runs straight into the root check. Every test that uses `var()`/`stage()`/`migrate()`/`migrate_reg()` fails with `AssertionError: run as root: …`. The `old_root` and `registry` fixtures error the same way.
- `test_script_order_gate_migrations_config_check_restart` fails with `ValueError: substring not found`.
- `test_single_line_array_with_brackets_in_its_comment`, `test_multi_line_array_with_brackets_in_comments`, `test_brackets_in_strings_and_a_look_alike_inside_a_string` and `test_crlf_line_endings_survive` fail because `deploy/migrate_registry.py` does not exist yet: python exits 2 with `can't open file`.
- `test_renamed_files` fails because the old file names are still there.
- `test_deployed_files_use_the_new_paths` fails with `FileNotFoundError` on `deploy/hil-energy-rig.sh`.

- [ ] **Step 7: Rename the profile script and the udev rules**

Run: `git mv deploy/odt-rig.sh deploy/hil-energy-rig.sh`

Run: `git mv udev/70-odt-rig.rules udev/70-hil-energy-rig.rules`

`deploy/hil-energy-rig.sh`, whole file:

```sh
# /etc/profile.d/hil-energy-rig.sh -- rigctl, rigd, rig-run bare on the PATH
case ":$PATH:" in
    *:/opt/hil-energy-rig/.venv/bin:*) ;;
    *) PATH="$PATH:/opt/hil-energy-rig/.venv/bin" ;;
esac
```

`udev/70-hil-energy-rig.rules`, whole file. The comments stay in German. Removal of the predecessor files moved into `install.sh` (`OLD_FILES`). The rule lines are unchanged.

```
# hil-energy-rig -- Geraetezugriff fuer den rigd-Dienst.
#
# Installation (root; deploy/install.sh erledigt das):
#   sudo groupadd -f rig
#   sudo install -m 644 udev/70-hil-energy-rig.rules /etc/udev/rules.d/70-hil-energy-rig.rules
#   sudo udevadm control --reload-rules && sudo udevadm trigger
#
# Die 70 im Namen ist Pflicht, nicht Geschmack: udev sortiert die Regeldateien
# ueber alle Verzeichnisse hinweg nach Basename, und ID_USB_INTERFACE_NUM wird
# erst in /usr/lib/udev/rules.d/60-serial.rules gesetzt. Als 60-hil-energy-rig.rules
# liefe diese Datei davor, die beiden ENV-Tests unten waeren leer und der
# Messport des PPK2 bekaeme weder GROUP noch Symlink.
#
# GROUP="rig", MODE="0660": nur rigd und leo (Mitglieder von rig) erreichen die
# Geraete. Kein TAG+="uaccess" -- das ist sitzungsgebunden und gilt fuer einen
# Daemon nicht. Symlinks tragen die Seriennummer und die Interface-Nummer, damit
# ein Blick in /dev sofort zeigt, welcher Knoten welche Funktion ist. Die
# Software selbst sucht per VID/PID + Seriennummer, nie ueber diese Namen.

# --- Nordic Power Profiler Kit II -------------------------------------------
SUBSYSTEM=="usb", ATTRS{idVendor}=="1915", ATTRS{idProduct}=="c00a", \
    MODE="0660", GROUP="rig"
SUBSYSTEM=="tty", SUBSYSTEMS=="usb", ATTRS{idVendor}=="1915", ATTRS{idProduct}=="c00a", \
    ENV{ID_USB_INTERFACE_NUM}=="01", MODE="0660", GROUP="rig", \
    SYMLINK+="rig/ppk2-$attr{serial}-meas"
SUBSYSTEM=="tty", SUBSYSTEMS=="usb", ATTRS{idVendor}=="1915", ATTRS{idProduct}=="c00a", \
    ENV{ID_USB_INTERFACE_NUM}=="03", MODE="0660", GROUP="rig", \
    SYMLINK+="rig/ppk2-$attr{serial}-aux"

# --- Raspberry Pi Debug Probe (CMSIS-DAP + UART-Bruecke) --------------------
SUBSYSTEM=="usb", ATTRS{idVendor}=="2e8a", ATTRS{idProduct}=="000c", \
    MODE="0660", GROUP="rig"
SUBSYSTEM=="tty", SUBSYSTEMS=="usb", ATTRS{idVendor}=="2e8a", ATTRS{idProduct}=="000c", \
    MODE="0660", GROUP="rig", SYMLINK+="rig/probe-$attr{serial}-uart"
```

- [ ] **Step 8: Change the paths in the deployed helper files and units**

`deploy/rig-telegram`: two exact replacements.
- `# $RIG_TELEGRAM_TOKEN_FILE (default /etc/odt-rig/telegram.token, 0640` becomes `# $RIG_TELEGRAM_TOKEN_FILE (default /etc/hil-energy-rig/telegram.token, 0640`
- `token_file=${RIG_TELEGRAM_TOKEN_FILE:-/etc/odt-rig/telegram.token}` becomes `token_file=${RIG_TELEGRAM_TOKEN_FILE:-/etc/hil-energy-rig/telegram.token}`

`deploy/rig-version-check`: one exact replacement.
- `ENV_FILE=${RIG_VC_ENV:-/etc/odt-rig/install.env}` becomes `ENV_FILE=${RIG_VC_ENV:-/etc/hil-energy-rig/install.env}`

`deploy/systemd/rigd.service`: exact line replacements only. Every other line stays as it is, including `TimeoutStopSec` and its comment from Task 8.
- `Description=ODT energy rig job spooler` becomes `Description=hil-energy-rig job spooler`
- `# /etc/odt-rig/telegram.token is root:rigd 0640 and the notify hook needs it.` becomes `# /etc/hil-energy-rig/telegram.token is root:rigd 0640 and the notify hook needs it.`
- `Environment=RIG_CONFIG=/etc/odt-rig/rigd.toml` becomes `Environment=RIG_CONFIG=/etc/hil-energy-rig/rigd.toml`
- `WorkingDirectory=/opt/odt-energy-rig` becomes `WorkingDirectory=/opt/hil-energy-rig`
- `ExecStart=/opt/odt-energy-rig/.venv/bin/rigd` becomes `ExecStart=/opt/hil-energy-rig/.venv/bin/rigd`

`deploy/systemd/rig-notify@.service`, whole file:

```ini
[Unit]
Description=Notify hook for %i failure

[Service]
Type=oneshot
User=rigd
Environment=RIG_CONFIG=/etc/hil-energy-rig/rigd.toml
ExecStart=/opt/hil-energy-rig/.venv/bin/python -c "from rig.config import load_config; from rig.notify import Notifier; import logging; Notifier(load_config().notify_hook, logging.getLogger('notify'), debounce_s=0).fire('daemon-down', 'rigd', '%i failed; restarts exhausted')"
```

`deploy/systemd/rig-version-check.service`, whole file:

```ini
[Unit]
Description=hil-energy-rig: compare installed version with newest GitHub tag
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/rig-version-check
```

`deploy/systemd/rig-version-check.timer`, whole file:

```ini
[Unit]
Description=Daily check for a newer hil-energy-rig release

[Timer]
OnCalendar=daily
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
```

`deploy/rigd.toml.example`, whole file. Besides the new paths, the retention comment now names the files from spec §8 (`.npy` plus legacy `.npz`, and `channels.csv`):

```toml
spool = "/srv/rig/spool"
registry = "/srv/rig/registry/rigs.toml"
log = "/srv/rig/logs/rigd.log"
poll_s = 2.0
health_retry_s = 180
fail_streak = 3
# Raw PPK2 traces (results/trace_*.npy, ~1.8 GB per hour of measured span;
# results/trace_*.npz of older versions too) are deleted from done/ and failed/
# after this many days; channels.csv, meta.toml, uart.csv and run.log stay.
# 0 keeps everything.
trace_retention_days = 30
# The hook gets: <event> <rig> <text> as arguments and RIG_EVENT/RIG_RIG/RIG_TEXT
# in the environment. Events: unhealthy, healthy, failures, daemon-down.
# Telegram (deploy/rig-telegram): bot token in /etc/hil-energy-rig/telegram.token,
# first argument is the chat id from `rig-telegram --chat-ids`.
notify_hook = "/usr/local/bin/rig-telegram 123456789"
# Mail alternative (deploy/rig-mail, needs a sendmail/msmtp on the host):
# notify_hook = "/usr/local/bin/rig-mail leo@example.org"
rig_run = ["/opt/hil-energy-rig/.venv/bin/rig-run"]
```

`client/rig.env.example`, whole file:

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

- [ ] **Step 9: Rewrite `deploy/install.sh` with the bootstrap gate, the stage-2 migrations and the config check; add `deploy/migrate_registry.py`**

`deploy/install.sh`, whole file. Keep mode 755; rewriting the file keeps the mode.

```bash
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
REPO=git@github.com:es-ude/odt-energy-rig.git
# Names of installs before v0.5.0, used only by the bootstrap gate and the
# one-time migration below (spec §11.3). The old checkout is left in place.
OLD_DEST=/opt/odt-energy-rig
OLD_CONF=/etc/odt-rig
OLD_FILES="/etc/profile.d/odt-rig.sh /etc/udev/rules.d/70-odt-rig.rules /etc/udev/rules.d/60-odt-rig.rules"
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

# migrate_old_install ROOT: one-time move from the names before v0.5.0,
# idempotent. ROOT is a path prefix: "" on the workstation, a tmp dir in tests.
# Files already in $CONF are never overwritten; cp -p keeps mode and owner
# (telegram.token: 0640 root:rigd).
migrate_old_install() {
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
    for f in $OLD_FILES; do
        [ -e "$root$f" ] || continue
        rm -f "$root$f"
        echo "removed $f"
    done
    if [ -d "$root$OLD_DEST" ]; then
        echo "the old checkout $OLD_DEST is no longer used; remove it by hand once rigd runs from $DEST"
    fi
}

# migrate_registry ROOT PYTHON: v0.5.0 rejects selftest_e_step_uJ (the
# selftest measures frames now, spec §9), and rigd does not start with it in
# the registry. deploy/migrate_registry.py comments those statements out,
# multi-line arrays included, keeps the old numbers readable for the
# recalibration and the old file as rigs.toml.bak-<date>. It writes nothing
# unless the result parses to the old registry minus that key, and it is
# idempotent. PYTHON is the new venv's interpreter (stdlib is enough, -I keeps
# the environment out). Returns the script's status: 1 = file unchanged.
# ROOT as in migrate_old_install.
migrate_registry() {
    local f=$1$REGISTRY
    [ -f "$f" ] || return 0
    "$2" -I "$HERE/migrate_registry.py" "$f"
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

step "migration from the install before v0.5.0"
migrate_old_install ""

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
for d in queue running done failed; do
    install -d -m 2770 -o root -g rigusers /srv/rig/spool/$d
done
chmod 755 /srv/rig /srv/rig/spool /srv/rig/spool/staging
chown rigd:rigd /srv/rig/logs
# a staging dir for the admin; students get theirs with deploy/add-rig-user.sh:
#   sudo bash deploy/add-rig-user.sh <student>
install -d -m 0700 -o "$ADMIN" -g "$(id -gn "$ADMIN")" /srv/rig/spool/staging/"$ADMIN"

step "config (existing files are left alone)"
[ -e "$REGISTRY" ] || install -m 644 -o root "$SRC/deploy/rigs.toml.example" "$REGISTRY"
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

step "registry migration (selftest_e_step_uJ)"
# Needs the venv above, so it runs here and not with migrate_old_install. On
# failure the registry is unchanged and the units are not swapped: the old
# rigd (if any) keeps running.
migrate_registry "" "$DEST/.venv/bin/python" || {
    echo "fix $REGISTRY by hand (comment out selftest_e_step_uJ), then rerun: sudo rig-install $REF" >&2
    exit 1
}

step "config check with the new code"
# rigd exits on a bad rigd.toml or registry and systemd would restart it in a
# loop. Stop here instead, before the units are swapped: the old rigd (if
# any) keeps running.
if ! RIG_CONFIG="$CONF/rigd.toml" "$DEST/.venv/bin/python" -c '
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
# Built from the fetched sources, one elf per DUT, as the admin (toolchain
# and pico-sdk are theirs). One run checks all eight signals (the -hi elfs of
# v0.2 are gone and removed here). rigctl selftest looks for
# firmware/build/rig_selftest-<dut>.elf; the .stamp next to each is what
# `rigctl version` prints. No toolchain: keep whatever elfs are there.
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
```

`deploy/migrate_registry.py`, whole file (mode 644; `install.sh` runs it through the interpreter). It never re-serialises the TOML, so the admin's comments and layout stay. A small scanner finds the end of each `selftest_e_step_uJ = …` statement while skipping brackets inside strings and comments, and the candidate is only written when `tomllib` parses it to exactly the old registry minus that key:

```python
"""Comment out selftest_e_step_uJ in the rig registry (v0.5.0, spec §9, §11.3).

deploy/install.sh runs this in stage 2 with the new venv's interpreter
(`python -I`, stdlib only), before rigd is restarted: v0.5.0 rejects the key
and rigd would not start with it. The file is never re-serialised, so the
admin's comments and layout stay; only the assignment lines get a comment
prefix, and the old numbers stay readable for the recalibration.

Exit 0: migrated, or nothing to do (silent). Exit 1: the file is untouched and
the reason is on stderr; install.sh stops before rigd is restarted.
"""
import contextlib
import datetime
import os
import re
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path

KEY = "selftest_e_step_uJ"
PREFIX = "# removed in v0.5.0, recalibrate: "
_ASSIGN = re.compile(r"[ \t]*" + KEY + r"[ \t]*=")


class MigrationError(Exception):
    pass


def holders(data, path: tuple[str, ...] = ()) -> list[str]:
    """Dotted names of the tables holding KEY, inline tables and arrays of tables included."""
    found = []
    if isinstance(data, dict):
        if KEY in data:
            found.append(".".join(path) or "<top level>")
        for k, v in data.items():
            found += holders(v, path + (k,))
    elif isinstance(data, list):
        for i, v in enumerate(data):
            found += holders(v, path + (str(i),))
    return found


def without_key(data):
    """`data` with KEY dropped from every table: what the migrated file must parse to."""
    if isinstance(data, dict):
        return {k: without_key(v) for k, v in data.items() if k != KEY}
    if isinstance(data, list):
        return [without_key(v) for v in data]
    return data


def _scan(line: str, depth: int, ml: str | None) -> tuple[int, str | None]:
    """Bracket depth and open multi-line string delimiter after `line`.

    Brackets inside strings and comments do not count; a multi-line string
    carries over to the next line through `ml`.
    """
    i, n = 0, len(line)
    while i < n:
        if ml:
            if ml == '"""' and line[i] == "\\":
                i += 2
            elif line.startswith(ml, i):
                while i < n and line[i] == ml[0]:   # 3..5 quotes close; up to two are content
                    i += 1
                ml = None
            else:
                i += 1
            continue
        c = line[i]
        if c == "#":
            break
        if line.startswith('"""', i) or line.startswith("'''", i):
            ml, i = line[i:i + 3], i + 3
        elif c in "\"'":
            i += 1
            while i < n and line[i] != c:
                i += 2 if c == '"' and line[i] == "\\" else 1
            i += 1
        else:
            if c in "[{":
                depth += 1
            elif c in "]}":
                depth -= 1
            i += 1
    return depth, ml


def comment_out(text: str) -> tuple[str, int]:
    """Prefix every line of each top-level `KEY = ...` statement; returns (text, statements)."""
    out, n, depth, ml, inside = [], 0, 0, None, False
    for line in text.split("\n"):           # not splitlines(): keeps \r\n and other bytes as they are
        if depth == 0 and ml is None and _ASSIGN.match(line):
            inside, n = True, n + 1
        depth, ml = _scan(line, depth, ml)
        out.append(PREFIX + line if inside else line)
        if depth == 0 and ml is None:
            inside = False
    return "\n".join(out), n


def _backup_path(path: Path, today: datetime.date) -> Path:
    base = path.with_name(f"{path.name}.bak-{today:%Y-%m-%d}")
    cand, i = base, 1
    while cand.exists():
        i += 1
        cand = base.with_name(f"{base.name}.{i}")
    return cand


def _replace(path: Path, data: bytes) -> None:
    """Atomic rewrite with the old file's mode and owner (root:root 0644 on the workstation)."""
    st = path.stat()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, st.st_mode & 0o7777)
        t = os.stat(tmp)
        if (t.st_uid, t.st_gid) != (st.st_uid, st.st_gid):
            os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def migrate(path: Path, today: datetime.date) -> tuple[Path | None, int]:
    """(backup, statements commented out); (None, 0) when there is nothing to do.

    Raises MigrationError before anything is written when the result would not
    be exactly the old registry minus KEY.
    """
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
        old = tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise MigrationError(f"{path} is not valid TOML: {e}") from None
    if not holders(old):
        return None, 0
    new_text, n = comment_out(text)
    try:
        new = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as e:
        raise MigrationError(f"commenting out {KEY} would break {path}: {e}") from None
    left = holders(new)
    if left:
        raise MigrationError(f"{KEY} in [{'], ['.join(left)}] is not a plain `{KEY} = ...` line; "
                             f"comment it out by hand")
    if new != without_key(old):
        raise MigrationError(f"commenting out {KEY} would change other keys in {path}; edit it by hand")
    backup = _backup_path(path, today)
    shutil.copy2(path, backup)
    _replace(path, new_text.encode("utf-8"))
    return backup, n


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: migrate_registry.py RIGS_TOML", file=sys.stderr)
        return 2
    path = Path(argv[1])
    try:
        backup, n = migrate(path, datetime.date.today())
    except (MigrationError, OSError) as e:
        print(f"registry migration: {e}; {path} is unchanged", file=sys.stderr)
        return 1
    if n:
        print(f"commented out {n} {KEY} band(s) in {path} (old file: {backup});"
              f" recalibrate with rigctl selftest <rig>, then set selftest_e_frame_uJ")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
```

- [ ] **Step 10: Run the installer tests and confirm they pass**

Run: `uv run pytest -q tests/test_install.py`

Expected: 41 passed, 1 skipped. `test_shellcheck_clean` is skipped without shellcheck. When the suite runs as root, `test_running_it_still_needs_root` is skipped as well.

Dry runs behind this step, on macOS `/bin/bash` 3.2.57 without shellcheck:
- This exact `install.sh` and `migrate_registry.py`, with the Step 5 tests minus the deployed-file section and `test_migrated_registry_loads_with_the_new_code`: 26 passed, 1 skipped. The left-out test needs Task 9's `parse_registry`. After Task 9 it is the real guard.
- On a copy of the current `deploy/rigs.toml.example`, the script commented out the 4 single-line bands and wrote `rigs.toml.bak-<date>`. A second run printed nothing and exited 0.

Also run: `uv run pytest -q tests/test_config.py tests/test_version_check.py`. Expected: pass. `rig-version-check` still gets `RIG_VC_ENV` from its tests.

- [ ] **Step 11: Write the failing rig-remote tests**

Edits to `tests/test_rig_remote.py`. The fixtures `finish()`/`energy.csv` and the `tests.test_ctl` import stay untouched.

(a) After the line `USER = pwd.getpwuid(os.getuid()).pw_name`, insert:

```python
NEW_CONF_DIR = "hil-energy-rig"
NEW_RIGCTL = "/opt/hil-energy-rig/.venv/bin/rigctl"
# Names before v0.5.0, read from the script: they live in its migration code only.
OLD = dict(re.findall(r"^(OLD_[A-Z_]+)=(\S+)$", SCRIPT.read_text(), re.M))
```

(b) In `test_help_needs_no_env_file`, after the existing `assert "usage: rig-remote" in r.stdout and "rig.env.example" in r.stdout`, add:

```python
    assert f"~/.config}}/{NEW_CONF_DIR}/rig.env" in r.stdout
```

(c) In `test_lookup_order`:
- Replace `    cfg = world.home / ".config" / "odt-rig"` with `    cfg = world.home / ".config" / NEW_CONF_DIR`.
- Replace the block

```python
    (xdg / "odt-rig").mkdir(parents=True)
    (xdg / "odt-rig" / "rig.env").write_text(world.env_file.read_text())
    r = run(world, "doctor", env_file=False, extra_env={"XDG_CONFIG_HOME": str(xdg)})
    assert f"env file: {xdg / 'odt-rig' / 'rig.env'}" in r.stdout
```

with

```python
    (xdg / NEW_CONF_DIR).mkdir(parents=True)
    (xdg / NEW_CONF_DIR / "rig.env").write_text(world.env_file.read_text())
    r = run(world, "doctor", env_file=False, extra_env={"XDG_CONFIG_HOME": str(xdg)})
    assert f"env file: {xdg / NEW_CONF_DIR / 'rig.env'}" in r.stdout
```

(d) Directly after `test_lookup_order`, insert:

```python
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
```

(e) In `test_no_env_file_found`, after `assert "rig.env.example" in r.stderr and "./rig.env" in r.stderr`, add:

```python
    assert f"{NEW_CONF_DIR}/rig.env" in r.stderr
```

(f) Directly before `def test_doctor_missing_staging_dir(world):`, insert:

```python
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
```

- [ ] **Step 12: Run them and confirm they fail**

Run: `uv run pytest -q tests/test_rig_remote.py -k "old or lookup or help or no_env_file or default_rigctl"`

Expected failures:
- `test_old_names_are_known`: `dict_keys([]) == {...}`, because the script has no `OLD_*` lines yet.
- `test_old_env_file_*` and `test_doctor_fails_on_the_old_rigctl_path`: `KeyError: 'OLD_CONF_DIR'` / `'OLD_DEST'`.
- `test_lookup_order`: the env file under `~/.config/hil-energy-rig/` is not found.
- `test_help_needs_no_env_file` and `test_no_env_file_found`: the new path is missing from the text.
- `test_default_rigctl_is_the_new_install_path`: the ssh argv still carries the old default path.

- [ ] **Step 13: Update `client/rig-remote`**

Make these exact replacements, in file order:

1. `# rig-remote -- use the odt-energy-rig queue from your own machine.` becomes `# rig-remote -- use the hil-energy-rig queue from your own machine.`

2. After the line `ABS_PATH_RE='^/[A-Za-z0-9._/-]+$'`, insert:

```bash
DEFAULT_RIGCTL=/opt/hil-energy-rig/.venv/bin/rigctl
# Names before v0.5.0, only for the migration messages (spec §11.3).
OLD_CONF_DIR=odt-rig
OLD_DEST=/opt/odt-energy-rig
```

3. In `usage()`, `  -e ENVFILE, $RIG_ENV_FILE, ./rig.env, ${XDG_CONFIG_HOME:-~/.config}/odt-rig/rig.env` becomes `  -e ENVFILE, $RIG_ENV_FILE, ./rig.env, ${XDG_CONFIG_HOME:-~/.config}/hil-energy-rig/rig.env`

4. Replace the start of `find_env_file`, from its comment line `# (-e or $RIG_ENV_FILE) must exist; …` through the `else` before the "no env file found" `die`, with:

```bash
# (-e or $RIG_ENV_FILE) must exist; it never falls through to the defaults.
# An env file left at the path before v0.5.0 is not read: the user moves it.
find_env_file() {
    local explicit=${1:-${RIG_ENV_FILE:-}}
    local user_file=${XDG_CONFIG_HOME:-$HOME/.config}/hil-energy-rig/rig.env
    local old_file=${XDG_CONFIG_HOME:-$HOME/.config}/$OLD_CONF_DIR/rig.env
    if [ -n "$explicit" ]; then
        [ -f "$explicit" ] || die "env file not found: $explicit"
        echo "$explicit"
    elif [ -f ./rig.env ]; then
        echo ./rig.env
    elif [ -f "$user_file" ]; then
        echo "$user_file"
    elif [ -f "$old_file" ]; then
        die "found old env file at $old_file; move it:
    mkdir -p \"$(dirname "$user_file")\" && mv \"$old_file\" \"$user_file\""
    else
```

The existing `die "no env file found …"` branch and the `fi`/`}` after it stay unchanged.

5. In `validate_env`, `    RIG_RIGCTL=${RIG_RIGCTL:-/opt/odt-energy-rig/.venv/bin/rigctl}` becomes `    RIG_RIGCTL=${RIG_RIGCTL:-$DEFAULT_RIGCTL}`

6. In `cmd_doctor`, replace

```bash
    redact_text "env file: $ENV_FILE (ok, RIG_USER=$RIG_USER)"
    remote true || rc=$?
```

with

```bash
    redact_text "env file: $ENV_FILE (ok, RIG_USER=$RIG_USER)"
    case $RIG_RIGCTL in
        *"$OLD_DEST/"*)
            redact_text "rigctl:   FAIL - RIG_RIGCTL=$RIG_RIGCTL is the install path before v0.5.0; set RIG_RIGCTL=$DEFAULT_RIGCTL in $ENV_FILE (or delete the line: that is the default)"
            return 1 ;;
    esac
    remote true || rc=$?
```

7. In `submit_bundle`, `not a rig bundle (see INTERFACE-419.md)"` becomes `not a rig bundle (see INTERFACE.md)"`. Task 13 renames the document itself.

- [ ] **Step 14: Run the rig-remote suite and confirm it passes on bash 3.2**

Run: `uv run pytest -q tests/test_rig_remote.py`

Expected: all pass, with `test_shellcheck_clean` skipped if shellcheck is not installed. On macOS the suite uses `/bin/bash`, which is 3.2, so this run is also the bash 3.2 check. A dry run of exactly these edits gave 80 passed, 1 skipped in about 60 s. If shellcheck is installed, the new code must not add warnings: use `case` globs only, no `${v,,}`.

- [ ] **Step 15: Run the full suite**

Run: `uv run pytest -q`

Expected: everything passes except the known pre-existing `tests/test_version.py::test_describe_uses_git_describe_when_present`.

Run: `git grep -n -i -E 'odt|ondevicetraining' -- deploy client udev rig tests pyproject.toml`

Expected hits, and only these:
- `deploy/install.sh`: `REPO=` and the `OLD_*` lines.
- `client/rig-remote`: the `OLD_*` lines.
- `deploy/INSTALL.md` and `client/README.md`: Task 13 handles those.
- Training remnants in `rig/`, if Task 9 left any. They are not this task's concern.

Nothing should show up in `tests/test_rig_remote.py`, `tests/test_install.py` or any deployed file.

- [ ] **Step 16: Commit**

```bash
git add pyproject.toml uv.lock rig/__init__.py rig/config.py \
    deploy/install.sh deploy/migrate_registry.py deploy/hil-energy-rig.sh udev/70-hil-energy-rig.rules \
    deploy/rig-telegram deploy/rig-version-check deploy/rigd.toml.example \
    deploy/systemd/rigd.service deploy/systemd/rig-notify@.service \
    deploy/systemd/rig-version-check.service deploy/systemd/rig-version-check.timer \
    client/rig-remote client/rig.env.example \
    tests/test_install.py tests/test_rig_remote.py tests/test_config.py tests/test_version.py
git status --short    # expect: renames R deploy/odt-rig.sh -> deploy/hil-energy-rig.sh, R udev/70-odt-rig.rules -> udev/70-hil-energy-rig.rules; no unstaged changes in these paths
git commit -m "$(cat <<'EOF'
Rename to hil-energy-rig 0.5.0: new paths, installer migration, client

Distribution hil-energy-rig 0.5.0 (uv.lock regenerated); /opt/hil-energy-rig,
/etc/hil-energy-rig, ~/.config/hil-energy-rig/rig.env. install.sh gets a
bootstrap gate (stage 2 only from $DEST/deploy, so a pre-0.5.0 rig-install
hands over into stage 1) and an idempotent stage-2 migration of rigd.toml,
telegram.token and the old profile.d/udev files. The registry migration
(deploy/migrate_registry.py, run with the new venv) comments out
selftest_e_step_uJ (rejected since v0.5.0) without re-serialising the file,
verifies the result with tomllib, keeps a backup and replaces the file
atomically; on failure, and on a failed config check with the new venv, the
install stops before the units are swapped, so rigd cannot end up in a
restart loop. rig-remote stops on an old env file with a move hint;
doctor fails on the old RIG_RIGCTL path.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
EOF
)"
```

**Notes for reviewer:**
- **The critic's registry issue is valid and fixed.**
  - `rig/daemon.py:284` returns on `RegistryError`. The live `/srv/rig/registry/rigs.toml` is a copy of the old example, with 4× `selftest_e_step_uJ`. The old installer would therefore have restarted rigd into a loop.
  - Fix, layer 1: `migrate_registry "" "$DEST/.venv/bin/python"` runs in stage 2 right after `uv sync` (it needs the new venv's interpreter) and comments the bands out through `deploy/migrate_registry.py`. The file is never re-serialised, so the admin's comments stay. A scanner that skips brackets in strings and comments finds the end of multi-line arrays. The candidate is written only when `tomllib` parses it to exactly the old registry minus `selftest_e_step_uJ`. The write is atomic (temp file in the same directory, `os.replace`), with the old file kept as `rigs.toml.bak-<date>`. A second run is silent. If the script exits 1, the install stops with a message before the units are swapped and before `systemctl restart rigd`.
  - Fix, layer 2: a "config check with the new code" step loads `rigd.toml` and the registry with the new venv before the units are installed and before `systemctl restart rigd`. If the check fails, the installer stops with exit 1 and the old rigd keeps running. This also covers a `registry =` in rigd.toml that points somewhere other than `$REGISTRY`, which `migrate_registry` does not touch.
- **`migrate_registry.py` comments out only statements that start a line with `selftest_e_step_uJ =`.** It does not migrate a dotted key (`limits.selftest_e_step_uJ = …`), an inline-table entry or a quoted key. It still finds those through `tomllib`, sees that the candidate keeps them, exits 1 with "comment it out by hand", and leaves the file, mode and directory untouched. None of these forms occurs in the live file. The verification compares parsed values. A `nan` anywhere in the registry would therefore compare unequal and stop the install as well. That is safe, and the registry has no such value.
- **This task depends on Task 9.**
  - `test_migrated_registry_loads_with_the_new_code` expects Task 9's rejection message to contain `selftest_e_frame_uJ` (spec §9). Adjust `match=` if Task 9's wording differs.
  - Task 13's INSTALL.md migration section should say that the bands come back as comments and that `rigctl selftest` is needed for recalibration.
- **Stage 1 and the config-check step are never executed by a test.** Stage 1 would `rm -rf`/clone into the real `DEST`. The config check needs the real venv and root. Their position in the script is tested through `test_script_order_gate_migrations_config_check_restart`. The real handover from an old install stays a check on the workstation (spec §12 item 7).
- **The gate resolves only directories** (`cd -P … && pwd -P` on both sides), so it needs no `readlink -f` and runs on bash 3.2/macOS. When `RIG_INSTALL_STAGE=2` is set by hand and the script runs through the `rig-install` symlink, it falls into stage 1. That is safe: stage 1 only re-fetches and re-execs.
- **Owner is preserved only when the installer runs as root.** `cp -p` (and `cat >` in the rigd.toml rewrite) keeps the owner then. `migrate_registry.py` gives its temp file the old file's mode and, if they differ, its owner before `os.replace`. The backup is a `shutil.copy2`, so it keeps the mode, and as root it is owned by root. The tests check content and mode only. `rigd.toml` is rewritten only in the run that copies it, so later admin edits are never touched. The old `/etc/odt-rig` and `/opt/odt-energy-rig` stay in place, and the installer prints a hint about them.
- **The `RIG_INSTALL_LIB=1` source guard is a test hook** in a root installer, the same pattern as the `RIG_VC_*` hooks in `rig-version-check`. If the variable is set in a real run, the script exits 0 and does nothing.
- **Downgrading with `rig-install v0.4.x` after the migration is not supported.** Two reasons: the old script would run stage 2 from `/opt/hil-energy-rig` with its own old `DEST`, and the registry bands are now comments. INSTALL.md should say so (Task 13).
- **The tests do not contain the old names.** They read them from the `OLD_*` variables in `deploy/install.sh` and `client/rig-remote`. The registry fixture's German comment line names only `selftest_e_step_uJ`, not an old project name.
- **Overlap with Task 8:**
  - `deploy/systemd/rigd.service` gets only line replacements, so Task 8's `TimeoutStopSec = 60` stays.
  - `deploy/rigd.toml.example` is given in full here, and its retention comment follows spec §8. If Task 8 already rewrote that comment, check that the meaning matches.
- **rig-remote:**
  - It names `INTERFACE.md` before Task 13 renames `INTERFACE-419.md`, so between the two commits the hint points at a file that does not exist yet.
  - Only `doctor` rejects an old `RIG_RIGCTL`, as the spec says. Other commands would still call the stale venv. Applying the check to every command needs a spec decision.
- **`test_default_rigctl_is_the_new_install_path`** checks the FAIL text only when `/opt/hil-energy-rig/.venv/bin/rigctl` does not exist locally, so the suite still passes on the workstation itself.

---

### Task 13: Documentation, hand tools, name allowlist test

Spec: §1 (success criteria), §4, §6, §8, §9 (hand tools), §11.3–§11.5, §12. This task depends on Tasks 10 and 12, and through them on Tasks 1–9. The docs describe what those tasks build, the hand tools import their names, and the allowlist test checks the file names and contents they leave behind.

Language rule for this task: every file keeps its current language and spelling.
- German, written with ASCII transliteration (`fuer`, `ueber`, no umlauts): `INTERFACE.md`, `README.md`, `WIRING.md` and the four hand tools.
- English: `docs/DESIGN.md`, `deploy/INSTALL.md`, `client/README.md` and the tests.

**Files:**
- Rename and rewrite: `INTERFACE-419.md` → `INTERFACE.md` (`git mv`, then full new content).
- Modify (full new content): `README.md`, `docs/DESIGN.md`, `deploy/INSTALL.md`, `client/README.md`, `drift.py`, `smoke_ppk2.py`, `uart_collect.py`.
- Modify (scripted exact edits): `WIRING.md`, `docs/superpowers/plans/2026-09-03-spooler.md`, `docs/superpowers/plans/2026-09-07-install-from-github-version-check.md`, `docs/superpowers/plans/2026-10-07-rig-remote-client.md`, `docs/superpowers/specs/2026-10-07-rig-remote-client-design.md`.
- Unchanged, but covered by the new test: `flash.py`. Its wording is already neutral, and it uses only `rig.devices`, `rig.ppk2.Ppk2Rig` and `rig.flash`.
- Delete (`git rm`):
  - `docs/superpowers/specs/2026-09-06-benchmark-firmware-design.md`
  - `docs/superpowers/plans/2026-09-06-benchmark-rig-side.md`
  - `docs/superpowers/specs/2026-09-24-neutral-core-profiles-design.md`
  - `docs/superpowers/plans/2026-09-24-neutral-core-profiles.md`
  - `docs/superpowers/specs/2026-09-09-run-mode-design.md`
- Test (create): `tests/test_names.py`, `tests/test_hand_tools.py`.

**Interfaces:**
- Consumes:
  - Task 5 (`rig.signals`): `N_SIGNALS`, `signal_name(n)`, `channel`, `edges`, `energy_uJ`, `high_intervals`, `SAMPLE_RATE_HZ`.
  - Task 2 (`rig.uart`): the `CONTROL_START`/`CONTROL_END` rule through `control_event(line)`, `clean(line)`, and `parse_banner(lines) -> FirmwareSpec` with `.signals: frozenset[int]`. Also two names that already exist: `rig.uart.DEFAULT_BAUD` and the module function `rig.uart.drain(ser)`.
  - Task 3: `rig.ppk2.Ppk2Rig.start()`, `collect(seconds)` and `stop()`.
  - The unchanged `flash.py` uses `rig.flash.detect_chip`, `rig.flash.program` and `DEFAULT_ADAPTER_KHZ`.
  - Task 10 (firmware API): `rig_init`, `rig_signal_set/put`, `rig_measure_start/end`, `rig_config_t.signals`.
  - Task 12: the paths and migration behaviour of `deploy/install.sh` and `client/rig-remote`, the retention comment in `deploy/rigd.toml.example`, and `tests/test_install.py`. That test asserts `REPO=git@github.com:es-ude/odt-energy-rig.git`.
- Produces:
  - `drift.parse_signals(text: str) -> list[int]`
  - `drift.columns(signals: list[int]) -> list[str]`
  - `drift.window_row(t_s: float, cur: np.ndarray, bits: np.ndarray, signals: list[int]) -> dict`
  - `drift.sample(rig, seconds) -> tuple[np.ndarray, np.ndarray]`
  - `tests/test_names.py::ALLOWLIST: dict[str, str]` (path → reason) and `NAME_RE`

- [ ] **Step 1: Write the failing name allowlist test**

Create `tests/test_names.py`:

```python
"""Name allowlist (spec 2026-10-09 §11.4): no reference to the previous project
name or the training project in tracked file names or contents outside the
allowlist, and no training phase identifiers left in rig/ and firmware/.

A new hit is fixed in the file. Only migration code, its tests and the
GitHub repository reference may be added here, each with its reason."""
import pathlib
import re
import subprocess

import pytest

ROOT = pathlib.Path(__file__).parents[1]
NAME_RE = re.compile(r"odt|ondevicetraining|INTERFACE-419|train_steps", re.IGNORECASE)

ALLOWLIST: dict[str, str] = {
    "deploy/install.sh":
        "GitHub repository es-ude/odt-energy-rig (REPO=); one-time migration from "
        "/opt/odt-energy-rig and /etc/odt-rig (bootstrap gate, stage 2)",
    "tests/test_install.py":
        "asserts REPO= (GitHub repository es-ude/odt-energy-rig, not renamed)",
    "client/README.md":
        "clone URL of the GitHub repository es-ude/odt-energy-rig; hint for the "
        "old env file ~/.config/odt-rig/rig.env (migration)",
    "client/rig-remote":
        "old env file message (~/.config/odt-rig) and the doctor check against "
        "the old install path (migration)",
    "deploy/INSTALL.md": "upgrade section naming the old paths (migration)",
    "docs/superpowers/specs/2026-10-09-uart-control-generic-rig-design.md":
        "spec of this change: path table §11.3 and this allowlist §11.4",
    "docs/superpowers/plans/2026-10-09-uart-control-generic-rig.md":
        "plan of this change: the rename and migration tasks quote the old names",
    "tests/test_names.py": "this test: the pattern and the reasons above",
}

IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
ROLE_RE = re.compile(r"forward|backward|optim", re.IGNORECASE)
# Ordinary English, not training phases.
BENIGN = {"straightforward", "optimal", "optimally", "optimize", "optimized",
          "optimization", "optimizations", "backwards"}


def _tracked() -> list[str]:
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT,
                             capture_output=True, check=True).stdout
    except (FileNotFoundError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [p for p in out.decode().split("\0") if p]


def _text(path: str) -> str | None:
    """Content, or None for a binary trace under logs/ and for a file that is
    tracked but gone from the work tree."""
    f = ROOT / path
    if not f.is_file():
        return None
    data = f.read_bytes()
    if path.startswith("logs/") and b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", errors="replace")


def test_no_old_names_in_file_names():
    bad = [p for p in _tracked() if NAME_RE.search(p)]
    assert not bad, "tracked file names with old names:\n" + "\n".join(bad)


def test_no_old_names_in_contents_outside_allowlist():
    hits = []
    for p in _tracked():
        if p in ALLOWLIST:
            continue
        text = _text(p)
        if text is None:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if NAME_RE.search(line):
                hits.append(f"{p}:{i}: {line.strip()[:120]}")
    assert not hits, ("old project/training names outside the allowlist "
                      "(spec §11.4):\n" + "\n".join(hits))


def test_allowlist_is_not_stale():
    tracked = set(_tracked())
    stale = [p for p in ALLOWLIST if p in tracked and not NAME_RE.search(_text(p) or "")]
    assert not stale, "allowlisted files without any hit, remove them:\n" + "\n".join(stale)
    assert all(reason.strip() for reason in ALLOWLIST.values())


def test_no_training_phase_identifiers_in_code():
    hits = []
    for p in _tracked():
        if not p.startswith(("rig/", "firmware/")):
            continue
        text = _text(p)
        if text is None:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            words = [w for w in IDENT_RE.findall(line)
                     if ROLE_RE.search(w) and w.lower() not in BENIGN]
            if words:
                hits.append(f"{p}:{i}: {', '.join(words)}")
    assert not hits, "training phase identifiers left:\n" + "\n".join(hits)
```

- [ ] **Step 2: Write the failing hand tool tests**

Create `tests/test_hand_tools.py`:

```python
"""Hand tools at the repo root (spec §9): each one imports and answers --help
without hardware, and drift.py's generic per-signal row is right."""
import argparse
import importlib.util
import math
import pathlib
import re
import shutil
import subprocess

import numpy as np
import pytest

ROOT = pathlib.Path(__file__).parents[1]
TOOLS = ["drift.py", "smoke_ppk2.py", "uart_collect.py", "flash.py"]
TRAINING = re.compile(r"train|forward|backward|optim|e_step", re.IGNORECASE)


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv not on PATH")
@pytest.mark.parametrize("tool", TOOLS)
def test_help_runs_without_hardware(tool):
    logs = ROOT / "logs"
    before = set(logs.iterdir()) if logs.is_dir() else set()
    r = subprocess.run(["uv", "run", "--frozen", "python", str(ROOT / tool), "--help"],
                       cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert r.stdout.startswith("usage:"), r.stdout
    assert TRAINING.search(r.stdout) is None, r.stdout
    after = set(logs.iterdir()) if logs.is_dir() else set()
    assert after == before, "--help must not open a log file"


def _drift():
    spec = importlib.util.spec_from_file_location("drift_tool", ROOT / "drift.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_drift_parse_signals():
    d = _drift()
    assert d.parse_signals("0, 3,7") == [0, 3, 7]
    assert d.parse_signals("7,0,7") == [0, 7]
    assert d.parse_signals("all") == list(range(8))
    assert d.parse_signals("none") == [] and d.parse_signals("") == []
    for bad in ("8", "x", "1,,2", "-1"):
        with pytest.raises(argparse.ArgumentTypeError):
            d.parse_signals(bad)


def test_drift_columns_have_no_spaces():
    cols = _drift().columns([0, 7])
    assert cols == ["t_s", "samples", "i_mean_uA", "e_window_mJ",
                    "signal_0_pulses", "signal_0_e_high_uJ",
                    "signal_7_pulses", "signal_7_e_high_uJ"]
    assert not any(" " in c for c in cols)


def test_drift_window_row_counts_complete_pulses_only():
    cur = np.full(1000, 1000.0, dtype=np.float32)
    bits = np.zeros(1000, dtype=np.uint8)
    for a, b in ((100, 200), (400, 500)):          # signal 0: two complete pulses
        bits[a:b] |= 0x01
    bits[300:350] |= 0x80                          # signal 7: one complete pulse ...
    bits[900:] |= 0x80                             # ... and one clipped at the end
    cur[bits != 0] = 2000.0
    row = _drift().window_row(12.34, cur, bits, [0, 3, 7])
    assert row["t_s"] == 12.3 and row["samples"] == 1000
    # 350 samples at 2000 uA, 650 at 1000 uA
    assert row["i_mean_uA"] == pytest.approx(1350.0)
    assert row["e_window_mJ"] == pytest.approx(3.3 * 1_350_000 * 1e-5 / 1e3)
    assert row["signal_0_pulses"] == 2
    assert row["signal_0_e_high_uJ"] == pytest.approx(3.3 * 100 * 2000 * 1e-5)   # 6.6 uJ
    assert row["signal_7_pulses"] == 1
    assert row["signal_7_e_high_uJ"] == pytest.approx(3.3 * 50 * 2000 * 1e-5)    # 3.3 uJ
    assert row["signal_3_pulses"] == 0 and math.isnan(row["signal_3_e_high_uJ"])


def test_drift_window_row_empty_window():
    row = _drift().window_row(0.0, np.zeros(0, np.float32), np.zeros(0, np.uint8), [1])
    assert row["samples"] == 0
    assert math.isnan(row["i_mean_uA"]) and math.isnan(row["e_window_mJ"])
    assert row["signal_1_pulses"] == 0 and math.isnan(row["signal_1_e_high_uJ"])
```

- [ ] **Step 3: Run both test files and confirm they fail for the expected reasons**

Run: `uv run pytest -q tests/test_names.py tests/test_hand_tools.py`

Expected: FAIL. Each test should fail for the reason given here:

- **`test_no_old_names_in_file_names`** lists `INTERFACE-419.md`. If Tasks 9 and 12 are done, it lists nothing else: `rig/profiles/train_steps/`, `deploy/odt-rig.sh` and `udev/70-odt-rig.rules` are gone by then.
- **`test_no_old_names_in_contents_outside_allowlist`** reports hits in:
  - `INTERFACE-419.md`, `README.md` and `docs/DESIGN.md`
  - `drift.py` (the `rig.profiles.train_steps` import) and `uart_collect.py` (its docstring)
  - the five historical docs that Step 10 deletes, and the four kept historical docs

  A hit in any other file is left over from an earlier task. Fix it in that file as part of this task, with neutral wording or the new path. Only migration code, its tests and the GitHub repository reference may go into `ALLOWLIST` instead, each with a reason.

  Task 12 does not leave old names in `tests/test_rig_remote.py`: it reads them from the script's `OLD_*` lines and uses `NEW_CONF_DIR`. That file must not show up here. If it does, Task 12 left a literal behind. Replace it there the same way, and do not allowlist the file.
- **`test_allowlist_is_not_stale`** passes once Tasks 9–12 are done. It fails only if an allowlisted file has no hit, for example if Task 12 did not create `tests/test_install.py` with the `REPO=` assertion. In that case, check Task 12 before deleting the entry.
- **`test_no_training_phase_identifiers_in_code`** passes if Tasks 6, 9 and 10 removed `forward`/`backward`/`optim` from `rig/` and `firmware/`. Otherwise it lists the lines, and you fix them in those files.
- **`test_help_runs_without_hardware[drift.py]`** exits with code 1 and `ModuleNotFoundError: No module named 'rig.profiles'`.
- **`test_help_runs_without_hardware[smoke_ppk2.py]`** may fail with `ImportError` if Task 3 dropped the `rig.ppk2` re-exports.
- **The `test_drift_*` tests** fail with `AttributeError: module 'drift_tool' has no attribute 'parse_signals'`, or with the same `ModuleNotFoundError`.

- [ ] **Step 4: Rename and rewrite the interface document**

Run: `git mv INTERFACE-419.md INTERFACE.md`

Then replace the whole content of `INTERFACE.md` with:

````markdown
# Schnittstelle Firmware <-> Messrig

Vertrag zwischen einer Firmware auf dem DUT und dem Rig, Stand v0.5.0
(2026-10-09). Referenz auf der Firmware-Seite ist `firmware/rig_marker/`,
`firmware/rig_selftest.c` setzt sie ein; auf der Host-Seite `rig/uart.py`
(Records, Steuerereignisse) und `rig/run.py` (Ablauf). Design und Begruendung:
`docs/superpowers/specs/2026-10-09-uart-control-generic-rig-design.md`.

Das Rig ist generisch: es kennt keine Rollen und kein Anwendungsmodell. Die
Firmware treibt bis zu acht gleichwertige Signale, startet und beendet die
Messung ueber UART, und der Host misst Strom und Signale innerhalb dieser
Spanne. Was ein Signal bedeutet, entscheidet allein, wer die Firmware schreibt.

Firmware, die gegen eine aeltere `rig_marker` gebaut ist (spec-Zeile mit
`chan=` oder `markers=`), wird abgewiesen und muss neu gebaut werden.

## 1. Signale

`signal n` liegt auf GPIO `pin_d0 + n` (Default `pin_d0 = 2`) und am
PPK2-Logic-Kanal `Dn`. Die Namen `signal 0` .. `signal 7` vergibt der Host;
die Firmware meldet nur, welche Signale sie treibt (`signals=`, §3).

| Signal   | PPK2 | GPIO (Default) | Pico Pin |
|----------|------|----------------|----------|
| signal 0 | D0   | GP2            | 4        |
| signal 1 | D1   | GP3            | 5        |
| signal 2 | D2   | GP4            | 6        |
| signal 3 | D3   | GP5            | 7        |
| --       | --   | GND            | 8 (Masse, NICHT D4 -- nicht mitzaehlen) |
| signal 4 | D4   | GP6            | 9        |
| signal 5 | D5   | GP7            | 10       |
| signal 6 | D6   | GP8            | 11       |
| signal 7 | D7   | GP9            | 12       |
| GND      | GND  | GND            | 3        |
| VCC      | VCC  | 3V3            | 36 (Pegelreferenz, **zwingend**) |

Die tatsaechliche Verdrahtung steht je Rig in der Registry
(`/srv/rig/registry/rigs.toml`, `logic_map = { d0 = "GP2", ... }`) und wird in
jedes Ergebnis geschrieben (`meta.toml`, `[signals."signal n"]` mit `ppk2`,
`gpio`, `driven`). Verkabelung im Detail: `WIRING.md`.

Der Host misst jedes Signal gleich (`channels.csv`, §5): Flanken, vollstaendige
High-Pulse, ihre Dauer, Energie und Strom, Tastgrad, erste und letzte Flanke.

Regeln:

1. **Setzen, bevor die Aktivitaet beginnt; loeschen, nachdem sie endet.** Der
   gemessene Versatz zwischen Signalflanke und Stromsprung betraegt 30 us,
   also drei Samples.
2. **Kuerzester sinnvoller Puls: rund 500 us** (50 Samples, validiert).
   Darunter wird die Energie je Puls unzuverlaessig; die Flanken selbst sind
   auf ein Sample (10 us) genau.
3. **Eine Leitung je Aktivitaet, keine Binaerkodierung.** Der Host rechnet je
   Signal; ein Code ueber mehrere Signale waere fuer ihn Rauschen. Mehrere
   Signale im selben Takt schaltet `rig_signal_put` (ein Registerschreibzugriff,
   kein Zwischenzustand).
4. **Viele gleiche Pulse statt eines einzelnen.** `channels.csv` traegt den
   Median je Puls; Jitter und einzelne Ausreisser mitteln sich so heraus.
5. Nur aus der Hauptschleife aufrufen: auf dem RP2040 ist der Zugriff
   Lesen-Aendern-Schreiben, nicht sicher gegen eine ISR oder den zweiten Kern.

## 2. Nicht verhandelbar: Ruhe auf der Schiene

Jeder Verbraucher, der unabhaengig von der gemessenen Arbeit schaltet,
verfaelscht die Energie. Gemessen am Pico 1: die Onboard-LED zieht 2,63 mA und
verschiebt die Energie je Puls um 10,5 %. Im Trace sieht das aus wie Streuung,
ist aber eine bimodale Verteilung -- wer nur Mittelwert und
Standardabweichung anschaut, haelt es faelschlich fuer Rauschen.

* LED waehrend der Messung aus.
* **Waehrend der Spanne nicht ueber UART senden**, wenn ihre Energie zaehlt:
  die Uebertragung kostet Strom und faellt sonst in das Integral.
  `!rig,start` vor der gemessenen Arbeit senden, `!rig,end` danach.
* Peripherie, die an bleiben muss, konstant halten statt takten.

## 3. UART-Protokoll

115200 8N1 auf uart0 (GP0 = TX, GP1 = RX), zeilenweise mit `\r\n`.
Kommaseparierte Records mit einem Key als erstem Feld:

    boot,<name>,chip=<rp2040|rp2350>,sys_clk_khz=<n>,dwt_cyccnt=<yes|no>[,<extra>]
    spec,config=<id>,signals=<n>|<n>|...[,<extra>]
    err,signals,<pin_d0|range|long>             statt spec, wenn die Konfiguration ungueltig ist
    !rig,start                                   Messung starten
    !rig,end                                     Messung beenden

* **Jeder Record der Bibliothek beginnt mit `\r\n`** (boot, spec, err und die
  Steuerzeilen). Das beendet jede angefangene Zeile -- ein `printf` der
  Anwendung ohne Zeilenende, eine vom SWD-Halt abgeschnittene Zeile, ein
  Muellbyte beim Einschalten --, so steht jeder Record auf einer eigenen Zeile.
  Der Host ignoriert leere Zeilen.
* `signals=` listet die Signale, die die Firmware treibt, z. B. `0|1|4`;
  `none` fuer eine reine Strommessung. Namen werden nie uebertragen.
* `config` muss dem `config_id` des Manifests entsprechen, `chip` der `dut`
  des Rigs und `sys_clk_khz` dem Nenntakt des Chips (150 MHz RP2350,
  125 MHz RP2040); jedes Signal aus `signals=` muss in der Registry verdrahtet
  sein. Sonst bricht rig-run den Job ab -- das Manifest ist die Behauptung des
  Einreichers, das Banner die Selbstauskunft der geflashten Firmware.
* `err,signals,<grund>` statt der spec-Zeile: `pin_d0` (ausserhalb 2..22:
  GP0/GP1 sind die UART, signal 7 darf nicht hinter GP29 liegen), `long`
  (`config_id` zu lang: die Zeile wuerde `signals=` verlieren); `range` ist
  fuer ungueltige Signalnummern vorgesehen. Kein Pin wird getrieben, der Host
  bricht den Job ab.
* Eine spec-Zeile mit `chan=` / `markers=` und ohne `signals=` stammt von einer
  aelteren `rig_marker`: "firmware built against an older rig_marker; rebuild".
* Alle uebrigen Zeilen sind Ausgabe der Anwendung. Der Host-Parser ist
  tolerant: unbekannte Zeilen werden mitgeschrieben (`uart.csv`), nie
  verworfen, Steuerzeichen gefiltert.

### 3.1 Steuerereignisse

Eine Zeile ist genau dann ein Steuerereignis, wenn sie nach dem Bereinigen
(Steuerzeichen entfernt, Leerraum an den Enden abgeschnitten) **exakt**
`!rig,start` oder `!rig,end` lautet. Die Erkennung laeuft vor dem toleranten
Parser. Alles andere ist gewoehnliche Ausgabe, wird mitgeschrieben und hat
keine Wirkung:

| Zeile | Wirkung |
|---|---|
| `!rig,start`, `  !rig,start  ` | Steuerereignis `start` |
| `!rig,end` | Steuerereignis `end` |
| `x!rig,start`, `!rig,start,1`, `!rig,started`, `!RIG,START`, `log: !rig,end` | keine (Ausgabe) |

Zeilen, die mit `!rig,` beginnen, sind der Bibliothek vorbehalten; eine
Anwendung schreibt sie nicht selbst, ausser sie will genau dieses Ereignis.

Was der Host mit einem Ereignis macht, haengt vom Zeitpunkt ab:

| Situation | Wirkung |
|---|---|
| Zeile empfangen, bevor rig-run flasht (altes Image, Reste im CDC-Puffer) | nur mitgeschrieben (Phase `preflash`), nie ausgewertet |
| Steuerwort nach dem Flashen, aber vor einer frischen `boot`-Zeile | ignoriert |
| `start` nach frischem, gueltigem Banner | Messung beginnt |
| `start` nach `boot`, aber vor der gueltigen `spec` | Job scheitert: "start before a valid spec line" |
| `end` vor `start` | Job scheitert: "end before start" |
| zweites `start` waehrend der Messung | ignoriert, Warnung |
| `end` waehrend der Messung | Messung endet, `end_reason = "end"` |
| `boot`-Zeile waehrend der Messung (DUT-Reset) | Warnung, Messung laeuft weiter, neues Banner wird geprueft |
| `start = "boot"`: jedes `start` | ignoriert, die Messung beginnt beim Einschalten |
| alles nach dem Ende | nur `uart.csv` (Phase `post`) |

Jedes Ereignis steht mit Zeit, Phase und Wirkung in `uart.csv` (Spalte
`event`) und, bis 100 Stueck, in `meta.toml` (`[[events]]`).

## 4. Firmware-API (`firmware/rig_marker/`)

```c
typedef struct {
    const char *name, *config_id, *extra_boot, *extra_spec;
    uint32_t    sys_clk_khz;
    uint8_t     pin_d0;          /* signal n = GPIO pin_d0 + n = PPK2 Dn; 2..22 */
    uint8_t     signals;         /* bit n: firmware drives signal n; default 0xFF */
} rig_config_t;

void rig_init(const rig_config_t *cfg);           /* clock, UART, boot + spec lines, GPIOs low */
void rig_signal_set(uint8_t n, int level);        /* one signal */
void rig_signal_put(uint8_t mask, uint8_t value); /* several, ONE register write */
void rig_measure_start(void);                     /* emits \r\n!rig,start\r\n, once */
void rig_measure_end(void);                       /* emits \r\n!rig,end\r\n, once, only after start */
const char *rig_chip_name(void);
```

* `rig_init` setzt den Takt (wenn `sys_clk_khz != 0`), oeffnet die UART,
  sendet `boot` und `spec` und schaltet nur die GPIOs der Bits in `signals`
  als Ausgang, low. Bits ausserhalb der Maske blendet `rig_signal_set/put` aus:
  Pins, die die Anwendung anders nutzt, fasst die Bibliothek nie an.
* `rig_measure_start()` und `rig_measure_end()` senden je hoechstens einmal;
  ein zweites `start` oder ein `end` vor `start` sendet nichts. Der Host
  behandelt beide Faelle trotzdem (§3.1), weil eine Anwendung die Woerter auch
  selbst schreiben kann.
* `extra_boot` / `extra_spec`: optionale `key=value,...`, an die Zeile
  angehaengt; ohne CR/LF.

Beispiel: zwei Signale, Messung um die eigentliche Arbeit.

```c
#include "rig_marker.h"

int main(void) {
    rig_config_t cfg = {
        .name = "my_benchmark", .config_id = "my_benchmark",
        .sys_clk_khz = 150000, .pin_d0 = 2,
        .signals = 0x03,                          /* signal 0 und signal 1 */
    };
    rig_init(&cfg);
    prepare();                                    /* nicht gemessen */
    rig_measure_start();
    for (int i = 0; i < 100; i++) {
        rig_signal_set(0, 1); load(); rig_signal_set(0, 0);
        rig_signal_set(1, 1); compute(); rig_signal_set(1, 0);
    }
    rig_measure_end();
    for (;;) { }                                  /* danach nichts Gemessenes mehr */
}
```

## 5. Job: Manifest, Ablauf, Ergebnisse

Ein Bundle ist ein Verzeichnis mit `manifest.toml` und dem `.elf`, das es
nennt:

```toml
[firmware]
elf       = "firmware.elf"
git_sha   = "…"
config_id = "my_benchmark"          # muss der spec-Zeile entsprechen

[rig]
dut = "rp2350"
# rig_id = "rig-b"                 # optional: ein bestimmtes Rig

[measurement]
max_duration_s = 120     # Pflicht, Zahl in (0, 14400]; Obergrenze ab Messbeginn
timeout_s      = 60      # Pflicht, ganze Zahl in (0, 3600]; rig-run-Start bis Messbeginn
# start        = "uart"  # optional: "uart" (Default) | "boot"
```

Schluessel frueherer Versionen (`repeats`, `seconds_per_repeat`, `profile`,
`n_steps`) und jeder unbekannte Schluessel in `[measurement]` werden mit einer
Meldung abgewiesen.

Ablauf mit `start = "uart"`: Versorgung an, Chip erkennen, flashen, die
Firmware bootet und sendet `boot`/`spec`, dann `!rig,start` -- ab hier wird
gemessen. Die Messung endet mit `!rig,end` oder nach `max_duration_s`
(sample-genau), je nachdem, was zuerst kommt. `timeout_s` deckt alles bis zum
Messbeginn ab (Versorgung, Flashen, Booten, Warten auf `start`); kommt bis
dahin kein `start`, scheitert der Job. Danach ist das DUT stromlos und das Rig
frei.

Mit `start = "boot"` prueft rig-run nach dem Flashen zuerst das Banner des
ungemessenen Laufs, schaltet dann aus und wieder ein; die Messung beginnt beim
Einschalten, der Bootvorgang ist Teil der Spanne. Das Banner dieses Laufs muss
binnen 5 s kommen. `!rig,start` wird ignoriert, `!rig,end` beendet die Messung.

Ergebnisse unter `<job>/results/`:

| Datei | Inhalt |
|---|---|
| `trace_current_uA.npy`, `trace_bits.npy` | die Spanne: float32 uA und uint8-Bits (Bit n = `signal n`), 100 kS/s |
| `channels.csv` | Schema 2, je Zeile `signal 0` .. `signal 7` und `total` |
| `uart.csv` | `phase,t,line,event`; Phasen `preflash`, `pre`, `measure`, `post` |
| `meta.toml` | Herkunft, `start_mode`, `end_reason`, `job_status`, `measurement_start/_end`, `duration_s`, `energy_uJ`, `i_mean_uA`, `stream_gap_ms`, Ereignisse |
| `run.log` | Log des Laufs |

`channels.csv`: `schema, signal, driven, edges, n_high, t_high_us,
t_high_total_us, e_high_uJ, e_high_total_uJ, i_high_uA, duty_pct,
t_first_rise_us, t_last_fall_us`. Zeiten relativ zum Messbeginn;
`t_high_us` / `e_high_uJ` sind Mediane ueber die vollstaendigen High-Pulse
(an den Raendern der Spanne angeschnittene zaehlen nicht). Zeile `total`:
`e_high_total_uJ` = Energie der Spanne, `t_high_total_us` = Dauer,
`i_high_uA` = mittlerer Strom. Ein getriebenes Signal ohne Flanken ist ein
Hinweis, kein Fehler. Die Energie ist `3,3 V * Summe(I) * 10 us`.

## 6. Zeitbasis und Genauigkeit

Der PPK2 samplet fest mit 100 kS/s und liefert keine Zeitstempel je Sample.
Der Host stempelt jeden gelesenen Rohblock des PPK2 und jede UART-Zeile mit
derselben monotonen Uhr. Aus den Bloecken schaetzt er den Versatz des
Sample-Stroms (untere Huelle ueber +-2 s um das Ereignis: jedes Sample wurde
vor dem Lesen erfasst) und rechnet die Empfangszeit eines Steuerereignisses,
abzueglich der Uebertragungszeit der Zeile (~1,1 ms bei 115200 Bd), in einen
Sample-Index um. Der Schnitt wartet, bis dieses Sample angekommen ist; nur
wenn das nicht binnen 1 s gelingt, wird geklemmt (`start_cut_clamped_ms` /
`end_cut_clamped_ms` in `meta.toml`, `rigctl check` meldet es).

**Fehlerbudget eines UART-Schnitts (zweiseitig):**

| Anteil | Richtung | Groessenordnung |
|---|---|---|
| CDC-Latenz der Probe fuer die Zeile | Schnitt zu spaet | typ. 1..10 ms |
| minimale Lese-Latenz des PPK2, in der Huelle enthalten | Schnitt zu frueh | wenige ms |
| Restfehler aus der Granularitaet der Rohblocks | beide | wenige ms |
| Drift PPK2 gegen Host im Fenster | beide | <= 100 ppm * 2 s = 0,2 ms |

Erwartet: einige Millisekunden. **Auf Hardware noch zu messen** (RP2040 und
RP2350): der Selbsttest hebt seine erste Flanke genau 50 ms nach `!rig,start`
und sendet `!rig,end` genau 50 ms nach seiner letzten Flanke; `rigctl
selftest` leitet daraus `sync_start_error_ms` / `sync_end_error_ms` ab und
scheitert ausserhalb von +-20 ms. Die gemessenen Werte werden hier
nachgetragen.

Was davon unberuehrt bleibt:

* Das Ende nach `max_duration_s` ist sample-genau.
* Flanken innerhalb der Spanne sind sample-genau (10 us); der UART-Schnitt
  betrifft nur die Summen der Spanne (Energie, Dauer, Zeile `total`).
* Wer eine sample-genaue Spanne braucht, treibt ein eigenes Signal fuer die
  Dauer der Arbeit und wertet dessen Flanken aus (`channels.csv`). Ein Signal
  dafuer ist nicht reserviert.

Verlorene Samples (USB) erhoehen den Versatz: `meta.toml` traegt
`stream_gap_ms` (Versatz am Ende minus Versatz am Anfang), `rigctl check`
meldet mehr als `max(20 ms, 100 ppm * Dauer)`. Luecken unter einigen
Millisekunden sind so nicht aufloesbar.

## 7. DWT-Zyklenzaehler

Die Firmware meldet im Boot-Banner, ob der Zyklenzaehler laeuft
(`dwt_cyccnt=`). Auf dem **RP2350 verfuegbar und verlaesslich**, direkt aus
dem laufenden Chip gelesen:

    DWT_CTRL = 0x40000001   NOCYCCNT (Bit 25) = 0, CYCCNTENA (Bit 0) = 1

Quervergleich gegen die PPK2-Signale: 7502524 Zyklen auf 50017 us ergeben
150,00 MHz, exakt den gemeldeten Systemtakt. Puls- und DWT-Dauer weichen um
**0,0060 %** voneinander ab -- zwei unabhaengige Zeitbasen, die sich
bestaetigen.

Aktivierung:

    DEMCR    |= (1 << 24);   /* TRCENA    */
    DWT_CTRL |= (1 << 0);    /* CYCCNTENA */
    DWT_CYCCNT = 0;

Adressen statt CMSIS-Struktur verwenden (0xE000EDFC, 0xE0001000, 0xE0001004):
die DWT-Definitionen unterscheiden sich zwischen ARMv6-M und ARMv8-M, die
Adressen nicht.

**Offen: der RP2040.** ARMv6-M sieht architektonisch keinen Zyklenzaehler vor,
gemessen ist das hier aber nicht. Faellt `dwt_cyccnt=no` aus, braucht eine
Zyklenmessung auf dem RP2040 eine andere Quelle -- SysTick oder den
Systemtimer.
````

- [ ] **Step 5: Rewrite `README.md`**

Replace the whole content of `README.md` with:

```markdown
# hil-energy-rig

Host-Seite eines Hardware-in-the-Loop-Rigs fuer Energie- und Latenzmessungen
an Mikrocontrollern (Raspberry Pi Pico / Pico 2). Eine Firmware auf dem DUT
treibt bis zu acht Signale (`signal 0` .. `signal 7`) und startet und beendet
die Messung ueber UART; das Rig misst den Strom (PPK2, 100 kS/s) und die
Signale und liefert je Signal Pulsdauer, Energie und Strom.

Die Schnittstelle zwischen Firmware und Rig steht in `INTERFACE.md`. Die zu
messende Firmware baut, wer misst; sie ist hier NICHT enthalten. `firmware/`
enthaelt die Bibliothek `rig_marker` (§ unten) und eine Selbsttest-Firmware,
die alle acht Signale und die UART-Schnittgenauigkeit validiert.

## Aufbau

Siehe `WIRING.md`. Kurzform:

    PC --USB-- Debug Probe --SWD+UART-- Pico <--3V3(Pin 36)-- PPK2 --USB-- PC

Die USB-Buchse des Pico bleibt leer. Seit dem 2026-09-15 haengen vier Rigs
am Rechner, benannt in Anschlussreihenfolge: rig-a Pico (RP2040), rig-b
Pico 2 (RP2350), rig-c Pico W, rig-d Pico 2 W -- je Board eigene Probe und
eigener PPK2, GP2..GP9 an D0..D7 (`signal 0` .. `signal 7`). Zuordnung in
`/srv/rig/registry/rigs.toml`. Die W-Boards teilen sich die `dut` mit ihrem
Basis-Board; wer ein bestimmtes Board braucht, pinnt `rig_id` im Manifest.

## Ablauf eines Jobs

1. Einreichen (`rigctl submit` oder `client/rig-remote`): ein Bundle aus
   `manifest.toml` und `.elf` (`INTERFACE.md` §5).
2. `rigd` reserviert das erste freie, gesunde Rig mit passender `dut` (oder
   das gepinnte `rig_id`) und startet `rig-run`.
3. `rig-run` schaltet die Versorgung ein, erkennt den Chip, flasht; die
   Firmware bootet, sendet `boot`/`spec` und dann `!rig,start` -- ab hier
   wird gemessen.
4. Die Messung endet mit `!rig,end` oder nach `max_duration_s`, je nachdem,
   was zuerst kommt. `timeout_s` begrenzt alles davor (Versorgung, Flashen,
   Booten, Warten auf `start`).
5. Ergebnisse werden geschrieben, das DUT ist stromlos, das Rig frei -- auf
   jedem Weg, auch bei Fehlern, Abbruch und Watchdog.

Mit `start = "boot"` im Manifest beginnt die Messung stattdessen beim
Einschalten nach dem Flashen; der Bootvorgang ist dann Teil der Spanne.

## Skripte

| Datei              | Zweck |
|--------------------|-------|
| `smoke_ppk2.py`    | PPK2-Smoke-Test; Ausgang bleibt aus, ausser mit `--power-on`. `--logic` wertet `signal 0` .. `signal 7` aus. |
| `flash.py`         | `.elf` per openocd/CMSIS-DAP ueber die Probe flashen, Chip-Erkennung, `--power` |
| `uart_collect.py`  | UART-Zeilen von der Probe-Bruecke einsammeln; zeigt Banner und Steuerereignisse `!rig,start`/`!rig,end` |
| `drift.py`         | Langzeitstabilitaet: Mittelstrom, Fensterenergie, Energie je Puls fuer `--signals`, lineare Regression |
| `rigd` / `rigctl` / `rig-run` | Spooler, CLI und Executor -- siehe `docs/DESIGN.md`, Installation in `deploy/INSTALL.md` |
| `rig-analyze`      | `channels.csv` eines fertigen Jobs aus dem gespeicherten Trace neu rechnen (solange der Trace da ist) |
| `client/rig-remote` | client for submitters: submit, wait, check and fetch jobs from your own machine -- see `client/README.md` |
| `rig/`             | gemeinsame Module: Geraetesuche per VID/PID, PPK2 mit eigenem Fetch-Thread, UART-Protokoll, Analyse, Logging |

Logs und CSVs der Handwerkzeuge landen mit Zeitstempel in `logs/`.

## Ergebnisse

Ergebnisse eines Jobs liegen unter `/srv/rig/spool/done/<job-id>/results/`
(gescheiterte unter `failed/`, mit allem, was bis dahin geschrieben war):

| Datei | Inhalt |
|---|---|
| `channels.csv` | Schema 2: je `signal 0` .. `signal 7` Flanken, vollstaendige High-Pulse, Median-Dauer und -Energie je Puls, Summen, Strom, Tastgrad, erste/letzte Flanke; Zeile `total` mit Energie, Dauer und mittlerem Strom der Spanne |
| `uart.csv` | jede UART-Zeile mit Empfangszeit: `phase,t,line,event` (`preflash`, `pre`, `measure`, `post`) |
| `meta.toml` | Herkunft (Chip, Seriennummern, Verdrahtung, Versionen), `start_mode`, `end_reason`, `job_status`, Messbeginn/-ende, Dauer, Energie, `stream_gap_ms`, Steuerereignisse |
| `trace_current_uA.npy`, `trace_bits.npy` | rohe Samples der Spanne: float32 uA und uint8 (Bit n = `signal n`), 100 kS/s; nach `trace_retention_days` geloescht |
| `run.log` | Log des Laufs |

Ein Trace braucht rund 1,8 GB je Stunde Spanne (bis 7,2 GB bei 4 h). Auch
nach einem abgebrochenen Job ist er lesbar (Laenge aus der Dateigroesse);
`meta.toml` sagt dann `end_reason = "incomplete"`. Plots aus diesen Dateien
gehoeren zum jeweiligen Benchmark, nicht hierher; das Rig haelt nur die
Formate stabil (`channels.csv` traegt die Schemanummer). Ergebnisse aelterer
Versionen (`energy.csv`, `trace_<n>.npz`) bleiben lesbar, werden aber nicht
neu ausgewertet.

`rigctl check <job-id>` prueft einen fertigen Job: Dateien vollstaendig,
`end_reason` `end` oder `max_duration`, kein geklemmter Schnitt,
`stream_gap_ms` in der Toleranz, Schema 2. Getriebene Signale ohne Flanken,
ignorierte Ereignisse und Neustarts des DUT sind Hinweise, keine Fehler.

## Konventionen

* Python ausschliesslich ueber `uv` (`uv run python <skript>.py`).
* Serielle Geraete werden ueber USB-VID/PID gesucht, nie ueber `ttyACM0`:
  Probe (`2e8a:000c`) und PPK2 (`1915:c00a`) enumerieren beide als CDC-ACM.
* Der PPK2-Ausgang startet immer aus; `Ppk2Rig` schaltet ihn auf jedem
  Exit-Pfad wieder ab.
* Release: Version in `pyproject.toml` und `rig/__init__.py` bumpen (ein
  Test haelt beide gleich), `uv lock`, auf `master` pushen. Der Workflow
  `.github/workflows/release.yml` laesst die Tests laufen und legt dann Tag
  `v<version>` und ein GitHub-Release an, falls der Tag noch fehlt. Firmware,
  die `rig_marker` per FetchContent einbindet, pinnt diesen Tag.
* Deployment: `sudo rig-install` holt den neuesten Tag von GitHub nach
  `/opt/hil-energy-rig` (`sudo rig-install master` fuer einen Vorabstand).
  `rigctl version` zeigt installierte Version, Firmware-Stempel und den
  neuesten Tag; ein taeglicher Timer meldet neue Tags per Telegram, deployt
  aber nie von selbst (`deploy/INSTALL.md`, Abschnitte Versions und
  Upgrading).

## Tests

    uv run pytest -q                  # ohne Hardware, inkl. Fake-Backend-End-to-End durch rigd
    rigctl selftest rig-a --runs 5    # mit Hardware: fuenf Selbsttest-Jobs, alle acht Signale, Schnittgenauigkeit

## Firmware bauen

    cd firmware
    cmake -S . -B build -G Ninja -DPICO_SDK_PATH=/home/leo/work/pico-sdk
    cmake --build build
    # -> build/rig_selftest.elf (PICO_BOARD=pico; -DPICO_BOARD=pico2 fuer den RP2350)
    # Handbauten laufen ueber rigctl selftest <rig> --elf <pfad>

Fuer das Deployment baut `deploy/install.sh` die Selbsttest-Firmware selbst
aus den von GitHub geholten Quellen (ein Elf je DUT); der Handbau hier ist
nur fuer die Entwicklung. Die Selbsttest-Firmware sendet `!rig,start`, hebt
50 ms spaeter in 20 Rahmen zu 100 ms alle acht Signale mit einem gemeinsamen
Registerschreibzugriff und laesst `signal n` nach (n+1) ms fallen -- jeder
Draht hat seine eigene Signatur, eine Vertauschung faellt auf --, und sendet
50 ms nach der letzten Flanke `!rig,end`. `rigctl selftest` prueft Pulszahl,
Pulsbreiten, gemeinsame Flanke, die Schnittgenauigkeit (+-20 ms) und die
Streuung ueber die Jobs.

## rig_marker: Signale und UART aus der Firmware

`firmware/rig_marker/` ist die Bibliothek, mit der eine Firmware an das Rig
andockt (`INTERFACE.md` §4). Sie treibt `signal 0` .. `signal 7` (GPIO
`pin_d0` .. `pin_d0+7`, Default GP2; nur die Bits in `cfg.signals`), sendet
`boot`/`spec` und die Steuerzeilen. Die Selbsttest-Firmware benutzt sie
selbst, `rigctl selftest` validiert damit die Bibliothek bei jedem Lauf.
Host-Backend (`cc`, stdout) fuer Tests ohne Hardware:
`tests/test_rig_marker_host.py`.

    rig_config_t cfg = { .name = "my_benchmark", .config_id = "my_benchmark",
                         .sys_clk_khz = 150000, .pin_d0 = 2, .signals = 0x01 };
    rig_init(&cfg);
    rig_measure_start();
    rig_signal_set(0, 1); work(); rig_signal_set(0, 0);
    rig_measure_end();

## Toolchain auf diesem Host

| Werkzeug | Version / Ort |
|----------|---------------|
| openocd  | 0.12.0+dev-gacff23f (Fork raspberrypi/openocd, Branch `rpi-common`), gebaut nach `~/.local/opt/openocd`, Symlink in `~/.local/bin` |
| arm-none-eabi-gcc | 10.3.1 (Ubuntu-Paket) -- reicht fuer Cortex-M33 / FPv5-SP-D16 |
| pico-sdk | 2.3.0 unter `~/work/pico-sdk` |
| uv       | 0.5.20 |
| nRF Connect for Desktop | 5.4.0 AppImage unter `~/.local/opt`, Start via `nrfconnect` |

Ubuntus openocd-Paket (0.11) bringt **kein** `target/rp2350.cfg` mit, das
Upstream-0.12.0 ebenfalls nicht -- deshalb der Raspberry-Pi-Fork. Der Build
brauchte `--enable-internal-jimtcl` (jimtcl kommt als Submodul mit) und
`git submodule update --init --recursive`.

Gegenprobe, dass die Configs gefunden werden:

    $ openocd -c "puts [find target/rp2350.cfg]; shutdown"
    /home/leo/.local/opt/openocd/bin/../share/openocd/scripts/target/rp2350.cfg

## Validierung des Rigs (2026-09-01, DUT: Pico 1 / RP2040)

Alle Gates aus der Inbetriebnahme sind durchlaufen. Kernzahlen (damalige
Selbsttest-Firmware, 10-Hz-Puls auf D0):

| Groesse | Wert |
|---------|------|
| Samplerate | 100 kSa/s (10 us), Ausbeute damals 96,7 % im Sammelfenster (behoben, s. u.) |
| Puls auf D0 | 50,3 % High-Anteil, 10 Hz, 30 vollstaendige Pulse in 3 s |
| Pulsdauer | median 50,34 ms, Streuung 0,000 ms |
| **Signal-zu-Strom-Versatz** | **+30 us** (3 Samples) -- Halbwert des Stromanstiegs relativ zur Flanke |
| Strom high / low | 26302 uA / 23925 uA |
| Energie je Puls | median 4,52 mJ |

Zwei Befunde, die das Messdesign betreffen:

**1. Stromschwellen taugen nicht zur Zuordnung.** Der Kontrast zwischen
Rechnen und Warten betraegt auf dem RP2040 nur rund 10 %, weil bei `sleep_ms()`
zwar der Kern haelt, aber alle Takte weiterlaufen. Ein ungeglaetteter
Schwellwert auf dem Rohstrom findet 6953 Hz -- reines Rauschen. Die
Zuordnung MUSS ueber die Signal-GPIOs laufen.

**2. Fremdverbraucher erscheinen als bimodale Energie, nicht als Streuung.**
Die Onboard-LED des Selbsttests zieht 2,63 mA und verschiebt die Energie je
Puls um 10,5 % (4,52 mJ gegen 4,09 mJ), in Bloecken von 10 Pulsen
entsprechend ihrem 1-Hz-Takt. Wer nur Mittelwert und Standardabweichung
anschaut, haelt das faelschlich fuer Rauschen. Peripherie waehrend der Messung
konstant halten (`INTERFACE.md` §2).

## Pulsdauern gegen Sollwerte (2026-09-01, DUT: Pico 2 / RP2350)

Die damalige Selbsttest-Firmware gab Pulse vor, deren Dauer sie selbst
festlegte -- die Host-Auswertung war damit gegen bekannte Sollwerte pruefbar.

| Signal | Pulse/Rahmen | t gemessen | t Soll | Abweichung |
|--------|--------------|------------|--------|------------|
| D1 | 10 | 2000,0 us | 2000 us | **0,00 %** |
| D2 | 10 | 2500,0 us | 2500 us | **0,00 %** |
| D3 | 10 |  500,0 us |  500 us | **0,00 %** |

Energiebilanz je Rahmen: 3,0874 mJ gesamt gegen 3,0870 mJ Summe der Pulse,
also 0,01 % nicht zugeordnet. Bis 2026-09-01 fehlten Pulse, die exakt auf
einer Flanke des umschliessenden Rahmens begannen oder endeten (`np.diff`
ueber einen Ausschnitt sieht diese Flanke nicht); die Analyse zaehlt seitdem
jeden vollstaendigen Puls.

## Sample-Ausbeute: von 96,7 % auf 100 %

`collect()` brach urspruenglich nach Wanduhr ab und lieferte reproduzierbar
290000 statt 300000 Samples bei 3 s Fenster. Die fehlenden 10000 Samples sind
exakt 0,1 s -- und damit exakt `buffer_chunk_seconds` von `PPK2_MP`: dessen
Hintergrund-Thread gibt die Daten blockweise heraus, und der letzte, noch
nicht uebergebene Block ging bei jedem Aufruf verloren.

Seit v0.5.0 liest `Ppk2Rig` den PPK2 mit eigenem Fetch-Thread: jeder Rohblock
wird mit der monotonen Uhr gestempelt und gezaehlt, nichts wird stillschweigend
verworfen, leere Lesevorgaenge werden nie dekodiert. `collect()` der
Handwerkzeuge zaehlt in Samples, nicht nach Wanduhr. Fuer Integrale zwischen
Flanken war der alte Verlust folgenlos -- fuer absolute Energien ueber eine
ganze Spanne waere er ein systematischer Fehlbetrag von 3,3 % gewesen.

## Langzeitstabilitaet (10 Minuten, 44 Stichproben)

Gemessen mit `drift.py`: DUT durchgehend versorgt, alle 15 s ein 2-Sekunden-
Fenster.

| Kennzahl | Drift ueber 10 min |
|----------|--------------------|
| Mittelstrom      | **-0,016 %** |
| Energie je Puls  | **-0,016 %** |

Keine messbare thermische Drift. Eine Kampagne mit vielen Messpunkten
hintereinander bekommt also keinen systematischen Fehler durch die
Reihenfolge der Messungen.

**Aber:** die erste Stichprobe nach dem Einschalten faellt heraus. Sie
enthaelt noch den Bootvorgang, liefert 18 statt 19-20 Pulse und einen
Mittelstrom von 14289 statt 16965 uA. Wer sie mitrechnet, bekommt eine
Regressionssteigung von +35 uA/min und haelt das fuer Erwaermung -- es ist
eine einzige Stichprobe. `drift.py` verwirft deshalb das erste Fenster nach
dem Einschalten. `rig-run` misst ohnehin erst ab `!rig,start`; mit
`start = "boot"` ist der Bootvorgang gewollt Teil der Spanne.

Die Energie je Puls war gegen den Effekt weitgehend immun (310,85 gegen
311,34 uJ, also 0,16 %), weil sie nur ueber vollstaendige Pulse integriert;
der Mittelstrom ueber das ganze Fenster zeigte 18 % Abweichung. Das ist das
Argument fuer Integrale zwischen Signalflanken in einem Satz.

## Aufloesungsvermoegen

Wiederholstreuung ueber 10 Wiederholungen: **0,02 bis 0,03 %** bei der
Energie je Puls. Zwei Messpunkte, die sich um 1,21 % unterschieden, wurden mit
rund vierzigfachem Abstand zum Rauschen getrennt.

Praktisch heisst das: Unterschiede ab etwa **0,1 %** sind belastbar messbar.
```

- [ ] **Step 6: Update `WIRING.md` (signal names, selftest, gate 7)**

Only three parts change: section 4, the sentence about the VCC bridge, and step 7 of section 7. Sections 0–3, 5 and 6 stay as they are.

Save the script below as a scratch file and run it from the repo root with `uv run --frozen python <script>`. Every edit must match exactly once, so a file that has drifted fails loudly. Expected output: `WIRING.md updated`.

```python
import pathlib

p = pathlib.Path("WIRING.md")
text = p.read_text()
EDITS = [
("## 4. Marker -- GP2..GP9 an PPK2 Logic Port D0..D7\n",
 "## 4. Signale -- GP2..GP9 an PPK2 Logic Port D0..D7\n"),
("""| Pico          | PPK2 Logic Port | Bedeutung (rig_marker-Default)  |
|---------------|-----------------|---------------------------------|
| Pin 4  = GP2  | D0              | window                          |
| Pin 5  = GP3  | D1              | forward                         |
| Pin 6  = GP4  | D2              | backward                        |
| Pin 7  = GP5  | D3              | optim                           |
| Pin 8  = GND  | --              | Masse, NICHT D4 -- nicht mitzaehlen |
| Pin 9  = GP6  | D4              | frei (Selbsttest: s4)           |
| Pin 10 = GP7  | D5              | frei (Selbsttest: s5)           |
| Pin 11 = GP8  | D6              | frei (Selbsttest: s6)           |
| Pin 12 = GP9  | D7              | frei (Selbsttest: s7)           |
| Pin 3  = GND  | GND             |                                 |
| Pin 36 = 3V3  | VCC             |                                 |

Seit dem 2026-09-15 sind alle vier Rigs so verdrahtet (Registry `wiring = 1`).
Abnahme: `rigctl selftest <rig>` prueft in einem Lauf alle acht Kanaele;
D4..D7 tragen je eine eigene Pulsbreite (1/2/3/4 ms) mit gemeinsamer
Flanke, ein vertauschter oder toter Draht faellt auf (seit v0.3.0; davor
getrennt mit `--hi`). Die Spalte "Bedeutung" ist die Default-Belegung von
`rig_marker`; die Firmware kann jede Rolle auf jeden Kanal legen.
""",
"""| Pico          | PPK2 Logic Port | Signal                          |
|---------------|-----------------|---------------------------------|
| Pin 4  = GP2  | D0              | signal 0                        |
| Pin 5  = GP3  | D1              | signal 1                        |
| Pin 6  = GP4  | D2              | signal 2                        |
| Pin 7  = GP5  | D3              | signal 3                        |
| Pin 8  = GND  | --              | Masse, NICHT D4 -- nicht mitzaehlen |
| Pin 9  = GP6  | D4              | signal 4                        |
| Pin 10 = GP7  | D5              | signal 5                        |
| Pin 11 = GP8  | D6              | signal 6                        |
| Pin 12 = GP9  | D7              | signal 7                        |
| Pin 3  = GND  | GND             |                                 |
| Pin 36 = 3V3  | VCC             |                                 |

`signal n` liegt auf GPIO `pin_d0 + n` (`rig_marker`-Default `pin_d0 = 2`)
und am PPK2-Eingang Dn; die Namen vergibt der Host, die Firmware legt nur
fest, welche Signale sie treibt und was sie bedeuten (`INTERFACE.md` §1).
Die Registry haelt die Zuordnung je Rig in `logic_map` (`d0 = "GP2"` ...).

Seit dem 2026-09-15 sind alle vier Rigs so verdrahtet (Registry `wiring = 1`).
Abnahme: `rigctl selftest <rig> --runs 5` prueft alle acht Signale: sie
steigen mit einer gemeinsamen Flanke, `signal n` faellt nach (n+1) ms --
jeder Draht hat seine eigene Pulsbreite, ein vertauschter oder toter Draht
faellt auf.
"""),
("Mit Bruecke: 50,3 % High-Anteil bei 10 Hz, wie von der Firmware ausgegeben.",
 "Mit Bruecke: 50,3 % High-Anteil bei 10 Hz, wie von der Firmware ausgegeben\n(damalige Selbsttest-Firmware)."),
("7. `rigctl selftest <rig>` -> Abnahme aller acht Kanaele D0..D7",
 "7. `rigctl selftest <rig> --runs 5` -> Abnahme aller acht Signale (signal 0..7 an D0..D7)\n   und der Genauigkeit des UART-Schnitts"),
]
for old, new in EDITS:
    assert text.count(old) == 1, old[:60]
    text = text.replace(old, new)
p.write_text(text)
print("WIRING.md updated")
```

- [ ] **Step 7: Rewrite `docs/DESIGN.md`**

These parts keep their content: §1–§3, §7, §9 items 1–5, and Appendix A (the rigd and spool parts).

These parts are rewritten:
- the title, the header and the §2 table
- §4: manifest, retention, results
- §5: watchdog, termination
- §6: rig-run
- §8: tests, selftest
- §9 item 6 and §10

Replace the whole content of `docs/DESIGN.md` with:

````markdown
# hil-energy-rig — Measurement Job Spooler Design

Status: **approved** (design review Leo + Claude, 2026-09-02); §4–§6 and §8
revised 2026-10-09 for UART-controlled measurement spans and the generic rig
(spec `docs/superpowers/specs/2026-10-09-uart-control-generic-rig-design.md`).
Scope: host-side orchestration for the HIL energy/latency rig(s) on the lab
workstation. The firmware under test is built by the submitters and out of
scope here; its contract with the rig is `INTERFACE.md`. Empirical contracts
below are sourced from the 2026-09-02 discovery report (see `logs/` in this
repo) and the 2026-10-09 spec.

## 1. Goals and constraints

- Multiple submitters (students with SSH accounts on the workstation) within
  ~3 weeks of this design; multiple rigs (PPK2 + Debug Probe + Pico) soon after.
- Workstation is reachable only inside the uni network / via VPN; jobs must
  survive client disconnects and be fetched later.
- Submitters build firmware themselves: a job carries a prebuilt `.elf` plus a
  manifest. The workstation is a pure measurement executor.
- The executor is scheduler-agnostic; the group plans a Slurm rollout and this
  spooler will migrate onto it (Appendix A). The spool layer is deliberately
  thin and disposable; registry, job contract, and executor are the durable parts.

## 2. System overview

Entry points in this uv project (repo adopted from the 2026-09-01 rig
bring-up; `measure.py` + `rig/` were refactored into the executor):

| Entry point | Role |
|---|---|
| `rigd` | daemon (systemd, dedicated user): consumes the queue, allocates rigs, watchdog, health, notifications |
| `rigctl` | CLI on the workstation: `submit` / `list` / `status` / `cancel` / `check` / `selftest` / `version` |
| `rig-run` | executor: (rig-id, job-dir) → measurement → results written into the job-dir |
| `rig-analyze` | recomputes `channels.csv` of a finished job from its stored trace |

Clients install nothing. Submit = `rsync` the bundle into per-user staging +
`ssh <ws> rigctl submit <dir>`; fetch = `rsync` from `done/`.
`client/rig-remote` wraps exactly these commands in one bash script (ssh +
rsync only), so the client side still installs nothing.
Only the `rigd` user (and leo) can access the USB devices; submitters never touch hardware —
they only talk to the queue.

## 3. Rig registry and device identity

`/srv/rig/registry/rigs.toml`, writable by root/leo only — the single source
of truth for "which node is wired how":

```toml
[rig-a]
dut          = "rp2040"            # matching key for jobs
probe_serial = "E6647C740353882E"  # CMSIS-DAP serial (present 2026-09-15)
ppk2_serial  = "D1B1D4A83E57"
wiring       = 1                   # bumped on every rewiring; stamped into results
logic_map    = { d0 = "GP2", d1 = "GP3", d2 = "GP4", d3 = "GP5", d4 = "GP6", d5 = "GP7", d6 = "GP8", d7 = "GP9" }
notes        = "Pico (RP2040), 3V3 pin 36 -> PPK2 VOUT + logic VCC, connected 2026-09-15"
# selftest_e_frame_uJ = [lo, hi]   # optional band for rigctl selftest, set once measured
# selftest_spread_pct = 0.5        # optional, default 0.5
```

`logic_map` keeps the physical keys `d0`…`d7` (PPK2 inputs); the host names
the signal on `Dn` `signal n` everywhere a human reads it, and results record
both (`meta.toml` `[signals."signal n"]` with `ppk2` and `gpio`).

Since 2026-09-15 the workstation has four rigs, named in connection order:
rig-a Pico (RP2040), rig-b Pico 2 (RP2350), rig-c Pico W (RP2040), rig-d
Pico 2 W (RP2350), each with its own probe and PPK2 and the same GP2..GP9 →
D0..D7 wiring. Jobs in `done/` from before that date carry `rig_id = "rig-a"`
for the Pico 2; their `meta.toml` records `dut` and both serials. The W boards
share the `dut` key with their base board, so a job that must run on a
specific board pins `rig_id` in its manifest.

- **Device resolution at runtime, by USB VID/PID + serial + interface number —
  never cached ttyACM numbers** (they wander between plug events). The PPK2
  exposes two CDC interfaces with the same serial; only the one with the lower
  `bInterfaceNumber` is the measurement port. The probe exposes one CDC tty
  (UART bridge); its CMSIS-DAP function is raw USB, not a tty.
- udev rules move from `plugdev`+`uaccess` to `GROUP="rig", MODE="0660"`
  (`uaccess` is seat-bound and does not apply to a daemon) and match
  `ID_USB_INTERFACE_NUM` so symlinks are unambiguous per function.
- **Verification over assumption**: board swaps are silent and two different
  probe serials were observed on 2026-09-01. `rig-run` verifies the detected
  chip against the registry `dut` and the probe serial against
  `probe_serial`; any mismatch aborts the job with a clear error instead of
  silently measuring the wrong hardware.
- **Health check** (daemon start + before every claim): probe present per
  serial, PPK2 responds (output stays off). An unhealthy rig goes
  `unavailable` (in-memory), fires a notification on the healthy→unhealthy
  transition, and is retried every few minutes; its jobs simply stay queued
  while other rigs keep working.

## 4. Job contract and spool layout

```
/srv/rig/
  registry/rigs.toml
  spool/
    staging/<user>/            # rsync target, 0700, owned by the user
    queue/<job-id>/            # waiting (FIFO by job-id)
    running/<rig-id>/<job-id>/ # exactly one job per rig
    done/<job-id>/
    failed/<job-id>/           # incl. canceled; error.txt states why
  logs/rigd.log
```

**The directory location IS the job status** — there is no status file that
could diverge. `rigctl status`/`list` only read the filesystem. Lifecycle:
`queue → running → done | failed`. `rigctl cancel`: queued job → `failed/`
with a note (an atomic rename; if `rigd` claims the job first, `rigctl`
reports that and the user cancels again); running job → `rigctl` drops a
`cancel.request` file into the job dir, `rigd` sees it on its next tick and
stops the job (§5), PPK2 output off, → `failed/`. Submitters never signal
`rigd`'s processes directly.

Job-ID: `YYYYMMDD-HHMMSS-<user>-<4hex>` — sortable, so FIFO comes for free.

**Retention:** job directories in `done/` and `failed/` are kept; only the
raw traces (`results/trace_*.npy`, and `trace_*.npz` of jobs from before
v0.5.0 — the one thing that grows: ~1.8 GB per hour of measurement span, up
to 7.2 GB for a 4 h job) are deleted by `rigd`'s health sweep once older than
`trace_retention_days` (rigd.toml, default 30, 0 = keep forever). Submitters
who need the raw evidence rsync it out within that window. `channels.csv`,
`meta.toml`, `uart.csv` and `run.log` stay, so every job remains auditable.

Two files with distinct authorship in every bundle:

```toml
# manifest.toml — written by the SUBMITTER (INTERFACE.md §5)
[firmware]
elf       = "firmware.elf"
git_sha   = "…"               # provenance, mandatory
config_id = "my_benchmark"    # must equal the firmware's spec line

[rig]
dut = "rp2350"                # matching requirement
# rig_id = "rig-b"            # optional: pin a specific rig (rig-b = Pico 2)

[measurement]
max_duration_s = 120          # mandatory, (0, 14400]: upper bound counted from the measurement start
timeout_s      = 60           # mandatory, int (0, 3600]: rig-run start -> measurement start
# start        = "uart"       # optional: "uart" (default, firmware sends !rig,start) | "boot"
# note: the PPK2 sample rate is fixed (100 kS/s) and therefore not a job
# parameter; the effective rate is recorded in results/meta.toml
```

One job is one measurement span. Keys of earlier versions are rejected with
the replacement named: `repeats` / `seconds_per_repeat` ("one span per job;
set max_duration_s"), `profile` / `n_steps` ("analysis profiles were removed;
the rig is generic"); any other unknown key in `[measurement]` is rejected too,
so a typo never silently becomes a default.

```toml
# job.toml — written by the SYSTEM (rigctl/rigd)
job_id = "20260902-141503-leo-a3f1"
submitter = "leo"
submitted = "…"   started = "…"   finished = "…"
rig_id = "rig-b"
wiring = 1                    # stamped from the registry
rigd_version = "0.5.0"
```

`rigctl submit` validates (mandatory manifest fields and the bounds above,
`.elf` present and a plain filename, `dut` known in the registry, a pinned
`rig_id` present in the registry with that same `dut`, no symlinks, none of
the system-written names `results/ job.toml error.txt cancel.request`
present), changes the bundle's group to the queue's group and enforces
`g+rwX` on it (files made under the user's `0700` staging dir carry the
user's primary group, which `rigd` is not in), assigns the job-id, and
**renames atomically** from staging into `queue/` — a half-uploaded bundle
can never be claimed because `rigd` never looks at `staging/`; `submit` is the
user's explicit "upload complete".

Results, written by `rig-run` into the job dir:

```
results/
  trace_current_uA.npy  # the span: float32 uA, streamed to disk; header rewritten
  trace_bits.npy        # with the final length at cleanup; uint8, bit n = signal n
                        # (deleted by rigd after trace_retention_days, default 30)
  channels.csv          # schema 2: one row per signal 0 .. signal 7 plus total
  uart.csv              # phase,t,line,event; streamed (flushed per poll)
  meta.toml             # provenance (chip, serials, sys_clk, ppk2-api version,
                        # wiring, timestamps) + start_mode, end_reason, job_status,
                        # measurement_start/_end, duration_s, energy_uJ, stream_gap_ms,
                        # setup_s, events; provisional at measurement start, final at cleanup
  run.log
```

Readers (`open_trace()`, used by the analysis, `rig-analyze` and `rigctl
check`) take the trace length from the file size, so a job killed hard still
leaves a readable trace and a provisional `meta.toml` with `end_reason =
"incomplete"`.

## 5. rigd

Single process, systemd unit (`User=rigd`, `Restart=on-failure`), **no
database — the spool filesystem is the entire state**, which makes every
restart trivially correct.

- **Loop (polling, ~2 s):** read queue sorted by job-id (= FIFO). For every
  idle, healthy rig: take the oldest matching job (`dut` match, or forced
  `rig_id`), claim via atomic rename into `running/<rig-id>/`, spawn
  `rig-run` in its own process group. One job per rig; rigs run in parallel.
  A queued job whose manifest no longer parses goes to `failed/` with the
  reason instead of being skipped forever; a claim whose spawn fails goes to
  `failed/` too — nothing may sit in `running/` untracked.
  No inotify — with job runtimes in minutes, polling is simply more robust.
- **Limits live in rig-run** (`timeout_s`, `max_duration_s`), where the data
  can still be saved. The rigd **watchdog** is the last resort, in two stages:
  before the measurement starts (no `results/.measuring` yet) it kills at
  `spawn + timeout_s + START_GRACE_S (60 s)`; while measuring at
  `t_measuring + max_duration_s + POST_BASE_S (120 s) + POST_FACTOR (0.25) ·
  max_duration_s` (the analysis time grows with the span).
- **Stopping a job** (cancel, watchdog, shutdown) is two-phase and never
  blocks the loop: `killpg(SIGTERM)`, remember when and why, return. rig-run
  handles SIGTERM at a safe point and runs its cleanup (§6). A later tick sends
  SIGKILL once `TERM_GRACE_S = 5 s` passed; the job is finished — PPK2 output
  off via `force_off`, → `failed/` + `error.txt` with the stored reason — only
  after the child has been reaped. `shutdown()` sends SIGTERM to all groups,
  waits one shared grace period, SIGKILLs survivors, then finishes each;
  `rigd.service` has `TimeoutStopSec = 60` to cover that. The PPK2-off step
  runs after *every* job end, however it ended — the DUT is guaranteed
  unpowered between jobs.
- **Crash recovery at startup:** anything still in `running/` is by
  definition dead → PPK2 outputs of the affected rigs off, job → `failed/`
  ("rigd restart during run"). Measurements are not resumable by design: the
  partial trace stays readable as evidence, but the job is failed;
  resubmitting costs one command.
- **Notifications:** a configurable **notify hook** in `rigd.toml` — a shell
  command receiving event type + rig + short text, so the channel lives in
  config, not code. Shipped hooks: `rig-telegram` (default; a bot token and a
  chat id, no mail infrastructure) and `rig-mail` (sendmail/msmtp, needs a
  relay the uni network accepts). Debounced:
  one message per healthy→unhealthy transition, not per retry; also fired on
  job-failure streaks. `rigd` cannot report its own death: systemd
  `OnFailure=rig-notify@%n.service` fires the same hook when restarts are
  exhausted.

## 6. rig-run

The DUT controls the measurement over UART (`INTERFACE.md` §3): the firmware
sends `!rig,start` when the work to measure begins and `!rig,end` when it is
done; `max_duration_s` bounds the span. rig-run knows no application model:
it measures current and all eight signals inside the span and writes the same
figures for every signal (`channels.csv`).

Invocation: `rig-run --rig <rig-id> <job-dir>` (rig-id alternatively via
environment — exactly the later Slurm prolog interface). Reads registry +
manifest, writes `results/` into the job dir, exit code is the verdict. It
knows nothing about queue or spool and stays hand-invocable (the smoke-test
path).

**Structure.** One thread runs a state machine; two producer threads only fill
queues: the UART reader (one stamp per completed line, `exclusive=True` port)
and the PPK2 fetch thread (each raw read stamped and queued, nothing dropped,
empty reads never decoded). Every wait — settle, openocd, boot-off pause —
goes through one `pump()` that polls meter and UART every 20 ms, feeds the
state machine and checks the cancel flag, so the meter is never starved for
more than 0.5 s. openocd runs as a child process waited on inside `pump()` and
killed when its time budget runs out.

**`start = "uart"` (default):**

1. **Preflight:** manifest, registry, backend health, and free disk space on
   the job filesystem ≥ `max_duration_s · 0.55 MB + 100 MB` (fail fast with the
   numbers). The rig-run start is the base of `timeout_s`.
2. **Open devices:** resolve PPK2 and probe by VID/PID + serial + interface
   number; open the PPK2 with **stop + drain first** (it keeps streaming after
   killed jobs; a stale stream kills the next session with a decode error),
   output off as the defined starting state. Drain the UART actively
   (`reset_input_buffer()` is not enough — the CDC bridge buffers across jobs),
   start the one UART reader of this job, start sampling.
3. **Power & flash:** 3.3 V on → **1.0 s settle** → detect the chip with
   openocd (`adapter serial <probe_serial>`), verify it against the registry
   `dut` → flash (`program … verify reset exit`). Order is mandatory: SWD
   without power, or too early after power-on, fails with misleading errors
   (the DUT has no other supply). Each openocd call gets the budget
   `min(60 s, remaining timeout_s)`; running out names the step ("timeout_s=60
   exhausted during flash, attempt 2/3"). Step durations go into `meta.toml`
   (`setup_s`).
4. **Wait for start** until `timeout_s` is used up. Lines received before the
   flash belong to the old image and are only logged; a banner counts only if
   its `boot` line arrived after the flash began. The banner is validated on
   each fresh `spec`: `chip` against the registry `dut`, `sys_clk` against the
   nominal clock of that DUT (150 MHz RP2350, 125 MHz RP2040), `config`
   against the manifest `config_id`, every signal in `signals=` against the
   registry `logic_map`, an `err` record or an old-format spec line fails at
   once. The manifest is a *claim* by the submitter; the banner is the flashed
   firmware's *self-description* — both must agree, which turns three silent
   errors loud (wrong .elf, stale firmware, wiring drift). Event rules
   (`end` before `start`, `start` before `spec`, duplicates, look-alikes):
   `INTERFACE.md` §3.1. No start in time → the job fails ("no measurement start
   within timeout_s=…"), the UART log is kept.
5. **Measure:** the start event is mapped to a sample index (time base below);
   samples before it are discarded, from it on the span streams to the trace
   files. `results/.measuring` and a provisional `meta.toml` are written. The
   span ends at the earliest of: `!rig,end`; the sample count reaching
   `max_duration_s · 100 kS/s` (sample-exact — counting samples, never
   wall-clock time); a wall-clock backstop `max_duration_s + 2 s`
   (`ended_by_wall_clock = true`: the stream lost samples). A meter that
   delivers nothing for 1 s, or whose fetch thread died, is an error.
6. **Drain and post:** keep pumping until the trace holds the end index (at
   most 1 s, else clamp and record it), truncate there, read the UART 0.3 s
   longer (phase `post`), stop sampling.
7. **Cleanup, unconditionally and in this order:** stop the meter and close
   both devices (PPK2 output off, ports closed, reader joined) before any slow
   I/O; finalize the trace headers; close `uart.csv`; then the analysis
   (streamed over the memory-mapped trace in blocks of 10⁷ samples, exact
   medians) and the final `meta.toml`, written atomically. Each step runs on
   its own; the first exception is the job's error, later ones are listed as
   `cleanup_errors`. SIGTERM/SIGINT only set a cancel flag that `pump()` turns
   into a clean stop at a safe point; during cleanup both are ignored, so a
   second signal cannot cut the power-off or the meta write.

**`start = "boot"`:** steps 1–3 as above, then a **pre-check**: the banner of
the unmeasured post-flash run must arrive and validate within `timeout_s` (a
wrong, silent or crashing image fails here without spending
`max_duration_s`). Then power off, 0.2 s pause, power on: the span starts at
the sample mapped from power-on, so the cold boot is measured. The measured
boot's banner must validate within 5 s, `!rig,start` is ignored, `!rig,end`
ends the span.

**Time base.** The PPK2 samples at a fixed 100 kS/s without per-sample host
time stamps. Every raw read k gives the cumulative sample count `N_k` and its
monotonic stamp `t_k`; since every sample was acquired before it was read,
`t_k − N_k · 10 µs` bounds the stream's start offset from above. The offset
for an event is the minimum of these bounds over reads within ±2 s of it; the
event's sample is `(t_event − transmission time of the line − offset) / 10 µs`.
A cut whose sample has not arrived yet is pending until it has. Expected error
of a UART cut: a few ms (probe CDC latency late, minimal PPK2 read latency
early, read granularity, drift ≤ 0.2 ms) — to be confirmed on hardware by the
selftest (`sync_start_error_ms`, `sync_end_error_ms`, tolerance ±20 ms). The
`max_duration_s` end and all signal edges inside the span are sample-exact.
`stream_gap_ms` (offset at the end minus offset at the start) shows lost
samples. Details: `INTERFACE.md` §6.

## 7. Multi-user model

Two groups with distinct jobs, so submitters can never touch hardware:

- **`rig`** (device access): the `rigd` system user and leo only. udev grants
  `GROUP="rig", MODE="0660"` on both devices.
- **`rigusers`** (queue access): all submitters plus `rigd`. Spool dirs
  (`queue/ running/ done/ failed/`) are `2770 root:rigusers` — setgid
  inherits the group; `rigctl submit` enforces `g+rwX` on bundles.
  `staging/<user>/` is `0700`, the user's alone.

Deliberate decision: this is a **group-trust model**. Technically a
`rigusers` member could rename someone else's queued job or edit a
`job.toml`; `rigctl cancel` checks the submitter only advisorily. For a lab
with a handful of known students this is appropriate; real enforcement
(accounting, quotas, untouchable foreign jobs) is exactly what the Slurm
migration brings. Hardening it now would mean rebuilding Slurm features by
hand.

## 8. Testing

Three tiers; only one needs hardware:

1. **Unit (pytest, runs on any host + CI):** manifest validation (new keys,
   rejected old keys, bounds), claim semantics (real renames in a tmpdir),
   registry parsing, the UART protocol table (control words exact, look-alikes
   inert), per-line reader stamps, the PPK2 fetch path (empty reads never
   decoded, a dead fetch thread raises), the offset estimator with synthetic
   latency of both signs, pending cuts under delivery lag, trace header rewrite
   and readability after a simulated kill, and the streaming channel analysis
   against an in-memory reference on pulses that straddle block borders.
2. **Fake-backend end-to-end (no hardware):** the device layer (`rig/devices.py`,
   `rig/ppk2.py`) sits behind an interface; the fake meter has a sample clock
   driven by monotonic time and delivers in blocks with a lag behind the UART,
   so cuts are pending as on hardware. The *complete* chain — `rigctl submit`
   → `rigd` claims → `rig-run` → `done/` with `channels.csv` — runs as a CI
   integration test, for both end paths and every fake mode (`RIG_FAKE_MODE`:
   no start, early start, end first, duplicate start, look-alikes, stale image,
   partial lines, reboot, bad/old spec, silent boot, hardware failure, meter
   stall, UART failure, hang, …), including watchdog stages, SIGTERM in each
   state, the cleanup order, and rig free and unpowered after every end.
3. **Hardware selftest as sentinel:** the `rig_selftest` firmware is the
   canonical reference job: `!rig,start`, 50 ms, 20 frames of 100 ms in which
   all eight signals rise together and `signal n` falls after (n+1) ms, 50 ms,
   `!rig,end`. `rigctl selftest <rig> --runs N` submits N such jobs pinned to
   the rig and checks each (20 complete pulses per signal, widths within
   ±max(1 %, 20 µs), common rise within 10 µs, signed UART-cut errors within
   ±20 ms, `end_reason = "end"`, no clamp, stream gap in tolerance) and the
   spread of the signal 7 frame energy across the jobs (≤
   `selftest_spread_pct`, default 0.5 %), plus the registry band
   `selftest_e_frame_uJ` once one is set. Acceptance test after every
   rewiring (`wiring` bump) and drift watchdog in one. The bands of the
   previous selftest firmware (per-step energies, measured 2026-09-06 and
   2026-09-15) do not carry over and are in the git history; each rig gets its
   new band from its first selftests.

## 9. Open items

1. `adapter serial` selection with the probe: **untested** (precondition for
   multi-rig; only one probe was ever on the bus).
2. Exclusive serial access across process boundaries — **resolved
   2026-09-06**: with a selftest running through the daemon, `smoke_ppk2.py`
   was refused by the PPK2 port ("Could not exclusively lock port"). The
   probe UART was *not* opened exclusively: `uart_collect.py` read the job's
   lines and the job died with "multiple access on port?". `SerialUart` and
   `uart_collect.py` now open with `exclusive=True` (3aebf1e); retest: both
   tools refused, job PASSED.
3. Two probe serials observed 2026-09-01 — **resolved 2026-09-02**: two
   physical probes exist, one per DUT. `E6647C740353882E` was used with the
   Pico 1 (RP2040), `E664A836A367AF37` with the Pico 2 (RP2350; attached).
   Label both physically; each registry entry pins its rig's probe serial.
   Since 2026-09-15 the registry has four rigs in connection order (§3);
   `E6647C740353882E` is rig-a, the Pico (RP2040).
4. Probe firmware 1.0.1: openocd reports a "low-performance workaround" —
   update is a nice-to-have.
5. Mail delivery path from the workstation — **sidestepped 2026-09-06**:
   notifications go through Telegram (`deploy/rig-telegram`); `rig-mail`
   stays as the alternative if a relay ever becomes available.
6. Hardware checks after v0.5.0 (spec §12): measured UART-cut accuracy on
   RP2040 and RP2350 (into `INTERFACE.md`, `SYNC_TOL_MS` adjusted if needed);
   own PPK2 fetch thread over ≥ 1 h (CPU load, `stream_gap_ms`); boot mode
   (power cycle boots the new image, inrush visible); selftest bands and
   spread per rig; a long span (disk throughput, analysis time vs.
   `POST_FACTOR`); SIGTERM cancel leaves the PPK2 clean; installer upgrade on
   the workstation.

## 10. Out of scope

- The firmware under test (built by the submitters against `INTERFACE.md`).
- A host→DUT command channel; several spans per job; re-analysing results of
  versions before v0.5.0.
- Web dashboard / HTTP API — terminal via `rigctl` (later `squeue`) suffices.
- Heartbeat timer — systemd `OnFailure` covers the realistic daemon-death case.
- Hardening against malicious submitters (see §7).

## Appendix A — Slurm migration

When the group's Slurm rollout lands: `rigd` + `rigctl` retire. Per node
`GresTypes=rig`, typed `rig:rp2350`; an `sbatch` wrapper calls the same
`rig-run`; the rig-id comes from a prolog mapping (allocated GRES index →
registry). Registry, udev rules, `rig-run`, bundle format, result layout, and
the selftest stay unchanged. Preconditions before migration starts: open
items 1 + 2 resolved, plus half a day for a single-node GRES prototype.
Deliberately nothing more — design notes for infrastructure that does not
exist yet rot faster than they help.
````

- [ ] **Step 8: Rewrite `deploy/INSTALL.md`**

The rewrite covers:
- the new paths (spec §11.3)
- `TimeoutStopSec`
- disk usage
- the new selftest
- an upgrade/migration section

The upgrade section is the only place in this file that names the old paths, which is why the file is on the allowlist. Replace the whole content of `deploy/INSTALL.md` with:

````markdown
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

# code + venv -- uv liegt meist in ~/.local/bin und damit ausserhalb von
# root's secure_path, deshalb der absolute Pfad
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
2. Remove the `selftest_e_step_uJ` lines from
   `/srv/rig/registry/rigs.toml`. v0.5.0 refuses that key ("renamed
   selftest_e_frame_uJ; recalibrate"); the old bands belong to the old selftest
   firmware and do not carry over. `selftest_spread_pct` may stay.

Then `sudo rig-install` (the existing symlink still points into
`/opt/odt-energy-rig`). What happens:

- The old script fetches the new tag and hands over to the new script in
  `/opt/odt-energy-rig`. Its bootstrap gate runs the installation only from
  `/opt/hil-energy-rig`, so it clones there, checks out the same ref and
  re-executes itself from the new place.
- Migration (stage 2): `rigd.toml` and `telegram.token` are copied from
  `/etc/odt-rig/` (mode and owner kept) when the new file does not exist yet;
  the old install path inside the copied `rigd.toml` (`rig_run`) is rewritten
  to `/opt/hil-energy-rig`; `install.env` is written new; the old profile.d
  and udev files are removed; `rig-install` and the CLI symlinks point to the
  new venv.
- Left in place on purpose: the old checkout `/opt/odt-energy-rig` and the
  old config directory `/etc/odt-rig/`. The installer prints a hint; once rigd
  runs from the new place (`systemctl status rigd`, `rigctl version`), remove
  them by hand: `sudo rm -rf /opt/odt-energy-rig /etc/odt-rig`.

After upgrading:

- Run `rigctl selftest <rig> --runs 5` on every rig and set the new bands
  (see [Selftest](#selftest)).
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
````

- [ ] **Step 9: Rewrite `client/README.md`**

These stay unchanged and are allowlisted: the clone URL `git@github.com:es-ude/odt-energy-rig.git`, `cd odt-energy-rig`, and the repository name.

What is new:
- the env file path and the `RIG_RIGCTL` default
- a bundle section with a manifest example and hints on how a job runs
- troubleshooting entries for the old env file, a missing start, and the generic check

Replace the whole content of `client/README.md` with:

````markdown
# rig-remote

Use the energy-rig queue from your own Linux or macOS machine: upload a bundle,
wait for the measurement, check it and fetch the results — one command.

It needs only `ssh` and `rsync` on your machine. The workstation's address lives
in a small env file that you never commit, and `rig-remote` never prints it (see
[What is hidden](#what-is-hidden-and-what-is-not)).

## Before you start

- **An SSH account on the rig workstation.** A rig admin creates it, together
  with your staging directory, and tells you the workstation's address.
- **Network access:** the uni network or the VPN.
- **Read access to this repository** (`es-ude/odt-energy-rig`, private) — ask a
  rig admin.
- `ssh` and `rsync` — preinstalled on macOS and on most Linux distributions.
- Recommended: an SSH key on the workstation (`ssh-keygen`, then
  `ssh-copy-id <your-login>@<address>` once), so you are not asked for a password.

## Quick start

1. **Get the script:**

   ```sh
   git clone git@github.com:es-ude/odt-energy-rig.git
   cd odt-energy-rig
   mkdir -p ~/.local/bin
   ln -s "$PWD/client/rig-remote" ~/.local/bin/rig-remote
   ```

   `~/.local/bin` must be on your `PATH` (check with `command -v rig-remote`).
   Without the link, call it as `client/rig-remote` from the repository instead.

2. **Create your env file:**

   ```sh
   mkdir -p ~/.config/hil-energy-rig
   cp client/rig.env.example ~/.config/hil-energy-rig/rig.env
   ```

   Open `~/.config/hil-energy-rig/rig.env` in an editor and fill in the two
   required values:

   ```sh
   RIG_HOST=<address-of-the-workstation>
   RIG_USER=<your-login-on-the-workstation>
   ```

   - `RIG_HOST` is the IP or hostname the admin gave you, or an alias from your
     `~/.ssh/config`. Do not use a very short alias (one or two characters, like
     `ws`): hiding it in messages would garble ordinary words that contain it.
   - `RIG_USER` must be your login on the workstation. `rig-remote` logs in with
     it (it overrides a `User` set in an ssh-config alias), and the rig names your
     jobs after it.

3. **Check the setup:**

   ```sh
   rig-remote doctor
   ```

   Expected: the `ssh` and `staging` lines say `ok`, the `rigctl` line shows the
   installed version. If not, see [Troubleshooting](#troubleshooting).

4. **Measure a bundle:**

   ```sh
   rig-remote run path/to/my_bundle
   ```

   This uploads the bundle, queues it, waits until the rig is done (progress is
   printed as the job goes `queued` → `running` → `done`), runs the plausibility
   check and copies the results to `results/<job-id>/` **in the directory you ran
   the command from**. The last line printed is that results directory.

## Making a bundle

A bundle is a directory with a `manifest.toml` and the firmware `.elf` it names.
The format and the firmware side are specified in `INTERFACE.md`:

```toml
[firmware]
elf       = "firmware.elf"
git_sha   = "3f2c9e1"                # commit the elf was built from
config_id = "my_benchmark"           # must equal config= in the firmware's spec line

[rig]
dut = "rp2350"                       # rp2040 or rp2350
# rig_id = "rig-b"                   # optional: one specific board

[measurement]
max_duration_s = 120                 # mandatory: the span ends here at the latest (max 4 h)
timeout_s      = 60                  # mandatory: power, flash, boot and waiting for the start (max 3600)
# start        = "uart"              # default; "boot" measures from power-on instead
```

How a job runs, and what your firmware has to do:

- **The firmware starts and ends the measurement.** Link `firmware/rig_marker/`,
  call `rig_init()` at boot, `rig_measure_start()` right before the work you want
  measured and `rig_measure_end()` right after it (`INTERFACE.md` §4). Without
  `rig_measure_start()` the job fails after `timeout_s` with "no measurement start
  within timeout_s"; without `rig_measure_end()` the span simply ends at
  `max_duration_s`.
- `timeout_s` counts from the start of the run on the rig: power-on, flashing
  (a few seconds), booting, and whatever your firmware does before
  `rig_measure_start()`. Leave margin.
- `max_duration_s` counts from the measurement start. A firmware that ends
  itself should still set it a bit above the expected duration.
- With `start = "boot"` the span starts at power-on after flashing, so the boot
  is measured too; `rig_measure_start()` is then ignored and `rig_measure_end()`
  still ends the span.
- Mark what you want to tell apart with the signals: `rig_signal_set(n, 1)` before
  an activity, `rig_signal_set(n, 0)` after it. `channels.csv` in the results has
  one row per `signal 0` … `signal 7` (pulse count, median duration and energy per
  pulse, totals) and a `total` row for the whole span.
- Do not print over UART during the span when its energy matters: the
  transmission costs current.

Old manifests (`repeats`, `seconds_per_repeat`, `profile`, `n_steps`) are refused
by `submit` with the replacement named.

## Step by step instead of `run`

Useful for long queues, scripts, or several jobs at once:

```sh
job=$(rig-remote submit path/to/my_bundle)   # prints only the job id
rig-remote status "$job"
rig-remote wait "$job"                       # Ctrl-C is safe: the job keeps running
rig-remote check "$job"
rig-remote fetch "$job"                      # -> results/<job-id>/
```

`rig-remote list` shows the recent jobs, `rig-remote cancel <job>` cancels one.

## Commands

Global option: `-e ENVFILE` (before the command) uses a different env file.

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

Exit code 2 means a bad env file or bad usage, or rigctl refused a bundle
(`submit`, `run`); the pass-through commands return rigctl's code unchanged, which
can also be 2 (for example an unknown job in `check`). When the workstation is
unreachable, every command exits 1 (never ssh's 255).

`wait` survives short connection drops: up to three failed polls in a row are
retried, the fourth ends `wait` with a hint how to resume. The job itself keeps
running on the rig in every case.

## The env file in detail

### Where it is looked up

First match wins:

1. `-e ENVFILE` on the command line
2. `$RIG_ENV_FILE`
3. `./rig.env` in the current directory
4. `${XDG_CONFIG_HOME:-~/.config}/hil-energy-rig/rig.env`

A file named with `-e` or `$RIG_ENV_FILE` must exist — it never silently falls
back to the others. `RIG_*` variables in your shell do not override the file.
A `rig.env` inside this repository is ignored by git.

### Format

`KEY=VALUE`, one per line; blank lines and lines starting with `#` are ignored.
The file is read, never executed: values are taken literally (`$HOME` stays
`$HOME`, only a leading `~/` in `RIG_SSH_KEY` is expanded). A value may be
wrapped in `'…'` or `"…"`, and must be if it contains spaces. Comments must be
on their own line: `RIG_HOST=10.0.0.5  # ws` is an error, on purpose. Unknown
keys (typos) and duplicate keys are errors too.

| Key | Required | Default | Meaning |
|---|---|---|---|
| `RIG_HOST` | yes | — | IP, hostname or `~/.ssh/config` alias of the workstation |
| `RIG_USER` | yes | — | your login there, passed to ssh as `-l` (overrides an alias's `User`); also your staging directory name |
| `RIG_SSH_PORT` | no | ssh's / your alias's | SSH port |
| `RIG_SSH_KEY` | no | ssh's default / agent | private key file |
| `RIG_RIGCTL` | no | `/opt/hil-energy-rig/.venv/bin/rigctl` | rigctl on the workstation |
| `RIG_SPOOL` | no | `/srv/rig/spool` | spool root on the workstation |

## What is hidden and what is not

`rig-remote` never prints the workstation's address: not in progress messages,
not in errors. ssh's and rsync's error text is shown with the address replaced
by `<rig-host>`. What the script prints as data on stdout — the job id and the
results directory — is never altered.

This is about keeping the address out of git, logs and screenshots, not about
secrecy: anyone with an account on the workstation knows it. Limits:

- ssh's own interactive prompts (the password prompt and the first-connection
  host-key confirmation) are written by ssh directly to the terminal and show
  the address. Use an SSH key, and accept the host key once (for example with
  `rig-remote doctor`) before taking screenshots or recordings.
- If `RIG_HOST` is an alias from your `~/.ssh/config`, ssh may print the
  alias's real hostname or IP in its errors, which the script cannot know to
  hide.
- Very short addresses or aliases (one or two characters) make the replacement
  garble unrelated words in messages; use a longer one.

## Troubleshooting

**`hint: cannot reach the workstation`** — not on the uni network / VPN, wrong
`RIG_HOST`, or a non-default SSH port (`RIG_SSH_PORT`). The connect timeout is 10 s.

**`hint: ssh login refused`** — `RIG_USER` is not your workstation login, or the
key is not authorized there. Test by hand: `ssh <user>@<host> true`.

**`hint: unknown host key`** — connect once by hand with `ssh` and accept the key.

**`staging: FAIL`** in `doctor` — your staging directory does not exist yet; ask
a rig admin to run `deploy/add-rig-user.sh <your-login>`.

**`invalid submitter name`** / **`RIG_USER … is not a valid rig submitter name`**
— logins must be lowercase, `[a-z_][a-z0-9_-]*`, at most 32 characters.

**`found old env file at …; move it: …`** — your env file is still at the place
used before v0.5.0 (`~/.config/odt-rig/rig.env`). Run the printed `mkdir … && mv …`
command once.

**`submit refused: …`** — rigctl rejected the bundle: the manifest does not match
`INTERFACE.md` (for example an old key like `repeats`) or names a DUT no rig has. The upload stays in your staging
directory; it is harmless and reused by nothing.

**workstation unreachable right after `submit`** — if the connection drops after
`rigctl submit` has already queued the bundle, `rig-remote` reports a failure even
though the job may be queued. Check `rig-remote list` before submitting again, or
you will get a duplicate job.

**job failed with `no measurement start within timeout_s=…`** — the firmware never sent
`!rig,start`: it does not call `rig_measure_start()`, crashed before it, or needs
longer than `timeout_s` to get there. `uart.csv` and `run.log` in the fetched
results show what it printed.

**`check FAILED for <job>`** — the measurement ran but is not trustworthy as a
whole: it did not end by `!rig,end` or `max_duration_s` (`end_reason` in
`meta.toml`), a start or end cut had to be clamped, or the PPK2 stream lost
samples (`stream_gap_ms`). `run` fetches the results anyway; start with
`meta.toml` and `run.log` in the results directory. Notes such as a driven signal
without edges or an ignored control line do not fail the check.
````

- [ ] **Step 10: Delete the training-specific historical documents (spec §11.5)**

Run:

```sh
git rm -q docs/superpowers/specs/2026-09-06-benchmark-firmware-design.md docs/superpowers/plans/2026-09-06-benchmark-rig-side.md docs/superpowers/specs/2026-09-24-neutral-core-profiles-design.md docs/superpowers/plans/2026-09-24-neutral-core-profiles.md docs/superpowers/specs/2026-09-09-run-mode-design.md
```

Expected: no output. `git status --short docs/superpowers` then shows the five files as `D`.

- [ ] **Step 11: Neutralise name references in the kept historical documents**

The spooler plan, the install plan, and the rig-remote spec and plan keep their content. The script makes three changes to each:
- Old names and paths become the 0.5.0 names.
- The private remote URL becomes `$REPO`, so no URL is invented.
- A one-line note under each title says the names were updated.

Save the script below as a scratch file and run it from the repo root with `uv run --frozen python <script>`. It fails if a replacement matched nothing or a hit remains:

```python
import pathlib
import re

FILES = [
    "docs/superpowers/plans/2026-09-03-spooler.md",
    "docs/superpowers/plans/2026-09-07-install-from-github-version-check.md",
    "docs/superpowers/plans/2026-10-07-rig-remote-client.md",
    "docs/superpowers/specs/2026-10-07-rig-remote-client-design.md",
]
PAIRS = [  # ordered: specific before general
    ("git clone git@github.com:LeoBuron/odt-energy-rig.git $DEST", "git clone $REPO $DEST"),
    ("Repo: `~/work/odt-energy-rig`, branch", "Repo: the local checkout, branch"),
    ("cd ~/work/odt-energy-rig && ", ""),
    ("Host-side spooler and executor for the OnDeviceTraining HIL energy rig",
     "Host-side spooler and executor for a hardware-in-the-loop energy and latency rig"),
    ("Energie-Messrig OnDeviceTraining --", "Energie-Messrig --"),
    ("(e.g. `har_float32` from OnDeviceTraining-base-project's `scripts/build-har-bundles.sh`)",
     "(e.g. a bundle built by the benchmark project)"),
    ("ODT energy rig", "HIL energy rig"),
    ("INTERFACE-419.md", "INTERFACE.md"),
    ("odt-energy-rig", "hil-energy-rig"),
    ("odt-rig", "hil-energy-rig"),
]
NOTE = ("\n> Names and paths updated to the 0.5.0 naming on 2026-10-09 (spec "
        "`docs/superpowers/specs/2026-10-09-uart-control-generic-rig-design.md` §11.3); "
        "otherwise this document is historical.\n")
NAME_RE = re.compile(r"odt|ondevicetraining|INTERFACE-419|train_steps", re.IGNORECASE)

used = set()
for f in FILES:
    p = pathlib.Path(f)
    text = p.read_text()
    for old, new in PAIRS:
        if old in text:
            used.add(old)
            text = text.replace(old, new)
    title, rest = text.split("\n", 1)
    p.write_text(title + "\n" + NOTE + rest)
unused = [old for old, _ in PAIRS if old not in used]
assert not unused, f"replacements that matched nothing: {unused}"
left = [f"{f}:{i}: {l}" for f in FILES
        for i, l in enumerate(pathlib.Path(f).read_text().splitlines(), 1) if NAME_RE.search(l)]
assert not left, "\n".join(left)
print("neutralised", len(FILES), "files")
```

Expected output: `neutralised 4 files`.

- [ ] **Step 12: Make `drift.py` generic**

Replace the whole content of `drift.py` with:

```python
#!/usr/bin/env python3
"""Langzeitstabilitaet: driftet die Messung ueber eine lange Kampagne?

Haelt das DUT durchgehend versorgt und misst in festen Abstaenden ein kurzes
Fenster: Mittelstrom, Energie des Fensters und, fuer die mit --signals
gewaehlten Signale, die mediane Energie je High-Puls. Eine Drift --
Erwaermung von Chip, Flash oder PPK2-Shunt -- wuerde in einer Kampagne mit
vielen Messpunkten hintereinander wie ein Effekt aussehen, obwohl sie nur die
Reihenfolge der Messungen abbildet.

Laeuft ohne Bundle gegen die Firmware, die gerade auf dem DUT ist (vorher mit
flash.py flashen). Ergebnis als CSV in logs/, plus eine lineare Regression am
Ende. CSV-Spalten tragen keine Leerzeichen: `signal_<n>_...` steht fuer
`signal n`.
"""
from __future__ import annotations

import argparse
import csv
import statistics
import sys
import time

import numpy as np
import serial

from rig import devices, ppk2
from rig.logging_setup import LOG_DIR, setup, stamp
from rig.signals import N_SIGNALS, channel, energy_uJ, high_intervals, signal_name


def parse_signals(text: str) -> list[int]:
    """'0,3,7' -> [0, 3, 7]; 'all' -> alle acht; 'none' oder '' -> []."""
    text = text.strip().lower()
    if text in ("", "none"):
        return []
    if text == "all":
        return list(range(N_SIGNALS))
    out: set[int] = set()
    for item in text.split(","):
        item = item.strip()
        if not item.isdigit() or int(item) >= N_SIGNALS:
            raise argparse.ArgumentTypeError(
                f"{item!r}: Signalnummer 0..{N_SIGNALS - 1}, 'all' oder 'none' erwartet")
        out.add(int(item))
    return sorted(out)


def columns(signals: list[int]) -> list[str]:
    cols = ["t_s", "samples", "i_mean_uA", "e_window_mJ"]
    for n in signals:
        cols += [f"signal_{n}_pulses", f"signal_{n}_e_high_uJ"]
    return cols


def window_row(t_s: float, cur: np.ndarray, bits: np.ndarray,
               signals: list[int]) -> dict:
    """Kennzahlen einer Stichprobe. Nur vollstaendige High-Pulse zaehlen;
    am Fensterrand angeschnittene fallen weg (wie in channels.csv)."""
    n = len(cur)
    row: dict = {
        "t_s": round(t_s, 1), "samples": n,
        "i_mean_uA": round(float(np.mean(cur)), 2) if n else float("nan"),
        "e_window_mJ": round(energy_uJ(cur) / 1e3, 6) if n else float("nan"),
    }
    for s in signals:
        iv = high_intervals(channel(bits, s))
        row[f"signal_{s}_pulses"] = len(iv)
        row[f"signal_{s}_e_high_uJ"] = (
            round(statistics.median([energy_uJ(cur[a:b]) for a, b in iv]), 4)
            if iv else float("nan"))
    return row


def sample(rig: ppk2.Ppk2Rig, seconds: float) -> tuple[np.ndarray, np.ndarray]:
    """Ein frisches Fenster. Ppk2Rig puffert alles, was der PPK2 liefert, bis
    stop() es verwirft; liefe das Sampling durch die Pause weiter, laese
    collect() die Daten der Pause statt des Fensters."""
    rig.start()
    try:
        return rig.collect(seconds)
    finally:
        rig.stop()


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Langzeitstabilitaet von Strom und Energie bei durchgehend "
                    "versorgtem DUT (Firmware vorher mit flash.py flashen).")
    ap.add_argument("--minutes", type=float, default=10.0)
    ap.add_argument("--every", type=float, default=15.0,
                    help="Abstand zwischen den Stichproben in Sekunden")
    ap.add_argument("--window", type=float, default=2.0,
                    help="Laenge einer Stichprobe in Sekunden")
    ap.add_argument("--signals", type=parse_signals, default="all",
                    help="Signale, deren mediane Energie je High-Puls mitgeschrieben "
                         "wird: '0,3,7', 'all' (Default) oder 'none'")
    ap.add_argument("--yes-power-on", action="store_true", required=True,
                    help="Bestaetigt, dass der PPK2 das DUT fuer die ganze Dauer "
                         "mit 3,3 V versorgen darf")
    ap.add_argument("--ppk2-serial", default=None,
                    help="Seriennummer des PPK2; Pflicht, sobald mehrere am Bus haengen")
    args = ap.parse_args()

    log, _ = setup("drift")
    warn = devices.warn_if_pico_usb_connected()
    if warn:
        log.error(warn)
        return 2

    out = LOG_DIR / f"{stamp()}_drift.csv"
    rows: list[dict] = []
    port = devices.find_ppk2(args.ppk2_serial)
    with ppk2.Ppk2Rig(port, vdd_mv=3300) as rig, out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=columns(args.signals))
        w.writeheader()
        log.warning("Schalte 3,3 V EIN fuer %.0f Minuten", args.minutes)
        rig.power_on()
        # Erstes Fenster verwerfen: es enthaelt noch den Bootvorgang des DUT
        # und liefert dadurch weniger Pulse und einen zu niedrigen
        # Mittelstrom. Ohne dieses Verwerfen taeuscht die Regression eine
        # Drift von +2 % vor, die in Wirklichkeit eine einzige Stichprobe ist.
        sample(rig, args.window)
        t0 = time.monotonic()
        t_end = t0 + args.minutes * 60

        while time.monotonic() < t_end:
            cur, bits = sample(rig, args.window)
            row = window_row(time.monotonic() - t0, cur, bits, args.signals)
            rows.append(row)
            w.writerow(row)
            fh.flush()
            log.info("t=%6.1f s  I=%8.1f uA  E=%9.4f mJ  %s", row["t_s"],
                     row["i_mean_uA"], row["e_window_mJ"],
                     "  ".join(f"{signal_name(s)}: {row[f'signal_{s}_pulses']} Pulse"
                               for s in args.signals))
            time.sleep(max(0.0, args.every - args.window))

        log.warning("Schalte 3,3 V wieder AUS")
        rig.power_off()

    # --- Auswertung -----------------------------------------------------
    if not rows:
        log.error("Keine Stichprobe genommen (--minutes zu kurz?)")
        return 1
    t = np.array([r["t_s"] for r in rows])
    log.info("=== Drift ueber %.1f Minuten, %d Stichproben ===",
             (t[-1] - t[0]) / 60, len(rows))
    series = [("i_mean_uA", "uA", "Mittelstrom"), ("e_window_mJ", "mJ", "Fensterenergie")]
    series += [(f"signal_{s}_e_high_uJ", "uJ", f"{signal_name(s)} E/Puls")
               for s in args.signals]
    for key, unit, label in series:
        v = np.array([r[key] for r in rows], dtype=float)
        ok = np.isfinite(v)
        if ok.sum() < 3:
            continue
        slope, icept = np.polyfit(t[ok], v[ok], 1)
        span = slope * (t[ok][-1] - t[ok][0])
        log.info("%-18s start %.4f %s  ende %.4f %s", label, v[ok][0], unit,
                 v[ok][-1], unit)
        log.info("                   Steigung %+.4f %s/min -> %+.4f %s ueber den Lauf "
                 "(%+.3f %% vom Mittel)",
                 slope * 60, unit, span, unit, 100 * span / v[ok].mean())
        log.info("                   Streuung um die Gerade: %.3f %% ",
                 100 * np.std(v[ok] - (slope * t[ok] + icept)) / v[ok].mean())
    log.info("CSV: %s", out)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except devices.DeviceNotFound as e:
        print(f"\nGeraet nicht gefunden:\n{e}\n", file=sys.stderr)
        sys.exit(3)
    except serial.SerialException as e:
        # exclusive=True on both sides: while rigd runs a job on this rig, the
        # ports are locked and pyserial reports 'Could not exclusively lock port'.
        print(f"\nPort belegt oder weg (laeuft gerade ein Messjob? rigctl list):\n{e}\n",
              file=sys.stderr)
        sys.exit(4)
    except KeyboardInterrupt:
        print("\nAbgebrochen.", file=sys.stderr)
        sys.exit(130)
```

- [ ] **Step 13: Neutral `smoke_ppk2.py` on the contract helpers**

The output uses signal names, the helpers come from `rig.signals` instead of the `rig.ppk2` re-exports, and `stop()` runs in a `finally`. Replace the whole content of `smoke_ppk2.py` with:

```python
#!/usr/bin/env python3
"""Stufe 6a/6b des Smoke-Tests.

Ohne Argumente (6a): Ausgang bleibt AUS, es wird nur geprueft, dass der PPK2
ansprechbar ist und ohne Last samplet.

Mit --power-on (6b, NUR nach ausdruecklicher Freigabe): 3,3 V an, Stromaufnahme
des DUT messen und plausibilisieren.

Mit --logic (6e): zusaetzlich die Signale signal 0..7 (PPK2-Logic D0..D7)
auswerten.
"""
from __future__ import annotations

import argparse
import sys

import numpy as np
import serial

from rig import devices, ppk2
from rig.logging_setup import setup
from rig.signals import N_SIGNALS, SAMPLE_RATE_HZ, channel, edges, energy_uJ, signal_name


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--power-on", action="store_true",
                    help="3,3 V einschalten (nur nach Freigabe!)")
    ap.add_argument("--seconds", type=float, default=2.0)
    ap.add_argument("--logic", action="store_true",
                    help="Signale signal 0..7 (PPK2-Logic D0..D7) auswerten (Gate 6e)")
    ap.add_argument("--ppk2-serial", default=None,
                    help="Seriennummer des PPK2; Pflicht, sobald mehrere am Bus haengen")
    args = ap.parse_args()

    log, _ = setup("smoke_ppk2")

    warn = devices.warn_if_pico_usb_connected()
    if warn:
        log.error(warn)
        return 2

    log.info("Sichtbare CDC-ACM-Ports:")
    for p in devices.list_ports():
        log.info("  %s", p)

    port = devices.find_ppk2(args.ppk2_serial)
    log.info("PPK2 auf %s", port)

    with ppk2.Ppk2Rig(port, vdd_mv=3300) as rig:
        log.info("Source-Meter-Modus, Vdd=3300 mV gesetzt, Ausgang=%s",
                 "AN" if rig.output_on else "AUS")
        assert not rig.output_on, "Regel 1 verletzt: Ausgang war beim Start an"

        if args.power_on:
            log.warning("Schalte 3,3 V EIN")
            rig.power_on()
        else:
            log.info("Ausgang bleibt AUS (Stufe 6a)")

        rig.start()
        try:
            cur, bits = rig.collect(args.seconds)
        finally:
            rig.stop()

        n = len(cur)
        expect = int(args.seconds * SAMPLE_RATE_HZ)
        log.info("Samples: %d in %.2f s (erwartet ~%d, Ausbeute %.1f %%)",
                 n, args.seconds, expect, 100.0 * n / max(expect, 1))
        if n == 0:
            log.error("Keine Samples erhalten -- Sampling laeuft nicht.")
            return 1

        log.info("Strom: mean=%.2f uA  median=%.2f uA  min=%.2f uA  max=%.2f uA",
                 float(np.mean(cur)), float(np.median(cur)),
                 float(np.min(cur)), float(np.max(cur)))
        log.info("Energie ueber das Fenster: %.4f mJ", energy_uJ(cur) / 1e3)

        if args.logic:
            log.info("--- Gate 6e: Signale ---")
            log.info("digital-bits Samples: %d, distinkte Werte: %s",
                     len(bits), sorted(set(bits.tolist()))[:16])
            for s in range(N_SIGNALS):
                c = channel(bits, s)
                rise, fall = edges(c)
                if len(rise) or len(fall):
                    log.info("  %s (D%d): high-Anteil %.1f %%, %d steigende / "
                             "%d fallende Flanken -> ~%.2f Hz",
                             signal_name(s), s, 100.0 * float(np.mean(c)),
                             len(rise), len(fall), len(rise) / args.seconds)
                else:
                    log.info("  %s (D%d): konstant %d (keine Flanken)",
                             signal_name(s), s, int(c[0]) if len(c) else -1)

        if rig.output_on:
            log.warning("Schalte 3,3 V wieder AUS")
            rig.power_off()

    log.info("Fertig. Ausgang ist aus.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except devices.DeviceNotFound as e:
        print(f"\nGeraet nicht gefunden:\n{e}\n", file=sys.stderr)
        sys.exit(3)
    except serial.SerialException as e:
        # exclusive=True on both sides: while rigd runs a job on this rig, the
        # ports are locked and pyserial reports 'Could not exclusively lock port'.
        print(f"\nPort belegt oder weg (laeuft gerade ein Messjob? rigctl list):\n{e}\n",
              file=sys.stderr)
        sys.exit(4)
    except KeyboardInterrupt:
        print("\nAbgebrochen.", file=sys.stderr)
        sys.exit(130)
```

- [ ] **Step 14: Neutral `uart_collect.py` with control event display**

What changes:
- The tool keeps its own reader, because spec §7.2 removes `read_for()` from `rig/uart.py`.
- It skips the empty lines produced by the leading `\r\n` of every record.
- It marks control events by exactly the rule rig-run uses.
- The banner summary uses `parse_banner`.

Replace the whole content of `uart_collect.py` with:

```python
#!/usr/bin/env python3
"""Sammelt Zeilen von der UART-Bruecke der Debug Probe (DUT GP0/GP1).

Eigener, einfacher Leser (rig-run hat seinen eigenen in rig/uart.py). Die
Auswertung bleibt bewusst tolerant: unbekannte Zeilen werden geloggt statt
verworfen. Am Ende zeigt das Werkzeug das Banner der Firmware (boot/spec,
INTERFACE.md §3) und jedes Steuerereignis `!rig,start` / `!rig,end` -- nach
genau der Regel, nach der rig-run sie erkennt. Zeilen, die die Woerter nur
enthalten, sind gewoehnliche Ausgabe und werden als solche gezeigt.
"""
from __future__ import annotations

import argparse
import sys
import time

import serial

from rig import devices, ppk2
from rig.logging_setup import setup
from rig.signals import signal_name
from rig.uart import DEFAULT_BAUD, clean, control_event, drain, parse_banner


def read_lines(port: str, baud: int, seconds: float, log,
               on_ready=None) -> list[str]:
    """Sammelt Zeilen. `on_ready` wird aufgerufen, nachdem der Puffer leer ist
    -- dort gehoert das Einschalten der Versorgung hin, damit das Boot-Banner
    vollstaendig und ohne Altlast davor ankommt.
    """
    lines: list[str] = []
    # exclusive: waehrend ein Messjob laeuft, wird dieses Werkzeug abgewiesen
    # statt dem Job die Zeilen wegzulesen (rig/uart.py macht dasselbe).
    with serial.Serial(port, baud, timeout=0.2, exclusive=True) as ser:
        dropped = drain(ser)
        if dropped:
            log.info("%d Byte Altlast aus dem Puffer verworfen", dropped)
        if on_ready is not None:
            on_ready()
        t_end = time.monotonic() + seconds
        buf = b""
        while time.monotonic() < t_end:
            chunk = ser.read(4096)
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:                 # Records beginnen mit \r\n: Leerzeilen
                    continue
                lines.append(line)
                ev = control_event(line)
                log.info("uart| %s%s", line,
                         f"   <- Steuerereignis '{ev}'" if ev else "")
    return lines


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default=None, help="Default: Auto per VID/PID")
    ap.add_argument("--probe-serial", default=None,
                    help="Seriennummer der Debug Probe; Pflicht, sobald mehrere am Bus haengen")
    ap.add_argument("--ppk2-serial", default=None,
                    help="Seriennummer des PPK2 fuer --power; Pflicht, sobald mehrere am Bus haengen")
    ap.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--power", action="store_true",
                    help="PPK2 waehrend des Mitschnitts auf 3,3 V schalten. "
                         "Ohne die Option bleibt der Ausgang aus.")
    args = ap.parse_args()

    log, _ = setup("uart_collect")

    port = args.port or devices.find_probe_uart(args.probe_serial)
    log.info("UART: %s @ %d Bd, %.1f s", port, args.baud, args.seconds)

    rig = None
    try:
        on_ready = None
        if args.power:
            rig = ppk2.Ppk2Rig(devices.find_ppk2(args.ppk2_serial),
                               vdd_mv=3300).open()   # startet mit Ausgang aus

            def on_ready():                          # erst leerraeumen, dann an
                log.warning("Schalte 3,3 V EIN")
                rig.power_on()

        lines = read_lines(port, args.baud, args.seconds, log, on_ready)
    finally:
        if rig is not None:
            log.warning("Schalte 3,3 V wieder AUS")
            rig.close()

    if not lines:
        log.error("Keine UART-Daten. Pruefen: Versorgung an, GP0->Probe RX, "
                  "GP1<-Probe TX, gemeinsame Masse, Baudrate.")
        return 1

    keys = sorted({clean(l).split(",", 1)[0] for l in lines if "," in clean(l)})
    events = [ev for l in lines if (ev := control_event(l))]
    log.info("Zeilen gesamt: %d, Keys: %s", len(lines), keys)
    log.info("Steuerereignisse in Reihenfolge: %s", events or "keine")
    try:
        spec = parse_banner(lines)
    except ValueError as e:                          # SpecError ist ein ValueError
        log.warning("Kein gueltiges Banner: %s", e)
    else:
        log.info("Banner: %s, chip=%s, %d kHz, config=%s, getriebene Signale: %s",
                 spec.name, spec.chip, spec.sys_clk_khz, spec.config,
                 ", ".join(signal_name(n) for n in sorted(spec.signals)) or "keine")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except devices.DeviceNotFound as e:
        print(f"\nGeraet nicht gefunden:\n{e}\n", file=sys.stderr)
        sys.exit(3)
    except serial.SerialException as e:
        # exclusive=True on both sides: while rigd runs a job on this rig, the
        # ports are locked and pyserial reports 'Could not exclusively lock port'.
        print(f"\nPort belegt oder weg (laeuft gerade ein Messjob? rigctl list):\n{e}\n",
              file=sys.stderr)
        sys.exit(4)
    except KeyboardInterrupt:
        print("\nAbgebrochen.", file=sys.stderr)
        sys.exit(130)
```

- [ ] **Step 15: Run the new tests to PASS**

Run: `uv run pytest -q tests/test_names.py tests/test_hand_tools.py`

Expected: PASS with `12 passed`: 4 name tests, 4 `--help` smoke tests (including `flash.py`) and 4 drift tests.

If something still fails:
- **`test_help_runs_without_hardware[flash.py]` fails with an `ImportError` on `detect_chip`/`program`:** Task 7 removed the module functions. Switch `flash.py` to `OpenocdFlasher(...).detect(budget_s, pump)` and `.program(elf, budget_s, pump)`, with `pump=lambda: None` and `budget_s=OPENOCD_MAX_S`, and keep its options.
- **`uart_collect.py` fails on `DEFAULT_BAUD` or `drain`:** import them from where Task 2 put them. Do not copy them.
- **The stale-allowlist check names an entry:** first check whether the earlier task delivered what that entry's reason expects. For example, `tests/test_install.py` must assert `REPO=git@github.com:es-ude/odt-energy-rig.git` (Task 12). Delete the entry only if the file legitimately has no old name left.
- **The contents check names `tests/test_rig_remote.py`:** Task 12 left an old-name literal there. Replace it with the value read from the script (`OLD_*`) or with `NEW_CONF_DIR`, as Task 12 does for the other cases. Do not allowlist the file.

- [ ] **Step 16: Run the whole suite**

Run: `uv run pytest -q`

Expected: everything passes except the known pre-existing failure `tests/test_version.py::test_describe_uses_git_describe_when_present` ("fatal: no tag message?").

Then check that no link points at a removed or renamed file:

Run: `git grep -n -E "INTERFACE-419|benchmark-firmware-design|benchmark-rig-side|neutral-core-profiles|run-mode-design" -- ':!docs/superpowers/specs/2026-10-09-uart-control-generic-rig-design.md' ':!docs/superpowers/plans/2026-10-09-uart-control-generic-rig.md' ':!tests/test_names.py'`

Expected: no output, exit code 1.

- [ ] **Step 17: Commit**

```sh
git add INTERFACE.md README.md WIRING.md docs/DESIGN.md deploy/INSTALL.md client/README.md \
    drift.py smoke_ppk2.py uart_collect.py tests/test_names.py tests/test_hand_tools.py \
    docs/superpowers/plans/2026-09-03-spooler.md \
    docs/superpowers/plans/2026-09-07-install-from-github-version-check.md \
    docs/superpowers/plans/2026-10-07-rig-remote-client.md \
    docs/superpowers/specs/2026-10-07-rig-remote-client-design.md
git status --short     # the git mv and the five git rm are already staged; uv.lock must not be staged here
git commit -m "docs: generic rig and UART-controlled measurement; neutral hand tools; name allowlist test

INTERFACE-419.md becomes INTERFACE.md (signals, records with leading CRLF and
!rig,start/end, firmware API, timing and error budget). README, WIRING,
DESIGN (sections 4-6, 8), INSTALL (new paths, upgrade, disk usage) and the
client README follow the new model. Training-specific historical specs and
plans are deleted, the others neutralised. drift.py becomes generic,
smoke_ppk2.py and uart_collect.py use the contract helpers. tests/test_names.py
enforces the allowlist of spec section 11.4.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

If Step 3 or Step 15 required fixes in files from earlier tasks (leftover names, for example in `tests/test_rig_remote.py`), add exactly those paths to the `git add` line as well.

**Notes for reviewer:**
- **Allowlist granularity.** Allowlisting is per file, as the spec asks ("(path, reason) pairs"). An allowlisted file such as `client/README.md` could therefore pick up an unwanted old name without the test noticing. The test only guarantees two things: every other tracked file is clean, and no allowlist entry is stale.
- **Allowlist entries beyond the spec §11.4 list.**
  - `tests/test_names.py`: it holds the pattern.
  - `tests/test_install.py`: Task 12's `test_constants` asserts `REPO=git@github.com:es-ude/odt-energy-rig.git`, and the GitHub repository is not renamed.
  - `tests/test_rig_remote.py` is deliberately not allowlisted. Task 12 reads the old names from the script's `OLD_*` lines and uses `NEW_CONF_DIR`, so the file contains no old name. An entry would make `test_allowlist_is_not_stale` fail.
  - If the plan file `docs/superpowers/plans/2026-10-09-uart-control-generic-rig.md` is not tracked yet, the stale check skips its entry. The entry becomes active once the plan is committed.
- **Role check.** It scans identifier tokens in `rig/` and `firmware/` for `forward|backward|optim` and exempts a few ordinary English words (`straightforward`, `optimal`, `optimize`, …).
  - "optimizer" is deliberately not exempt.
  - British spellings (`optimise`) are not exempt either. If an earlier task used them in a comment, the test reports them and the fix is obvious.
- **`--help` smoke tests.** `test_hand_tools.py` runs `uv run --frozen python <tool> --help` as 4 subprocesses, about a second in total locally.
  - `--frozen` keeps the test from touching `uv.lock`.
  - The tests are skipped when `uv` is not on PATH; CI installs it via setup-uv.
  - `--help` catches missing imports, not changed signatures.
- **`drift.py` sampling.** It now does `start() → collect() → stop()` per sample. With the new fetch thread, data queued during the pause would otherwise be read as the next window. Power stays on throughout, the first window after power-on is still discarded, and `--signals` defaults to `all`.
- **Hand tool dependencies outside the shared contract.**
  - `uart_collect.py` imports `DEFAULT_BAUD` and the module function `drain` from `rig.uart`. Neither is in the shared contract; both exist today.
  - `uart_collect.py` catches `ValueError` around `parse_banner`. This assumes `SpecError` stays a `ValueError` subclass.
  - `flash.py` is unchanged and depends on Task 7 keeping `rig.flash.detect_chip`/`program`. Step 15 says what to do if not.
- **Docs describe other tasks' behaviour as specified.** If those tasks deviate, the docs must follow. The behaviours described:
  - the bootstrap gate and the `/etc` migration copying
  - `TimeoutStopSec = 60`
  - the disk preflight `max_duration_s × 0.55 MB + 100 MB`
  - the banner check of `signals=` against `logic_map`
  - the `selftest_spread_pct` default of 0.5 %

  The err reason `range` is documented as reserved, because the Task 10 draft emits only `pin_d0` and `long`.
- **Retention comment in `deploy/rigd.toml.example`.** Task 12 rewrites this file with "~1.8 GB per hour of measured span", which matches `docs/DESIGN.md` §4 and `deploy/INSTALL.md` here. When reviewing, check that Task 12's comment has that wording; this task does not touch the file.
- **Upgrade risk found while writing `deploy/INSTALL.md`.** The live `/srv/rig/registry/rigs.toml` contains `selftest_e_step_uJ`, which v0.5.0 rejects (spec §9). rigd would therefore refuse the registry right after `sudo rig-install`. The doc tells the admin to delete those lines first. An installer-side check or rewrite would be safer; that is a proposal for Task 12 or a follow-up, not done here.
- **Historical documents.**
  - The mechanical mapping also renames paths that only existed under the old name at the time, for example `60-odt-rig.rules` → `60-hil-energy-rig.rules`. The note under each title says the names were updated.
  - Measurements of the previous selftest firmware (bands, per-step energies) were removed from `docs/DESIGN.md` §8; they remain in git history.
  - `README.md` keeps the findings about the rig itself, in neutral wording: sample yield, signal-to-current offset, LED effect, drift and resolution.
