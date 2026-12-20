import os
import random
import stat
import subprocess
import sys

import pytest

from bksys.codecs import (canonical_codes, huffman_code_lengths, huffman_decode, huffman_encode,
                          rle_decode, rle_encode)
from bksys.errors import BksysError
from bksys.filecompress import benchmark, compress_file, decompress_file
from bksys.repository import Repository
from conftest import CHUNK, NOT_IN_SNAPSHOT, do_backup, do_restore, manifest

rnd = random.Random(1234)
SAMPLES = {
    "empty": b"",
    "one byte": b"x",
    "one symbol": b"a" * 1000,
    "two symbols": b"ab" * 500 + b"a",
    "all byte values": bytes(range(256)) * 3,
    "text": (b"the quick brown fox jumps over the lazy dog. " * 200),
    "random": bytes(rnd.getrandbits(8) for _ in range(20000)),
    "runs at limits": b"".join(bytes([i % 256]) * n for i, n in enumerate([1, 2, 3, 128, 129, 130, 131, 260, 300])),
    "skewed (long codes)": b"".join(bytes([i]) * (2 ** i) for i in range(17)),
}


@pytest.mark.parametrize("name", list(SAMPLES))
def test_rle_roundtrip(name):
    data = SAMPLES[name]
    assert rle_decode(rle_encode(data)) == data


@pytest.mark.parametrize("name", list(SAMPLES))
def test_huffman_roundtrip(name):
    data = SAMPLES[name]
    assert huffman_decode(huffman_encode(data)) == data


def test_rle_compresses_runs_and_bounds_expansion():
    assert len(rle_encode(b"\x00" * 10000)) < 200
    data = SAMPLES["random"]
    assert len(rle_encode(data)) <= len(data) + len(data) // 128 + 1


def test_huffman_is_optimal_and_prefix_complete():
    data = SAMPLES["text"]
    lengths = huffman_code_lengths(data)
    used = [l for l in lengths if l]
    assert sum(2.0 ** -l for l in used) == pytest.approx(1.0)        # Kraft equality: a full code tree
    freq = {b: data.count(bytes([b])) for b in set(data)}
    bits = sum(freq[s] * lengths[s] for s in freq)
    assert len(huffman_encode(data)) == 8 + 256 + (bits + 7) // 8      # exactly the optimal bit count
    codes = canonical_codes(lengths)
    words = [format(c, "0%db" % l) for c, l in codes.values()]
    assert not any(a != b and b.startswith(a) for a in words for b in words)  # prefix-free


def test_huffman_long_codes_take_the_slow_path():
    lengths = huffman_code_lengths(SAMPLES["skewed (long codes)"])
    assert max(lengths) > 12  # longer than the 12-bit lookup table


@pytest.mark.parametrize("blob", [b"", b"\x00" * 10, huffman_encode(b"hello world")[:-1]],
                         ids=["empty", "short header", "truncated"])
def test_huffman_rejects_damaged_streams(blob):
    with pytest.raises(ValueError):
        huffman_decode(blob)


def test_rle_rejects_truncated_streams():
    with pytest.raises(ValueError):
        rle_decode(b"\x05ab")
    with pytest.raises(ValueError):
        rle_decode(b"\x90")


@pytest.mark.parametrize("codec", ["rle", "huffman"])
def test_repository_with_scratch_codec(tmp_path, source, codec):
    repo = Repository.init(str(tmp_path / "repo"), compression=codec, chunk_size=CHUNK, recovery_tool=False)
    snap = do_backup(repo, source)
    do_restore(repo, snap, tmp_path / "out")
    assert manifest(tmp_path / "out") == manifest(source, ignore=NOT_IN_SNAPSHOT)
    used = {repo.store.path_for(o) for o in repo.store.iter_ids()}
    codecs_seen = {open(p, "rb").read(5)[4] for p in used}
    assert codecs_seen & {3, 4}, "at least one object should use the scratch codec"


def test_benchmark_rows():
    rows = benchmark(SAMPLES["text"])
    assert [r["codec"] for r in rows] == ["rle", "huffman", "zlib", "lzma"]
    assert all(r["ok"] for r in rows)
    huff = next(r for r in rows if r["codec"] == "huffman")
    assert huff["ratio"] < 0.6


@pytest.mark.parametrize("codec", ["huffman", "rle", "zlib", "lzma"])
def test_compress_file_roundtrip_keeps_mode_and_mtime(tmp_path, codec):
    src = tmp_path / "secret.txt"
    src.write_bytes(SAMPLES["text"] * 3 + b"\x00" * 5000 + SAMPLES["random"][:2000])  # every codec gains
    os.chmod(src, 0o600)
    os.utime(src, ns=(1_600_000_000_123_456_789, 1_600_000_000_123_456_789))
    res = compress_file(str(src), codec=codec)
    bkz = tmp_path / "secret.txt.bkz"
    assert res.compressed < res.original
    assert stat.S_IMODE(os.stat(bkz).st_mode) == 0o600
    out = tmp_path / "restored.txt"
    decompress_file(str(bkz), str(out))
    assert out.read_bytes() == src.read_bytes()
    st = os.stat(out)
    assert stat.S_IMODE(st.st_mode) == 0o600 and st.st_mtime_ns == 1_600_000_000_123_456_789


def test_compress_multi_block_and_empty_files(tmp_path):
    import bksys.filecompress as fc
    big = tmp_path / "big.bin"
    big.write_bytes(os.urandom(100) + b"z" * (fc.BLOCK + 10))
    compress_file(str(big), codec="rle")
    decompress_file(str(big) + ".bkz", str(tmp_path / "big.out"))
    assert (tmp_path / "big.out").read_bytes() == big.read_bytes()
    empty = tmp_path / "empty"
    empty.write_bytes(b"")
    compress_file(str(empty))
    decompress_file(str(empty) + ".bkz", str(tmp_path / "empty.out"))
    assert (tmp_path / "empty.out").read_bytes() == b""


def test_decompress_detects_damage_and_refuses_overwrite(tmp_path):
    src = tmp_path / "doc.txt"
    src.write_bytes(SAMPLES["text"])
    compress_file(str(src))
    bkz = tmp_path / "doc.txt.bkz"
    with pytest.raises(BksysError, match="exists"):
        compress_file(str(src))
    with pytest.raises(BksysError, match="exists"):
        decompress_file(str(bkz))                      # doc.txt is still there
    data = bytearray(bkz.read_bytes())
    data[-20] ^= 0xFF
    bkz.write_bytes(bytes(data))
    with pytest.raises(BksysError, match="damaged"):
        decompress_file(str(bkz), str(tmp_path / "x"))
    assert not (tmp_path / "x").exists()
    assert not [p for p in os.listdir(tmp_path) if p.endswith(".tmp")]


def test_cli_compress_commands(tmp_path, capsys):
    from bksys.cli import main
    f = tmp_path / "notes.txt"
    f.write_bytes(SAMPLES["text"])
    assert main(["compress", str(f), "--codec", "huffman"]) == 0
    os.unlink(f)
    assert main(["decompress", str(f) + ".bkz"]) == 0
    assert f.read_bytes() == SAMPLES["text"]
    assert main(["codecs", str(f)]) == 0
    out = capsys.readouterr().out
    assert "huffman" in out and "lzma" in out and "SHA-256 verified" in out


# ------------------------------------------------------------------ permissions and security
def test_new_repository_is_private_even_with_a_permissive_umask(tmp_path, source):
    old = os.umask(0o002)
    try:
        repo = Repository.init(str(tmp_path / "repo"), chunk_size=CHUNK, recovery_tool=False)
        snap = do_backup(repo, source)
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(repo.path).st_mode) == 0o700
    some_object = repo.store.path_for(next(repo.store.iter_ids()))
    assert stat.S_IMODE(os.stat(some_object).st_mode) == 0o600
    snap_file = os.path.join(repo.snapshot_dir, snap.id + ".json")
    assert stat.S_IMODE(os.stat(snap_file).st_mode) == 0o600
    assert repo.permission_problems() == []


def test_open_repository_is_reported(tmp_path, capsys):
    from bksys.cli import main
    repo = Repository.init(str(tmp_path / "repo"), recovery_tool=False)
    os.chmod(repo.path, 0o755)
    assert "chmod 700" in repo.permission_problems()[0]
    main(["-R", repo.path, "check"])
    assert "open to other users" in capsys.readouterr().err


def test_export_is_owner_only(repo, source, tmp_path):
    from bksys.archive import export_tar
    snap = do_backup(repo, source)
    out = tmp_path / "snap.tar.gz"
    export_tar(repo, snap, str(out))
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600


@pytest.mark.skipif(os.geteuid() != 0 or subprocess.run(["id", "nobody"], capture_output=True).returncode != 0,
                    reason="needs root and the 'nobody' user")
def test_other_users_cannot_read_backed_up_secrets(tmp_path, source):
    os.chmod(tmp_path, 0o755)
    repo = Repository.init(str(tmp_path / "repo"), chunk_size=CHUNK, recovery_tool=False)
    do_backup(repo, source)
    some_object = repo.store.path_for(next(repo.store.iter_ids()))
    probe = "open(%r, 'rb').read()" % some_object
    proc = subprocess.run(["su", "-s", "/bin/sh", "nobody", "-c", "%s -c \"%s\"" % (sys.executable, probe)],
                          capture_output=True, text=True)
    assert proc.returncode != 0 and "Permission denied" in proc.stderr
