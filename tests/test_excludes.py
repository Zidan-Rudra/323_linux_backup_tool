import pytest

from bksys.excludes import Excluder, virtual_mountpoints


@pytest.mark.parametrize("patterns,path,is_dir,expected", [
    (["/proc/*"], "/proc/cpuinfo", False, True),
    (["/proc/*"], "/proc", True, False),
    (["/proc/*"], "/a/proc/x", False, False),
    (["/proc"], "/proc", True, True),
    (["*.swp"], "/a/b/.c.swp", False, True),
    (["*.swp"], "/a/b/c.swpx", False, False),
    (["node_modules/"], "/src/app/node_modules", True, True),
    (["node_modules/"], "/src/app/node_modules", False, False),
    (["/home/*/.cache"], "/home/alice/.cache", True, True),
    (["/home/*/.cache"], "/home/alice/x/.cache", True, False),
    (["/var/**/*.log"], "/var/log/syslog.log", False, True),
    (["/var/**/*.log"], "/var/a/b/c/d.log", False, True),
    (["/var/**/*.log"], "/var/top.log", False, True),
    (["/var/**/*.log"], "/srv/var/x.log", False, False),
    (["/data/**"], "/data/x/y", False, True),
    (["[ab].txt"], "/x/a.txt", False, True),
    (["[ab].txt"], "/x/c.txt", False, False),
    (["[!ab].txt"], "/x/c.txt", False, True),
    (["file?.bin"], "/q/file1.bin", False, True),
    (["file?.bin"], "/q/file10.bin", False, False),
    (["/var/log/*", "!/var/log/keep"], "/var/log/keep", False, False),
    (["/var/log/*", "!/var/log/keep"], "/var/log/drop", False, True),
    ([r"weird\*name"], "/weird*name", False, True),
    ([r"weird\*name"], "/weirdXname", False, False),
    (["/a b/c"], "/a b/c", False, True),
])
def test_patterns(patterns, path, is_dir, expected):
    assert Excluder(patterns).is_excluded(path, is_dir) is expected


def test_root_never_excluded():
    assert not Excluder(["*", "/**"]).is_excluded("/", True)


def test_virtual_mountpoints_parses_mountinfo(tmp_path):
    info = tmp_path / "mountinfo"
    info.write_text(
        "22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
        "23 22 0:21 / /proc rw,nosuid shared:12 - proc proc rw\n"
        "24 22 0:22 / /sys rw shared:7 - sysfs sysfs rw\n"
        "25 22 0:5 / /dev rw shared:2 - devtmpfs udev rw\n"
        "26 22 8:2 / /boot/efi rw shared:3 - vfat /dev/sda2 rw\n"
        "27 22 0:30 / /media/usb\\040stick rw - tmpfs tmpfs rw\n"
        "28 22 7:3 / /snap/core/123 ro - squashfs /dev/loop3 ro\n"
    )
    assert virtual_mountpoints(str(info)) == {"/proc", "/sys", "/dev", "/media/usb stick", "/snap/core/123"}
