"""Logging setup: concise messages on the terminal, timestamped ones in the log file."""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from typing import Optional

log = logging.getLogger("bksys")


class _ConsoleFormatter(logging.Formatter):
    COLORS = {logging.WARNING: "\033[33m", logging.ERROR: "\033[31m", logging.CRITICAL: "\033[31m"}

    def __init__(self, color: bool):
        super().__init__("%(message)s")
        self.color = color

    def format(self, record: logging.LogRecord) -> str:
        msg = super().format(record)
        if record.levelno >= logging.WARNING:
            prefix = "warning: " if record.levelno == logging.WARNING else "error: "
            msg = prefix + msg
            if self.color:
                msg = self.COLORS[record.levelno] + msg + "\033[0m"
        return msg


class _ConsoleHandler(logging.StreamHandler):
    """Clears the live progress line first, so messages never run into it."""

    def emit(self, record: logging.LogRecord) -> None:
        from .progress import clear_active
        clear_active()
        super().emit(record)


def setup_logging(verbose: int = 0, quiet: bool = False, log_file: Optional[str] = None,
                  file_level: str = "INFO") -> None:
    log.handlers.clear()
    log.setLevel(logging.DEBUG)
    log.propagate = False
    console = _ConsoleHandler(sys.stderr)
    if quiet:
        console.setLevel(logging.ERROR)
    elif verbose >= 2:
        console.setLevel(logging.DEBUG)
    elif verbose == 1:
        console.setLevel(logging.INFO)
    else:
        console.setLevel(logging.WARNING)
    color = sys.stderr.isatty() and os.environ.get("NO_COLOR") is None
    console.setFormatter(_ConsoleFormatter(color))
    log.addHandler(console)
    if log_file:
        try:
            fh = logging.handlers.RotatingFileHandler(log_file, maxBytes=5 << 20, backupCount=5)
        except OSError as exc:
            log.warning("cannot open log file %s: %s", log_file, exc.strerror)
            return
        fh.setLevel(getattr(logging, file_level.upper(), logging.INFO))
        fh.setFormatter(logging.Formatter("%(asctime)s [%(process)d] %(levelname)s %(message)s"))
        log.addHandler(fh)
