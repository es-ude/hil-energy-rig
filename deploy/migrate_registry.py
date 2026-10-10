"""Comment out selftest_e_step_uJ in the rig registry (v0.5.0, spec §9, §11.3).

deploy/install.sh runs this in stage 2 with the new venv's interpreter
(`python -I`, stdlib only), before rigd is restarted: v0.5.0 rejects the key
and rigd would not start with it. The file is never re-serialised, so the
admin's comments and layout stay; only the assignment lines get a comment
prefix, and the old numbers stay readable for the recalibration.

Exit 0: migrated, or nothing to do (silent). Exit 1: the file is untouched and
the reason is on stderr; install.sh stops before rigd is restarted.
"""
import contextlib
import datetime
import os
import re
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path

KEY = "selftest_e_step_uJ"
PREFIX = "# removed in v0.5.0, recalibrate: "
_ASSIGN = re.compile(r"[ \t]*" + KEY + r"[ \t]*=")


class MigrationError(Exception):
    pass


def holders(data, path: tuple[str, ...] = ()) -> list[str]:
    """Dotted names of the tables holding KEY, inline tables and arrays of tables included."""
    found = []
    if isinstance(data, dict):
        if KEY in data:
            found.append(".".join(path) or "<top level>")
        for k, v in data.items():
            found += holders(v, path + (k,))
    elif isinstance(data, list):
        for i, v in enumerate(data):
            found += holders(v, path + (str(i),))
    return found


def without_key(data):
    """`data` with KEY dropped from every table: what the migrated file must parse to."""
    if isinstance(data, dict):
        return {k: without_key(v) for k, v in data.items() if k != KEY}
    if isinstance(data, list):
        return [without_key(v) for v in data]
    return data


def _scan(line: str, depth: int, ml: str | None) -> tuple[int, str | None]:
    """Bracket depth and open multi-line string delimiter after `line`.

    Brackets inside strings and comments do not count; a multi-line string
    carries over to the next line through `ml`.
    """
    i, n = 0, len(line)
    while i < n:
        if ml:
            if ml == '"""' and line[i] == "\\":
                i += 2
            elif line.startswith(ml, i):
                while i < n and line[i] == ml[0]:   # 3..5 quotes close; up to two are content
                    i += 1
                ml = None
            else:
                i += 1
            continue
        c = line[i]
        if c == "#":
            break
        if line.startswith('"""', i) or line.startswith("'''", i):
            ml, i = line[i:i + 3], i + 3
        elif c in "\"'":
            i += 1
            while i < n and line[i] != c:
                i += 2 if c == '"' and line[i] == "\\" else 1
            i += 1
        else:
            if c in "[{":
                depth += 1
            elif c in "]}":
                depth -= 1
            i += 1
    return depth, ml


def comment_out(text: str) -> tuple[str, int]:
    """Prefix every line of each top-level `KEY = ...` statement; returns (text, statements)."""
    out, n, depth, ml, inside = [], 0, 0, None, False
    for line in text.split("\n"):           # not splitlines(): keeps \r\n and other bytes as they are
        if depth == 0 and ml is None and _ASSIGN.match(line):
            inside, n = True, n + 1
        depth, ml = _scan(line, depth, ml)
        out.append(PREFIX + line if inside else line)
        if depth == 0 and ml is None:
            inside = False
    return "\n".join(out), n


def _backup_path(path: Path, today: datetime.date) -> Path:
    base = path.with_name(f"{path.name}.bak-{today:%Y-%m-%d}")
    cand, i = base, 1
    while cand.exists():
        i += 1
        cand = base.with_name(f"{base.name}.{i}")
    return cand


def _replace(path: Path, data: bytes) -> None:
    """Atomic rewrite with the old file's mode and owner (root:root 0644 on the workstation)."""
    st = path.stat()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, st.st_mode & 0o7777)
        t = os.stat(tmp)
        if (t.st_uid, t.st_gid) != (st.st_uid, st.st_gid):
            os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def migrate(path: Path, today: datetime.date) -> tuple[Path | None, int]:
    """(backup, statements commented out); (None, 0) when there is nothing to do.

    Raises MigrationError before anything is written when the result would not
    be exactly the old registry minus KEY.
    """
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
        old = tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise MigrationError(f"{path} is not valid TOML: {e}") from None
    if not holders(old):
        return None, 0
    new_text, n = comment_out(text)
    try:
        new = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as e:
        raise MigrationError(f"commenting out {KEY} would break {path}: {e}") from None
    left = holders(new)
    if left:
        raise MigrationError(f"{KEY} in [{'], ['.join(left)}] is not a plain `{KEY} = ...` line; "
                             f"comment it out by hand")
    if new != without_key(old):
        raise MigrationError(f"commenting out {KEY} would change other keys in {path}; edit it by hand")
    backup = _backup_path(path, today)
    shutil.copy2(path, backup)
    try:
        _replace(path, new_text.encode("utf-8"))
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            backup.unlink()     # the file is unchanged, so is the directory
        raise
    return backup, n


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: migrate_registry.py RIGS_TOML", file=sys.stderr)
        return 2
    path = Path(argv[1])
    try:
        backup, n = migrate(path, datetime.date.today())
    except (MigrationError, OSError) as e:
        print(f"registry migration: {e}; {path} is unchanged", file=sys.stderr)
        return 1
    if n:
        print(f"commented out {n} {KEY} band(s) in {path} (old file: {backup});"
              f" recalibrate with rigctl selftest <rig>, then set selftest_e_frame_uJ")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
