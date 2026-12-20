"""Single-line terminal progress display (the original had a progress bar too)."""

from __future__ import annotations

import shutil
import sys
import time
from typing import Optional

from .util import format_duration, human_bytes, safe_display, truncate_middle


_ACTIVE: "Optional[Progress]" = None


def clear_active() -> None:
    """Erase the live progress line (if any) so a log message starts on a clean line."""
    if _ACTIVE is not None:
        _ACTIVE.clear()


class Progress:
    def __init__(self, label: str, total_bytes: Optional[int] = None,
                 enabled: Optional[bool] = None, stream=None):
        self.label = label
        self.total = total_bytes if total_bytes and total_bytes > 0 else None
        self.stream = stream or sys.stderr
        self.enabled = self.stream.isatty() if enabled is None else enabled
        self.start = time.monotonic()
        self._last_draw = 0.0
        self.bytes = 0
        self.files = 0
        self.current = ""
        self._drawn = False
        if self.enabled:
            global _ACTIVE
            _ACTIVE = self

    def update(self, nbytes: int = 0, files: int = 0, current: Optional[str] = None) -> None:
        self.bytes += nbytes
        self.files += files
        if current is not None:
            self.current = current
        if not self.enabled:
            return
        now = time.monotonic()
        if now - self._last_draw < 0.1:
            return
        self._last_draw = now
        self._draw(now)

    def _draw(self, now: float) -> None:
        width = shutil.get_terminal_size((100, 20)).columns
        elapsed = max(now - self.start, 1e-6)
        rate = self.bytes / elapsed
        if self.total:
            frac = min(self.bytes / self.total, 1.0)
            bar_w = 20
            filled = int(frac * bar_w)
            eta = (self.total - self.bytes) / rate if rate > 0 and frac < 1 else 0
            head = "%s [%s%s] %3d%% %s/%s %s/s ETA %s  %s files " % (
                self.label, "#" * filled, "." * (bar_w - filled), frac * 100,
                human_bytes(self.bytes), human_bytes(self.total), human_bytes(rate),
                format_duration(eta), format(self.files, ","))
        else:
            head = "%s %s %s/s  %s files " % (
                self.label, human_bytes(self.bytes), human_bytes(rate), format(self.files, ","))
        room = max(width - len(head) - 1, 0)
        line = head + truncate_middle(safe_display(self.current), room)
        self.stream.write("\r" + line.ljust(width - 1)[: width - 1])
        self.stream.flush()
        self._drawn = True

    def clear(self) -> None:
        if self.enabled and self._drawn:
            width = shutil.get_terminal_size((100, 20)).columns
            self.stream.write("\r" + " " * (width - 1) + "\r")
            self.stream.flush()
            self._drawn = False
            self._last_draw = 0.0  # redraw on the next update

    def finish(self) -> None:
        global _ACTIVE
        self.clear()
        if _ACTIVE is self:
            _ACTIVE = None

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.start
