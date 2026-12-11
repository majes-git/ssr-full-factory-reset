#!/bin/bash
# Exercises the real wipe code on a loop device (needs root, losetup, unshare):
#  1. deferred first-boot script
#  2. shutdown-time wipe: the /run/initramfs-style environment is built, the
#     loop device is mounted at <env>/oldroot (as systemd-shutdown leaves the
#     old root) and /shutdown is executed in a chroot in test mode.
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d); IMG=$T/disk.img
cleanup() { [ -n "${LOOP:-}" ] && losetup -d "$LOOP" 2>/dev/null; rm -rf "$T"; }
trap cleanup EXIT
SZ=$((72*1024*1024))
fill() { dd if=/dev/urandom of="$LOOP" bs=1M count=72 status=none conv=fsync; }
is_zero() { cmp -s -n $SZ "$LOOP" /dev/zero; }
truncate -s 72M "$IMG"; LOOP=$(losetup -f --show "$IMG")
export PYTHONPATH=$HERE/src

echo "== deferred first-boot script"
fill
R=$T/root; mkdir -p $R
python3 -c "from ssr_full_factory_reset import wipe; wipe.install_deferred('$R', '$LOOP', 'zero')"
S=$R/usr/local/sbin/ssr-full-factory-reset-wipe
sed -i "s#^CONF=.*#CONF=$R/etc/ssr-full-factory-reset/wipe.conf#; s#^LOGFILE=.*#LOGFILE=$T/wipe.log#; s#/etc/systemd/system#$R/etc/systemd/system#g; s#rm -f \(.*\) /usr/local/sbin/ssr-full-factory-reset-wipe#rm -f \1 $S#; s#systemctl daemon-reload#true#" $S
bash $S; cat $T/wipe.log
is_zero || { echo "FAIL deferred wipe"; exit 1; }
[ ! -e $R/etc/systemd/system/multi-user.target.wants/ssr-full-factory-reset-wipe.service ] || { echo "FAIL not self-removed"; exit 1; }

run_shutdown() {  # $1 = method; returns the script's exit code
    local E=$T/initramfs
    python3 -c "from ssr_full_factory_reset import wipe; wipe.install_shutdown_wipe('$LOOP', '$1', root='$E')"
    [ -n "${2:-}" ] && sed -i "s/^TARGET_MAJMIN=.*/TARGET_MAJMIN=$2/" $E/etc/ssr-full-factory-reset.conf
    unshare -m bash -c "
        set -e
        mount --make-rprivate /
        mkfs.ext4 -q -F $LOOP
        mount $LOOP $E/oldroot
        mkdir -p $E/oldroot/var && mount -t tmpfs tmpfs $E/oldroot/var   # nested mount
        echo secret > $E/oldroot/data
        mount --rbind /dev $E/dev; mount -t proc proc $E/proc; mount --rbind /sys $E/sys
        if [ -n \"${EXTRA_MOUNT:-}\" ]; then mkdir -p $E/tmp/x; mount --bind $E/oldroot $E/tmp/x; fi
        SSR_FR_TEST=1 chroot $E /shutdown reboot"
}

for m in zero random discard; do
    echo "== shutdown-time wipe ($m)"
    fill
    run_shutdown $m
    case $m in
        zero) is_zero || { echo "FAIL $m"; exit 1; } ;;
        random) ! is_zero && ! grep -qa secret "$LOOP" || { echo "FAIL $m"; exit 1; } ;;
        discard) is_zero || { echo "FAIL $m (loop devices read discarded blocks as zero)"; exit 1; } ;;
    esac
done

echo "== shutdown-time wipe refuses a device mismatch"
fill
if run_shutdown zero 1:1; then echo "FAIL wiped despite mismatch"; exit 1; fi
grep -qa secret "$LOOP" || { echo "FAIL data destroyed despite mismatch"; exit 1; }

echo "== shutdown-time wipe refuses a device that is still mounted"
fill
if EXTRA_MOUNT=1 run_shutdown zero; then echo "FAIL wiped a mounted device"; exit 1; fi
is_zero && { echo "FAIL data destroyed while mounted"; exit 1; }

echo "== cancel"
python3 -c "
from ssr_full_factory_reset import wipe
assert wipe.cancel_shutdown_wipe(root='$T/initramfs')
import os; assert not os.path.exists('$T/initramfs')"
echo "ALL LOOP WIPE TESTS PASSED"
