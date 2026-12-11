"""Make the boot partition (128T_BOOT, /boot) look like a fresh ISO install.

``unpacker.sh`` behaves differently when it runs from an installed system
(``do_normal_install`` + ``install_boot_fileset``) than from the ISO installer
(``do_iso_install``). The ISO writes the whole boot partition from the image
(``p2``) and then sets a few values. An upgrade only adds the new image's
kernel/initramfs/vars and leaves everything else in place. It also marks the
system as "upgraded". After the unpacker run this module removes the
upgrade-specific state so that the next boot behaves like the first boot after
an ISO install:

=============================  =================================================
upgrade (normal mode) leaves   fresh ISO install has / this module does
=============================  =================================================
/boot/skip_ssr_bootstrap       absent: the hardware bootstrapper runs on first
                               boot -> removed
/boot/128t_boot_state with     next_boot=<new image>, health check IN_PROGRESS
next_boot=<old image>          -> rewritten (unpacker writes it *before* the boot
(no --set-active)              image is switched)
<old>.vars, <old>.vars.app,    only the installed image -> removed (no menu entry
/boot/image_<old>/             for the old image)
<new>.vars.app,                absent, created only by firstboot/initializer
rescue.vars.app (copied from   -> removed, incl. the ``source`` line in
the running system, e.g.       <new>.vars
crashkernel=192M)
<new>_version=7.2.4-4.r2       plain version as shown by a fresh install
                               (``SSR-7.2.4``) -> set
active_boot_entry="b"          active_boot_entry=a (no quotes) -> no quotes
common_kernel_args with any    "nomodeset rhgb quiet LANG=en_US.UTF-8" plus the
args added over time           install-time choices console=, cloud-init=,
                               fips= -> rebuilt from those (x86_64 only)
grub2/grubenv                  removed by the ISO installer -> removed
/boot/log/unpacker.log.N       only the installer's log -> rotated logs of the
                               old system removed
=============================  =================================================

Not reproducible from an installed system (reported, not changed): the
bootloader itself (MBR/ESP, grub.cfg, 128t_grub.cfg, rescue kernel) keeps the
version of the original ISO install; the ISO pre-populates
/var/lib/install128t/repos/saved from the ISO's package directory and copies
BOOTSTRAP scriptlets, which an IBU image does not contain.
"""

import glob
import os
import re
import shutil
import tempfile
import time

from ssr_full_factory_reset.util import LOG, Paths, ResetError

COMMON_VARS = "128t_common_grub.vars"
BOOT_STATE = "128t_boot_state"
SKIP_FILES = ("skip_ssr_bootstrap", "skip_bootstrap")
# unpacker.sh: DEFAULT_KERNEL_ARGS, "taken from SSR 5.x"
DEFAULT_KERNEL_ARGS = "nomodeset rhgb quiet LANG=en_US.UTF-8"
# Install-time choices the ISO installer writes into common_kernel_args.
INSTALL_TIME_ARGS = ("console=", "cloud-init=", "fips=")


def find_grub_dir():
    for d in Paths.GRUB_DIRS:
        if os.path.isfile(os.path.join(d, COMMON_VARS)):
            return d
    return None


def _read(path):
    with open(path) as fh:
        return fh.read().splitlines()


def _write(path, lines):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write("\n".join(lines) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.rename(tmp, path)


def set_var(lines, key, value):
    """Replace (or append) ``key=value`` in a list of vars-file lines."""
    pat = re.compile(r"^\s*{}\s*=".format(re.escape(key)))
    out, done = [], False
    for line in lines:
        if pat.match(line):
            if not done:
                out.append("{}={}".format(key, value))
                done = True
            continue
        out.append(line)
    if not done:
        out.append("{}={}".format(key, value))
    return out


def get_var(lines, key):
    pat = re.compile(r"^\s*{}\s*=\s*(.*)$".format(re.escape(key)))
    for line in lines:
        m = pat.match(line)
        if m:
            return m.group(1).strip().strip('"')
    return None


def fresh_common_kernel_args(current):
    """Default args plus the install-time console/cloud-init/fips choices."""
    kept = [t for t in (current or "").split() if t.startswith(INSTALL_TIME_ARGS)]
    return " ".join([DEFAULT_KERNEL_ARGS] + kept)


def boot_state_lines(target):
    # Same content as unpacker.sh set_system_state() writes on an ISO install.
    return ["next_boot={}".format(target), "health_check_enabled=1",
            "health_check_retries=3", "health_check_status=IN_PROGRESS"]


class Plan(object):
    def __init__(self):
        self.writes = {}       # path -> lines
        self.removals = []     # files
        self.dirs = []         # directories (removed recursively)
        self.notes = []        # human readable summary

    def describe(self):
        return self.notes


def plan(grub_dir, target, old, version, arch="x86_64", keep_old_entry=False,
         keep_app_args=False, keep_kernel_args=False, dry_run=False):
    p = Plan()
    boot = os.path.dirname(grub_dir.rstrip("/"))

    # 128t_common_grub.vars
    common = os.path.join(grub_dir, COMMON_VARS)
    lines = set_var(_read(common), "active_boot_entry", target)
    p.notes.append("active_boot_entry={}".format(target))
    if arch == "x86_64" and not keep_kernel_args:
        cur = get_var(lines, "common_kernel_args")
        if cur is not None:
            new = fresh_common_kernel_args(cur)
            lines = set_var(lines, "common_kernel_args", '"{}"'.format(new))
            if new != cur:
                p.notes.append('common_kernel_args="{}" (was "{}")'.format(new, cur))
    p.writes[common] = lines

    # <target>.vars
    tvars = os.path.join(grub_dir, "{}.vars".format(target))
    if os.path.isfile(tvars):
        lines = _read(tvars)
    elif dry_run:
        lines = []  # unpacker has not written it yet
    else:
        raise ResetError("{} missing - unpacker did not update the boot files".format(tvars))
    if version:
        lines = set_var(lines, "{}_version".format(target), version)
        p.notes.append("{}_version={}".format(target, version))
    else:
        LOG.warning("image version unknown - leaving %s_version unchanged", target)
    if not keep_app_args:
        app = "{}.vars.app".format(target)
        lines = [l for l in lines if not re.match(r"^\s*source\s+\S*/{}\s*$".format(re.escape(app)), l)]
    if lines or not dry_run:
        p.writes[tvars] = lines

    # /boot/128t_boot_state
    p.writes[os.path.join(boot, BOOT_STATE)] = boot_state_lines(target)
    p.notes.append("{}: next_boot={}, health check IN_PROGRESS".format(BOOT_STATE, target))

    # files to remove
    cands = []
    if not keep_old_entry:
        cands += [os.path.join(grub_dir, "{}.vars".format(old)),
                  os.path.join(grub_dir, "{}.vars.app".format(old))]
        old_dir = os.path.join(boot, "image_{}".format(old))
        if os.path.isdir(old_dir):
            p.dirs.append(old_dir)
    if not keep_app_args:
        cands += [os.path.join(grub_dir, "{}.vars.app".format(target)),
                  os.path.join(grub_dir, "rescue.vars.app")]
    cands += [os.path.join(boot, f) for f in SKIP_FILES]
    cands.append(os.path.join(grub_dir, "grubenv"))
    cands += sorted(glob.glob(os.path.join(boot, "log", "unpacker.log.*")))
    p.removals = [c for c in cands if os.path.lexists(c)]
    if dry_run and not keep_app_args:
        # created by unpacker during the (skipped) install
        for name in ("{}.vars.app".format(target), "rescue.vars.app"):
            c = os.path.join(grub_dir, name)
            if c not in p.removals:
                p.removals.append(c)
    return p


def finalize(target, old, version, arch="x86_64", keep_old_entry=False, keep_app_args=False,
             keep_kernel_args=False, backup_dir=None, dry_run=False):
    """Apply :func:`plan` to the live boot partition."""
    grub_dir = find_grub_dir()
    if not grub_dir:
        LOG.warning("GRUB vars (%s) not found in %s - boot partition left as written by unpacker",
                    COMMON_VARS, ", ".join(Paths.GRUB_DIRS))
        return None
    p = plan(grub_dir, target, old, version, arch, keep_old_entry, keep_app_args,
             keep_kernel_args, dry_run)
    prefix = "[dry-run] would " if dry_run else ""
    for n in p.notes:
        LOG.info("%sset %s", prefix, n)
    for f in p.removals + p.dirs:
        LOG.info("%sremove %s", prefix, f)
    if dry_run:
        return p
    boot = os.path.dirname(grub_dir.rstrip("/"))
    if backup_dir:
        if not os.path.isdir(backup_dir):
            os.makedirs(backup_dir, 0o700)
        bdir = tempfile.mkdtemp(prefix="boot-backup-{}-".format(time.strftime("%Y%m%d-%H%M%S")),
                                dir=backup_dir)
        shutil.copytree(grub_dir, os.path.join(bdir, os.path.basename(grub_dir)))
        for f in [os.path.join(boot, BOOT_STATE)] + [r for r in p.removals if r.startswith(boot)
                                                      and not r.startswith(grub_dir)]:
            if os.path.isfile(f):
                rel = os.path.relpath(f, boot)
                os.makedirs(os.path.dirname(os.path.join(bdir, rel)) or bdir, exist_ok=True)
                shutil.copy2(f, os.path.join(bdir, rel))
        LOG.debug("boot files backed up to %s (image directories are not backed up)", bdir)
    for path, lines in sorted(p.writes.items()):
        if not os.path.isfile(path) or lines != _read(path):
            _write(path, lines)
    for f in p.removals:
        os.unlink(f)
    for d in p.dirs:
        shutil.rmtree(d)
    os.sync()
    return p
