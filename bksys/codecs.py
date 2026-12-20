"""Compression algorithms written from scratch: run-length encoding and Huffman coding.

The repository can also use zlib and lzma from Python's standard library.
These two exist because a backup tool is a natural home for the classic
algorithms, and because comparing them with zlib/lzma on real files (see
`bksys codecs`) shows why production tools use LZ77-family compressors.

Run-length encoding (PackBits-style)
------------------------------------
A stream of packets. A control byte c is followed by:
    c in 0..127    a literal run: the next c + 1 bytes are copied as-is
    c in 128..255  a repeat run: the next single byte is repeated c - 125 times (3..130)
Runs shorter than 3 are cheaper as literals, so they are never encoded as repeats.
Worst case (no runs at all) grows the data by 1 byte per 128.

Canonical Huffman coding
------------------------
    8 bytes   original length, big-endian
    256 bytes code length of each byte value (0 = value does not occur)
    ...       the bit stream, most significant bit first, zero-padded to a byte
Only the code *lengths* are stored: canonical codes are rebuilt from them in a
fixed order (by length, then symbol), which is what makes the table compact.

Both are pure Python, so they are tuned to keep work inside C-implemented
primitives: the encoder joins precomputed bit strings and converts the result
with int(..., 2); the decoder looks up 12-bit windows in a prebuilt table
instead of walking the code tree one bit at a time.
"""

from __future__ import annotations

import heapq
import re
from collections import Counter
from itertools import product
from typing import Dict, List, Tuple

# --------------------------------------------------------------------------- RLE
_MAX_LITERAL = 128
_MIN_RUN, _MAX_RUN = 3, 130
_RUN_RE = re.compile(rb"(.)\1{2,}", re.DOTALL)


def rle_encode(data: bytes) -> bytes:
    out = bytearray()
    pos = 0

    def literals(chunk: bytes) -> None:
        for i in range(0, len(chunk), _MAX_LITERAL):
            part = chunk[i:i + _MAX_LITERAL]
            out.append(len(part) - 1)
            out.extend(part)

    for m in _RUN_RE.finditer(data):
        start, end = m.span()
        if start > pos:
            literals(data[pos:start])
        value = m.group(1)
        length = end - start
        while length >= _MIN_RUN:
            n = min(length, _MAX_RUN)
            out.append(n + 125)
            out += value
            length -= n
        if length:  # a leftover of 1 or 2 bytes
            literals(value * length)
        pos = end
    if pos < len(data):
        literals(data[pos:])
    return bytes(out)


def rle_decode(data: bytes) -> bytes:
    out = bytearray()
    i, n = 0, len(data)
    while i < n:
        c = data[i]
        if c < 128:
            end = i + 1 + c + 1
            if end > n:
                raise ValueError("RLE literal run runs past the end of the data")
            out += data[i + 1:end]
            i = end
        else:
            if i + 1 >= n:
                raise ValueError("RLE repeat run is missing its byte")
            out += data[i + 1:i + 2] * (c - 125)
            i += 2
    return bytes(out)


# ----------------------------------------------------------------------- Huffman
_HEADER = 8 + 256
_LUT_BITS = 12


def huffman_code_lengths(data: bytes) -> List[int]:
    """Optimal prefix-code lengths for each byte value (classic Huffman merge)."""
    freq = [0] * 256
    for value, count in _count(data).items():
        freq[value] = count
    lengths = [0] * 256
    symbols = [s for s in range(256) if freq[s]]
    if not symbols:
        return lengths
    if len(symbols) == 1:
        lengths[symbols[0]] = 1
        return lengths
    # Heap of (weight, tie-breaker, [symbols in this subtree]); merging two
    # subtrees makes every symbol in them one level deeper.
    heap = [(freq[s], s, [s]) for s in symbols]
    heapq.heapify(heap)
    tie = 256
    while len(heap) > 1:
        w1, _, a = heapq.heappop(heap)
        w2, _, b = heapq.heappop(heap)
        for s in a:
            lengths[s] += 1
        for s in b:
            lengths[s] += 1
        heapq.heappush(heap, (w1 + w2, tie, a + b))
        tie += 1
    return lengths


def _count(data: bytes) -> Dict[int, int]:
    return Counter(data)  # counted in C (collections._count_elements)


def canonical_codes(lengths: List[int]) -> Dict[int, Tuple[int, int]]:
    """{symbol: (code, length)} assigned in canonical order."""
    order = sorted((l, s) for s, l in enumerate(lengths) if l)
    codes: Dict[int, Tuple[int, int]] = {}
    code = 0
    prev = order[0][0] if order else 0
    for length, sym in order:
        code <<= length - prev
        codes[sym] = (code, length)
        code += 1
        prev = length
    return codes


def huffman_encode(data: bytes) -> bytes:
    header = len(data).to_bytes(8, "big")
    if not data:
        return header + bytes(256)
    lengths = huffman_code_lengths(data)
    codes = canonical_codes(lengths)
    table = [""] * 256
    for sym, (code, length) in codes.items():
        table[sym] = format(code, "0%db" % length)
    bits = "".join(map(table.__getitem__, data))
    pad = -len(bits) % 8
    bits += "0" * pad
    body = int(bits, 2).to_bytes(len(bits) // 8, "big")
    return header + bytes(lengths) + body


def huffman_decode(blob: bytes) -> bytes:
    if len(blob) < _HEADER:
        raise ValueError("Huffman stream is shorter than its header")
    n = int.from_bytes(blob[:8], "big")
    lengths = list(blob[8:_HEADER])
    if n == 0:
        return b""
    codes = canonical_codes(lengths)
    if not codes:
        raise ValueError("Huffman table is empty")
    body = blob[_HEADER:]
    nbits = len(body) * 8
    bits = bin(int.from_bytes(body, "big"))[2:].zfill(nbits) if body else ""
    max_len = max(l for _c, l in codes.values())
    k = min(max_len, _LUT_BITS)
    # Every k-bit window that starts with a short code maps straight to (symbol, length).
    lut: Dict[str, Tuple[int, int]] = {}
    long_codes: Dict[str, int] = {}
    for sym, (code, length) in codes.items():
        word = format(code, "0%db" % length)
        if length <= k:
            for tail in product("01", repeat=k - length):
                lut[word + "".join(tail)] = (sym, length)
        else:
            long_codes[word] = sym
    bits += "0" * max_len  # so windows near the end are always full
    out = bytearray(n)
    i = 0
    for j in range(n):
        hit = lut.get(bits[i:i + k])
        if hit is not None:
            out[j] = hit[0]
            i += hit[1]
            continue
        for length in range(k + 1, max_len + 1):
            sym = long_codes.get(bits[i:i + length])
            if sym is not None:
                out[j] = sym
                i += length
                break
        else:
            raise ValueError("invalid Huffman code at bit %d" % i)
        if i > nbits:
            raise ValueError("Huffman stream ended early")
    if i > nbits:
        raise ValueError("Huffman stream ended early")
    return bytes(out)
