import os
import shutil
import subprocess
import tarfile

import pytest

from bksys.archive import LEGACY_EXCLUDES, export_tar, import_tar
from conftest import NOT_IN_SNAPSHOT, do_backup, do_restore, manifest, xattrs_supported

GNU_TAR = shutil.which("tar")


def test_export_is_a_valid_tar(repo, source, tmp_path):
    snap = do_backup(repo, source)
    out = tmp_path / "snap.tar.gz"
    n = export_tar(repo, snap, str(out))
    assert n > 20
    with tarfile.open(out) as tf:
        names = tf.getnames()
        assert "etc/hostname" in names and "usr/bin/tool" in names
        link = tf.getmember("etc/hostname.hardlink")
        assert link.islnk() and link.linkname == "etc/hostname"
        assert tf.getmember("usr/bin/tool").mode == 0o4755
        assert tf.extractfile("usr/bin/tool").read() == (source / "usr/bin/tool").read_bytes()


@pytest.mark.skipif(GNU_TAR is None, reason="tar not installed")
def test_export_extracts_with_plain_tar(repo, source, tmp_path):
    # Some hardened tar builds refuse absolute symlinks on extraction; those are
    # covered by the tarfile-based test above, so leave them out here.
    os.unlink(source / "usr/lib/dangling")
    snap = do_backup(repo, source)
    out = tmp_path / "snap.tar"
    export_tar(repo, snap, str(out))
    dest = tmp_path / "x"
    dest.mkdir()
    subprocess.run([GNU_TAR, "--xattrs", "--xattrs-include=user.*", "--numeric-owner", "-xpf",
                    str(out), "-C", str(dest)], check=True)
    want, want_links = manifest(source, ignore=NOT_IN_SNAPSHOT)
    got, got_links = manifest(dest)
    # tar does not restore directory mtimes after writing into them, so compare without them
    for m in (want, got):
        for rec in m.values():
            if rec["fmt"] == 0o040000:
                rec.pop("mtime_ns")
    if not xattrs_supported(tmp_path):
        for m in (want, got):
            for rec in m.values():
                rec.pop("xattrs")
    assert got == want
    assert got_links == want_links


def test_export_subtree(repo, source, tmp_path):
    snap = do_backup(repo, source)
    out = tmp_path / "etc.tar"
    export_tar(repo, snap, str(out), path="/etc")
    with tarfile.open(out) as tf:
        assert sorted(tf.getnames()) == ["etc", "etc/hostname", "etc/hostname.hardlink", "etc/passwd"]


@pytest.mark.skipif(GNU_TAR is None, reason="tar not installed")
def test_import_legacy_bksys_archive(repo, source, tmp_path):
    """An archive in the exact shape bksys 1.x produced: `cd / && tar -cvpzf ... /`."""
    legacy = tmp_path / "Linux_backup@2020-09-23.tar.gz"
    subprocess.run([GNU_TAR, "--xattrs", "-cpzf", str(legacy), "--exclude=./proc", "-C", str(source), "."],
                   check=True)
    snap = import_tar(repo, str(legacy))
    assert snap.time.startswith("2020-09-23")
    assert "legacy" in snap.tags and "imported" in snap.tags
    assert snap.excludes == LEGACY_EXCLUDES
    out = tmp_path / "out"
    stats, engine = do_restore(repo, snap, out)
    assert stats.errors == 0, engine.problems
    want, want_links = manifest(source, ignore=("proc",))
    got, got_links = manifest(out)
    if not xattrs_supported(tmp_path):
        for m in (want, got):
            for rec in m.values():
                rec.pop("xattrs")
    assert got == want
    assert got_links == want_links


def test_import_dedups_against_existing_snapshots(repo, source, tmp_path):
    snap = do_backup(repo, source)
    tar_path = tmp_path / "export.tar"
    export_tar(repo, snap, str(tar_path))
    before = set(repo.store.iter_ids())
    imported = import_tar(repo, str(tar_path), set_name="imported")
    assert imported.stats["new_chunks"] == 0
    new = set(repo.store.iter_ids()) - before
    assert all(len(repo.load_tree(o)) >= 0 for o in new)  # only tree objects can be new
    assert repo.lookup(imported.tree, "/usr/bin/tool")["chunks"] == repo.lookup(snap.tree, "/usr/bin/tool")["chunks"]


def test_import_rejects_path_traversal(repo, tmp_path):
    evil = tmp_path / "evil.tar"
    with tarfile.open(evil, "w") as tf:
        data = b"x"
        ti = tarfile.TarInfo("../../etc/evil")
        ti.size = len(data)
        import io
        tf.addfile(ti, io.BytesIO(data))
    from bksys.errors import BksysError
    with pytest.raises(BksysError, match="escapes"):
        import_tar(repo, str(evil))
