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
