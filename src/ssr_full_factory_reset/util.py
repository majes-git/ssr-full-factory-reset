"""Shared helpers: paths, logging, command execution and small utilities."""

import logging
import os
import shlex
import subprocess
import sys

LOG = logging.getLogger("ssr-full-factory-reset")


def _env_path(name, default):
    """Return a path that can be overridden through an environment variable.

    The overrides exist for testing on non-SSR machines. They are not meant
    for production use.
    """
    return os.environ.get("SSR_FR_" + name, default)


class Paths(object):
    """Well-known locations on an image-based SSR (derived from ember logs)."""

    # Where ember keeps downloaded IBU images ("Looking for downloads in ...").
    IMAGE_CACHE = _env_path("IMAGE_CACHE", "/var/lib/ssr-upgrade/images")
    # The unpacker shipped with the running image.
    UNPACKER = _env_path("UNPACKER", "/usr/libexec/unpacker.sh")
    # Ember (SSR upgrade service) REST API, served on a unix socket.
    EMBER_SOCKET = _env_path("EMBER_SOCKET", "/var/run/128technology/ember.sock")
    # Release signing key used by ember for RPMs and image checksums.
    RELEASE_KEY = _env_path("RELEASE_KEY", "/etc/pki/ssr-upgrade/GPG-RPM-KEY-128T-RELEASE")
    # Directories scanned for dnf repo definitions (Artifactory credentials).
    REPO_DIRS = _env_path("REPO_DIRS", "/etc/yum.repos.d:/etc/ssr-upgrade").split(":")
    # Volume group used by image-based installs.
    VOLUME_GROUP = _env_path("VOLUME_GROUP", "vg00")
    # Optional LV holding factory images (/dev/vg00/factory-ibu).
    FACTORY_LV = _env_path("FACTORY_LV", "factory-ibu")
    FACTORY_DEV = _env_path("FACTORY_DEV", "/dev/vg00/factory-ibu")
    # Directory holding GRUB's 128T variable files (on the 128T_BOOT partition);
    # its parent is treated as the boot partition (/boot).
    GRUB_DIRS = _env_path("GRUB_DIRS", "/boot/grub2:/boot/grub").split(":")
    # Scratch directory for mounts and temporary files.
    WORK_DIR = _env_path("WORK_DIR", "/var/lib/ssr-full-factory-reset")


# Image letter -> logical volume name, as reported by unpacker.sh
# ("Installing into : b [volume /dev/mapper/vg00-altroot]").
IMAGE_TO_LV = {"a": "root", "b": "altroot"}
LV_TO_IMAGE = dict((v, k) for k, v in IMAGE_TO_LV.items())


class ResetError(Exception):
    """Fatal error that aborts the operation with a readable message."""


class CommandError(ResetError):
    """A command returned a non-zero exit status."""

    def __init__(self, cmd, returncode, output):
        self.cmd = cmd
        self.returncode = returncode
        self.output = output
        msg = "command failed (exit {}): {}".format(returncode, quote_cmd(cmd))
        if output and output.strip():
            msg += "\n" + output.strip()[-2000:]
        super(CommandError, self).__init__(msg)


def quote_cmd(cmd):
    return " ".join(shlex.quote(str(c)) for c in cmd)


def setup_logging(verbose=False, logfile=None):
    LOG.setLevel(logging.DEBUG)
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    handler.setFormatter(logging.Formatter("%(levelname)-7s %(message)s"))
    LOG.addHandler(handler)
    if logfile:
        try:
            d = os.path.dirname(logfile)
            if d and not os.path.isdir(d):
                os.makedirs(d)
            fh = logging.FileHandler(logfile)
            fh.setLevel(logging.DEBUG)
            fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
            LOG.addHandler(fh)
        except (IOError, OSError) as exc:
            LOG.warning("cannot write log file %s: %s", logfile, exc)


def run(cmd, check=True, capture=True, stream=False, dry_run=False, env=None, timeout=None):
    """Run a command and return ``(returncode, output)``.

    :param stream: print output line by line while the command runs (used for
        long-running steps such as unpacker.sh).
    :param dry_run: only log the command and return ``(0, "")``.
    """
    cmd = [str(c) for c in cmd]
    if dry_run:
        LOG.info("[dry-run] would run: %s", quote_cmd(cmd))
        return 0, ""
    LOG.debug("running: %s", quote_cmd(cmd))
    if stream:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                universal_newlines=True, env=env)
        lines = []
        for line in proc.stdout:
            line = line.rstrip("\n")
            lines.append(line)
            LOG.info("  | %s", line)
        proc.wait()
        output = "\n".join(lines)
        rc = proc.returncode
    else:
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE if capture else None,
                                  stderr=subprocess.STDOUT if capture else None,
                                  universal_newlines=True, env=env, timeout=timeout)
        except OSError as exc:
            if check:
                raise ResetError("cannot execute {}: {}".format(cmd[0], exc))
            return 127, str(exc)
        output = proc.stdout or ""
        rc = proc.returncode
        if output.strip():
            LOG.debug("output: %s", output.strip()[-4000:])
    if check and rc != 0:
        raise CommandError(cmd, rc, output)
    return rc, output


def which(name, extra=("/usr/sbin", "/sbin", "/usr/bin", "/bin")):
    """Locate an executable, also looking in sbin directories (sudo PATH)."""
    paths = os.environ.get("PATH", "").split(os.pathsep) + list(extra)
    for p in paths:
        cand = os.path.join(p, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def human_size(num):
    num = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(num) < 1024.0 or unit == "TiB":
            return "{:.1f} {}".format(num, unit) if unit != "B" else "{:d} B".format(int(num))
        num /= 1024.0
    return str(num)


def free_space(path):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def ensure_dir(path, mode=0o700):
    if not os.path.isdir(path):
        os.makedirs(path, mode)
    return path


def confirm(prompt, expected):
    """Ask the operator to type ``expected`` to continue. Returns bool."""
    if not sys.stdin.isatty():
        LOG.error("no interactive terminal available for confirmation; use --yes")
        return False
    try:
        answer = input("{} [type '{}' to continue]: ".format(prompt, expected))
    except EOFError:
        return False
    return answer.strip() == expected


def print_table(rows, headers, out=None):
    """Print a simple left-aligned text table."""
    out = out or sys.stdout
    if not rows:
        out.write("  (none)\n")
        return
    rows = [[("" if c is None else str(c)) for c in r] for r in rows]
    widths = [len(h) for h in headers]
    for r in rows:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], len(c))
    fmt = "  " + "  ".join("{:<%d}" % w for w in widths) + "\n"
    out.write(fmt.format(*headers))
    out.write(fmt.format(*["-" * w for w in widths]))
    for r in rows:
        out.write(fmt.format(*r))
