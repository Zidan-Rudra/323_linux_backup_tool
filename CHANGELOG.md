# Changelog

## 2.0.0 (bksys-ng)

A complete redesign of bksys 1.x.

### Added
- Content-addressed, deduplicated repository with SHA-256 integrity for every object
- Incremental-forever backups with parent-snapshot change detection (size, mtime, ctime, inode)
- Merkle directory trees: fast diff, prune, check and copy
- Backup sets with gitignore-style excludes, CACHEDIR.TAG support and pseudo-filesystem detection
- Atomic, incremental restore preserving owners, modes, ns mtimes, hard links, xattrs, sparse files,
  device nodes and FIFOs
- Guarded `--delete` restore (never touches excluded paths, mount points or the repository)
- Partial restore (`--path`), `ls`, `find`, `cat`, `diff`, `info`, `tag`
- GFS retention (`forget`) and mark-and-sweep garbage collection (`prune`)
- `check --read-data` with damaged-file reporting; `copy` between repositories
- Tar `export`, and `import` of tar archives including bksys 1.x `Linux_backup@DATE.tar.gz`
- System metadata capture (OS, partitions, fstab, boot mode, packages) and `check-fstab`
- Pre/post/failure hooks, flock-based locking, JSON output, progress display, rotating log file
- Self-contained `bksys.pyz` recovery tool stored in every repository
- Huffman coding and run-length encoding written from scratch, as repository codecs and as a
  standalone file compressor (`compress`, `decompress`, `.bkz` format); `codecs` benchmark command
- Owner-only repositories (0700), objects, snapshot files and exports (0600); permission warnings
- `/etc/bksys/bksys.conf`, systemd timers, installer with 1.x migration, 151 tests, CI

### Changed
- 1.x flags (`-b`, `-r[PATH]`, `-l`, `-d`, `-t DATE`, `-v`) are translated to the new commands
- Restoring onto `/` now asks for confirmation

### Removed
- `/etc/profile` modifications (`export Bkdir=...`); `-p` points to the config file instead

## 1.0.0 (bksys, 2020-09-23)
- Original shell script by jrebort: tar-based backup, restore with progress, list, delete by date.
