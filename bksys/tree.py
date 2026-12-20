"""Directory trees: the Merkle structure that describes a snapshot.

A *tree* object lists the entries of one directory. Each entry carries its
metadata and either a list of chunk ids (regular files) or the id of another
tree (sub-directories). Because a tree's id is the hash of its encoding, an
unchanged directory produces exactly the same tree id in the next snapshot.
That makes snapshot-to-snapshot diffs and garbage collection skip whole
unchanged sub-trees, the same trick git uses.

Entry fields (absent when not applicable):
    name       file name (str; undecodable bytes kept via surrogateescape)
    type       file | dir | symlink | chardev | blockdev | fifo | socket
    mode       permission bits incl. setuid/setgid/sticky (st_mode & 0o7777)
    uid, gid   numeric owner
    mtime_ns   modification time in nanoseconds
    size       regular files: logical size in bytes
    chunks     regular files: ordered list of chunk object ids
    subtree    directories: tree object id
    target     symlinks: link target
    rdev       device nodes: device number
    xattrs     {name: base64 value}  (ACLs and file capabilities live here)
    hardlink   "dev:ino" for regular files with more than one link
    inode, ctime_ns   change-detection hints used by the next backup
"""

from __future__ import annotations

import base64
import json
import stat
from typing import Dict, List, Optional

TYPE_FILE = "file"
TYPE_DIR = "dir"
TYPE_SYMLINK = "symlink"
TYPE_CHR = "chardev"
TYPE_BLK = "blockdev"
TYPE_FIFO = "fifo"
TYPE_SOCK = "socket"

TREE_VERSION = 1

# Fields that, when different, mean the *content* changed (vs. metadata only).
_CONTENT_FIELDS = ("type", "size", "chunks", "target", "rdev", "subtree")
_META_FIELDS = ("mode", "uid", "gid", "mtime_ns", "xattrs")


def type_from_mode(st_mode: int) -> Optional[str]:
    if stat.S_ISREG(st_mode):
        return TYPE_FILE
    if stat.S_ISDIR(st_mode):
        return TYPE_DIR
    if stat.S_ISLNK(st_mode):
        return TYPE_SYMLINK
    if stat.S_ISCHR(st_mode):
        return TYPE_CHR
    if stat.S_ISBLK(st_mode):
        return TYPE_BLK
    if stat.S_ISFIFO(st_mode):
        return TYPE_FIFO
    if stat.S_ISSOCK(st_mode):
        return TYPE_SOCK
    return None


def format_bits(etype: str) -> int:
    return {
        TYPE_FILE: stat.S_IFREG,
        TYPE_DIR: stat.S_IFDIR,
        TYPE_SYMLINK: stat.S_IFLNK,
        TYPE_CHR: stat.S_IFCHR,
        TYPE_BLK: stat.S_IFBLK,
        TYPE_FIFO: stat.S_IFIFO,
        TYPE_SOCK: stat.S_IFSOCK,
    }[etype]


def entry_from_stat(name: str, st, etype: str) -> Dict:
    entry = {
        "name": name,
        "type": etype,
        "mode": stat.S_IMODE(st.st_mode),
        "uid": st.st_uid,
        "gid": st.st_gid,
        "mtime_ns": st.st_mtime_ns,
        "inode": st.st_ino,
        "ctime_ns": st.st_ctime_ns,
    }
    if etype == TYPE_FILE:
        entry["size"] = st.st_size
        if st.st_nlink > 1:
            entry["hardlink"] = "%d:%d" % (st.st_dev, st.st_ino)
    elif etype in (TYPE_CHR, TYPE_BLK):
        entry["rdev"] = st.st_rdev
    return entry


def encode_xattrs(raw: Dict[str, bytes]) -> Dict[str, str]:
    return {k: base64.b64encode(v).decode("ascii") for k, v in sorted(raw.items())}


def decode_xattrs(entry: Dict) -> Dict[str, bytes]:
    return {k: base64.b64decode(v) for k, v in entry.get("xattrs", {}).items()}


def encode_tree(entries: List[Dict]) -> bytes:
    from .util import canonical_json

    ordered = sorted(entries, key=lambda e: e["name"])
    return canonical_json({"v": TREE_VERSION, "entries": ordered})


def decode_tree(data: bytes) -> List[Dict]:
    doc = json.loads(data.decode("ascii"))
    if doc.get("v") != TREE_VERSION:
        raise ValueError("unsupported tree version %r" % doc.get("v"))
    return doc["entries"]


def content_differs(a: Dict, b: Dict) -> bool:
    return any(a.get(f) != b.get(f) for f in _CONTENT_FIELDS)


def metadata_differs(a: Dict, b: Dict) -> bool:
    return any(a.get(f) != b.get(f) for f in _META_FIELDS)


def mode_string(entry: Dict) -> str:
    """ls -l style permission string, e.g. '-rwsr-xr-x'."""
    return stat.filemode(format_bits(entry["type"]) | entry.get("mode", 0))
