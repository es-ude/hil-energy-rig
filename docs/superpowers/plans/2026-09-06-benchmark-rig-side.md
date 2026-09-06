# Benchmark Firmware, Part 1 (rig repo) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Everything the spec needs inside `odt-energy-rig`: the `rig_marker` C library (Pico and host backends) with the selftest firmware rewritten on it, the UART parser fields for `batch`/`config`/per-phase cycles/loss, `energy.csv` schema 2 with a `cyc` column, the fake backend emitting the new records, and `rigctl check` as the machine-checkable verdict for any benchmark job.

**Architecture:** Host side stays in the `rig/` package: `uart.py` parses, `analysis.py` carries per-phase cycles next to energy, `results.py` writes schema 2, `check.py` judges, `ctl.py` exposes `check`. The firmware library is protocol code (`rig_marker.c`) over a five-function hardware seam (`rig_hw.h`) with a Pico and a host implementation, so the record format is unit-tested on the PC with `cc` and validated on the rig by the rewritten selftest. Batch 1 (selftest) and batch 8 (benchmark) occurrence structures are both exercised by the fake backend.

**Tech Stack:** Python 3.13 via `uv`, numpy, pytest; C11 with pico-sdk 2.x (`PICO_SDK_PATH=/home/leo/work/pico-sdk`), Ninja, `arm-none-eabi-gcc`; plain `cc` for the host backend test.

**Spec:** `docs/superpowers/specs/2026-09-06-benchmark-firmware-design.md` §3, §6, §7 (rig-repo rows). Parts 2 (ODT hook) and 3 (base-project example) are separate plans in their repos.

## Global Constraints

- Python only via `uv run ...`; tests with `RIG_RUN_FAST=1 uv run pytest -q`. The suite is green (203 tests) at the start; it must stay green after every task.
- `win` record: the four positional fields `win,<nr>,<steps>,<us>,<cyc>` stay first and unchanged; everything new is `key=value` after them. Old parsers and old CSVs keep working.
- `spec` record keys: `steps_per_window`, `batch`, `config`, `markers=D<n>:<name>|...`; the selftest additionally keeps `forward_us`, `backward_us`, `optim_us`, `idle_ms` (spec §3.2, byte-compatible extra fields).
- Expected occurrences per window: `forward`, `backward` → `steps_per_window × batch`; `optim` and any other marker → `steps_per_window`. `batch` defaults to 1 when the firmware does not report it.
- Cycles to microseconds: `us = cyc * 1000 / sys_clk_khz`.
- `energy.csv`: `SCHEMA = 2`, columns `schema, repeat, phase, n, t_us, e_uJ, i_uA, e_step_uJ, uart_dt_pct, cyc`; `cyc` is the median per-occurrence cycles (per-window sum divided by expected occurrences), empty when unknown.
- Firmware: UART only outside windows (D0 low first, then the line); no printf inside a window; LED off after one 200 ms boot flash; DWT via absolute addresses `0xE000EDFC`, `0xE0001000`, `0xE0001004`.
- Marker channel numbers in the spec line come from the config's `d_*` fields, never from pin arithmetic.
- Commit messages: German imperative summary line, body explains why, attribution trailer from the session reminder. Commit after every task.

## File Structure

| File | Responsibility |
|---|---|
| `rig/uart.py` | `FirmwareSpec` gains `config`, `batch`; `WinLine` gains `extra` and typed accessors; `expected_occurrences()`, `phase_cycles()` |
| `rig/synth.py` | `build_period(batch=...)`: batch forward/backward pairs per step, then one optim |
| `rig/analysis.py` | `RepeatResult.cyc: dict[str, float]` carried through `analyze_repeat` and `aggregate` |
| `rig/results.py` | schema 2 writer/reader with `cyc` column |
| `rig/run.py` | `check_spec` config mismatch; cycles from `win` lines into the result; `meta.toml` fields `config`, `batch`, `loss_first`, `loss_last` |
| `rig/fake.py` | new banner/win fields, `RIG_FAKE_BATCH`, mode `config-mismatch` |
| `rig/check.py` | `check_job(rows, meta, wins_by_repeat) -> list[str]` |
| `rig/ctl.py` | `rigctl check <job-id>` |
| `firmware/rig_marker/rig_marker.h` | public API (spec §3.1) |
| `firmware/rig_marker/rig_hw.h` | internal hardware seam |
| `firmware/rig_marker/rig_marker.c` | protocol: config, counters, record formatting |
| `firmware/rig_marker/rig_hw_pico.c` | pico-sdk backend |
| `firmware/rig_marker/rig_hw_host.c` | host backend (stdout, no GPIO) |
| `firmware/rig_marker/CMakeLists.txt` | `rig_marker` static library, backend by `PICO_BOARD` |
| `firmware/rig_selftest.c`, `firmware/CMakeLists.txt` | selftest on the library |
| `tests/test_rig_marker_host.py` | compiles the host backend with `cc`, checks records |
| `INTERFACE-419.md`, `README.md`, `docs/DESIGN.md` | protocol §3 update, library section, schema 2 |

---

### Task 1: UART parser fields (`config`, `batch`, `win` extras, expected occurrences, phase cycles)

**Files:**
- Modify: `rig/uart.py:38-113`
- Test: `tests/test_uart.py`

**Interfaces:**
- Produces: `FirmwareSpec.config: str | None`, `FirmwareSpec.batch: int` (default 1); `WinLine.extra: dict[str, str]`, properties `WinLine.loss -> float | None`, `WinLine.cycles(key) -> int | None`; `PHASE_CYC_KEYS = {"forward": "fwd_cyc", "backward": "bwd_cyc", "optim": "opt_cyc"}`; `expected_occurrences(name, steps, batch) -> int`; `phase_cycles(wins, steps, batch, markers) -> dict[str, float]` (per-occurrence median cycles per marker name incl. `"window"`, only for keys present).

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_uart.py`:

```python
from rig.uart import (PHASE_CYC_KEYS, WinLine, expected_occurrences, phase_cycles)

SPEC2 = ("spec,steps_per_window=10,batch=8,config=har_float32,"
         "markers=D0:window|D1:forward|D2:backward|D3:optim")
WIN2 = ("win,7,10,412345,61851750,fwd_cyc=24000000,bwd_cyc=32000000,"
        "opt_cyc=1500000,epoch=2,step=27,loss=1.2345")


def test_parse_banner_config_and_batch():
    spec = parse_banner([BOOT, SPEC2])
    assert spec.config == "har_float32" and spec.batch == 8
    assert spec.phase_us == {} and spec.idle_ms == 0


def test_parse_banner_defaults_without_config_and_batch():
    spec = parse_banner([BOOT, SPEC])
    assert spec.config is None and spec.batch == 1


def test_parse_wins_keeps_positional_and_collects_extras():
    w = parse_wins([WIN2, "win,8,10,412300,61845000"])
    assert (w[0].nr, w[0].steps, w[0].us, w[0].cyc) == (7, 10, 412345, 61851750)
    assert w[0].extra["fwd_cyc"] == "24000000" and w[0].loss == 1.2345
    assert w[0].cycles("bwd_cyc") == 32000000 and w[0].cycles("opt_cyc") == 1500000
    assert w[1].extra == {} and w[1].loss is None and w[1].cycles("fwd_cyc") is None
    assert parse_wins(["win,9,10,1,1,loss=nan"])[0].loss is None


def test_expected_occurrences():
    assert expected_occurrences("forward", 10, 8) == 80
    assert expected_occurrences("backward", 10, 8) == 80
    assert expected_occurrences("optim", 10, 8) == 10
    assert expected_occurrences("window", 10, 8) == 1
    assert expected_occurrences("other", 10, 8) == 10
    assert expected_occurrences("forward", 10, 1) == 10


def test_phase_cycles_per_occurrence():
    wins = [WinLine(1, 10, 412345, 61851750, {"fwd_cyc": "24000000", "bwd_cyc": "32000000",
                                              "opt_cyc": "1500000"}),
            WinLine(2, 10, 412345, 61851752, {"fwd_cyc": "24000080", "bwd_cyc": "32000000",
                                              "opt_cyc": "1500010"})]
    markers = {"window": 0, "forward": 1, "backward": 2, "optim": 3}
    cyc = phase_cycles(wins, steps=10, batch=8, markers=markers)
    assert cyc["window"] == 61851751.0
    assert cyc["forward"] == (24000000 + 24000080) / 2 / 80
    assert cyc["backward"] == 32000000 / 80 and cyc["optim"] == 1500005 / 10


def test_phase_cycles_without_extras_gives_window_only():
    cyc = phase_cycles([WinLine(1, 10, 50038, 7505710, {})], 10, 1,
                       {"window": 0, "forward": 1})
    assert cyc == {"window": 7505710.0}
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `RIG_RUN_FAST=1 uv run pytest -q tests/test_uart.py`
Expected: ImportError on `PHASE_CYC_KEYS` (collection fails).

- [ ] **Step 3: Implement**

In `rig/uart.py` replace the `FirmwareSpec` dataclass, the tail of `parse_banner`, the `WinLine` dataclass and `parse_wins` with:

```python
PHASE_CYC_KEYS = {"forward": "fwd_cyc", "backward": "bwd_cyc", "optim": "opt_cyc"}


@dataclasses.dataclass(frozen=True)
class FirmwareSpec:
    name: str
    chip: str
    sys_clk_khz: int
    dwt_cyccnt: bool
    steps_per_window: int
    markers: dict[str, int]
    phase_us: dict[str, int]
    idle_ms: int
    config: str | None = None      # firmware's config id (spec line), None if unreported
    batch: int = 1                 # forward/backward passes per optimizer step

    def window_ms(self) -> float:
        return self.steps_per_window * sum(self.phase_us.values()) / 1000.0 + self.idle_ms
```

and in `parse_banner`, inside the `try`, extend the `FirmwareSpec(...)` call:

```python
            idle_ms=int(s.get("idle_ms", 0)),
            config=s.get("config"),
            batch=int(s.get("batch", 1)),
```

Add `import math` to the imports, and after `parse_banner`:

```python
def expected_occurrences(name: str, steps: int, batch: int) -> int:
    """How often a marker goes high per window: forward/backward once per
    sample (steps*batch), optim once per step, the window itself once."""
    if name == WINDOW_MARKER:
        return 1
    if name in ("forward", "backward"):
        return steps * batch
    return steps


@dataclasses.dataclass(frozen=True)
class WinLine:
    nr: int
    steps: int
    us: int
    cyc: int
    extra: dict[str, str] = dataclasses.field(default_factory=dict)

    @property
    def loss(self) -> float | None:
        """None when absent, unparsable or NaN (the selftest sends loss=nan:
        it has no loss, and 'nan < nan' must not read as 'did not decrease')."""
        try:
            v = float(self.extra["loss"])
        except (KeyError, ValueError):
            return None
        return None if math.isnan(v) else v

    def cycles(self, key: str) -> int | None:
        try:
            return int(self.extra[key])
        except (KeyError, ValueError):
            return None


def parse_wins(lines: list[str]) -> list[WinLine]:
    out = []
    for p in parse_tolerant(lines)[0]:
        if p["key"] != "win" or len(p["fields"]) < 4:
            continue
        try:
            nr, steps, us, cyc = (int(f) for f in p["fields"][:4])
        except ValueError:
            continue
        out.append(WinLine(nr, steps, us, cyc, _kv(p["fields"][4:])))
    return out


def _median(xs: list[float]) -> float:
    xs = sorted(xs)
    n = len(xs)
    return (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2) if xs else float("nan")


def phase_cycles(wins: list[WinLine], steps: int, batch: int,
                 markers: dict[str, int]) -> dict[str, float]:
    """Median DWT cycles per OCCURRENCE of each marker, from the win lines:
    per-window sums divided by expected_occurrences(). Only names the
    firmware actually reported (window: always, from the positional field)."""
    out: dict[str, float] = {}
    if not wins:
        return out
    out[WINDOW_MARKER] = _median([float(w.cyc) for w in wins])
    for name in markers:
        key = PHASE_CYC_KEYS.get(name)
        if key is None:
            continue
        vals = [w.cycles(key) for w in wins]
        vals = [float(v) for v in vals if v is not None]
        if vals:
            out[name] = _median(vals) / expected_occurrences(name, steps, batch)
    return out
```

- [ ] **Step 4: Run the tests**

Run: `RIG_RUN_FAST=1 uv run pytest -q tests/test_uart.py`
Expected: all pass (existing `test_parse_wins` still passes: `WinLine` compares positionally through the tuple in that test).

- [ ] **Step 5: Commit**

```bash
git add rig/uart.py tests/test_uart.py
git commit -m "UART-Parser: batch, config und key=value-Felder der win-Zeile (Zyklen je Phase, loss)"
```

---

### Task 2: Synthetic traces with batch, cycles in `RepeatResult`

**Files:**
- Modify: `rig/synth.py:27-41`, `rig/analysis.py:74-137`
- Test: `tests/test_analysis.py`

**Interfaces:**
- Consumes: nothing new.
- Produces: `synth.build_period(steps=10, batch=1, ...)`; `analysis.analyze_repeat(..., phase_cyc: dict[str, float] | None = None)`; `RepeatResult.cyc: dict[str, float]` (per-occurrence median cycles by marker name, `"window"` included; empty dict when unknown); `aggregate()` medians `cyc` per name.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_analysis.py`:

```python
def test_build_period_batch_structure():
    from rig.synth import build_period
    from rig import analysis as A
    cur, bits = build_period(steps=2, batch=3)
    wins = A.find_windows(bits, 0)
    assert len(wins) == 1
    a, b = wins[0]
    assert len(A.phase_intervals(bits, 1, a, b)) == 6      # forward: steps*batch
    assert len(A.phase_intervals(bits, 2, a, b)) == 6      # backward
    assert len(A.phase_intervals(bits, 3, a, b)) == 2      # optim: steps


def test_analyze_repeat_carries_cycles_and_aggregate_medians_them():
    from rig.synth import MARKERS, build_period
    from rig import analysis as A
    cur, bits = build_period()
    idle = 5000
    cur = np.concatenate([[20000.0] * idle, cur, [20000.0] * idle, cur])
    bits = np.concatenate([[0] * idle, bits, [0] * idle, bits]).astype(np.uint8)
    r0 = A.analyze_repeat(cur, bits, MARKERS, 10, 0, None,
                          phase_cyc={"window": 7500000.0, "forward": 300000.0})
    r1 = A.analyze_repeat(cur, bits, MARKERS, 10, 1, None,
                          phase_cyc={"window": 7500010.0, "forward": 300020.0})
    r2 = A.analyze_repeat(cur, bits, MARKERS, 10, 2, None)
    assert r2.cyc == {}
    agg = A.aggregate([r0, r1])
    assert agg.cyc == {"window": 7500005.0, "forward": 300010.0}
    assert A.aggregate([r0, r2]).cyc == {"window": 7500000.0, "forward": 300000.0}
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `RIG_RUN_FAST=1 uv run pytest -q tests/test_analysis.py`
Expected: `TypeError: build_period() got an unexpected keyword argument 'batch'` and `unexpected keyword argument 'phase_cyc'`.

- [ ] **Step 3: Implement**

`rig/synth.py`, replace `build_period`:

```python
def build_period(steps: int = 10, phase_us: dict[str, int] = PHASE_US,
                 idle_ms: int = 50, markers: dict[str, int] = MARKERS,
                 levels: Levels = Levels(), batch: int = 1) -> tuple[np.ndarray, np.ndarray]:
    """One window (D0 high) of `steps` steps + idle. A step is `batch`
    forward/backward pairs followed by one optim phase, the structure of the
    benchmark loop (spec §5.3); batch=1 is the selftest."""
    cur, bits = [], []

    def phase(name: str) -> None:
        n = phase_us[name] * SAMPLE_RATE_HZ // 1_000_000
        cur.extend([levels.of(name)] * n)
        bits.extend([(1 << markers["window"]) | (1 << markers[name])] * n)

    for _ in range(steps):
        for _ in range(batch):
            phase("forward")
            phase("backward")
        phase("optim")
    n_idle = idle_ms * SAMPLE_RATE_HZ // 1000
    cur += [levels.idle_uA] * n_idle
    bits += [0] * n_idle
    return np.asarray(cur, dtype=float), np.asarray(bits, dtype=np.uint8)
```

`rig/analysis.py`: add the field and parameter.

```python
@dataclasses.dataclass(frozen=True)
class RepeatResult:
    repeat: int
    windows: int
    t_window_us: float
    e_window_uJ: float
    e_step_uJ: float
    i_mean_uA: float
    samples: int
    uart_dt_pct: float
    phases: dict[str, PhaseStat]
    cyc: dict[str, float] = dataclasses.field(default_factory=dict)  # per-occurrence DWT cycles
```

`analyze_repeat` signature and return:

```python
def analyze_repeat(cur: np.ndarray, bits: np.ndarray, markers: dict[str, int],
                   steps_per_window: int, repeat: int,
                   uart_window_us: float | None,
                   phase_cyc: dict[str, float] | None = None) -> RepeatResult:
    ...
    return RepeatResult(
        repeat=repeat, windows=len(wins), t_window_us=t_win, e_window_uJ=e_win,
        e_step_uJ=e_win / steps_per_window, i_mean_uA=float(np.mean(cur)),
        samples=int(len(cur)), uart_dt_pct=dt_pct, phases=phases,
        cyc=dict(phase_cyc or {}))
```

`aggregate`, before the `return`:

```python
    cyc_names = {n for r in results for n in r.cyc}
    cyc = {n: _median([r.cyc[n] for r in results if n in r.cyc]) for n in cyc_names}
```

and add `cyc=cyc` to the returned `RepeatResult`.

- [ ] **Step 4: Run the full suite**

Run: `RIG_RUN_FAST=1 uv run pytest -q`
Expected: all pass (existing callers pass no `phase_cyc`; `build_period` default `batch=1` is the old structure).

- [ ] **Step 5: Commit**

```bash
git add rig/synth.py rig/analysis.py tests/test_analysis.py
git commit -m "Analyse: Zyklen je Phase im RepeatResult, synthetische Fenster mit batch"
```

---

### Task 3: `energy.csv` schema 2 with `cyc`

**Files:**
- Modify: `rig/results.py:13-58`
- Test: `tests/test_results.py`

**Interfaces:**
- Consumes: `RepeatResult.cyc` (Task 2).
- Produces: `results.SCHEMA == 2`, `ENERGY_COLUMNS` ends with `"cyc"`; `read_energy_csv` returns rows with `cyc` (float or `""`) and reads schema-1 files (no `cyc` key) unchanged.

- [ ] **Step 1: Write the failing tests**

In `tests/test_results.py` change `test_energy_rows_layout`'s assertion `rows[0]["schema"] == 1` to `== 2` and `rows[0]["schema"] == 1` in `test_energy_csv_roundtrip` to `== 2`, then append:

```python
def test_schema2_cyc_column(tmp_path):
    rs = _results()
    rs[0] = dataclasses.replace(rs[0], cyc={"window": 7500000.0, "forward": 300000.0})
    rows = R.energy_rows(rs)
    assert R.ENERGY_COLUMNS[-1] == "cyc"
    assert rows[0]["cyc"] == 7500000.0 and rows[1]["cyc"] == 300000.0
    assert rows[2]["cyc"] == ""                      # backward: unreported
    p = tmp_path / "energy.csv"
    R.write_energy_csv(p, rs)
    back = R.read_energy_csv(p)
    assert back[0]["cyc"] == 7500000.0 and back[2]["cyc"] == ""


def test_read_schema1_file_still_works(tmp_path):
    p = tmp_path / "energy.csv"
    p.write_text("schema,repeat,phase,n,t_us,e_uJ,i_uA,e_step_uJ,uart_dt_pct\n"
                 "1,0,window,29,50040.0,3095.9,16941.9,309.59,0.004\n")
    rows = R.read_energy_csv(p)
    assert rows[0]["schema"] == 1 and "cyc" not in rows[0]
```

Add `import dataclasses` at the top of the test file.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `RIG_RUN_FAST=1 uv run pytest -q tests/test_results.py`
Expected: schema assertions fail (`1 == 2`), `KeyError: 'cyc'`.

- [ ] **Step 3: Implement**

`rig/results.py`:

```python
SCHEMA = 2                     # 2 (2026-09-06): + cyc, per-occurrence DWT cycles
UART_DT_WARN_PCT = 0.1
ENERGY_COLUMNS = ["schema", "repeat", "phase", "n", "t_us", "e_uJ", "i_uA",
                  "e_step_uJ", "uart_dt_pct", "cyc"]
```

and in `_rows_for`:

```python
def _rows_for(r: RepeatResult, label) -> list[dict]:
    rows = [{
        "schema": SCHEMA, "repeat": label, "phase": WINDOW, "n": r.windows,
        "t_us": r.t_window_us, "e_uJ": r.e_window_uJ, "i_uA": r.i_mean_uA,
        "e_step_uJ": r.e_step_uJ, "uart_dt_pct": _fmt(r.uart_dt_pct),
        "cyc": _fmt(r.cyc.get(WINDOW, float("nan")))}]
    for name, p in r.phases.items():
        rows.append({
            "schema": SCHEMA, "repeat": label, "phase": name, "n": p.n,
            "t_us": _fmt(p.t_us), "e_uJ": _fmt(p.e_uJ), "i_uA": _fmt(p.i_uA),
            "e_step_uJ": _fmt(p.e_uJ), "uart_dt_pct": "",
            "cyc": _fmt(r.cyc.get(name, float("nan")))})
    return rows
```

`read_energy_csv` needs no change: `csv.DictReader` yields only the columns present.

- [ ] **Step 4: Run the full suite**

Run: `RIG_RUN_FAST=1 uv run pytest -q`
Expected: all pass. `tests/test_ctl.py::_write_energy_csv` and `test_selftest.py` never read `schema`, so they are unaffected.

- [ ] **Step 5: Commit**

```bash
git add rig/results.py tests/test_results.py
git commit -m "energy.csv schema 2: Spalte cyc mit DWT-Zyklen je Vorkommen"
```

---

### Task 4: `rig-run` uses the new fields (config check, cycles, meta)

**Files:**
- Modify: `rig/run.py:34-50` (`check_spec`), `rig/run.py:110-140` (repeat loop, meta)
- Test: `tests/test_run.py`
- Modify: `rig/fake.py` (banner/win fields and the `config-mismatch` mode; Task 5 adds the batch-8 trace)

**Interfaces:**
- Consumes: `FirmwareSpec.config/.batch`, `phase_cycles`, `analyze_repeat(phase_cyc=)`.
- Produces: `RunError("firmware config X but manifest config_id Y: wrong or stale .elf?")`; `meta.toml` keys `config` (str, when reported), `batch` (int), `loss_first` and `loss_last` (lists, one entry per repeat, only when the firmware reports loss).

- [ ] **Step 1: Write the failing tests**

In `tests/test_run.py`, the parametrized `test_run_job_failure_paths` list (line ~76-80) gets one more row:

```python
    ("config-mismatch", "config", True),
```

and append:

```python
def test_meta_records_config_batch_and_cycles(job):
    """The fake firmware echoes the manifest's config_id ("c" in MANIFEST),
    reports batch=1 and per-phase cycles at 150 MHz: they must land in
    meta.toml and energy.csv."""
    import tomllib
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    meta = tomllib.loads((job / "results" / "meta.toml").read_text())
    assert meta["config"] == "c" and meta["batch"] == 1
    assert len(meta["loss_first"]) == 3 and meta["loss_last"][0] < meta["loss_first"][0]
    rows = read_energy_csv(job / "results" / "energy.csv")
    fwd = next(r for r in rows if r["repeat"] == "agg" and r["phase"] == "forward")
    assert fwd["cyc"] == pytest.approx(2000 * 150, rel=1e-6)     # 2000 us at 150 MHz


def test_no_dwt_leaves_cycles_empty(job, monkeypatch):
    """dwt_cyccnt=no in the boot line (RP2040): zeros from the firmware must
    not become 'cyc' values that rigctl check would then reject."""
    import rig.fake as F
    orig = F._State.banner
    monkeypatch.setattr(F._State, "banner",
                        lambda self: [l.replace("dwt_cyccnt=yes", "dwt_cyccnt=no") for l in orig(self)])
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    rows = read_energy_csv(job / "results" / "energy.csv")
    assert all(r["cyc"] == "" for r in rows)
```

The fake's windows are 0.1 s apart (50 ms window + 50 ms idle) and the
fixture captures 0.35 s per repeat, so every repeat sees at least two `win`
lines with a decreasing loss.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `RIG_RUN_FAST=1 uv run pytest -q tests/test_run.py`
Expected: `ValueError: RIG_FAKE_MODE='config-mismatch'` and `KeyError: 'config'`.

- [ ] **Step 3: Implement**

`rig/fake.py`: add the mode and echo config. In `MODES` add `"config-mismatch"`. In `_State.__init__` add:

```python
        self.batch = int(os.environ.get("RIG_FAKE_BATCH", "1"))
        self.config = "stale_" if self.mode == "config-mismatch" else ""
```

`_State.banner` needs the manifest's `config_id`, which the fake never sees; give it a hook: `FakeUart.read_for` stays, but `rig/run.py` passes nothing. Instead the fake reads it from the job dir: `FakeFlasher.program(elf)` receives the elf path inside the job dir, so:

```python
    def program(self, elf: pathlib.Path) -> None:
        if not pathlib.Path(elf).is_file():
            raise FlashError(f"fake: elf not found: {elf}")
        self.st.programmed = True
        try:                                   # echo the submitter's config id like a
            import tomllib                     # real firmware would echo its build config
            m = tomllib.loads((pathlib.Path(elf).parent / "manifest.toml").read_text())
            self.st.config += m["firmware"]["config_id"]
        except (OSError, ValueError, KeyError):
            self.st.config += "unknown"
```

and in `banner()` the spec line becomes:

```python
            f"spec,steps_per_window={self.steps},batch={self.batch},config={self.config},"
            f"forward_us=2000,backward_us=2500,optim_us=500,idle_ms=50,"
            f"markers=D0:window|D1:forward|D2:backward|D3:optim",
```

`wins_between` emits per-phase cycles and a decreasing loss (150 cycles per us; per-window sums = per-occurrence × occurrences):

```python
    def wins_between(self, a: int, b: int) -> list[str]:
        """One 'win' line per window that ENDED in sample range [a, b)."""
        us = self.window_len * 1_000_000 // SAMPLE_RATE_HZ
        occ = self.steps * self.batch
        out = []
        first = a // self.period
        for k in range(first, b // self.period + 1):
            end = k * self.period + self.window_len
            if a <= end < b:
                out.append(f"win,{k},{self.steps},{us},{us * 150},"
                           f"fwd_cyc={PHASE_US['forward'] * 150 * occ},"
                           f"bwd_cyc={PHASE_US['backward'] * 150 * occ},"
                           f"opt_cyc={PHASE_US['optim'] * 150 * self.steps},"
                           f"epoch={k // 8},step={k * self.steps},loss={2.0 / (k + 1):.6g}")
        return out
```

`window_len` must follow batch: in `__init__` use
`self.cur, self.bits = build_period(steps=self.steps, batch=self.batch)` and
`self.window_len = self.steps * ((PHASE_US["forward"] + PHASE_US["backward"]) * self.batch + PHASE_US["optim"]) * SAMPLE_RATE_HZ // 1_000_000`.

`rig/run.py` `check_spec`, after the `steps_per_window` check:

```python
    if spec.config is not None and spec.config != manifest.config_id:
        raise RunError(f"firmware config {spec.config} but manifest config_id "
                       f"{manifest.config_id}: wrong or stale .elf?")
```

`run_job`: after `meta.update(chip=...)` add `config=spec.config, batch=spec.batch` to that `update` call (`write_meta` drops `None`). In the repeat loop replace the `analyze_repeat` call and collect losses:

```python
        losses_first: list[float] = []
        losses_last: list[float] = []
        for rep in range(manifest.repeats):
            uart.start()
            cur, bits = meter.collect(manifest.seconds_per_repeat)
            lines = uart.stop()
            wins = parse_wins(lines)
            uart_us = statistics.median(w.us for w in wins) if wins else None
            # No cycle counter (RP2040): the firmware sends zeros, which are not
            # measurements. Leave cyc empty instead of failing rigctl check.
            cyc = (phase_cycles(wins, spec.steps_per_window, spec.batch, spec.markers)
                   if spec.dwt_cyccnt else {})
            r = analysis.analyze_repeat(cur, bits, spec.markers,          # 6.
                                        spec.steps_per_window, rep, uart_us, cyc)
            with_loss = [w.loss for w in wins if w.loss is not None]
            if with_loss:
                losses_first.append(with_loss[0])
                losses_last.append(with_loss[-1])
```

and after the loop, before `write_meta`:

```python
    if losses_first:
        meta["loss_first"], meta["loss_last"] = losses_first, losses_last
```

Import `phase_cycles` from `.uart`.

- [ ] **Step 4: Run the full suite**

Run: `RIG_RUN_FAST=1 uv run pytest -q`
Expected: all pass. If `test_meta_records_config_batch_and_cycles` fails on `loss_last < loss_first`, the fake's window count per 0.3 s repeat is below 2 at `seconds_per_repeat` of the fixture; then assert `loss_last <= loss_first` instead.

- [ ] **Step 5: Commit**

```bash
git add rig/run.py rig/fake.py tests/test_run.py
git commit -m "rig-run: config gegen Manifest pruefen, Zyklen je Phase und loss aus den win-Zeilen"
```

---

### Task 5: Fake backend with batch 8

**Files:**
- Modify: `rig/fake.py` (done in Task 4 except the batch trace), `tests/test_fake.py`

**Interfaces:**
- Produces: env `RIG_FAKE_BATCH` (default 1) changes the synthetic trace and the `spec`/`win` lines consistently.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_fake.py`:

```python
def test_fake_batch_eight_structure(monkeypatch):
    from rig import analysis as A
    from rig.fake import FakeBackend
    from rig.registry import RigEntry
    from rig.uart import parse_banner, parse_wins, phase_cycles
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    monkeypatch.setenv("RIG_FAKE_BATCH", "8")
    entry = RigEntry("rig-f", "rp2350", "P", "K", 1, {}, backend="fake")
    be = FakeBackend()
    st = be._st(entry)
    spec = parse_banner(st.banner())
    assert spec.batch == 8
    cur, bits = st.take(len(st.cur) * 2)
    wins = A.find_windows(bits, 0)
    a, b = wins[0]
    assert len(A.phase_intervals(bits, 1, a, b)) == 80 and len(A.phase_intervals(bits, 3, a, b)) == 10
    lines = st.wins_between(0, len(st.cur) * 2)
    cyc = phase_cycles(parse_wins(lines), 10, 8, spec.markers)
    assert cyc["forward"] == 2000 * 150 and cyc["optim"] == 500 * 150
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `RIG_RUN_FAST=1 uv run pytest -q tests/test_fake.py`
Expected: FAIL if the Task 4 `__init__` change for `window_len`/`build_period(batch=)` is incomplete; PASS otherwise (then this test documents the behaviour; proceed).

- [ ] **Step 3: Implement**

Only if failing: make `_State.__init__` read `RIG_FAKE_BATCH` before `build_period` and compute `window_len` as written in Task 4 step 3.

- [ ] **Step 4: Run the full suite**

Run: `RIG_RUN_FAST=1 uv run pytest -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add rig/fake.py tests/test_fake.py
git commit -m "FakeBackend: RIG_FAKE_BATCH fuer die Vorkommensstruktur des Benchmark-Loops"
```

---

### Task 6: `rig/check.py` and `rigctl check`

**Files:**
- Create: `rig/check.py`
- Modify: `rig/ctl.py` (new `cmd_check`, parser entry)
- Test: `tests/test_check.py` (new), `tests/test_ctl.py`

**Interfaces:**
- Consumes: `read_energy_csv` rows, `meta.toml` dict (`markers`, `steps_per_window`, `sys_clk_khz`, optional `batch`), `uart.csv` lines grouped by repeat.
- Produces: `check.check_job(rows: list[dict], meta: dict, wins_by_repeat: dict[int, list[WinLine]]) -> list[str]`; `check.read_uart_csv(path) -> dict[int, list[WinLine]]`; `rigctl check <job-id>` exit 0 (`check PASSED: <path>`) or 1 (problem list), 2 for unknown job.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_check.py`:

```python
from rig.check import check_job
from rig.uart import WinLine

META = {"markers": {"window": "D0", "forward": "D1", "backward": "D2", "optim": "D3"},
        "steps_per_window": 10, "sys_clk_khz": 150000, "batch": 8}


def rows(n_fwd=80, n_bwd=80, n_opt=10, dt=0.004, fwd_cyc=300000.0, e_fwd=124.5, e_win=3098.0):
    out = []
    for rep in (0, 1, "agg"):
        out += [
            {"repeat": rep, "phase": "window", "n": 5, "t_us": 412345.0, "e_uJ": e_win * 8,
             "e_step_uJ": e_win * 8 / 10, "uart_dt_pct": dt, "cyc": 61851750.0},
            {"repeat": rep, "phase": "forward", "n": n_fwd, "t_us": 2000.0, "e_uJ": e_fwd,
             "e_step_uJ": e_fwd, "uart_dt_pct": "", "cyc": fwd_cyc},
            {"repeat": rep, "phase": "backward", "n": n_bwd, "t_us": 2500.0, "e_uJ": 154.1,
             "e_step_uJ": 154.1, "uart_dt_pct": "", "cyc": 375000.0},
            {"repeat": rep, "phase": "optim", "n": n_opt, "t_us": 500.0, "e_uJ": 30.9,
             "e_step_uJ": 30.9, "uart_dt_pct": "", "cyc": 75000.0},
        ]
    return out


def wins(losses=(1.8, 1.5, 1.2)):
    return {rep: [WinLine(i, 10, 412345, 61851750, {"loss": str(l)})
                  for i, l in enumerate(losses)] for rep in (0, 1)}


def test_pass():
    assert check_job(rows(), META, wins()) == []


def test_batch_defaults_to_one():
    meta = {k: v for k, v in META.items() if k != "batch"}
    assert check_job(rows(n_fwd=10, n_bwd=10), meta, wins()) == []
    assert any("expected 10" in p for p in check_job(rows(), meta, wins()))


def test_occurrence_count_mismatch():
    assert any("forward: 79 per window, expected 80" in p
               for p in check_job(rows(n_fwd=79), META, wins()))
    assert any("optim: 9 per window, expected 10" in p
               for p in check_job(rows(n_opt=9), META, wins()))


def test_too_few_windows():
    r = rows()
    for x in r:
        if x["phase"] == "window":
            x["n"] = 2
    assert any("windows" in p for p in check_job(r, META, wins()))


def test_uart_deviation():
    assert any("uart" in p.lower() for p in check_job(rows(dt=0.2), META, wins()))


def test_cycles_disagree_with_marker_duration():
    # 300000 cycles at 150 MHz = 2000 us, matches; 310000 = 2066.7 us, 3.3 % off
    assert check_job(rows(fwd_cyc=300000.0), META, wins()) == []
    assert any("forward" in p and "cycles" in p
               for p in check_job(rows(fwd_cyc=310000.0), META, wins()))


def test_missing_or_zero_cycles_are_not_a_problem():
    r = rows()
    for x in r:
        x["cyc"] = ""
    assert check_job(r, META, wins()) == []
    assert check_job(rows(fwd_cyc=0.0), META, wins()) == []     # RP2040: no DWT


def test_loss_must_decrease():
    assert any("loss" in p for p in check_job(rows(), META, wins((1.2, 1.5, 1.8))))
    assert check_job(rows(), META, wins((1.2, 1.9))) == []      # < 3 windows: skipped
    assert check_job(rows(), META, {}) == []                    # no loss reported


def test_energy_balance():
    # phases: 80*124.5 + 80*154.1 + 10*30.9 = 22597 uJ vs window 8*e_win
    assert any("balance" in p for p in check_job(rows(e_win=2700.0), META, wins()))
```

Append to `tests/test_ctl.py`:

```python
def test_check_passes_on_done_job(env, capsys):
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    env.claim(jid, "rig-f", wiring=1)
    d = env.finish("rig-f", jid, ok=True)
    _write_energy_csv(d / "results" / "energy.csv")
    (d / "results" / "meta.toml").write_text(
        'steps_per_window = 10\nsys_clk_khz = 150000\nbatch = 1\n'
        '[markers]\nwindow = "D0"\nforward = "D1"\nbackward = "D2"\noptim = "D3"\n')
    (d / "results" / "uart.csv").write_text("repeat,line\n")
    assert ctl.main(["check", jid]) == 0
    assert "check PASSED" in capsys.readouterr().out


def test_check_reports_problems_and_unknown(env, capsys):
    assert ctl.main(["check", "nope"]) == 2
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    env.claim(jid, "rig-f", wiring=1)
    env.finish("rig-f", jid, ok=False, error="x")
    assert ctl.main(["check", jid]) == 1
    assert "failed" in capsys.readouterr().out
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `RIG_RUN_FAST=1 uv run pytest -q tests/test_check.py tests/test_ctl.py`
Expected: `ModuleNotFoundError: rig.check`; `rigctl check` unknown subcommand (SystemExit 2 from argparse in the ctl tests).

- [ ] **Step 3: Implement**

Create `rig/check.py`:

```python
"""rigctl check: generic plausibility verdict for a finished benchmark job
(spec §6.3). Stricter, firmware-specific bands live in selftest.py."""
from __future__ import annotations

import csv
import pathlib
import statistics

from .uart import WINDOW_MARKER, WinLine, expected_occurrences, parse_wins

MIN_WINDOWS = 3
UART_DT_MAX_PCT = 0.1
CYC_TOL_PCT = 0.5
BALANCE_TOL = 1.01


def read_uart_csv(path: pathlib.Path) -> dict[int, list[WinLine]]:
    """uart.csv (repeat, line) -> win lines per repeat, in file order."""
    by_rep: dict[int, list[str]] = {}
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            try:
                by_rep.setdefault(int(row["repeat"]), []).append(row["line"])
            except (KeyError, ValueError):
                continue
    return {rep: parse_wins(lines) for rep, lines in by_rep.items()}


def _num(v) -> float | None:
    return None if v == "" or v is None else float(v)


def check_job(rows: list[dict], meta: dict,
              wins_by_repeat: dict[int, list[WinLine]]) -> list[str]:
    problems: list[str] = []
    steps = int(meta["steps_per_window"])
    batch = int(meta.get("batch", 1))
    clk = float(meta["sys_clk_khz"])
    reps = sorted({r["repeat"] for r in rows if r["repeat"] != "agg"})
    if not reps:
        return ["no repeats in energy.csv"]
    phase_names = [n for n in meta["markers"] if n != WINDOW_MARKER]

    for rep in reps:
        rr = [r for r in rows if r["repeat"] == rep]
        win = next((r for r in rr if r["phase"] == WINDOW_MARKER), None)
        if win is None:
            problems.append(f"repeat {rep}: no window row")
            continue
        if int(win["n"]) < MIN_WINDOWS:
            problems.append(f"repeat {rep}: {win['n']} windows, need >= {MIN_WINDOWS}")
        dt = _num(win.get("uart_dt_pct"))
        if dt is not None and abs(dt) > UART_DT_MAX_PCT:
            problems.append(f"repeat {rep}: marker window deviates {dt:+.3f} % from UART "
                            f"(limit {UART_DT_MAX_PCT} %)")
        e_phases = 0.0
        for name in phase_names:
            row = next((r for r in rr if r["phase"] == name), None)
            if row is None or row["n"] == "" or int(row["n"]) == 0:
                problems.append(f"repeat {rep}: {name}: no occurrences")
                continue
            n, exp = int(row["n"]), expected_occurrences(name, steps, batch)
            if n != exp:
                problems.append(f"repeat {rep}: {name}: {n} per window, expected {exp}")
            t_us, cyc, e = _num(row["t_us"]), _num(row.get("cyc")), _num(row["e_uJ"])
            if cyc and t_us:                      # 0 = no cycle counter, not a measurement
                us_from_cyc = cyc * 1000.0 / clk
                if abs(us_from_cyc - t_us) > t_us * CYC_TOL_PCT / 100:
                    problems.append(f"repeat {rep}: {name}: cycles say {us_from_cyc:.1f} us, "
                                    f"marker says {t_us:.1f} us (limit {CYC_TOL_PCT} %)")
            if e is not None:
                e_phases += e * n
        e_win = _num(win["e_uJ"])
        if e_win and e_phases > e_win * BALANCE_TOL:
            problems.append(f"repeat {rep}: energy balance: phases sum to {e_phases:.1f} uJ, "
                            f"window is {e_win:.1f} uJ")
        losses = [w.loss for w in wins_by_repeat.get(rep, []) if w.loss is not None]
        if len(losses) >= MIN_WINDOWS and not losses[-1] < losses[0]:
            problems.append(f"repeat {rep}: loss did not decrease ({losses[0]:.4g} -> "
                            f"{losses[-1]:.4g} over {len(losses)} windows)")
    return problems
```

`rig/ctl.py`: add `cmd_check` and the parser entry:

```python
def cmd_check(args, cfg, spool) -> int:
    info = spool.find(args.job_id)
    if info is None:
        print(f"unknown job {args.job_id}", file=sys.stderr)
        return 2
    if info.state != "done":
        err = info.path / ERROR_FILE
        detail = err.read_text().strip().splitlines()[0] if err.exists() else ""
        print(f"check: job is {info.state}: {detail}")
        return 1
    res = info.path / "results"
    try:
        rows = read_energy_csv(res / "energy.csv")
        meta = tomllib.loads((res / "meta.toml").read_text())
        wins = read_uart_csv(res / "uart.csv") if (res / "uart.csv").exists() else {}
        problems = check_job(rows, meta, wins)
    except (OSError, ValueError, KeyError) as e:
        print(f"check: cannot read results of {args.job_id}: {e}", file=sys.stderr)
        return 1
    if problems:
        print(f"check FAILED for {args.job_id}:")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"check PASSED: {info.path}")
    return 0
```

Imports: `import tomllib`, `from .check import check_job, read_uart_csv`. In `build_parser` add:

```python
    p = sub.add_parser("check", help="plausibility verdict for a done benchmark job")
    p.add_argument("job_id"); p.set_defaults(fn=cmd_check)
```

- [ ] **Step 4: Run the full suite**

Run: `RIG_RUN_FAST=1 uv run pytest -q`
Expected: all pass. `test_check_passes_on_done_job` relies on `_write_energy_csv` in `tests/test_ctl.py` producing `n == 10` phases with `batch = 1` and no `cyc`; that is what Task 3's writer does for results without `cyc`.

- [ ] **Step 5: Commit**

```bash
git add rig/check.py rig/ctl.py tests/test_check.py tests/test_ctl.py
git commit -m "rigctl check: Plausibilitaetsurteil fuer fertige Benchmark-Jobs"
```

---

### Task 7: Fake end-to-end covers `rigctl check` at batch 1 and batch 8

**Files:**
- Modify: `tests/test_e2e_fake.py`

**Interfaces:**
- Consumes: everything above.

- [ ] **Step 1: Write the failing test**

In `test_full_chain_done` add after the `read_energy_csv` assertions:

```python
        r = rigctl(env, "check", jid)
        assert r.returncode == 0, r.stdout + r.stderr
```

and append a new test:

```python
def test_full_chain_batch_eight(world):
    tmp, spool, env, _ = world
    env = dict(env, RIG_FAKE_BATCH="8")
    d = start_rigd(env)
    try:
        wait_ready(spool)
        jid = rigctl(env, "submit", str(bundle(spool))).stdout.strip()
        assert wait_state(env, jid, "done")
        rows = read_energy_csv(spool / "done" / jid / "results" / "energy.csv")
        fwd = next(r for r in rows if r["repeat"] == "agg" and r["phase"] == "forward")
        opt = next(r for r in rows if r["repeat"] == "agg" and r["phase"] == "optim")
        assert fwd["n"] == 80 and opt["n"] == 10 and fwd["cyc"] == 300000.0
        r = rigctl(env, "check", jid)
        assert r.returncode == 0, r.stdout + r.stderr
    finally:
        stop_rigd(d)
```

The fake window at batch 8 is `10 × (8 × 4500 + 500) us = 365 ms` plus 50 ms idle, a 415 ms period, and the first window of a capture has no rising edge and is dropped by `find_windows`. The fixture's `seconds_per_repeat = 0.3` holds no complete window at all. Change the module-level `MANIFEST` to `seconds_per_repeat = 2.0`: 200000 samples hold three complete batch-8 windows (rising edges at samples 41500, 83000, 124500, the fourth is cut), which is exactly `MIN_WINDOWS`. The batch-1 tests get 19 windows per repeat, harmless.

- [ ] **Step 2: Run to verify it fails or passes**

Run: `RIG_RUN_FAST=1 uv run pytest -q tests/test_e2e_fake.py`
Expected: passes if Tasks 1-6 are complete; a failure here points at the task whose name appears in the `check` output.

- [ ] **Step 3: Run the full suite and commit**

Run: `RIG_RUN_FAST=1 uv run pytest -q`
Expected: all pass.

```bash
git add tests/test_e2e_fake.py
git commit -m "E2E ohne Hardware: rigctl check bei batch 1 und batch 8"
```

---

### Task 8: `rig_marker` library (protocol core, host backend, `cc` test)

**Files:**
- Create: `firmware/rig_marker/rig_marker.h`, `firmware/rig_marker/rig_hw.h`, `firmware/rig_marker/rig_marker.c`, `firmware/rig_marker/rig_hw_host.c`, `firmware/rig_marker/CMakeLists.txt`
- Test: `tests/test_rig_marker_host.py`

**Interfaces:**
- Produces: the public API of spec §3.1 (exact header below); internal seam `rig_hw.h`; CMake target `rig_marker` (STATIC) selecting `rig_hw_pico.c` when `PICO_SDK_PATH` is defined, else `rig_hw_host.c`.

- [ ] **Step 1: Write the failing test**

Create `tests/test_rig_marker_host.py`:

```python
"""Compiles the library with the host backend and checks the record format.
Needs a C compiler; skipped where none is on PATH."""
import pathlib
import shutil
import subprocess

import pytest

from rig.uart import parse_banner, parse_wins

LIB = pathlib.Path(__file__).resolve().parent.parent / "firmware" / "rig_marker"
PROGRAM = r'''
#include <math.h>
#include "rig_marker.h"
int main(void) {
    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "host_test"; cfg.config_id = "cfg_x";
    cfg.steps_per_window = 2; cfg.batch = 3;
    cfg.extra_spec = "forward_us=1,idle_ms=2";
    rig_init(&cfg);
    for (int w = 0; w < 2; w++) {
        rig_set_epoch(7, 40 + w);
        rig_window_begin();
        for (int s = 0; s < 2; s++) {
            for (int b = 0; b < 3; b++) {
                rig_phase_begin(RIG_FORWARD);  rig_phase_end(RIG_FORWARD);
                rig_phase_begin(RIG_BACKWARD); rig_phase_end(RIG_BACKWARD);
            }
            rig_phase_begin(RIG_OPTIM); rig_phase_end(RIG_OPTIM);
        }
        rig_window_end(w == 0 ? 1.5f : NAN);
    }
    return 0;
}
'''


@pytest.fixture(scope="module")
def output(tmp_path_factory):
    cc = shutil.which("cc") or shutil.which("gcc")
    if not cc:
        pytest.skip("no C compiler")
    d = tmp_path_factory.mktemp("rig_marker")
    (d / "main.c").write_text(PROGRAM)
    subprocess.run([cc, "-std=c11", "-Wall", "-Wextra", "-Werror", f"-I{LIB}",
                    str(d / "main.c"), str(LIB / "rig_marker.c"), str(LIB / "rig_hw_host.c"),
                    "-o", str(d / "t"), "-lm"], check=True)
    # bytes, not text=True: universal newlines would turn \r\n into \n
    return subprocess.run([str(d / "t")], capture_output=True, check=True).stdout.decode()


def test_boot_and_spec_lines(output):
    lines = output.splitlines()
    assert lines[0].startswith("boot,host_test,chip=host,sys_clk_khz=") and "dwt_cyccnt=no" in lines[0]
    assert lines[1] == ("spec,steps_per_window=2,batch=3,config=cfg_x,forward_us=1,idle_ms=2,"
                        "markers=D0:window|D1:forward|D2:backward|D3:optim")
    spec = parse_banner(lines)
    assert spec.batch == 3 and spec.config == "cfg_x" and spec.markers["optim"] == 3


def test_win_lines(output):
    wins = parse_wins(output.splitlines())
    assert [w.nr for w in wins] == [0, 1] and all(w.steps == 2 for w in wins)
    assert wins[0].extra["epoch"] == "7" and wins[0].extra["step"] == "40"
    assert wins[1].extra["step"] == "41"
    assert wins[0].loss == 1.5 and wins[1].extra["loss"] == "nan"
    for w in wins:
        assert w.cyc == 0 and w.cycles("fwd_cyc") == 0 and w.cycles("opt_cyc") == 0
        assert w.us >= 0


def test_lines_end_with_crlf(output):
    assert output.count("\r\n") == 4 and not output.startswith("\r\n")
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `RIG_RUN_FAST=1 uv run pytest -q tests/test_rig_marker_host.py`
Expected: `CalledProcessError` from `cc` (missing header).

- [ ] **Step 3: Write the header, the seam, the core and the host backend**

`firmware/rig_marker/rig_marker.h`:

```c
/* rig_marker -- talk to the ODT energy rig from firmware (INTERFACE-419.md).
 *
 * Four GPIO markers on the PPK2 logic port plus three UART records:
 *   boot,<name>,chip=<c>,sys_clk_khz=<n>,dwt_cyccnt=<yes|no>
 *   spec,steps_per_window=<N>,batch=<B>,config=<id>[,<extra_spec>],markers=D<w>:window|D<f>:forward|D<b>:backward|D<o>:optim
 *   win,<nr>,<steps>,<us>,<cyc>,fwd_cyc=<n>,bwd_cyc=<n>,opt_cyc=<n>,epoch=<e>,step=<s>,loss=<f>
 *
 * The library guarantees: UART only outside windows (D0 low before the win
 * line is written), LED off after boot, one wire per phase.
 * The caller guarantees: no peripheral switching inside a window, phases of
 * at least ~500 us, N identical steps per window, begin/end calls properly
 * paired and not nested. */
#ifndef RIG_MARKER_H
#define RIG_MARKER_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum { RIG_FORWARD = 0, RIG_BACKWARD = 1, RIG_OPTIM = 2 } rig_phase_t;

#if defined(PICO_RP2350)
#define RIG_DEFAULT_SYS_CLK_KHZ 150000u
#elif defined(PICO_RP2040)
#define RIG_DEFAULT_SYS_CLK_KHZ 125000u
#else
#define RIG_DEFAULT_SYS_CLK_KHZ 0u          /* host: no clock to set */
#endif

typedef struct {
    const char *name;        /* boot line: firmware name */
    const char *config_id;   /* spec line: "har_float32", "rig_selftest", ... */
    const char *extra_boot;  /* optional "key=value,..." appended to the boot line, or NULL */
    const char *extra_spec;  /* optional "key=value,..." inserted into the spec line, or NULL */
    uint32_t    sys_clk_khz; /* rig_init calls set_sys_clock_khz(sys_clk_khz, true) if != 0 */
    uint8_t     pin_window, pin_forward, pin_backward, pin_optim;  /* GPIOs */
    uint8_t     d_window, d_forward, d_backward, d_optim;          /* PPK2 logic channels */
    uint16_t    steps_per_window;
    uint16_t    batch;       /* forward/backward passes per optimizer step; 1 for the selftest */
} rig_config_t;

#define RIG_CONFIG_DEFAULTS { \
    .name = "rig", .config_id = "unknown", .extra_boot = 0, .extra_spec = 0, \
    .sys_clk_khz = RIG_DEFAULT_SYS_CLK_KHZ, \
    .pin_window = 2, .pin_forward = 3, .pin_backward = 4, .pin_optim = 5, \
    .d_window = 0, .d_forward = 1, .d_backward = 2, .d_optim = 3, \
    .steps_per_window = 1, .batch = 1 }

void rig_init(const rig_config_t *cfg);
void rig_window_begin(void);
void rig_window_end(float loss);        /* NAN when the firmware has no loss */
void rig_phase_begin(rig_phase_t p);
void rig_phase_end(rig_phase_t p);
void rig_set_epoch(uint32_t epoch, uint32_t step);
const char *rig_chip_name(void);        /* "rp2350" | "rp2040" | "host" */

#ifdef __cplusplus
}
#endif
#endif /* RIG_MARKER_H */
```

`firmware/rig_marker/rig_hw.h` (internal):

```c
/* Hardware seam of rig_marker: one implementation per platform. */
#ifndef RIG_HW_H
#define RIG_HW_H
#include <stddef.h>
#include <stdint.h>
#include "rig_marker.h"

void     rig_hw_init(const rig_config_t *cfg);     /* clock, GPIOs low, UART, LED off, DWT */
void     rig_hw_gpio(uint8_t pin, int level);
uint64_t rig_hw_now_us(void);
uint32_t rig_hw_cycles(void);                      /* 0 when no cycle counter */
int      rig_hw_dwt_available(void);
uint32_t rig_hw_sys_clk_khz(void);                 /* the clock actually running */
const char *rig_hw_chip_name(void);
void     rig_hw_uart_write(const char *buf, size_t n);
#endif
```

`firmware/rig_marker/rig_marker.c`:

```c
#include "rig_marker.h"

#include <stdio.h>
#include <string.h>

#include "rig_hw.h"

static rig_config_t g_cfg;
static uint8_t  g_pin[3];
static uint32_t g_window_nr;
static uint64_t g_t0_us;
static uint32_t g_c0, g_phase_c0[3], g_phase_cyc[3];
static uint32_t g_epoch, g_step;

/* snprintf reports the length that WOULD have been needed; clamp before the
 * write or the UART streams memory garbage into the measurement log. */
static void emit(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void emit(const char *fmt, ...) {
    static char buf[192];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    if (n < 0) return;
    if (n > (int)sizeof buf - 1) n = (int)sizeof buf - 1;
    rig_hw_uart_write(buf, (size_t)n);
}

const char *rig_chip_name(void) { return rig_hw_chip_name(); }

void rig_init(const rig_config_t *cfg) {
    g_cfg = *cfg;
    g_pin[RIG_FORWARD] = cfg->pin_forward;
    g_pin[RIG_BACKWARD] = cfg->pin_backward;
    g_pin[RIG_OPTIM] = cfg->pin_optim;
    g_window_nr = 0;
    g_epoch = g_step = 0;
    rig_hw_init(cfg);
    emit("boot,%s,chip=%s,sys_clk_khz=%lu,dwt_cyccnt=%s%s%s\r\n",
         cfg->name, rig_hw_chip_name(), (unsigned long)rig_hw_sys_clk_khz(),
         rig_hw_dwt_available() ? "yes" : "no",
         cfg->extra_boot ? "," : "", cfg->extra_boot ? cfg->extra_boot : "");
    emit("spec,steps_per_window=%u,batch=%u,config=%s,%s%smarkers=D%u:window|D%u:forward|D%u:backward|D%u:optim\r\n",
         (unsigned)cfg->steps_per_window, (unsigned)cfg->batch, cfg->config_id,
         cfg->extra_spec ? cfg->extra_spec : "", cfg->extra_spec ? "," : "",
         (unsigned)cfg->d_window, (unsigned)cfg->d_forward,
         (unsigned)cfg->d_backward, (unsigned)cfg->d_optim);
}

void rig_set_epoch(uint32_t epoch, uint32_t step) { g_epoch = epoch; g_step = step; }

void rig_window_begin(void) {
    memset(g_phase_cyc, 0, sizeof g_phase_cyc);
    g_t0_us = rig_hw_now_us();
    g_c0 = rig_hw_cycles();
    rig_hw_gpio(g_cfg.pin_window, 1);
}

void rig_phase_begin(rig_phase_t p) {
    rig_hw_gpio(g_pin[p], 1);
    g_phase_c0[p] = rig_hw_cycles();
}

void rig_phase_end(rig_phase_t p) {
    rig_hw_gpio(g_pin[p], 0);
    g_phase_cyc[p] += rig_hw_cycles() - g_phase_c0[p];
}

void rig_window_end(float loss) {
    rig_hw_gpio(g_cfg.pin_window, 0);            /* D0 low FIRST, then talk */
    uint32_t cyc = rig_hw_cycles() - g_c0;
    uint64_t us = rig_hw_now_us() - g_t0_us;
    emit("win,%lu,%u,%llu,%lu,fwd_cyc=%lu,bwd_cyc=%lu,opt_cyc=%lu,epoch=%lu,step=%lu,loss=%.6g\r\n",
         (unsigned long)g_window_nr++, (unsigned)g_cfg.steps_per_window,
         (unsigned long long)us, (unsigned long)cyc,
         (unsigned long)g_phase_cyc[RIG_FORWARD], (unsigned long)g_phase_cyc[RIG_BACKWARD],
         (unsigned long)g_phase_cyc[RIG_OPTIM], (unsigned long)g_epoch, (unsigned long)g_step,
         (double)loss);
}
```

Add `#include <stdarg.h>` at the top. When the cycle counter is absent `rig_hw_cycles()` returns 0 everywhere, so all cycle fields are 0 (spec §3.2).

`firmware/rig_marker/rig_hw_host.c`:

```c
/* Host backend: markers are no-ops, records go to stdout. Exists so
 * base-project examples run under HOST-Debug; the rig never sees it. */
#include <stdio.h>
#include <time.h>

#include "rig_hw.h"

void rig_hw_init(const rig_config_t *cfg) { (void)cfg; }
void rig_hw_gpio(uint8_t pin, int level) { (void)pin; (void)level; }

uint64_t rig_hw_now_us(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000u + (uint64_t)ts.tv_nsec / 1000u;
}

uint32_t rig_hw_cycles(void) { return 0; }
int rig_hw_dwt_available(void) { return 0; }
uint32_t rig_hw_sys_clk_khz(void) { return 0; }
const char *rig_hw_chip_name(void) { return "host"; }

void rig_hw_uart_write(const char *buf, size_t n) {
    fwrite(buf, 1, n, stdout);
    fflush(stdout);
}
```

`firmware/rig_marker/CMakeLists.txt`:

```cmake
# rig_marker: firmware side of the ODT energy rig protocol (INTERFACE-419.md).
# Pico backend when built inside a pico-sdk project, host backend otherwise.
add_library(rig_marker STATIC rig_marker.c)
target_include_directories(rig_marker PUBLIC ${CMAKE_CURRENT_LIST_DIR})
target_compile_features(rig_marker PUBLIC c_std_11)
if(TARGET pico_stdlib)
    target_sources(rig_marker PRIVATE rig_hw_pico.c)
    target_link_libraries(rig_marker PUBLIC pico_stdlib hardware_gpio hardware_uart hardware_clocks)
else()
    target_sources(rig_marker PRIVATE rig_hw_host.c)
endif()
```

- [ ] **Step 4: Run the test**

Run: `RIG_RUN_FAST=1 uv run pytest -q tests/test_rig_marker_host.py`
Expected: 3 passed. If `-Werror` complains about `%llu` with `uint64_t`, keep the cast to `unsigned long long` (already there).

- [ ] **Step 5: Commit**

```bash
git add firmware/rig_marker tests/test_rig_marker_host.py
git commit -m "rig_marker: Protokollkern und Host-Backend, Datensatzformat per cc getestet"
```

---

### Task 9: Pico backend and the selftest firmware on the library

**Files:**
- Create: `firmware/rig_marker/rig_hw_pico.c`
- Modify: `firmware/rig_selftest.c` (rewrite), `firmware/CMakeLists.txt`

**Interfaces:**
- Consumes: `rig_hw.h`, the public API.
- Produces: `firmware/build2/rig_selftest.elf` whose `boot`/`spec`/`win` lines contain every field the old firmware sent (parser-compatible; field order changes are allowed).

- [ ] **Step 1: Write the Pico backend**

`firmware/rig_marker/rig_hw_pico.c`:

```c
#include "rig_hw.h"

#include "hardware/clocks.h"
#include "hardware/gpio.h"
#include "hardware/uart.h"
#include "pico/stdlib.h"

#define UART_ID     uart0
#define UART_TX_PIN 0
#define UART_RX_PIN 1
#define UART_BAUD   115200

/* Absolute addresses: DWT layouts differ between ARMv6-M and ARMv8-M, the
 * addresses do not (INTERFACE-419.md §4). */
#define DEMCR       (*(volatile uint32_t *)0xE000EDFCu)
#define DWT_CTRL    (*(volatile uint32_t *)0xE0001000u)
#define DWT_CYCCNT  (*(volatile uint32_t *)0xE0001004u)
#define DEMCR_TRCENA       (1u << 24)
#define DWT_CTRL_NOCYCCNT  (1u << 25)
#define DWT_CTRL_CYCCNTENA (1u << 0)

static int g_dwt;

static void dwt_probe(void) {
    DEMCR |= DEMCR_TRCENA;
    DWT_CTRL |= DWT_CTRL_CYCCNTENA;
    DWT_CYCCNT = 0;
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

    const uint8_t pins[] = { cfg->pin_window, cfg->pin_forward, cfg->pin_backward, cfg->pin_optim };
    for (unsigned i = 0; i < sizeof pins; i++) {
        gpio_init(pins[i]);
        gpio_set_dir(pins[i], GPIO_OUT);
        gpio_put(pins[i], 0);
    }
#ifdef PICO_DEFAULT_LED_PIN
    /* One 200 ms sign of life, then off for good: the LED draws 2.63 mA and
     * would shift the energy per window by 10 % (README, 2026-09-01). */
    gpio_init(PICO_DEFAULT_LED_PIN);
    gpio_set_dir(PICO_DEFAULT_LED_PIN, GPIO_OUT);
    gpio_put(PICO_DEFAULT_LED_PIN, 1);
    sleep_ms(200);
    gpio_put(PICO_DEFAULT_LED_PIN, 0);
#endif
    dwt_probe();
}

void rig_hw_gpio(uint8_t pin, int level) { gpio_put(pin, level != 0); }
uint64_t rig_hw_now_us(void) { return time_us_64(); }
uint32_t rig_hw_cycles(void) { return g_dwt ? DWT_CYCCNT : 0u; }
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

- [ ] **Step 2: Rewrite the selftest on the library**

`firmware/rig_selftest.c`: keep the header comment (lines 1-22), the reference constants and the work functions; delete the marker, UART, DWT and `uart_emit` code (they moved into the library). The new bottom half:

```c
#include "pico/stdlib.h"
#include "rig_marker.h"

#define STEPS_PER_WINDOW  10
#define FORWARD_US      2000
#define BACKWARD_US     2500
#define OPTIM_US         500
#define IDLE_MS           50

/* --- Last (unchanged: work_fp / work_int, RIG_WORK_INT, WORK_FN, WORK_NAME) --- */

static void phase(rig_phase_t p, uint32_t us, void (*work)(void)) {
    absolute_time_t end = delayed_by_us(get_absolute_time(), us);
    rig_phase_begin(p);
    do { work(); } while (!time_reached(end));
    rig_phase_end(p);
}

int main(void) {
    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "rig_selftest";
    cfg.config_id = "rig_selftest";
    cfg.extra_boot = "work=" WORK_NAME;
    /* The phase durations are the reference truth the host checks against
     * (README "Phasen-Split"); they stay in the spec line. */
    cfg.extra_spec = "forward_us=2000,backward_us=2500,optim_us=500,idle_ms=50";
    cfg.steps_per_window = STEPS_PER_WINDOW;
    cfg.batch = 1;
    rig_init(&cfg);

    uint32_t window = 0;
    while (true) {
        rig_set_epoch(0, window++);
        rig_window_begin();
        for (int s = 0; s < STEPS_PER_WINDOW; s++) {
            phase(RIG_FORWARD,  FORWARD_US,  WORK_FN);
            phase(RIG_BACKWARD, BACKWARD_US, WORK_FN);
            phase(RIG_OPTIM,    OPTIM_US,    WORK_FN);
        }
        rig_window_end(0.0f / 0.0f);         /* NAN: the selftest has no loss */
        sleep_ms(IDLE_MS);
    }
}
```

`extra_spec` must literally match the numbers in the `#define`s; keep them in one place by building the string with the preprocessor:

```c
#define STR_(x) #x
#define STR(x) STR_(x)
    cfg.extra_spec = "forward_us=" STR(FORWARD_US) ",backward_us=" STR(BACKWARD_US)
                     ",optim_us=" STR(OPTIM_US) ",idle_ms=" STR(IDLE_MS);
```

Use `NAN` from `<math.h>` instead of `0.0f / 0.0f`.

`firmware/CMakeLists.txt`: add `add_subdirectory(rig_marker)` after `pico_sdk_init()` and replace the link line with:

```cmake
target_link_libraries(rig_selftest pico_stdlib rig_marker)
```

- [ ] **Step 3: Build for the Pico 2 and check the spec line text**

Run:
```bash
cmake -S firmware -B firmware/build2 -G Ninja -DPICO_BOARD=pico2 -DPICO_SDK_PATH=/home/leo/work/pico-sdk
cmake --build firmware/build2
strings firmware/build2/rig_selftest.elf | grep -E "^(boot|spec|win),"
```
Expected: a clean build and three format strings; the spec one contains `batch=%u,config=%s` and `markers=D%u:window`. Also build the RP2040 variant to keep `install.sh` supplied: `cmake -S firmware -B firmware/build -G Ninja -DPICO_BOARD=pico -DPICO_SDK_PATH=/home/leo/work/pico-sdk && cmake --build firmware/build`.

- [ ] **Step 4: Run the host suite (unchanged) and commit**

Run: `RIG_RUN_FAST=1 uv run pytest -q`
Expected: all pass.

```bash
git add firmware/rig_marker/rig_hw_pico.c firmware/rig_selftest.c firmware/CMakeLists.txt
git commit -m "Selbsttest-Firmware auf rig_marker umgestellt, Pico-Backend"
```

- [ ] **Step 5: Hardware validation (needs Leo, not the executor)**

`sudo bash deploy/install.sh` (copies the new elfs, restarts rigd), then `rigctl selftest rig-a` must print PASSED and `rigctl check <job-id>` on that job must print `check PASSED`. Record the job id in the Task 10 commit message. The phase `cyc` values in `energy.csv` should be `~300000, 375000, 75000` (2000/2500/500 us at 150 MHz) within 0.5 %.

---

### Task 10: Documentation and release tag

**Files:**
- Modify: `INTERFACE-419.md` §3, `README.md` (new section "rig_marker" after "Firmware bauen"), `docs/DESIGN.md` §4 results block and §9 item 6

- [ ] **Step 1: INTERFACE-419.md §3**

Replace the record block and the paragraph after it with:

```
    boot,<name>,chip=<rp2040|rp2350>,sys_clk_khz=<n>,dwt_cyccnt=<yes|no>[,<extra>]
    spec,steps_per_window=<N>,batch=<B>,config=<id>[,<extra>],markers=D<w>:window|D<f>:forward|D<b>:backward|D<o>:optim
    win,<nr>,<steps>,<us>,<cyc>,fwd_cyc=<n>,bwd_cyc=<n>,opt_cyc=<n>,epoch=<e>,step=<s>,loss=<f>

`win` wird je Messfenster genau einmal gesendet, in der Idle-Phase danach.
Die vier Positionsfelder sind seit 2026-09-01 unveraendert; alles danach sind
`key=value`-Felder, die der Host nach Namen liest. `<cyc>` sind die Zyklen des
ganzen Fensters, `fwd_cyc`/`bwd_cyc`/`opt_cyc` die Summen je Phase ueber das
Fenster (Forward und Backward kommen `steps*batch` mal vor, Optimizer `steps`
mal), `loss` ist der mittlere Verlust des Fensters (`nan`, wenn es keinen
gibt). `batch` ist Teil des Vertrags: der Host prueft die Vorkommen je Phase
dagegen (`rigctl check`). `config` muss dem `config_id` des Manifests
entsprechen, sonst bricht rig-run ab.

`firmware/rig_marker/` implementiert das alles; eine Firmware ruft
`rig_init`, `rig_window_begin/end`, `rig_phase_begin/end`.
```

- [ ] **Step 2: README section**

After "## Firmware bauen" add:

```markdown
## rig_marker: Marker und UART aus der Firmware

`firmware/rig_marker/` ist die Bibliothek, mit der eine Benchmark-Firmware
an das Rig andockt (Spec `docs/superpowers/specs/2026-09-06-benchmark-firmware-design.md`).
Sie setzt die Marker-GPIOs, sendet `boot`/`spec`/`win` und zaehlt DWT-Zyklen
je Phase. Die Selbsttest-Firmware benutzt sie selbst, `rigctl selftest`
validiert damit die Bibliothek bei jedem Lauf. Host-Backend (`cc`, stdout)
fuer Tests ohne Hardware: `tests/test_rig_marker_host.py`.

    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "har_benchmark"; cfg.config_id = "har_float32";
    cfg.steps_per_window = 10; cfg.batch = 8;
    rig_init(&cfg);
    rig_window_begin();
      rig_phase_begin(RIG_FORWARD); ... rig_phase_end(RIG_FORWARD);
      ...
    rig_window_end(mean_loss);

Ergebnisse: `energy.csv` (schema 2) traegt je Phase `cyc`, die DWT-Zyklen je
Vorkommen. `rigctl check <job-id>` prueft einen fertigen Job auf
Plausibilitaet (Vorkommen je Phase, UART-Quervergleich, Zyklen gegen
Markerdauer, sinkender loss, Energiebilanz).
```

- [ ] **Step 3: DESIGN.md**

In §4 change `energy.csv       # per repeat × phase + aggregate; versioned header (schema=1);` / `# column layout provisional until #419 pins it` to `# per repeat × phase + aggregate; schema=2 (+cyc, 2026-09-06)`. In §9 item 6 replace with: `6. Final energy.csv column layout — **pinned 2026-09-06** as schema 2 (spec docs/superpowers/specs/2026-09-06-benchmark-firmware-design.md §6.2).`

- [ ] **Step 4: Commit and tag**

```bash
git add INTERFACE-419.md README.md docs/DESIGN.md
git commit -m "Doku: rig_marker, win-Felder, energy.csv schema 2; Spec §9.6 geschlossen

Closes #10"
git tag -a v0.2.0 -m "rig_marker library, energy.csv schema 2, rigctl check"
git push origin master --tags
```

The tag is what the base project pins in its `FetchContent` (spec §5.1). Issue #17 stays open until the base project consumes the library.

---

## Self-review

**Spec coverage.** §3.1 API → Task 8 (header incl. `extra_boot`/`extra_spec`, a spec addition needed to keep the selftest's fields; flagged in the header comment). §3.2 behaviour → Tasks 8, 9. §3.3 rules → header comment. §6.1 parser and run checks → Tasks 1, 4. §6.2 schema 2 → Task 3. §6.3 `rigctl check` → Task 6. §6.4 fake → Tasks 4, 5, 7. §7 tiers unit/fake E2E/hardware → Tasks 1-7, 7, 9 step 5. §4 and §5 are the other repos' plans.

**Adversarial review (Codex, 2026-09-06).** Three findings folded in: `WinLine.loss` is `None` for NaN (selftest sends `loss=nan`); cycles are only derived when the boot line says `dwt_cyccnt=yes` and `check_job` treats 0 as unknown (RP2040); the host test captures bytes so CRLF survives.

**Placeholders.** None; every step has code. Task 4 step 1 carries one conditional ("if the fixture's config_id differs") that the executor resolves by reading the fixture.

**Type consistency.** `WinLine.extra: dict[str, str]` in Task 1 is what `check.py` and the fake tests use; `phase_cycles(wins, steps, batch, markers)` keyword names match between Tasks 1, 4, 5; `RepeatResult.cyc` (Task 2) feeds `_rows_for` (Task 3) and `meta`-free `check_job` reads the CSV `cyc` column (Task 6); `expected_occurrences(name, steps, batch)` is used identically in Tasks 1 and 6; `read_uart_csv` returns `dict[int, list[WinLine]]`, the type `check_job` takes.
