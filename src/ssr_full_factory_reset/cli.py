"""Command line interface."""

import argparse
import json
import os
import sys

from ssr_full_factory_reset import __version__, images, onboarding, reset, sources, system, wipe
from ssr_full_factory_reset.util import LOG, Paths, ResetError, human_size, print_table, setup_logging

DEFAULT_LOG = "/var/log/ssr-full-factory-reset.log"

EPILOG = """\
examples:
  %(prog)s list                                 show state, cached and available images
  %(prog)s list --usb                           also look for images on USB sticks
  %(prog)s download 7.2.5                       download an image via ember into the cache
  %(prog)s reset --version 7.2.5                reset using a cached (or ember-downloaded) image
  %(prog)s reset --url https://host/SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar
  %(prog)s reset --usb                          use the newest matching image on a USB stick
  %(prog)s reset --factory                      use the image on the factory LV /dev/vg00/factory-ibu
  %(prog)s reset --image /mnt                   use the newest matching image below /mnt
  %(prog)s reset --version 7.2.5 --wipe deferred
  %(prog)s reset --factory --conductor 198.51.100.1 --interface ge-0-0 --ip 192.0.2.10/24 \\
           --gateway 192.0.2.1 --dns-server 192.0.2.53
  %(prog)s reset --factory --registration-code <MIST-CODE>
  %(prog)s reset --version 7.2.5 --dry-run      show what would happen
"""


def build_parser():
    p = argparse.ArgumentParser(
        prog="ssr-full-factory-reset",
        description="Reset a Juniper SSR (image-based install) to factory state by writing a clean "
                    "IBU image to the inactive image volume - without transferring configuration, "
                    "data or packages - and booting it.",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=EPILOG)
    p.add_argument("--version", action="version", version="%(prog)s " + __version__)
    p.add_argument("-v", "--verbose", action="store_true", help="debug output")
    p.add_argument("--log-file", default=DEFAULT_LOG, help="log file (default: %(default)s)")
    sub = p.add_subparsers(dest="command", metavar="COMMAND")

    # list ---------------------------------------------------------------
    pl = sub.add_parser("list", help="show system state, cached and available images")
    pl.add_argument("--offline", action="store_true", help="do not query ember/Artifactory")
    pl.add_argument("--artifactory", action="store_true",
                    help="also list images from the Juniper Artifactory (uses the router's repo credentials)")
    pl.add_argument("--usb", nargs="?", const=True, metavar="DEVICE",
                    help="also list images on USB media (optionally a device or directory)")
    pl.add_argument("--search-dir", "--image", dest="search_dir", action="append", metavar="DIR|FILE",
                    help="also search this directory (recursively, 2 levels) or show this image "
                         "file; repeatable, e.g. /mnt. --image is an alias, as in 'reset'")
    pl.add_argument("--no-factory-lv", action="store_true",
                    help="do not look into the factory image LV (/dev/%s/%s)" % (Paths.VOLUME_GROUP, Paths.FACTORY_LV))
    pl.add_argument("--all-arches", action="store_true", help="do not filter by router architecture")
    pl.add_argument("--json", action="store_true", help="machine readable output")
    _repo_args(pl)

    # download -----------------------------------------------------------
    pd = sub.add_parser("download", help="download an image into the cache (%s)" % Paths.IMAGE_CACHE)
    pd.add_argument("image_version", metavar="VERSION", help="e.g. 7.2.5 or 7.2.5-9")
    _download_args(pd)
    _repo_args(pd)

    # reset --------------------------------------------------------------
    pr = sub.add_parser("reset", help="write a clean image and boot it (destroys config and data)",
                        formatter_class=argparse.RawDescriptionHelpFormatter)
    src = pr.add_argument_group("image source (choose one)")
    ex = src.add_mutually_exclusive_group()
    ex.add_argument("--image", metavar="PATH",
                    help="local IBU .tar file, or a directory to search (e.g. /mnt)")
    ex.add_argument("--factory", action="store_true",
                    help="use the image stored on the factory image LV /dev/%s/%s"
                         % (Paths.VOLUME_GROUP, Paths.FACTORY_LV))
    ex.add_argument("--url", help="download the IBU .tar from this URL (http, https, file)")
    ex.add_argument("--usb", nargs="?", const=True, metavar="DEVICE",
                    help="search USB media (auto-detected, or the given device/directory)")
    src.add_argument("-V", "--version", "--image-version", dest="version", metavar="VERSION",
                     help="version from the cache; downloaded via ember if missing. Also selects "
                          "among multiple images found on USB")
    src.add_argument("--search-dir", action="append", metavar="DIR",
                     help="additional directory searched for --version (repeatable)")
    src.add_argument("--no-factory-lv", action="store_true",
                     help="do not search the factory image LV for --version")
    src.add_argument("--no-download", action="store_true", help="never download, use local images only")
    src.add_argument("--url-user", help="user for --url (basic auth)")
    src.add_argument("--url-password", help="password for --url (basic auth)")
    src.add_argument("--insecure", action="store_true", help="do not verify TLS certificates for --url")
    src.add_argument("--filename", help="store the --url download under this file name")
    src.add_argument("--download-dir", help="where --url downloads go (default: image cache)")
    src.add_argument("--remove-download", action="store_true",
                     help="delete the --url download after installing")
    _download_args(pr)
    _repo_args(pr)

    ins = pr.add_argument_group("installation")
    ins.add_argument("--unpacker", default=Paths.UNPACKER, metavar="PATH|image",
                     help="unpacker.sh to use (default: %(default)s); 'image' uses the one shipped "
                          "inside the image, like ember does")
    ins.add_argument("--unpacker-arg", action="append", metavar="ARG",
                     help="extra argument for unpacker.sh (repeatable), e.g. --unpacker-arg=--nopasswd")
    ins.add_argument("--skip-verify", action="store_true", help="skip sha256/GPG verification")
    ins.add_argument("--require-checksum", action="store_true",
                     help="fail if no .sha256sum file accompanies the image")
    ins.add_argument("--assume-arch", choices=images.ARCHES,
                     help="architecture of an image whose name/content does not reveal it")
    ins.add_argument("--keep-128t-running", action="store_true",
                     help="do not stop 128T before unpacking (needs enough free memory)")

    gb = pr.add_argument_group("boot partition (made to look like a fresh ISO install)")
    gb.add_argument("--keep-old-boot-entry", action="store_true",
                    help="keep the GRUB entry of the previous image (default: removed, like a fresh install)")
    gb.add_argument("--keep-app-kernel-args", action="store_true",
                    help="keep the *.vars.app kernel arguments unpacker copied from the running system "
                         "(e.g. crashkernel); default: removed, like a fresh install")
    gb.add_argument("--keep-common-kernel-args", action="store_true",
                    help="keep common_kernel_args as they are (default: rebuilt from the defaults "
                         "plus console=/cloud-init=/fips=, like a fresh install; x86_64 only)")

    onboarding.add_arguments(pr)

    wp = pr.add_argument_group("wiping the previous image")
    wp.add_argument("--wipe", choices=("none", "deferred", "immediate"), default="none",
                    help="none (default); deferred = wipe the old volume on first boot of the new "
                         "image (recommended); immediate = wipe the old root during the reboot, "
                         "after systemd has unmounted it (no fallback)")
    wp.add_argument("--wipe-method", choices=wipe.WIPE_METHODS, default="zero",
                    help="zero (default), random, or discard (fast, SSD; metadata zeroed)")

    rb = pr.add_argument_group("reboot")
    rb.add_argument("--no-reboot", action="store_true", help="do not reboot at the end")
    rb.add_argument("--reboot-delay", type=int, default=1, metavar="MIN",
                    help="minutes until reboot (default: %(default)s, 0 = now)")
    pr.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    pr.add_argument("-n", "--dry-run", action="store_true", help="show what would be done")

    # cancel-wipe --------------------------------------------------------
    sub.add_parser("cancel-wipe", help="cancel a pending shutdown-time wipe (--wipe immediate)")

    # ember-api ----------------------------------------------------------
    pe = sub.add_parser("ember-api", help="send a raw request to ember (diagnostics)")
    pe.add_argument("method", choices=("GET", "POST", "DELETE", "PUT"))
    pe.add_argument("path", help="e.g. /api/software/available")
    pe.add_argument("params", nargs="*", metavar="KEY=VALUE", help="query parameters")
    return p


def _download_args(p):
    g = p.add_argument_group("download")
    g.add_argument("--via", choices=("ember", "artifactory"), default="ember",
                   help="download through ember (default) or directly from Artifactory")
    g.add_argument("--ember-download-endpoint", metavar="PATH",
                   help="override ember's download endpoint (default: /api/software/download)")
    g.add_argument("--download-timeout", type=int, default=3 * 3600, metavar="SEC",
                   help="maximum time to wait for a download (default: %(default)s)")


def _repo_args(p):
    g = p.add_argument_group("Artifactory")
    g.add_argument("--repo-user", help="Artifactory user (default: from the router's repo files)")
    g.add_argument("--repo-token", help="Artifactory token (default: from the router's repo files)")


# --------------------------------------------------------------------------

def cmd_list(args):
    out = sys.stdout
    data = {"system": None, "local": [], "cached": [], "ember": [], "artifactory": []}
    arch = None
    try:
        arch = system.detect_arch()
        unp = system.Unpacker(Paths.UNPACKER)
        state = system.SystemState(unp)
        data["system"] = dict(state.describe())
        data["system"]["installed version"] = system.ssr_version()
    except ResetError as exc:
        data["system"] = {"error": str(exc)}
    flt = None if args.all_arches else arch

    def keep(i):
        return not flt or not i.arch or i.arch == flt

    local = sources.LocalImages(dirs=args.search_dir, factory_lv=not args.no_factory_lv, usb=args.usb)
    try:
        data["local"] = [i for i in local.collect() if keep(i)]
        data["notes"] = local.notes
    except ResetError as exc:
        data["local"] = []
        data["notes"] = [str(exc)]
    finally:
        local.close()

    if not args.offline:
        client = sources.EmberClient()
        if client.available():
            try:
                data["ember"] = client.list_versions()
            except ResetError as exc:
                data["ember_error"] = str(exc)
        else:
            data["ember_error"] = "ember socket {} not found".format(client.socket_path)
        if args.artifactory:
            try:
                data["artifactory"] = sources.Artifactory(args.repo_user, args.repo_token).list_images(flt)
            except (ResetError, ValueError, OSError) as exc:
                data["artifactory_error"] = str(exc)

    data["cached"] = [i for i in data["local"] if i.source == "cache"]
    local_versions = set(i.full_version for i in data["local"] if i.full_version)

    if args.json:
        def img(i):
            return {"file": i.filename, "path": i.display, "url": i.url, "version": i.full_version,
                    "arch": i.arch, "size": i.size, "source": i.source}
        js = dict(data)
        js.pop("cached")
        for k in ("local", "artifactory"):
            js[k] = [img(i) for i in data[k]]
        json.dump(js, out, indent=2)
        out.write("\n")
        return 0

    out.write("System:\n")
    for k, v in (data["system"] or {}).items():
        out.write("  {:<18} {}\n".format(k + ":", v))

    out.write("\nLocal images (search dirs, /dev/{}/{}, cache {}{}):\n".format(
        Paths.VOLUME_GROUP, Paths.FACTORY_LV, Paths.IMAGE_CACHE, ", USB" if args.usb else ""))
    print_table([(i.full_version or "?", i.arch or "?", human_size(i.size) if i.size else "?",
                  "yes" if i.has_checksum else "no", i.source,
                  i.filename if i.source == "cache" else i.display)
                 for i in data["local"]], ("VERSION", "ARCH", "SIZE", "SHA256", "SOURCE", "FILE"), out)
    for n in data.get("notes") or ():
        out.write("  note: {}\n".format(n))

    if not args.offline:
        out.write("\nAvailable via ember:\n")
        if data.get("ember_error"):
            out.write("  error: {}\n".format(data["ember_error"]))
        else:
            rows = []
            for e in data["ember"]:
                v = e["version"]
                bare = v.split("-", 1)[1] if v.startswith(("SSR-", "128T-")) else v
                rows.append((v, e.get("status") or "", e.get("channel") or "", e.get("source") or "",
                             "yes" if bare in local_versions else ""))
            print_table(rows, ("VERSION", "STATUS", "CHANNEL", "SOURCE", "LOCAL"), out)
        if args.artifactory:
            out.write("\nAvailable in Artifactory:\n")
            if data.get("artifactory_error"):
                out.write("  error: {}\n".format(data["artifactory_error"]))
            else:
                print_table([(i.full_version, i.arch, human_size(i.size) if i.size else "?", i.filename)
                             for i in data["artifactory"]], ("VERSION", "ARCH", "SIZE", "FILE"), out)
    return 0


def cmd_download(args):
    if os.geteuid() != 0:
        raise ResetError("must be run as root")
    arch = system.detect_arch()
    cached = images.select_image(images.scan_cache(), args.image_version, arch)
    if cached:
        LOG.info("%s is already cached: %s", args.image_version, cached.path)
        return 0
    img = reset.download_version(args, args.image_version, arch)
    LOG.info("downloaded %s", img.path)
    return 0


def cmd_ember_api(args):
    params = dict(p.split("=", 1) for p in args.params) if args.params else None
    status, payload = sources.EmberClient().request(args.method, args.path, params=params)
    sys.stdout.write("HTTP {}\n".format(status))
    if isinstance(payload, (dict, list)):
        json.dump(payload, sys.stdout, indent=2)
        sys.stdout.write("\n")
    elif payload:
        sys.stdout.write(str(payload) + "\n")
    return 0 if status < 400 else 1


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2
    if os.geteuid() != 0:
        # LVM, ember's socket, mounts, unpacker.sh and /boot all require root;
        # fail early instead of producing confusing follow-up errors.
        sys.stderr.write("ERROR   ssr-full-factory-reset must be run as root, e.g.:\n"
                         "        sudo python3 {} {}\n".format(
                             sys.argv[0] if sys.argv and sys.argv[0] else "ssr-full-factory-reset.pyz",
                             " ".join(argv if argv is not None else sys.argv[1:])))
        return 1
    log_file = args.log_file if args.command in ("reset", "download") else None
    setup_logging(args.verbose, log_file)
    try:
        if args.command == "list":
            return cmd_list(args)
        if args.command == "download":
            return cmd_download(args)
        if args.command == "reset":
            return reset.run_reset(args)
        if args.command == "cancel-wipe":
            wipe.cancel_shutdown_wipe()
            return 0
        if args.command == "ember-api":
            return cmd_ember_api(args)
    except ResetError as exc:
        LOG.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        LOG.error("interrupted")
        return 130
    return 0
