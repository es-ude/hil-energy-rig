"""Submitter-authored manifest.toml and bundle validation (spec §3)."""
from __future__ import annotations

import dataclasses
import pathlib
import re
import tomllib

from .elf import ElfError, require_arch
from .registry import Registry
from .targets import TARGETS

MANIFEST_NAME = "manifest.toml"
ELF_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")     # plain filename: it is interpolated into openocd's Tcl
RESERVED_NAMES = ("results", "job.toml", "error.txt", "cancel.request", "rigd-stdout.log")
MAX_DURATION_S = 4 * 3600       # upper bound of one span, counted from the measurement start
MAX_TIMEOUT_S = 3600            # rig-run start -> measurement start (power, flash, boot, wait)
MIN_DURATION_S = 1e-5           # one sample period at 100 kS/s: the span is floor(max_duration_s * 1e5) samples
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
        raise ManifestError(f"[measurement] max_duration_s must be a number in "
                            f"[{MIN_DURATION_S:g}, {MAX_DURATION_S}]")
    if max_d < MIN_DURATION_S:
        raise ManifestError(f"[measurement] max_duration_s must be at least one sample period "
                            f"({MIN_DURATION_S:g} s at 100 kS/s): {max_d:g}")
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
    try:
        require_arch(p, TARGETS[m.dut])
    except ElfError as e:
        raise ManifestError(str(e)) from None
    if m.rig_id is not None:
        entry = registry.get(m.rig_id) if m.rig_id in registry.rigs else None
        if entry is None:
            raise ManifestError(f"rig_id {m.rig_id!r} not in registry")
        if entry.dut != m.dut:
            raise ManifestError(
                f"rig {m.rig_id} is a {entry.dut}, manifest asks for {m.dut}")
    return m
