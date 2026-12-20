import json
import os
import subprocess
import sys

import pytest

from bksys.cli import main, translate_legacy
from bksys.repository import Repository
from conftest import NOT_IN_SNAPSHOT, build_source, manifest, write


@pytest.fixture
def env(tmp_path, monkeypatch):
    src = build_source(tmp_path / "src")
    repo = tmp_path / "repo"
    cfg = tmp_path / "bksys.conf"
    cfg.write_text(f"""
[repository]
path = {repo}
chunk_size = 64k

[backup]
capture_sysinfo = no

[set system]
source = {src}
exclude =
    /proc/*

[hooks]
pre_backup = echo "pre $BKSYS_SET $BKSYS_SOURCE" >> {tmp_path}/hooks.log
post_backup = echo "post $BKSYS_SNAPSHOT $BKSYS_STATUS" >> {tmp_path}/hooks.log
""")
    monkeypatch.setenv("BKSYS_CONFIG", str(cfg))
    monkeypatch.delenv("BKSYS_REPO", raising=False)

    class Env:
        pass
    e = Env()
    e.tmp, e.src, e.repo, e.cfg = tmp_path, src, repo, cfg
    return e


def run(capsys, *args):
    code = main(["--no-progress", *args])
    out, err = capsys.readouterr()
    return code, out, err


def jrun(capsys, *args):
    code, out, err = run(capsys, *args, "--json")
    assert code == 0, err
    return json.loads(out)


def test_full_workflow(env, capsys):
    assert run(capsys, "init")[0] == 0
    assert (env.repo / "bksys.pyz").exists()

    code, out, _ = run(capsys, "backup", "--tag", "first")
    assert code == 0 and "created snapshot" in out
    write(env.src / "etc/hostname", "renamed\n")
    write(env.src / "etc/new.conf", "x=1\n")
    assert run(capsys, "backup")[0] == 0

    snaps = jrun(capsys, "snapshots")
    assert len(snaps) == 2 and snaps[0]["tags"] == ["first"] and snaps[1]["parent"] == snaps[0]["id"]

    hooks = (env.tmp / "hooks.log").read_text().splitlines()
    assert hooks[0] == "pre system %s" % env.src
    assert hooks[1] == "post %s success" % snaps[0]["id"]

    code, out, _ = run(capsys, "ls", "latest", "/etc")
    assert out.split() == ["/etc/hostname", "/etc/hostname.hardlink", "/etc/new.conf", "/etc/passwd"]
    code, out, _ = run(capsys, "ls", "latest", "/usr/bin", "-l")
    assert "-rwsr-xr-x" in out and "tool-link -> tool" in out

    code, out, _ = run(capsys, "cat", "oldest", "/etc/hostname")
    assert out == "box\n"

    code, out, _ = run(capsys, "find", "latest", "*.conf")
    assert out.strip() == "/etc/new.conf"
    assert run(capsys, "find", "latest", "*.nothing")[0] == 1

    d = jrun(capsys, "diff", "oldest", "latest")
    changes = {(c["change"], c["path"]) for c in d["changes"]}
    assert ("+", "/etc/new.conf") in changes and ("M", "/etc/hostname") in changes

    target = env.tmp / "restored"
    code, out, err = run(capsys, "restore", "latest", "--target", str(target))
    assert code == 0, err
    assert manifest(target) == manifest(env.src, ignore=NOT_IN_SNAPSHOT)

    code, out, err = run(capsys, "restore", "oldest", "--target", str(target), "--path", "/etc/hostname")
    assert (target / "etc/hostname").read_text() == "box\n"

    st = jrun(capsys, "stats")
    assert st["snapshots"] == 2 and st["dedup_ratio"] > 1
    assert jrun(capsys, "check", "--read-data")["ok"] is True

    code, out, _ = run(capsys, "tag", "oldest", "--add", "pinned", "--remove", "first")
    assert "pinned" in out
    f = jrun(capsys, "forget", "--keep-last", "1", "--keep-tag", "pinned", "--dry-run")
    assert f["remove"] == [] and len(f["keep"]) == 2

    out_tar = env.tmp / "latest.tar.gz"
    assert run(capsys, "export", "latest", str(out_tar))[0] == 0 and out_tar.stat().st_size > 0

    code, out, _ = run(capsys, "info", "latest")
    assert "source" in out and str(env.src) in out


def test_forget_with_policy_and_prune(env, capsys):
    run(capsys, "init")
    for i in range(4):
        write(env.src / "etc/counter", str(i) * 1000)
        run(capsys, "backup")
    f = jrun(capsys, "forget", "--keep-last", "2", "--prune")
    assert len(f["remove"]) == 2
    assert len(jrun(capsys, "snapshots")) == 2
    assert jrun(capsys, "check", "--read-data")["ok"]
    assert jrun(capsys, "prune")["removed_objects"] == 0


def test_backup_dry_run_and_adhoc_source(env, capsys):
    run(capsys, "init")
    code, out, _ = run(capsys, "backup", "--dry-run")
    assert code == 0 and "would create" in out
    assert jrun(capsys, "snapshots") == []
    other = env.tmp / "other"
    write(other / "a.txt", "a")
    write(other / "b.tmp", "b")
    code, out, _ = run(capsys, "backup", "--source", str(other), "--set", "misc", "--exclude", "*.tmp")
    assert code == 0
    code, out, _ = run(capsys, "ls", "latest")
    assert out.split() == ["/a.txt"]


def test_failing_pre_hook_aborts_backup(env, capsys):
    run(capsys, "init")
    env.cfg.write_text(env.cfg.read_text().replace(
        "[hooks]\n", f"[hooks]\non_failure = echo failed >> {env.tmp}/fail.log\n"
    ).replace('pre_backup = echo', 'pre_backup = false && echo'))
    code, _, err = run(capsys, "backup")
    assert code == 1 and "pre_backup hook exited with status 1" in err
    assert jrun(capsys, "snapshots") == []
    assert (env.tmp / "fail.log").read_text() == "failed\n"


def test_locked_repository(env, capsys):
    run(capsys, "init")
    repo = Repository.open(str(env.repo))
    with repo.lock(exclusive=True):
        code, _, err = run(capsys, "backup")
    assert code == 4 and "locked" in err


def test_missing_repository_and_config_errors(env, capsys, tmp_path):
    code, _, err = run(capsys, "snapshots")
    assert code == 1 and "bksys init" in err
    code, _, err = run(capsys, "-c", str(tmp_path / "missing.conf"), "snapshots")
    assert code == 1 and "does not exist" in err


def test_restore_to_live_root_requires_confirmation(env, capsys, monkeypatch):
    run(capsys, "init")
    run(capsys, "backup")
    import bksys.restore

    def boom(*a, **k):
        raise AssertionError("restore must not run without confirmation")
    monkeypatch.setattr(bksys.restore.RestoreEngine, "run", boom)
    monkeypatch.setattr(sys, "stdin", open(os.devnull))
    code, out, err = run(capsys, "restore", "latest", "--target", "/", "--delete")
    assert code == 1 and "aborted" in err
    assert "RUNNING system" in out


def test_legacy_flag_translation():
    assert translate_legacy(["-b"]) == ["backup"]
    assert translate_legacy(["-l"]) == ["snapshots"]
    assert translate_legacy(["-v"]) == ["version"]
    assert translate_legacy(["-r"]) == ["restore", "latest", "--target", "/"]
    assert translate_legacy(["-r/mnt"]) == ["restore", "latest", "--target", "/mnt"]
    assert translate_legacy(["-t", "2020-9-22", "-r/mnt"]) == ["restore", "2020-9-22", "--target", "/mnt"]
    assert translate_legacy(["-t", "2020-09-23", "-d"]) == ["forget", "2020-09-23", "--prune"]
    assert translate_legacy(["-d"]) == ["forget", "oldest", "--prune"]
    assert translate_legacy(["backup"]) is None
    assert translate_legacy(["-R", "/x", "snapshots"]) is None
    assert translate_legacy(["-v", "snapshots"]) is None
    assert translate_legacy(["-c", "my.conf", "--no-progress", "-b"]) == ["-c", "my.conf", "--no-progress", "backup"]


def test_legacy_flags_end_to_end(env, capsys):
    run(capsys, "init")
    assert run(capsys, "-b")[0] == 0
    assert run(capsys, "-b")[0] == 0
    code, out, _ = run(capsys, "-l")
    assert out.count("system") == 2
    today = jrun(capsys, "snapshots")[0]["time"][:10]
    target = env.tmp / "legacy-restore"
    code, _, err = run(capsys, "-t", today, "-r" + str(target))
    assert code == 0, err
    assert (target / "etc/hostname").read_text() == "box\n"
    assert run(capsys, "-d")[0] == 0
    assert len(jrun(capsys, "snapshots")) == 1


def test_recovery_tool_in_repository_works_standalone(env, capsys, tmp_path):
    run(capsys, "init")
    run(capsys, "backup")
    pyz = env.repo / "bksys.pyz"
    # Run the copy stored in the repository, from an unrelated directory, with no config.
    proc = subprocess.run([sys.executable, str(pyz), "-R", str(env.repo), "snapshots", "--json"],
                          cwd=str(tmp_path), env={"PATH": os.environ["PATH"], "BKSYS_CONFIG": "/nonexistent"},
                          capture_output=True, text=True)
    assert proc.returncode == 1  # explicit missing config is an error ...
    proc = subprocess.run([sys.executable, "-I", str(pyz), "-R", str(env.repo), "snapshots", "--json"],
                          cwd=str(tmp_path), env={"PATH": os.environ["PATH"]},
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr          # ... but none at all is fine
    assert len(json.loads(proc.stdout)) == 1
    proc = subprocess.run([sys.executable, "-I", str(pyz), "-R", str(env.repo), "restore", "latest",
                           "--target", str(tmp_path / "via-pyz")], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert manifest(tmp_path / "via-pyz") == manifest(env.src, ignore=NOT_IN_SNAPSHOT)


def test_import_legacy_archive_via_cli(env, capsys):
    import tarfile
    run(capsys, "init")
    legacy = env.tmp / "Linux_backup@2020-09-02.tar.gz"
    with tarfile.open(legacy, "w:gz") as tf:
        tf.add(env.src / "etc", arcname="etc")
    code, out, err = run(capsys, "import", str(legacy))
    assert code == 0, err
    snaps = jrun(capsys, "snapshots")
    assert snaps[0]["time"].startswith("2020-09-02") and "legacy" in snaps[0]["tags"]
    code, out, _ = run(capsys, "cat", "2020-9-2", "/etc/hostname")
    assert out == "box\n"


def test_version_and_help(capsys):
    assert main(["version"]) == 0
    assert "bksys-ng" in capsys.readouterr().out
    assert main([]) == 2


def test_auto_forget_after_backup(env, capsys):
    env.cfg.write_text(env.cfg.read_text() + "\n[retention]\nkeep_last = 2\nauto_forget = yes\n")
    run(capsys, "init")
    for i in range(4):
        write(env.src / "etc/counter", str(i))
        code, out, _ = run(capsys, "backup")
        assert code == 0
    assert "retention: forgot 1 snapshot" in out and "prune: freed" in out
    assert len(jrun(capsys, "snapshots")) == 2
    assert jrun(capsys, "check")["ok"]


def test_copy_command(env, capsys):
    run(capsys, "init")
    run(capsys, "backup")
    offsite = env.tmp / "offsite"
    assert run(capsys, "-R", str(offsite), "init", "--compression", "lzma")[0] == 0
    code, out, err = run(capsys, "copy", "--to", str(offsite))
    assert code == 0 and "copied 1 snapshot" in out, err
    code, out, _ = run(capsys, "copy", "--to", str(offsite))
    assert "copied 0 snapshot(s) (1 already present)" in out
    assert len(jrun(capsys, "-R", str(offsite), "snapshots")) == 1
    assert (offsite / "bksys.pyz").exists()


def test_check_fstab(tmp_path, capsys, monkeypatch):
    import bksys.sysinfo as si
    write(tmp_path / "etc/fstab",
          "# comment\nUUID=1111-aaaa / ext4 defaults 0 1\nPARTUUID=gone-0002 /boot/efi vfat umask=0077 0 1\n"
          "/dev/sdb1 /data ext4 defaults 0 2\n")
    answers = {"UUID": "1111-aaaa\n", "PARTUUID": "present-0001\n"}
    monkeypatch.setattr(si, "_run", lambda cmd: answers[cmd[-1]])
    problems = si.fstab_uuid_report(str(tmp_path))
    assert problems == ["fstab line 3 refers to PARTUUID=gone-0002, which no disk on this machine has"]
    assert main(["check-fstab", "--target", str(tmp_path)]) == 1
    assert "gone-0002" in capsys.readouterr().out


def test_progress_line_renders():
    import io
    from bksys.progress import Progress
    buf = io.StringIO()
    p = Progress("backup", total_bytes=1000, enabled=True, stream=buf)
    p._last_draw = -1
    p.update(500, 3, "/usr/lib/" + "x" * 300)
    p.finish()
    text = buf.getvalue()
    assert "50%" in text and "backup" in text and "..." in text


def test_log_messages_clear_the_progress_line():
    import io
    import logging
    from bksys.log import setup_logging
    from bksys.progress import Progress
    setup_logging(verbose=1)
    handler = logging.getLogger("bksys").handlers[0]
    buf = io.StringIO()
    handler.setStream(buf)
    p = Progress("restore", enabled=True, stream=buf)
    p._last_draw = -1
    p.update(10, 1, "/some/file")
    logging.getLogger("bksys").info("would write /x")
    p.finish()
    out = buf.getvalue()
    drawn_then_cleared = out.index("restore") < out.index("\r ") < out.index("would write /x")
    assert drawn_then_cleared
    assert out.endswith("would write /x\n") or "would write /x\n" in out
