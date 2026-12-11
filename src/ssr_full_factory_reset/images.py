"""IBU image handling: name parsing, cache scanning, inspection and verification.

IBU (image based upgrade) files look like::

    SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar
    SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar.sha256sum
    SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar.sha256sum.asc

The tar archive contains (among the compressed root filesystem slices) the
``unpacker.sh`` that matches the image and ``rpmdb_as-built.tar.lrz``.
"""

import glob
import hashlib
import os
import re
import shutil
import tarfile
import tempfile

from ssr_full_factory_reset.util import LOG, Paths, ResetError, human_size, run, which

ARCHES = ("x86_64", "aarch64")

# Aliases reported by `uname -m` or used colloquially.
ARCH_ALIASES = {
    "x86_64": "x86_64", "amd64": "x86_64", "x86": "x86_64", "x64": "x86_64",
    "aarch64": "aarch64", "arm64": "aarch64", "armv8": "aarch64",
}

IMAGE_RE = re.compile(
    r"^(?P<product>SSR|128T)-"
    r"(?P<version>\d+\.\d+\.\d+)-(?P<build>\d+)"
    r"(?:\.(?P<rtag>r\d+))?"
    r"\.(?P<dist>el\d+)"
    r"\.(?P<arch>x86_64|aarch64)"
    r"\.ibu-v(?P<ibu>\d+)\.tar$"
)

SUPPORTED_IBU_VERSIONS = ("1",)

# ELF e_machine values used to identify the architecture of binaries.
ELF_MACHINES = {0x3E: "x86_64", 0xB7: "aarch64"}


def normalize_arch(arch):
    if arch is None:
        return None
    a = ARCH_ALIASES.get(arch.strip().lower())
    if not a:
        raise ResetError("unsupported architecture '{}' (supported: {})".format(arch, ", ".join(ARCHES)))
    return a


def _version_key(text):
    return tuple(int(x) if x.isdigit() else x for x in re.split(r"[.\-]", text))


class ImageInfo(object):
    """Metadata about an IBU image file (local or remote)."""

    def __init__(self, filename, path=None, url=None, size=None, source="cache"):
        self.filename = filename
        self.path = path
        self.url = url
        self.size = size
        self.source = source
        m = IMAGE_RE.match(filename)
        self.parsed = bool(m)
        g = m.groupdict() if m else {}
        self.product = g.get("product")
        self.version = g.get("version")
        self.build = g.get("build")
        self.rtag = g.get("rtag")
        self.dist = g.get("dist")
        self.arch = g.get("arch")
        self.ibu = g.get("ibu")
        # Shown to the operator instead of a temporary mount path.
        self.display = path or url or filename
        self.has_checksum = bool(path) and os.path.isfile(path + ".sha256sum")

    @classmethod
    def from_path(cls, path, source="cache"):
        size = os.path.getsize(path) if os.path.exists(path) else None
        return cls(os.path.basename(path), path=path, size=size, source=source)

    @property
    def full_version(self):
        """Version string as used by ember, e.g. ``7.2.5-9``."""
        if not self.parsed:
            return None
        return "{}-{}".format(self.version, self.build)

    @property
    def name(self):
        """Image name as used by ember, e.g. ``SSR-7.2.5-9.r2.el9.x86_64.ibu-v1``."""
        return self.filename[:-4] if self.filename.endswith(".tar") else self.filename

    def sort_key(self):
        return (_version_key(self.version or "0"), int(self.build or 0), self.filename)

    def matches(self, wanted):
        """Return True if ``wanted`` identifies this image.

        Accepted forms: ``7.2.5``, ``7.2.5-9``, ``SSR-7.2.5-9``, the image
        name or the file name.
        """
        if not wanted:
            return False
        w = wanted.strip()
        for prefix in ("SSR-", "128T-"):
            if w.startswith(prefix):
                w = w[len(prefix):]
                break
        if w in (self.filename, self.name):
            return True
        if not self.parsed:
            return False
        if w == self.version or w == self.full_version:
            return True
        # e.g. 7.2.5-9.r2.el9 (longer than "version-build", prefix of the name)
        rest = self.filename.split("-", 1)[-1]
        return len(w) > len(self.full_version) and rest.startswith(w)

    @property
    def checksum_path(self):
        return self.path + ".sha256sum" if self.path else None

    @property
    def signature_path(self):
        return self.path + ".sha256sum.asc" if self.path else None

    def __repr__(self):
        return "ImageInfo({!r}, source={!r})".format(self.filename, self.source)


def is_image_filename(name):
    return name.endswith(".tar") and ".ibu-v" in name


def scan_dir(directory, source="cache", recursive=False, max_depth=2):
    """Return all IBU images found in ``directory``."""
    result = []
    if not os.path.isdir(directory):
        return result
    if recursive:
        base_depth = directory.rstrip(os.sep).count(os.sep)
        for root, dirs, files in os.walk(directory):
            if root.count(os.sep) - base_depth >= max_depth:
                dirs[:] = []
            for f in files:
                if is_image_filename(f):
                    result.append(ImageInfo.from_path(os.path.join(root, f), source=source))
    else:
        for p in glob.glob(os.path.join(directory, "*.tar")):
            if is_image_filename(os.path.basename(p)):
                result.append(ImageInfo.from_path(p, source=source))
    result.sort(key=lambda i: i.sort_key())
    return result


def scan_cache():
    return scan_dir(Paths.IMAGE_CACHE, source="cache")


def select_image(images, wanted, arch):
    """Pick the image matching ``wanted`` (or the newest if None) for ``arch``."""
    cands = [i for i in images if i.arch in (None, arch)]
    if wanted:
        cands = [i for i in cands if i.matches(wanted)]
    if not cands:
        return None
    cands.sort(key=lambda i: i.sort_key())
    return cands[-1]


# --------------------------------------------------------------------------
# Inspection
# --------------------------------------------------------------------------

def list_members(path):
    try:
        with tarfile.open(path, "r:") as tf:
            return tf.getmembers()
    except (tarfile.TarError, IOError, OSError) as exc:
        raise ResetError("{} is not a readable IBU tar archive: {}".format(path, exc))


def detect_arch_from_tar(path, members=None):
    """Best-effort architecture detection from the archive content.

    Used when the file name does not carry the architecture (e.g. renamed
    downloads). Looks at member names, ELF headers and small text files.
    """
    members = members if members is not None else list_members(path)
    for m in members:
        for a in ARCHES:
            if a in m.name:
                return a
    with tarfile.open(path, "r:") as tf:
        for m in members:
            if not m.isfile() or m.size > 4 * 1024 * 1024:
                continue
            fh = tf.extractfile(m)
            if fh is None:
                continue
            head = fh.read(20)
            if head[:4] == b"\x7fELF" and len(head) >= 20:
                little = head[5] == 1
                machine = int.from_bytes(head[18:20], "little" if little else "big")
                if machine in ELF_MACHINES:
                    return ELF_MACHINES[machine]
            data = head + fh.read()
            for a in ARCHES:
                if a.encode() in data:
                    return a
    return None


def inspect_image(image):
    """Validate the archive structure and determine its architecture.

    Returns the detected architecture. Raises ResetError for archives that do
    not look like IBU images.
    """
    if not image.path or not os.path.isfile(image.path):
        raise ResetError("image file not found: {}".format(image.path))
    members = list_members(image.path)
    names = [m.name.lstrip("./") for m in members]
    if "unpacker.sh" not in names:
        raise ResetError("{} does not contain unpacker.sh - not an IBU image".format(image.filename))
    if image.ibu and image.ibu not in SUPPORTED_IBU_VERSIONS:
        LOG.warning("IBU format version v%s has not been tested with this tool", image.ibu)
    arch_from_name = image.arch
    arch_from_content = None
    if not arch_from_name:
        arch_from_content = detect_arch_from_tar(image.path, members)
    arch = arch_from_name or arch_from_content
    LOG.debug("image %s: %d members, arch from name=%s, from content=%s",
              image.filename, len(members), arch_from_name, arch_from_content)
    return arch


def extract_member(image_path, member, dest_dir):
    """Extract a single member (e.g. unpacker.sh) into dest_dir."""
    with tarfile.open(image_path, "r:") as tf:
        try:
            m = tf.getmember(member)
        except KeyError:
            m = tf.getmember("./" + member)
        fh = tf.extractfile(m)
        target = os.path.join(dest_dir, os.path.basename(member))
        with open(target, "wb") as out:
            shutil.copyfileobj(fh, out)
    os.chmod(target, 0o700)
    return target


# --------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------

def sha256_file(path, progress=True):
    h = hashlib.sha256()
    total = os.path.getsize(path)
    done = 0
    next_report = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(4 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            done += len(chunk)
            if progress and total and done >= next_report:
                LOG.debug("sha256: %d%%", done * 100 // total)
                next_report += total // 10 or 1
    return h.hexdigest()


def read_checksum_file(path, filename):
    """Parse a ``sha256sum`` style file and return the hash for ``filename``."""
    with open(path) as fh:
        lines = [l.strip() for l in fh if l.strip()]
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and os.path.basename(parts[-1].lstrip("*")) == filename:
            return parts[0].lower()
    # Single-entry file without a (matching) file name.
    for line in lines:
        tok = line.split()[0]
        if re.match(r"^[0-9a-fA-F]{64}$", tok):
            return tok.lower()
    raise ResetError("no sha256 checksum found in {}".format(path))


def verify_signature(checksum_path, signature_path, key_path=None):
    """Verify the detached GPG signature of the checksum file.

    A temporary keyring containing only the SSR release key is used, so the
    result does not depend on the root user's keyring.
    """
    key_path = key_path or Paths.RELEASE_KEY
    gpg = which("gpg") or which("gpg2")
    if not gpg:
        LOG.warning("gpg not found - skipping signature verification")
        return False
    if not os.path.isfile(key_path):
        LOG.warning("release key %s not found - skipping signature verification", key_path)
        return False
    home = tempfile.mkdtemp(prefix="ssr-fr-gpg-")
    try:
        run([gpg, "--batch", "--homedir", home, "--import", key_path])
        rc, out = run([gpg, "--batch", "--homedir", home, "--verify", signature_path, checksum_path],
                      check=False)
        if rc != 0:
            raise ResetError("GPG signature verification FAILED for {}:\n{}".format(checksum_path, out))
        LOG.info("GPG signature of checksum file is valid")
        return True
    finally:
        shutil.rmtree(home, ignore_errors=True)


def verify_image(image, require_checksum=False):
    """Verify checksum (and signature, if present) of a local image."""
    cks = image.checksum_path
    if not cks or not os.path.isfile(cks):
        msg = "no checksum file ({}) found for {}".format(os.path.basename(cks or "?"), image.filename)
        if require_checksum:
            raise ResetError(msg + " - use --skip-verify to install anyway")
        LOG.warning("%s - integrity is only checked by unpacker.sh", msg)
        return False
    sig = image.signature_path
    if sig and os.path.isfile(sig):
        verify_signature(cks, sig)
    else:
        LOG.warning("no signature file for %s - checksum is not authenticated", image.filename)
    expected = read_checksum_file(cks, image.filename)
    LOG.info("verifying sha256 of %s (%s) ...", image.filename, human_size(os.path.getsize(image.path)))
    actual = sha256_file(image.path)
    if actual != expected:
        raise ResetError("checksum mismatch for {}: expected {}, got {}".format(image.filename, expected, actual))
    LOG.info("sha256 checksum OK")
    return True
