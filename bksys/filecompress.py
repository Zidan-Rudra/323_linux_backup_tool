"""A standalone file compressor built on the repository's codecs (`bksys compress`).

File format (.bkz):
    4 bytes   magic b"BKZ1"
    4 bytes   permission bits of the original file
    8 bytes   modification time of the original, in nanoseconds
    8 bytes   original size
    32 bytes  SHA-256 of the original contents
    frames    each: 4-byte length + one encoded block (the same format as a
              repository object: b"BKO1" + codec byte + payload)
    4 zero bytes ending the frame list

The file is compressed in 4 MiB blocks so memory use stays flat, each block
falling back to "stored" when compression would not shrink it. Decompression
checks the size and the SHA-256, so a damaged .bkz is reported, never silently
written out. Both directions write to a temporary file and rename it into
place, and the result keeps the original's permissions and mtime, so a
private file (mode 0600) never turns world-readable along the way.
"""

from __future__ import annotations

import hashlib
import os
import struct
import time
from dataclasses import dataclass
from typing import Dict, Optional

from .errors import BksysError
from .store import CODEC_NAMES, CODECS, decode_blob, encode_blob
from .util import random_hex

MAGIC = b"BKZ1"
_HEAD = struct.Struct(">4sIqQ32s")
_LEN = struct.Struct(">I")
BLOCK = 4 * 1024 * 1024


@dataclass
class CompressResult:
    original: int
    compressed: int
    seconds: float
    blocks: Dict[str, int]

    @property
    def ratio(self) -> float:
        return self.compressed / self.original if self.original else 1.0


def _tmp_beside(path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(path)) or ".",
                        ".%s.%s.tmp" % (os.path.basename(path), random_hex(4)))


def _publish(tmp: str, dest: str, mode: int, mtime_ns: int, force: bool) -> None:
    os.chmod(tmp, mode)
    os.utime(tmp, ns=(mtime_ns, mtime_ns))
    if not force and os.path.lexists(dest):
        os.unlink(tmp)
        raise BksysError("%s already exists (use --force to overwrite)" % dest)
    os.replace(tmp, dest)


def compress_file(src: str, dest: Optional[str] = None, codec: str = "huffman", level: int = 6,
                  force: bool = False) -> CompressResult:
    if codec not in CODECS or codec == "none":
        raise BksysError("unknown codec %r (use %s)" % (codec, ", ".join(c for c in CODECS if c != "none")))
    dest = dest or src + ".bkz"
    st = os.stat(src)
    if not os.path.isfile(src):
        raise BksysError("%s is not a regular file" % src)
    started = time.monotonic()
    tmp = _tmp_beside(dest)
    digest = hashlib.sha256()
    blocks: Dict[str, int] = {}
    total = 0
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as f:
            out.write(_HEAD.pack(MAGIC, 0, 0, 0, bytes(32)))  # filled in at the end
            while True:
                data = f.read(BLOCK)
                if not data:
                    break
                digest.update(data)
                total += len(data)
                blob = encode_blob(data, CODECS[codec], level)
                name = CODEC_NAMES[blob[4]]
                blocks[name] = blocks.get(name, 0) + 1
                out.write(_LEN.pack(len(blob)))
                out.write(blob)
            out.write(_LEN.pack(0))
            out.seek(0)
            out.write(_HEAD.pack(MAGIC, st.st_mode & 0o7777, st.st_mtime_ns, total, digest.digest()))
        size = os.path.getsize(tmp)
        _publish(tmp, dest, st.st_mode & 0o7777, st.st_mtime_ns, force)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return CompressResult(total, size, time.monotonic() - started, blocks)


def decompress_file(src: str, dest: Optional[str] = None, force: bool = False) -> CompressResult:
    if dest is None:
        if not src.endswith(".bkz"):
            raise BksysError("%s does not end in .bkz; give the output name with -o" % src)
        dest = src[:-4]
    started = time.monotonic()
    tmp = _tmp_beside(dest)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as f:
            head = f.read(_HEAD.size)
            if len(head) != _HEAD.size:
                raise BksysError("%s is too short to be a .bkz file" % src)
            magic, mode, mtime_ns, size, want = _HEAD.unpack(head)
            if magic != MAGIC:
                raise BksysError("%s is not a bksys compressed file" % src)
            digest = hashlib.sha256()
            total = 0
            blocks: Dict[str, int] = {}
            while True:
                raw = f.read(_LEN.size)
                if len(raw) != _LEN.size:
                    raise BksysError("%s is truncated" % src)
                (n,) = _LEN.unpack(raw)
                if n == 0:
                    break
                blob = f.read(n)
                if len(blob) != n:
                    raise BksysError("%s is truncated" % src)
                try:
                    data = decode_blob(blob, "block %d" % (sum(blocks.values()) + 1))
                except BksysError as exc:
                    raise BksysError("%s is damaged: %s" % (src, exc)) from None
                name = CODEC_NAMES.get(blob[4], "?")
                blocks[name] = blocks.get(name, 0) + 1
                digest.update(data)
                total += len(data)
                out.write(data)
        if total != size or digest.digest() != want:
            raise BksysError("%s is damaged: the SHA-256 of the decompressed data does not match" % src)
        _publish(tmp, dest, mode, mtime_ns, force)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return CompressResult(total, os.path.getsize(src), time.monotonic() - started, blocks)


def benchmark(data: bytes, codecs=("rle", "huffman", "zlib", "lzma"), level: int = 6):
    """Run each algorithm itself on `data` (no stored-raw fallback); one row per codec."""
    from .store import _compressors
    pairs = _compressors(level)
    rows = []
    for name in codecs:
        enc, dec = pairs[CODECS[name]]
        t0 = time.perf_counter()
        out = enc(data)
        t1 = time.perf_counter()
        back = dec(out)
        t2 = time.perf_counter()
        rows.append({
            "codec": name,
            "size": len(out),
            "ratio": len(out) / len(data) if data else 1.0,
            "compress_mb_s": len(data) / max(t1 - t0, 1e-9) / 1e6,
            "decompress_mb_s": len(data) / max(t2 - t1, 1e-9) / 1e6,
            "ok": back == data,
        })
    return rows
