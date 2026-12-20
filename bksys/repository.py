"""The on-disk repository: config, objects, snapshots, lock and recovery tool.

    <repo>/
      config.json      format marker, repository id, chunk size, compression
      objects/xx/...   content-addressed objects (see store.py)
      snapshots/*.json one small JSON document per snapshot
      tmp/             scratch space for atomic writes
      lock             flock(2) target (see lock.py)
      bksys.pyz        self-contained copy of this tool, for live-USB recovery
      README.txt       how to restore without installing anything
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shutil
import socket
import tempfile
import uuid
import zipapp
import zipfile
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple

from . import __version__
from .errors import RepositoryError, SnapshotNotFound
from .lock import RepoLock
from .store import CODECS, ObjectStore
from .tree import TYPE_DIR, decode_tree, encode_tree
from .util import atomic_write, canonical_json, join_rel, now_local, parse_iso, random_hex

REPO_FORMAT = "bksys-repo"
REPO_VERSION = 1
DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024
MIN_CHUNK_SIZE = 4096

RECOVERY_README = """\
This directory is a bksys-ng backup repository.

You do not need bksys installed to restore from it: the tool itself is stored
here as bksys.pyz and needs only Python 3.8+ (present on Ubuntu, Debian,
Fedora and Arch live USB images).

  # list snapshots
  python3 {repo}/bksys.pyz -R {repo} snapshots

  # restore the newest snapshot onto a root filesystem mounted at /mnt
  sudo python3 {repo}/bksys.pyz -R {repo} restore latest --target /mnt --delete

See docs/RECOVERY.md in the bksys-ng source for the full bare-metal guide
(chroot, reinstalling the boot loader, fixing /etc/fstab UUIDs).
"""


@dataclass
class Snapshot:
    id: str
    time: str
    hostname: str
    source: str
    tree: str
    set: str = "system"
    parent: Optional[str] = None
    tags: List[str] = field(default_factory=list)
    excludes: List[str] = field(default_factory=list)
    options: Dict = field(default_factory=dict)
    stats: Dict = field(default_factory=dict)
    sysinfo: Optional[str] = None
    root: Dict = field(default_factory=dict)
    tool_version: str = __version__
    warnings: List[str] = field(default_factory=list)

    @property
    def datetime(self) -> _dt.datetime:
        return parse_iso(self.time)

    @property
    def short_id(self) -> str:
        return self.id

    def to_dict(self) -> Dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict) -> "Snapshot":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in d.items() if k in known})

    @staticmethod
    def new_id(when: _dt.datetime) -> str:
        return when.strftime("%Y%m%d-%H%M%S-") + random_hex(2)


_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_LATEST_N_RE = re.compile(r"^(latest|last)~(\d+)$")


class Repository:
    def __init__(self, path: str, meta: Dict):
        self.path = os.path.abspath(path)
        self.meta = meta
        self.chunk_size = int(meta["chunk_size"])
        self.store = ObjectStore(
            os.path.join(self.path, "objects"),
            os.path.join(self.path, "tmp"),
            meta.get("compression", "zlib"),
            int(meta.get("compression_level", 6)),
        )
        self._tree_cache: "OrderedDict[str, List[Dict]]" = OrderedDict()
        self._tree_cache_max = 8192

    # ---------------------------------------------------------- lifecycle
    @classmethod
    def init(cls, path: str, compression: str = "zlib", level: int = 6,
             chunk_size: int = DEFAULT_CHUNK_SIZE, recovery_tool: bool = True) -> "Repository":
        path = os.path.abspath(path)
        if os.path.exists(os.path.join(path, "config.json")):
            raise RepositoryError("a repository already exists at %s" % path)
        if os.path.isdir(path) and os.listdir(path):
            raise RepositoryError("%s exists and is not empty; refusing to initialise a repository there" % path)
        if chunk_size < MIN_CHUNK_SIZE:
            raise RepositoryError("chunk size must be at least %d bytes" % MIN_CHUNK_SIZE)
        if compression not in CODECS:
            raise RepositoryError("compression must be one of: %s" % ", ".join(CODECS))
        # A system backup contains every secret on the machine (/etc/shadow, SSH host
        # keys, ...). Only the owner may enter the repository, whatever the umask says.
        os.makedirs(path, mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)
        for sub in ("objects", "snapshots", "tmp"):
            os.makedirs(os.path.join(path, sub), exist_ok=True)
        for i in range(256):
            os.makedirs(os.path.join(path, "objects", "%02x" % i), exist_ok=True)
        meta = {
            "format": REPO_FORMAT,
            "version": REPO_VERSION,
            "id": str(uuid.uuid4()),
            "created": now_local().isoformat(timespec="seconds"),
            "chunk_size": int(chunk_size),
            "compression": compression,
            "compression_level": int(level),
            "created_by": "bksys-ng %s" % __version__,
        }
        atomic_write(os.path.join(path, "config.json"), json.dumps(meta, indent=2).encode() + b"\n")
        repo = cls(path, meta)
        repo._write_readme()
        if recovery_tool:
            repo.write_recovery_tool()
        return repo

    @classmethod
    def open(cls, path: str) -> "Repository":
        path = os.path.abspath(path)
        cfg = os.path.join(path, "config.json")
        try:
            with open(cfg, encoding="utf-8") as f:
                meta = json.load(f)
        except FileNotFoundError:
            raise RepositoryError(
                "no repository at %s (create one with 'bksys init')" % path) from None
        except (OSError, ValueError) as exc:
            raise RepositoryError("cannot read %s: %s" % (cfg, exc)) from None
        if meta.get("format") != REPO_FORMAT:
            raise RepositoryError("%s is not a bksys-ng repository" % path)
        if int(meta.get("version", 0)) > REPO_VERSION:
            raise RepositoryError(
                "repository format v%s is newer than this tool supports (v%d); upgrade bksys"
                % (meta.get("version"), REPO_VERSION))
        return cls(path, meta)

    def lock(self, exclusive: bool, wait: float = 0.0) -> RepoLock:
        return RepoLock(self.path, exclusive, wait)

    def clean_tmp(self) -> int:
        """Remove leftovers of interrupted writes. Call only under an exclusive lock."""
        removed = 0
        tmp = os.path.join(self.path, "tmp")
        for name in os.listdir(tmp):
            try:
                os.unlink(os.path.join(tmp, name))
                removed += 1
            except IsADirectoryError:
                shutil.rmtree(os.path.join(tmp, name), ignore_errors=True)
            except OSError:
                pass
        return removed

    # ---------------------------------------------------------- snapshots
    @property
    def snapshot_dir(self) -> str:
        return os.path.join(self.path, "snapshots")

    def list_snapshots(self) -> List[Snapshot]:
        snaps = []
        for name in os.listdir(self.snapshot_dir):
            if not name.endswith(".json") or name.startswith("."):
                continue
            snaps.append(self.load_snapshot(name[:-5]))
        snaps.sort(key=lambda s: (s.datetime, s.id))
        return snaps

    def load_snapshot(self, snap_id: str) -> Snapshot:
        path = os.path.join(self.snapshot_dir, snap_id + ".json")
        try:
            with open(path, encoding="utf-8") as f:
                return Snapshot.from_dict(json.load(f))
        except FileNotFoundError:
            raise SnapshotNotFound("snapshot %s not found" % snap_id) from None
        except (ValueError, TypeError) as exc:
            raise RepositoryError("snapshot file %s is damaged: %s" % (path, exc)) from None

    def save_snapshot(self, snap: Snapshot) -> None:
        data = json.dumps(snap.to_dict(), indent=2, sort_keys=True, ensure_ascii=True).encode()
        atomic_write(os.path.join(self.snapshot_dir, snap.id + ".json"), data + b"\n", mode=0o600)

    def permission_problems(self) -> List[str]:
        """Warn when people other than the owner can read the backed-up data."""
        try:
            mode = os.stat(self.path).st_mode & 0o777
        except OSError:
            return []
        if mode & 0o077:
            return ["repository %s is open to other users (mode %o): anyone on this machine can read "
                    "backed-up files such as /etc/shadow. Fix it with: chmod 700 %s"
                    % (self.path, mode, self.path)]
        return []

    def delete_snapshot(self, snap_id: str) -> None:
        os.unlink(os.path.join(self.snapshot_dir, snap_id + ".json"))

    def resolve(self, selector: str, set_name: Optional[str] = None) -> Snapshot:
        """Turn 'latest', 'latest~2', 'oldest', an id prefix or a YYYY-MM-DD date into a snapshot."""
        snaps = self.list_snapshots()
        if set_name:
            snaps = [s for s in snaps if s.set == set_name]
        if not snaps:
            raise SnapshotNotFound("the repository has no snapshots%s" %
                                   (" in set '%s'" % set_name if set_name else ""))
        sel = selector.strip()
        if sel in ("latest", "last", "newest"):
            return snaps[-1]
        if sel in ("oldest", "first"):
            return snaps[0]
        m = _LATEST_N_RE.match(sel)
        if m:
            n = int(m.group(2))
            if n >= len(snaps):
                raise SnapshotNotFound("only %d snapshots exist" % len(snaps))
            return snaps[-1 - n]
        m = _DATE_RE.match(sel)
        if m:
            day = _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            on_day = [s for s in snaps if s.datetime.astimezone().date() == day]
            if not on_day:
                raise SnapshotNotFound("no snapshot was taken on %s" % day.isoformat())
            return on_day[-1]
        matches = [s for s in snaps if s.id == sel] or [s for s in snaps if s.id.startswith(sel)]
        if not matches:
            raise SnapshotNotFound("no snapshot matches %r" % selector)
        if len(matches) > 1:
            raise SnapshotNotFound("%r is ambiguous: %s" % (selector, ", ".join(s.id for s in matches[:5])))
        return matches[0]

    def latest(self, set_name: Optional[str] = None, source: Optional[str] = None,
               hostname: Optional[str] = None) -> Optional[Snapshot]:
        hostname = hostname or socket.gethostname()
        best = None
        for s in self.list_snapshots():
            if set_name is not None and s.set != set_name:
                continue
            if source is not None and s.source != source:
                continue
            if s.hostname != hostname:
                continue
            best = s
        return best

    # ---------------------------------------------------------- trees
    def load_tree(self, oid: str) -> List[Dict]:
        cached = self._tree_cache.get(oid)
        if cached is not None:
            self._tree_cache.move_to_end(oid)
            return cached
        try:
            entries = decode_tree(self.store.get(oid))
        except (ValueError, KeyError) as exc:
            raise RepositoryError("tree object %s cannot be decoded: %s" % (oid, exc)) from None
        self._tree_cache[oid] = entries
        if len(self._tree_cache) > self._tree_cache_max:
            self._tree_cache.popitem(last=False)
        return entries

    def save_tree(self, entries: List[Dict]) -> Tuple[str, bool, int]:
        result = self.store.put(encode_tree(entries))
        return result.oid, result.new, result.stored_bytes

    def put_json(self, obj) -> str:
        return self.store.put(canonical_json(obj)).oid

    def get_json(self, oid: str):
        return json.loads(self.store.get(oid).decode("ascii"))

    def walk(self, tree_oid: str, path: str = "/") -> Iterator[Tuple[str, Dict]]:
        """Pre-order walk yielding (snapshot path, entry)."""
        for entry in self.load_tree(tree_oid):
            child = join_rel(path, entry["name"])
            yield child, entry
            if entry["type"] == TYPE_DIR and entry.get("subtree"):
                yield from self.walk(entry["subtree"], child)

    def lookup(self, tree_oid: str, path: str) -> Optional[Dict]:
        """Find the entry at a snapshot path. '/' returns a synthetic dir entry."""
        parts = [p for p in path.strip("/").split("/") if p]
        entry = {"name": "", "type": TYPE_DIR, "subtree": tree_oid}
        for part in parts:
            if entry["type"] != TYPE_DIR or not entry.get("subtree"):
                return None
            for child in self.load_tree(entry["subtree"]):
                if child["name"] == part:
                    entry = child
                    break
            else:
                return None
        return entry

    # ---------------------------------------------------------- recovery tool
    def _write_readme(self) -> None:
        atomic_write(os.path.join(self.path, "README.txt"),
                     RECOVERY_README.format(repo=self.path).encode())

    def write_recovery_tool(self) -> bool:
        """Store a runnable copy of bksys in the repository (bksys.pyz).

        A backup is only as good as your ability to restore it. With the tool
        living next to the data, a live USB with python3 is all you need.
        """
        dest = os.path.join(self.path, "bksys.pyz")
        version_file = os.path.join(self.path, "bksys.pyz.version")
        try:
            with open(version_file) as f:
                if f.read().strip() == __version__ and os.path.exists(dest):
                    return False
        except OSError:
            pass
        build_zipapp(dest)
        atomic_write(version_file, (__version__ + "\n").encode())
        return True

    # ---------------------------------------------------------- stats
    def disk_usage(self) -> Tuple[int, int]:
        count = total = 0
        for _oid, size in self.store.iter_with_sizes():
            count += 1
            total += size
        return count, total


def build_zipapp(dest: str) -> None:
    """Package the running bksys into a single executable zip file."""
    pkg_dir = os.path.dirname(os.path.abspath(__file__))
    tmp_out = dest + ".%s.tmp" % random_hex(3)
    if os.path.isfile(os.path.join(pkg_dir, "cli.py")):
        with tempfile.TemporaryDirectory(prefix="bksys-zipapp-") as td:
            shutil.copytree(pkg_dir, os.path.join(td, "bksys"),
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            zipapp.create_archive(td, tmp_out, interpreter="/usr/bin/env python3",
                                  main="bksys.cli:run", compressed=True)
    else:
        # We are running from inside a zipapp already: copy the archive itself.
        archive = os.path.dirname(pkg_dir)
        if not zipfile.is_zipfile(archive):
            raise RepositoryError("cannot locate bksys sources to build the recovery tool")
        shutil.copyfile(archive, tmp_out)
    os.chmod(tmp_out, 0o755)
    os.replace(tmp_out, dest)
