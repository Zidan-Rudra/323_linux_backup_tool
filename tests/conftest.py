import hashlib
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bksys.backup import BackupEngine, BackupOptions  # noqa: E402
from bksys.repository import Repository  # noqa: E402
from bksys.restore import RestoreEngine, RestoreOptions  # noqa: E402

CHUNK = 64 * 1024
IS_ROOT = os.geteuid() == 0
NON_UTF8 = os.fsdecode(b"caf\xe9-latin1.txt")
# Paths in build_source() that a default backup leaves out (/proc/* and the cache dir's contents).
NOT_IN_SNAPSHOT = ("proc/cpuinfo", "cache/blob")


def xattrs_supported(path) -> bool:
    probe = os.path.join(str(path), ".xattr-probe")
    with open(probe, "w"):
        pass
    try:
        os.setxattr(probe, "user.probe", b"1")
        return True
    except OSError:
        return False
    finally:
        os.unlink(probe)


def write(path: Path, data, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode()
    path.write_bytes(data)
    if mode is not None:
        os.chmod(path, mode)
    return path


def build_source(root: Path) -> Path:
    """A small tree exercising every feature the engines must handle."""
    rnd = os.urandom
    write(root / "etc/hostname", "box\n")
    write(root / "etc/passwd", "root:x:0:0:root:/root:/bin/bash\n" * 50)
    os.link(root / "etc/hostname", root / "etc/hostname.hardlink")
    write(root / "usr/bin/tool", rnd(5 * CHUNK + 1234), mode=0o4755)
    os.symlink("tool", root / "usr/bin/tool-link")
    (root / "usr/lib").mkdir(parents=True)
    os.symlink("/nonexistent/target", root / "usr/lib/dangling")
    write(root / "var/empty", b"")
    sparse = root / "var/sparse.img"
    with open(sparse, "wb") as f:
        f.truncate(16 * CHUNK)
        f.seek(16 * CHUNK)
        f.write(b"tail")
    os.mkfifo(root / "var/pipe")
    blob = rnd(3 * CHUNK)
    write(root / "data/dup1.bin", blob)
    write(root / "data/dup2.bin", blob)
    write(root / "data" / NON_UTF8, "latin-1 name\n")
    write(root / "data/line\nbreak.txt", "newline in name\n")
    write(root / "deep/a/b/c/d/e/f.txt", "deep\n")
    (root / "emptydir").mkdir()
    write(root / "private/secret", "s3cret\n", mode=0o600)
    os.chmod(root / "private", 0o750)
    write(root / "proc/cpuinfo", "should be excluded\n")
    write(root / "cache/CACHEDIR.TAG", b"Signature: 8a477f597d28d172789f06886806bc55\n")
    write(root / "cache/blob", rnd(1000))
    if xattrs_supported(root):
        os.setxattr(root / "etc/hostname", "user.comment", b"hello \x00 binary")
    if IS_ROOT:
        os.chown(root / "etc/passwd", 1234, 5678)
        os.chown(root / "usr/bin/tool-link", 4321, 8765, follow_symlinks=False)
        os.chmod(root / "usr/bin/tool", 0o4755)  # chown cleared nothing here, but be explicit
    return root


def sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def manifest(root, ignore=()):
    """Describe a directory tree so two trees can be compared exactly."""
    root = str(root)
    out = {}
    inodes = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(dirnames + filenames):
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, root)
            if any(rel == i or rel.startswith(i + "/") for i in ignore):
                continue
            st = os.lstat(p)
            rec = {"fmt": stat.S_IFMT(st.st_mode), "mode": stat.S_IMODE(st.st_mode),
                   "uid": st.st_uid, "gid": st.st_gid, "mtime_ns": st.st_mtime_ns}
            if stat.S_ISREG(st.st_mode):
                rec["size"] = st.st_size
                rec["sha"] = sha256(p)
                if st.st_nlink > 1:
                    inodes.setdefault(st.st_ino, []).append(rel)
            elif stat.S_ISLNK(st.st_mode):
                rec["target"] = os.readlink(p)
            try:
                rec["xattrs"] = {k: os.getxattr(p, k, follow_symlinks=False)
                                 for k in os.listxattr(p, follow_symlinks=False) if k.startswith("user.")}
            except OSError:
                rec["xattrs"] = {}
            out[rel] = rec
    groups = sorted(sorted(g) for g in inodes.values() if len(g) > 1)
    return out, groups


@pytest.fixture
def repo(tmp_path) -> Repository:
    return Repository.init(str(tmp_path / "repo"), chunk_size=CHUNK, recovery_tool=False)


@pytest.fixture
def source(tmp_path) -> Path:
    return build_source(tmp_path / "src")


def do_backup(repo, src, **kw):
    kw.setdefault("excludes", ["/proc/*"])
    kw.setdefault("capture_sysinfo", False)
    kw.setdefault("threads", 2)
    return BackupEngine(repo, BackupOptions(source=str(src), **kw)).run()


def do_restore(repo, snap, target, **kw):
    engine = RestoreEngine(repo, snap, RestoreOptions(target=str(target), **kw))
    stats = engine.run()
    return stats, engine
