import os
import stat

import pytest

from bksys.errors import BksysError
from conftest import (CHUNK, IS_ROOT, NON_UTF8, NOT_IN_SNAPSHOT, do_backup, do_restore, manifest,
                      write, xattrs_supported)


def test_full_roundtrip_is_exact(repo, source, tmp_path):
    snap = do_backup(repo, source, exclude_caches=True)
    out = tmp_path / "out"
    stats, engine = do_restore(repo, snap, out)
    assert stats.errors == 0, engine.problems
    src_m, src_links = manifest(source, ignore=NOT_IN_SNAPSHOT)
    out_m, out_links = manifest(out)
    assert out_m == src_m
    assert out_links == src_links == [["etc/hostname", "etc/hostname.hardlink"]]


def test_special_entries_preserved(repo, source, tmp_path):
    snap = do_backup(repo, source)
    out = tmp_path / "out"
    do_restore(repo, snap, out)
    assert stat.S_ISFIFO(os.lstat(out / "var/pipe").st_mode)
    assert os.readlink(out / "usr/lib/dangling") == "/nonexistent/target"
    assert (out / "data" / NON_UTF8).read_text() == "latin-1 name\n"
    assert (out / "data/line\nbreak.txt").exists()
    assert (out / "var/empty").stat().st_size == 0
    assert (out / "emptydir").is_dir() and not os.listdir(out / "emptydir")
    assert stat.S_IMODE(os.stat(out / "private").st_mode) == 0o750
    assert stat.S_IMODE(os.stat(out / "usr/bin/tool").st_mode) == 0o4755


def test_excluded_and_cachedir_contents_are_skipped(repo, source):
    snap = do_backup(repo, source, exclude_caches=True)
    assert repo.lookup(snap.tree, "/proc") is not None          # mount point dir kept
    assert repo.lookup(snap.tree, "/proc/cpuinfo") is None       # contents excluded
    cache = repo.lookup(snap.tree, "/cache")
    assert cache["nodescend"] == "cachedir"
    assert [e["name"] for e in repo.load_tree(cache["subtree"])] == ["CACHEDIR.TAG"]


def test_repository_inside_source_is_never_backed_up(tmp_path, source):
    from bksys.repository import Repository
    repo = Repository.init(str(source / "backups" / "repo"), chunk_size=CHUNK, recovery_tool=False)
    snap = do_backup(repo, source)
    assert repo.lookup(snap.tree, "/backups") is not None
    assert repo.lookup(snap.tree, "/backups/repo") is None


def test_unchanged_source_gives_identical_tree_and_reads_nothing(repo, source):
    s1 = do_backup(repo, source)
    objects_before = set(repo.store.iter_ids())
    s2 = do_backup(repo, source)
    assert s2.tree == s1.tree
    assert s2.parent == s1.id
    assert s2.stats["bytes_read"] == 0
    assert s2.stats["new_chunks"] == 0 and s2.stats["new_trees"] == 0
    assert set(repo.store.iter_ids()) == objects_before


def test_incremental_reads_only_changed_files(repo, source):
    s1 = do_backup(repo, source)
    with open(source / "usr/bin/tool", "r+b") as f:     # change one chunk in the middle
        f.seek(2 * CHUNK + 10)
        f.write(b"PATCHED")
    s2 = do_backup(repo, source)
    size = os.path.getsize(source / "usr/bin/tool")
    assert s2.stats["bytes_read"] == size
    assert s2.stats["new_chunks"] == 1                   # dedup: only the patched chunk is new
    assert s2.tree != s1.tree
    assert repo.lookup(s1.tree, "/etc")["subtree"] == repo.lookup(s2.tree, "/etc")["subtree"]


def test_force_full_rereads_everything_but_stores_nothing_new(repo, source):
    s1 = do_backup(repo, source)
    s2 = do_backup(repo, source, force_full=True)
    assert s2.parent is None
    assert s2.stats["bytes_read"] > 0
    assert s2.stats["new_chunks"] == 0
    assert s2.tree == s1.tree


def test_identical_files_are_stored_once(repo, source):
    snap = do_backup(repo, source)
    a = repo.lookup(snap.tree, "/data/dup1.bin")
    b = repo.lookup(snap.tree, "/data/dup2.bin")
    assert a["chunks"] == b["chunks"] and len(a["chunks"]) == 3


def test_sparse_file_restores_with_holes(repo, source, tmp_path):
    snap = do_backup(repo, source)
    stats, _ = do_restore(repo, snap, tmp_path / "out")
    st = os.stat(tmp_path / "out/var/sparse.img")
    assert st.st_size == 16 * CHUNK + 4
    assert st.st_blocks * 512 < 4 * CHUNK, "zero chunks should be holes"
    stats2, _ = do_restore(repo, snap, tmp_path / "dense", sparse=False)
    assert os.stat(tmp_path / "dense/var/sparse.img").st_blocks * 512 >= 16 * CHUNK


def test_dry_run_backup_writes_nothing(repo, source):
    snap = do_backup(repo, source, dry_run=True)
    assert snap.stats["new_chunks"] > 0
    assert list(repo.store.iter_ids()) == []
    assert repo.list_snapshots() == []


def test_restore_in_place_rewrites_only_changes(repo, source, tmp_path):
    snap = do_backup(repo, source)
    out = tmp_path / "out"
    do_restore(repo, snap, out)
    write(out / "etc/passwd", "tampered\n")
    os.chmod(out / "usr/bin/tool", 0o755)                 # lost setuid bit
    stats, _ = do_restore(repo, snap, out)
    assert stats.files_written == 1
    assert stats.files_unchanged >= 6
    assert (out / "etc/passwd").read_text() == (source / "etc/passwd").read_text()
    assert stat.S_IMODE(os.stat(out / "usr/bin/tool").st_mode) == 0o4755


def test_restore_delete_removes_extras_but_protects_excluded_paths(repo, source, tmp_path):
    snap = do_backup(repo, source, exclude_caches=True)
    out = tmp_path / "out"
    do_restore(repo, snap, out)
    write(out / "etc/new-since-backup.conf", "x")
    write(out / "deep/a/stray/file", "x")
    write(out / "proc/kcore", "excluded path must survive")
    write(out / "cache/rebuilt", "inside a cachedir: must survive")
    stats, _ = do_restore(repo, snap, out, delete=True)
    assert not (out / "etc/new-since-backup.conf").exists()
    assert not (out / "deep/a/stray").exists()
    assert (out / "proc/kcore").exists()
    assert (out / "cache/rebuilt").exists()
    assert stats.deleted == 2


def test_restore_delete_never_removes_the_repository(tmp_path, source):
    from bksys.repository import Repository
    repo = Repository.init(str(source / "repo-here"), chunk_size=CHUNK, recovery_tool=False)
    snap = do_backup(repo, source)
    # restore back over the source itself, which contains the repository
    stats, engine = do_restore(repo, snap, source, delete=True)
    assert stats.errors == 0, engine.problems
    assert (source / "repo-here" / "config.json").exists()
    assert repo.list_snapshots()


def test_dry_run_restore_changes_nothing(repo, source, tmp_path):
    snap = do_backup(repo, source)
    out = tmp_path / "out"
    stats, _ = do_restore(repo, snap, out, dry_run=True)
    assert stats.files_written > 0
    assert not out.exists() or not os.listdir(out)
    do_restore(repo, snap, out)
    write(out / "extra", "x")
    before = manifest(out)
    stats, _ = do_restore(repo, snap, out, dry_run=True, delete=True, force=True)
    assert stats.deleted == 1
    assert manifest(out) == before


def test_partial_restore_of_subdirectory_and_single_file(repo, source, tmp_path):
    snap = do_backup(repo, source)
    out = tmp_path / "out"
    do_restore(repo, snap, out, path="/deep/a/b")
    assert (out / "deep/a/b/c/d/e/f.txt").read_text() == "deep\n"
    assert not (out / "etc").exists()
    do_restore(repo, snap, out, path="etc/passwd")
    assert (out / "etc/passwd").read_text() == (source / "etc/passwd").read_text()
    assert not (out / "etc/hostname").exists()
    with pytest.raises(BksysError):
        do_restore(repo, snap, out, path="/no/such/path")


def test_type_changes_are_repaired(repo, source, tmp_path):
    snap = do_backup(repo, source)
    out = tmp_path / "out"
    do_restore(repo, snap, out)
    # a directory where a file should be, and a file where a directory should be
    os.unlink(out / "etc/passwd")
    write(out / "etc/passwd/inner", "x")
    import shutil
    shutil.rmtree(out / "deep")
    write(out / "deep", "now a file")
    os.unlink(out / "usr/bin/tool-link")
    write(out / "usr/bin/tool-link", "not a symlink")
    stats, engine = do_restore(repo, snap, out)
    assert stats.errors == 0, engine.problems
    do_restore(repo, snap, tmp_path / "fresh")
    assert manifest(out) == manifest(tmp_path / "fresh")


@pytest.mark.skipif(not IS_ROOT, reason="needs root to set file owners")
def test_ownership_restored_as_root(repo, source, tmp_path):
    snap = do_backup(repo, source)
    out = tmp_path / "out"
    do_restore(repo, snap, out)
    st = os.stat(out / "etc/passwd")
    assert (st.st_uid, st.st_gid) == (1234, 5678)
    lst = os.lstat(out / "usr/bin/tool-link")
    assert (lst.st_uid, lst.st_gid) == (4321, 8765)
    out2 = tmp_path / "out2"
    do_restore(repo, snap, out2, owners=False)
    assert os.stat(out2 / "etc/passwd").st_uid == os.geteuid()


def test_xattrs_roundtrip(repo, source, tmp_path):
    if not xattrs_supported(tmp_path):
        pytest.skip("filesystem without user xattrs")
    snap = do_backup(repo, source)
    out = tmp_path / "out"
    do_restore(repo, snap, out)
    assert os.getxattr(out / "etc/hostname", "user.comment") == b"hello \x00 binary"
    do_restore(repo, snap, tmp_path / "noxattr", xattrs=False)
    assert "user.comment" not in os.listxattr(tmp_path / "noxattr/etc/hostname")


def test_changed_metadata_only_is_detected_by_next_backup(repo, source):
    original_mode = stat.S_IMODE(os.stat(source / "etc/hostname").st_mode)  # depends on the umask
    s1 = do_backup(repo, source)
    os.chmod(source / "etc/hostname", 0o600)
    s2 = do_backup(repo, source)
    assert s2.stats["files_changed"] == 1          # ctime changed: re-read, but same chunks
    assert s2.stats["new_chunks"] == 0
    assert repo.lookup(s2.tree, "/etc/hostname")["mode"] == 0o600
    assert repo.lookup(s1.tree, "/etc/hostname")["mode"] == original_mode != 0o600


def test_backup_source_must_be_a_directory(repo, tmp_path):
    f = write(tmp_path / "file", "x")
    with pytest.raises(BksysError):
        do_backup(repo, f)
    with pytest.raises(BksysError):
        do_backup(repo, tmp_path / "missing")


def test_snapshot_selectors(repo, source):
    s1 = do_backup(repo, source)
    s2 = do_backup(repo, source, tags=["x"])
    assert repo.resolve("latest").id == s2.id
    assert repo.resolve("latest~1").id == s1.id
    assert repo.resolve("oldest").id == s1.id
    assert repo.resolve(s2.id[:-2] + s2.id[-2:]).id == s2.id
    assert repo.resolve(s1.datetime.strftime("%Y-%m-%d")).id == s2.id  # newest of that day
    assert repo.resolve(s1.datetime.strftime("%Y-%-m-%-d")).id == s2.id  # 1.x style dates
    with pytest.raises(BksysError):
        repo.resolve("1999-01-01")
    with pytest.raises(BksysError):
        repo.resolve("latest~5")
