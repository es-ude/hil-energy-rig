"""Analysis profiles: what a job's channels mean (spec §4). The core captures;
a profile reads the stored capture and writes its own result files.

Every profile module has
    NAME: str
    validate(spec, manifest) -> None          raise ProfileError to refuse the job
    trigger(spec) -> int | None               start trigger channel, None = core default
    analyze(capture, meta, log) -> list[str]  write files, extend meta; warnings
    check(res_dir, meta) -> list[str]         rigctl check: problems
"""
from __future__ import annotations

from types import ModuleType


class ProfileError(RuntimeError):
    pass


from . import none, train_steps  # noqa: E402  (ProfileError must exist first)

PROFILES: dict[str, ModuleType] = {m.NAME: m for m in (train_steps, none)}
DEFAULT = "train_steps"


def get_profile(name: str | None) -> ModuleType:
    """None -> the default (jobs from before profiles); unknown -> KeyError."""
    return PROFILES[name or DEFAULT]
