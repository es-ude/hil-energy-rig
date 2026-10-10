"""Report for a bench_crc32 job: time and energy per CRC call, baseline removed.

    uv run python examples/bench_crc32_report.py <results>/channels.csv [more.csv ...]

Reads only channels.csv (INTERFACE.md §5). Per implementation it prints the
median pulse duration and energy, the energy above the idle baseline (signal 2:
the board sleeping for the same length of time), and the ratio between the two
implementations. Several files (e.g. one job per board) are reported side by side.
"""

import csv
import sys

VOLTAGE_V = 3.3                 # the rig supplies 3.3 V (INTERFACE.md §5)
SIGNALS = {"bitwise": "signal 0", "table": "signal 1", "idle": "signal 2"}


def load(path: str) -> dict[str, dict[str, str]]:
    with open(path, newline="") as f:
        rows = {r["signal"]: r for r in csv.DictReader(f)}
    missing = [s for s in SIGNALS.values() if s not in rows]
    if missing:
        sys.exit(f"{path}: no row for {', '.join(missing)} -- not a bench_crc32 job?")
    return rows


def report(path: str) -> None:
    rows = load(path)
    idle = rows[SIGNALS["idle"]]
    i_idle_uA = float(idle["i_high_uA"])
    print(f"{path}")
    print(f"  idle baseline: {i_idle_uA:.0f} uA over {int(idle['n_high'])} windows")
    extra = {}
    for name in ("bitwise", "table"):
        r = rows[SIGNALS[name]]
        t_us, e_uJ = float(r["t_high_us"]), float(r["e_high_uJ"])
        # energy the board would have used anyway in the same time
        e_base_uJ = VOLTAGE_V * i_idle_uA * t_us * 1e-6
        extra[name] = e_uJ - e_base_uJ
        approx = " (approx. median)" if r.get("e_high_median_approx") == "yes" else ""
        print(f"  {name:8s} n={int(r['n_high']):4d}  t={t_us:9.1f} us  E={e_uJ:8.2f} uJ{approx}"
              f"  above idle={extra[name]:8.2f} uJ  I={float(r['i_high_uA']):.0f} uA")
    if extra["table"] > 0:
        t_ratio = float(rows[SIGNALS["bitwise"]]["t_high_us"]) / float(rows[SIGNALS["table"]]["t_high_us"])
        print(f"  bitwise / table: {t_ratio:.2f}x time, {extra['bitwise'] / extra['table']:.2f}x energy above idle")


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
        return 2
    for path in argv:
        report(path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
