#!/bin/sh
# uninstall.sh -- remove bksys-ng.
#
#   sudo ./uninstall.sh [--prefix /usr/local] [--purge-config]
#
# Your backup repository is never deleted by this script; remove it yourself
# once you are sure you no longer need the snapshots in it.
set -eu

PREFIX=/usr/local
PURGE=0
while [ $# -gt 0 ]; do
    case "$1" in
        --prefix) PREFIX=${2:?}; shift 2 ;;
        --prefix=*) PREFIX=${1#--prefix=}; shift ;;
        --purge-config) PURGE=1; shift ;;
        -h|--help) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown option $1" >&2; exit 1 ;;
    esac
done
[ "$(id -u)" -eq 0 ] || { echo "please run as root" >&2; exit 1; }

REPO=""
if [ -x "$PREFIX/sbin/bksys" ]; then
    REPO=$("$PREFIX/sbin/bksys" config 2>/dev/null | sed -n 's/^repository *//p' || true)
    case "$REPO" in "("*) REPO="" ;; esac
fi

if command -v systemctl >/dev/null 2>&1; then
    systemctl disable --now bksys-backup.timer bksys-check.timer 2>/dev/null || true
    rm -f /etc/systemd/system/bksys-backup.service /etc/systemd/system/bksys-backup.timer \
          /etc/systemd/system/bksys-check.service /etc/systemd/system/bksys-check.timer
    systemctl daemon-reload 2>/dev/null || true
fi
rm -f "$PREFIX/sbin/bksys"
rm -rf "$PREFIX/share/doc/bksys"
if [ "$PURGE" -eq 1 ]; then
    rm -rf /etc/bksys
    rm -f /var/log/bksys.log /var/log/bksys.log.[0-9]*
fi

echo "bksys-ng removed."
[ "$PURGE" -eq 1 ] || echo "kept /etc/bksys (use --purge-config to remove it)."
if [ -n "$REPO" ]; then
    echo "your snapshots are still in $REPO -- it also contains bksys.pyz, so you can"
    echo "restore from it later with: python3 $REPO/bksys.pyz -R $REPO snapshots"
fi
