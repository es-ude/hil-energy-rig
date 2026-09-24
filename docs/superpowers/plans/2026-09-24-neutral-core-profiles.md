# Neutral core, profiles, eight equal channels — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Split `rig-run` into a neutral capture core (all eight logic channels equal, `channels.csv`) and analysis profiles (`train_steps` = today's analysis, `none`), and give the firmware one channel path for D0..D7.

**Architecture:** The core captures repeat by repeat to `trace_<rep>.npz` and computes per-channel statistics; after power-off it hands a disk-backed `Capture` to the profile chosen in the manifest. The training-specific code moves unchanged into `rig/profiles/train_steps/`. `rig_marker` drives every channel through one masked write at `pin_d0 + n`.

**Tech Stack:** Python 3.13, numpy, pytest (uv); C11, pico-sdk 2.x, cc for the host build test.

**Spec:** `docs/superpowers/specs/2026-09-24-neutral-core-profiles-design.md`

## Global Constraints

- `energy.csv` stays schema 2, same columns; values may differ from today's in the 7th significant digit (float32 traces); tests compare with `rel=1e-6`.
- `channels.csv` schema 1, columns exactly: `schema,repeat,ch,name,edges,n_high,t_high_us,t_high_total_us,e_high_uJ,e_high_total_uJ,i_high_uA,duty_pct,t_first_rise_us`.
- Channel names: `^[A-Za-z][A-Za-z0-9_-]{0,15}$`, channels 0..7, no duplicate channel or name.
- Manifest `[measurement] profile` ∈ {`train_steps`, `none`}, default `train_steps`; `n_steps` optional in the parser, required by `train_steps`.
- Memory: never more than one repeat's samples in memory in core or profile.
- Old elfs (`markers=`) and old bundles (no `profile`) run unchanged; old finished jobs are checked as `train_steps`.
- Firmware: `pin_window/pin_forward/pin_backward/pin_optim` removed; `pin_d0` default 2, must be <= 22; `rig_chan_set`, `rig_chan_put`; spec line `chan=`; invalid config → `err,chan,<reason>` instead of the spec line.
- Selftest: D4..D7 named `s4..s7`, pulses 1/2/3/4 ms, common rise; `RIG_SELFTEST_HI`, `-hi` elfs, `--hi` removed.
- Version 0.3.0. Code comments follow the file's language (German in older modules, English in newer ones).
- Run the full suite with `uv run pytest -q` after every task; it must stay green.

## File map

| file | change |
|---|---|
| `rig/signals.py` | NEW: sample constants, `channel`, `edges`, `high_intervals`, `energy_uJ`, `energy_mJ`, `has_activity` |
| `rig/channels.py` | NEW: per-channel statistics, `channels.csv` write/read |
| `rig/capture.py` | NEW: `Repeat`, `Capture`, `read_uart_lines`, `load_capture` |
| `rig/uart.py` | neutral `FirmwareSpec` (`channels`, `fields`), name checks; win-line code leaves |
| `rig/profiles/__init__.py` | NEW: `PROFILES`, `get_profile` |
| `rig/profiles/none.py` | NEW |
| `rig/profiles/train_steps/__init__.py` | NEW: `validate`, `trigger`, `analyze`, `check` |
| `rig/profiles/train_steps/records.py` | MOVED from `uart.py`: `WinLine`, `parse_wins`, `expected_occurrences`, `phase_cycles`, `PHASE_CYC_KEYS`, `WINDOW` + `TrainSpec` |
| `rig/profiles/train_steps/analysis.py` | MOVED from `rig/analysis.py` (window/phase part) |
| `rig/profiles/train_steps/energy.py` | MOVED from `rig/results.py` (energy.csv, uart warnings) |
| `rig/profiles/train_steps/check.py` | MOVED from `rig/check.py` |
| `rig/analysis.py`, `rig/check.py` | DELETED |
| `rig/results.py` | generic only: `write_uart_csv`, `write_trace`, `write_meta` |
| `rig/run.py` | core flow; profile dispatch |
| `rig/analyze.py` | NEW: `rig-analyze` entry point |
| `rig/manifest.py` | `profile`, optional `n_steps` |
| `rig/ctl.py` | `check` dispatch; selftest without `--hi` |
| `rig/selftest.py` | channel checks |
| `rig/synth.py`, `rig/fake.py` | D4..D7 signature, `chan=` banner |
| `rig/ppk2.py`, `drift.py` | import from `signals` |
| `firmware/rig_marker/*` | channel layer |
| `firmware/rig_selftest.c`, `firmware/CMakeLists.txt`, `deploy/install.sh` | signature, no HI |
| docs | INTERFACE-419.md, WIRING.md §4, README, DESIGN.md §4/§6 |

---

### Task 1: `rig/signals.py` and `rig/channels.py`

**Files:** Create `rig/signals.py`, `rig/channels.py`, `tests/test_channels.py`. Modify `rig/analysis.py` (import the helpers from `signals` instead of defining them; the file itself moves in Task 3), `rig/ppk2.py:16`, `drift.py:22`.

**Interfaces — Produces:**
- `signals.SAMPLE_RATE_HZ = 100_000`, `DT_S`, `VDD_V = 3.3`
- `channel(bits, n) -> np.ndarray[uint8]`, `edges(chan) -> (rise_idx, fall_idx)`, `high_intervals(chan, offset=0) -> list[tuple[int,int]]`, `energy_uJ(cur) -> float`, `energy_mJ(cur)`, `has_activity(bits, ch) -> bool`, `any_activity(bits) -> bool`
- `channels.COLUMNS`, `channels.SCHEMA = 1`, `channel_rows(cur, bits, names: dict[int,str], repeat: int) -> list[dict]`, `aggregate_rows(rows) -> list[dict]`, `write_channels_csv(path, rows)`, `read_channels_csv(path) -> list[dict]`

- [ ] **Step 1: failing tests** in `tests/test_channels.py`:

```python
import numpy as np
import pytest

from rig import channels as C
from rig.signals import DT_S, energy_uJ


def _trace():
    # 1000 samples; D0 high [100,300) and [500,700); D5 high [200,210) once;
    # D7 high from 900 to the end (clipped: no complete interval).
    bits = np.zeros(1000, dtype=np.uint8)
    bits[100:300] |= 1; bits[500:700] |= 1
    bits[200:210] |= 1 << 5
    bits[900:] |= 1 << 7
    cur = np.full(1000, 1000.0)
    cur[100:300] = 3000.0
    return cur, bits


def test_all_eight_channels_and_total_always_present():
    cur, bits = _trace()
    rows = C.channel_rows(cur, bits, {0: "window"}, repeat=0)
    assert [r["ch"] for r in rows] == [f"D{n}" for n in range(8)] + ["total"]
    assert rows[0]["name"] == "window" and rows[1]["name"] == ""


def test_complete_intervals_energy_and_first_rise():
    cur, bits = _trace()
    d0 = C.channel_rows(cur, bits, {}, 0)[0]
    assert d0["edges"] == 4 and d0["n_high"] == 2
    assert d0["t_high_us"] == pytest.approx(200 * DT_S * 1e6)
    assert d0["t_high_total_us"] == pytest.approx(400 * DT_S * 1e6)
    e1, e2 = energy_uJ(cur[100:300]), energy_uJ(cur[500:700])
    assert d0["e_high_uJ"] == pytest.approx((e1 + e2) / 2)
    assert d0["e_high_total_uJ"] == pytest.approx(e1 + e2)
    assert d0["i_high_uA"] == pytest.approx(2000.0)
    assert d0["duty_pct"] == pytest.approx(40.0)
    assert d0["t_first_rise_us"] == pytest.approx(100 * DT_S * 1e6)


def test_clipped_and_idle_channels_are_empty_not_zero():
    cur, bits = _trace()
    rows = C.channel_rows(cur, bits, {}, 0)
    d7, d1 = rows[7], rows[1]
    assert d7["edges"] == 1 and d7["n_high"] == 0
    assert d7["t_high_us"] == "" and d7["e_high_uJ"] == "" and d7["i_high_uA"] == ""
    assert d7["duty_pct"] == pytest.approx(10.0)
    assert d1["edges"] == 0 and d1["t_first_rise_us"] == ""


def test_total_row():
    cur, bits = _trace()
    tot = C.channel_rows(cur, bits, {}, 0)[-1]
    assert tot["e_high_total_uJ"] == pytest.approx(energy_uJ(cur))
    assert tot["i_high_uA"] == pytest.approx(float(cur.mean()))
    assert tot["t_high_total_us"] == pytest.approx(1000 * DT_S * 1e6)
    assert tot["n_high"] == "" and tot["edges"] == ""


def test_aggregate_is_median_counts_are_int_and_empties_skipped():
    cur, bits = _trace()
    r0 = C.channel_rows(cur, bits, {0: "window"}, 0)
    bits2 = bits.copy(); bits2[500:700] &= ~np.uint8(1)
    r1 = C.channel_rows(cur, bits2, {0: "window"}, 1)
    agg = C.aggregate_rows(r0 + r1)
    d0 = next(r for r in agg if r["ch"] == "D0")
    assert d0["repeat"] == "agg" and d0["name"] == "window"
    assert d0["n_high"] == 1 and isinstance(d0["n_high"], int)   # int(median(2, 1))
    d7 = next(r for r in agg if r["ch"] == "D7")
    assert d7["t_high_us"] == ""


def test_csv_roundtrip(tmp_path):
    cur, bits = _trace()
    rows = C.channel_rows(cur, bits, {5: "s5"}, 0)
    rows += C.aggregate_rows(rows)
    p = tmp_path / "channels.csv"
    C.write_channels_csv(p, rows)
    back = C.read_channels_csv(p)
    assert p.read_text().splitlines()[0] == ",".join(C.COLUMNS)
    assert back[5]["name"] == "s5" and back[5]["n_high"] == 1
    assert back[-1]["repeat"] == "agg"
```

- [ ] **Step 2:** `uv run pytest tests/test_channels.py -q` → FAIL (module missing).

- [ ] **Step 3: implement.** `rig/signals.py`: move `SAMPLE_RATE_HZ`, `DT_S`, `VDD_V`, `channel`, `edges`, `energy_uJ`, `energy_mJ`, `has_activity` verbatim from `rig/analysis.py`; rename `_high_intervals` → `high_intervals` (public, same body); add

```python
def any_activity(bits: np.ndarray) -> bool:
    """Start trigger without a named channel: an edge on any of D0..D7."""
    return bool(np.any(np.diff(bits.astype(np.int16)) != 0))
```

`rig/analysis.py` then imports these from `.signals` (`from .signals import DT_S, SAMPLE_RATE_HZ, VDD_V, channel, edges, energy_uJ, energy_mJ, has_activity, high_intervals as _high_intervals`) so existing importers keep working until Task 3. `rig/ppk2.py:16` and `drift.py:22` import from `rig.signals`.

`rig/channels.py`:

```python
"""channels.csv: the same statistics for every logic channel D0..D7 (spec §3.4).
Names are labels; nothing here knows what a channel means."""
from __future__ import annotations

import csv
import pathlib
import statistics

import numpy as np

from .signals import DT_S, channel, edges, energy_uJ, high_intervals

SCHEMA = 1
N_CHANNELS = 8
COLUMNS = ["schema", "repeat", "ch", "name", "edges", "n_high", "t_high_us",
           "t_high_total_us", "e_high_uJ", "e_high_total_uJ", "i_high_uA",
           "duty_pct", "t_first_rise_us"]
_COUNTS = ("edges", "n_high")
_VALUES = ("t_high_us", "t_high_total_us", "e_high_uJ", "e_high_total_uJ",
           "i_high_uA", "duty_pct", "t_first_rise_us")


def _row(repeat, ch: str, name: str, **vals) -> dict:
    r = {c: "" for c in COLUMNS}
    r.update(schema=SCHEMA, repeat=repeat, ch=ch, name=name, **vals)
    return r


def channel_rows(cur: np.ndarray, bits: np.ndarray, names: dict[int, str],
                 repeat: int) -> list[dict]:
    rows = []
    for n in range(N_CHANNELS):
        ch = channel(bits, n)
        rise, fall = edges(ch)
        iv = high_intervals(ch)
        vals: dict = {"edges": int(len(rise) + len(fall)), "n_high": len(iv),
                      "duty_pct": 100.0 * float(ch.mean()) if len(ch) else ""}
        if len(rise):
            vals["t_first_rise_us"] = float(rise[0]) * DT_S * 1e6
        if iv:
            t = [(b - a) * DT_S * 1e6 for a, b in iv]
            e = [energy_uJ(cur[a:b]) for a, b in iv]
            vals.update(t_high_us=float(statistics.median(t)), t_high_total_us=float(sum(t)),
                        e_high_uJ=float(statistics.median(e)), e_high_total_uJ=float(sum(e)),
                        i_high_uA=float(np.concatenate([cur[a:b] for a, b in iv]).mean()))
        rows.append(_row(repeat, f"D{n}", names.get(n, ""), **vals))
    rows.append(_row(repeat, "total", "", e_high_total_uJ=energy_uJ(cur),
                     i_high_uA=float(cur.mean()) if len(cur) else "",
                     t_high_total_us=len(cur) * DT_S * 1e6))
    return rows


def aggregate_rows(rows: list[dict]) -> list[dict]:
    """Median over repeats per channel; counts as int(median); empty cells skipped."""
    out = []
    for ch in [f"D{n}" for n in range(N_CHANNELS)] + ["total"]:
        rr = [r for r in rows if r["ch"] == ch and r["repeat"] != "agg"]
        if not rr:
            continue
        agg = _row("agg", ch, rr[0]["name"])
        for k in _COUNTS + _VALUES:
            xs = [float(r[k]) for r in rr if r[k] != ""]
            if xs:
                m = statistics.median(xs)
                agg[k] = int(m) if k in _COUNTS else float(m)
        out.append(agg)
    return out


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

- [ ] **Step 4:** `uv run pytest -q` → all green.
- [ ] **Step 5:** commit `Kern: signals.py und channels.csv fuer alle acht Kanaele`.

---

### Task 2: neutral `FirmwareSpec`, win records move out

**Files:** Modify `rig/uart.py`, `tests/test_uart.py`, `tests/test_rig_marker_host.py` (import path of `parse_wins`), `tests/test_fake.py`, `tests/test_check.py`. Create `rig/profiles/__init__.py` (empty for now), `rig/profiles/train_steps/__init__.py` (empty for now), `rig/profiles/train_steps/records.py`.

**Interfaces — Produces:**

```python
# rig/uart.py
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,15}$")
@dataclasses.dataclass(frozen=True)
class FirmwareSpec:
    name: str; chip: str; sys_clk_khz: int; dwt_cyccnt: bool
    channels: dict[int, str]          # channel number -> name
    fields: dict[str, str]            # every other spec key=value (not chan/markers/config)
    config: str | None = None
    def channel_of(self, name: str) -> int | None
def parse_banner(lines) -> FirmwareSpec     # no window requirement
def parse_channels(text: str) -> dict[int, str]   # "D0:window|D1:forward" ; SpecError on bad input

# rig/profiles/train_steps/records.py
WINDOW = "window"
PHASE_CYC_KEYS, WinLine, parse_wins, expected_occurrences, phase_cycles   # moved verbatim
@dataclasses.dataclass(frozen=True)
class TrainSpec:
    steps_per_window: int; batch: int; markers: dict[str, int]
    phase_us: dict[str, int]; idle_ms: int
    @classmethod
    def of(cls, spec: FirmwareSpec) -> "TrainSpec"   # SpecError if window/steps_per_window missing or malformed
    def window_ms(self) -> float
```

- [ ] **Step 1: failing tests** (add to `tests/test_uart.py`, replacing `test_parse_banner_requires_window_marker`, `test_firmware_spec_window_ms`, `test_parse_banner_config_and_batch`, `test_parse_banner_defaults_without_config_and_batch` which move to a new `tests/test_train_records.py` using `TrainSpec.of(parse_banner(...))`; move `test_parse_wins*`, `test_win_acc*`, `test_expected_occurrences`, `test_phase_cycles*` there too, importing from `rig.profiles.train_steps.records`):

```python
BOOT = "boot,fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes"


def test_chan_line_gives_channels_and_fields():
    s = parse_banner([BOOT, "spec,steps_per_window=10,config=c,chan=D0:window|D6:dataload,foo=1"])
    assert s.channels == {0: "window", 6: "dataload"}
    assert s.fields == {"steps_per_window": "10", "foo": "1"}
    assert s.config == "c" and s.channel_of("dataload") == 6 and s.channel_of("x") is None


def test_markers_is_an_alias_and_chan_wins():
    assert parse_banner([BOOT, "spec,markers=D0:window|D1:forward"]).channels == {0: "window", 1: "forward"}
    assert parse_banner([BOOT, "spec,markers=D0:window,chan=D2:x"]).channels == {2: "x"}


def test_no_window_needed_and_no_channels_ok():
    assert parse_banner([BOOT, "spec,chan=D3:only"]).channels == {3: "only"}
    assert parse_banner([BOOT, "spec,config=c"]).channels == {}


@pytest.mark.parametrize("chan", ["D8:x", "D0:a|D0:b", "D0:a|D1:a", "D0:=cmd", "D0:1abc",
                                  "D0:" + "a" * 17, "X0:a", "D0", "D0:"])
def test_bad_channels_are_spec_errors(chan):
    with pytest.raises(SpecError):
        parse_banner([BOOT, f"spec,chan={chan}"])
```

In `tests/test_train_records.py`:

```python
from rig.profiles.train_steps.records import TrainSpec
from rig.uart import SpecError, parse_banner

def test_trainspec_requires_window_and_steps():
    boot = "boot,fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes"
    with pytest.raises(SpecError, match="window"):
        TrainSpec.of(parse_banner([boot, "spec,steps_per_window=1,chan=D1:forward"]))
    with pytest.raises(SpecError, match="steps_per_window"):
        TrainSpec.of(parse_banner([boot, "spec,chan=D0:window"]))

def test_trainspec_fields():
    boot = "boot,fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes"
    t = TrainSpec.of(parse_banner([boot, "spec,steps_per_window=10,batch=8,forward_us=2000,"
                                          "backward_us=2500,optim_us=500,idle_ms=50,"
                                          "markers=D0:window|D1:forward|D2:backward|D3:optim"]))
    assert (t.steps_per_window, t.batch, t.idle_ms) == (10, 8, 50)
    assert t.markers == {"window": 0, "forward": 1, "backward": 2, "optim": 3}
    assert t.phase_us == {"forward": 2000, "backward": 2500, "optim": 500}
    assert t.window_ms() == 10 * 5000 / 1000 + 50
```

- [ ] **Step 2:** run → FAIL.
- [ ] **Step 3: implement.** In `uart.py`: remove `WINDOW_MARKER`, `PHASE_CYC_KEYS`, `expected_occurrences`, `WinLine`, `parse_wins`, `_median`, `phase_cycles` (moved verbatim to `records.py`, with `WINDOW_MARKER` renamed `WINDOW`). New parsing:

```python
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,15}$")
_RESERVED = {"chan", "markers", "config"}


def parse_channels(text: str) -> dict[int, str]:
    """'D0:window|D6:dataload' -> {0: 'window', 6: 'dataload'}. Names end up in
    CSV files: the pattern keeps spreadsheet formulas (=, +, -, @) out."""
    out: dict[int, str] = {}
    for item in text.split("|"):
        ch, sep, name = item.partition(":")
        if not sep or not ch.startswith("D") or not ch[1:].isdigit():
            raise SpecError(f"bad channel entry {item!r}")
        n = int(ch[1:])
        if not 0 <= n <= 7:
            raise SpecError(f"channel D{n} outside D0..D7")
        if not NAME_RE.match(name):
            raise SpecError(f"bad channel name {name!r} (want {NAME_RE.pattern})")
        if n in out or name in out.values():
            raise SpecError(f"duplicate channel or name in {text!r}")
        out[n] = name
    return out
```

`parse_banner`: as today up to `b`/`s`; then
`chan = s.get("chan", s.get("markers"))`, `channels = parse_channels(chan) if chan else {}`,
`fields = {k: v for k, v in s.items() if k not in _RESERVED}`,
`FirmwareSpec(name=..., chip=b["chip"], sys_clk_khz=int(b["sys_clk_khz"]), dwt_cyccnt=..., channels=channels, fields=fields, config=s.get("config"))`; KeyError/ValueError → SpecError as today. No window check. `channel_of`: `next((n for n, v in self.channels.items() if v == name), None)`.

`TrainSpec.of`:

```python
    @classmethod
    def of(cls, spec: FirmwareSpec) -> "TrainSpec":
        markers = {name: n for n, name in spec.channels.items()}
        if WINDOW not in markers:
            raise SpecError(f"train_steps needs a '{WINDOW}' channel, firmware names "
                            f"{sorted(markers) or 'none'}")
        f = spec.fields
        try:
            return cls(steps_per_window=int(f["steps_per_window"]),
                       batch=int(f.get("batch", 1)), markers=markers,
                       phase_us={k[:-3]: int(v) for k, v in f.items() if k.endswith("_us")},
                       idle_ms=int(f.get("idle_ms", 0)))
        except KeyError as e:
            raise SpecError(f"train_steps needs {e.args[0]} in the spec line") from None
        except ValueError as e:
            raise SpecError(f"malformed spec field: {e}") from None
```

Callers that used `spec.markers`/`spec.steps_per_window`/`spec.batch` (`run.py`, `fake`-tests) switch to `TrainSpec.of(spec)` now so the suite stays green (`run.py`: `ts = TrainSpec.of(spec)` right after `parse_banner`; replace `spec.markers`→`ts.markers`, `spec.steps_per_window`→`ts.steps_per_window`, `spec.batch`→`ts.batch`; `check_spec` takes `ts` for the steps/batch checks; imports of `parse_wins`, `phase_cycles` from `.profiles.train_steps.records`). `check.py` imports from `records`.

- [ ] **Step 4:** `uv run pytest -q` → green.
- [ ] **Step 5:** commit `FirmwareSpec neutral: chan=, Namensregel; win-Records ins Profil train_steps`.

---

### Task 3: profiles, `Capture`, core `run.py`, `rig-analyze`, manifest, `rigctl check`

**Files:** Create `rig/capture.py`, `rig/profiles/none.py`, `rig/profiles/train_steps/{analysis,energy,check}.py`, `rig/analyze.py`, `tests/test_capture.py`, `tests/test_profiles.py`. Move `rig/analysis.py` → `rig/profiles/train_steps/analysis.py` (window/phase part only; generic helpers already in `signals`), `rig/check.py` → `rig/profiles/train_steps/check.py`, energy parts of `rig/results.py` → `energy.py`. Modify `rig/run.py`, `rig/manifest.py`, `rig/ctl.py`, `rig/profiles/__init__.py`, `rig/profiles/train_steps/__init__.py`, `pyproject.toml` (`rig-analyze = "rig.analyze:main"`), tests importing moved modules (`test_analysis`, `test_check`, `test_results`, `test_ctl`, `test_e2e_fake`, `test_run`, `test_fake`, `test_manifest`).

**Interfaces — Produces:**

```python
# rig/capture.py
@dataclasses.dataclass(frozen=True)
class Repeat:
    index: int; current_uA: np.ndarray; bits: np.ndarray; uart_lines: list[str]
@dataclasses.dataclass(frozen=True)
class Capture:
    spec: FirmwareSpec; manifest: Manifest; res_dir: pathlib.Path; n_repeats: int
    def repeats(self) -> Iterator[Repeat]     # loads trace_<i>.npz one at a time; uart lines from uart.csv
def read_uart_lines(path) -> dict[str, list[str]]   # uart.csv grouped by its 'repeat' label, file order, junk rows skipped
def load_capture(job_dir: pathlib.Path) -> Capture  # manifest + banner from uart.csv; CaptureError if traces missing
class CaptureError(RuntimeError)

# rig/profiles/__init__.py
class Profile(Protocol): NAME; validate; trigger; analyze; check
PROFILES: dict[str, ModuleType] = {"train_steps": train_steps, "none": none}
DEFAULT = "train_steps"
def get_profile(name: str | None) -> ModuleType     # None -> DEFAULT; unknown -> KeyError

# profile module functions (both profiles)
def validate(spec: FirmwareSpec, manifest: Manifest) -> None       # raises ProfileError
def trigger(spec: FirmwareSpec) -> int | None
def analyze(cap: Capture, meta: dict) -> list[str]                 # writes into cap.res_dir; returns warnings
def check(res_dir: pathlib.Path, meta: dict) -> list[str]
class ProfileError(RuntimeError)   # in rig/profiles/__init__.py

# manifest
Manifest.n_steps: int | None ; Manifest.profile: str = "train_steps"
```

`RunError` in `run.py` subclasses nothing new; `run_job` catches `ProfileError` via the existing `RuntimeError` clause in `main`.

- [ ] **Step 1: failing tests.**

`tests/test_capture.py`:

```python
import numpy as np

from rig import results as R
from rig.capture import load_capture, read_uart_lines

MANIFEST = '''[firmware]
elf = "fw.elf"
git_sha = "a"
config_id = "c"
[rig]
dut = "rp2350"
[measurement]
repeats = 2
timeout_s = 60
profile = "none"
'''
BANNER = ["boot,fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes", "spec,config=c,chan=D4:s4"]


def _job(tmp_path, repeats=2):
    job = tmp_path / "job"; res = job / "results"; res.mkdir(parents=True)
    (job / "manifest.toml").write_text(MANIFEST)
    lines = [("banner", "t", l) for l in BANNER] + [("0", "t", "hello"), ("1", "t", "x,1")]
    R.write_uart_csv(res / "uart.csv", lines)
    for i in range(repeats):
        R.write_trace(res / f"trace_{i}.npz", np.full(10, float(i)), np.zeros(10, np.uint8))
    return job


def test_read_uart_lines_groups_by_label(tmp_path):
    job = _job(tmp_path)
    g = read_uart_lines(job / "results" / "uart.csv")
    assert g["banner"] == BANNER and g["0"] == ["hello"] and g["1"] == ["x,1"]


def test_load_capture_yields_repeats_lazily(tmp_path):
    cap = load_capture(_job(tmp_path))
    assert cap.spec.channels == {4: "s4"} and cap.manifest.profile == "none"
    reps = list(cap.repeats())
    assert [r.index for r in reps] == [0, 1]
    assert reps[1].current_uA[0] == 1.0 and reps[0].uart_lines == ["hello"]


def test_load_capture_refuses_missing_traces(tmp_path):
    job = _job(tmp_path)
    (job / "results" / "trace_1.npz").unlink()
    import pytest
    from rig.capture import CaptureError
    with pytest.raises(CaptureError, match="trace_1"):
        load_capture(job)
```

`tests/test_profiles.py`:

```python
import pytest

from rig.profiles import DEFAULT, get_profile
from rig.uart import parse_banner

BOOT = "boot,fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes"


def test_registry():
    assert get_profile(None).NAME == DEFAULT == "train_steps"
    assert get_profile("none").NAME == "none"
    with pytest.raises(KeyError):
        get_profile("nope")


def test_triggers():
    spec = parse_banner([BOOT, "spec,steps_per_window=1,chan=D0:window|D5:x"])
    assert get_profile("train_steps").trigger(spec) == 0
    assert get_profile("none").trigger(spec) is None
```

`tests/test_run.py` additions (fake backend; existing tests keep passing):

```python
def test_run_writes_channels_csv_and_profile_meta(job):
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    rows = read_channels_csv(job / "results" / "channels.csv")
    reps = {r["repeat"] for r in rows}
    assert reps == {0, 1, 2, "agg"}
    assert sum(1 for r in rows if r["repeat"] == 0) == 9
    meta = tomllib.loads((job / "results" / "meta.toml").read_text())
    assert meta["profile"] == "train_steps" and meta["channels"]["D0"] == "window"


def test_profile_none_writes_no_energy_csv(job):
    m = (job / "manifest.toml").read_text().replace("n_steps = 10\n", "") \
        .replace("[measurement]\n", '[measurement]\nprofile = "none"\n')
    (job / "manifest.toml").write_text(m)
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    assert (job / "results" / "channels.csv").exists()
    assert not (job / "results" / "energy.csv").exists()


def test_rig_analyze_reproduces_energy_csv(job):
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    before = read_energy_csv(job / "results" / "energy.csv")
    (job / "results" / "energy.csv").unlink()
    assert analyze_main([str(job)]) == 0
    after = read_energy_csv(job / "results" / "energy.csv")
    assert [r["phase"] for r in after] == [r["phase"] for r in before]
    for a, b in zip(after, before):
        if b["e_uJ"] != "":
            assert a["e_uJ"] == pytest.approx(b["e_uJ"], rel=1e-6)
```

(`read_channels_csv` from `rig.channels`, `analyze_main` = `rig.analyze.main`, `read_energy_csv` from `rig.profiles.train_steps.energy`, `tomllib` imported.)

`tests/test_manifest.py`: `profile` default `train_steps`; `profile = "bogus"` → `ManifestError`; `n_steps` absent → `m.n_steps is None`.

`tests/test_ctl.py`: `rigctl check` on a job whose `meta.toml` has `profile = "none"` and a valid `channels.csv` → rc 0; on a job without `profile` (old) → `train_steps` checks as today.

- [ ] **Step 2:** run → FAIL.

- [ ] **Step 3: implement.**

*Manifest* (`manifest.py`): `n_steps: int | None = None`, `profile: str = "train_steps"` (dataclass fields after the defaults-free ones; `n_steps` moves to the defaulted block). Parse: `n_steps = _positive_int(...) if "n_steps" in ms else None`; `profile = ms.get("profile", "train_steps")`; if `profile not in ("train_steps", "none")` → `ManifestError(f"[measurement] profile must be one of train_steps, none: {profile!r}")`. (Literal set here, not an import of `rig.profiles`, to keep manifest free of numpy.) A test asserts the literal set equals `set(PROFILES)`.

*Moves:* `rig/profiles/train_steps/analysis.py` = `rig/analysis.py` minus the helpers now in `signals` (import them), `WINDOW` imported from `records`. `energy.py` = from `results.py`: `SCHEMA`, `UART_DT_WARN_PCT`, `ENERGY_COLUMNS`, `_fmt`, `_rows_for`, `energy_rows`, `write_energy_csv`, `_typed`, `read_energy_csv`, `uart_warnings`. `check.py` = `rig/check.py` with imports from `records`/`signals`; its `read_uart_csv` is rewritten on top of `capture.read_uart_lines` (labels that parse as int). Delete `rig/analysis.py` and `rig/check.py`. `results.py` keeps `write_uart_csv`, `write_trace`, `write_meta`.

*`rig/capture.py`:*

```python
"""A finished capture on disk: what every profile reads (spec §4.1).
Repeats are loaded one at a time, so a profile's memory is one repeat."""
from __future__ import annotations

import csv
import dataclasses
import pathlib
from collections.abc import Iterator

import numpy as np

from .manifest import Manifest, load_manifest
from .uart import FirmwareSpec, parse_banner


class CaptureError(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class Repeat:
    index: int
    current_uA: np.ndarray
    bits: np.ndarray
    uart_lines: list[str]


def read_uart_lines(path: pathlib.Path) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            line, label = row.get("line"), row.get("repeat")
            if isinstance(line, str) and isinstance(label, str) and line.strip():
                out.setdefault(label, []).append(line)
    return out


@dataclasses.dataclass(frozen=True)
class Capture:
    spec: FirmwareSpec
    manifest: Manifest
    res_dir: pathlib.Path
    n_repeats: int

    def repeats(self) -> Iterator[Repeat]:
        uart = read_uart_lines(self.res_dir / "uart.csv")
        for i in range(self.n_repeats):
            with np.load(self.res_dir / f"trace_{i}.npz") as z:
                cur, bits = z["current_uA"].astype(float), z["bits"]
            yield Repeat(i, cur, bits, uart.get(str(i), []))


def load_capture(job_dir: pathlib.Path) -> Capture:
    res = job_dir / "results"
    manifest = load_manifest(job_dir)
    try:
        banner = read_uart_lines(res / "uart.csv").get("banner", [])
    except OSError as e:
        raise CaptureError(f"uart.csv not readable: {e}") from None
    spec = parse_banner(banner)
    missing = [f"trace_{i}.npz" for i in range(manifest.repeats)
               if not (res / f"trace_{i}.npz").is_file()]
    if missing:
        raise CaptureError(f"traces gone (retention?): {', '.join(missing)}")
    return Capture(spec, manifest, res, manifest.repeats)
```

*`rig/profiles/train_steps/__init__.py`:*

```python
"""Profile train_steps: energy per training step inside D0 windows
(INTERFACE-419.md §5). Everything that knows window/forward/backward/optim."""
from __future__ import annotations

import pathlib
import statistics

from ...capture import Capture
from ...manifest import Manifest
from ...results import write_meta  # noqa: F401  (meta is written by the core)
from ...uart import FirmwareSpec, SpecError
from .. import ProfileError
from . import analysis, energy
from .check import check_job, read_uart_csv
from .records import WINDOW, TrainSpec, parse_wins, phase_cycles

NAME = "train_steps"


def _ts(spec: FirmwareSpec) -> TrainSpec:
    try:
        return TrainSpec.of(spec)
    except SpecError as e:
        raise ProfileError(str(e)) from None


def validate(spec: FirmwareSpec, manifest: Manifest) -> None:
    ts = _ts(spec)
    if manifest.n_steps is None:
        raise ProfileError("profile train_steps needs [measurement] n_steps")
    if ts.steps_per_window != manifest.n_steps:
        raise ProfileError(f"firmware steps_per_window={ts.steps_per_window} but "
                           f"manifest n_steps={manifest.n_steps}: wrong or stale .elf?")
    if ts.batch < 1:
        raise ProfileError(f"firmware reports batch={ts.batch}, must be >= 1")


def trigger(spec: FirmwareSpec) -> int | None:
    return spec.channel_of(WINDOW)


def analyze(cap: Capture, meta: dict) -> list[str]:
    ts = _ts(cap.spec)
    results, lf, ll, af, al = [], [], [], [], []
    for rep in cap.repeats():
        wins = parse_wins(rep.uart_lines)
        uart_us = statistics.median(w.us for w in wins) if wins else None
        cyc = (phase_cycles(wins, ts.steps_per_window, ts.batch, ts.markers)
               if cap.spec.dwt_cyccnt else {})
        results.append(analysis.analyze_repeat(rep.current_uA, rep.bits, ts.markers,
                                                ts.steps_per_window, rep.index, uart_us, cyc))
        with_loss = [w.loss for w in wins if w.loss is not None]
        if with_loss:
            lf.append(with_loss[0]); ll.append(with_loss[-1])
        with_acc = [w.acc for w in wins if w.acc is not None]
        if with_acc:
            af.append(with_acc[0]); al.append(with_acc[-1])
    energy.write_energy_csv(cap.res_dir / "energy.csv", results)
    meta.update(steps_per_window=ts.steps_per_window, batch=ts.batch,
                markers={k: f"D{v}" for k, v in ts.markers.items()})
    if lf:
        meta["loss_first"], meta["loss_last"] = lf, ll
    if af:
        meta["acc_first"], meta["acc_last"] = af, al
    return energy.uart_warnings(results)


def check(res_dir: pathlib.Path, meta: dict) -> list[str]:
    rows = energy.read_energy_csv(res_dir / "energy.csv")
    wins = read_uart_csv(res_dir / "uart.csv") if (res_dir / "uart.csv").exists() else {}
    return check_job(rows, meta, wins)
```

*`rig/profiles/none.py`:*

```python
"""Profile none: the core's channels.csv is the whole result."""
from __future__ import annotations

import pathlib

from ..capture import Capture
from ..channels import read_channels_csv
from ..manifest import Manifest
from ..uart import FirmwareSpec

NAME = "none"


def validate(spec: FirmwareSpec, manifest: Manifest) -> None:
    pass


def trigger(spec: FirmwareSpec) -> int | None:
    return None


def analyze(cap: Capture, meta: dict) -> list[str]:
    return []


def check(res_dir: pathlib.Path, meta: dict) -> list[str]:
    p = res_dir / "channels.csv"
    if not p.exists():
        return ["channels.csv missing"]
    if not any(r["repeat"] != "agg" for r in read_channels_csv(p)):
        return ["channels.csv has no repeat rows"]
    return []
```

*`rig/profiles/__init__.py`:* `ProfileError(RuntimeError)` defined FIRST, then `from . import none, train_steps`, `PROFILES = {m.NAME: m for m in (train_steps, none)}`, `DEFAULT = "train_steps"`, `get_profile(name)` returns `PROFILES[name or DEFAULT]`.

*`run.py` core flow* (replaces steps 4-7 of `run_job`; everything before `meter.start()` stays except the checks):
1. After `parse_banner`: `profile = get_profile(manifest.profile)`; `check_spec(spec, manifest, entry)` (core part: chip, clk, config, wiring of every `spec.channels` entry, message `firmware names D{n} ({name}) but rig ... has no D{n} wired (logic_map)`); `profile.validate(spec, manifest)`; `meta.update(chip=..., sys_clk_khz=..., dwt_cyccnt=..., firmware=spec.name, config=spec.config, profile=profile.NAME, channels={f"D{n}": v for n, v in sorted(spec.channels.items())})`. `meta["n_steps"]` only when not None.
2. Trigger: `trg = profile.trigger(spec)`; if None: `trg = min(spec.channels) if spec.channels else None`. With `trg is None` (no named channel at all: a pure power capture) the core collects one `WARMUP_S` slice, discards it and starts without an edge guard. Otherwise the warm-up loop: `active = has_activity(bits, trg)`; error text `f"D{trg} shows no edges within {waited:.2g} s: check logic-port VCC (pin 36 -> PPK2 VCC), or the trigger channel is quiet longer than one repeat ({manifest.seconds_per_repeat} s)"`.
3. Per repeat: `cur, bits = meter.collect(...)`, `lines = uart.stop()`, `write_trace(...)`, `ch_rows += channel_rows(cur, bits, spec.channels, rep)`, `keep(str(rep), lines, ...)`, log `repeat %d: %d samples, E=%.3f uJ`. No analysis in the loop; `cur`/`bits` go out of scope each iteration.
4. After the `with` (power off) and the `finally` that writes `uart.csv`: `write_channels_csv(res_dir / "channels.csv", ch_rows + aggregate_rows(ch_rows))`; `meta["finished"] = _now()`; `write_meta(...)` (generic, BEFORE the profile so a failing profile leaves it); then `for w in profile.analyze(Capture(spec, manifest, res_dir, manifest.repeats), meta): log.warning("%s", w)`; `write_meta(...)` again with the profile's additions.
5. `main`: add `ProfileError`, `CaptureError` to the handled errors (both are RuntimeError; keep the comment accurate). Remove `analysis.AnalysisError` import path → `from .profiles.train_steps.analysis import AnalysisError`.

*`rig/analyze.py`:*

```python
"""rig-analyze: re-run a job's analysis profile on its stored results (spec §4.5).
    uv run rig-analyze <job-dir> [--profile NAME]"""
from __future__ import annotations

import argparse
import pathlib
import sys
import tomllib

from .capture import CaptureError, load_capture
from .profiles import ProfileError, get_profile
from .profiles.train_steps.analysis import AnalysisError
from .results import write_meta
from .uart import SpecError


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rig-analyze", description=__doc__)
    ap.add_argument("job_dir", type=pathlib.Path)
    ap.add_argument("--profile")
    args = ap.parse_args(argv)
    res = args.job_dir / "results"
    try:
        meta = tomllib.loads((res / "meta.toml").read_text())
        profile = get_profile(args.profile or meta.get("profile"))
        cap = load_capture(args.job_dir)
        profile.validate(cap.spec, cap.manifest)
        for w in profile.analyze(cap, meta):
            print(f"warning: {w}", file=sys.stderr)
        meta["profile"] = profile.NAME
        write_meta(res / "meta.toml", meta)
    except KeyError as e:
        print(f"unknown profile {e}", file=sys.stderr)
        return 2
    except (OSError, ValueError, CaptureError, ProfileError, AnalysisError, SpecError) as e:
        print(f"rig-analyze: {e}", file=sys.stderr)
        return 1
    print(f"{profile.NAME}: {res}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

*`ctl.py` `cmd_check`:* replace the body after the state check with
`meta = tomllib.loads(...)`, `profile = get_profile(meta.get("profile"))`, `problems = profile.check(res, meta)`, keeping the existing `except (OSError, csv.Error, ValueError, TypeError, KeyError)` message. `ctl.py` imports `read_energy_csv` from `rig.profiles.train_steps.energy`.

- [ ] **Step 4:** `uv run pytest -q` → green (update moved-module imports in the tests listed under Files; no assertion changes except `test_uart` window tests already moved in Task 2).
- [ ] **Step 5:** commit `rig-run: neutraler Kern, Profile train_steps/none, rig-analyze`.

---

### Task 4: firmware channel layer

**Files:** `firmware/rig_marker/rig_marker.h`, `rig_marker.c`, `rig_hw.h`, `rig_hw_pico.c`, `rig_hw_host.c`; `tests/test_rig_marker_host.py`.

**Interfaces — Produces (C):**

```c
typedef struct {
    const char *name, *config_id, *extra_boot, *extra_spec;
    uint32_t    sys_clk_khz;
    uint8_t     pin_d0;                 /* GPIO of D0; Dn = pin_d0 + n (rig wiring) */
    uint8_t     d_window, d_forward, d_backward, d_optim;
    const char *chan_names[8];          /* further channels; NULL = unnamed */
    uint16_t    steps_per_window, batch;
} rig_config_t;
#define RIG_CONFIG_DEFAULTS { .name = "rig", .config_id = "unknown", .extra_boot = 0, \
    .extra_spec = 0, .sys_clk_khz = RIG_DEFAULT_SYS_CLK_KHZ, .pin_d0 = 2, \
    .d_window = 0, .d_forward = 1, .d_backward = 2, .d_optim = 3, .chan_names = {0}, \
    .steps_per_window = 1, .batch = 1 }
void rig_chan_set(uint8_t ch, int level);
void rig_chan_put(uint8_t mask, uint8_t value);
/* rig_hw.h */
void rig_hw_chan_init(uint8_t pin_d0);
void rig_hw_chan_put(uint8_t mask, uint8_t value);
```

`rig_hw_gpio` is removed; `rig_hw_init` no longer touches marker pins.

- [ ] **Step 1: failing tests.** The host backend records channel writes: `rig_hw_host.c` keeps `static uint8_t g_level;` and, when env `RIG_HOST_TRACE` is set, prints `chan,<mask hex>,<value hex>,<level hex>` lines (`chan` is not a record key the host parser uses). Tests in `tests/test_rig_marker_host.py`:

```python
CHAN_PROGRAM = r'''
#include <math.h>
#include "rig_marker.h"
int main(void) {
    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "chan_test"; cfg.config_id = "c";
    cfg.chan_names[4] = "s4"; cfg.chan_names[7] = "s7";
    rig_init(&cfg);
    rig_window_begin();
    rig_chan_put(0x90, 0x90);
    rig_chan_set(4, 0);
    rig_window_end(NAN);
    return 0;
}
'''
BAD_PROGRAMS = {
    "dup": 'cfg.chan_names[0] = "x";',              # D0 is the window
    "name": 'cfg.chan_names[5] = "=cmd";',
    "range": "cfg.d_optim = 9;",
}

def test_spec_line_lists_all_named_channels(chan_output):
    spec = parse_banner(chan_output.splitlines())
    assert spec.channels == {0: "window", 1: "forward", 2: "backward", 3: "optim", 4: "s4", 7: "s7"}

def test_every_channel_goes_through_one_masked_write(chan_output):
    ch = [l.split(",")[1:] for l in chan_output.splitlines() if l.startswith("chan,")]
    # window up, put D4|D7, D4 down, window down
    assert ch == [["01", "01", "01"], ["90", "90", "91"], ["10", "00", "81"], ["01", "00", "80"]]

@pytest.mark.parametrize("bad", sorted(BAD_PROGRAMS))
def test_bad_config_emits_err_instead_of_spec(tmp_path, bad):
    out = build_and_run(tmp_path, bad, CHAN_PROGRAM.replace("rig_init(&cfg);",
                                                            BAD_PROGRAMS[bad] + " rig_init(&cfg);"))
    assert "\nspec," not in out and any(l.startswith("err,chan,") for l in out.splitlines())
```

(`chan_output` fixture = `build_and_run(..., "chan", CHAN_PROGRAM)` with env `RIG_HOST_TRACE=1`; extend `build_and_run` with an `env` parameter.) The existing tests stay; `test_boot_and_spec_lines` now expects `chan=D0:window|D1:forward|D2:backward|D3:optim`.

- [ ] **Step 2:** run → FAIL.
- [ ] **Step 3: implement.** `rig_marker.c`:
  - `rig_init`: copy cfg; build `names[8]` from `d_*` markers + `chan_names`; validate (`pin_d0 <= 22` so D7 <= GP29, else reason `pin_d0`; channel ≤ 7, else `range`; a channel used by two markers or by a marker AND a non-NULL `chan_names[n]`, or the same name twice, is reason `dup`; name pattern `[A-Za-z][A-Za-z0-9_-]{0,15}` checked by a small loop); on failure `emit("err,chan,%s\r\n", reason)` after the boot line and return without the spec line (channels are still initialised low so the pins are defined). Otherwise `rig_hw_chan_init(cfg->pin_d0)`, boot line, spec line with `chan=` built into a local `char chan[160]` via `snprintf` loop over n = 0..7.
  - `rig_chan_put(mask, value)` → `rig_hw_chan_put(mask, value)`; `rig_chan_set(ch, level)` → `rig_chan_put(1u << ch, level ? 1u << ch : 0)` for ch ≤ 7, else ignored.
  - window/phase functions call `rig_chan_set(g_cfg.d_window, ...)` / `rig_chan_set(d_of(p), ...)`; `g_pin[]` becomes `g_d[]`.
  - `rig_hw_pico.c`: `rig_hw_chan_init(pin_d0)`: `uint32_t m = 0xFFu << pin_d0; gpio_init_mask(m); gpio_set_dir_out_masked(m); gpio_clr_mask(m);` ; `rig_hw_chan_put`: `gpio_put_masked((uint32_t)mask << g_pin_d0, (uint32_t)value << g_pin_d0);` (`g_pin_d0` static). Comment: one register write, not ISR/multicore-safe on RP2040 (read-modify-write).
  - `rig_hw_host.c`: `g_level = (g_level & ~mask) | (value & mask)`; trace line when `getenv("RIG_HOST_TRACE")`.
  - Header comment updated: eight channels, `chan=`, `err,chan`.
- [ ] **Step 4:** `uv run pytest tests/test_rig_marker_host.py -q` and the full suite → green. Also build the Pico targets: `cmake -S firmware -B /tmp/.../b2040 -DPICO_BOARD=pico && cmake --build ... --target rig_selftest` and the same for `pico2` (after Task 5 edits the selftest; here at least compile the library via the selftest with `RIG_SELFTEST_HI` removed in Task 5 — run the Pico build at the end of Task 5).
- [ ] **Step 5:** commit `rig_marker: ein Kanalpfad fuer D0..D7 (pin_d0, rig_chan_set/put, chan=)`.

---

### Task 5: selftest over eight channels; fake/synth signature; remove `--hi`

**Files:** `firmware/rig_selftest.c`, `firmware/CMakeLists.txt`, `deploy/install.sh`, `rig/selftest.py`, `rig/ctl.py`, `rig/synth.py`, `rig/fake.py`, `tests/test_selftest.py`, `tests/test_ctl.py`, `tests/test_fake.py`, `tests/test_e2e_fake.py`.

**Interfaces — Produces:** `selftest.EXPECTED_CHANNELS = {0: (1, None), 1: (10, 2000.0), 2: (10, 2500.0), 3: (10, 500.0), 4: (1, 1000.0), 5: (1, 2000.0), 6: (1, 3000.0), 7: (1, 4000.0)}` (pulses per frame, median width in us or None = not checked here); `check_selftest(rows, entry, channel_rows) -> list[str]`; `synth.SIGNATURE_MS = {4: 1, 5: 2, 6: 3, 7: 4}`, `synth.SIGNATURE_DELAY_MS = 5`.

- [ ] **Step 1: failing tests** (`tests/test_selftest.py`):

```python
def ch_rows(frames=30, widths=(1000.0, 2000.0, 3000.0, 4000.0), rise=(5.0, 5.0, 5.0, 5.0), n=None):
    rows = []
    for rep in range(3):
        for c in range(8):
            per = 10 if c in (1, 2, 3) else 1
            r = {"repeat": rep, "ch": f"D{c}", "n_high": (n or {}).get(c, frames * per),
                 "t_high_us": "", "t_first_rise_us": ""}
            if c >= 4:
                r["t_high_us"] = widths[c - 4]
                r["t_first_rise_us"] = rise[c - 4]
            rows.append(r)
    return rows

def test_channels_pass():
    assert check_selftest(rows(), ENTRY, ch_rows()) == []

def test_swapped_d5_d6_fails():
    probs = check_selftest(rows(), ENTRY, ch_rows(widths=(1000.0, 3000.0, 2000.0, 4000.0)))
    assert any("D5" in p for p in probs) and any("D6" in p for p in probs)

def test_dead_channel_fails():
    probs = check_selftest(rows(), ENTRY, ch_rows(n={7: 0}))
    assert any("D7" in p for p in probs)

def test_rises_not_together_fail():
    probs = check_selftest(rows(), ENTRY, ch_rows(rise=(5.0, 5.0, 25.0, 5.0)))
    assert any("common edge" in p for p in probs)

def test_clipped_frame_tolerated():
    assert check_selftest(rows(), ENTRY, ch_rows(n={1: 290, 4: 29})) == []
```

(existing tests pass `ch_rows()` as the new third argument.)

`tests/test_fake.py`: the fake trace has D4..D7 pulses of 1/2/3/4 ms with a common rising edge 5 ms after D0 falls, and the banner names `s4..s7`. `tests/test_e2e_fake.py`: `rigctl selftest` against the fake world passes (existing selftest e2e, if present; otherwise add one using the checkout's `firmware/rig_selftest.c`-independent fake elf).

- [ ] **Step 2:** run → FAIL.
- [ ] **Step 3: implement.**
  - `synth.build_period`: after the window, idle is built as: `SIGNATURE_DELAY_MS` ms of 0, then for k in 1..4 one ms where the bits are the OR of `1 << (3 + j)` for j ≥ k (all four up in the first ms, D4 drops after 1 ms ...), then the rest of `idle_ms` at 0; current stays `idle_uA`. `MARKERS` unchanged; add `NAMES = {**{v: k for k, v in MARKERS.items()}, 4: "s4", 5: "s5", 6: "s6", 7: "s7"}`.
  - `fake.banner`: `chan=` built from `synth.NAMES` instead of `markers=`.
  - `selftest.check_selftest(rows, entry, channel_rows)`: existing checks, then per repeat: `F = D0 n_high`; `F < 3` → problem; for each channel c with (per, width): `n` must be in `[(F-1)*per, (F+1)*per]` else `f"D{c}: {n} pulses in repeat {rep}, expected {F*per} (+-{per})"`; for c ≥ 4 median over repeats of `t_high_us` within `max(1 %, 20 us)` of width else `f"D{c}: pulse {t:.0f} us, expected {width:.0f} us -- wire swapped or dead?"`; per repeat `max(rise) - min(rise)` of D4..D7 ≤ 10 us else `f"repeat {rep}: D4..D7 have no common edge (first rises {…})"`.
  - `ctl.cmd_selftest`: read `channels.csv` too (`read_channels_csv(info.path / "results" / "channels.csv")`); remove `--hi` and `hi=` from `default_selftest_elf`.
  - `firmware/rig_selftest.c`: drop `RIG_SELFTEST_HI` block; `cfg.chan_names[4..7] = "s4".."s7"`; idle as in spec §6.1; header comment lists eight channels.
  - `firmware/CMakeLists.txt`: drop `RIG_SELFTEST_HI`. `deploy/install.sh`: drop the `for hi` loop (one elf per dut); delete stale `rig_selftest-*-hi.elf*` in `$DEST/firmware/build`.
- [ ] **Step 4:** full suite green; Pico builds for `pico` and `pico2` compile (`PICO_SDK_PATH=~/work/pico-sdk`).
- [ ] **Step 5:** commit `Selbsttest ueber alle acht Kanaele; --hi entfaellt`.

---

### Task 6: docs, version, hardware verification

**Files:** `INTERFACE-419.md` (§1 eight channels, `chan=`, `rig_chan_*`, rule 1 reason; §3 `err,chan`), `WIRING.md` §4 (acceptance = one selftest over D0..D7), `README.md` (results: `channels.csv`, profiles, `rig-analyze`, manifest `profile`, selftest without `--hi`), `docs/DESIGN.md` §4/§6 (core/profile split, pointer to the spec), `pyproject.toml` + `rig/version.py` if it holds the version → 0.3.0.

- [ ] **Step 1:** edit docs; `uv run pytest -q` green.
- [ ] **Step 2:** commit `Version 0.3.0: neutraler Kern, Profile, acht Kanaele`.
- [ ] **Step 3 (hardware, needs the installed version or the checkout config):** `uv run rigctl --config <scratch>/rigctl-draft.toml selftest rig-X --elf firmware/build-<dut>/rig_selftest.elf` for rig-a..rig-d; all PASS, E_step inside the registry bands.
