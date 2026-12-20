"""The backup engine: walk a directory tree and turn it into a snapshot.

Algorithm (one pass, depth first):

1. List a directory, sort entries by name, lstat each one.
2. Drop anything matched by the exclude rules or that *is* the repository.
3. Regular files: if the parent snapshot has an entry with the same name,
   size, mtime, ctime and inode, reuse its chunk list without reading the
   file (this is what makes incremental backups fast). Otherwise read the
   file in fixed-size chunks, hash each chunk, and hand only chunks the
   repository has never seen to a pool of writer threads that compress and
   store them.
4. Directories are processed recursively; their tree object is written after
   all children, so a tree id always covers its whole sub-tree.
5. When the walk ends: wait for the writers, capture system metadata, call
   os.sync(), and only then publish the snapshot file. A crash at any point
   before that leaves no visible snapshot, only unreferenced objects that the
   next `prune` removes.
"""

from __future__ import annotations

import hashlib
import logging
import os
import socket
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional

from .errors import BksysError
from .excludes import Excluder, is_cachedir, virtual_mountpoints
from .progress import Progress
from .repository import Repository, Snapshot
from .store import object_id
from .tree import (TYPE_DIR, TYPE_FILE, TYPE_SYMLINK, encode_tree, encode_xattrs,
                   entry_from_stat, type_from_mode)
from .util import join_rel, now_local, safe_display

log = logging.getLogger("bksys")

MAX_STORED_WARNINGS = 200
O_NOATIME = getattr(os, "O_NOATIME", 0)
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


@dataclass
class BackupOptions:
    source: str = "/"
    set_name: str = "system"
    excludes: List[str] = field(default_factory=list)
    one_file_system: bool = False
    skip_virtual_fs: bool = True
    exclude_caches: bool = True
    xattrs: bool = True
    capture_sysinfo: bool = True
    tags: List[str] = field(default_factory=list)
    dry_run: bool = False
    threads: int = 2
    force_full: bool = False
    hostname: Optional[str] = None


@dataclass
class BackupStats:
    files: int = 0
    dirs: int = 0
    symlinks: int = 0
    specials: int = 0
    excluded: int = 0
    bytes_total: int = 0
    bytes_read: int = 0
    bytes_reused: int = 0
    files_changed: int = 0
    files_unchanged: int = 0
    new_chunks: int = 0
    new_chunk_bytes_raw: int = 0
    new_chunk_bytes_stored: int = 0
    new_trees: int = 0
    errors: int = 0
    duration: float = 0.0

    def to_dict(self) -> Dict:
        return asdict(self)


def read_xattrs(path: str) -> Dict[str, bytes]:
    try:
        names = os.listxattr(path, follow_symlinks=False)
    except OSError:
        return {}
    out = {}
    for name in names:
        try:
            out[name] = os.getxattr(path, name, follow_symlinks=False)
        except OSError:
            continue
    return out


class _ChunkWriter:
    """Compress and store new chunks on background threads.

    zlib, lzma and hashlib release the GIL on large buffers, so a couple of
    threads overlap compression with the main thread's reading and hashing.
    A semaphore bounds the number of chunks held in memory.
    """

    def __init__(self, repo: Repository, stats: BackupStats, threads: int, dry_run: bool):
        self.store = repo.store
        self.stats = stats
        self.dry_run = dry_run
        self._seen_dry = set()
        self._lock = threading.Lock()
        self._errors: List[BaseException] = []
        self._pool = ThreadPoolExecutor(max_workers=threads) if threads > 0 and not dry_run else None
        self._sem = threading.BoundedSemaphore(max(threads, 1) * 2 + 1)

    def submit(self, oid: str, data: bytes) -> None:
        self._raise_errors()
        if self.dry_run:
            if oid in self._seen_dry or self.store.has(oid):
                return
            self._seen_dry.add(oid)
            self.stats.new_chunks += 1
            self.stats.new_chunk_bytes_raw += len(data)
            return
        if not self.store.claim(oid):
            return
        with self._lock:
            self.stats.new_chunks += 1
            self.stats.new_chunk_bytes_raw += len(data)
        if self._pool is None:
            self._account(self.store.write(oid, data))
            return
        self._sem.acquire()
        fut = self._pool.submit(self.store.write, oid, data)
        fut.add_done_callback(self._done)

    def _done(self, fut) -> None:
        self._sem.release()
        exc = fut.exception()
        if exc is not None:
            with self._lock:
                self._errors.append(exc)
        else:
            self._account(fut.result())

    def _account(self, stored: int) -> None:
        with self._lock:
            self.stats.new_chunk_bytes_stored += stored

    def _raise_errors(self) -> None:
        if self._errors:
            exc = self._errors[0]
            raise BksysError("cannot write to the repository: %s" % exc) from exc

    def close(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=True)
        self._raise_errors()


class BackupEngine:
    def __init__(self, repo: Repository, options: BackupOptions, progress: Optional[Progress] = None):
        self.repo = repo
        self.opt = options
        self.stats = BackupStats()
        self.warnings: List[str] = []
        self.progress = progress
        self.excluder = Excluder(options.excludes)
        self.hardlinks: Dict[str, List[str]] = {}
        self.chunk_size = repo.chunk_size
        self._empty_tree: Optional[str] = None
        self._noatime = O_NOATIME if os.geteuid() == 0 else 0

    # ------------------------------------------------------------------ api
    def run(self) -> Snapshot:
        opt = self.opt
        source = os.path.abspath(opt.source)
        try:
            st = os.stat(source)
        except OSError as exc:
            raise BksysError("cannot access backup source %s: %s" % (source, exc.strerror)) from None
        if not os.path.isdir(source):
            raise BksysError("backup source %s is not a directory" % source)

        hostname = opt.hostname or socket.gethostname()
        parent = None if opt.force_full else self.repo.latest(opt.set_name, source, hostname)
        self.root_dev = st.st_dev
        self.repo_key = self._dir_key(self.repo.path)
        self.virtual = set()
        if opt.skip_virtual_fs:
            self.virtual = {p for p in virtual_mountpoints()
                            if p != source and p.startswith(source.rstrip("/") + "/")}
        if self.progress is not None and parent is not None:
            self.progress.total = parent.stats.get("bytes_total") or None

        started = now_local()
        writer = _ChunkWriter(self.repo, self.stats, opt.threads, opt.dry_run)
        self.writer = writer
        old_limit = sys.getrecursionlimit()
        sys.setrecursionlimit(max(old_limit, 20000))
        try:
            root_tree = self._backup_dir(source, "/", parent.tree if parent else None)
            writer.close()
        except _Unreadable:
            writer.close()
            raise BksysError("cannot read backup source %s" % source) from None
        finally:
            sys.setrecursionlimit(old_limit)
            if self.progress is not None:
                self.progress.finish()

        sysinfo_oid = None
        if opt.capture_sysinfo and not opt.dry_run:
            from .sysinfo import collect_sysinfo
            try:
                sysinfo_oid = self.repo.put_json(collect_sysinfo(source))
            except Exception as exc:  # metadata is a bonus; never fail the backup for it
                self._warn("/", "could not capture system information: %s" % exc)

        self.stats.duration = round((now_local() - started).total_seconds(), 3)
        snap = Snapshot(
            id=Snapshot.new_id(started),
            time=started.isoformat(timespec="microseconds"),
            hostname=hostname,
            source=source,
            tree=root_tree,
            set=opt.set_name,
            parent=parent.id if parent else None,
            tags=sorted(set(opt.tags)),
            excludes=list(opt.excludes),
            options={
                "one_file_system": opt.one_file_system,
                "skip_virtual_fs": opt.skip_virtual_fs,
                "exclude_caches": opt.exclude_caches,
                "xattrs": opt.xattrs,
                "chunk_size": self.chunk_size,
            },
            stats=self.stats.to_dict(),
            sysinfo=sysinfo_oid,
            root=self._root_meta(source),
            warnings=self.warnings[:MAX_STORED_WARNINGS],
        )
        if not opt.dry_run:
            # Make every object durable before the snapshot that references them appears.
            os.sync()
            self.repo.save_snapshot(snap)
        return snap

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _dir_key(path: str):
        try:
            st = os.stat(path)
            return (st.st_dev, st.st_ino)
        except OSError:
            return None

    def _root_meta(self, source: str) -> Dict:
        st = os.lstat(source)
        meta = entry_from_stat("", st, TYPE_DIR)
        for k in ("name", "inode", "ctime_ns"):
            meta.pop(k, None)
        if self.opt.xattrs:
            xattrs = read_xattrs(source)
            if xattrs:
                meta["xattrs"] = encode_xattrs(xattrs)
        return meta

    def _warn(self, rel: str, message: str) -> None:
        self.stats.errors += 1
        text = "%s: %s" % (safe_display(rel), message)
        self.warnings.append(text)
        log.warning(text)

    def _store_tree(self, entries: List[Dict]) -> str:
        if self.opt.dry_run:
            return object_id(encode_tree(entries))
        oid, new, _size = self.repo.save_tree(entries)
        if new:
            self.stats.new_trees += 1
        return oid

    def _empty(self) -> str:
        if self._empty_tree is None:
            self._empty_tree = self._store_tree([])
        return self._empty_tree

    # ------------------------------------------------------------ the walk
    def _backup_dir(self, abs_path: str, rel: str, parent_tree: Optional[str],
                    only: Optional[frozenset] = None) -> str:
        prev_entries: Dict[str, Dict] = {}
        if parent_tree:
            try:
                prev_entries = {e["name"]: e for e in self.repo.load_tree(parent_tree)}
            except BksysError as exc:
                log.debug("parent tree unavailable for %s: %s", rel, exc)
        try:
            with os.scandir(abs_path) as it:
                children = sorted((d for d in it if only is None or d.name in only), key=lambda d: d.name)
        except OSError as exc:
            self._warn(rel, "cannot list directory: %s" % (exc.strerror or exc))
            raise _Unreadable() from None

        entries: List[Dict] = []
        for de in children:
            name = de.name
            child_abs = os.path.join(abs_path, name)
            child_rel = join_rel(rel, name)
            try:
                st = de.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue  # vanished between listing and stat
            except OSError as exc:
                self._warn(child_rel, "cannot stat: %s" % (exc.strerror or exc))
                continue
            etype = type_from_mode(st.st_mode)
            if etype is None:
                self._warn(child_rel, "unsupported file type")
                continue
            is_dir = etype == TYPE_DIR
            if self.excluder.is_excluded(child_rel, is_dir):
                self.stats.excluded += 1
                continue
            if is_dir and (st.st_dev, st.st_ino) == self.repo_key:
                self.stats.excluded += 1
                continue

            entry = entry_from_stat(name, st, etype)
            if self.opt.xattrs:
                xattrs = read_xattrs(child_abs)
                if xattrs:
                    entry["xattrs"] = encode_xattrs(xattrs)
            prev = prev_entries.get(name)

            if etype == TYPE_FILE:
                if not self._backup_file(child_abs, child_rel, st, entry, prev):
                    continue
            elif is_dir:
                self.stats.dirs += 1
                reason = self._nodescend_reason(child_abs, st)
                prev_sub = prev.get("subtree") if prev and prev.get("type") == TYPE_DIR else None
                if reason == "cachedir":
                    # Keep only the tag itself, so the restored directory stays marked.
                    entry["nodescend"] = reason
                    entry["subtree"] = self._backup_dir(child_abs, child_rel, prev_sub,
                                                        only=frozenset({"CACHEDIR.TAG"}))
                elif reason:
                    entry["nodescend"] = reason
                    entry["subtree"] = self._empty()
                else:
                    try:
                        entry["subtree"] = self._backup_dir(child_abs, child_rel, prev_sub)
                    except _Unreadable:
                        entry["nodescend"] = "unreadable"
                        entry["subtree"] = self._empty()
            elif etype == TYPE_SYMLINK:
                try:
                    entry["target"] = os.readlink(child_abs)
                except OSError as exc:
                    self._warn(child_rel, "cannot read symlink: %s" % (exc.strerror or exc))
                    continue
                self.stats.symlinks += 1
            else:
                self.stats.specials += 1
            entries.append(entry)
            if self.progress is not None and etype != TYPE_FILE:
                self.progress.update(0, 0, child_rel)
        return self._store_tree(entries)

    def _nodescend_reason(self, abs_path: str, st) -> Optional[str]:
        if abs_path in self.virtual:
            return "virtual-fs"
        if self.opt.one_file_system and st.st_dev != self.root_dev:
            return "other-fs"
        if self.opt.exclude_caches and is_cachedir(abs_path):
            self.stats.excluded += 1
            return "cachedir"
        return None

    def _backup_file(self, abs_path: str, rel: str, st, entry: Dict, prev: Optional[Dict]) -> bool:
        size = st.st_size
        self.stats.files += 1
        self.stats.bytes_total += size
        key = entry.get("hardlink")
        if key and key in self.hardlinks:
            entry["chunks"] = list(self.hardlinks[key])
            if self.progress is not None:
                self.progress.update(size, 1, rel)
            return True

        if (prev is not None and not self.opt.force_full and prev.get("type") == TYPE_FILE
                and prev.get("size") == size and prev.get("mtime_ns") == st.st_mtime_ns
                and prev.get("ctime_ns") == st.st_ctime_ns and prev.get("inode") == st.st_ino
                and all(self.repo.store.has(c) for c in prev.get("chunks", []))):
            entry["chunks"] = list(prev["chunks"])
            self.stats.bytes_reused += size
            self.stats.files_unchanged += 1
            if key:
                self.hardlinks[key] = entry["chunks"]
            if self.progress is not None:
                self.progress.update(size, 1, rel)
            return True

        fd = self._open(abs_path, rel)
        if fd is None:
            if prev is not None and prev.get("type") == TYPE_FILE and "chunks" in prev:
                entry["chunks"] = list(prev["chunks"])
                entry["size"] = prev.get("size", 0)
                entry["stale"] = True
                return True
            self.stats.files -= 1
            self.stats.bytes_total -= size
            return False

        chunks: List[str] = []
        read = 0
        try:
            with os.fdopen(fd, "rb", buffering=1 << 20) as f:
                while True:
                    buf = f.read(self.chunk_size)
                    if not buf:
                        break
                    oid = hashlib.sha256(buf).hexdigest()
                    self.writer.submit(oid, buf)
                    chunks.append(oid)
                    read += len(buf)
                    if self.progress is not None:
                        self.progress.update(len(buf), 0, rel)
                after = os.fstat(f.fileno())
        except OSError as exc:
            self._warn(rel, "read error: %s" % (exc.strerror or exc))
            self.stats.files -= 1
            self.stats.bytes_total -= size
            return False

        if read != size or after.st_mtime_ns != st.st_mtime_ns:
            self._warn(rel, "file changed while it was being backed up")
            entry["size"] = read
            entry["ctime_ns"] = 0  # force a re-read next time
            self.stats.bytes_total += read - size
        entry["chunks"] = chunks
        self.stats.bytes_read += read
        self.stats.files_changed += 1
        if key:
            self.hardlinks[key] = chunks
        if self.progress is not None:
            self.progress.update(0, 1, rel)
        return True

    def _open(self, abs_path: str, rel: str) -> Optional[int]:
        flags = os.O_RDONLY | O_NOFOLLOW | self._noatime
        try:
            return os.open(abs_path, flags)
        except PermissionError:
            if flags & O_NOATIME:
                try:
                    return os.open(abs_path, flags & ~O_NOATIME)
                except OSError as exc:
                    self._warn(rel, "cannot open: %s" % (exc.strerror or exc))
                    return None
            self._warn(rel, "cannot open: permission denied")
            return None
        except FileNotFoundError:
            self._warn(rel, "vanished before it could be read")
            return None
        except OSError as exc:
            self._warn(rel, "cannot open: %s" % (exc.strerror or exc))
            return None


class _Unreadable(Exception):
    pass
