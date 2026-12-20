"""Bridges to the tar world.

export  Write any snapshot (or a sub-tree) as a standard POSIX/PAX tar
        stream, with xattrs in SCHILY.xattr headers that GNU tar understands.
        You are never locked in: `tar --xattrs --numeric-owner -xpf` restores it.

import  Ingest an existing tar archive as a snapshot. Its main purpose is
        migration: archives made by the original bksys script
        (Linux_backup@YYYY-MM-DD.tar.gz) become first-class, deduplicated
        snapshots, dated from their file names.
"""

from __future__ import annotations

import datetime as _dt
import decimal
import hashlib
import io
import os
import re
import socket
import sys
import tarfile
from typing import Dict, List, Optional

from .errors import BksysError
from .progress import Progress
from .repository import Repository, Snapshot
from .tree import (TYPE_BLK, TYPE_CHR, TYPE_DIR, TYPE_FIFO, TYPE_FILE, TYPE_SYMLINK,
                   decode_xattrs, encode_xattrs)
from .util import now_local

LEGACY_NAME_RE = re.compile(r"Linux_backup@(\d{4})-(\d{1,2})-(\d{1,2})\.tar(?:\.gz)?$")

# What the original script excluded (plus pseudo-filesystems it forgot), so a
# --delete restore of an imported legacy archive cannot wipe /home or /proc.
LEGACY_EXCLUDES = ["/proc/*", "/sys/*", "/dev/*", "/tmp/*", "/home/*", "/lost+found",
                   "/media/*", "/mnt/*", "/run/*"]

XATTR_PREFIX = "SCHILY.xattr."


class _ChunkReader(io.RawIOBase):
    """A file-like view over a list of chunk ids (used by tarfile.addfile)."""

    def __init__(self, repo: Repository, chunks: List[str], progress: Optional[Progress] = None):
        self.repo = repo
        self.chunks = list(chunks)
        self.buf = b""
        self.progress = progress

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        while not self.buf and self.chunks:
            self.buf = self.repo.store.get(self.chunks.pop(0))
        if not self.buf:
            return 0
        n = min(len(b), len(self.buf))
        b[:n] = self.buf[:n]
        self.buf = self.buf[n:]
        if self.progress is not None:
            self.progress.update(n)
        return n


def _tar_mode(path: str, compression: Optional[str], stream: bool) -> str:
    if compression is None:
        lower = path.lower()
        if lower.endswith((".tar.gz", ".tgz")):
            compression = "gz"
        elif lower.endswith((".tar.xz", ".txz")):
            compression = "xz"
        elif lower.endswith((".tar.bz2", ".tbz2")):
            compression = "bz2"
        else:
            compression = ""
    sep = "|" if stream else ":"
    return "w" + sep + compression if compression else "w" + sep


def export_tar(repo: Repository, snap: Snapshot, out: str, path: str = "/",
               compression: Optional[str] = None, progress: Optional[Progress] = None) -> int:
    sub = "/" + path.strip("/") if path.strip("/") else "/"
    start = repo.lookup(snap.tree, sub)
    if start is None:
        raise BksysError("%s does not exist in snapshot %s" % (sub, snap.id))
    to_stdout = out == "-"
    mode = _tar_mode(out, compression, stream=to_stdout)
    kwargs = dict(format=tarfile.PAX_FORMAT, encoding="utf-8", errors="surrogateescape")
    if to_stdout:
        raw = None
        tf = tarfile.open(fileobj=sys.stdout.buffer, mode=mode, **kwargs)
    else:
        # The archive holds private files too, so it is created owner-only (0600).
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        raw = os.fdopen(fd, "wb")
        tf = tarfile.open(fileobj=raw, mode=mode, **kwargs)
    count = 0
    links: Dict[str, str] = {}
    try:
        if start["type"] == TYPE_DIR:
            items = repo.walk(start["subtree"], sub)
            if sub != "/":
                items = _chain([(sub, start)], items)
        else:
            items = [(sub, start)]
        for p, e in items:
            ti = _tarinfo(p, e, links)
            if ti is None:
                continue
            if ti.type == tarfile.REGTYPE:
                # BufferedReader turns short reads into the exact-size reads tarfile expects.
                reader = io.BufferedReader(_ChunkReader(repo, e.get("chunks", []), progress), 1 << 20)
                tf.addfile(ti, reader)
            else:
                tf.addfile(ti)
            count += 1
    finally:
        tf.close()
        if raw is not None:
            raw.close()
        if progress is not None:
            progress.finish()
    return count


def _chain(*iterables):
    for it in iterables:
        yield from it


def _tarinfo(path: str, e: Dict, links: Dict[str, str]) -> Optional[tarfile.TarInfo]:
    name = path.lstrip("/")
    ti = tarfile.TarInfo(name)
    ti.mode = e.get("mode", 0o644)
    ti.uid = e.get("uid", 0)
    ti.gid = e.get("gid", 0)
    mtime_ns = e.get("mtime_ns", 0)
    sec, frac = divmod(mtime_ns, 1_000_000_000)
    if frac:
        # A float would lose the nanoseconds; an explicit PAX record keeps them exactly.
        ti.mtime = mtime_ns / 1e9
        ti.pax_headers["mtime"] = "%d.%09d" % (sec, frac)
    else:
        ti.mtime = sec
    for k, v in decode_xattrs(e).items():
        ti.pax_headers[XATTR_PREFIX + k] = v.decode("utf-8", "surrogateescape")
    t = e["type"]
    if t == TYPE_FILE:
        key = e.get("hardlink")
        if key and key in links:
            ti.type = tarfile.LNKTYPE
            ti.linkname = links[key]
            ti.size = 0
            return ti
        if key:
            links[key] = name
        ti.type = tarfile.REGTYPE
        ti.size = e.get("size", 0)
    elif t == TYPE_DIR:
        ti.type = tarfile.DIRTYPE
    elif t == TYPE_SYMLINK:
        ti.type = tarfile.SYMTYPE
        ti.linkname = e["target"]
    elif t in (TYPE_CHR, TYPE_BLK):
        ti.type = tarfile.CHRTYPE if t == TYPE_CHR else tarfile.BLKTYPE
        ti.devmajor = os.major(e.get("rdev", 0))
        ti.devminor = os.minor(e.get("rdev", 0))
    elif t == TYPE_FIFO:
        ti.type = tarfile.FIFOTYPE
    else:  # sockets cannot be archived
        return None
    return ti


# ------------------------------------------------------------------ import
class _Node:
    __slots__ = ("entry", "children")

    def __init__(self, entry: Optional[Dict] = None):
        self.entry = entry
        self.children: Dict[str, "_Node"] = {}


def _split(name: str) -> List[str]:
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise BksysError("archive member %r escapes the archive root" % name)
    return parts


def _mtime_ns(m: tarfile.TarInfo) -> int:
    """Exact nanosecond mtime, reading the PAX record as a decimal string when present."""
    raw = m.pax_headers.get("mtime")
    if raw:
        try:
            return int(decimal.Decimal(raw) * 1_000_000_000)
        except decimal.InvalidOperation:
            pass
    return int(round(float(m.mtime) * 1_000_000_000))


def legacy_date(path: str) -> Optional[_dt.datetime]:
    m = LEGACY_NAME_RE.search(os.path.basename(path))
    if not m:
        return None
    return _dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).astimezone()


def import_tar(repo: Repository, tar_path: str, set_name: str = "system",
               hostname: Optional[str] = None, when: Optional[_dt.datetime] = None,
               tags: Optional[List[str]] = None, excludes: Optional[List[str]] = None,
               source: str = "/", progress: Optional[Progress] = None) -> Snapshot:
    is_legacy = legacy_date(tar_path) is not None
    when = when or legacy_date(tar_path) or _dt.datetime.fromtimestamp(os.stat(tar_path).st_mtime).astimezone()
    if excludes is None:
        excludes = list(LEGACY_EXCLUDES) if is_legacy else []
    root = _Node({"type": TYPE_DIR, "mode": 0o755, "uid": 0, "gid": 0, "mtime_ns": 0})
    stats = {"files": 0, "dirs": 0, "symlinks": 0, "specials": 0, "bytes_total": 0,
             "new_chunks": 0, "new_chunk_bytes_stored": 0, "errors": 0}
    chunk_size = repo.chunk_size
    hardlink_targets: Dict[str, _Node] = {}

    def ensure_dir(parts: List[str]) -> _Node:
        node = root
        for part in parts:
            nxt = node.children.get(part)
            if nxt is None:
                nxt = _Node({"name": part, "type": TYPE_DIR, "mode": 0o755, "uid": 0, "gid": 0,
                             "mtime_ns": 0})
                node.children[part] = nxt
            node = nxt
        return node

    started = now_local()
    with tarfile.open(tar_path, "r|*", errors="surrogateescape") as tf:
        for m in tf:
            parts = _split(m.name)
            meta = {"mode": m.mode & 0o7777, "uid": m.uid, "gid": m.gid, "mtime_ns": _mtime_ns(m)}
            xattrs = {k[len(XATTR_PREFIX):]: v.encode("utf-8", "surrogateescape")
                      for k, v in m.pax_headers.items() if k.startswith(XATTR_PREFIX)}
            if xattrs:
                meta["xattrs"] = encode_xattrs(xattrs)
            if not parts:
                if m.isdir():
                    root.entry.update(meta)
                continue
            parent = ensure_dir(parts[:-1])
            name = parts[-1]
            if m.isdir():
                node = ensure_dir(parts)
                node.entry.update(meta)
                node.entry["type"] = TYPE_DIR
                continue
            entry = dict(meta, name=name)
            if m.isreg():
                entry["type"] = TYPE_FILE
                chunks = []
                f = tf.extractfile(m)
                read = 0
                while True:
                    buf = f.read(chunk_size)
                    if not buf:
                        break
                    put = repo.store.put(buf)
                    if put.new:
                        stats["new_chunks"] += 1
                        stats["new_chunk_bytes_stored"] += put.stored_bytes
                    chunks.append(put.oid)
                    read += len(buf)
                    if progress is not None:
                        progress.update(len(buf), 0, m.name)
                entry["size"] = read
                entry["chunks"] = chunks
                stats["files"] += 1
                stats["bytes_total"] += read
                node = _Node(entry)
                parent.children[name] = node
                hardlink_targets["/".join(parts)] = node
                if progress is not None:
                    progress.update(0, 1)
                continue
            if m.islnk():
                target = hardlink_targets.get("/".join(_split(m.linkname)))
                if target is None:
                    stats["errors"] += 1
                    continue
                key = "tar:" + "/".join(_split(m.linkname))
                target.entry["hardlink"] = key
                # Hard links share one inode, so they share its metadata too (GNU tar
                # only writes xattrs on the first member).
                for k in ("mode", "uid", "gid", "mtime_ns", "xattrs"):
                    if k in target.entry:
                        entry[k] = target.entry[k]
                entry.update(type=TYPE_FILE, size=target.entry["size"],
                             chunks=list(target.entry["chunks"]), hardlink=key)
                stats["files"] += 1
                stats["bytes_total"] += entry["size"]
            elif m.issym():
                entry.update(type=TYPE_SYMLINK, target=m.linkname)
                stats["symlinks"] += 1
            elif m.ischr() or m.isblk():
                entry.update(type=TYPE_CHR if m.ischr() else TYPE_BLK,
                             rdev=os.makedev(m.devmajor, m.devminor))
                stats["specials"] += 1
            elif m.isfifo():
                entry["type"] = TYPE_FIFO
                stats["specials"] += 1
            else:
                stats["errors"] += 1
                continue
            parent.children[name] = _Node(entry)

    def build(node: _Node) -> str:
        entries = []
        for name, child in node.children.items():
            e = dict(child.entry)
            e["name"] = name
            if e["type"] == TYPE_DIR:
                e["subtree"] = build(child)
                stats["dirs"] += 1
            entries.append(e)
        return repo.save_tree(entries)[0]

    tree = build(root)
    if progress is not None:
        progress.finish()
    root_meta = {k: v for k, v in root.entry.items() if k not in ("name",)}
    stats["duration"] = round((now_local() - started).total_seconds(), 3)
    os.sync()
    snap = Snapshot(
        id=Snapshot.new_id(when),
        time=when.isoformat(timespec="seconds"),
        hostname=hostname or socket.gethostname(),
        source=source,
        tree=tree,
        set=set_name,
        tags=sorted(set((tags or []) + ["imported"] + (["legacy"] if is_legacy else []))),
        excludes=excludes,
        options={"imported_from": os.path.basename(tar_path)},
        stats=stats,
        root=root_meta,
    )
    repo.save_snapshot(snap)
    return snap


def sha256_file(path: str) -> str:  # small helper used by tests and docs
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()
