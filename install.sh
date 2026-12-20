#!/bin/sh
# install.sh -- install bksys-ng system-wide.
#
#   sudo ./install.sh [--repo PATH] [--prefix /usr/local] [--enable-timer]
#                     [--no-init] [--migrate-1x] [--yes]
#
# What it does:
#   * builds a single-file executable (python zipapp) and installs it as
#     $PREFIX/sbin/bksys
#   * installs /etc/bksys/bksys.conf from the example if none exists, asking for
#     the repository path like the original installer did ("storage path:")
#   * installs systemd units (daily backup, monthly integrity check)
#   * creates the repository with `bksys init` unless --no-init
#   * detects a bksys 1.x installation; --migrate-1x removes it cleanly
#     (pattern-based, unlike 1.x's "delete the last two lines of /etc/profile")
set -eu

PREFIX=/usr/local
REPO=""
ENABLE_TIMER=0
DO_INIT=1
MIGRATE=0
ASSUME_YES=0
HERE=$(cd "$(dirname "$0")" && pwd)

die() { printf '\033[31minstall: %s\033[0m\n' "$*" >&2; exit 1; }
info() { printf '\033[32m==>\033[0m %s\n' "$*"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --repo) REPO=${2:?--repo needs a path}; shift 2 ;;
        --repo=*) REPO=${1#--repo=}; shift ;;
        --prefix) PREFIX=${2:?--prefix needs a path}; shift 2 ;;
        --prefix=*) PREFIX=${1#--prefix=}; shift ;;
        --enable-timer) ENABLE_TIMER=1; shift ;;
        --no-init) DO_INIT=0; shift ;;
        --migrate-1x) MIGRATE=1; shift ;;
        -y|--yes) ASSUME_YES=1; shift ;;
        -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) die "unknown option $1 (see --help)" ;;
    esac
done

[ "$(id -u)" -eq 0 ] || die "please run as root (sudo $0)"
command -v python3 >/dev/null 2>&1 || die "python3 is required"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' \
    || die "python 3.8 or newer is required (found $(python3 -V 2>&1))"

SBINDIR="$PREFIX/sbin"
DOCDIR="$PREFIX/share/doc/bksys"

# ---------------------------------------------------------------- build + install binary
info "building single-file executable"
mkdir -p "$HERE/dist"
(cd "$HERE" && python3 -c 'from bksys.repository import build_zipapp; build_zipapp("dist/bksys")')
install -d "$SBINDIR" "$DOCDIR"
install -m 0755 "$HERE/dist/bksys" "$SBINDIR/bksys"
install -m 0644 "$HERE/README.md" "$DOCDIR/README.md"
for doc in "$HERE"/docs/*.md; do install -m 0644 "$doc" "$DOCDIR/"; done
info "installed $SBINDIR/bksys ($("$SBINDIR/bksys" version))"

# ---------------------------------------------------------------- bksys 1.x detection
OLD_DIR=""
if grep -q '^export Bkdir=' /etc/profile 2>/dev/null; then
    OLD_DIR=$(sed -n 's/^export Bkdir=//p' /etc/profile | tail -n 1)
fi
if [ -n "$OLD_DIR" ] || [ -d /usr/share/bksys ]; then
    info "found a bksys 1.x installation${OLD_DIR:+ (archives in $OLD_DIR)}"
    if [ "$MIGRATE" -eq 1 ]; then
        cp -p /etc/profile /etc/profile.bksys1.bak
        # 1.x wrote "# Bkd enviroment set " (sic, with a trailing space) and "export Bkdir=...".
        sed -i '/^# Bkd enviroment set *$/d; /^export Bkdir=/d' /etc/profile
        rm -f /usr/bin/bksys
        rm -rf /usr/share/bksys
        info "removed bksys 1.x (backup of /etc/profile: /etc/profile.bksys1.bak)"
    else
        echo "    re-run with --migrate-1x to remove it (your old archives are kept)."
    fi
fi

# ---------------------------------------------------------------- configuration
install -d -m 0755 /etc/bksys
CONF=/etc/bksys/bksys.conf
if [ ! -e "$CONF" ]; then
    if [ -z "$REPO" ] && [ -t 0 ] && [ "$ASSUME_YES" -eq 0 ]; then
        printf 'Where should backups be stored? (a path on another disk)\nstorage path: '
        read -r REPO
    fi
    REPO=${REPO:-/mnt/backup/bksys}
    case "$REPO" in /*) ;; *) die "the repository path must be absolute: $REPO" ;; esac
    escaped=$(printf '%s' "$REPO" | sed 's/[&|\\]/\\&/g')
    sed "s|^path = .*|path = $escaped|" "$HERE/etc/bksys.conf.example" > "$CONF"
    chmod 0644 "$CONF"
    info "wrote $CONF (repository: $REPO)"
else
    info "keeping existing $CONF"
    REPO=$("$SBINDIR/bksys" config 2>/dev/null | sed -n 's/^repository *//p')
    case "$REPO" in "("*) REPO="" ;; esac
fi

# ---------------------------------------------------------------- systemd units
HAVE_SYSTEMD=0
if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
    HAVE_SYSTEMD=1
    for unit in bksys-backup.service bksys-backup.timer bksys-check.service bksys-check.timer; do
        sed "s|@SBINDIR@|$SBINDIR|g; s|/usr/local/share/doc/bksys|$DOCDIR|g" \
            "$HERE/systemd/$unit" > "/etc/systemd/system/$unit"
    done
    systemctl daemon-reload
    info "installed systemd units (bksys-backup.timer, bksys-check.timer)"
    if [ "$ENABLE_TIMER" -eq 1 ]; then
        systemctl enable --now bksys-backup.timer bksys-check.timer
        info "enabled the daily backup and monthly check timers"
    fi
else
    info "systemd not detected; schedule '$SBINDIR/bksys backup' with cron instead"
fi

# ---------------------------------------------------------------- repository
if [ "$DO_INIT" -eq 1 ] && [ -n "$REPO" ] && [ ! -e "$REPO/config.json" ]; then
    if mkdir -p "$REPO" 2>/dev/null && "$SBINDIR/bksys" init; then
        :
    else
        echo "    could not create the repository now (is the backup disk mounted?)."
        echo "    run 'sudo bksys init' once it is available."
    fi
fi

echo
info "done. Next steps:"
echo "    sudo bksys backup              # first backup (full; later ones are incremental)"
echo "    sudo bksys snapshots           # list snapshots"
if [ "$HAVE_SYSTEMD" -eq 1 ] && [ "$ENABLE_TIMER" -eq 0 ]; then
    echo "    sudo systemctl enable --now bksys-backup.timer bksys-check.timer   # daily backups"
elif [ "$HAVE_SYSTEMD" -eq 0 ]; then
    echo "    echo '30 3 * * * root $SBINDIR/bksys --no-progress backup' > /etc/cron.d/bksys   # daily backups"
fi
if [ -n "$OLD_DIR" ]; then
    echo "    sudo bksys import $OLD_DIR/Linux_backup@*.tar.gz   # bring 1.x archives along"
fi
