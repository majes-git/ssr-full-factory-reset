"""Access to the router: architecture, LVM layout, unpacker.sh and mounts."""

import json
import os
import platform
import re
import socket
import tempfile

from ssr_full_factory_reset.images import normalize_arch
from ssr_full_factory_reset.util import IMAGE_TO_LV, LOG, Paths, ResetError, run, which


def detect_arch():
    """Architecture of the running system (same logic as ember/unpacker)."""
    rpm = which("rpm")
    if rpm:
        rc, out = run([rpm, "--eval", "%{_arch}"], check=False)
        if rc == 0 and out.strip() and "%" not in out:
            try:
                return normalize_arch(out.strip())
            except ResetError:
                pass
    return normalize_arch(platform.machine())


def hostname():
    return socket.gethostname()


def is_root():
    return os.geteuid() == 0


def lv_device(lv):
    return "/dev/mapper/{}-{}".format(Paths.VOLUME_GROUP, lv)


def list_lvs():
    """Return ``{lv_name: size_string}`` of the SSR volume group."""
    lvm = which("lvm")
    if not lvm:
        raise ResetError("lvm not found - is this an SSR?")
    _, out = run([lvm, "lvs", "-o", "lv_name,lv_size", "--units", "G", Paths.VOLUME_GROUP,
                  "--reportformat", "json"])
    data = json.loads(out)
    lvs = {}
    for rep in data.get("report", []):
        for lv in rep.get("lv", []):
            lvs[lv["lv_name"]] = lv.get("lv_size")
    return lvs


def is_image_based():
    try:
        lvs = list_lvs()
    except (ResetError, ValueError) as exc:
        LOG.debug("cannot read LVM layout: %s", exc)
        return False
    return all(lv in lvs for lv in IMAGE_TO_LV.values())


def mount_source(target):
    """Device mounted at ``target`` (e.g. '/'), or None."""
    findmnt = which("findmnt")
    if not findmnt:
        return None
    rc, out = run([findmnt, "-n", "-o", "SOURCE", "--target", target], check=False)
    return out.strip().splitlines()[0] if rc == 0 and out.strip() else None


def mount_targets(device):
    """Mount points of ``device`` (empty list when not mounted)."""
    findmnt = which("findmnt")
    if not findmnt:
        raise ResetError("findmnt not found")
    rc, out = run([findmnt, "--source", device, "--raw", "--output=TARGET", "--noheadings"], check=False)
    return [l.strip() for l in out.splitlines() if l.strip()] if rc == 0 else []


def same_device(a, b):
    """Compare two block device paths (resolving /dev/mapper and /dev/dm-N)."""
    try:
        return os.stat(a).st_rdev == os.stat(b).st_rdev
    except OSError:
        return os.path.realpath(a) == os.path.realpath(b)


def fs_type(device):
    blkid = which("blkid")
    if not blkid:
        return None
    rc, out = run([blkid, "-o", "value", "-s", "TYPE", device], check=False)
    return out.strip() or None if rc == 0 else None


def mount(device, readonly=True, prefix="mnt-"):
    """Mount ``device`` on a fresh temporary directory and return the path."""
    base = Paths.WORK_DIR
    if not os.path.isdir(base):
        os.makedirs(base, 0o700)
    mnt = tempfile.mkdtemp(prefix=prefix, dir=base)
    opts = ["ro" if readonly else "rw"]
    if fs_type(device) == "xfs":
        # A freshly written image may carry the same XFS UUID as the running
        # root (e.g. when resetting to the installed version).
        opts.append("nouuid")
    rc, out = run(["mount", "-o", ",".join(opts), device, mnt], check=False)
    if rc != 0:
        os.rmdir(mnt)
        raise ResetError("mount of {} failed: {}".format(device, out.strip()))
    return mnt


def umount(mnt):
    run(["umount", mnt], check=False)
    try:
        os.rmdir(mnt)
    except OSError:
        pass


class Unpacker(object):
    """Thin wrapper around ``unpacker.sh``."""

    def __init__(self, path, dry_run=False):
        self.path = path
        self.dry_run = dry_run
        if not os.path.isfile(path):
            raise ResetError("unpacker not found: {}".format(path))

    def _query(self, *args):
        _, out = run([self.path] + list(args))
        lines = [l.strip() for l in out.splitlines() if l.strip()]
        value = lines[-1] if lines else ""
        if value not in IMAGE_TO_LV:
            raise ResetError("unexpected output from {} {}: {!r}".format(self.path, " ".join(args), out))
        return value

    def current_image(self):
        return self._query("--get-current-image")

    def boot_image(self):
        return self._query("--get-boot-image")

    def set_boot_image(self, image):
        if image not in IMAGE_TO_LV:
            raise ResetError("invalid image letter {}".format(image))
        run([self.path, "--set-boot-image", image], dry_run=self.dry_run)

    def supports(self, option):
        rc, out = run(["bash", self.path, "--help"], check=False)
        return option in out

    def install(self, image_path, extra_args=(), verbose=False):
        # Same invocation as ember: unpacker writes into the inactive image.
        # Deliberately no --set-active (done separately after verification)
        # and no --overlay/--runfile: nothing of the old system is carried over.
        cmd = [self.path, "--install-image", image_path]
        if verbose:
            cmd.append("--verbose")
        cmd.extend(extra_args)
        _, out = run(cmd, stream=True, dry_run=self.dry_run)
        m = re.search(r"Installing into\s*:\s*([ab])\b", out)
        return m.group(1) if m else None


def other_image(image):
    return "b" if image == "a" else "a"


class SystemState(object):
    """Snapshot of the boot/image state of the router."""

    def __init__(self, unpacker):
        self.arch = detect_arch()
        self.hostname = hostname()
        self.lvs = list_lvs()
        missing = [lv for lv in IMAGE_TO_LV.values() if lv not in self.lvs]
        if missing:
            raise ResetError("LVs {} missing in {} - the system is not installed image-based "
                             "(convert it first, e.g. with an ember upgrade)".format(
                                 ", ".join(missing), Paths.VOLUME_GROUP))
        self.current = unpacker.current_image()
        self.next_boot = unpacker.boot_image()
        self.target = other_image(self.current)
        self.current_lv = IMAGE_TO_LV[self.current]
        self.target_lv = IMAGE_TO_LV[self.target]
        root = mount_source("/")
        # Cross-check what unpacker reports with what is actually mounted on /.
        if root and not same_device(root, lv_device(self.current_lv)):
            raise ResetError("unpacker reports image '{}' ({}) as current, but / is mounted from {}"
                             .format(self.current, lv_device(self.current_lv), root))
        self.root_device = root or lv_device(self.current_lv)

    def describe(self):
        return [
            ("hostname", self.hostname),
            ("architecture", self.arch),
            ("current image", "{} ({}, {})".format(self.current, lv_device(self.current_lv),
                                                   self.lvs.get(self.current_lv))),
            ("next boot image", "{} ({})".format(self.next_boot, lv_device(IMAGE_TO_LV[self.next_boot]))),
            ("reset target", "{} ({}, {})".format(self.target, lv_device(self.target_lv),
                                                  self.lvs.get(self.target_lv))),
            ("factory image LV", "/dev/{}/{} ({})".format(Paths.VOLUME_GROUP, Paths.FACTORY_LV,
                                                           self.lvs[Paths.FACTORY_LV])
             if Paths.FACTORY_LV in self.lvs else "none"),
        ]


def ssr_version():
    """Installed SSR version (best effort, for display only)."""
    rpm = which("rpm")
    if not rpm:
        return None
    for pkg in ("128T", "SSR"):
        rc, out = run([rpm, "-q", "--queryformat", "%{version}-%{release}", pkg], check=False)
        if rc == 0 and out.strip():
            return out.strip()
    return None


def stop_service(name, dry_run=False):
    run(["systemctl", "stop", name], check=False, dry_run=dry_run)

