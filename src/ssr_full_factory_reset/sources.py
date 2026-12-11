"""Image sources: ember (SSR upgrade service), Juniper Artifactory, URL and USB.

Ember facts confirmed from an ember journal of an image-based upgrade:

* ember listens on the unix socket ``/var/run/128technology/ember.sock``
* local requests without an ``Authorization`` header are accepted
  ("performing emergency authentication")
* ``POST /api/software/upgrade?id=<uuid>&version=<x.y.z>&...`` starts an upgrade
* ``GET  /api/software/upgrade/status`` reports progress
* downloaded images are stored in ``/var/lib/ssr-upgrade/images``

Confirmed with PCLI ``trace``:

* ``GET /api/software/available?upgradesOnly=false&downgradesOnly=false``
  lists versions (columns Version/Status/Channel/Source in the PCLI)
* ``GET /api/software/version`` returns the installed version
* ``POST /api/software/download?id=<uuid>&version=<x.y.z>&skipVersionCheck=true&sequenced=false``
  starts a download into the image cache
* ``GET /api/software/download/status?version=<x.y.z>`` reports progress
  (the PCLI adds ``stream=true``; this tool polls without it)

Completion of a download is detected by watching the image cache (tar plus
.sha256sum present and size stable), independent of the status format.
"""

import base64
import glob
import json
import os
import re
import socket
import time
import uuid

import http.client as httplib
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

try:
    import requests  # pre-installed on SSR
except ImportError:  # pragma: no cover - fallback to urllib
    requests = None

import configparser

from ssr_full_factory_reset.images import ImageInfo, is_image_filename, scan_dir
from ssr_full_factory_reset.util import (LOG, Paths, ResetError, ensure_dir, free_space,
                                    human_size, run, which)
from ssr_full_factory_reset import system

# --------------------------------------------------------------------------
# Ember
# --------------------------------------------------------------------------

# Confirmed with `trace show system software available` in the PCLI.
EMBER_LIST_ENDPOINT = "/api/software/available"
EMBER_LIST_PARAMS = {"upgradesOnly": "false", "downgradesOnly": "false"}
# Confirmed with `trace show system software ...` (installed version).
EMBER_VERSION_ENDPOINT = "/api/software/version"
EMBER_DOWNLOAD_ENDPOINT = "/api/software/download"
EMBER_DOWNLOAD_STATUS_ENDPOINT = "/api/software/download/status"


class _UnixHTTPConnection(httplib.HTTPConnection):
    def __init__(self, path, timeout=120):
        httplib.HTTPConnection.__init__(self, "localhost", timeout=timeout)
        self._socket_path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


class EmberClient(object):
    """Minimal HTTP client for ember's unix socket API."""

    USER_AGENT = "ssr-full-factory-reset"

    def __init__(self, socket_path=None, timeout=300):
        self.socket_path = socket_path or Paths.EMBER_SOCKET
        self.timeout = timeout

    def available(self):
        return os.path.exists(self.socket_path)

    def request(self, method, path, params=None, body=None):
        """Perform a request. Returns ``(status, parsed_json_or_text)``."""
        if params:
            path = path + ("&" if "?" in path else "?") + urlencode(params)
        conn = _UnixHTTPConnection(self.socket_path, timeout=self.timeout)
        headers = {"User-Agent": self.USER_AGENT, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        try:
            LOG.debug("ember: %s %s", method, path)
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", "replace")
        except (OSError, socket.error, httplib.HTTPException) as exc:
            raise ResetError("ember request {} {} failed: {}".format(method, path, exc))
        finally:
            conn.close()
        try:
            payload = json.loads(raw) if raw.strip() else None
        except ValueError:
            payload = raw
        LOG.debug("ember: -> %s %s", resp.status, (raw[:500] if raw else ""))
        return resp.status, payload

    def list_versions(self, endpoint=None):
        """Return the versions ember knows about as a list of dicts.

        Each dict has the keys ``version``, ``status``, ``channel`` and
        ``source`` (the latter three may be None if the response format
        differs from what is expected).
        """
        ep = endpoint or EMBER_LIST_ENDPOINT
        status, payload = self.request("GET", ep, params=None if endpoint else EMBER_LIST_PARAMS)
        if status >= 400:
            raise ResetError("ember {} returned HTTP {}: {}".format(ep, status, payload))
        entries = extract_version_entries(payload)
        LOG.debug("ember %s reported %d versions", ep, len(entries))
        return entries

    def installed_version(self):
        status, payload = self.request("GET", EMBER_VERSION_ENDPOINT)
        if status >= 400:
            return None
        found = extract_versions(payload)
        return found[0] if found else payload

    def start_download(self, version, endpoint=None):
        """Ask ember to download ``version`` (same parameters as the PCLI)."""
        ep = endpoint or EMBER_DOWNLOAD_ENDPOINT
        params = {"id": str(uuid.uuid4()), "version": version,
                  "skipVersionCheck": "true", "sequenced": "false"}
        status, payload = self.request("POST", ep, params=params)
        if status >= 400:
            raise ResetError("ember refused download of {} (HTTP {}): {}".format(version, status, payload))
        LOG.info("ember accepted download request for %s", version)
        return params["id"]

    def download_status(self, version):
        try:
            status, payload = self.request("GET", EMBER_DOWNLOAD_STATUS_ENDPOINT, params={"version": version})
        except ResetError as exc:
            LOG.debug("download status unavailable: %s", exc)
            return None
        return payload if status == 200 else None


def _ci_get(d, *keys):
    lower = dict((str(k).lower(), v) for k, v in d.items())
    for k in keys:
        v = lower.get(k.lower())
        if isinstance(v, (str, int, float)) and str(v).strip():
            return str(v)
    return None


def extract_version_entries(payload):
    """Turn ember's version list into ``[{version, status, channel, source}]``.

    The exact JSON layout is not documented, so objects carrying a
    ``version``-like field are searched recursively; plain strings are
    accepted as a fallback.
    """
    entries = []
    seen = set()

    def walk(obj):
        if isinstance(obj, dict):
            v = _ci_get(obj, "version", "name", "filename")
            if v and re.match(r"^((SSR|128T)-)?\d+\.\d+\.\d+", v):
                if v not in seen:
                    seen.add(v)
                    entries.append({
                        "version": v,
                        "status": _ci_get(obj, "status", "state", "type"),
                        "channel": _ci_get(obj, "channel"),
                        "source": _ci_get(obj, "source"),
                    })
                return
            for val in obj.values():
                walk(val)
        elif isinstance(obj, list):
            for val in obj:
                walk(val)

    walk(payload)
    if not entries:
        entries = [{"version": v, "status": None, "channel": None, "source": None}
                   for v in extract_versions(payload)]
    return entries


def extract_versions(payload):
    """Collect version identifiers from an arbitrary ember JSON response.

    Accepts image names, file names and plain ``x.y.z[-b]`` strings found in
    values or in fields named like ``version``/``filename``/``name``.
    """
    found = []

    def add(v):
        v = v.strip()
        if v and v not in found:
            found.append(v)

    def walk(obj, key=None):
        if isinstance(obj, dict):
            for k, v in obj.items():
                walk(v, k)
        elif isinstance(obj, list):
            for v in obj:
                walk(v, key)
        elif isinstance(obj, str):
            k = (key or "").lower()
            if is_image_filename(obj) or re.match(r"^(SSR|128T)-\d+\.\d+\.\d+", obj):
                add(obj)
            elif k in ("version", "versions", "name", "filename", "available") and \
                    re.match(r"^\d+\.\d+\.\d+(-\d+)?", obj):
                add(obj)
    walk(payload)
    return found


def wait_for_cached_image(match, arch, timeout, poll=10, client=None):
    """Wait until an image matching ``match`` appears complete in the cache.

    An image is considered complete when the tar and its .sha256sum exist and
    the size did not change between two polls.
    """
    from ssr_full_factory_reset.images import scan_cache, select_image
    deadline = time.time() + timeout
    last_size = None
    last_report = 0
    while time.time() < deadline:
        img = select_image(scan_cache(), match, arch)
        if img and img.size and os.path.isfile(img.checksum_path):
            if last_size == img.size:
                return img
            last_size = img.size
        if client and time.time() - last_report > 60:
            st = client.download_status(match)
            if st is not None:
                text = st if isinstance(st, str) else json.dumps(st)
                LOG.info("ember download status: %s", text.strip().splitlines()[-1][:300] if text.strip() else "")
            last_report = time.time()
        time.sleep(poll)
    raise ResetError("timed out waiting for ember to download {}".format(match))


# --------------------------------------------------------------------------
# Juniper Artifactory (fallback when ember endpoints are unknown/unavailable)
# --------------------------------------------------------------------------

ARTIFACTORY_BASE = "https://software.128technology.com/artifactory"
ARTIFACTORY_IMAGE_REPO = "generic-128t-install-images-release-local"


def repo_credentials():
    """Find Artifactory credentials in the router's dnf repo definitions."""
    files = []
    for d in Paths.REPO_DIRS:
        files.extend(glob.glob(os.path.join(d, "*.repo")))
        files.extend(glob.glob(os.path.join(d, "*", "*.repo")))
    for f in files:
        cp = configparser.RawConfigParser(strict=False)
        try:
            cp.read(f)
        except configparser.Error as exc:
            LOG.debug("cannot parse %s: %s", f, exc)
            continue
        for sec in cp.sections():
            base = cp.get(sec, "baseurl", fallback="") or ""
            user = cp.get(sec, "username", fallback=None)
            pw = cp.get(sec, "password", fallback=None)
            if "software.128technology.com" in base and user and pw:
                LOG.debug("using Artifactory credentials from %s [%s]", f, sec)
                return user, pw
    return None


class Artifactory(object):
    def __init__(self, user=None, token=None, base=ARTIFACTORY_BASE, repo=ARTIFACTORY_IMAGE_REPO):
        creds = (user, token) if user and token else repo_credentials()
        if not creds:
            raise ResetError("no Artifactory credentials found (looked in {}); pass "
                             "--repo-user/--repo-token".format(", ".join(Paths.REPO_DIRS)))
        self.auth = creds
        self.base = base.rstrip("/")
        self.repo = repo

    def list_images(self, arch=None):
        url = "{}/api/storage/{}?list&deep=1&listFolders=0".format(self.base, self.repo)
        data = json.loads(http_get_text(url, auth=self.auth))
        images = []
        for f in data.get("files", []):
            uri = f.get("uri", "")
            name = uri.rsplit("/", 1)[-1]
            if not is_image_filename(name):
                continue
            img = ImageInfo(name, url="{}/{}{}".format(self.base, self.repo, uri), size=f.get("size"),
                            source="artifactory")
            if arch and img.arch and img.arch != arch:
                continue
            images.append(img)
        images.sort(key=lambda i: i.sort_key())
        return images


# --------------------------------------------------------------------------
# HTTP download helpers
# --------------------------------------------------------------------------

def _basic_auth_header(auth):
    token = base64.b64encode("{}:{}".format(*auth).encode()).decode()
    return {"Authorization": "Basic " + token}


def http_get_text(url, auth=None, timeout=60):
    if requests is not None:
        r = requests.get(url, auth=auth, timeout=timeout)
        if r.status_code >= 400:
            raise ResetError("GET {} failed: HTTP {}".format(_redact(url), r.status_code))
        return r.text
    req = Request(url, headers=_basic_auth_header(auth) if auth else {})
    return urlopen(req, timeout=timeout).read().decode()


def _redact(url):
    p = urlparse(url)
    if p.password:
        return url.replace(p.password, "***")
    return url


def download_file(url, dest, auth=None, insecure=False, optional=False):
    """Stream ``url`` to ``dest`` (via ``dest.part``). Supports http(s) and file://.

    Returns True on success; with ``optional=True`` a 404 returns False.
    """
    part = dest + ".part"
    p = urlparse(url)
    if p.scheme in ("", "file"):
        src = p.path if p.scheme == "file" else url
        if not os.path.isfile(src):
            if optional:
                return False
            raise ResetError("file not found: {}".format(src))
        _copy_with_progress(open(src, "rb"), part, os.path.getsize(src))
        os.rename(part, dest)
        return True
    if p.username and not auth:
        auth = (p.username, p.password or "")
    LOG.info("downloading %s", _redact(url))
    if requests is not None:
        r = requests.get(url, stream=True, auth=auth, timeout=60, verify=not insecure)
        if r.status_code == 404 and optional:
            return False
        if r.status_code >= 400:
            raise ResetError("download of {} failed: HTTP {}".format(_redact(url), r.status_code))
        total = int(r.headers.get("Content-Length") or 0)
        r.raw.decode_content = True
        _copy_with_progress(r.raw, part, total)
    else:  # pragma: no cover - requests is available on SSR
        import ssl
        import urllib.error
        ctx = ssl._create_unverified_context() if insecure else None
        req = Request(url, headers=_basic_auth_header(auth) if auth else {})
        try:
            resp = urlopen(req, timeout=60, context=ctx)
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and optional:
                return False
            raise ResetError("download of {} failed: HTTP {}".format(_redact(url), exc.code))
        _copy_with_progress(resp, part, int(resp.headers.get("Content-Length") or 0))
    os.rename(part, dest)
    return True


def _copy_with_progress(src, dest, total):
    done = 0
    step = max(total // 20, 64 * 1024 * 1024) if total else 256 * 1024 * 1024
    next_report = step
    start = time.time()
    try:
        with open(dest, "wb") as out:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if done >= next_report:
                    rate = done / max(time.time() - start, 0.001)
                    if total:
                        LOG.info("  %3d%%  %s of %s  (%s/s)", done * 100 // total, human_size(done),
                                 human_size(total), human_size(rate))
                    else:
                        LOG.info("  %s  (%s/s)", human_size(done), human_size(rate))
                    next_report += step
    finally:
        try:
            src.close()
        except Exception:
            pass
    if total and done != total:
        raise ResetError("incomplete download: got {} of {} bytes".format(done, total))


def download_image(url, dest_dir, auth=None, insecure=False, filename=None, expected_size=None):
    """Download an image plus optional .sha256sum/.asc companions into dest_dir."""
    ensure_dir(dest_dir, 0o755)
    name = filename or os.path.basename(urlparse(url).path) or "image.ibu-v1.tar"
    if not name.endswith(".tar"):
        name += ".tar"
    dest = os.path.join(dest_dir, name)
    if os.path.isfile(dest) and expected_size and os.path.getsize(dest) == expected_size:
        LOG.info("%s already present in %s", name, dest_dir)
    else:
        need = (expected_size or 0) + 512 * 1024 * 1024
        if expected_size and free_space(dest_dir) < need:
            raise ResetError("not enough free space in {} (need {}, have {})".format(
                dest_dir, human_size(need), human_size(free_space(dest_dir))))
        download_file(url, dest, auth=auth, insecure=insecure)
    for suffix in (".sha256sum", ".sha256sum.asc"):
        if not os.path.isfile(dest + suffix):
            ok = download_file(url + suffix, dest + suffix, auth=auth, insecure=insecure, optional=True)
            if not ok:
                LOG.debug("no %s next to %s", suffix, _redact(url))
    return ImageInfo.from_path(dest, source="url")


# --------------------------------------------------------------------------
# USB sticks
# --------------------------------------------------------------------------

def usb_candidates():
    """Block devices that look like removable USB media with a filesystem."""
    lsblk = which("lsblk")
    if not lsblk:
        raise ResetError("lsblk not found")
    _, out = run([lsblk, "-J", "-p", "-o", "NAME,TYPE,RM,TRAN,FSTYPE,SIZE,LABEL,MOUNTPOINT"])
    data = json.loads(out)
    result = []

    def walk(devs, usb_parent=False):
        for d in devs:
            is_usb = usb_parent or d.get("tran") == "usb" or str(d.get("rm")) in ("1", "True", "true")
            if is_usb and d.get("fstype") and d.get("type") in ("part", "disk"):
                result.append(d)
            walk(d.get("children", []), is_usb)
    walk(data.get("blockdevices", []))
    return result


class LocalImages(object):
    """Collects IBU images from local places; mounts what is needed read-only.

    Places, in priority order (first match wins for an explicit version):

    1. directories given by the operator (``--search-dir``, ``--image DIR``)
    2. the factory image LV ``/dev/vg00/factory-ibu`` (if it exists)
    3. ember's image cache ``/var/lib/ssr-upgrade/images``
    4. USB media (only when requested)

    Use as a context manager: mounts (and LV activations) done by this class
    are undone on exit, so image paths are only valid inside the block.
    """

    def __init__(self, dirs=(), factory_lv=True, cache=True, usb=None):
        self.dirs = [d for d in (dirs or ()) if d]
        self.factory_lv = factory_lv
        self.cache = cache
        self.usb = usb  # None/False: no USB; True: auto-detect; str: device or directory
        self.mounts = []        # (mountpoint, mounted_by_us)
        self.activated = []     # LVs activated by us
        self.notes = []         # human readable remarks for `list`

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        for mnt, own in reversed(self.mounts):
            if own:
                system.umount(mnt)
        self.mounts = []
        lvm = which("lvm")
        for lv in self.activated:
            run([lvm, "lvchange", "-an", lv], check=False)
        self.activated = []

    @staticmethod
    def _label(images, mnt, device):
        """Show '<device>:/relative/path' instead of the temporary mount path."""
        for i in images:
            i.display = "{}:/{}".format(device, os.path.relpath(i.path, mnt))
        return images

    def _mount(self, device, prefix):
        existing = system.mount_targets(device)
        if existing:
            self.mounts.append((existing[0], False))
            return existing[0]
        try:
            mnt = system.mount(device, readonly=True, prefix=prefix)
        except ResetError as exc:
            LOG.warning("cannot mount %s: %s", device, exc)
            self.notes.append("cannot mount {}".format(device))
            return None
        self.mounts.append((mnt, True))
        return mnt

    # -- individual places -------------------------------------------------

    def dir_images(self):
        result = []
        for d in self.dirs:
            if os.path.isfile(d):
                result.append(ImageInfo.from_path(os.path.abspath(d), source="file"))
            elif os.path.isdir(d):
                result.extend(scan_dir(os.path.abspath(d), source="dir:" + d, recursive=True))
            else:
                self.notes.append("{} does not exist".format(d))
        return result

    def factory_images(self):
        lv = Paths.FACTORY_LV
        vg = Paths.VOLUME_GROUP
        try:
            present = lv in system.list_lvs()
        except (ResetError, ValueError) as exc:
            LOG.debug("cannot list LVs: %s", exc)
            return []
        if not present:
            LOG.debug("no factory image LV %s/%s", vg, lv)
            return []
        dev = Paths.FACTORY_DEV
        if not os.path.exists(dev):
            LOG.info("activating %s/%s", vg, lv)
            rc, out = run([which("lvm") or "lvm", "lvchange", "-ay", "{}/{}".format(vg, lv)], check=False)
            if rc != 0 or not os.path.exists(dev):
                self.notes.append("cannot activate {}: {}".format(dev, out.strip()))
                return []
            self.activated.append("{}/{}".format(vg, lv))
        mnt = self._mount(dev, "factory-")
        if not mnt:
            return []
        found = self._label(scan_dir(mnt, source=lv, recursive=True), mnt, dev)
        if not found:
            self.notes.append("no image found on {}".format(dev))
        return found

    def cache_images(self):
        return scan_dir(Paths.IMAGE_CACHE, source="cache")

    def usb_images(self):
        if self.usb is not True and os.path.isdir(str(self.usb)):
            return scan_dir(self.usb, source="usb", recursive=True)
        devices = [self.usb] if self.usb is not True else [d["name"] for d in usb_candidates()]
        if not devices:
            self.notes.append("no USB storage device with a filesystem found")
        images = []
        for dev in devices:
            mnt = self._mount(dev, "usb-")
            if mnt:
                images.extend(self._label(scan_dir(mnt, source="usb:" + os.path.basename(dev), recursive=True),
                                          mnt, dev))
        return images

    # -- combined ----------------------------------------------------------

    def collect(self):
        """All images, in priority order of their place."""
        images = []
        images.extend(self.dir_images())
        if self.factory_lv:
            images.extend(self.factory_images())
        if self.cache:
            images.extend(self.cache_images())
        if self.usb:
            images.extend(self.usb_images())
        return images


def pick(images, wanted, arch):
    """Select an image: with ``wanted``, the first match in priority order;
    without, the newest version for ``arch`` (ties: higher priority)."""
    cands = [i for i in images if i.arch in (None, arch)]
    if wanted:
        for i in cands:
            if i.matches(wanted):
                return i
        return None
    best = None
    for i in cands:
        if best is None or i.sort_key()[:2] > best.sort_key()[:2]:
            best = i
    return best
