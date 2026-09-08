"""What `rigctl version` prints: the installed version, the git state of the
install, the selftest elfs with their build stamps, and the newest tag on
GitHub as last seen by rig-version-check (deploy/). Informational only."""
from __future__ import annotations

import datetime as dt
import pathlib
import shutil
import subprocess
import tomllib

from . import __version__

DEFAULT_INSTALL_DIR = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_STATE = pathlib.Path("/srv/rig/version-check.toml")


def git_describe(install_dir: pathlib.Path) -> str | None:
    if not (install_dir / ".git").exists() or not shutil.which("git"):
        return None
    try:
        r = subprocess.run(["git", "-C", str(install_dir), "describe", "--tags", "--always", "--dirty"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


def _key(tag: str) -> tuple[int, ...]:
    return tuple(int(x) for x in tag.lstrip("v").split(".") if x.isdigit())


def newer(a: str, b: str) -> bool:
    """True when tag a is a newer version than tag b (numeric, not string order)."""
    return _key(a) > _key(b)


def read_state(path: pathlib.Path) -> dict:
    try:
        return tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def describe(install_dir: pathlib.Path, state_path: pathlib.Path) -> list[str]:
    lines = [f"installed v{__version__} ({git_describe(install_dir) or 'no git'})"]
    build = install_dir / "firmware" / "build"
    for elf in sorted(build.glob("*.elf")) if build.is_dir() else []:
        stamp = elf.with_name(elf.name + ".stamp")
        if stamp.is_file():
            lines.append(f"{elf.name}: {stamp.read_text().strip()}")
        else:
            built = dt.datetime.fromtimestamp(elf.stat().st_mtime).isoformat(timespec="seconds")
            lines.append(f"{elf.name}: built {built} (no stamp)")
    state = read_state(state_path)
    latest = state.get("latest_tag")
    installed = f"v{__version__}"
    if latest:
        lines.append(f"newest tag on GitHub: {latest} (checked {state.get('checked', '?')})")
        if newer(latest, installed):
            lines.append("update available: sudo rig-install")
        elif newer(installed, latest):
            lines.append("(that check is older than the installed version; "
                         "sudo systemctl start rig-version-check refreshes it)")
    else:
        lines.append("newest tag: unknown (rig-version-check has not run)")
    return lines
