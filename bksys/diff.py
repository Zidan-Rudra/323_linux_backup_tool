"""Compare two snapshots ("what changed on my system since Tuesday?").

Identical sub-tree ids are skipped without being read, so diffing two
snapshots of a 300k-file system where only /etc and /var changed touches only
those directories' trees.

Change codes:
    +  added           -  removed
    M  content changed m  metadata only (permissions, owner, mtime, xattrs)
    T  type changed (e.g. file replaced by a symlink)
"""

from __future__ import annotations

from typing import Dict, Iterator, Optional, Tuple

from .repository import Repository
from .tree import TYPE_DIR, content_differs, metadata_differs
from .util import join_rel

Change = Tuple[str, str, Optional[Dict], Optional[Dict]]


def _entries(repo: Repository, tree: Optional[str]) -> Dict[str, Dict]:
    if not tree:
        return {}
    return {e["name"]: e for e in repo.load_tree(tree)}


def _all(repo: Repository, code: str, path: str, entry: Dict) -> Iterator[Change]:
    yield (code, path, entry if code == "-" else None, entry if code == "+" else None)
    if entry["type"] == TYPE_DIR and entry.get("subtree"):
        for child in repo.load_tree(entry["subtree"]):
            yield from _all(repo, code, join_rel(path, child["name"]), child)


def diff_trees(repo: Repository, a: Optional[str], b: Optional[str], path: str = "/",
               expand: bool = True) -> Iterator[Change]:
    if a == b:
        return
    ea, eb = _entries(repo, a), _entries(repo, b)
    for name in sorted(set(ea) | set(eb)):
        x, y = ea.get(name), eb.get(name)
        p = join_rel(path, name)
        if x is None:
            if expand:
                yield from _all(repo, "+", p, y)
            else:
                yield ("+", p, None, y)
        elif y is None:
            if expand:
                yield from _all(repo, "-", p, x)
            else:
                yield ("-", p, x, None)
        elif x["type"] != y["type"]:
            yield ("T", p, x, y)
        elif x["type"] == TYPE_DIR:
            # A directory's mtime changes whenever its contents do; only report
            # it when its own permissions/owner/xattrs changed.
            if any(x.get(f) != y.get(f) for f in ("mode", "uid", "gid", "xattrs")):
                yield ("m", p, x, y)
            yield from diff_trees(repo, x.get("subtree"), y.get("subtree"), p, expand)
        elif content_differs(x, y):
            yield ("M", p, x, y)
        elif metadata_differs(x, y):
            yield ("m", p, x, y)


def summarize(changes) -> Dict[str, int]:
    counts = {"+": 0, "-": 0, "M": 0, "m": 0, "T": 0}
    for code, *_ in changes:
        counts[code] += 1
    return counts
