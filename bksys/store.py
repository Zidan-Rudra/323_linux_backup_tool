"""Content-addressed object store.

Every piece of data in a repository -- file chunks, directory trees, system
metadata -- is an *object*. An object's id is the SHA-256 of its plaintext,
so identical data is stored exactly once no matter how many files or
snapshots reference it. That one property gives us deduplication, cheap
incremental backups and end-to-end integrity checking.

On-disk layout:   objects/<first 2 hex chars>/<64 hex char id>

Object file format:
    4 bytes  magic  b"BKO1"
    1 byte   codec  0 = stored, 1 = zlib, 2 = lzma, 3 = run-length, 4 = Huffman
    ...      payload (plaintext compressed with codec)

Writes go to tmp/ and are renamed into place, so an object file is either
complete or absent. We do not fsync each object (that would be slow for
hundreds of thousands of files); instead the backup engine calls os.sync()
once before it publishes the snapshot that references them.
"""

from __future__ import annotations

import hashlib
import lzma
import os
import threading
import zlib
from typing import Iterator, NamedTuple, Optional, Set

from .codecs import huffman_decode, huffman_encode, rle_decode, rle_encode
from .errors import CorruptObject, ObjectNotFound, RepositoryError
from .util import random_hex

MAGIC = b"BKO1"
CODEC_NONE = 0
CODEC_ZLIB = 1
CODEC_LZMA = 2
CODEC_RLE = 3
CODEC_HUFFMAN = 4
CODECS = {"none": CODEC_NONE, "zlib": CODEC_ZLIB, "lzma": CODEC_LZMA,
          "rle": CODEC_RLE, "huffman": CODEC_HUFFMAN}
CODEC_NAMES = {v: k for k, v in CODECS.items()}
HEADER_LEN = len(MAGIC) + 1

# Store raw if compression saves less than this fraction (already-compressed data).
_MIN_SAVING = 0.03


def object_id(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _compressors(level: int):
    return {
        CODEC_ZLIB: (lambda d: zlib.compress(d, level), zlib.decompress),
        CODEC_LZMA: (lambda d: lzma.compress(d, preset=min(max(level, 0), 9)), lzma.decompress),
        CODEC_RLE: (rle_encode, rle_decode),
        CODEC_HUFFMAN: (huffman_encode, huffman_decode),
    }


_DECOMPRESS = {codec: pair[1] for codec, pair in _compressors(6).items()}


def encode_blob(data: bytes, codec: int, level: int = 6) -> bytes:
    """Object encoding: header + payload, stored raw when compression does not pay off."""
    payload = data
    if data and codec != CODEC_NONE:
        comp = _compressors(level)[codec][0](data)
        if len(comp) <= len(data) * (1 - _MIN_SAVING):
            payload = comp
        else:
            codec = CODEC_NONE
    else:
        codec = CODEC_NONE
    return MAGIC + bytes([codec]) + payload


def decode_blob(blob: bytes, oid: str = "?") -> bytes:
    if len(blob) < HEADER_LEN or blob[: len(MAGIC)] != MAGIC:
        raise CorruptObject(oid, "bad header")
    codec = blob[len(MAGIC)]
    payload = blob[HEADER_LEN:]
    if codec == CODEC_NONE:
        return payload
    fn = _DECOMPRESS.get(codec)
    if fn is None:
        raise CorruptObject(oid, "unknown codec %d" % codec)
    try:
        return fn(payload)
    except (zlib.error, lzma.LZMAError, ValueError) as exc:
        raise CorruptObject(oid, "decompression failed (%s)" % exc) from None


def _valid_oid(oid: str) -> bool:
    if len(oid) != 64:
        return False
    try:
        bytes.fromhex(oid)
    except ValueError:
        return False
    return oid == oid.lower()


class PutResult(NamedTuple):
    oid: str
    new: bool
    stored_bytes: int


class ObjectStore:
    def __init__(self, objects_dir: str, tmp_dir: str, compression: str = "zlib", level: int = 6):
        if compression not in CODECS:
            raise RepositoryError("unknown compression %r (use none, zlib or lzma)" % compression)
        self.objects_dir = objects_dir
        self.tmp_dir = tmp_dir
        self.codec = CODECS[compression]
        self.level = level
        self._known: Optional[Set[bytes]] = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ paths
    def path_for(self, oid: str) -> str:
        return os.path.join(self.objects_dir, oid[:2], oid)

    # ------------------------------------------------------------- index set
    def _ensure_known(self) -> Set[bytes]:
        if self._known is None:
            known = set()
            for oid in self.iter_ids():
                known.add(bytes.fromhex(oid))
            self._known = known
        return self._known

    def has(self, oid: str) -> bool:
        with self._lock:
            return bytes.fromhex(oid) in self._ensure_known()

    def claim(self, oid: str) -> bool:
        """Atomically mark `oid` as present. Returns True if the caller must write it."""
        key = bytes.fromhex(oid)
        with self._lock:
            known = self._ensure_known()
            if key in known:
                return False
            known.add(key)
            return True

    def forget_cache(self) -> None:
        with self._lock:
            self._known = None

    # ------------------------------------------------------------ write path
    def encode(self, data: bytes) -> bytes:
        return encode_blob(data, self.codec, self.level)

    def write(self, oid: str, data: bytes) -> int:
        """Compress and write an object whose id the caller has already computed."""
        blob = self.encode(data)
        final = self.path_for(oid)
        tmp = os.path.join(self.tmp_dir, "obj-%s-%s" % (oid[:16], random_hex(4)))
        # Objects hold copies of private files (/etc/shadow, SSH keys): owner-only.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
        try:
            os.replace(tmp, final)
        except FileNotFoundError:
            os.makedirs(os.path.dirname(final), exist_ok=True)
            os.replace(tmp, final)
        return len(blob)

    def put(self, data: bytes) -> PutResult:
        oid = object_id(data)
        if not self.claim(oid):
            return PutResult(oid, False, 0)
        try:
            stored = self.write(oid, data)
        except BaseException:
            with self._lock:
                if self._known is not None:
                    self._known.discard(bytes.fromhex(oid))
            raise
        return PutResult(oid, True, stored)

    # ------------------------------------------------------------- read path
    def get(self, oid: str, verify: bool = True) -> bytes:
        path = self.path_for(oid)
        try:
            with open(path, "rb") as f:
                blob = f.read()
        except FileNotFoundError:
            raise ObjectNotFound(oid) from None
        return self.decode(oid, blob, verify)

    @staticmethod
    def decode(oid: str, blob: bytes, verify: bool = True) -> bytes:
        data = decode_blob(blob, oid)
        if verify and object_id(data) != oid:
            raise CorruptObject(oid, "checksum mismatch")
        return data

    def stored_size(self, oid: str) -> int:
        try:
            return os.stat(self.path_for(oid)).st_size
        except FileNotFoundError:
            raise ObjectNotFound(oid) from None

    def delete(self, oid: str) -> int:
        path = self.path_for(oid)
        try:
            size = os.stat(path).st_size
            os.unlink(path)
        except FileNotFoundError:
            size = 0
        with self._lock:
            if self._known is not None:
                self._known.discard(bytes.fromhex(oid))
        return size

    def iter_ids(self) -> Iterator[str]:
        try:
            prefixes = sorted(os.listdir(self.objects_dir))
        except FileNotFoundError:
            return
        for prefix in prefixes:
            sub = os.path.join(self.objects_dir, prefix)
            if len(prefix) != 2 or not os.path.isdir(sub):
                continue
            with os.scandir(sub) as it:
                for entry in it:
                    if _valid_oid(entry.name) and entry.name.startswith(prefix):
                        yield entry.name

    def iter_with_sizes(self) -> Iterator[tuple]:
        for oid in self.iter_ids():
            try:
                yield oid, os.stat(self.path_for(oid)).st_size
            except FileNotFoundError:
                continue
