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
