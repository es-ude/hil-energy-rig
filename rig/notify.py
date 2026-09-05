"""Notify hook: the channel lives in config, not code (spec §5)."""
from __future__ import annotations

import os
import shlex
import subprocess
import time


class Notifier:
    def __init__(self, hook: str | None, log, debounce_s: float = 3600.0):
        self.hook, self.log, self.debounce_s = hook, log, debounce_s
        self._last: dict[str, float] = {}

    def fire(self, event: str, rig: str, text: str, key: str | None = None) -> bool:
        if not self.hook:
            return False
        key = key or f"{event}:{rig}"
        now = time.monotonic()
        if now - self._last.get(key, -1e12) < self.debounce_s:
            return False
        env = dict(os.environ, RIG_EVENT=event, RIG_RIG=rig, RIG_TEXT=text)
        try:
            cmd = shlex.split(self.hook) + [event, rig, text]
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)
            if proc.returncode != 0:
                self.log.warning("notify hook exit %d: %s", proc.returncode, proc.stderr.strip())
            else:
                self._last[key] = now
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            self.log.warning("notify hook failed: %s", e)
        return True
