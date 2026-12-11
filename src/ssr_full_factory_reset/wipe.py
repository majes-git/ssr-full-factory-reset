"""Wiping the previous (currently running) image volume.

Two strategies are offered:

``deferred`` (recommended)
    A small one-shot systemd service is injected into the freshly written
    image. On the first boot of the new image it overwrites the *old* volume
    (which is then inactive and unmounted) with ``shred`` and removes itself.
    The running system is never pulled out from under itself, and if the new
    image fails to boot, GRUB can still fall back to the old one.

``immediate``
    The old root volume is wiped during the reboot, *after* it has been
    unmounted. systemd-shutdown supports "returning to the initramfs": when
    ``/run/initramfs/shutdown`` exists, it switches root to ``/run/initramfs``
    (a tmpfs) after killing all processes, keeps the old root at ``/oldroot``
    and executes ``/shutdown``. dracut uses the same hook. This tool places a
    minimal environment there (bash, umount, shred, blkdiscard, dd plus their
    shared libraries). The ``/shutdown`` script unmounts ``/oldroot``, checks
    that the device is the expected one and no longer mounted, wipes it and
    reboots. The filesystem is never modified while it is mounted.

    Earlier versions overwrote the mounted root directly. On SSR the root
    ext4 is mounted with ``errors=panic``, so this caused a kernel panic.
"""

import os
import shutil
import stat
import time

from ssr_full_factory_reset import system
from ssr_full_factory_reset.util import LOG, ResetError, run, which

WIPE_METHODS = ("zero", "random", "discard")

DEFERRED_SERVICE = "ssr-full-factory-reset-wipe.service"
DEFERRED_SCRIPT = "/usr/local/sbin/ssr-full-factory-reset-wipe"
DEFERRED_CONF = "/etc/ssr-full-factory-reset/wipe.conf"

_SERVICE_UNIT = """\
# Installed by ssr-full-factory-reset. Removes itself after the first run.
[Unit]
Description=Wipe the previous SSR image volume after a factory reset
After=local-fs.target
ConditionPathExists={conf}

[Service]
Type=simple
ExecStart={script}
Nice=19
IOSchedulingClass=idle

[Install]
WantedBy=multi-user.target
"""

_SCRIPT = r"""#!/bin/bash
# Installed by ssr-full-factory-reset: wipes the volume of the image that was
# active before the factory reset, then removes itself.
set -u
CONF={conf}
LOGFILE=/var/log/ssr-full-factory-reset-wipe.log
exec >>"$LOGFILE" 2>&1
. "$CONF"

log() {{ echo "$(date '+%Y-%m-%dT%H:%M:%S%z') $*"; }}

cleanup() {{
    rm -f /etc/systemd/system/multi-user.target.wants/{service} \
          /etc/systemd/system/{service} "$CONF" {script}
    rmdir /etc/ssr-full-factory-reset 2>/dev/null
    systemctl daemon-reload || true
}}

log "wipe of $TARGET_DEVICE requested (method: $METHOD)"
if [ ! -b "$TARGET_DEVICE" ]; then
    log "ERROR: $TARGET_DEVICE is not a block device - nothing wiped"; cleanup; exit 1
fi
root_src=$(findmnt -n -o SOURCE /)
if [ "$(stat -L -c %t:%T "$root_src")" = "$(stat -L -c %t:%T "$TARGET_DEVICE")" ]; then
    log "ERROR: $TARGET_DEVICE is the running root filesystem - refusing"; cleanup; exit 1
fi
if findmnt --source "$TARGET_DEVICE" >/dev/null 2>&1; then
    log "ERROR: $TARGET_DEVICE is mounted - refusing"; cleanup; exit 1
fi

rc=1
if [ "$METHOD" = "discard" ]; then
    {{ blkdiscard -f "$TARGET_DEVICE" 2>/dev/null || blkdiscard "$TARGET_DEVICE"; }} && rc=0
    # Discarded blocks are not guaranteed to read back as zero: clear the
    # first 64 MiB (superblocks, LVM/XFS metadata) explicitly.
    dd if=/dev/zero of="$TARGET_DEVICE" bs=1M count=64 oflag=direct conv=fsync status=none || rc=1
    [ $rc -ne 0 ] && {{ log "discard not supported - falling back to zero"; METHOD=zero; }}
fi
case "$METHOD" in
    zero)   shred --force --iterations=0 --zero "$TARGET_DEVICE" && rc=0 ;;
    random) shred --force --iterations=1 "$TARGET_DEVICE" && rc=0 ;;
esac
sync
if [ $rc -eq 0 ]; then log "wipe of $TARGET_DEVICE completed"; else log "ERROR: wipe failed (rc=$rc)"; fi
cleanup
exit $rc
"""


def deferred_files(target_device, method):
    """Return ``{relative_path: (content, mode)}`` of the first-boot wipe job."""
    if method not in WIPE_METHODS:
        raise ResetError("unknown wipe method {}".format(method))
    fmt = dict(conf=DEFERRED_CONF, script=DEFERRED_SCRIPT, service=DEFERRED_SERVICE)
    conf = ("# Written by ssr-full-factory-reset on {}\nTARGET_DEVICE={}\nMETHOD={}\n"
            .format(time.strftime("%Y-%m-%dT%H:%M:%S%z"), target_device, method))
    return {
        DEFERRED_CONF.lstrip("/"): (conf, 0o600),
        DEFERRED_SCRIPT.lstrip("/"): (_SCRIPT.format(**fmt), 0o700),
        "etc/systemd/system/" + DEFERRED_SERVICE: (_SERVICE_UNIT.format(**fmt), 0o644),
    }


def install_deferred(root, target_device, method):
    """Write the first-boot wipe job into the image mounted at ``root``."""
    for rel, (content, mode) in deferred_files(target_device, method).items():
        path = os.path.join(root, rel)
        d = os.path.dirname(path)
        if not os.path.isdir(d):
            os.makedirs(d, 0o755)
        with open(path, "w") as fh:
            fh.write(content)
        os.chmod(path, mode)
    wants = os.path.join(root, "etc/systemd/system/multi-user.target.wants")
    if not os.path.isdir(wants):
        os.makedirs(wants, 0o755)
    link = os.path.join(wants, DEFERRED_SERVICE)
    if os.path.lexists(link):
        os.unlink(link)
    os.symlink("/etc/systemd/system/" + DEFERRED_SERVICE, link)
    LOG.info("first-boot wipe job for %s installed into the new image", target_device)


# --------------------------------------------------------------------------
# Immediate wipe (during shutdown, from /run/initramfs)
# --------------------------------------------------------------------------

SHUTDOWN_ROOT = os.environ.get("SSR_FR_SHUTDOWN_ROOT", "/run/initramfs")
MARKER = ".ssr-full-factory-reset"
SHUTDOWN_TOOLS = ("bash", "umount", "shred", "blkdiscard", "dd", "sync", "sleep")

# Executed by systemd-shutdown as PID 1 after switching root to
# /run/initramfs; the old root is available at /oldroot. It must never exit
# (PID 1 exiting panics the kernel), except in test mode.
_SHUTDOWN_SCRIPT = r"""#!/bin/bash
# Installed by ssr-full-factory-reset: wipe the previous SSR image volume after it
# has been unmounted by systemd-shutdown, then reboot.
export PATH=/bin
[ "${SSR_FR_TEST:-0}" = 1 ] || exec </dev/console >/dev/console 2>&1
. /etc/ssr-full-factory-reset.conf

log() { echo "[ssr-full-factory-reset] $*"; }

finish() {
    sync
    if [ "${SSR_FR_TEST:-0}" = 1 ]; then exit "${1:-0}"; fi
    echo 1 > /proc/sys/kernel/sysrq 2>/dev/null
    log "rebooting"
    echo b > /proc/sysrq-trigger
    while :; do sleep 60; done
}

log "final step: wiping $TARGET_DEV ($TARGET_MAJMIN, method $METHOD)"

# Unmount everything below /oldroot, children first.
mps=()
while read -r _ _ _ _ mp _; do
    case "$mp" in /oldroot|/oldroot/*) mps+=("$mp") ;; esac
done < /proc/self/mountinfo
for (( i=${#mps[@]}-1; i>=0; i-- )); do
    umount "${mps[i]}" 2>/dev/null || umount -l "${mps[i]}" || log "cannot unmount ${mps[i]}"
done

# Safety checks: right device, not mounted anywhere.
cur=""
read -r cur < "/sys/class/block/${TARGET_DEV##*/}/dev"
if [ "$cur" != "$TARGET_MAJMIN" ]; then
    log "ERROR: $TARGET_DEV is $cur, expected $TARGET_MAJMIN - NOT wiping"; finish 1
fi
while read -r _ _ mm _ mp _; do
    if [ "$mm" = "$TARGET_MAJMIN" ]; then
        log "ERROR: $TARGET_DEV is still mounted on $mp - NOT wiping"; finish 1
    fi
done < /proc/self/mountinfo

rc=1
if [ "$METHOD" = discard ]; then
    # -f: newer util-linux refuses (yet exits 0) on devices with a filesystem
    if { blkdiscard -f "$TARGET_DEV" 2>/dev/null || blkdiscard "$TARGET_DEV"; } && \
       dd if=/dev/zero of="$TARGET_DEV" bs=1M count=64 oflag=direct conv=fsync status=none; then
        rc=0
    else
        log "discard failed - falling back to zero"; METHOD=zero
    fi
fi
case "$METHOD" in
    zero)   shred --verbose --force --iterations=0 --zero "$TARGET_DEV" && rc=0 ;;
    random) shred --verbose --force --iterations=1 "$TARGET_DEV" && rc=0 ;;
esac
if [ $rc -eq 0 ]; then log "wipe completed"; else log "ERROR: wipe failed (rc=$rc)"; fi
finish $rc
"""


def _ldd_libs(binary):
    """Shared libraries (absolute paths) a binary needs, incl. the loader."""
    rc, out = run(["ldd", binary], check=False)
    libs = []
    for line in out.splitlines():
        line = line.strip()
        if "=>" in line:
            path = line.split("=>", 1)[1].strip().split(" (")[0].strip()
        else:
            path = line.split(" (")[0].strip()
        if path.startswith("/") and os.path.exists(path):
            libs.append(path)
    return libs


def _copy_into(root, path, dest=None):
    target = os.path.join(root, (dest or path).lstrip("/"))
    d = os.path.dirname(target)
    if not os.path.isdir(d):
        os.makedirs(d, 0o755)
    shutil.copy2(os.path.realpath(path), target)


def device_majmin(device):
    st = os.stat(device)
    if not stat.S_ISBLK(st.st_mode):
        raise ResetError("{} is not a block device".format(device))
    return "{}:{}".format(os.major(st.st_rdev), os.minor(st.st_rdev))


def preflight_immediate(state):
    """Checks for the shutdown-time wipe. Returns the device to wipe."""
    dev = os.path.realpath(system.lv_device(state.current_lv))
    device_majmin(dev)
    try:
        init = os.path.basename(os.readlink("/proc/1/exe"))
    except OSError:
        init = "?"
    if "systemd" not in init:
        raise ResetError("PID 1 is {}, not systemd - shutdown-time wipe unsupported".format(init))
    missing = [t for t in SHUTDOWN_TOOLS if not which(t)]
    if missing or not which("ldd"):
        raise ResetError("tools missing for the shutdown-time wipe: {}".format(", ".join(missing + (
            [] if which("ldd") else ["ldd"]))))
    for mp in ("/boot", "/boot/efi"):
        src = system.mount_source(mp)
        if src and os.path.ismount(mp) and system.same_device(src, dev):
            raise ResetError("{} lives on {} - wiping it would make the router unbootable".format(mp, dev))
    return dev


def install_shutdown_wipe(device, method, root=None, dry_run=False):
    """Prepare /run/initramfs so that systemd-shutdown wipes ``device``."""
    root = root or SHUTDOWN_ROOT
    if method not in WIPE_METHODS:
        raise ResetError("unknown wipe method {}".format(method))
    majmin = device_majmin(device)
    if dry_run:
        LOG.info("[dry-run] would prepare %s to wipe %s (%s) after it is unmounted at shutdown",
                 root, device, majmin)
        return
    if os.path.isdir(root):
        entries = [e for e in os.listdir(root) if e != ".need_shutdown"]
        if MARKER in entries or not entries:
            shutil.rmtree(root)
        else:
            backup = "{}.orig-{}".format(root, int(time.time()))
            LOG.warning("%s already populated - moving it to %s", root, backup)
            os.rename(root, backup)
    os.makedirs(root, 0o755)
    for d in ("bin", "etc", "dev", "proc", "sys", "run", "oldroot", "tmp"):
        os.makedirs(os.path.join(root, d), 0o755)
    for tool in SHUTDOWN_TOOLS:
        path = which(tool)
        _copy_into(root, path, "/bin/" + tool)
        for lib in _ldd_libs(path):
            _copy_into(root, lib)
    os.symlink("bash", os.path.join(root, "bin/sh"))
    for libdir in ("lib", "lib64"):  # keep usr-merged paths resolvable
        src = os.path.join(root, "usr", libdir)
        if os.path.isdir(src) and not os.path.exists(os.path.join(root, libdir)):
            os.symlink("usr/" + libdir, os.path.join(root, libdir))
    with open(os.path.join(root, "etc/ssr-full-factory-reset.conf"), "w") as fh:
        fh.write("TARGET_DEV={}\nTARGET_MAJMIN={}\nMETHOD={}\n".format(device, majmin, method))
    script = os.path.join(root, "shutdown")
    with open(script, "w") as fh:
        fh.write(_SHUTDOWN_SCRIPT)
    os.chmod(script, 0o755)
    with open(os.path.join(root, MARKER), "w") as fh:
        fh.write("created by ssr-full-factory-reset; remove {} to cancel the wipe\n".format(root))
    # Smoke test: every tool must start inside the new root.
    for tool in SHUTDOWN_TOOLS:
        if tool in ("sleep", "sync"):
            continue
        rc, out = run(["chroot", root, "/bin/" + tool, "--version"], check=False)
        if rc != 0:
            shutil.rmtree(root, ignore_errors=True)
            raise ResetError("shutdown environment broken ({} failed: {})".format(tool, out.strip()[:300]))
    LOG.info("%s will be wiped during the next shutdown, after it has been unmounted "
             "(cancel: rm -rf %s)", device, root)


def cancel_shutdown_wipe(root=None):
    root = root or SHUTDOWN_ROOT
    if os.path.isfile(os.path.join(root, MARKER)):
        shutil.rmtree(root)
        LOG.info("pending shutdown-time wipe cancelled")
        return True
    LOG.info("no pending shutdown-time wipe")
    return False
