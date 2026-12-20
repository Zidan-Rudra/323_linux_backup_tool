"""Configuration file handling (/etc/bksys/bksys.conf, INI format).

Replaces the original script's habit of appending `export Bkdir=...` to
/etc/profile and later deleting "the last two lines" of that file with sed.
"""

from __future__ import annotations

import configparser
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .errors import ConfigError
from .excludes import DEFAULT_SYSTEM_EXCLUDES, Rule, parse_pattern_lines
from .retention import Policy
from .util import parse_duration, parse_size

DEFAULT_CONFIG_PATH = "/etc/bksys/bksys.conf"
DEFAULT_LOG_FILE = "/var/log/bksys.log"


@dataclass
class BackupSet:
    name: str
    source: str = "/"
    excludes: List[str] = field(default_factory=list)
    one_file_system: bool = False
    skip_virtual_fs: bool = True
    exclude_caches: bool = True
    xattrs: bool = True
    capture_sysinfo: bool = True
    tags: List[str] = field(default_factory=list)


@dataclass
class Hooks:
    pre_backup: str = ""
    post_backup: str = ""
    on_failure: str = ""
    timeout: int = 900
    abort_on_failure: bool = True


@dataclass
class Config:
    path: Optional[str] = None
    repository: Optional[str] = None
    compression: str = "zlib"
    compression_level: int = 6
    chunk_size: int = 4 * 1024 * 1024
    threads: int = 2
    sets: Dict[str, BackupSet] = field(default_factory=dict)
    retention: Policy = field(default_factory=Policy)
    auto_forget: bool = False
    auto_prune: bool = False
    hooks: Hooks = field(default_factory=Hooks)
    log_file: Optional[str] = None
    log_level: str = "INFO"

    def get_set(self, name: str) -> BackupSet:
        try:
            return self.sets[name]
        except KeyError:
            raise ConfigError("no backup set named %r (configured: %s)"
                              % (name, ", ".join(self.sets) or "none")) from None


def _lines(value: str) -> List[str]:
    return parse_pattern_lines(value.splitlines())


def _bool(sec: configparser.SectionProxy, key: str, default: bool) -> bool:
    try:
        return sec.getboolean(key, fallback=default)
    except ValueError:
        raise ConfigError("[%s] %s must be yes/no, got %r" % (sec.name, key, sec.get(key))) from None


def _int(sec: configparser.SectionProxy, key: str, default: int) -> int:
    try:
        return sec.getint(key, fallback=default)
    except ValueError:
        raise ConfigError("[%s] %s must be a whole number, got %r" % (sec.name, key, sec.get(key))) from None


def _read_set(name: str, sec: configparser.SectionProxy, defaults: BackupSet) -> BackupSet:
    excludes = _lines(sec.get("exclude", "")) if "exclude" in sec else list(defaults.excludes)
    exclude_file = sec.get("exclude_file", "").strip()
    if exclude_file:
        try:
            with open(exclude_file, encoding="utf-8") as f:
                excludes += parse_pattern_lines(f)
        except OSError as exc:
            raise ConfigError("[%s] exclude_file %s: %s" % (sec.name, exclude_file, exc.strerror)) from None
    for pat in excludes:
        try:
            Rule(pat)
        except (ValueError, Exception) as exc:  # re.error is a subclass of Exception
            raise ConfigError("[%s] invalid exclude pattern %r: %s" % (sec.name, pat, exc)) from None
    source = sec.get("source", defaults.source).strip() or "/"
    if not os.path.isabs(source):
        raise ConfigError("[%s] source must be an absolute path" % sec.name)
    return BackupSet(
        name=name,
        source=os.path.normpath(source),
        excludes=excludes,
        one_file_system=_bool(sec, "one_file_system", defaults.one_file_system),
        skip_virtual_fs=_bool(sec, "skip_virtual_fs", defaults.skip_virtual_fs),
        exclude_caches=_bool(sec, "exclude_caches", defaults.exclude_caches),
        xattrs=_bool(sec, "xattrs", defaults.xattrs),
        capture_sysinfo=_bool(sec, "capture_sysinfo", defaults.capture_sysinfo),
        tags=sec.get("tags", "").split() if "tags" in sec else list(defaults.tags),
    )


def load_config(path: Optional[str] = None) -> Config:
    explicit = path or os.environ.get("BKSYS_CONFIG")
    path = explicit or DEFAULT_CONFIG_PATH
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=(";",))
    cp.optionxform = str.lower  # type: ignore[assignment]
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                cp.read_file(f)
        except (OSError, configparser.Error) as exc:
            raise ConfigError("cannot read config %s: %s" % (path, exc)) from None
        cfg = Config(path=path)
    elif explicit:
        raise ConfigError("config file %s does not exist" % path)
    else:
        cfg = Config(path=None)

    for name in cp.sections():
        base = name.split()[0]
        if base not in ("repository", "backup", "set", "retention", "hooks", "logging"):
            raise ConfigError("unknown section [%s] in %s" % (name, path))

    repo = cp["repository"] if cp.has_section("repository") else None
    if repo is not None:
        cfg.repository = repo.get("path", "").strip() or None
        cfg.compression = repo.get("compression", cfg.compression).strip()
        if cfg.compression not in ("none", "zlib", "lzma", "rle", "huffman"):
            raise ConfigError("[repository] compression must be none, zlib, lzma, rle or huffman")
        cfg.compression_level = _int(repo, "compression_level", cfg.compression_level)
        try:
            cfg.chunk_size = parse_size(repo.get("chunk_size", str(cfg.chunk_size)))
        except ValueError as exc:
            raise ConfigError("[repository] %s" % exc) from None
        cfg.threads = max(0, _int(repo, "threads", cfg.threads))

    defaults = BackupSet(name="system", excludes=list(DEFAULT_SYSTEM_EXCLUDES))
    if cp.has_section("backup"):
        defaults = _read_set("system", cp["backup"], defaults)

    for section in cp.sections():
        parts = section.split(None, 1)
        if parts[0] == "set":
            if len(parts) != 2 or not parts[1].strip():
                raise ConfigError("set sections must be named, e.g. [set home]")
            set_name = parts[1].strip()
            cfg.sets[set_name] = _read_set(set_name, cp[section], defaults)
    if not cfg.sets:
        cfg.sets["system"] = defaults

    if cp.has_section("retention"):
        r = cp["retention"]
        within = r.get("keep_within", "").strip()
        try:
            cfg.retention = Policy(
                keep_last=_int(r, "keep_last", 0),
                keep_hourly=_int(r, "keep_hourly", 0),
                keep_daily=_int(r, "keep_daily", 0),
                keep_weekly=_int(r, "keep_weekly", 0),
                keep_monthly=_int(r, "keep_monthly", 0),
                keep_yearly=_int(r, "keep_yearly", 0),
                keep_within=parse_duration(within) if within else None,
                keep_tags=r.get("keep_tags", "").split(),
            )
        except ValueError as exc:
            raise ConfigError("[retention] %s" % exc) from None
        cfg.auto_forget = _bool(r, "auto_forget", False)
        cfg.auto_prune = _bool(r, "auto_prune", cfg.auto_forget)

    if cp.has_section("hooks"):
        h = cp["hooks"]
        cfg.hooks = Hooks(
            pre_backup=h.get("pre_backup", "").strip(),
            post_backup=h.get("post_backup", "").strip(),
            on_failure=h.get("on_failure", "").strip(),
            timeout=_int(h, "timeout", 900),
            abort_on_failure=_bool(h, "abort_on_failure", True),
        )

    if cp.has_section("logging"):
        lg = cp["logging"]
        cfg.log_file = lg.get("file", "").strip() or None
        cfg.log_level = lg.get("level", "INFO").strip().upper()
    return cfg
