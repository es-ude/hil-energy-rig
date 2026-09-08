"""rigctl plot: one repeat's raw trace as a self-contained HTML page (#22)."""
import base64
import json
import pathlib

import numpy as np
import pytest

from rig import plot as P
from rig import results as R
from rig.synth import build_period

MARKERS = {"window": 0, "forward": 1, "backward": 2, "optim": 3}


@pytest.fixture
def trace(tmp_path):
    cur, bits = build_period(steps=2, batch=1)
    path = tmp_path / "trace_0.npz"
    R.write_trace(path, cur, bits)
    return path, cur, bits


def test_phase_bands_come_from_the_marker_bits(trace):
    path, cur, bits = trace
    bands = P.phase_bands(bits, MARKERS, dt_s=1e-5)
    assert set(bands) == set(MARKERS)
    assert len(bands["window"]) == 1 and len(bands["forward"]) == 2 and len(bands["optim"]) == 2
    (s, e), = bands["window"]
    assert 0 <= s < e <= len(cur) * 1e-5


def test_html_embeds_the_full_trace_and_the_bands(trace):
    path, cur, bits = trace
    html = P.build_html(path, MARKERS, title="job-x repeat 0")
    assert html.startswith("<!DOCTYPE html>") and "cdn.plot.ly" in html and "job-x repeat 0" in html
    payload = json.loads(html.split("<!--DATA-->")[1].split("<!--/DATA-->")[0])
    raw = np.frombuffer(base64.b64decode(payload["current_b64"]), dtype=np.float32)
    assert len(raw) == len(cur) and raw[10] == np.float32(cur[10])
    assert payload["dt_s"] == 1e-5 and payload["samples"] == len(cur)
    assert [b["name"] for b in payload["bands"]] == ["window", "forward", "backward", "optim"]
    assert all(len(b["color"]) == 7 for b in payload["bands"])
