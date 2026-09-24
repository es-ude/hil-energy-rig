"""Submitter-authored manifest.toml and bundle validation (spec §4)."""
from __future__ import annotations

import dataclasses
import pathlib
import re
import tomllib

from .registry import Registry

MANIFEST_NAME = "manifest.toml"
ELF_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")     # plain filename: it is interpolated into openocd's Tcl
RESERVED_NAMES = ("results", "job.toml", "error.txt", "cancel.request", "rigd-stdout.log")
MAX_REPEATS = 1000
MAX_TIMEOUT_S = 4 * 3600
MAX_SECONDS_PER_REPEAT = 60.0
# The analysis profiles (rig/profiles). Spelled out here so the manifest stays
# free of numpy; tests/test_profiles.py keeps it equal to PROFILES.
PROFILE_NAMES = ("train_steps", "none")
DEFAULT_PROFILE = "train_steps"


class ManifestError(ValueError):
    pass


@dataclasses.dataclass(frozen=True)
class Manifest:
    elf: str
    git_sha: str
    config_id: str
    dut: str
    rig_id: str | None
    repeats: int
    timeout_s: int
    seconds_per_repeat: float = 3.0
    n_steps: int | None = None          # train_steps: steps per window
    profile: str = DEFAULT_PROFILE


def _need(table: dict, section: str, key: str):
    if key not in table:
        raise ManifestError(f"[{section}] missing {key}")
    return table[key]


def _positive_int(table: dict, section: str, key: str) -> int:
    v = _need(table, section, key)
    if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
        raise ManifestError(f"[{section}] {key} must be a positive integer")
    return v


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
    spr = ms.get("seconds_per_repeat", 3.0)
    if not isinstance(spr, (int, float)) or not 0 < spr <= MAX_SECONDS_PER_REPEAT:
        raise ManifestError(f"[measurement] seconds_per_repeat must be in (0, {MAX_SECONDS_PER_REPEAT}]")
    elf = str(_need(fw, "firmware", "elf"))
    if not ELF_NAME_RE.match(elf):
        raise ManifestError(f"[firmware] elf must be a plain filename (letters, digits, . _ -): {elf!r}")
    repeats = _positive_int(ms, "measurement", "repeats")
    timeout_s = _positive_int(ms, "measurement", "timeout_s")
    if repeats > MAX_REPEATS:
        raise ManifestError(f"[measurement] repeats > {MAX_REPEATS}")
    if timeout_s > MAX_TIMEOUT_S:
        raise ManifestError(f"[measurement] timeout_s > {MAX_TIMEOUT_S}")
    profile = ms.get("profile", DEFAULT_PROFILE)
    if profile not in PROFILE_NAMES:
        raise ManifestError(f"[measurement] profile must be one of "
                            f"{', '.join(PROFILE_NAMES)}: {profile!r}")
    return Manifest(
        elf=elf,
        git_sha=str(_need(fw, "firmware", "git_sha")),
        config_id=str(_need(fw, "firmware", "config_id")),
        dut=str(_need(rig, "rig", "dut")),
        rig_id=(str(rig["rig_id"]) if "rig_id" in rig else None),
        repeats=repeats,
        timeout_s=timeout_s,
        seconds_per_repeat=float(spr),
        n_steps=_positive_int(ms, "measurement", "n_steps") if "n_steps" in ms else None,
        profile=profile,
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
