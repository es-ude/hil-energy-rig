"""rigctl plot: one repeat's raw PPK2 trace (current per sample at 100 kHz plus
the marker bits) as a self-contained, zoomable HTML page (#22). The page
embeds the full-resolution samples as base64 float32 and draws the phases as
bands from the marker channels; Plotly comes from its CDN, so the file itself
stays small enough to scp around."""
from __future__ import annotations

import base64
import html
import json
import pathlib

import numpy as np

from . import analysis

PLOTLY_JS = "https://cdn.plot.ly/plotly-2.35.2.min.js"
# Validated categorical palette (dataviz skill, references/palette.md), fixed
# order: window, forward, backward, optim. Light / dark surface variants.
BAND_COLORS = {
    "window": ("#2a78d6", "#3987e5"),
    "forward": ("#eb6834", "#d95926"),
    "backward": ("#1baf7a", "#199e70"),
    "optim": ("#eda100", "#c98500"),
}
BAND_ORDER = ("window", "forward", "backward", "optim")


def _high_runs(chan: np.ndarray) -> list[tuple[int, int]]:
    """Every high run as (start, end), including ones cut by the slice edges:
    a repeat is a slice of a running DUT, so its first and last window are
    usually clipped, and the plot must still show them (analysis drops them)."""
    padded = np.concatenate([[0], chan.astype(np.int8), [0]])
    d = np.diff(padded)
    rise, fall = np.flatnonzero(d > 0), np.flatnonzero(d < 0)
    return [(int(r), int(f)) for r, f in zip(rise, fall)]


def phase_bands(bits: np.ndarray, markers: dict[str, int], dt_s: float) -> dict[str, list[tuple[float, float]]]:
    """(start_s, end_s) of every high run per marker name."""
    return {name: [(s * dt_s, e * dt_s) for s, e in _high_runs(analysis.channel(bits, ch))]
            for name, ch in markers.items()}


def build_html(trace: pathlib.Path, markers: dict[str, int], title: str) -> str:
    z = np.load(trace)
    cur = z["current_uA"].astype(np.float32)
    bits = z["bits"]
    dt_s = float(z["dt_s"])
    bands = phase_bands(bits, markers, dt_s)
    order = [n for n in BAND_ORDER if n in bands] + [n for n in bands if n not in BAND_ORDER]
    payload = {
        "title": title,
        "dt_s": dt_s,
        "samples": int(len(cur)),
        "current_b64": base64.b64encode(cur.tobytes()).decode("ascii"),
        "bands": [{"name": n, "color": BAND_COLORS.get(n, ("#7a7a75", "#9a9a94"))[0],
                   "color_dark": BAND_COLORS.get(n, ("#7a7a75", "#9a9a94"))[1],
                   "intervals": [[round(s, 6), round(e, 6)] for s, e in bands[n]]}
                  for n in order],
        "energy_mJ": round(analysis.energy_mJ(cur, dt_s=dt_s), 3),
        "mean_uA": round(float(cur.mean()), 1),
    }
    return _PAGE.replace("{TITLE}", html.escape(title)).replace("{PLOTLY}", PLOTLY_JS) \
                .replace("<!--DATA-->{}<!--/DATA-->", "<!--DATA-->" + json.dumps(payload) + "<!--/DATA-->")


_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{TITLE}</title>
<script src="{PLOTLY}"></script>
<style>
  :root { color-scheme: light dark; --bg: #fbfbf9; --ink: #1f1f1e; --muted: #5f5f5a; --line: #1f1f1e; }
  @media (prefers-color-scheme: dark) { :root { --bg: #1a1a19; --ink: #ffffff; --muted: #c3c2b7; --line: #e8e8e2; } }
  body { margin: 0; background: var(--bg); color: var(--ink); font: 14px system-ui, sans-serif; }
  header { padding: 12px 16px 0; display: flex; gap: 24px; align-items: baseline; flex-wrap: wrap; }
  h1 { font-size: 16px; margin: 0; font-weight: 600; }
  .stat { color: var(--muted); }
  .stat b { color: var(--ink); font-weight: 600; }
  #plot { width: 100vw; height: calc(100vh - 48px); }
</style>
</head>
<body>
<header><h1>{TITLE}</h1><span class="stat" id="stats"></span>
<span class="stat">drag to zoom, double-click to reset, shift-drag to pan</span></header>
<div id="plot"></div>
<script id="data" type="application/json"><!--DATA-->{}<!--/DATA--></script>
<script>
(function () {
  const d = JSON.parse(document.getElementById("data").textContent
                         .replace("<!--DATA-->", "").replace("<!--/DATA-->", ""));
  const dark = matchMedia("(prefers-color-scheme: dark)").matches;
  const css = getComputedStyle(document.documentElement);
  const raw = Uint8Array.from(atob(d.current_b64), c => c.charCodeAt(0));
  const cur = new Float32Array(raw.buffer);
  const t = new Float64Array(cur.length);
  for (let i = 0; i < t.length; i++) t[i] = i * d.dt_s;
  document.getElementById("stats").innerHTML =
    `<b>${d.samples.toLocaleString()}</b> samples at ${(1 / d.dt_s / 1000).toFixed(0)} kHz, ` +
    `<b>${(d.samples * d.dt_s).toFixed(2)} s</b>, mean <b>${d.mean_uA.toLocaleString()} uA</b>, ` +
    `<b>${d.energy_mJ} mJ</b>`;
  const shapes = [];
  const traces = [{
    type: "scattergl", mode: "lines", name: "current",
    x: t, y: cur, line: { width: 1, color: css.getPropertyValue("--line").trim() },
    hovertemplate: "t = %{x:.5f} s<br>I = %{y:.1f} uA<extra></extra>",
  }];
  for (const b of d.bands) {
    const color = dark ? b.color_dark : b.color;
    for (const [s, e] of b.intervals)
      shapes.push({ type: "rect", xref: "x", yref: "paper", x0: s, x1: e, y0: 0, y1: 1,
                    fillcolor: color, opacity: 0.18, line: { width: 0 }, layer: "below" });
    traces.push({ type: "scatter", mode: "markers", name: `${b.name} (${b.intervals.length})`,
                  x: [null], y: [null], marker: { color, size: 12, symbol: "square" },
                  hoverinfo: "skip" });
  }
  const ink = css.getPropertyValue("--ink").trim(), muted = css.getPropertyValue("--muted").trim();
  Plotly.newPlot("plot", traces, {
    paper_bgcolor: "rgba(0,0,0,0)", plot_bgcolor: "rgba(0,0,0,0)",
    font: { color: ink }, margin: { l: 64, r: 16, t: 8, b: 48 },
    xaxis: { title: "time (s)", gridcolor: "rgba(128,128,128,0.2)", zeroline: false },
    yaxis: { title: "current (uA)", gridcolor: "rgba(128,128,128,0.2)", zeroline: false },
    legend: { orientation: "h", y: 1.02, x: 0, font: { color: muted } },
    hovermode: "x", dragmode: "zoom", shapes,
  }, { responsive: true, scrollZoom: true, displaylogo: false });
})();
</script>
</body>
</html>
"""
