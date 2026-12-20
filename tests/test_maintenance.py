import os

import pytest

from bksys.errors import BksysError
from bksys.maintenance import check, copy_snapshots, prune, repo_stats
from bksys.repository import Repository
from conftest import CHUNK, NOT_IN_SNAPSHOT, do_backup, do_restore, manifest, write


def test_forget_then_prune_frees_only_unreferenced_data(repo, source, tmp_path):
    s1 = do_backup(repo, source)
    write(source / "big-temporary.bin", os.urandom(4 * CHUNK))
    s2 = do_backup(repo, source)
    os.unlink(source / "big-temporary.bin")
    s3 = do_backup(repo, source)
    assert s3.tree == s1.tree           # back to the original state

    dry = prune(repo, dry_run=True)
    assert dry.removed_objects == 0      # everything still referenced by s2

    repo.delete_snapshot(s2.id)
    before = set(repo.store.iter_ids())
    res = prune(repo)
    assert res.removed_objects >= 4      # the 4 chunks of the temporary file (+ trees)
    assert res.removed_bytes >= 4 * CHUNK
    assert set(repo.store.iter_ids()) < before
    assert check(repo, read_data=True).ok
    do_restore(repo, s3, tmp_path / "out")
    assert manifest(tmp_path / "out") == manifest(source, ignore=NOT_IN_SNAPSHOT)


def test_prune_dry_run_deletes_nothing(repo, source):
    s1 = do_backup(repo, source)
    repo.delete_snapshot(s1.id)
    before = set(repo.store.iter_ids())
    res = prune(repo, dry_run=True)
    assert res.removed_objects == len(before)
    assert set(repo.store.iter_ids()) == before


def test_check_reports_missing_and_corrupt_chunks(repo, source):
    snap = do_backup(repo, source)
    assert check(repo, read_data=True).ok
    tool = repo.lookup(snap.tree, "/usr/bin/tool")
    missing, corrupt = tool["chunks"][0], tool["chunks"][1]
    os.unlink(repo.store.path_for(missing))
    with open(repo.store.path_for(corrupt), "r+b") as f:
        f.seek(20)
        b = f.read(1)
        f.seek(20)
        f.write(bytes([b[0] ^ 0xFF]))
    repo.store.forget_cache()

    structural = check(repo)
    assert not structural.ok
    assert any("missing" in e and "/usr/bin/tool" in e for e in structural.errors)
    assert not any("corrupt" in e for e in structural.errors)

    full = check(repo, read_data=True)
    assert any("corrupt" in e for e in full.errors)
    assert any("damaged file /usr/bin/tool" in e for e in full.errors)


def test_check_reports_damaged_snapshot_file(repo, source):
    snap = do_backup(repo, source)
    with open(os.path.join(repo.snapshot_dir, snap.id + ".json"), "w") as f:
        f.write("{ not json")
    res = check(repo)
    assert not res.ok and "damaged" in res.errors[0]


def test_prune_refuses_when_a_tree_is_missing(repo, source):
    snap = do_backup(repo, source)
    etc = repo.lookup(snap.tree, "/etc")["subtree"]
    os.unlink(repo.store.path_for(etc))
    repo.store.forget_cache()
    repo._tree_cache.clear()
    before = set(repo.store.iter_ids())
    with pytest.raises(BksysError, match="prune aborted"):
        prune(repo)
    assert set(repo.store.iter_ids()) == before


def test_copy_to_second_repository(repo, source, tmp_path):
    s1 = do_backup(repo, source)
    write(source / "etc/extra", "x")
    s2 = do_backup(repo, source)
    dst = Repository.init(str(tmp_path / "offsite"), compression="lzma", chunk_size=CHUNK,
                          recovery_tool=False)
    res = copy_snapshots(repo, dst, [s1])
    assert res.snapshots_copied == 1 and res.objects_copied > 0
    res2 = copy_snapshots(repo, dst, [s1, s2])
    assert res2.snapshots_skipped == 1 and res2.snapshots_copied == 1
    assert res2.objects_copied <= 3     # only the new file, its dir tree and the root tree
    assert [s.id for s in dst.list_snapshots()] == [s1.id, s2.id]
    assert check(dst, read_data=True).ok
    do_restore(dst, dst.resolve("latest"), tmp_path / "out")
    assert manifest(tmp_path / "out") == manifest(source, ignore=NOT_IN_SNAPSHOT)


def test_stats_reports_dedup(repo, source):
    for _ in range(3):
        do_backup(repo, source)
    st = repo_stats(repo)
    assert st["snapshots"] == 3
    assert st["dedup_ratio"] > 3


def test_repository_open_errors(tmp_path):
    from bksys.errors import RepositoryError
    with pytest.raises(RepositoryError, match="no repository"):
        Repository.open(str(tmp_path / "nothing"))
    (tmp_path / "notempty").mkdir()
    (tmp_path / "notempty" / "file").write_text("x")
    with pytest.raises(RepositoryError, match="not empty"):
        Repository.init(str(tmp_path / "notempty"))
    r = Repository.init(str(tmp_path / "r"), recovery_tool=False)
    with pytest.raises(RepositoryError, match="already exists"):
        Repository.init(r.path)


def test_exclusive_lock_blocks_second_writer(repo):
    from bksys.errors import LockError
    with repo.lock(exclusive=True):
        with pytest.raises(LockError, match="locked by"):
            with repo.lock(exclusive=True):
                pass
        with pytest.raises(LockError):
            with repo.lock(exclusive=False):
                pass
    with repo.lock(exclusive=False):
        with repo.lock(exclusive=False):  # readers share
            pass
