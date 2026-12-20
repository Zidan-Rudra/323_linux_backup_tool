# Architecture

This document explains how bksys-ng is put together and why each design decision was made.
It is written for contributors, and for anyone who wants to trust a backup tool only after
understanding it.

## 1. Module map

```mermaid
flowchart TD
    CLI[cli.py<br/>commands, 1.x flags] --> CFG[config.py]
    CLI --> BK[backup.py]
    CLI --> RS[restore.py]
    CLI --> MT[maintenance.py<br/>prune / check / copy]
    CLI --> RT[retention.py]
    CLI --> DF[diff.py]
    CLI --> AR[archive.py<br/>tar export / import]
    CLI --> HK[hooks.py]
    BK --> EX[excludes.py]
    BK --> SI[sysinfo.py]
    BK --> REPO
    RS --> REPO
    MT --> REPO
    DF --> REPO
    AR --> REPO
    REPO[repository.py<br/>snapshots, selectors, lock] --> ST[store.py<br/>content-addressed objects]
    REPO --> TR[tree.py<br/>Merkle trees]
    REPO --> LK[lock.py]
```

Every module below `cli.py` is a library with no terminal I/O except the optional `Progress`
object, so the engines are tested directly and the CLI stays thin.

## 2. Data model

A repository holds three kinds of things:

| Thing | Identity | Mutable? |
|---|---|---|
| **object** (file chunk, directory tree, sysinfo JSON) | SHA-256 of its plaintext | never; written once, removed only by `prune` |
| **snapshot** (small JSON document) | `YYYYMMDD-HHMMSS-xxxx` | only its tags |
| **config.json** | repository UUID | never |

A snapshot points at one root **tree**. A tree lists one directory's entries, and
sub-directories point at further trees:

```mermaid
flowchart LR
    S1[snapshot A] --> R1[tree /]
    S2[snapshot B] --> R2[tree /]
    R1 --> E[tree /etc]
    R1 --> U[tree /usr]
    R2 --> E2[tree /etc']
    R2 --> U
    U --> C1[(chunk)]
    U --> C2[(chunk)]
    E --> C3[(chunk)]
    E2 --> C3
    E2 --> C4[(chunk')]
```

Between A and B only one file in `/etc` changed. B shares the whole `/usr` tree and every
unchanged chunk with A. This **Merkle property** (equal id means equal content, all the way down)
drives several algorithms:

* **backup:** unchanged directories serialise to the same bytes, so their tree objects already
  exist and nothing is written.
* **diff:** compare two tree ids and skip the sub-tree when they are equal.
* **prune / check / copy:** walk each distinct tree once, however many snapshots reference it.

## 3. Backup pipeline

```mermaid
sequenceDiagram
    participant W as walker (main thread)
    participant P as parent snapshot
    participant Pool as writer threads
    participant S as object store
    W->>W: scandir + lstat, sorted by name
    W->>W: exclude rules / repository / pseudo-fs / CACHEDIR.TAG
    W->>P: same size, mtime, ctime, inode?
    alt unchanged
        P-->>W: reuse chunk ids (file not opened)
    else changed or new
        W->>W: read 4 MiB, SHA-256
        W->>S: claim(id): seen before?
        alt new chunk
            W->>Pool: compress + write (bounded queue)
            Pool->>S: tmp file, rename into objects/xx/
        end
    end
    W->>S: directory tree object (after all children)
    W->>W: wait for pool, capture sysinfo
    W->>S: os.sync()
    W->>S: snapshots/<id>.json (atomic write + fsync)
```

### Change detection

A file is considered unchanged if its **size, mtime, ctime and inode** all match the parent
snapshot's entry. ctime is the important one: it cannot be set from user space, so a program
that restores an old mtime after modifying a file (`touch -r`, some editors, `rsync -t`) still
triggers a re-read. `--full` ignores the parent entirely, for the paranoid or after a
filesystem-level clone.

### Chunking

Files are split into **fixed-size** chunks (4 MiB by default, chosen at `init`). This finds
duplicate files, unchanged regions of files that are modified in place (databases, VM images)
and appended logs. It does *not* find shifted content after an insertion in the middle of a
file. Content-defined chunking (rolling hash) would, but a pure-Python rolling hash runs at
tens of MB/s, which would dominate backup time. It is on the roadmap as an optional C
accelerated path.

### Threads and the GIL

`hashlib`, `zlib` and `lzma` release the GIL for large buffers. The main thread reads and
hashes; a `ThreadPoolExecutor` compresses and writes new chunks. A bounded semaphore
(`2 x threads + 1` chunks) limits memory. Worker errors (for example `ENOSPC`) are captured and
re-raised on the main thread, which aborts the backup before any snapshot is published.

### Crash consistency without per-file fsync

Calling `fsync` on each of hundreds of thousands of objects would be slow. Instead:

1. Objects are written to `tmp/` and renamed into place, so an object file is complete or absent.
2. At the end, one `os.sync()` flushes every object.
3. Only then is the snapshot JSON written (temp file, `fsync`, `rename`, `fsync` of the directory).

If the machine crashes before step 3, no snapshot refers to the new objects. They become garbage
for the next `prune`, and the previous snapshots are untouched. If it crashes after step 3,
everything the snapshot references is on disk.

### What gets skipped, and how restore remembers it

| Reason | Detected by | Directory entry kept? | Recorded as |
|---|---|---|---|
| exclude pattern | `excludes.Rule` (gitignore semantics) | no | snapshot's `excludes` list |
| the repository itself | `(st_dev, st_ino)` of the repository directory | no | (implicit) |
| pseudo filesystem | `/proc/self/mountinfo` fstype | yes, empty | `nodescend: virtual-fs` |
| other filesystem (`one_file_system`) | `st_dev` | yes, empty | `nodescend: other-fs` |
| cache directory | `CACHEDIR.TAG` signature | yes, only the tag | `nodescend: cachedir` |
| unreadable directory | `scandir` error | yes, empty + warning | `nodescend: unreadable` |

The `nodescend` markers matter for restoring with `--delete`, described next.

## 4. Restore

### Atomic replacement

Every non-directory entry is created as `.bksys-<random>.tmp` in the destination directory.
The engine then chowns it, chmods it, sets xattrs and mtime, and `rename(2)`s it over the old
path. Rename is atomic within a filesystem. A process that has the old `libc.so.6` mapped keeps
its old inode, and new processes see the complete new file. This is what makes restoring onto a
running system (`--target /`) reasonable, where 1.x had to warn "do not use the computer".

### Metadata order

`chown` clears the setuid and setgid bits and `security.capability`, so the order is fixed:
**chown → chmod → setxattr → utime**. Directory metadata (especially mtime) is applied after
the directory's children have been written.

### Incremental restore

If the destination already holds a regular file with the snapshot's size and mtime, its content
is left alone and only its metadata is corrected. `--force` disables this. Hard links are
recreated by linking to the first restored path of the group. All-zero chunks (detected by id)
become holes via `seek`, so sparse files stay sparse.

### `--delete` and its guards

After a directory's entries are restored, names present on disk but absent from the snapshot
are deleted, except:

1. **paths the snapshot's exclude rules match.** The excludes are stored in the snapshot and
   evaluated again at restore time, so rolling back a system set that excluded `/home/*` never
   touches `/home`;
2. **mount points** (`os.path.ismount`), and anything on another `st_dev` during recursive
   deletion (`_rmtree_same_fs`);
3. **the repository** being restored from, or any directory containing it;
4. **directories marked `nodescend`**, whose contents were never examined at backup time.

Each guard has its own test in `tests/test_backup_restore.py`.

## 5. Maintenance

* **forget** applies a GFS policy per *(set, host, source)* group. Buckets are hours, days,
  ISO weeks, months and years in local time, and the newest snapshot in each bucket is kept,
  up to N buckets per rule. `keep_within` counts from the newest snapshot of the group.
* **prune** is mark-and-sweep: walk every snapshot's trees (each distinct tree once), collect
  referenced ids in a set of 32-byte keys, and delete every other object. If any tree fails to
  load, prune aborts rather than deleting on a partial mark set.
* **check** verifies that snapshot files parse, that trees decode and that referenced chunks
  exist. `--read-data` decompresses and re-hashes chunks (`--read-data-subset` samples a
  percentage), then maps any damaged chunk back to the file paths that use it.
* **copy** walks a snapshot and transfers only objects missing at the destination,
  re-compressing with the destination's settings.

## 6. Locking

`flock(2)` on `<repo>/lock`: shared for readers (restore, ls, diff, check, export), exclusive for
writers (backup, forget, prune, import, tag, copy destination). flock locks are released by the
kernel when the process dies, so a crashed backup never leaves a stale lock. The exclusive holder
writes its pid, host and command into the lock file, so a blocked user sees who holds it.
`--lock-wait SEC` polls instead of failing at once, which the systemd units use.

## 7. Compression and file security

* **Codecs.** zlib and lzma come from the standard library. Run-length encoding and canonical
  Huffman coding are written from scratch in `codecs.py`. Each block falls back to "stored" when
  compression saves less than 3%, so incompressible data (JPEGs, archives) never grows.
* **Pure-Python speed.** The Huffman encoder joins precomputed bit strings and converts them with
  `int(..., 2)`, both C-level operations. The decoder looks up 12-bit windows in a prebuilt table,
  falling back to a slow path only for longer codes. On 1 MiB of a binary this decodes at 5.9 MB/s,
  3.5 times faster than the textbook bit-by-bit tree walk (1.7 MB/s). That is still far slower than
  zlib, which is why zlib stays the default and `bksys codecs` lets users see the trade-off.
* **Standalone compressor.** `filecompress.py` reuses the object encoding in 4 MiB frames, keeps the
  original's mode and mtime, verifies a whole-file SHA-256, and writes through a temp file + rename.
* **Private by construction.** A system backup holds `/etc/shadow`, SSH host keys and API tokens.
  Repositories are created `0700` and every object, snapshot, lock and export file `0600`, whatever
  the umask; `check` and `backup` warn when an existing repository is open to other users. A test
  runs as the `nobody` user and must be refused.

## 8. Portability decisions

* **Standard library only.** A recovery tool must start on a minimal live USB, which has
  `python3` but no `pip install`.
* **`bksys.pyz` in every repository.** `zipapp` packs the running package into one executable
  file. If bksys itself is running from a zipapp, the archive is copied as is.
* **Linux file names are bytes.** Python decodes them with `surrogateescape`, and trees are
  JSON-encoded with `ensure_ascii=True`, so undecodable bytes round-trip as `\udcXX` escapes.
  Tests use a Latin-1 file name and one with a newline in it.
* **Exact timestamps.** `st_mtime_ns` everywhere, including tar export, which writes PAX
  `mtime` records as decimal strings because a float would lose the nanoseconds.
