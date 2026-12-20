"""Repository maintenance: garbage collection, integrity checks, copying, stats."""

from __future__ import annotations

import json
import logging
import os
import random
from dataclasses import asdict, dataclass, field
from typing import Dict, Iterable, List, Optional, Set

from .errors import BksysError, CorruptObject, ObjectNotFound, RepositoryError
from .progress import Progress
from .repository import Repository, Snapshot
from .tree import TYPE_DIR, TYPE_FILE
from .util import join_rel

log = logging.getLogger("bksys")


# --------------------------------------------------------------------- walking
def iter_snapshot_objects(repo: Repository, snap: Snapshot, seen_trees: Set[str]):
    """Yield ('tree'|'chunk'|'meta', oid) for every object a snapshot needs.

    Trees already in `seen_trees` are skipped together with their whole
    sub-tree: identical tree id means identical contents (Merkle property).
    """
    if snap.sysinfo:
        yield "meta", snap.sysinfo
    stack = [snap.tree]
    while stack:
        tree = stack.pop()
        if tree in seen_trees:
            continue
        seen_trees.add(tree)
        yield "tree", tree
        for e in repo.load_tree(tree):
            if e["type"] == TYPE_FILE:
                for c in e.get("chunks", ()):
                    yield "chunk", c
            elif e["type"] == TYPE_DIR and e.get("subtree"):
                stack.append(e["subtree"])


# --------------------------------------------------------------------- prune
@dataclass
class PruneResult:
    total_objects: int = 0
    referenced_objects: int = 0
    removed_objects: int = 0
    removed_bytes: int = 0
    kept_bytes: int = 0
    tmp_files_removed: int = 0

    def to_dict(self) -> Dict:
        return asdict(self)


def prune(repo: Repository, dry_run: bool = False) -> PruneResult:
    """Mark-and-sweep garbage collection. Caller must hold the exclusive lock.

    If any tree of any snapshot cannot be read we abort: deleting objects
    based on an incomplete mark phase could destroy data that is still needed.
    """
    result = PruneResult()
    referenced: Set[bytes] = set()
    seen_trees: Set[str] = set()
    for snap in repo.list_snapshots():
        try:
            for _kind, oid in iter_snapshot_objects(repo, snap, seen_trees):
                referenced.add(bytes.fromhex(oid))
        except RepositoryError as exc:
            raise BksysError(
                "prune aborted: snapshot %s cannot be fully read (%s). Run 'bksys check' "
                "and forget damaged snapshots first." % (snap.id, exc)) from None
    result.referenced_objects = len(referenced)
    for oid, size in repo.store.iter_with_sizes():
        result.total_objects += 1
        if bytes.fromhex(oid) in referenced:
            result.kept_bytes += size
            continue
        result.removed_objects += 1
        result.removed_bytes += size
        if not dry_run:
            repo.store.delete(oid)
    if not dry_run:
        result.tmp_files_removed = repo.clean_tmp()
    return result


# --------------------------------------------------------------------- check
@dataclass
class CheckResult:
    snapshots: int = 0
    trees: int = 0
    chunks: int = 0
    objects_read: int = 0
    unreferenced: int = 0
    errors: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> Dict:
        d = asdict(self)
        d["ok"] = self.ok
        return d


def _load_snapshot_files(repo: Repository, result: CheckResult) -> List[Snapshot]:
    snaps = []
    for name in sorted(os.listdir(repo.snapshot_dir)):
        if not name.endswith(".json") or name.startswith("."):
            continue
        try:
            snaps.append(repo.load_snapshot(name[:-5]))
        except BksysError as exc:
            result.errors.append(str(exc))
    return snaps


def check(repo: Repository, read_data: bool = False, subset: Optional[float] = None,
          progress: Optional[Progress] = None) -> CheckResult:
    """Verify repository structure and (optionally) the content of every object.

    Structure check: every snapshot's trees decode and every referenced chunk
    exists. --read-data additionally decompresses every chunk and checks its
    SHA-256, which catches bit rot on the backup disk.
    """
    result = CheckResult()
    snaps = _load_snapshot_files(repo, result)
    result.snapshots = len(snaps)
    seen_trees: Set[str] = set()
    chunks: Set[str] = set()
    bad: Dict[str, str] = {}

    for snap in snaps:
        if snap.sysinfo and not repo.store.has(snap.sysinfo):
            result.errors.append("snapshot %s: system-info object %s is missing" % (snap.id, snap.sysinfo))
        stack = [(snap.tree, "/")]
        while stack:
            tree, path = stack.pop()
            if tree in seen_trees:
                continue
            seen_trees.add(tree)
            try:
                entries = repo.load_tree(tree)
            except RepositoryError as exc:
                bad[tree] = str(exc)
                result.errors.append("snapshot %s: directory %s: %s" % (snap.id, path, exc))
                continue
            for e in entries:
                child = join_rel(path, e["name"])
                if e["type"] == TYPE_DIR and e.get("subtree"):
                    stack.append((e["subtree"], child))
                elif e["type"] == TYPE_FILE:
                    for c in e.get("chunks", ()):
                        if c in chunks:
                            continue
                        chunks.add(c)
                        if not repo.store.has(c):
                            bad[c] = "missing"
                            result.errors.append("snapshot %s: %s: chunk %s is missing" % (snap.id, child, c[:16]))
    result.trees = len(seen_trees)
    result.chunks = len(chunks)

    if read_data:
        to_read = sorted(c for c in chunks if c not in bad)
        if subset is not None and 0 < subset < 1:
            to_read = random.sample(to_read, max(1, int(len(to_read) * subset))) if to_read else []
        if progress is not None:
            progress.total = len(to_read)
        for oid in to_read:
            try:
                repo.store.get(oid, verify=True)
            except (CorruptObject, ObjectNotFound) as exc:
                bad[oid] = exc.reason if isinstance(exc, CorruptObject) else "missing"
                result.errors.append(str(exc))
            result.objects_read += 1
            if progress is not None:
                progress.update(1, 0, oid[:16])
        if progress is not None:
            progress.finish()

    referenced = {bytes.fromhex(x) for x in seen_trees} | {bytes.fromhex(x) for x in chunks}
    referenced |= {bytes.fromhex(s.sysinfo) for s in snaps if s.sysinfo}
    result.unreferenced = sum(1 for oid in repo.store.iter_ids() if bytes.fromhex(oid) not in referenced)

    if bad and read_data:
        for snap in snaps:
            for path in affected_paths(repo, snap, set(bad), limit=20):
                result.errors.append("snapshot %s: damaged file %s" % (snap.id, path))
    return result


def affected_paths(repo: Repository, snap: Snapshot, bad: Set[str], limit: int = 20) -> List[str]:
    out = []
    try:
        for path, e in repo.walk(snap.tree):
            if e["type"] == TYPE_FILE and bad.intersection(e.get("chunks", ())):
                out.append(path)
                if len(out) >= limit:
                    break
    except RepositoryError:
        pass
    return out


# --------------------------------------------------------------------- copy
@dataclass
class CopyResult:
    snapshots_copied: int = 0
    snapshots_skipped: int = 0
    objects_copied: int = 0
    bytes_copied: int = 0


def copy_snapshots(src: Repository, dst: Repository, snapshots: Iterable[Snapshot],
                   progress: Optional[Progress] = None) -> CopyResult:
    """Copy snapshots (and only the objects dst lacks) to another repository.

    Content addressing makes this an rsync-like operation for free, which is
    how you follow the 3-2-1 rule: e.g. a USB disk plus a NAS mount.
    """
    result = CopyResult()
    existing = {s.id for s in dst.list_snapshots()}
    seen_trees: Set[str] = set()
    for snap in snapshots:
        if snap.id in existing:
            result.snapshots_skipped += 1
            continue
        for _kind, oid in iter_snapshot_objects(src, snap, seen_trees):
            if dst.store.has(oid):
                continue
            data = src.store.get(oid)
            put = dst.store.put(data)
            if put.new:
                result.objects_copied += 1
                result.bytes_copied += len(data)
                if progress is not None:
                    progress.update(len(data), 0, oid[:16])
        os.sync()
        dst.save_snapshot(snap)
        result.snapshots_copied += 1
    if progress is not None:
        progress.finish()
    return result


# --------------------------------------------------------------------- stats
def repo_stats(repo: Repository) -> Dict:
    snaps = repo.list_snapshots()
    count, stored = repo.disk_usage()
    logical = sum(int(s.stats.get("bytes_total", 0)) for s in snaps)
    return {
        "path": repo.path,
        "id": repo.meta.get("id"),
        "created": repo.meta.get("created"),
        "compression": repo.meta.get("compression"),
        "chunk_size": repo.chunk_size,
        "snapshots": len(snaps),
        "objects": count,
        "stored_bytes": stored,
        "logical_bytes_all_snapshots": logical,
        "latest_snapshot_bytes": int(snaps[-1].stats.get("bytes_total", 0)) if snaps else 0,
        "dedup_ratio": round(logical / stored, 2) if stored else None,
    }


def dump_json(obj) -> str:
    return json.dumps(obj, indent=2, sort_keys=True, default=str)
