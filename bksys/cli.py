"""Command-line interface.

    bksys [global options] <command> [options]

Run `bksys --help` or `bksys <command> --help` for details. The original
script's flags (-b, -r[PATH], -l, -d, -t DATE, -v) still work and are
translated to the new commands.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import logging
import os
import sys
import time
from typing import List, Optional

from . import __version__
from .errors import BksysError, ConfigError, RepositoryError
from .progress import Progress
from .repository import Repository, Snapshot
from .util import (format_duration, human_bytes, parse_duration, parse_iso, parse_size,
                   safe_display)

log = logging.getLogger("bksys")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_WARNINGS = 3

EPILOG = """\
snapshot selectors:  latest | latest~N | oldest | <id or unique prefix> | YYYY-MM-DD

examples:
  bksys init                               create the repository from the config file
  bksys backup                             back up every configured set
  bksys snapshots                          list snapshots
  bksys diff latest~1 latest               what changed since the previous backup
  bksys restore latest --target /mnt --delete
                                           roll a mounted root filesystem back
  bksys restore 2026-12-01 --path /etc/nginx --target /
                                           bring back one directory from a given day
  bksys forget --keep-daily 7 --keep-weekly 4 --prune
  bksys check --read-data                  verify every byte in the repository
  bksys compress notes.txt                 Huffman-compress a file to notes.txt.bkz
  bksys codecs /usr/share/dict/words       compare rle, huffman, zlib and lzma on a file

legacy flags from bksys 1.x:  -b  -l  -r[PATH]  -d  -t DATE  -v
"""


# ====================================================================== legacy
_GLOBAL_WITH_VALUE = ("-c", "--config", "-R", "--repo", "--lock-wait")
_GLOBAL_FLAGS = ("-q", "--quiet", "--json", "--no-progress", "--verbose", "-vv")


def translate_legacy(argv: List[str]) -> Optional[List[str]]:
    """Map the 1.x getopt interface ("t:br::ld::vp") onto the new commands.

    New-style global options may come first: `bksys -c my.conf -b` works.
    """
    if not argv:
        return None
    if argv in (["-v"], ["-V"]):
        return ["version"]
    prefix: List[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in _GLOBAL_WITH_VALUE and i + 1 < len(argv):
            prefix += argv[i:i + 2]
            i += 2
        elif tok in _GLOBAL_FLAGS or any(tok.startswith(o + "=") for o in _GLOBAL_WITH_VALUE if o.startswith("--")):
            prefix.append(tok)
            i += 1
        else:
            break
    rest = _translate_legacy_tail(argv[i:])
    return None if rest is None else prefix + rest


def _translate_legacy_tail(argv: List[str]) -> Optional[List[str]]:
    if not argv:
        return None
    first = argv[0]
    is_legacy = (first in ("-b", "-l", "-d", "-p")
                 or (first.startswith("-r") and first != "-R")
                 or first.startswith("-t"))
    if not is_legacy:
        return None
    date = None
    action = None
    restore_path = None
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "-t":
            if i + 1 >= len(argv):
                raise BksysError("option -t needs a date, e.g. -t 2020-09-23")
            date = argv[i + 1]
            i += 2
            continue
        if tok.startswith("-t"):
            date = tok[2:]
        elif tok == "-b":
            action = "backup"
        elif tok == "-l":
            action = "list"
        elif tok.startswith("-d"):
            action = "delete"
        elif tok.startswith("-r") and tok != "-R":
            action = "restore"
            restore_path = tok[2:] or None
        elif tok in ("-v", "-V"):
            action = "version"
        elif tok == "-p":
            action = "path"
        else:
            raise BksysError("unknown legacy option %r; see 'bksys --help'" % tok)
        i += 1
    if action == "backup":
        return ["backup"]
    if action == "list":
        return ["snapshots"]
    if action == "version":
        return ["version"]
    if action == "restore":
        return ["restore", date or "latest", "--target", restore_path or "/"]
    if action == "delete":
        return ["forget", date or "oldest", "--prune"]
    if action == "path":
        raise BksysError("the storage path now lives in /etc/bksys/bksys.conf "
                         "([repository] path = ...); edit it there")
    raise BksysError("legacy option -t needs -r or -d")


# ====================================================================== helpers
class Ctx:
    def __init__(self, args):
        self.args = args
        self._config = None

    @property
    def config(self):
        if self._config is None:
            from .config import load_config
            self._config = load_config(self.args.config)
        return self._config

    def repo_path(self) -> str:
        path = self.args.repo or os.environ.get("BKSYS_REPO") or self.config.repository
        if not path:
            raise ConfigError("no repository configured: pass -R PATH, set BKSYS_REPO, "
                              "or set [repository] path in %s" % (self.config.path or "/etc/bksys/bksys.conf"))
        return path

    def open_repo(self) -> Repository:
        return Repository.open(self.repo_path())

    def progress(self, label: str, total: Optional[int] = None) -> Optional[Progress]:
        if self.args.no_progress or self.args.quiet or self.args.json:
            return None
        p = Progress(label, total)
        return p if p.enabled else None

    def out(self, text: str = "") -> None:
        """Human-readable output. With --json it goes to stderr so stdout stays parseable."""
        if not self.args.quiet:
            print(text, file=sys.stderr if self.args.json else sys.stdout)

    def emit_json(self, obj) -> None:
        print(json.dumps(obj, indent=2, sort_keys=True, default=str))


def _short_time(s: Snapshot) -> str:
    return s.datetime.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _table(rows: List[List[str]], headers: List[str], right: frozenset = frozenset()) -> str:
    widths = [len(h) for h in headers]
    for r in rows:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], len(c))

    def fmt(r):
        return "  ".join(c.rjust(widths[i]) if i in right else c.ljust(widths[i])
                         for i, c in enumerate(r)).rstrip()

    lines = [fmt(headers), fmt(["-" * w for w in widths])] + [fmt(r) for r in rows]
    return "\n".join(lines)


def _confirm(prompt: str, expected: str) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        return input(prompt).strip() == expected
    except EOFError:
        return False


# ====================================================================== commands
def cmd_version(ctx: Ctx) -> int:
    print("bksys-ng %s (python %s)" % (__version__, sys.version.split()[0]))
    return EXIT_OK


def cmd_init(ctx: Ctx) -> int:
    cfg = ctx.config
    a = ctx.args
    chunk = parse_size(a.chunk_size) if a.chunk_size else cfg.chunk_size
    repo = Repository.init(ctx.repo_path(), a.compression or cfg.compression,
                           a.level if a.level is not None else cfg.compression_level, chunk)
    if ctx.args.json:
        ctx.emit_json(repo.meta)
    else:
        ctx.out("created repository %s" % repo.path)
        ctx.out("  compression %s (level %d), chunk size %s" % (
            repo.meta["compression"], repo.meta["compression_level"], human_bytes(repo.chunk_size)))
        ctx.out("  recovery tool: %s/bksys.pyz" % repo.path)
        ctx.out("  permissions: owner only (700), because backups contain private files")
    return EXIT_OK


def cmd_backup(ctx: Ctx) -> int:
    from .backup import BackupEngine, BackupOptions
    from .config import BackupSet
    from .hooks import run_hook

    a = ctx.args
    cfg = ctx.config
    if a.source:
        bset = BackupSet(name=(a.set[0] if a.set else "adhoc"), source=os.path.abspath(a.source),
                         excludes=list(a.exclude or []), capture_sysinfo=False)
        sets = [bset]
    else:
        names = a.set or list(cfg.sets)
        sets = [cfg.get_set(n) for n in names]
    repo = ctx.open_repo()
    results = []
    worst = EXIT_OK
    with repo.lock(exclusive=True, wait=a.lock_wait):
        for problem in repo.permission_problems():
            log.warning("%s", problem)
        repo.clean_tmp()
        try:
            repo.write_recovery_tool()
        except (OSError, RepositoryError) as exc:
            log.warning("could not update the recovery tool in the repository: %s", exc)
        for bset in sets:
            if bset.source == "/" and os.geteuid() != 0 and not a.dry_run:
                log.warning("backing up / without root: many system files will be unreadable")
            env = {"BKSYS_SET": bset.name, "BKSYS_SOURCE": bset.source, "BKSYS_REPO": repo.path}
            opts = BackupOptions(
                source=bset.source, set_name=bset.name,
                excludes=list(bset.excludes) + ([] if a.source else list(a.exclude or [])),
                one_file_system=a.one_file_system or bset.one_file_system,
                skip_virtual_fs=bset.skip_virtual_fs, exclude_caches=bset.exclude_caches,
                xattrs=bset.xattrs, capture_sysinfo=bset.capture_sysinfo and not a.no_sysinfo,
                tags=list(bset.tags) + list(a.tag or []), dry_run=a.dry_run,
                threads=cfg.threads if a.threads is None else a.threads, force_full=a.full,
            )
            try:
                if not a.dry_run:
                    run_hook("pre_backup", cfg.hooks.pre_backup, env, cfg.hooks.timeout)
            except BksysError as exc:
                if cfg.hooks.abort_on_failure:
                    _failure_hook(cfg, env, exc)
                    raise
                log.warning("%s (continuing: abort_on_failure = no)", exc)
            ctx.out("backing up %s (set '%s')%s" % (bset.source, bset.name, " [dry run]" if a.dry_run else ""))
            try:
                snap = BackupEngine(repo, opts, ctx.progress("backup")).run()
            except BksysError as exc:
                _failure_hook(cfg, env, exc)
                raise
            status = "warnings" if snap.stats.get("errors") else "success"
            if not a.dry_run:
                try:
                    run_hook("post_backup", cfg.hooks.post_backup,
                             dict(env, BKSYS_SNAPSHOT=snap.id, BKSYS_STATUS=status), cfg.hooks.timeout)
                except BksysError as exc:
                    log.warning("%s", exc)
            results.append(snap)
            if snap.stats.get("errors"):
                worst = EXIT_WARNINGS
            _print_backup_summary(ctx, snap, a.dry_run)

        if not a.dry_run and cfg.auto_forget and not cfg.retention.is_empty() and not a.source:
            from .maintenance import prune
            from .retention import plan_forget
            keep, remove, _ = plan_forget(repo.list_snapshots(), cfg.retention)
            for s in remove:
                repo.delete_snapshot(s.id)
            if remove:
                ctx.out("retention: forgot %d snapshot(s) (%s)" % (len(remove), cfg.retention.describe()))
            if remove and cfg.auto_prune:
                res = prune(repo)
                ctx.out("prune: freed %s" % human_bytes(res.removed_bytes))
    if a.json:
        ctx.emit_json([s.to_dict() for s in results])
    return worst


def _failure_hook(cfg, env, exc) -> None:
    from .hooks import run_hook
    try:
        run_hook("on_failure", cfg.hooks.on_failure,
                 dict(env, BKSYS_STATUS="failed", BKSYS_ERROR=str(exc)), cfg.hooks.timeout)
    except BksysError as hook_exc:
        log.warning("%s", hook_exc)


def _print_backup_summary(ctx: Ctx, snap: Snapshot, dry_run: bool) -> None:
    if ctx.args.json:
        return
    st = snap.stats
    ctx.out("%s snapshot %s" % ("would create" if dry_run else "created", snap.id))
    ctx.out("  files %s (%s changed, %s unchanged), dirs %s, symlinks %s, excluded %s" % (
        format(st["files"], ","), format(st["files_changed"], ","), format(st["files_unchanged"], ","),
        format(st["dirs"], ","), format(st["symlinks"], ","), format(st["excluded"], ",")))
    added = st["new_chunk_bytes_raw"] if dry_run else st["new_chunk_bytes_stored"]
    ctx.out("  source size %s, read %s, added to repository %s%s in %s" % (
        human_bytes(st["bytes_total"]), human_bytes(st["bytes_read"]), human_bytes(added),
        " (before compression)" if dry_run else "", format_duration(st["duration"])))
    if st.get("errors"):
        ctx.out("  %d warning(s); the first ones:" % st["errors"])
        for w in snap.warnings[:5]:
            ctx.out("    " + w)


def _filter_snaps(snaps, a):
    if getattr(a, "set", None):
        snaps = [s for s in snaps if s.set in a.set]
    if getattr(a, "tag", None):
        snaps = [s for s in snaps if set(a.tag) & set(s.tags)]
    if getattr(a, "host", None):
        snaps = [s for s in snaps if s.hostname == a.host]
    return snaps


def cmd_snapshots(ctx: Ctx) -> int:
    repo = ctx.open_repo()
    with repo.lock(exclusive=False, wait=ctx.args.lock_wait):
        snaps = _filter_snaps(repo.list_snapshots(), ctx.args)
    if ctx.args.json:
        ctx.emit_json([s.to_dict() for s in snaps])
        return EXIT_OK
    if not snaps:
        ctx.out("no snapshots")
        return EXIT_OK
    rows = []
    for s in snaps:
        st = s.stats
        rows.append([s.id, _short_time(s), s.set, s.hostname, s.source,
                     format(st.get("files", 0), ","), human_bytes(st.get("bytes_total", 0)),
                     human_bytes(st.get("new_chunk_bytes_stored", 0)), ",".join(s.tags)])
    ctx.out(_table(rows, ["ID", "Date", "Set", "Host", "Source", "Files", "Size", "Added", "Tags"],
                   right=frozenset({5, 6, 7})))
    ctx.out("%d snapshot(s)" % len(snaps))
    return EXIT_OK


def _format_entry_long(path: str, e) -> str:
    from .tree import mode_string
    mtime = time.strftime("%Y-%m-%d %H:%M", time.localtime(e.get("mtime_ns", 0) / 1e9))
    size = e.get("size", 0)
    name = safe_display(path)
    if e["type"] == "symlink":
        name += " -> " + safe_display(e.get("target", ""))
    return "%s %5s %5s %10s %s %s" % (mode_string(e), e.get("uid", ""), e.get("gid", ""),
                                      format(size, ","), mtime, name)


def cmd_ls(ctx: Ctx) -> int:
    a = ctx.args
    repo = ctx.open_repo()
    with repo.lock(exclusive=False, wait=a.lock_wait):
        snap = repo.resolve(a.snapshot)
        entry = repo.lookup(snap.tree, a.path)
        if entry is None:
            raise BksysError("%s does not exist in snapshot %s" % (a.path, snap.id))
        base = "/" + a.path.strip("/") if a.path.strip("/") else "/"
        if entry["type"] != "dir":
            items = [(base, entry)]
        elif a.recursive:
            items = repo.walk(entry["subtree"], base)
        else:
            from .util import join_rel
            items = [(join_rel(base, e["name"]), e) for e in repo.load_tree(entry["subtree"])]
        out = []
        for p, e in items:
            if a.json:
                out.append(dict(e, path=p))
            elif a.long:
                print(_format_entry_long(p, e))
            else:
                print(safe_display(p) + ("/" if e["type"] == "dir" else ""))
    if a.json:
        ctx.emit_json(out)
    return EXIT_OK


def cmd_find(ctx: Ctx) -> int:
    a = ctx.args
    repo = ctx.open_repo()
    found = 0
    with repo.lock(exclusive=False, wait=a.lock_wait):
        snaps = [repo.resolve(a.snapshot)] if a.snapshot != "all" else repo.list_snapshots()
        for snap in snaps:
            for p, e in repo.walk(snap.tree):
                target = p if "/" in a.pattern else p.rsplit("/", 1)[-1]
                if fnmatch.fnmatchcase(target, a.pattern):
                    found += 1
                    prefix = snap.id + "  " if len(snaps) > 1 else ""
                    print(prefix + (_format_entry_long(p, e) if a.long else safe_display(p)))
    if not found:
        ctx.out("no matches")
    return EXIT_OK if found else EXIT_ERROR


def cmd_cat(ctx: Ctx) -> int:
    a = ctx.args
    repo = ctx.open_repo()
    with repo.lock(exclusive=False, wait=a.lock_wait):
        snap = repo.resolve(a.snapshot)
        e = repo.lookup(snap.tree, a.path)
        if e is None or e["type"] != "file":
            raise BksysError("%s is not a regular file in snapshot %s" % (a.path, snap.id))
        out = sys.stdout.buffer
        for c in e.get("chunks", []):
            out.write(repo.store.get(c))
        out.flush()
    return EXIT_OK


def cmd_diff(ctx: Ctx) -> int:
    from .diff import diff_trees, summarize
    a = ctx.args
    repo = ctx.open_repo()
    with repo.lock(exclusive=False, wait=a.lock_wait):
        s1, s2 = repo.resolve(a.snap1), repo.resolve(a.snap2)
        t1 = repo.lookup(s1.tree, a.path)
        t2 = repo.lookup(s2.tree, a.path)
        changes = list(diff_trees(repo, t1.get("subtree") if t1 else None,
                                  t2.get("subtree") if t2 else None,
                                  "/" + a.path.strip("/") if a.path.strip("/") else "/"))
    counts = summarize(changes)
    if a.json:
        ctx.emit_json({"from": s1.id, "to": s2.id, "summary": counts,
                       "changes": [{"change": c, "path": p} for c, p, _x, _y in changes]})
        return EXIT_OK
    if not a.stat:
        for code, p, x, y in changes:
            extra = ""
            if code == "M" and x and y and "size" in y:
                extra = "  (%s -> %s)" % (human_bytes(x.get("size", 0)), human_bytes(y.get("size", 0)))
            print("%s %s%s" % (code, safe_display(p), extra))
    ctx.out("%s -> %s: %d added, %d removed, %d modified, %d metadata-only, %d type changes" % (
        s1.id, s2.id, counts["+"], counts["-"], counts["M"], counts["m"], counts["T"]))
    return EXIT_OK


def cmd_restore(ctx: Ctx) -> int:
    from .restore import RestoreEngine, RestoreOptions
    from .sysinfo import fstab_uuid_report
    a = ctx.args
    repo = ctx.open_repo()
    target = os.path.abspath(a.target)
    live_root = os.path.realpath(target) == "/"
    with repo.lock(exclusive=False, wait=a.lock_wait):
        snap = repo.resolve(a.snapshot, getattr(a, "set_filter", None))
        if live_root and not a.dry_run and not a.yes:
            ctx.out("You are about to restore snapshot %s (%s) onto the RUNNING system at /." % (
                snap.id, _short_time(snap)))
            if a.delete:
                ctx.out("--delete is set: files created since then will be REMOVED "
                        "(paths the snapshot excluded, like %s, are left alone)."
                        % (", ".join(snap.excludes[:3]) or "none"))
            ctx.out("Restoring from a live USB onto a mounted disk is safer; see docs/RECOVERY.md.")
            if not _confirm("Type 'restore' to continue: ", "restore"):
                raise BksysError("aborted (use --yes to skip this question in scripts)")
        opts = RestoreOptions(target=target, path=a.path, delete=a.delete, dry_run=a.dry_run,
                              force=a.force, owners=False if a.no_owners else None,
                              xattrs=not a.no_xattrs, sparse=not a.no_sparse)
        if a.dry_run and not a.verbose:
            logging.getLogger("bksys").handlers[0].setLevel(logging.INFO)
        ctx.out("restoring snapshot %s (%s) path %s -> %s%s" % (
            snap.id, _short_time(snap), a.path, target, " [dry run]" if a.dry_run else ""))
        engine = RestoreEngine(repo, snap, opts, ctx.progress("restore"))
        start = time.monotonic()
        stats = engine.run()
    elapsed = time.monotonic() - start
    if a.json:
        ctx.emit_json(dict(stats.to_dict(), snapshot=snap.id, problems=engine.problems))
    else:
        verb = "would write" if a.dry_run else "wrote"
        ctx.out("%s %s files (%s), %s unchanged, %s hard links, %s symlinks, %s dirs, deleted %s, "
                "errors %s, in %s" % (
                    verb, format(stats.files_written, ","), human_bytes(stats.bytes_written),
                    format(stats.files_unchanged, ","), stats.hardlinks, format(stats.symlinks, ","),
                    format(stats.dirs, ","), format(stats.deleted, ","), stats.errors,
                    format_duration(elapsed)))
    if not a.dry_run and not live_root and a.path.strip("/") == "" and snap.source == "/":
        problems = fstab_uuid_report(target)
        if problems and not a.json:
            ctx.out("\nfstab check:")
            for p in problems:
                ctx.out("  ! " + p)
            ctx.out("  Fix %s/etc/fstab (see 'blkid') before rebooting." % target.rstrip("/"))
        if not a.json:
            ctx.out("\nIf this disk must boot, reinstall the boot loader from a chroot:\n"
                    "  for d in dev proc sys run; do mount --rbind /$d %s/$d; done\n"
                    "  chroot %s grub-install /dev/<disk> && chroot %s update-grub\n"
                    "(details: docs/RECOVERY.md)" % (target.rstrip("/"), target, target))
    return EXIT_WARNINGS if stats.errors else EXIT_OK


def cmd_forget(ctx: Ctx) -> int:
    from .maintenance import prune
    from .retention import Policy, plan_forget
    a = ctx.args
    repo = ctx.open_repo()
    policy = Policy(keep_last=a.keep_last or 0, keep_hourly=a.keep_hourly or 0,
                    keep_daily=a.keep_daily or 0, keep_weekly=a.keep_weekly or 0,
                    keep_monthly=a.keep_monthly or 0, keep_yearly=a.keep_yearly or 0,
                    keep_within=parse_duration(a.keep_within) if a.keep_within else None,
                    keep_tags=list(a.keep_tag or []))
    with repo.lock(exclusive=True, wait=a.lock_wait):
        if a.snapshots:
            remove = []
            for sel in a.snapshots:
                s = repo.resolve(sel, a.set[0] if a.set and len(a.set) == 1 else None)
                if s.id not in {r.id for r in remove}:
                    remove.append(s)
            keep, reasons = [], {}
        else:
            if policy.is_empty():
                policy = ctx.config.retention
                if policy.is_empty():
                    raise BksysError("no snapshots given and no retention policy "
                                     "(use --keep-* options or [retention] in the config)")
            snaps = _filter_snaps(repo.list_snapshots(), a)
            keep, remove, reasons = plan_forget(snaps, policy)
            ctx.out("policy: %s" % policy.describe())
        if a.json:
            ctx.emit_json({"keep": [{"id": s.id, "reasons": reasons.get(s.id, [])} for s in keep],
                           "remove": [s.id for s in remove], "dry_run": a.dry_run})
        else:
            for s in keep:
                ctx.out("keep    %s  %s  [%s]" % (s.id, _short_time(s), ", ".join(reasons.get(s.id, []))))
            for s in remove:
                ctx.out("%s  %s  %s" % ("would remove" if a.dry_run else "remove ", s.id, _short_time(s)))
        if a.dry_run:
            return EXIT_OK
        for s in remove:
            repo.delete_snapshot(s.id)
        if a.prune and remove:
            res = prune(repo)
            ctx.out("pruned %d objects, freed %s" % (res.removed_objects, human_bytes(res.removed_bytes)))
        elif remove:
            ctx.out("data is freed by 'bksys prune'")
    return EXIT_OK


def cmd_prune(ctx: Ctx) -> int:
    from .maintenance import prune
    repo = ctx.open_repo()
    with repo.lock(exclusive=True, wait=ctx.args.lock_wait):
        res = prune(repo, dry_run=ctx.args.dry_run)
    if ctx.args.json:
        ctx.emit_json(res.to_dict())
    else:
        verb = "would remove" if ctx.args.dry_run else "removed"
        ctx.out("%s %d of %d objects (%s); %s remain in use" % (
            verb, res.removed_objects, res.total_objects, human_bytes(res.removed_bytes),
            human_bytes(res.kept_bytes)))
    return EXIT_OK


def cmd_check(ctx: Ctx) -> int:
    from .maintenance import check
    a = ctx.args
    subset = None
    if a.read_data_subset:
        subset = float(a.read_data_subset.rstrip("%")) / 100.0
    repo = ctx.open_repo()
    with repo.lock(exclusive=False, wait=a.lock_wait):
        res = check(repo, read_data=a.read_data or subset is not None, subset=subset,
                    progress=ctx.progress("check"))
    problems = repo.permission_problems()
    if a.json:
        ctx.emit_json(dict(res.to_dict(), warnings=problems))
    else:
        for problem in problems:
            print("warning: " + problem, file=sys.stderr)
        ctx.out("checked %d snapshots, %s trees, %s chunks%s" % (
            res.snapshots, format(res.trees, ","), format(res.chunks, ","),
            ", read and verified %s objects" % format(res.objects_read, ",") if res.objects_read else ""))
        if res.unreferenced:
            ctx.out("%d unreferenced objects (harmless; 'bksys prune' removes them)" % res.unreferenced)
        for err in res.errors:
            print("error: " + err, file=sys.stderr)
        ctx.out("repository is healthy" if res.ok else "%d problem(s) found" % len(res.errors))
    return EXIT_OK if res.ok else EXIT_ERROR


def cmd_stats(ctx: Ctx) -> int:
    from .maintenance import repo_stats
    repo = ctx.open_repo()
    with repo.lock(exclusive=False, wait=ctx.args.lock_wait):
        st = repo_stats(repo)
    if ctx.args.json:
        ctx.emit_json(st)
        return EXIT_OK
    ctx.out("repository      %s" % st["path"])
    ctx.out("snapshots       %d" % st["snapshots"])
    ctx.out("objects         %s" % format(st["objects"], ","))
    ctx.out("stored on disk  %s" % human_bytes(st["stored_bytes"]))
    ctx.out("latest snapshot %s of source data" % human_bytes(st["latest_snapshot_bytes"]))
    ctx.out("all snapshots   %s of source data" % human_bytes(st["logical_bytes_all_snapshots"]))
    if st["dedup_ratio"]:
        ctx.out("space saving    %.1fx (deduplication + compression)" % st["dedup_ratio"])
    return EXIT_OK


def cmd_info(ctx: Ctx) -> int:
    a = ctx.args
    repo = ctx.open_repo()
    with repo.lock(exclusive=False, wait=a.lock_wait):
        snap = repo.resolve(a.snapshot)
        sysinfo = repo.get_json(snap.sysinfo) if snap.sysinfo else None
    if a.packages:
        if not sysinfo or not sysinfo.get("packages", {}).get("packages"):
            raise BksysError("snapshot %s has no package list" % snap.id)
        pk = sysinfo["packages"]
        names = pk.get("manual") if a.manual and pk.get("manual") is not None else [p[0] for p in pk["packages"]]
        for n in names:
            print(n)
        return EXIT_OK
    if a.json:
        ctx.emit_json({"snapshot": snap.to_dict(), "sysinfo": sysinfo})
        return EXIT_OK
    st = snap.stats
    ctx.out("snapshot   %s" % snap.id)
    ctx.out("time       %s" % snap.time)
    ctx.out("set        %s   host %s   source %s" % (snap.set, snap.hostname, snap.source))
    ctx.out("parent     %s" % (snap.parent or "-"))
    ctx.out("tags       %s" % (", ".join(snap.tags) or "-"))
    ctx.out("tree       %s" % snap.tree)
    ctx.out("files      %s (%s), dirs %s, symlinks %s, excluded %s" % (
        format(st.get("files", 0), ","), human_bytes(st.get("bytes_total", 0)),
        format(st.get("dirs", 0), ","), format(st.get("symlinks", 0), ","), format(st.get("excluded", 0), ",")))
    ctx.out("excludes   %s" % (" ".join(snap.excludes) or "-"))
    if snap.warnings:
        ctx.out("warnings   %d (first: %s)" % (st.get("errors", len(snap.warnings)), snap.warnings[0]))
    if sysinfo:
        osr = sysinfo.get("os_release", {})
        ctx.out("os         %s" % (osr.get("PRETTY_NAME") or "?"))
        ctx.out("kernel     %s" % sysinfo.get("uname", {}).get("release", "?"))
        ctx.out("boot mode  %s" % sysinfo.get("boot_mode", "?"))
        pk = sysinfo.get("packages") or {}
        if pk.get("manager"):
            ctx.out("packages   %d (%s); list them with 'bksys info %s --packages'" % (
                len(pk.get("packages", [])), pk["manager"], snap.id))
        root_dev = next((m for m in sysinfo.get("mounts", []) if len(m) > 1 and m[1] == "/"), None)
        if root_dev:
            ctx.out("root fs    %s (%s)" % (root_dev[0], root_dev[2]))
    return EXIT_OK


def cmd_tag(ctx: Ctx) -> int:
    a = ctx.args
    repo = ctx.open_repo()
    with repo.lock(exclusive=True, wait=a.lock_wait):
        snap = repo.resolve(a.snapshot)
        tags = set(snap.tags) | set(a.add or [])
        tags -= set(a.remove or [])
        snap.tags = sorted(tags)
        repo.save_snapshot(snap)
    ctx.out("%s tags: %s" % (snap.id, ", ".join(snap.tags) or "(none)"))
    return EXIT_OK


def cmd_export(ctx: Ctx) -> int:
    from .archive import export_tar
    a = ctx.args
    repo = ctx.open_repo()
    with repo.lock(exclusive=False, wait=a.lock_wait):
        snap = repo.resolve(a.snapshot)
        prog = ctx.progress("export", snap.stats.get("bytes_total")) if a.output != "-" else None
        n = export_tar(repo, snap, a.output, a.path, a.compression, prog)
    if a.output != "-":
        ctx.out("exported %s entries of snapshot %s to %s" % (format(n, ","), snap.id, a.output))
    return EXIT_OK


def cmd_import(ctx: Ctx) -> int:
    from .archive import import_tar
    a = ctx.args
    repo = ctx.open_repo()
    when = parse_iso(a.date) if a.date else None
    snaps = []
    with repo.lock(exclusive=True, wait=a.lock_wait):
        for path in a.archives:
            ctx.out("importing %s" % path)
            snap = import_tar(repo, path, set_name=a.set_name, when=when, tags=a.tag or [],
                              progress=ctx.progress("import"))
            snaps.append(snap)
            ctx.out("  -> snapshot %s dated %s, %s files, %s added" % (
                snap.id, _short_time(snap), format(snap.stats["files"], ","),
                human_bytes(snap.stats["new_chunk_bytes_stored"])))
    if a.json:
        ctx.emit_json([s.to_dict() for s in snaps])
    return EXIT_OK


def cmd_copy(ctx: Ctx) -> int:
    from .maintenance import copy_snapshots
    a = ctx.args
    src = ctx.open_repo()
    dst = Repository.open(a.to)
    if os.path.realpath(src.path) == os.path.realpath(dst.path):
        raise BksysError("source and destination are the same repository")
    with src.lock(exclusive=False, wait=a.lock_wait), dst.lock(exclusive=True, wait=a.lock_wait):
        snaps = [src.resolve(s) for s in a.snapshots] if a.snapshots else src.list_snapshots()
        res = copy_snapshots(src, dst, snaps, ctx.progress("copy"))
        try:
            dst.write_recovery_tool()
        except (OSError, RepositoryError):
            pass
    ctx.out("copied %d snapshot(s) (%d already present): %s objects, %s" % (
        res.snapshots_copied, res.snapshots_skipped, format(res.objects_copied, ","),
        human_bytes(res.bytes_copied)))
    return EXIT_OK


def cmd_codecs(ctx: Ctx) -> int:
    from .filecompress import benchmark
    a = ctx.args
    limit = parse_size(a.max_bytes)
    results = []
    for path in a.files:
        with open(path, "rb") as f:
            data = f.read(limit)
        rows = benchmark(data, level=a.level)
        results.append({"file": path, "bytes": len(data), "codecs": rows})
    if a.json:
        ctx.emit_json(results)
        return EXIT_OK
    table = []
    for res in results:
        name = os.path.basename(res["file"])
        for i, r in enumerate(res["codecs"]):
            table.append([name if i == 0 else "", human_bytes(res["bytes"]) if i == 0 else "", r["codec"],
                          human_bytes(r["size"]), "%.1f%%" % (100 * r["ratio"]),
                          "%.1f MB/s" % r["compress_mb_s"], "%.1f MB/s" % r["decompress_mb_s"],
                          "yes" if r["ok"] else "NO"])
    ctx.out(_table(table, ["File", "Size", "Codec", "Output", "Ratio", "Compress", "Decompress", "OK"],
                   right=frozenset({1, 3, 4, 5, 6})))
    ctx.out("rle and huffman are implemented from scratch (bksys/codecs.py); zlib and lzma are Python's.")
    ctx.out("Over 100% means the codec made the data bigger; the repository then stores that block raw.")
    return EXIT_OK if all(r["ok"] for res in results for r in res["codecs"]) else EXIT_ERROR


def cmd_compress(ctx: Ctx) -> int:
    from .filecompress import compress_file
    a = ctx.args
    if a.output and len(a.files) > 1:
        raise BksysError("-o can only be used with a single file")
    for path in a.files:
        res = compress_file(path, a.output, a.codec, a.level, a.force)
        dest = a.output or path + ".bkz"
        ctx.out("%s -> %s: %s -> %s (%.1f%%), %s, %.2fs" % (
            path, dest, human_bytes(res.original), human_bytes(res.compressed), 100 * res.ratio,
            ", ".join("%d %s" % (n, c) for c, n in sorted(res.blocks.items())) + " block(s)", res.seconds))
    return EXIT_OK


def cmd_decompress(ctx: Ctx) -> int:
    from .filecompress import decompress_file
    a = ctx.args
    if a.output and len(a.files) > 1:
        raise BksysError("-o can only be used with a single file")
    for path in a.files:
        res = decompress_file(path, a.output, a.force)
        dest = a.output or path[:-4]
        ctx.out("%s -> %s: %s restored, SHA-256 verified, permissions and mtime kept, %.2fs" % (
            path, dest, human_bytes(res.original), res.seconds))
    return EXIT_OK


def cmd_check_fstab(ctx: Ctx) -> int:
    from .sysinfo import fstab_uuid_report
    problems = fstab_uuid_report(os.path.abspath(ctx.args.target))
    for p in problems:
        print("! " + p)
    ctx.out("fstab looks consistent with the disks on this machine" if not problems else
            "%d problem(s)" % len(problems))
    return EXIT_OK if not problems else EXIT_ERROR


def cmd_config(ctx: Ctx) -> int:
    cfg = ctx.config
    if ctx.args.json:
        from dataclasses import asdict
        d = asdict(cfg)
        ctx.emit_json(d)
        return EXIT_OK
    ctx.out("config file   %s" % (cfg.path or "(none; using defaults)"))
    try:
        ctx.out("repository    %s" % ctx.repo_path())
    except ConfigError:
        ctx.out("repository    (not configured)")
    ctx.out("compression   %s level %d, chunk size %s, %d writer threads" % (
        cfg.compression, cfg.compression_level, human_bytes(cfg.chunk_size), cfg.threads))
    for s in cfg.sets.values():
        ctx.out("set %-9s source %s, %d exclude rules, one_file_system=%s, sysinfo=%s" % (
            s.name, s.source, len(s.excludes), s.one_file_system, s.capture_sysinfo))
    ctx.out("retention     %s%s" % (cfg.retention.describe(),
                                    " (applied after each backup)" if cfg.auto_forget else ""))
    return EXIT_OK


# ====================================================================== parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bksys", description="bksys-ng %s - deduplicating, incremental Linux system backups" % __version__,
        epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-c", "--config", help="config file (default /etc/bksys/bksys.conf or $BKSYS_CONFIG)")
    p.add_argument("-R", "--repo", help="repository path (overrides the config; or $BKSYS_REPO)")
    p.add_argument("-v", "--verbose", action="count", default=0, help="more output (-vv for debug)")
    p.add_argument("-q", "--quiet", action="store_true", help="only print errors")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--no-progress", action="store_true", help="disable the progress line")
    p.add_argument("--lock-wait", type=float, default=0.0, metavar="SEC",
                   help="wait up to SEC seconds for a busy repository")
    p.add_argument("--version", action="version", version="bksys-ng %s" % __version__)
    sub = p.add_subparsers(dest="command", metavar="<command>")

    # The global options are accepted after the command name too ("bksys snapshots --json").
    common = argparse.ArgumentParser(add_help=False)
    g = common.add_argument_group("global options")
    g.add_argument("-c", "--config", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    g.add_argument("-R", "--repo", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    g.add_argument("-v", "--verbose", action="count", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    g.add_argument("-q", "--quiet", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    g.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    g.add_argument("--no-progress", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    g.add_argument("--lock-wait", type=float, default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    def add(name, func, help_text, aliases=()):
        sp = sub.add_parser(name, help=help_text, aliases=list(aliases), description=help_text,
                            parents=[common])
        sp.set_defaults(func=func)
        return sp

    sp = add("init", cmd_init, "create a new repository")
    sp.add_argument("--compression", choices=["none", "zlib", "lzma", "rle", "huffman"])
    sp.add_argument("--level", type=int, help="compression level (zlib 1-9, lzma 0-9)")
    sp.add_argument("--chunk-size", help="chunk size, e.g. 4M (default from config)")

    sp = add("backup", cmd_backup, "create snapshots of the configured backup sets")
    sp.add_argument("--set", action="append", help="only this set (repeatable)")
    sp.add_argument("--source", help="ad-hoc backup of this directory instead of the configured sets")
    sp.add_argument("--exclude", action="append", metavar="PATTERN", help="extra exclude pattern")
    sp.add_argument("--tag", action="append", help="tag the snapshot (repeatable)")
    sp.add_argument("--one-file-system", action="store_true", help="do not cross filesystem boundaries")
    sp.add_argument("--no-sysinfo", action="store_true", help="skip capturing packages/partitions")
    sp.add_argument("--full", action="store_true", help="re-read every file instead of trusting the parent")
    sp.add_argument("--threads", type=int, help="compression threads (0 = inline)")
    sp.add_argument("-n", "--dry-run", action="store_true", help="show what would be stored")

    sp = add("snapshots", cmd_snapshots, "list snapshots", aliases=["list"])
    sp.add_argument("--set", action="append")
    sp.add_argument("--tag", action="append")
    sp.add_argument("--host")

    sp = add("ls", cmd_ls, "list files in a snapshot")
    sp.add_argument("snapshot")
    sp.add_argument("path", nargs="?", default="/")
    sp.add_argument("-l", "--long", action="store_true")
    sp.add_argument("-r", "--recursive", action="store_true")

    sp = add("find", cmd_find, "find files by name or path pattern")
    sp.add_argument("snapshot", help="snapshot selector, or 'all'")
    sp.add_argument("pattern", help="glob; matched against the file name, or the full path if it contains /")
    sp.add_argument("-l", "--long", action="store_true")

    sp = add("cat", cmd_cat, "write one file from a snapshot to stdout")
    sp.add_argument("snapshot")
    sp.add_argument("path")

    sp = add("diff", cmd_diff, "show changes between two snapshots")
    sp.add_argument("snap1")
    sp.add_argument("snap2")
    sp.add_argument("--path", default="/", help="limit to this directory")
    sp.add_argument("--stat", action="store_true", help="only print the summary line")

    sp = add("restore", cmd_restore, "restore a snapshot (or part of it)")
    sp.add_argument("snapshot")
    sp.add_argument("-t", "--target", required=True, help="where to restore to (e.g. /mnt or /)")
    sp.add_argument("--path", default="/", help="restore only this file or directory")
    sp.add_argument("--delete", action="store_true",
                    help="remove files not in the snapshot (never touches excluded paths)")
    sp.add_argument("-n", "--dry-run", action="store_true")
    sp.add_argument("--force", action="store_true", help="rewrite files even if they look unchanged")
    sp.add_argument("--no-owners", action="store_true", help="do not restore file ownership")
    sp.add_argument("--no-xattrs", action="store_true", help="do not restore extended attributes")
    sp.add_argument("--no-sparse", action="store_true", help="write zero blocks instead of holes")
    sp.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    sp.add_argument("--set", dest="set_filter", help="resolve the selector within this set")

    sp = add("forget", cmd_forget, "remove snapshots by id or retention policy")
    sp.add_argument("snapshots", nargs="*")
    for unit in ("last", "hourly", "daily", "weekly", "monthly", "yearly"):
        sp.add_argument("--keep-" + unit, type=int, metavar="N")
    sp.add_argument("--keep-within", metavar="DURATION", help="e.g. 14d, 2w, 1y")
    sp.add_argument("--keep-tag", action="append", metavar="TAG")
    sp.add_argument("--set", action="append")
    sp.add_argument("--tag", action="append", help="only consider snapshots with this tag")
    sp.add_argument("--host")
    sp.add_argument("--prune", action="store_true", help="free the space right away")
    sp.add_argument("-n", "--dry-run", action="store_true")

    sp = add("prune", cmd_prune, "delete data no snapshot references")
    sp.add_argument("-n", "--dry-run", action="store_true")

    sp = add("check", cmd_check, "verify repository integrity")
    sp.add_argument("--read-data", action="store_true", help="also verify every chunk's checksum")
    sp.add_argument("--read-data-subset", metavar="PCT", help="verify a random PCT%% of chunks")

    add("stats", cmd_stats, "repository size and deduplication ratio")

    sp = add("info", cmd_info, "snapshot details and captured system information")
    sp.add_argument("snapshot", nargs="?", default="latest")
    sp.add_argument("--packages", action="store_true", help="print the installed package list")
    sp.add_argument("--manual", action="store_true", help="with --packages: only manually installed ones")

    sp = add("tag", cmd_tag, "add or remove snapshot tags")
    sp.add_argument("snapshot")
    sp.add_argument("--add", action="append")
    sp.add_argument("--remove", action="append")

    sp = add("export", cmd_export, "write a snapshot as a tar archive")
    sp.add_argument("snapshot")
    sp.add_argument("output", help="file name (.tar, .tar.gz, .tar.xz, .tar.bz2) or - for stdout")
    sp.add_argument("--path", default="/")
    sp.add_argument("--compression", choices=["gz", "xz", "bz2"])

    sp = add("import", cmd_import, "import tar archives (e.g. old Linux_backup@DATE.tar.gz files)")
    sp.add_argument("archives", nargs="+")
    sp.add_argument("--set", dest="set_name", default="system")
    sp.add_argument("--tag", action="append")
    sp.add_argument("--date", help="snapshot time (ISO 8601); default: from the file name or mtime")

    sp = add("copy", cmd_copy, "copy snapshots to another repository")
    sp.add_argument("--to", required=True, help="destination repository (must exist)")
    sp.add_argument("snapshots", nargs="*", help="default: all")

    sp = add("codecs", cmd_codecs, "compare the compression codecs on your own files")
    sp.add_argument("files", nargs="+")
    sp.add_argument("--max-bytes", default="8M", help="read at most this much of each file (default 8M)")
    sp.add_argument("--level", type=int, default=6, help="zlib/lzma level")

    sp = add("compress", cmd_compress, "compress files into .bkz (Huffman by default)")
    sp.add_argument("files", nargs="+")
    sp.add_argument("-o", "--output", help="output file (single input only); default FILE.bkz")
    sp.add_argument("--codec", default="huffman", choices=["huffman", "rle", "zlib", "lzma"])
    sp.add_argument("--level", type=int, default=6, help="zlib/lzma level")
    sp.add_argument("-f", "--force", action="store_true", help="overwrite an existing output file")

    sp = add("decompress", cmd_decompress, "restore files from .bkz, verifying their SHA-256")
    sp.add_argument("files", nargs="+")
    sp.add_argument("-o", "--output", help="output file (single input only); default: drop .bkz")
    sp.add_argument("-f", "--force", action="store_true", help="overwrite an existing output file")

    sp = add("check-fstab", cmd_check_fstab, "verify UUIDs in <target>/etc/fstab exist on this machine")
    sp.add_argument("--target", required=True)

    add("config", cmd_config, "show the effective configuration")
    add("version", cmd_version, "print the version")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    from .log import setup_logging
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        legacy = translate_legacy(argv)
    except BksysError as exc:
        print("bksys: %s" % exc, file=sys.stderr)
        return EXIT_USAGE
    if legacy is not None:
        argv = legacy
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return EXIT_USAGE
    ctx = Ctx(args)
    try:
        if args.command not in ("version",):
            try:
                cfg = ctx.config
                setup_logging(args.verbose, args.quiet, cfg.log_file, cfg.log_level)
            except ConfigError:
                setup_logging(args.verbose, args.quiet)
                raise
        else:
            setup_logging(args.verbose, args.quiet)
        log.debug("bksys %s: %s", __version__, " ".join(argv))
        return args.func(ctx)
    except BksysError as exc:
        log.error("%s", exc)
        return exc.exit_code
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:
        try:
            sys.stdout = None  # type: ignore[assignment]
        except Exception:
            pass
        return EXIT_OK


def run() -> None:
    """Entry point for the zipapp and console script."""
    sys.exit(main())
