import os

import pytest

from bksys.errors import CorruptObject, ObjectNotFound
from bksys.store import CODEC_NONE, MAGIC, ObjectStore, object_id


def make_store(tmp_path, compression="zlib"):
    (tmp_path / "objects").mkdir(exist_ok=True)
    (tmp_path / "tmp").mkdir(exist_ok=True)
    return ObjectStore(str(tmp_path / "objects"), str(tmp_path / "tmp"), compression, 6)


@pytest.mark.parametrize("codec", ["none", "zlib", "lzma"])
def test_roundtrip_each_codec(tmp_path, codec):
    store = make_store(tmp_path, codec)
    data = b"hello world " * 1000
    res = store.put(data)
    assert res.new and res.oid == object_id(data)
    assert store.get(res.oid) == data
    if codec != "none":
        assert res.stored_bytes < len(data)


def test_empty_object(tmp_path):
    store = make_store(tmp_path)
    res = store.put(b"")
    assert store.get(res.oid) == b""


def test_dedup_stores_once(tmp_path):
    store = make_store(tmp_path)
    a = store.put(b"same bytes" * 100)
    b = store.put(b"same bytes" * 100)
    assert a.oid == b.oid and a.new and not b.new and b.stored_bytes == 0
    assert list(store.iter_ids()) == [a.oid]


def test_incompressible_data_stored_raw(tmp_path):
    store = make_store(tmp_path)
    data = os.urandom(50_000)
    res = store.put(data)
    with open(store.path_for(res.oid), "rb") as f:
        blob = f.read()
    assert blob[:4] == MAGIC and blob[4] == CODEC_NONE
    assert len(blob) == len(data) + 5


def test_corruption_is_detected(tmp_path):
    store = make_store(tmp_path, "none")
    res = store.put(b"precious data" * 10)
    path = store.path_for(res.oid)
    with open(path, "r+b") as f:
        f.seek(10)
        f.write(b"X")
    with pytest.raises(CorruptObject, match="checksum"):
        store.get(res.oid)


def test_truncated_and_garbage_objects(tmp_path):
    store = make_store(tmp_path)
    res = store.put(b"z" * 10_000)
    with open(store.path_for(res.oid), "r+b") as f:
        f.truncate(12)
    with pytest.raises(CorruptObject):
        store.get(res.oid)
    with open(store.path_for(res.oid), "wb") as f:
        f.write(b"not an object")
    with pytest.raises(CorruptObject, match="header"):
        store.get(res.oid)


def test_missing_object(tmp_path):
    store = make_store(tmp_path)
    with pytest.raises(ObjectNotFound):
        store.get("ab" * 32)


def test_iter_ids_ignores_junk_and_delete(tmp_path):
    store = make_store(tmp_path)
    ids = {store.put(bytes([i]) * 100).oid for i in range(20)}
    (tmp_path / "objects" / "zz").mkdir()
    (tmp_path / "objects" / "zz" / "junk").write_text("x")
    (tmp_path / "objects" / "README").write_text("x")
    assert set(store.iter_ids()) == ids
    victim = sorted(ids)[0]
    assert store.delete(victim) > 0
    assert not store.has(victim)
    assert set(store.iter_ids()) == ids - {victim}


def test_claim_is_exclusive(tmp_path):
    store = make_store(tmp_path)
    oid = object_id(b"x")
    assert store.claim(oid) is True
    assert store.claim(oid) is False
