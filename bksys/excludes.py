"""Exclude rules (fixes "bug 1" of the original script: excludes were hard-coded).

Patterns follow familiar .gitignore conventions, evaluated against paths
relative to the backup source (so "/proc/*" means <source>/proc/*):

    /proc/*          anchored: anything directly inside <source>/proc
    /home/*/.cache   anchored, with wildcards per path segment
    *.swp            no slash: matches a file name at any depth
    node_modules/    trailing slash: directories only
    /var/**/*.log    ** spans any number of directories
    !/var/log/keep   negation: re-include something an earlier rule excluded

The last matching rule wins. An excluded directory is never descended into,
so a negation cannot re-include something below an excluded directory
(exclude "/dir/*" rather than "/dir" if you need that).

Besides patterns, the backup engine also skips the *contents* of pseudo
filesystems (proc, sysfs, tmpfs, ...) discovered from /proc/self/mountinfo,
and of directories tagged with a CACHEDIR.TAG file.
"""

from __future__ import annotations

import os
import re
from typing import Iterable, List, Optional, Set

DEFAULT_SYSTEM_EXCLUDES = [
    "/proc/*",
    "/sys/*",
    "/dev/*",
    "/run/*",
    "/tmp/*",
    "/var/tmp/*",
    "/mnt/*",
    "/media/*",
    "/lost+found",
    "/swapfile",
    "/swap.img",
    "/var/swap",
    "/var/cache/apt/archives/*.deb",
    "/var/lib/snapd/cache/*",
    "/root/.cache",
    "/home/*/.cache",
    "/home/*/.local/share/Trash",
]

# Pseudo / volatile filesystems whose contents never belong in a backup.
VIRTUAL_FS_TYPES = frozenset({
    "proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "ramfs", "cgroup", "cgroup2",
    "debugfs", "tracefs", "securityfs", "pstore", "bpf", "efivarfs", "fusectl",
    "configfs", "autofs", "mqueue", "hugetlbfs", "binfmt_misc", "rpc_pipefs",
    "nsfs", "selinuxfs", "nfsd", "squashfs", "fuse.gvfsd-fuse", "fuse.portal",
    "fuse.lxcfs", "fuse.snapfuse",
})

CACHEDIR_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"


def _glob_to_regex(pat: str) -> str:
    out: List[str] = []
    i, n = 0, len(pat)
    while i < n:
        c = pat[i]
        if c == "*":
            if pat.startswith("**/", i):
                out.append("(?:.*/)?")
                i += 3
                continue
            if pat.startswith("**", i):
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = i + 1
            if j < n and pat[j] in "!^":
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(c))
            else:
                body = pat[i + 1:j]
                if body[:1] in ("!", "^"):
                    body = "^" + body[1:]
                body = body.replace("\\", "\\\\")
                out.append("[" + body + "]")
                i = j
        elif c == "\\" and i + 1 < n:
            i += 1
            out.append(re.escape(pat[i]))
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


class Rule:
    __slots__ = ("pattern", "negate", "dir_only", "anchored", "regex")

    def __init__(self, pattern: str):
        self.pattern = pattern
        p = pattern
        self.negate = p.startswith("!")
        if self.negate:
            p = p[1:]
        self.dir_only = p.endswith("/") and len(p) > 1
        p = p.rstrip("/") if self.dir_only else p
        self.anchored = "/" in p
        p = p.lstrip("/")
        if not p:
            raise ValueError("empty exclude pattern: %r" % pattern)
        self.regex = re.compile(_glob_to_regex(p), re.DOTALL)

    def matches(self, relpath: str, is_dir: bool) -> bool:
        if self.dir_only and not is_dir:
            return False
        rel = relpath.lstrip("/")
        if self.anchored:
            return self.regex.fullmatch(rel) is not None
        return self.regex.fullmatch(rel.rsplit("/", 1)[-1]) is not None

    def __repr__(self) -> str:
        return "Rule(%r)" % self.pattern


def parse_pattern_lines(lines: Iterable[str]) -> List[str]:
    out = []
    for line in lines:
        line = line.rstrip("\n").strip()
        if not line or line.startswith("#"):
            continue
        out.append(line)
    return out


class Excluder:
    def __init__(self, patterns: Iterable[str] = ()):
        self.patterns = list(patterns)
        self.rules = [Rule(p) for p in self.patterns]

    def is_excluded(self, relpath: str, is_dir: bool) -> bool:
        if relpath in ("", "/"):
            return False
        excluded = False
        for rule in self.rules:
            if rule.matches(relpath, is_dir):
                excluded = not rule.negate
        return excluded

    @classmethod
    def from_file(cls, path: str, extra: Iterable[str] = ()) -> "Excluder":
        with open(path, encoding="utf-8") as f:
            return cls(list(extra) + parse_pattern_lines(f))


def _unescape_mountinfo(field: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def virtual_mountpoints(mountinfo: str = "/proc/self/mountinfo",
                        fs_types: Optional[Set[str]] = None) -> Set[str]:
    """Absolute mount points whose filesystem type is pseudo/volatile."""
    fs_types = VIRTUAL_FS_TYPES if fs_types is None else fs_types
    result: Set[str] = set()
    try:
        with open(mountinfo, encoding="utf-8", errors="surrogateescape") as f:
            for line in f:
                parts = line.split()
                if " - " not in line or len(parts) < 7:
                    continue
                sep = parts.index("-")
                mount_point = _unescape_mountinfo(parts[4])
                fstype = parts[sep + 1] if sep + 1 < len(parts) else ""
                if fstype in fs_types:
                    result.add(os.path.normpath(mount_point))
    except OSError:
        pass
    return result


def is_cachedir(path: str) -> bool:
    try:
        with open(os.path.join(path, "CACHEDIR.TAG"), "rb") as f:
            return f.read(len(CACHEDIR_SIGNATURE)) == CACHEDIR_SIGNATURE
    except OSError:
        return False
