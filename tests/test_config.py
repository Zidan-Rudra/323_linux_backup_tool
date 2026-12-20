import datetime as dt

import pytest

from bksys.config import load_config
from bksys.errors import ConfigError
from bksys.excludes import DEFAULT_SYSTEM_EXCLUDES


def write_cfg(tmp_path, text):
    p = tmp_path / "bksys.conf"
    p.write_text(text)
    return str(p)


def test_defaults_without_file(tmp_path, monkeypatch):
    monkeypatch.delenv("BKSYS_CONFIG", raising=False)
    monkeypatch.setattr("bksys.config.DEFAULT_CONFIG_PATH", str(tmp_path / "absent.conf"))
    cfg = load_config()
    assert cfg.path is None
    assert list(cfg.sets) == ["system"]
    assert cfg.sets["system"].source == "/"
    assert cfg.sets["system"].excludes == DEFAULT_SYSTEM_EXCLUDES


def test_full_config(tmp_path):
    excl = tmp_path / "extra-excludes"
    excl.write_text("# comment\n/var/lib/docker\n\n*.iso\n")
    path = write_cfg(tmp_path, f"""
[repository]
path = /backup/repo
compression = lzma
compression_level = 4
chunk_size = 8M
threads = 3

[backup]
one_file_system = yes
exclude =
    /proc/*
    /sys/*

[set system]
source = /
exclude_file = {excl}

[set home]
source = /home/
exclude =
    /*/.cache
    *.tmp
capture_sysinfo = no
tags = home daily

[retention]
keep_daily = 7
keep_weekly = 4
keep_within = 2d
keep_tags = pinned
auto_forget = yes

[hooks]
pre_backup = /usr/local/bin/dump-dbs   ; inline comment
timeout = 60

[logging]
file = /tmp/bksys-test.log
level = debug
""")
    cfg = load_config(path)
    assert cfg.repository == "/backup/repo"
    assert cfg.compression == "lzma" and cfg.compression_level == 4
    assert cfg.chunk_size == 8 * 1024 * 1024 and cfg.threads == 3
    assert list(cfg.sets) == ["system", "home"]
    system, home = cfg.sets["system"], cfg.sets["home"]
    assert system.excludes == ["/proc/*", "/sys/*", "/var/lib/docker", "*.iso"]
    assert system.one_file_system is True          # inherited from [backup]
    assert home.source == "/home" and home.excludes == ["/*/.cache", "*.tmp"]
    assert home.capture_sysinfo is False and home.tags == ["home", "daily"]
    assert cfg.retention.keep_daily == 7 and cfg.retention.keep_within == dt.timedelta(days=2)
    assert cfg.retention.keep_tags == ["pinned"]
    assert cfg.auto_forget and cfg.auto_prune
    assert cfg.hooks.pre_backup == "/usr/local/bin/dump-dbs" and cfg.hooks.timeout == 60
    assert cfg.log_level == "DEBUG"


@pytest.mark.parametrize("text,match", [
    ("[repository]\ncompression = brotli\n", "compression"),
    ("[repository]\nchunk_size = lots\n", "size"),
    ("[set]\nsource = /\n", "named"),
    ("[set x]\nsource = relative/path\n", "absolute"),
    ("[backup]\none_file_system = maybe\n", "yes/no"),
    ("[retention]\nkeep_within = 3 months\n", "duration"),
    ("[retention]\nkeep_daily = seven\n", "whole number"),
    ("[mystery]\nx = 1\n", "unknown section"),
    ("[set x]\nexclude_file = /no/such/file\n", "exclude_file"),
])
def test_invalid_configs(tmp_path, text, match):
    with pytest.raises(ConfigError, match=match):
        load_config(write_cfg(tmp_path, text))


def test_explicit_missing_file_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match="does not exist"):
        load_config(str(tmp_path / "nope.conf"))


def test_shipped_example_config_is_valid():
    import os
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = load_config(os.path.join(here, "etc", "bksys.conf.example"))
    assert list(cfg.sets) == ["system", "home"]
    assert "/home/*" in cfg.sets["system"].excludes
    assert cfg.sets["home"].source == "/home" and not cfg.sets["home"].capture_sysinfo
    assert cfg.retention.keep_daily == 7 and cfg.auto_forget
