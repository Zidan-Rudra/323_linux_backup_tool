"""The restore engine.

Design goals, each a lesson from the original script's
"please do not use the computer during recovery, otherwise it will crash":

* Atomic replacement. Every file, symlink and device node is written under a
  temporary name in the destination directory and then rename(2)d over the
  old one. Running programs keep their old inode open; nobody ever sees a
  half-written /usr/lib/libc.so.6. This is the same technique dpkg uses.
* Incremental. A file whose size and mtime already match the snapshot is
  left alone (only its metadata is corrected), so rolling back a system that
  is mostly intact takes seconds, not the time to rewrite every byte.
* Exact metadata. Owner, permissions (incl. setuid), xattrs (ACLs, file
  capabilities, SELinux labels), timestamps, hard links, sparse files.
  Order matters: chown clears setuid bits and file capabilities, so we
  chown -> chmod -> setxattr -> utime.
* Safe --delete. Removing files that are not in the snapshot is what makes a
  rollback complete, and also the most dangerous thing a backup tool can do.
  We never delete: paths matched by the snapshot's exclude rules (so /home,
  /proc ... survive a rollback of a system snapshot that excluded them),
  mount points, anything on another filesystem, the repository we are
  restoring from, or the inside of directories the backup could not read.
"""

from __future__ import annotations

import hashlib
import logging
import os
import stat
from dataclasses import asdict, dataclass
from typing import Dict, Optional, Set

from .errors import BksysError, SnapshotNotFound
from .excludes import Excluder
from .progress import Progress
from .repository import Repository, Snapshot
from .tree import (TYPE_BLK, TYPE_CHR, TYPE_DIR, TYPE_FIFO, TYPE_FILE, TYPE_SOCK, TYPE_SYMLINK,
                   decode_xattrs, format_bits)
from .util import join_rel, random_hex, safe_display

log = logging.getLogger("bksys")

TMP_PREFIX = ".bksys-"
TMP_SUFFIX = ".tmp"
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


@dataclass
class RestoreOptions:
    target: str
    path: str = "/"
    delete: bool = False
    dry_run: bool = False
    force: bool = False
    owners: Optional[bool] = None   # None = restore owners only when running as root
    xattrs: bool = True
    sparse: bool = True


@dataclass
class RestoreStats:
    files_written: int = 0
    files_unchanged: int = 0
    bytes_written: int = 0
    dirs: int = 0
    symlinks: int = 0
    specials: int = 0
    hardlinks: int = 0
    deleted: int = 0
    skipped: int = 0
    errors: int = 0

    def to_dict(self) -> Dict:
        return asdict(self)


class RestoreEngine:
    def __init__(self, repo: Repository, snapshot: Snapshot, options: RestoreOptions,
                 progress: Optional[Progress] = None):
        self.repo = repo
        self.snap = snapshot
        self.opt = options
        self.progress = progress
        self.stats = RestoreStats()
        self.excluder = Excluder(snapshot.excludes)
        self.links: Dict[str, str] = {}
        self.owners = os.geteuid() == 0 if options.owners is None else options.owners
        self.zero_chunk = hashlib.sha256(bytes(repo.chunk_size)).hexdigest()
        self._warned: Set[str] = set()
        self.problems = []

    # ------------------------------------------------------------------ api
    def run(self) -> RestoreStats:
        target = os.path.abspath(self.opt.target)
        sub = "/" + self.opt.path.strip("/") if self.opt.path.strip("/") else "/"
        entry = self.repo.lookup(self.snap.tree, sub)
        if entry is None:
            raise SnapshotNotFound("%s does not exist in snapshot %s" % (sub, self.snap.id))
        self.repo_real = os.path.realpath(self.repo.path)
        dest = target if sub == "/" else os.path.join(target, sub.lstrip("/"))
        if self.progress is not None and sub == "/":
            self.progress.total = self.snap.stats.get("bytes_total") or None

        if not self.opt.dry_run:
            os.makedirs(os.path.dirname(dest) if sub != "/" else dest, exist_ok=True)
        try:
            if sub == "/":
                self._restore_dir(entry["subtree"], dest, "/", None)
                if self.snap.root:
                    self._apply_meta(dest, self.snap.root, "/", symlink=False)
            else:
                self._restore_entry(entry, dest, sub)
        finally:
            if self.progress is not None:
                self.progress.finish()
        if not self.opt.dry_run:
            os.sync()
        return self.stats

    # ------------------------------------------------------------ reporting
    def _action(self, verb: str, rel: str) -> None:
        if self.opt.dry_run:
            log.info("would %s %s", verb, safe_display(rel))
        else:
            log.debug("%s %s", verb, safe_display(rel))

    def _error(self, rel: str, exc: BaseException) -> None:
        self.stats.errors += 1
        msg = getattr(exc, "strerror", None) or str(exc)
        text = "%s: %s" % (safe_display(rel), msg)
        self.problems.append(text)
        log.error(text)

    def _warn_once(self, key: str, message: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            log.warning(message)

    # ------------------------------------------------------------ dispatch
    def _restore_dir(self, tree_oid: str, dest_dir: str, rel: str, nodescend: Optional[str]) -> None:
        entries = self.repo.load_tree(tree_oid)
        names = set()
        for e in entries:
            names.add(e["name"])
            child_rel = join_rel(rel, e["name"])
            try:
                self._restore_entry(e, os.path.join(dest_dir, e["name"]), child_rel)
            except (OSError, BksysError) as exc:
                # One bad file (or a corrupt chunk) must not abort a system restore.
                self._error(child_rel, exc)
        if self.opt.delete and not nodescend:
            self._delete_extras(dest_dir, rel, names)

    def _restore_entry(self, e: Dict, dest: str, rel: str) -> None:
        existing = _lstat(dest)
        etype = e["type"]
        if etype == TYPE_DIR:
            self.stats.dirs += 1
            if existing is not None and not stat.S_ISDIR(existing.st_mode):
                self._remove(dest, existing, rel)
                existing = None
            if existing is None:
                self._action("create directory", rel)
                if not self.opt.dry_run:
                    os.mkdir(dest, 0o700)
            if self.progress is not None:
                self.progress.update(0, 0, rel)
            self._restore_dir(e["subtree"], dest, rel, e.get("nodescend"))
            if existing is None and self.opt.dry_run:
                return
            self._apply_meta(dest, e, rel, symlink=False, existing=_lstat(dest))
        elif etype == TYPE_FILE:
            self._restore_file(e, dest, rel, existing)
        elif etype == TYPE_SYMLINK:
            self._restore_symlink(e, dest, rel, existing)
        elif etype in (TYPE_CHR, TYPE_BLK, TYPE_FIFO):
            self._restore_special(e, dest, rel, existing)
        elif etype == TYPE_SOCK:
            self.stats.skipped += 1  # sockets are recreated by the programs that own them
        else:
            self._error(rel, BksysError("unknown entry type %r" % etype))

    # ------------------------------------------------------------ files
    def _restore_file(self, e: Dict, dest: str, rel: str, existing) -> None:
        size = e.get("size", 0)
        key = e.get("hardlink")
        if key and key in self.links:
            first = self.links[key]
            first_st = _lstat(first)
            if existing is not None and first_st is not None and \
                    (existing.st_dev, existing.st_ino) == (first_st.st_dev, first_st.st_ino):
                return
            self._action("hard-link", rel)
            self.stats.hardlinks += 1
            if not self.opt.dry_run:
                if existing is not None and stat.S_ISDIR(existing.st_mode):
                    self._remove(dest, existing, rel)
                tmp = self._tmp_name(dest)
                os.link(first, tmp)
                os.replace(tmp, dest)
            return

        if (existing is not None and stat.S_ISREG(existing.st_mode) and not self.opt.force
                and existing.st_size == size and existing.st_mtime_ns == e.get("mtime_ns")):
            self.stats.files_unchanged += 1
            self._apply_meta(dest, e, rel, symlink=False, existing=existing)
            if key:
                self.links[key] = dest
            if self.progress is not None:
                self.progress.update(size, 1, rel)
            return

        self._action("write", rel)
        self.stats.files_written += 1
        self.stats.bytes_written += size
        if self.opt.dry_run:
            if self.progress is not None:
                self.progress.update(size, 1, rel)
            if key:
                self.links[key] = dest
            return
        if existing is not None and stat.S_ISDIR(existing.st_mode):
            self._remove(dest, existing, rel)
        tmp = self._tmp_name(dest)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                for cid in e.get("chunks", []):
                    if self.opt.sparse and cid == self.zero_chunk:
                        f.seek(self.repo.chunk_size, os.SEEK_CUR)
                        n = self.repo.chunk_size
                    else:
                        data = self.repo.store.get(cid)
                        f.write(data)
                        n = len(data)
                    if self.progress is not None:
                        self.progress.update(n, 0, rel)
                f.truncate(size)
            self._apply_meta(tmp, e, rel, symlink=False)
            os.replace(tmp, dest)
        except BaseException:
            _unlink_quiet(tmp)
            raise
        if key:
            self.links[key] = dest
        if self.progress is not None:
            self.progress.update(0, 1, rel)

    def _restore_symlink(self, e: Dict, dest: str, rel: str, existing) -> None:
        self.stats.symlinks += 1
        target = e["target"]
        if existing is not None and stat.S_ISLNK(existing.st_mode):
            try:
                if os.readlink(dest) == target:
                    self._apply_meta(dest, e, rel, symlink=True, existing=existing)
                    return
            except OSError:
                pass
        self._action("link", rel)
        if self.opt.dry_run:
            return
        if existing is not None and stat.S_ISDIR(existing.st_mode):
            self._remove(dest, existing, rel)
        tmp = self._tmp_name(dest)
        os.symlink(target, tmp)
        try:
            self._apply_meta(tmp, e, rel, symlink=True)
            os.replace(tmp, dest)
        except BaseException:
            _unlink_quiet(tmp)
            raise

    def _restore_special(self, e: Dict, dest: str, rel: str, existing) -> None:
        self.stats.specials += 1
        want = format_bits(e["type"])
        if existing is not None and stat.S_IFMT(existing.st_mode) == want and \
                (e["type"] == TYPE_FIFO or existing.st_rdev == e.get("rdev", 0)):
            self._apply_meta(dest, e, rel, symlink=False, existing=existing)
            return
        self._action("create %s" % e["type"], rel)
        if self.opt.dry_run:
            return
        if existing is not None and stat.S_ISDIR(existing.st_mode):
            self._remove(dest, existing, rel)
        tmp = self._tmp_name(dest)
        try:
            if e["type"] == TYPE_FIFO:
                os.mkfifo(tmp, 0o600)
            else:
                os.mknod(tmp, 0o600 | want, e.get("rdev", 0))
        except PermissionError:
            self.stats.skipped += 1
            self.stats.specials -= 1
            self._warn_once("mknod", "device nodes can only be restored as root; skipping them")
            return
        try:
            self._apply_meta(tmp, e, rel, symlink=False)
            os.replace(tmp, dest)
        except BaseException:
            _unlink_quiet(tmp)
            raise

    # ------------------------------------------------------------ metadata
    def _apply_meta(self, path: str, e: Dict, rel: str, symlink: bool, existing=None) -> None:
        if self.opt.dry_run:
            return
        uid, gid = e.get("uid"), e.get("gid")
        mode = e.get("mode")
        mtime = e.get("mtime_ns")
        if self.owners and uid is not None:
            if existing is None or (existing.st_uid, existing.st_gid) != (uid, gid):
                try:
                    os.chown(path, uid, gid, follow_symlinks=False)
                except PermissionError:
                    self._warn_once("chown", "cannot set file owners (not root); continuing without")
                    self.owners = False
        if not symlink and mode is not None:
            # chmod even if it looks equal: chown above may have cleared setuid bits.
            os.chmod(path, mode)
        if self.opt.xattrs and e.get("xattrs"):
            for name, value in decode_xattrs(e).items():
                try:
                    os.setxattr(path, name, value, follow_symlinks=False)
                except OSError as exc:
                    self._warn_once("xattr:" + name.split(".")[0],
                                    "cannot restore %s.* extended attributes (%s), e.g. on %s"
                                    % (name.split(".")[0], exc.strerror, safe_display(rel)))
        if mtime is not None:
            try:
                os.utime(path, ns=(mtime, mtime), follow_symlinks=False)
            except (OSError, NotImplementedError):
                pass

    # ------------------------------------------------------------ deletion
    def _delete_extras(self, dest_dir: str, rel: str, keep: Set[str]) -> None:
        try:
            listing = os.listdir(dest_dir)
        except FileNotFoundError:
            return
        for name in listing:
            if name in keep:
                continue
            child = os.path.join(dest_dir, name)
            child_rel = join_rel(rel, name)
            st = _lstat(child)
            if st is None:
                continue
            is_dir = stat.S_ISDIR(st.st_mode)
            if name.startswith(TMP_PREFIX) and name.endswith(TMP_SUFFIX):
                pass  # leftovers from an interrupted restore: always safe to remove
            elif self.excluder.is_excluded(child_rel, is_dir):
                continue
            if is_dir and (os.path.ismount(child) or self._contains_repo(child)):
                continue
            try:
                self._remove(child, st, child_rel)
                self.stats.deleted += 1
            except OSError as exc:
                self._error(child_rel, exc)

    def _contains_repo(self, path: str) -> bool:
        real = os.path.realpath(path)
        return self.repo_real == real or self.repo_real.startswith(real.rstrip("/") + "/")

    def _remove(self, path: str, st, rel: str) -> None:
        self._action("delete", rel)
        if self.opt.dry_run:
            return
        if stat.S_ISDIR(st.st_mode):
            if os.path.ismount(path):
                raise BksysError("refusing to replace mount point %s" % safe_display(rel))
            if self._contains_repo(path):
                raise BksysError("refusing to delete %s: it contains the repository" % safe_display(rel))
            _rmtree_same_fs(path, st.st_dev)
        else:
            os.unlink(path)

    @staticmethod
    def _tmp_name(dest: str) -> str:
        return os.path.join(os.path.dirname(dest), "%s%s%s" % (TMP_PREFIX, random_hex(6), TMP_SUFFIX))


def _lstat(path: str):
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except NotADirectoryError:
        return None


def _unlink_quiet(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _rmtree_same_fs(path: str, dev: int) -> None:
    """Like shutil.rmtree, but never descends into another filesystem."""
    with os.scandir(path) as it:
        children = list(it)
    for de in children:
        st = de.stat(follow_symlinks=False)
        if stat.S_ISDIR(st.st_mode):
            if st.st_dev != dev:
                raise BksysError("refusing to delete %s: another filesystem is mounted there" % de.path)
            _rmtree_same_fs(de.path, dev)
        else:
            os.unlink(de.path)
    os.rmdir(path)
