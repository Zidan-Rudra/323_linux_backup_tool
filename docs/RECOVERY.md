# Recovery guide

Pick the scenario that matches your situation. All commands assume your repository is at
`/mnt/backup/bksys`; adjust the paths to yours.

> **Before anything else:** a backup you have never restored is a hope, not a backup. Rehearse
> scenario 1 or 2 into a scratch directory once
> (`bksys restore latest --target /tmp/rehearsal`). A monthly `bksys check --read-data-subset 10`
> (installed as `bksys-check.timer`) catches a failing backup disk early.

---

## 1. Undo a change on a system that still boots

A bad upgrade, a broken config file, a deleted directory.

```sh
sudo bksys snapshots                               # find a snapshot from before the problem
sudo bksys diff 2026-12-18 latest --path /etc      # what changed since then?

# one file or directory
sudo bksys restore 2026-12-18 --path /etc/nginx --target /

# the whole system set (everything except what the set excludes, e.g. /home)
sudo bksys restore 2026-12-18 --target / --delete --dry-run   # look first
sudo bksys restore 2026-12-18 --target / --delete
sudo reboot
```

This is safe on a running system: files are swapped in atomically and running programs keep
their old copy until they restart. Still, close your applications first and reboot afterwards,
so that no program mixes old and new libraries.

## 2. The system no longer boots (same disk)

1. Boot any live USB (Ubuntu, Debian, Fedora and Arch images all include `python3`).
2. Open a terminal and become root: `sudo -i`.
3. Find and mount the broken root filesystem and the backup disk:

   ```sh
   lsblk -f                                   # identify partitions by size, label and filesystem
   mount /dev/nvme0n1p2 /mnt                  # the broken root filesystem
   mount /dev/nvme0n1p1 /mnt/boot/efi         # only if you use UEFI with a separate ESP
   mkdir -p /media/backup && mount /dev/sdb1 /media/backup
   ```

4. Run the copy of bksys stored inside the repository; nothing needs installing:

   ```sh
   R=/media/backup/bksys
   python3 $R/bksys.pyz -R $R snapshots
   python3 $R/bksys.pyz -R $R restore latest --set system --target /mnt --delete
   ```

5. bksys checks `/mnt/etc/fstab` against the disks it can see and prints any mismatch
   (there should be none on the same disk). Unmount and reboot:

   ```sh
   umount -R /mnt && reboot
   ```

## 3. Bare metal: a new or wiped disk

The snapshot does not contain partitions or a boot sector, but it records everything needed to
recreate them.

1. Boot a live USB and mount the backup disk as above.
2. Look at the old layout:

   ```sh
   R=/media/backup/bksys
   python3 $R/bksys.pyz -R $R info latest                          # OS, boot mode, root fs
   python3 $R/bksys.pyz -R $R info latest --json | python3 -c \
     'import json,sys; d=json.load(sys.stdin)["sysinfo"]; print(json.dumps(d["block_devices"], indent=1)); print(d["fstab"])'
   ```

3. Partition and format the new disk to match. For example, UEFI with one root partition:

   ```sh
   parted /dev/nvme0n1 -- mklabel gpt \
       mkpart ESP fat32 1MiB 513MiB set 1 esp on \
       mkpart root ext4 513MiB 100%
   mkfs.vfat -F32 /dev/nvme0n1p1
   mkfs.ext4 /dev/nvme0n1p2
   mount /dev/nvme0n1p2 /mnt
   mkdir -p /mnt/boot/efi && mount /dev/nvme0n1p1 /mnt/boot/efi
   ```

4. Restore (no `--delete` is needed on an empty disk):

   ```sh
   python3 $R/bksys.pyz -R $R restore latest --set system --target /mnt
   python3 $R/bksys.pyz -R $R restore latest --set home   --target /mnt/home   # if you have one
   ```

   The new filesystems have new UUIDs, so bksys reports which `/etc/fstab` lines no longer
   match any disk.

5. Fix `/etc/fstab`:

   ```sh
   blkid                                     # the new UUIDs
   nano /mnt/etc/fstab                       # replace the old UUID=... values
   python3 $R/bksys.pyz check-fstab --target /mnt   # should report no problems now
   ```

6. Reinstall the boot loader from a chroot:

   ```sh
   for d in dev proc sys run; do mount --rbind /$d /mnt/$d; done
   mount --rbind /sys/firmware/efi/efivars /mnt/sys/firmware/efi/efivars 2>/dev/null || true

   # UEFI (Debian/Ubuntu)
   chroot /mnt grub-install --target=x86_64-efi --efi-directory=/boot/efi --bootloader-id=ubuntu
   # BIOS
   chroot /mnt grub-install /dev/nvme0n1

   chroot /mnt update-initramfs -u -k all     # Fedora: dracut -f --regenerate-all
   chroot /mnt update-grub                    # Fedora: grub2-mkconfig -o /boot/grub2/grub.cfg
   umount -R /mnt && reboot
   ```

7. Swap: the default excludes leave out `/swapfile`, so recreate it if fstab mentions one:
   `fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile`.

## 4. Rebuild on a fresh install instead

Sometimes a clean install plus your data is the better result. The snapshot remembers which
packages were installed by hand:

```sh
bksys info latest --packages --manual > manual-packages.txt
sudo apt install $(cat manual-packages.txt)            # Debian/Ubuntu
bksys restore latest --path /etc --target /tmp/old-etc  # then copy back what you need
bksys restore latest --set home --target /home
```

## 5. No Python at all

Export a snapshot as a plain tar archive on any machine that has Python, and restore it with
nothing but GNU tar:

```sh
bksys export latest /media/backup/system.tar.gz
# later, anywhere:
tar --xattrs --xattrs-include='*' --numeric-owner -xpzf system.tar.gz -C /mnt
```

## 6. Moving from bksys 1.x

Old archives (`Linux_backup@YYYY-MM-DD.tar.gz`) can be imported. They become deduplicated
snapshots dated from their file names:

```sh
sudo bksys import /home/you/backup/Linux_backup@*.tar.gz
sudo bksys snapshots --tag legacy
```

Imported 1.x snapshots record the exclusions the old script used (`/home`, `/proc`, `/tmp`, …),
so restoring them with `--delete` can't erase those directories either.

## Troubleshooting

| Message | Meaning and fix |
|---|---|
| `repository is locked by … pid N` | Another bksys run (e.g. the timer) is busy. Wait, or pass `--lock-wait 600`. |
| `fstab line N refers to UUID=…` | Restored onto new filesystems; see scenario 3, step 5. |
| `cannot set file owners (not root)` | Run the restore with `sudo`, or accept files owned by you. |
| `device nodes can only be restored as root` | Same; harmless for `/dev`, which the kernel populates. |
| `chunk … is missing` / `corrupt` from `check` | The backup disk lost data. `check --read-data` lists the affected files; `forget` the damaged snapshots, then `prune`, and take a fresh backup. |
| exit status 3 after backup | The snapshot was created, but some files could not be read (listed in `bksys info`). |
