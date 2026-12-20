"""Capture facts about the machine alongside each snapshot.

When you restore onto a *new* disk the files alone are not enough: you need
to know the old partition layout, which UUIDs /etc/fstab expects, whether the
machine booted via UEFI, and which packages were installed. Each snapshot
stores that as a small JSON object. All collection is best-effort with
timeouts; nothing here can fail a backup.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import socket
import subprocess
from typing import Dict, List, Optional

from .util import now_local

_TIMEOUT = 30


def _run(cmd: List[str]) -> Optional[str]:
    if shutil.which(cmd[0]) is None:
        return None
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "replace")


def _read(path: str, limit: int = 1 << 20) -> Optional[str]:
    try:
        with open(path, "rb") as f:
            return f.read(limit).decode("utf-8", "replace")
    except OSError:
        return None


def parse_os_release(text: Optional[str]) -> Dict[str, str]:
    out = {}
    for line in (text or "").splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


def installed_packages() -> Dict:
    """Return {'manager': ..., 'packages': [[name, version], ...]} for dpkg, rpm or pacman."""
    out = _run(["dpkg-query", "-W", "-f=${Package}\t${Version}\t${db:Status-Abbrev}\n"])
    if out is not None:
        pkgs = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[2].startswith("ii"):
                pkgs.append([parts[0], parts[1]])
        manual = _run(["apt-mark", "showmanual"])
        return {"manager": "dpkg", "packages": pkgs,
                "manual": sorted((manual or "").split()) if manual is not None else None}
    out = _run(["rpm", "-qa", "--qf", "%{NAME}\t%{VERSION}-%{RELEASE}.%{ARCH}\n"])
    if out is not None:
        return {"manager": "rpm", "packages": [l.split("\t", 1) for l in out.splitlines() if "\t" in l]}
    out = _run(["pacman", "-Q"])
    if out is not None:
        explicit = _run(["pacman", "-Qqe"])
        return {"manager": "pacman", "packages": [l.split(" ", 1) for l in out.splitlines() if " " in l],
                "manual": sorted((explicit or "").split()) if explicit is not None else None}
    return {"manager": None, "packages": []}


def collect_sysinfo(source: str = "/") -> Dict:
    info: Dict = {
        "collected": now_local().isoformat(timespec="seconds"),
        "hostname": socket.gethostname(),
        "source": source,
        "uname": dict(zip(("system", "node", "release", "version", "machine"), platform.uname()[:5])),
        "os_release": parse_os_release(_read(os.path.join(source, "etc/os-release"))),
        "boot_mode": "uefi" if os.path.isdir("/sys/firmware/efi") else "bios",
    }
    if source == "/":
        info["kernel_cmdline"] = (_read("/proc/cmdline") or "").strip()
        lsblk = _run(["lsblk", "-J", "-b", "-o",
                      "NAME,PATH,SIZE,TYPE,FSTYPE,UUID,PARTUUID,LABEL,MOUNTPOINT"])
        if lsblk:
            try:
                info["block_devices"] = json.loads(lsblk)
            except ValueError:
                pass
        mounts = _read("/proc/self/mounts")
        if mounts:
            info["mounts"] = [l.split()[:4] for l in mounts.splitlines() if len(l.split()) >= 4]
        efi = _run(["efibootmgr", "-v"])
        if efi:
            info["efi_boot_entries"] = efi.splitlines()
        info["packages"] = installed_packages()
    fstab = _read(os.path.join(source, "etc/fstab"))
    if fstab is not None:
        info["fstab"] = fstab
    return info


def fstab_uuid_report(target: str) -> List[str]:
    """Check that every UUID= / PARTUUID= in <target>/etc/fstab exists on this machine.

    Restoring onto a freshly formatted disk is the classic way to end up with
    an unbootable system: the filesystem UUIDs changed but fstab still names
    the old ones. Returns a list of human-readable problems (empty = fine).
    """
    text = _read(os.path.join(target, "etc/fstab"))
    if text is None:
        return []
    present = {"UUID": set(), "PARTUUID": set()}
    for tag in present:
        out = _run(["blkid", "-o", "value", "-s", tag])
        if out is None:
            return ["blkid is not available; could not verify UUIDs in %s/etc/fstab" % target.rstrip("/")]
        present[tag].update(out.split())
    problems = []
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        spec = line.split()[0]
        for tag in ("UUID", "PARTUUID"):
            if spec.startswith(tag + "="):
                value = spec.split("=", 1)[1].strip('"')
                if value not in present[tag]:
                    problems.append("fstab line %d refers to %s=%s, which no disk on this machine has"
                                    % (lineno, tag, value))
    return problems
