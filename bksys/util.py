"""Small, dependency-free helpers shared across modules."""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import secrets
from typing import Any, Optional

_UNITS = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]


def human_bytes(n: float) -> str:
    """1536 -> '1.5 KiB'."""
    n = float(n)
    for unit in _UNITS:
        if abs(n) < 1024 or unit == _UNITS[-1]:
            if unit == "B":
                return "%d B" % n
            return "%.1f %s" % (n, unit)
        n /= 1024
    return "%.1f %s" % (n, _UNITS[-1])  # pragma: no cover


_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?)(?:i?b)?\s*$", re.I)


def parse_size(text: str) -> int:
    """'4M' / '4MiB' / '512k' / '1048576' -> bytes (binary multiples)."""
    m = _SIZE_RE.match(str(text))
    if not m:
        raise ValueError("invalid size: %r" % text)
    value = float(m.group(1))
    mult = {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}[m.group(2).lower()]
    return int(value * mult)


_DUR_RE = re.compile(r"(\d+)\s*([smhdwy])", re.I)
_DUR_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400, "y": 365 * 86400}


def parse_duration(text: str) -> _dt.timedelta:
    """'1y2w3d' -> timedelta. Months are deliberately unsupported (ambiguous)."""
    text = text.strip()
    pos = 0
    total = 0
    for m in _DUR_RE.finditer(text):
        if m.start() != pos:
            raise ValueError("invalid duration: %r" % text)
        total += int(m.group(1)) * _DUR_SECONDS[m.group(2).lower()]
        pos = m.end()
    if pos != len(text) or not text:
        raise ValueError("invalid duration: %r (use e.g. 7d, 12h, 2w, 1y)" % text)
    return _dt.timedelta(seconds=total)


def format_timedelta(td: _dt.timedelta) -> str:
    """timedelta(days=9, hours=3) -> '1w2d3h' (inverse of parse_duration)."""
    total = int(td.total_seconds())
    parts = []
    for unit in ("y", "w", "d", "h", "m", "s"):
        n, total = divmod(total, _DUR_SECONDS[unit])
        if n:
            parts.append("%d%s" % (n, unit))
    return "".join(parts) or "0s"


def format_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds < 60:
        return "%ds" % seconds
    m, s = divmod(seconds, 60)
    if m < 60:
        return "%dm%02ds" % (m, s)
    h, m = divmod(m, 60)
    return "%dh%02dm" % (h, m)


def now_local() -> _dt.datetime:
    return _dt.datetime.now().astimezone()


def parse_iso(text: str) -> _dt.datetime:
    dt = _dt.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt


def random_hex(nbytes: int = 2) -> str:
    return secrets.token_hex(nbytes)


def canonical_json(obj: Any) -> bytes:
    """Deterministic JSON encoding used for anything that gets hashed.

    ensure_ascii=True matters: Linux file names are arbitrary bytes, which
    Python represents with lone surrogates (surrogateescape). Those cannot be
    UTF-8 encoded, but JSON escapes (\\udcXX) round-trip them exactly.
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def fsync_dir(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write(path: str, data: bytes, mode: int = 0o644, durable: bool = True) -> None:
    """Write `data` to `path` so readers see either the old or the new file, never half."""
    directory = os.path.dirname(os.path.abspath(path))
    tmp = os.path.join(directory, ".%s.%s.tmp" % (os.path.basename(path), random_hex(4)))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            if durable:
                os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if durable:
        fsync_dir(directory)


def truncate_middle(text: str, width: int) -> str:
    if width <= 3:
        return text[:width]
    if len(text) <= width:
        return text
    keep = width - 3
    head = keep // 3
    tail = keep - head
    return text[:head] + "..." + text[-tail:]


def safe_display(path: str) -> str:
    """Render a path that may contain undecodable bytes or control characters."""
    raw = os.fsencode(path)
    text = raw.decode("utf-8", "backslashreplace")
    return "".join(ch if ch.isprintable() else "\\x%02x" % ord(ch) for ch in text)


def join_rel(parent: str, name: str) -> str:
    """Join snapshot-relative paths, which always start with '/'."""
    if parent == "/":
        return "/" + name
    return parent + "/" + name


def is_root() -> bool:
    return os.geteuid() == 0


def optional_int(value: Optional[str]) -> Optional[int]:
    if value is None or str(value).strip() == "":
        return None
    return int(value)
