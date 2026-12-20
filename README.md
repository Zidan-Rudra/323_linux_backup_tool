# bksys-ng: deduplicating, incremental Linux system backups

`bksys-ng` is a ground-up redesign of [bksys](https://github.com/Jrebort/Linux-System-BackupTool),
a small shell script that backs up a Linux system with `tar` so it can be restored from the
command line when the desktop is broken. The goal is the same: a command-line tool you can
still run from a live USB. What changed is everything underneath it.

* Every backup is a **snapshot** in a **content-addressed repository**.
* Each snapshot behaves like a full backup, but stores only data the repository has never seen.
* Restores are **atomic and incremental**, so rolling back a running system is safe and takes seconds.
* It is pure Python 3 (standard library only, 3.8+), with **no dependencies**.
* Every repository carries a copy of the tool itself (`bksys.pyz`), so recovery needs nothing but `python3`.

## Video demo (4 minutes)

[![Watch the bksys-ng demo](docs/media/poster.jpg)](https://zidan-rudra.github.io/323_linux_backup_tool/#demo)

**[Project page with chapters](https://zidan-rudra.github.io/323_linux_backup_tool/)** · [watch on Google Drive](https://drive.google.com/file/d/1u2uztl_gOJsrh03MF9RSZ5rkKte6ifDT/view?usp=drivesdk) · [download the video](docs/media/bksys-ng-demo.mp4) (MP4, 5.5 MB).
Every terminal line in the video is real output, recorded on a live Ubuntu 24.04 machine: a full-system backup,
an incremental backup, diff, recovery from a simulated attack (deleted files, a defaced page, a planted
backdoor), integrity checks, recovery without installing anything, file-permission security, and the
built-in compression tool.

## How it covers the OS project brief

The project follows the *System Backup Tool* idea (#10) from
[Top 10 Operating System Project Ideas for Beginners](https://www.placementpreparation.io/blog/operating-system-project-ideas-for-beginners/),
whose reference implementation is the original bksys, and also delivers the *Basic File Compression Tool* idea (#8).

| What the brief asks for | Where bksys-ng does it |
|---|---|
| #10: back up and restore a system's files and settings | `backup`, `restore` (whole system or one path), snapshots of `/` including `/etc` |
| #10 skill: file system manipulation | directory walking with `scandir`/`lstat`, hard links, symlinks, sparse files, device nodes, atomic `rename(2)` |
| #10 skill: archiving techniques | content-addressed chunk store, Merkle trees, GNU-tar-compatible `export`/`import` |
| #10 skill: file permissions and security | exact owners, modes, setuid bits, ACLs and capabilities (xattrs); repositories, objects and exports are owner-only (0700/0600); `check` warns about an open repository |
| #10 tools: `tar` / `zip` | PAX tar export readable by plain GNU tar; import of tar archives |
| #8: compress and decompress files with Huffman coding or RLE | both written from scratch in `bksys/codecs.py`; `bksys compress` / `decompress` (.bkz, SHA-256 verified) |
| #8 skill: data compression techniques | `bksys codecs FILE` compares RLE, Huffman, zlib and lzma on real files; repositories can use any of them |

## Skills demonstrated

| Area | Where it shows |
|---|---|
| Linux systems programming | `rename(2)` atomicity, `flock(2)`, `O_NOATIME`, xattrs and file capabilities, sparse files, device nodes, `/proc/self/mountinfo` |
| Storage design | content addressing, Merkle trees, crash-consistent publishing, mark-and-sweep GC, a written [on-disk format spec](docs/REPOSITORY_FORMAT.md) |
| Data compression | canonical Huffman coding and run-length encoding written from scratch, with a table-driven decoder 2-3.5x faster than the textbook one |
| Python engineering | 23 modules, standard library only, threads behind a bounded queue, one-file `zipapp` build |
| Testing | 151 pytest tests with fault injection, exact round-trips of awkward files, real-data validation |
| DevOps | installer with 1.x migration, systemd timers, GitHub Actions CI, JSON output, exit codes |
| Technical writing | this README, [architecture](docs/ARCHITECTURE.md), [recovery guide](docs/RECOVERY.md) |

A real transcript from the validation run (second backup of a 6.7 GiB `/usr`, then a full restore):

```
$ sudo bksys backup --source /usr --set usr
backing up /usr (set 'usr')
created snapshot 20261220-045032-8a9b
  files 140,455 (0 changed, 140,448 unchanged), dirs 15,579, symlinks 10,673, excluded 0
  source size 6.7 GiB, read 0 B, added to repository 0 B in 3s

$ sudo bksys restore latest --target /tmp/val/out
restoring snapshot 20261220-045032-8a9b (2026-12-20 04:50:32) path / -> /tmp/val/out
wrote 140,448 files (6.7 GiB), 0 unchanged, 7 hard links, 10,673 symlinks, 15,579 dirs, deleted 0, errors 0, in 32s
```

## What changed from bksys 1.x

| | bksys 1.x | bksys-ng |
|---|---|---|
| Storage | one `.tar.gz` of the whole system per backup | content-addressed chunks, shared by all snapshots |
| Second backup of an unchanged 6.7 GiB tree | another full archive (minutes, GBs) | **2.7 s, 0 bytes added** |
| Backups per day | one (the file name is the date) | unlimited; select by id, `latest~N` or date |
| Excludes | hard-coded (`# TODO ... bug 1`) | gitignore-style patterns per backup set, CACHEDIR.TAG, pseudo-filesystems detected from `/proc/self/mountinfo` |
| Restore | `tar -x` over the live system ("do not use the computer during recovery") | write-to-temp + `rename(2)`: running programs never see half-written files |
| Re-running a restore | rewrites everything | skips files that already match; 7,962 of 140k files repaired in **3.7 s** |
| Files created after the backup | left behind | removed with `--delete`, which never touches excluded paths, mount points or the repository |
| Restore a single file | not possible | `--path /etc/fstab`, `cat`, `ls`, `find` |
| Retention | delete the oldest archive | grandfather-father-son policy (`--keep-daily 7 --keep-weekly 4 ...`) per backup set |
| Integrity | none | SHA-256 for every chunk; `check --read-data` finds bit rot and names the damaged files |
| Security of the backups | archives get the default umask | repositories, objects and exports are owner-only; `check` warns about an open repository |
| Compression | gzip via tar | zlib, lzma, or Huffman/RLE written from scratch; plus a standalone `compress` tool |
| Metadata | what `tar -p` keeps | owners, modes incl. setuid, ns timestamps, hard links, xattrs (ACLs, file capabilities, SELinux), sparse files, device nodes, FIFOs |
| Settings | appended to `/etc/profile`, removed with `sed '$d'` twice | `/etc/bksys/bksys.conf` |
| Concurrency | none (two runs corrupt each other) | `flock(2)`-based shared/exclusive locks that die with the process |
| Scheduling | manual | systemd timers (daily backup, monthly integrity check) |
| Bare-metal restore | you are on your own | snapshots record partitions, UUIDs, boot mode and packages; restore checks `/etc/fstab` |
| Old archives | n/a | `bksys import Linux_backup@*.tar.gz` turns them into deduplicated snapshots |
| Your muscle memory | `-b -r -l -d -t` | still works (`bksys -b`, `bksys -t 2020-09-23 -r/mnt`, ...) |

## Features

* **Incremental forever.** Unchanged files are recognised by size, mtime, ctime and inode,
  and are never read again. Changed files are split into fixed-size chunks, and only chunks the
  repository lacks are compressed (zlib or lzma, in worker threads) and written.
* **Deduplication** across files, snapshots, backup sets and machines that share a repository.
* **Merkle-tree snapshots.** Directories are hashed like git trees, so `diff`, `prune`,
  `check` and `copy` skip whole unchanged sub-trees.
* **Crash consistency.** All objects are `os.sync()`ed before the snapshot that references them
  is published atomically. An interrupted backup leaves no snapshot behind, only orphaned data
  for `prune` to collect.
* **Safe restores:** atomic replacement, `--dry-run`, partial restores, a confirmation prompt
  for `/`, and a guarded `--delete` (see [Safety](#safety)).
* **Retention policies** (`forget`) and **mark-and-sweep garbage collection** (`prune`).
* **Off-site copies.** `bksys copy --to /mnt/nas/bksys` transfers only missing objects (3-2-1 rule).
* **No lock-in.** `bksys export latest system.tar.gz` writes a standard PAX tar file with xattrs,
  which plain GNU tar can restore.
* **Hooks** before and after each backup (database dumps, notifications), with failure handling.
* **Live-USB friendly.** `python3 /media/usb/bksys/bksys.pyz -R /media/usb/bksys restore ...`
* **A file compression tool** (`bksys compress` / `decompress`) built on Huffman coding and
  run-length encoding written from scratch, and `bksys codecs` to compare them with zlib and lzma.
* `--json` output for listing, inspection and maintenance commands, for scripts and monitoring.

## Quick start

```sh
git clone https://github.com/Zidan-Rudra/323_linux_backup_tool.git && cd 323_linux_backup_tool
sudo ./install.sh --repo /mnt/backup/bksys --enable-timer   # asks for the path if omitted
sudo bksys backup                                            # first run is a full backup
sudo bksys snapshots
```

Without installing, straight from the source tree:

```sh
sudo python3 -m bksys -R /mnt/backup/bksys init
sudo python3 -m bksys -R /mnt/backup/bksys backup --source / --exclude '/proc/*' --exclude '/sys/*'
```

Or build one self-contained executable file and copy it anywhere: `make build` creates `dist/bksys`.

## Commands

| Command | What it does |
|---|---|
| `init` | create a repository (compression and chunk size are fixed here) |
| `backup [--set NAME] [--tag T] [--dry-run] [--full]` | snapshot every configured set (or one); `--source DIR` for ad-hoc backups |
| `snapshots [--set S] [--tag T]` | list snapshots (alias `list`) |
| `ls SNAP [PATH] [-l] [-r]` | browse a snapshot |
| `find SNAP\|all PATTERN` | search by file name or path glob |
| `cat SNAP PATH` | print one file from a snapshot |
| `diff SNAP1 SNAP2 [--path P] [--stat]` | added / removed / modified / metadata-only changes |
| `restore SNAP --target DIR [--path P] [--delete] [--dry-run]` | restore all or part of a snapshot |
| `forget [SNAP...] [--keep-* N] [--prune]` | remove snapshots by id or by policy |
| `prune [--dry-run]` | delete data no snapshot references |
| `check [--read-data \| --read-data-subset PCT]` | verify structure and checksums |
| `stats` | stored size and space-saving ratio |
| `info [SNAP] [--packages [--manual]]` | snapshot details, OS, kernel, boot mode, package list |
| `tag SNAP --add T --remove T` | label snapshots (`keep` protects one from retention) |
| `export SNAP OUT.tar[.gz\|.xz\|.bz2]\|-` | write a standard tar archive |
| `import ARCHIVE...` | ingest tar archives (bksys 1.x archives are dated from their name) |
| `copy --to REPO [SNAP...]` | replicate snapshots to a second repository |
| `codecs FILE...` | compare RLE, Huffman, zlib and lzma on your files (ratio and speed) |
| `compress FILE... [--codec C]` | compress files to `.bkz` (Huffman by default), keeping permissions and mtime |
| `decompress FILE.bkz...` | restore `.bkz` files, verifying their SHA-256 |
| `check-fstab --target DIR` | check that the UUIDs in `DIR/etc/fstab` exist on this machine |
| `config` | show the effective configuration |

Snapshot selectors: `latest`, `latest~N`, `oldest`, an id or unique prefix, or a date (`2026-12-01` or the
1.x style `2026-12-1`), which picks the newest snapshot of that day.

Exit codes: `0` ok, `1` error, `2` usage, `3` finished with warnings (for example unreadable files),
`4` repository locked, `130` interrupted.

## Configuration

`/etc/bksys/bksys.conf` (see the fully commented [`etc/bksys.conf.example`](etc/bksys.conf.example)):

```ini
[repository]
path = /mnt/backup/bksys
compression = zlib

[set system]
source = /
exclude =
    /proc/*
    /sys/*
    /home/*        ; like 1.x, a system rollback leaves personal files alone

[set home]
source = /home
exclude =
    /*/.cache
    node_modules/

[retention]
keep_daily = 7
keep_weekly = 4
keep_monthly = 6
auto_forget = yes
```

Exclude patterns are relative to the set's source. `/x/*` keeps directory `x` but drops its
contents. A pattern without `/` matches a name at any depth. A trailing `/` matches directories
only, `**` spans directories, and `!pattern` re-includes something an earlier rule excluded.

## Recovering a machine

The short version (the full guide is [docs/RECOVERY.md](docs/RECOVERY.md)):

```sh
# boot any live USB, then:
sudo mount /dev/nvme0n1p2 /mnt                 # the root filesystem to repair (or a new one)
sudo mount /dev/sdb1 /media/backup             # the backup disk
sudo python3 /media/backup/bksys/bksys.pyz -R /media/backup/bksys restore latest --target /mnt --delete
# bksys checks /mnt/etc/fstab against the disks present and prints the boot-loader steps
```

## Safety

Restoring is the dangerous half of a backup tool, so these rules hold in the code and are
covered by tests:

* Backups contain every secret on the machine (`/etc/shadow`, SSH keys), so a new repository is
  created owner-only (`0700`), its objects and snapshot files `0600`, and `export` writes `0600`
  archives, whatever the umask. `check` and `backup` warn if a repository is open to other users.
* No file is ever half-written: content goes to a temporary file in the same directory,
  ownership, mode, xattrs and times are applied, and then the file is `rename(2)`d into place.
* `--delete` never removes paths that the snapshot's own exclude rules match, mount points, other
  filesystems, the repository being restored from, or anything inside directories the backup could
  not read. A snapshot that excluded `/home/*` therefore can't wipe `/home` during a rollback.
* Restoring onto the running root (`--target /`) asks for confirmation unless `--yes` is given.
* `prune` aborts if any snapshot's trees cannot be read, instead of deleting on incomplete information.
* `forget` refuses an empty policy, and `keep_within` is measured from the newest snapshot, not
  from today. If backups silently stopped months ago, the last good snapshots survive.

## Performance

Measured in this project's validation run on a 2-vCPU cloud VM (zlib level 6, 4 MiB chunks),
against a real `/usr` tree of 6.7 GiB in 166,708 entries:

| Operation | Time | Notes |
|---|---|---|
| first backup | 91 s | 6.7 GiB read, 2.5 GiB stored (about 75 MiB/s) |
| second backup, nothing changed | 2.7 s | 0 bytes read |
| full restore to an empty directory | 32 s | content, modes, owners, ns mtimes, links: identical |
| in-place repair after deleting 8k files, adding 2, `chmod 777` on one | 3.7 s | only damaged files rewritten, extras deleted |
| `check --read-data` (120k chunks) | 28 s | every chunk decompressed and SHA-256 verified |

## How it works

```
 source tree ──scan──► entries ──unchanged?──► reuse chunk ids from parent snapshot
                         │
                         └─changed──► read 4 MiB chunks ─► SHA-256 ─► new? ─► compress ─► objects/ab/abcd…
                                                                       (worker threads)
 directory entries ─► canonical JSON ─► tree object (its id covers the whole sub-tree)
 root tree id + stats + sysinfo ─► os.sync() ─► snapshots/<id>.json (atomic)
```

Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). On-disk format: [docs/REPOSITORY_FORMAT.md](docs/REPOSITORY_FORMAT.md).

## Project layout

```
bksys/
  cli.py          argument parsing, commands, 1.x flag translation
  config.py       /etc/bksys/bksys.conf parsing and validation
  repository.py   repository layout, snapshots, selectors, recovery-tool builder
  store.py        content-addressed object store (compression, integrity)
  tree.py         Merkle directory trees and entry metadata
  backup.py       scanner, change detection, threaded chunk writer
  restore.py      atomic restore, metadata application, guarded --delete
  excludes.py     pattern engine, pseudo-filesystem and CACHEDIR.TAG detection
  retention.py    GFS retention policies
  maintenance.py  prune (mark & sweep), check, copy, stats
  diff.py         snapshot comparison
  codecs.py       Huffman coding and run-length encoding, written from scratch
  filecompress.py the .bkz file compressor and the codec benchmark
  archive.py      tar export and import (incl. bksys 1.x archives)
  sysinfo.py      OS/partition/package capture, fstab UUID check
  hooks.py, lock.py, progress.py, log.py, util.py, errors.py
tests/            151 pytest tests (unit, integration and CLI end-to-end)
systemd/          backup and integrity-check services and timers
docs/             architecture, repository format, recovery guide,
                  GitHub Pages site (index.html) and the demo video (media/)
install.sh, uninstall.sh, Makefile, pyproject.toml
```

## Testing

```sh
make test        # as a normal user
make test-root   # also covers ownership, setuid bits and device nodes
make lint
```

The suite builds a source tree that has every awkward case: hard links, a setuid binary,
absolute and dangling symlinks, a FIFO, a sparse file, duplicate files, non-UTF-8 and
newline-containing names, binary xattrs, a CACHEDIR.TAG directory and a private directory.
Every backup and restore round-trip must reproduce that tree exactly, down to nanosecond mtimes.
Other tests corrupt chunks and delete trees on purpose to check that `check` and `prune` react
correctly. The CLI tests run the copy of `bksys.pyz` stored in a repository as a separate
process with no configuration, the way you would from a live USB.

## Roadmap

* Client-side encryption (AES-GCM through an optional dependency, with the key wrapped by a passphrase)
* Pack files that bundle small objects, for slow or object-store backends
* Remote repositories over SFTP and S3-compatible storage
* Content-defined chunking (better deduplication for files with inserted bytes, such as VM images)
* `bksys mount` (read-only FUSE view of all snapshots)
* Parallel restore

## Credits and license

Inspired by and compatible with the original
[bksys](https://github.com/Jrebort/Linux-System-BackupTool) by jrebort. Repository design ideas are
borrowed from git, restic and borg. bksys-ng is new code, released under the MIT license (see
`LICENSE`).
