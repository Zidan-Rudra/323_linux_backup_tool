"""Repository locking with flock(2).

Readers (restore, ls, check, diff, export) take a shared lock; anything that
adds or removes data (backup, forget, prune, import, copy) takes an exclusive
lock. flock locks die with the process, so a crashed backup never leaves a
stale lock behind -- an improvement over lock *files* that must be cleaned up.
"""

from __future__ import annotations

import fcntl
import json
import os
import socket
import sys
import time

from .errors import LockError
from .util import now_local


class RepoLock:
    def __init__(self, repo_root: str, exclusive: bool, wait: float = 0.0):
        self.path = os.path.join(repo_root, "lock")
        self.exclusive = exclusive
        self.wait = wait
        self._fd = None

    def __enter__(self) -> "RepoLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()

    def acquire(self) -> None:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        op = fcntl.LOCK_EX if self.exclusive else fcntl.LOCK_SH
        deadline = time.monotonic() + self.wait
        while True:
            try:
                fcntl.flock(fd, op | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    holder = self._read_holder(fd)
                    os.close(fd)
                    raise LockError(
                        "repository is locked by another bksys process%s; "
                        "try again when it finishes" % (" (%s)" % holder if holder else "")
                    ) from None
                time.sleep(0.2)
        self._fd = fd
        if self.exclusive:
            info = {
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "command": " ".join(sys.argv[1:3]),
                "since": now_local().isoformat(timespec="seconds"),
            }
            os.ftruncate(fd, 0)
            os.pwrite(fd, json.dumps(info).encode(), 0)

    @staticmethod
    def _read_holder(fd: int) -> str:
        try:
            raw = os.pread(fd, 4096, 0)
            info = json.loads(raw.decode() or "{}")
        except (OSError, ValueError):
            return ""
        if not info:
            return ""
        return "pid %s on %s running '%s' since %s" % (
            info.get("pid"), info.get("host"), info.get("command"), info.get("since"))

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None
