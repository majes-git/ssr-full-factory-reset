"""Factory reset orchestration.

Sequence (mirrors ember's image-based upgrade, minus the data transfer):

1. Pre-flight: root, image-based layout (vg00/root + vg00/altroot),
   current/target image from ``unpacker.sh --get-current-image``.
2. Resolve the image: cache / ember download / URL / USB / local file.
3. Inspect the archive (must contain unpacker.sh, architecture must match the
   router) and verify sha256 checksum + GPG signature when available.
4. Confirmation (operator types the hostname).
5. Stop 128T (frees memory, as ember does on small devices).
6. ``unpacker.sh --install-image <tar>`` writes the inactive volume.
   No config, no persistent data and no RPMs are transferred.
7. Optional: inject the first-boot wipe job into the new image.
8. ``unpacker.sh --set-boot-image <target>``, then make /boot look like a
   fresh ISO install (bootfs.py), verify with --get-boot-image.
9. ``--wipe immediate``: prepare /run/initramfs so systemd-shutdown wipes the
   old root after unmounting it. Then reboot.
"""

import contextlib
import os
import shutil
import sys
import tempfile

from ssr_full_factory_reset import bootfs, images, onboarding, sources, system, wipe
from ssr_full_factory_reset.util import LOG, Paths, ResetError, confirm, ensure_dir, human_size, run


@contextlib.contextmanager
def resolve_image(opts, arch):
    """Yield an :class:`images.ImageInfo` for a local, readable image file."""
    if opts.url:
        dest = opts.download_dir or Paths.IMAGE_CACHE
        img = sources.download_image(opts.url, dest, auth=_auth(opts), insecure=opts.insecure,
                                     filename=opts.filename)
        try:
            yield img
        finally:
            if opts.remove_download and img.path and os.path.isfile(img.path):
                for p in (img.path, img.checksum_path, img.signature_path):
                    if p and os.path.isfile(p):
                        os.unlink(p)
        return

    if opts.image and os.path.isfile(opts.image):
        yield images.ImageInfo.from_path(os.path.abspath(opts.image), source="file")
        return

    # Exclusive places: --image DIR, --usb, --factory. Otherwise: search
    # directories, factory LV and cache (then download).
    exclusive = bool(opts.image or opts.usb or opts.factory)
    dirs = [opts.image] if opts.image else list(opts.search_dir or ())
    with sources.LocalImages(
            dirs=dirs,
            factory_lv=(opts.factory or not (exclusive or opts.no_factory_lv)),
            cache=not exclusive,
            usb=opts.usb) as local:
        if opts.factory:
            found = local.factory_images()
            where = "the factory image LV /dev/{}/{}".format(Paths.VOLUME_GROUP, Paths.FACTORY_LV)
        else:
            found = local.collect()
            where = opts.image or ("USB media" if opts.usb else "the searched places")
        for i in found:
            LOG.debug("candidate: %s [%s]", i.path, i.source)
        if not (exclusive or opts.version):
            raise ResetError("specify the image: --version, --image, --url, --usb or --factory")
        img = sources.pick(found, opts.version, arch)
        if img:
            LOG.info("using image %s [%s]", img.path, img.source)
            yield img
            return
        if exclusive or opts.no_download:
            raise ResetError("no {} image{} found in {}".format(
                arch, " for version " + opts.version if opts.version else "", where))
    yield download_version(opts, opts.version, arch)


def _auth(opts):
    if getattr(opts, "url_user", None):
        return (opts.url_user, opts.url_password or "")
    return None


def download_version(opts, version, arch):
    """Download ``version`` into the cache via ember or Artifactory."""
    via = getattr(opts, "via", "ember")
    if via == "ember":
        client = sources.EmberClient()
        if not client.available():
            raise ResetError("ember socket {} not found; use --via artifactory".format(client.socket_path))
        client.start_download(version, endpoint=opts.ember_download_endpoint)
        LOG.info("waiting for ember to finish the download into %s ...", Paths.IMAGE_CACHE)
        return sources.wait_for_cached_image(version, arch, timeout=opts.download_timeout, client=client)
    art = sources.Artifactory(opts.repo_user, opts.repo_token)
    img = images.select_image(art.list_images(arch), version, arch)
    if not img:
        raise ResetError("version {} for {} not found in Artifactory".format(version, arch))
    return sources.download_image(img.url, Paths.IMAGE_CACHE, auth=art.auth, filename=img.filename,
                                  expected_size=img.size)


def _check_target_unmounted(state, dry_run):
    dev = system.lv_device(state.target_lv)
    mounts = system.mount_targets(dev)
    for mnt in mounts:
        LOG.info("inactive image %s is mounted on %s - unmounting", dev, mnt)
        run(["umount", mnt], dry_run=dry_run)
    if mounts and not dry_run and system.mount_targets(dev):
        raise ResetError("{} is still mounted".format(dev))


def _post_install(state, opts, onboard_cfg):
    """Sanity-check the written volume, inject the deferred wipe job and onboarding config."""
    dev = system.lv_device(state.target_lv)
    if opts.dry_run:
        if opts.wipe == "deferred":
            LOG.info("[dry-run] would mount %s and install the first-boot wipe job", dev)
        if onboard_cfg:
            LOG.info("[dry-run] would write %s into %s:\n%s", onboarding.CONFIG_PATH, dev,
                     onboarding.render(onboard_cfg).rstrip())
        return
    mnt = system.mount(dev, readonly=(opts.wipe != "deferred" and not onboard_cfg))
    try:
        if not os.path.isfile(os.path.join(mnt, "etc/os-release")):
            raise ResetError("{} does not contain an operating system after unpacking".format(dev))
        if opts.wipe == "deferred":
            wipe.install_deferred(mnt, system.lv_device(state.current_lv), opts.wipe_method)
        if onboard_cfg:
            onboarding.install(mnt, onboard_cfg)
    finally:
        run(["sync"], check=False)
        system.umount(mnt)


def run_reset(opts):
    if not system.is_root() and not opts.dry_run:
        raise ResetError("must be run as root")
    unpacker = system.Unpacker(opts.unpacker if opts.unpacker != "image" else Paths.UNPACKER)
    state = system.SystemState(unpacker)
    arch = state.arch
    onboard_cfg = onboarding.build_config(opts)  # validate before anything is written
    if opts.assume_arch:
        LOG.debug("--assume-arch %s given", opts.assume_arch)

    with resolve_image(opts, arch) as img:
        image_arch = images.inspect_image(img) or (images.normalize_arch(opts.assume_arch)
                                                   if opts.assume_arch else None)
        if not image_arch:
            raise ResetError("cannot determine the architecture of {}; pass --assume-arch if you "
                             "are sure it matches this router ({})".format(img.filename, arch))
        if image_arch != arch:
            raise ResetError("image {} is built for {} but this router is {}".format(
                img.filename, image_arch, arch))
        if not opts.skip_verify:
            images.verify_image(img, require_checksum=opts.require_checksum)
        else:
            LOG.warning("checksum/signature verification skipped (--skip-verify)")

        immediate_dev = None
        if opts.wipe == "immediate":
            immediate_dev = wipe.preflight_immediate(state)

        image_version = img.version
        _print_summary(state, img, image_arch, opts, onboard_cfg)
        if not opts.yes and not opts.dry_run:
            if not confirm("ALL configuration and data on this router will be lost.", state.hostname):
                raise ResetError("aborted by operator")

        _check_target_unmounted(state, opts.dry_run)

        install_unpacker = unpacker
        tmpdir = None
        try:
            if opts.unpacker == "image":
                # Like ember: use the unpacker.sh shipped inside the image.
                tmpdir = tempfile.mkdtemp(prefix="unpacker-", dir=ensure_dir(Paths.WORK_DIR))
                path = images.extract_member(img.path, "unpacker.sh", tmpdir)
                install_unpacker = system.Unpacker(path, dry_run=opts.dry_run)
                LOG.info("using unpacker.sh extracted from the image")
            install_unpacker.dry_run = opts.dry_run

            if not opts.keep_128t_running:
                LOG.info("stopping 128T to free memory for unpacking")
                system.stop_service("128T", dry_run=opts.dry_run)

            LOG.info("writing %s into image %s (%s) - this takes several minutes",
                     img.filename, state.target, system.lv_device(state.target_lv))
            written = install_unpacker.install(img.path, extra_args=opts.unpacker_arg or (),
                                               verbose=opts.verbose)
        finally:
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)

    if written and written != state.target:
        raise ResetError("unpacker wrote image '{}' but '{}' was expected - boot image NOT changed"
                         .format(written, state.target))

    _post_install(state, opts, onboard_cfg)

    unpacker.dry_run = opts.dry_run
    unpacker.set_boot_image(state.target)
    # Undo what unpacker does differently in upgrade mode (skip_ssr_bootstrap,
    # boot state, old menu entry, copied kernel args, ...): see bootfs.py.
    bootfs.finalize(state.target, state.current, image_version, arch=arch,
                    keep_old_entry=opts.keep_old_boot_entry, keep_app_args=opts.keep_app_kernel_args,
                    keep_kernel_args=opts.keep_common_kernel_args,
                    backup_dir=None if opts.dry_run else ensure_dir(Paths.WORK_DIR), dry_run=opts.dry_run)
    if not opts.dry_run:
        nb = unpacker.boot_image()
        if nb != state.target:
            raise ResetError("next boot image is '{}' instead of '{}'".format(nb, state.target))
    LOG.info("next boot image set to '%s'", state.target)

    if opts.wipe == "immediate":
        wipe.install_shutdown_wipe(immediate_dev, opts.wipe_method, dry_run=opts.dry_run)

    if opts.no_reboot:
        LOG.info("done. Reboot manually to start the factory-fresh image (%s).", state.target)
        if opts.wipe == "deferred":
            LOG.info("the previous image will be wiped automatically on first boot of the new image")
        if opts.wipe == "immediate":
            LOG.info("the previous image will be wiped during the next reboot (shown on the console)")
        return 0

    when = "now" if opts.reboot_delay <= 0 else "+{}".format(opts.reboot_delay)
    run(["shutdown", "--reboot", when, "Rebooting into factory-fresh SSR image."], dry_run=opts.dry_run)
    LOG.info("reboot scheduled (%s)", when)
    return 0


def _print_summary(state, img, image_arch, opts, onboard_cfg=None):
    out = sys.stdout
    out.write("\n=== SSR full factory reset ===\n")
    for k, v in state.describe():
        out.write("  {:<17} {}\n".format(k + ":", v))
    out.write("  {:<17} {}\n".format("image:", img.path))
    out.write("  {:<17} {} ({})\n".format("image version:", img.full_version or "unknown", image_arch))
    if img.size:
        out.write("  {:<17} {}\n".format("image size:", human_size(img.size)))
    out.write("  {:<17} {}\n".format("unpacker:", "from image" if opts.unpacker == "image" else opts.unpacker))
    wipe_txt = {"none": "no", "deferred": "on first boot of the new image",
                "immediate": "during reboot, after unmounting (no fallback!)"}[opts.wipe]
    out.write("  {:<17} {}{}\n".format("wipe old image:", wipe_txt,
                                       "" if opts.wipe == "none" else " [{}]".format(opts.wipe_method)))
    out.write("  {:<17} {}\n".format("onboarding:", onboarding.describe(onboard_cfg)))
    out.write("  {:<17} {}\n".format("old boot entry:", "kept" if opts.keep_old_boot_entry else "removed from GRUB menu"))
    out.write("  {:<17} {}\n\n".format("reboot:", "no" if opts.no_reboot else
                                       ("now" if opts.reboot_delay <= 0 else "in {} min".format(opts.reboot_delay))))
    out.flush()
