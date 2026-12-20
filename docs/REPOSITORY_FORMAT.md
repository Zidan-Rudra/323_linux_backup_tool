# Repository format, version 1

This document specifies the on-disk format closely enough to write an independent reader.
Paths are relative to the repository root.

## Layout

```
config.json          repository parameters (JSON)
objects/00 … ff/     256 fan-out directories
objects/ab/<id>      one object per file; <id> is 64 lowercase hex chars starting with "ab"
snapshots/<sid>.json one snapshot per file
tmp/                 scratch space; may be emptied whenever no writer holds the lock
lock                 flock(2) target; contents = JSON describing the last exclusive holder
bksys.pyz            executable copy of the tool (zipapp), optional
bksys.pyz.version    version of that copy
README.txt           human instructions
```

## config.json

```json
{
  "format": "bksys-repo",
  "version": 1,
  "id": "6f1c5c8e-2d55-4c43-9f0e-2a5c3d1b7b55",
  "created": "2026-12-20T04:48:51+06:00",
  "created_by": "bksys-ng 2.0.0",
  "chunk_size": 4194304,
  "compression": "zlib",
  "compression_level": 6
}
```

Readers must refuse `format` values other than `bksys-repo` and `version` values greater than
they support.

## Objects

```
offset  size  field
0       4     magic "BKO1"
4       1     codec: 0 = stored, 1 = zlib (RFC 1950), 2 = xz/lzma (lzma.compress default container),
                     3 = run-length encoding, 4 = canonical Huffman (both below)
5       ...   payload
```

`id = sha256(plaintext)`, written as lowercase hex. A reader must verify the hash after
decompression. The codec is chosen per object: writers fall back to `0` when compression saves
less than 3%.

**Run-length payload (codec 3).** Packets of a control byte c and data: c = 0..127 is followed by
c + 1 literal bytes; c = 128..255 is followed by one byte that repeats c - 125 times (3..130).

**Huffman payload (codec 4).** 8-byte big-endian original length, then 256 bytes giving the code
length of each byte value (0 = absent), then the bit stream, most significant bit first, zero-padded.
Codes are canonical: sorted by (length, byte value), each code is the previous one plus one, shifted
left when the length grows. A single distinct byte value gets length 1.

Objects are typeless; their role comes from what references them:

* **chunk:** raw bytes of a slice of a regular file. Every chunk of a file except the last has the
  same length, which is the repository's `chunk_size` when the file was backed up (or the source
  repository's after a `copy`).
* **tree:** canonical JSON (see below) describing one directory.
* **sysinfo:** canonical JSON produced by `sysinfo.collect_sysinfo`.

### Canonical JSON

`json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)`, ASCII-encoded.
Because ids are hashes of these bytes, encoders must produce them exactly.

## Trees

```json
{"entries":[ <entry>, ... ],"v":1}
```

Entries are sorted by `name` (Python `str` order on surrogate-escaped names). Entry fields:

| Field | Types | Present for | Meaning |
|---|---|---|---|
| `name` | string | all | file name; non-UTF-8 bytes appear as lone surrogates `\udc80`–`\udcff` |
| `type` | string | all | `file`, `dir`, `symlink`, `chardev`, `blockdev`, `fifo`, `socket` |
| `mode` | int | all | `st_mode & 0o7777` |
| `uid`, `gid` | int | all | numeric owner |
| `mtime_ns` | int | all | modification time, ns since the epoch |
| `inode`, `ctime_ns` | int | backups (not imports) | change-detection hints, never restored |
| `size` | int | file | logical size; may exceed the sum of chunks only by trailing holes (never does in v1) |
| `chunks` | [id] | file | ordered chunk ids |
| `hardlink` | string | file with nlink > 1 | group key; entries with equal keys are one inode |
| `stale` | bool | file | file was unreadable; content copied from the parent snapshot |
| `subtree` | id | dir | tree object of the directory's contents |
| `nodescend` | string | dir | `virtual-fs`, `other-fs`, `cachedir`, `unreadable`: contents not (fully) recorded |
| `target` | string | symlink | link target, verbatim |
| `rdev` | int | chardev, blockdev | device number (`os.makedev(major, minor)`) |
| `xattrs` | {name: base64} | any | extended attributes, sorted by name |

## Snapshots

`snapshots/<id>.json`, pretty-printed (not hashed):

```json
{
  "id": "20261220-045032-8a9b",
  "time": "2026-12-20T04:50:32.481265+06:00",
  "hostname": "vm",
  "set": "usr",
  "source": "/usr",
  "tree": "<root tree id>",
  "parent": "20261220-044854-996c",
  "tags": ["scheduled"],
  "excludes": ["/proc/*", "..."],
  "options": {"chunk_size": 4194304, "exclude_caches": true, "one_file_system": false,
              "skip_virtual_fs": true, "xattrs": true},
  "root": {"type": "dir", "mode": 493, "uid": 0, "gid": 0, "mtime_ns": 1797719190000000000},
  "stats": {"files": 140455, "bytes_total": 7193735219, "bytes_read": 0, "new_chunks": 0, "...": "..."},
  "sysinfo": "<id or null>",
  "tool_version": "2.0.0",
  "warnings": []
}
```

* `id` sorts chronologically; the random suffix avoids collisions within one second.
* `time` has microsecond precision, and readers order snapshots by (`time`, `id`).
* `excludes` are the patterns in effect at backup time. Restore with `--delete` evaluates them
  again to decide what it may not delete.
* `parent` is informational: snapshots never depend on each other, since every snapshot
  references complete trees.
* Imported snapshots carry `"options": {"imported_from": "<file name>"}` and the tag `imported`
  (plus `legacy` for bksys 1.x archives).

## Permissions

The repository directory is created with mode `0700`, and object, snapshot and lock files with `0600`,
because a system backup contains every secret on the machine. Readers should warn when the
repository directory is accessible to group or others.

## Compressed files (.bkz)

`bksys compress` writes a standalone format that reuses the object encoding:

```
4 bytes   magic "BKZ1"
4 bytes   permission bits of the original file (big-endian)
8 bytes   original mtime in nanoseconds (big-endian, signed)
8 bytes   original size (big-endian)
32 bytes  SHA-256 of the original contents
frames    4-byte big-endian length + one encoded block ("BKO1" + codec + payload), 4 MiB of input each
4 bytes   zero: end of frames
```

## Invariants a writer must maintain

1. An object file is either complete or absent (write to `tmp/`, then rename).
2. Every object referenced by a snapshot is durable before the snapshot file appears.
3. Objects are only deleted while holding the exclusive lock, after a complete mark phase
   across all snapshots.
4. Snapshot files are replaced atomically (temp file + rename).
