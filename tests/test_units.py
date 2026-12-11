"""Unit tests (run: python3 -m unittest discover -s tests)."""

import glob
import hashlib
import io
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ssr_full_factory_reset import bootfs, cli, images, onboarding, sources, wipe  # noqa: E402
from ssr_full_factory_reset.util import ResetError  # noqa: E402


def make_image(directory, name, arch_in_member=None, with_checksum=True, elf_machine=None):
    """Create a fake IBU tar with unpacker.sh and some payload."""
    path = os.path.join(directory, name)
    with tarfile.open(path, "w") as tf:
        def add(member, data):
            ti = tarfile.TarInfo(member)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        add("unpacker.sh", b"#!/bin/bash\necho unpacker\n")
        add("rpmdb_as-built.tar.lrz", b"\0" * 1024)
        add("image.slice1", os.urandom(2048))
        if arch_in_member:
            add("manifest.json", json.dumps({"arch": arch_in_member}).encode())
        if elf_machine is not None:
            hdr = bytearray(b"\x7fELF\x02\x01" + b"\0" * 58)
            hdr[18:20] = elf_machine.to_bytes(2, "little")
            add("bin/tool", bytes(hdr))
    if with_checksum:
        h = hashlib.sha256(open(path, "rb").read()).hexdigest()
        with open(path + ".sha256sum", "w") as fh:
            fh.write("{}  {}\n".format(h, name))
    return path


class ImageNameTests(unittest.TestCase):
    def test_parse(self):
        i = images.ImageInfo("SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar")
        self.assertTrue(i.parsed)
        self.assertEqual(i.version, "7.2.5")
        self.assertEqual(i.full_version, "7.2.5-9")
        self.assertEqual(i.arch, "x86_64")
        self.assertEqual(i.dist, "el9")
        self.assertEqual(i.name, "SSR-7.2.5-9.r2.el9.x86_64.ibu-v1")

    def test_parse_aarch64_el7(self):
        i = images.ImageInfo("SSR-6.3.4-7.r1.el7.aarch64.ibu-v1.tar")
        self.assertEqual(i.arch, "aarch64")
        self.assertEqual(i.dist, "el7")

    def test_matches(self):
        i = images.ImageInfo("SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar")
        for w in ("7.2.5", "7.2.5-9", "SSR-7.2.5-9", "SSR-7.2.5-9.r2.el9.x86_64.ibu-v1",
                  "SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar"):
            self.assertTrue(i.matches(w), w)
        for w in ("7.2.4", "7.2.5-1", "7.2", ""):
            self.assertFalse(i.matches(w), w)

    def test_select_newest_and_arch(self):
        imgs = [images.ImageInfo(n) for n in (
            "SSR-7.2.4-4.r2.el9.x86_64.ibu-v1.tar",
            "SSR-7.2.10-1.r2.el9.x86_64.ibu-v1.tar",
            "SSR-7.2.5-9.r2.el9.aarch64.ibu-v1.tar",
            "SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar")]
        self.assertEqual(images.select_image(imgs, None, "x86_64").version, "7.2.10")
        self.assertEqual(images.select_image(imgs, "7.2.5", "aarch64").arch, "aarch64")
        self.assertIsNone(images.select_image(imgs, "7.2.4", "aarch64"))

    def test_normalize_arch(self):
        self.assertEqual(images.normalize_arch("arm64"), "aarch64")
        self.assertEqual(images.normalize_arch("AMD64"), "x86_64")
        with self.assertRaises(ResetError):
            images.normalize_arch("ppc64le")


class ImageFileTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_inspect_and_verify(self):
        p = make_image(self.d, "SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar")
        img = images.ImageInfo.from_path(p)
        self.assertEqual(images.inspect_image(img), "x86_64")
        self.assertTrue(images.verify_image(img))

    def test_checksum_mismatch(self):
        p = make_image(self.d, "SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar")
        with open(p, "ab") as fh:
            fh.write(b"x")
        with self.assertRaises(ResetError):
            images.verify_image(images.ImageInfo.from_path(p))

    def test_missing_checksum(self):
        p = make_image(self.d, "SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar", with_checksum=False)
        img = images.ImageInfo.from_path(p)
        self.assertFalse(images.verify_image(img))
        with self.assertRaises(ResetError):
            images.verify_image(img, require_checksum=True)

    def test_arch_from_content(self):
        p = make_image(self.d, "renamed.tar", arch_in_member="aarch64")
        self.assertEqual(images.inspect_image(images.ImageInfo.from_path(p)), "aarch64")
        p = make_image(self.d, "renamed2.tar", elf_machine=0xB7)
        self.assertEqual(images.detect_arch_from_tar(p), "aarch64")
        p = make_image(self.d, "renamed3.tar")
        self.assertIsNone(images.inspect_image(images.ImageInfo.from_path(p)))

    def test_not_an_image(self):
        p = os.path.join(self.d, "x.tar")
        with tarfile.open(p, "w") as tf:
            ti = tarfile.TarInfo("hello")
            tf.addfile(ti, io.BytesIO(b""))
        with self.assertRaises(ResetError):
            images.inspect_image(images.ImageInfo.from_path(p))

    def test_scan_dir_recursive(self):
        sub = os.path.join(self.d, "a", "b")
        os.makedirs(sub)
        make_image(sub, "SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar")
        self.assertEqual(len(images.scan_dir(self.d, recursive=True)), 1)
        self.assertEqual(len(images.scan_dir(self.d)), 0)

    def test_extract_unpacker(self):
        p = make_image(self.d, "SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar")
        out = images.extract_member(p, "unpacker.sh", self.d)
        self.assertTrue(os.access(out, os.X_OK))

    def test_file_url_download(self):
        src = os.path.join(self.d, "src")
        os.makedirs(src)
        p = make_image(src, "SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar")
        img = sources.download_image("file://" + p, os.path.join(self.d, "dl"))
        self.assertTrue(os.path.isfile(img.path))
        self.assertTrue(os.path.isfile(img.checksum_path))
        self.assertFalse(os.path.exists(img.signature_path))
        self.assertTrue(images.verify_image(img))


class VersionExtractionTests(unittest.TestCase):
    def test_entries_from_objects(self):
        payload = {"versions": [
            {"version": "SSR-7.2.5-9", "status": "Installed", "channel": "downloads", "source": "downloads"},
            {"Version": "SSR-7.2.4-4", "Status": "Downgrade", "Channel": "release",
             "Source": "direct-artifactory"}]}
        e = sources.extract_version_entries(payload)
        self.assertEqual([x["version"] for x in e], ["SSR-7.2.5-9", "SSR-7.2.4-4"])
        self.assertEqual(e[1]["source"], "direct-artifactory")

    def test_entries_from_strings(self):
        e = sources.extract_version_entries(["SSR-7.2.5-9", "SSR-7.2.4-4.r2.el9.x86_64.ibu-v1.tar"])
        self.assertEqual(len(e), 2)


class _Handler(BaseHTTPRequestHandler):
    def address_string(self):
        return "unix"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/api/software/available"):
            body = json.dumps([{"version": "SSR-7.2.5-9", "status": "Installed"}]).encode()
            self.send_response(200)
        else:
            body = b"not found"
            self.send_response(404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.server.posts.append(self.path)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class EmberClientTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.sock = os.path.join(self.d, "ember.sock")
        self.srv = _UnixServer(self.sock, _Handler)
        self.srv.posts = []
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.d)

    def test_list_and_download(self):
        c = sources.EmberClient(self.sock)
        self.assertEqual(c.list_versions()[0]["version"], "SSR-7.2.5-9")
        c.start_download("7.2.4")
        self.assertTrue(self.srv.posts[0].startswith("/api/software/download?"))
        self.assertIn("version=7.2.4", self.srv.posts[0])
        self.assertIn("skipVersionCheck=true", self.srv.posts[0])


class DeferredWipeTests(unittest.TestCase):
    def test_files_and_script_syntax(self):
        d = tempfile.mkdtemp()
        try:
            wipe.install_deferred(d, "/dev/mapper/vg00-root", "zero")
            link = os.path.join(d, "etc/systemd/system/multi-user.target.wants", wipe.DEFERRED_SERVICE)
            self.assertEqual(os.readlink(link), "/etc/systemd/system/" + wipe.DEFERRED_SERVICE)
            script = os.path.join(d, wipe.DEFERRED_SCRIPT.lstrip("/"))
            subprocess.check_call(["bash", "-n", script])
            conf = open(os.path.join(d, wipe.DEFERRED_CONF.lstrip("/"))).read()
            self.assertIn("TARGET_DEVICE=/dev/mapper/vg00-root", conf)
        finally:
            shutil.rmtree(d)


# State of /boot after unpacker (normal/upgrade mode) wrote image b while a
# was running. GRUB files taken from a real SSR 7.2.4 test (see project notes).
BOOT_AFTER_UNPACKER = {
    "grub2/128t_common_grub.vars": ('active_boot_entry="b"\ncommon_kernel_args="nomodeset rhgb quiet '
                                    'LANG=en_US.UTF-8 console=ttyS0,115200 hugepagesz=1G isolcpus=1"\n'),
    "grub2/a.vars": "source /grub2/a.vars.app\na_version=7.2.4\na_kernel=vmlinuz-old\n",
    "grub2/b.vars": ('source /grub2/b.vars.app\nb_version=7.2.4-4.r2\n'
                     'b_kernel=vmlinuz-5.15.0-323.211.3.5.el9uek.128tech.42.x86_64\n'
                     'b_initramfs=initramfs-5.15.0-323.211.3.5.el9uek.128tech.42.x86_64.img\n'
                     'b_kernel_args="mitigations=off ro $b_app_kernel_args"\n'),
    "grub2/b.vars.app": 'b_app_kernel_args="crashkernel=192M"\n',
    "grub2/rescue.vars": "rescue_version=7.2.4\n",
    "grub2/rescue.vars.app": 'rescue_app_kernel_args="crashkernel=192M"\n',
    "grub2/grubenv": "# GRUB Environment Block\n",
    "grub2/128t_grub.cfg": "# menu\n",
    "128t_boot_state": "next_boot=a\nhealth_check_enabled=1\nhealth_check_retries=3\nhealth_check_status=IN_PROGRESS\n",
    "skip_ssr_bootstrap": "",
    "image_a/vmlinuz-old": "k",
    "image_b/vmlinuz-new": "k",
    "image_rescue_keep/x": "k",
    "log/unpacker.log": "current run\n",
    "log/unpacker.log.1": "older run\n",
}


class BootfsTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.boot = os.path.join(self.d, "boot")
        for name, content in BOOT_AFTER_UNPACKER.items():
            path = os.path.join(self.boot, name)
            if not os.path.isdir(os.path.dirname(path)):
                os.makedirs(os.path.dirname(path))
            with open(path, "w") as fh:
                fh.write(content)
        self._dirs = bootfs.Paths.GRUB_DIRS
        bootfs.Paths.GRUB_DIRS = [os.path.join(self.boot, "grub2")]

    def tearDown(self):
        bootfs.Paths.GRUB_DIRS = self._dirs
        shutil.rmtree(self.d)

    def read(self, name):
        return open(os.path.join(self.boot, name)).read()

    def exists(self, name):
        return os.path.exists(os.path.join(self.boot, name))

    def test_like_fresh_install(self):
        self.assertTrue(bootfs.finalize("b", "a", "7.2.4", backup_dir=os.path.join(self.d, "bak")))
        self.assertEqual(sorted(os.listdir(os.path.join(self.boot, "grub2"))),
                         ["128t_common_grub.vars", "128t_grub.cfg", "b.vars", "rescue.vars"])
        common = self.read("grub2/128t_common_grub.vars")
        self.assertTrue(common.startswith("active_boot_entry=b\n"))
        self.assertIn('common_kernel_args="nomodeset rhgb quiet LANG=en_US.UTF-8 console=ttyS0,115200"', common)
        bv = self.read("grub2/b.vars")
        self.assertIn("b_version=7.2.4\n", bv)
        self.assertNotIn("source", bv)
        self.assertIn("b_kernel=vmlinuz-5.15.0", bv)
        self.assertTrue(self.read("128t_boot_state").startswith("next_boot=b\n"))
        self.assertIn("health_check_status=IN_PROGRESS", self.read("128t_boot_state"))
        for gone in ("skip_ssr_bootstrap", "image_a", "log/unpacker.log.1"):
            self.assertFalse(self.exists(gone), gone)
        for kept in ("image_b/vmlinuz-new", "image_rescue_keep/x", "log/unpacker.log"):
            self.assertTrue(self.exists(kept), kept)
        bak = glob.glob(os.path.join(self.d, "bak", "boot-backup-*"))[0]
        self.assertTrue(os.path.isfile(os.path.join(bak, "grub2", "a.vars")))
        self.assertTrue(os.path.isfile(os.path.join(bak, "skip_ssr_bootstrap")))

    def test_keep_options(self):
        bootfs.finalize("b", "a", "7.2.4", keep_old_entry=True, keep_app_args=True, keep_kernel_args=True)
        for kept in ("grub2/a.vars", "grub2/b.vars.app", "grub2/rescue.vars.app", "image_a/vmlinuz-old"):
            self.assertTrue(self.exists(kept), kept)
        self.assertIn("source /grub2/b.vars.app", self.read("grub2/b.vars"))
        self.assertIn("isolcpus=1", self.read("grub2/128t_common_grub.vars"))
        # these are always reset
        self.assertFalse(self.exists("skip_ssr_bootstrap"))
        self.assertTrue(self.read("128t_boot_state").startswith("next_boot=b\n"))

    def test_aarch64_keeps_common_args(self):
        bootfs.finalize("b", "a", "7.2.4", arch="aarch64")
        self.assertIn("isolcpus=1", self.read("grub2/128t_common_grub.vars"))

    def test_dry_run_changes_nothing(self):
        bootfs.finalize("b", "a", "7.2.4", dry_run=True)
        for name, content in BOOT_AFTER_UNPACKER.items():
            self.assertEqual(self.read(name), content)

    def test_missing_target_vars(self):
        os.unlink(os.path.join(self.boot, "grub2/b.vars"))
        with self.assertRaises(ResetError):
            bootfs.finalize("b", "a", "7.2.4")

    def test_fresh_common_kernel_args(self):
        self.assertEqual(bootfs.fresh_common_kernel_args(
            "nomodeset quiet console=tty0 cloud-init=disabled fips=1 isolcpus=2"),
            "nomodeset rhgb quiet LANG=en_US.UTF-8 console=tty0 cloud-init=disabled fips=1")


class LocalImagesTests(unittest.TestCase):
    def test_dirs_priority_and_pick(self):
        d = tempfile.mkdtemp()
        try:
            for sub in ("x", "y"):
                os.makedirs(os.path.join(d, sub))
            make_image(os.path.join(d, "x"), "SSR-7.2.4-4.r2.el9.x86_64.ibu-v1.tar")
            make_image(os.path.join(d, "y"), "SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar")
            make_image(os.path.join(d, "y"), "SSR-7.2.4-4.r2.el9.x86_64.ibu-v1.tar")
            with sources.LocalImages(dirs=[os.path.join(d, "x"), os.path.join(d, "y")],
                                     factory_lv=False, cache=False) as li:
                found = li.collect()
            self.assertEqual(len(found), 3)
            self.assertIn("/x/", sources.pick(found, "7.2.4", "x86_64").path)
            self.assertEqual(sources.pick(found, None, "x86_64").version, "7.2.5")
            self.assertIsNone(sources.pick(found, "7.2.4", "aarch64"))
        finally:
            shutil.rmtree(d)


class OnboardingTests(unittest.TestCase):
    def cfg(self, *argv):
        opts = cli.build_parser().parse_args(["reset", "--version", "7.2.5"] + list(argv))
        return onboarding.build_config(opts)

    def test_none(self):
        self.assertIsNone(self.cfg())

    def test_conductor_static(self):
        c = self.cfg("--conductor", "198.51.100.1", "-c", "198.51.100.2", "--interface", "ge-0-0",
                     "--ip", "192.0.2.10/24", "--gateway", "192.0.2.1", "--dns", "192.0.2.53",
                     "--router-name", "r1")
        self.assertEqual(c, {"mode": "conductor-managed", "conductor-hosts": ["198.51.100.1", "198.51.100.2"],
                             "interface-name": "ge-0-0", "node-ip": "192.0.2.10/24",
                             "node-gateway": "192.0.2.1", "dns-servers": ["192.0.2.53"], "name": "r1"})

    def test_mist(self):
        self.assertEqual(self.cfg("--registration-code", "ABC"),
                         {"mode": "mist-managed", "registration-code": "ABC"})
        self.assertEqual(self.cfg("--mist"), {"mode": "mist-managed"})

    def test_file_override(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump({"mode": "conductor-managed", "conductor-hosts": ["10.0.0.1"], "name": "x"}, fh)
        self.addCleanup(os.unlink, fh.name)
        c = self.cfg("--onboarding", fh.name, "--router-name", "y")
        self.assertEqual(c["conductor-hosts"], ["10.0.0.1"])
        self.assertEqual(c["name"], "y")

    def test_errors(self):
        for argv in (["--interface", "ge-0-0"],                       # no mode
                     ["--mist", "--ip", "192.0.2.10/24"],              # ip without interface
                     ["--mist", "--interface", "e", "--gateway", "192.0.2.1"],
                     ["--mist", "--interface", "e", "--ip", "192.0.2.10"],      # no prefix
                     ["--mist", "--interface", "e", "--ip", "192.0.2.10/24", "--gateway", "10.0.0.1"],
                     ["--mist", "--interface", "e", "--ip", "192.0.2.10/24", "--dns", "foo"],
                     ["-c", "1.1.1.1", "-c", "2.2.2.2", "-c", "3.3.3.3"],
                     ["-c", "1.1.1.1", "--registration-code", "X"]):
            with self.assertRaises(ResetError, msg=argv):
                self.cfg(*argv)

    def test_install(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        onboarding.install(root, {"mode": "mist-managed"})
        path = os.path.join(root, onboarding.CONFIG_PATH.lstrip("/"))
        with open(path) as fh:
            self.assertEqual(json.load(fh), {"mode": "mist-managed"})


if __name__ == "__main__":
    unittest.main()
