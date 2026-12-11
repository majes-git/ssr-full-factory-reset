# ssr-full-factory-reset

Reset a Juniper **Session Smart Router (SSR / 128T)** that is installed
*image-based* back to a factory-fresh state, without an ISO or console access.

The tool works like an ember image upgrade, with one difference: nothing is
carried over. It writes a clean IBU image (`SSR-<ver>-<build>.<dist>.<arch>.ibu-v1.tar`)
to the **inactive** image volume using `/usr/libexec/unpacker.sh`, marks that
volume as the next GRUB boot image and reboots. Configuration, persistent data,
plugins and RPMs are **not** transferred.

Optionally, the previous image volume can be wiped so that old configuration,
keys and logs cannot be recovered easily.

> **Warning:** after the reboot the router has no configuration at all. It
> loses its conductor/Mist association and its management connectivity. Make
> sure you have console or out-of-band access, or a working ZTP/onboarding
> path, before you run `reset`.

## Requirements

* SSR installed image-based (LVM `vg00` with the LVs `root` and `altroot`).
  Package-based systems must be converted first, for example with an ember
  upgrade.
* Run as `root` (e.g. with `sudo`). All commands check this first and stop with a clear message otherwise.
* Python 3.6 or newer (EL7 and EL9 based SSR releases). The tool uses only the
  standard library. `requests`, which is pre-installed on SSR, is used for
  HTTP downloads when available.
* Architectures: `x86_64` and `aarch64`. The tool detects the router's
  architecture with `rpm --eval %{_arch}` (falling back to `uname -m`). It
  refuses images built for a different architecture.

## Build

```sh
./build.sh            # -> dist/ssr-full-factory-reset.pyz (+ .sha256)
```

The result is a single self-contained zipapp. Copy it to the router and run it
with `python3 ssr-full-factory-reset.pyz ...` or directly (`chmod +x`).

## Usage

```sh
# State of the router, cached images and the versions ember can download
ssr-full-factory-reset.pyz list
ssr-full-factory-reset.pyz list --usb              # also scan USB sticks
ssr-full-factory-reset.pyz list --artifactory      # also query Juniper Artifactory directly
ssr-full-factory-reset.pyz list --image /mnt       # also search a directory (alias: --search-dir)

# Download an image into ember's cache (/var/lib/ssr-upgrade/images)
ssr-full-factory-reset.pyz download 7.2.5

# Reset (always try --dry-run first)
ssr-full-factory-reset.pyz reset --version 7.2.5 --dry-run
ssr-full-factory-reset.pyz reset --version 7.2.5                     # cache, else download via ember
ssr-full-factory-reset.pyz reset --version 7.2.5 --wipe deferred     # recommended for decommissioning
ssr-full-factory-reset.pyz reset --url https://srv/SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar
ssr-full-factory-reset.pyz reset --usb                               # newest matching image on USB
ssr-full-factory-reset.pyz reset --usb /dev/sdb1 --version 7.2.5
ssr-full-factory-reset.pyz reset --image /root/SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar
ssr-full-factory-reset.pyz reset --image /mnt                         # newest matching image below /mnt
ssr-full-factory-reset.pyz reset --factory                            # image on /dev/vg00/factory-ibu
```

`reset` shows a summary and asks you to type the router's **hostname** to
confirm. Use `--yes` for unattended runs.

### Image sources

| Option | Behaviour |
|---|---|
| `--version V` | Searches, in this order, the directories given with `--search-dir DIR` (repeatable), the factory image LV (see below; skip with `--no-factory-lv`) and the ember cache `/var/lib/ssr-upgrade/images`. The first match wins. If nothing matches, the tool asks ember to download it and waits until it is complete. `--no-download` disables the download. `--via artifactory` downloads directly from Juniper's Artifactory instead, using the credentials in the router's dnf repo files (or `--repo-user`/`--repo-token`). |
| `--url URL` | Downloads the file (http, https, file://) into the image cache (or `--download-dir`). `URL.sha256sum` and `URL.sha256sum.asc` are fetched too when they exist. Basic auth: `--url-user`/`--url-password`, or credentials in the URL. `--remove-download` deletes the file afterwards. |
| `--usb [DEV\|DIR]` | Mounts USB storage read-only. Without an argument it auto-detects devices with `lsblk` (`TRAN=usb` or removable). It searches up to two directory levels deep for `*.ibu-v*.tar`. If there are several images, `--version` selects one; otherwise the newest image for the router's architecture is used. |
| `--image PATH` | Uses a local file. If `PATH` is a directory (for example a mounted stick under `/mnt`), it is searched up to two levels deep. `--version` selects among several images; otherwise the newest image for the router's architecture is used. |
| `--factory` | Uses the image on the factory image LV `/dev/vg00/factory-ibu` (newest for the architecture, or `--version`). |

**Factory image LV.** If the volume group contains an LV named `factory-ibu`,
the tool activates it if needed and mounts it read-only. It then searches it
like a directory (two levels deep) and adds the images it finds to `list` and
to the `--version` lookup. It unmounts the LV (and deactivates it again, if the
tool activated it) before the reboot. The LV is never written to or wiped.
`list` shows these images as `/dev/vg00/factory-ibu:/<path>`.

`--version` accepts `7.2.5`, `7.2.5-9`, `SSR-7.2.5-9` or the full image or file
name.

### Verification

* The archive must contain `unpacker.sh` (IBU structure).
* **Architecture** comes from the file name. For renamed files, the tool
  inspects the archive content (member names, ELF headers, small text files).
  If it still cannot tell, it refuses unless you pass `--assume-arch`.
* **sha256** is checked against `<image>.sha256sum` when that file is present.
  `--require-checksum` makes the checksum file mandatory.
* **GPG**: when `<image>.sha256sum.asc` exists, the signature is verified in a
  temporary keyring that contains only
  `/etc/pki/ssr-upgrade/GPG-RPM-KEY-128T-RELEASE`.
* `--skip-verify` disables checksum and signature checks.

### What `reset` does

1. Pre-flight checks: root, LVM layout, current and next boot image
   (`unpacker.sh --get-current-image`/`--get-boot-image`). It cross-checks
   that `/` is really mounted from the "current" LV.
2. Resolves, inspects and verifies the image, then asks for confirmation.
3. Unmounts the inactive volume if it is mounted, and stops `128T` to free
   memory (ember does the same on small devices). `--keep-128t-running`
   skips this.
4. `unpacker.sh --install-image <tar>`. Output is streamed. The tool checks
   that unpacker reports writing into the expected image (`a`/`b`).
   * Default: `/usr/libexec/unpacker.sh` of the running system.
   * `--unpacker image` uses the `unpacker.sh` shipped inside the IBU, which is
     what ember does. Use this if the installed unpacker is older than the
     image format.
   * `--unpacker-arg=--nopasswd` and similar pass extra flags through.
5. Mounts the new volume to check that it contains an OS (and to install the
   deferred wipe job, see below).
6. `unpacker.sh --set-boot-image <target>`, then the boot menu is cleaned up
   so that it looks like a fresh installation (see "Boot menu" below).
   The result is verified with `--get-boot-image`.
7. With `--wipe immediate`: prepares `/run/initramfs` for the shutdown-time
   wipe (see below).
8. `shutdown --reboot +1` (`--reboot-delay 0` reboots now, `--no-reboot`
   skips the reboot).

The log is written to `/var/log/ssr-full-factory-reset.log` on the *old* image.

## Onboarding after the reset (conductor, Mist, static IP)

The router can onboard itself on the first boot of the new image, as with a
customized OTP ISO
([t128-customize-otp-iso-image](https://github.com/majes-git/t128-customize-otp-iso-image)).
The tool writes `/etc/128T-hardware-bootstrapper/onboarding-config.json` into
the new image. The 128T hardware bootstrapper reads this file on first boot.
It only runs because the tool removes `/boot/skip_ssr_bootstrap` (see below).

```
# conductor, static IP on one interface
ssr-full-factory-reset.pyz reset --factory --conductor 198.51.100.1 [--conductor 198.51.100.2] \
    --interface ge-0-0 --ip 192.0.2.10/24 --gateway 192.0.2.1 --dns-server 192.0.2.53
# Mist (--registration-code implies --mist), DHCP
ssr-full-factory-reset.pyz reset --factory --registration-code <CODE>
# your own file; the options above override its keys
ssr-full-factory-reset.pyz reset --factory --onboarding onboarding-config.json --router-name r1
```

| Option | JSON key |
|---|---|
| `--conductor/-c HOST` (max. 2) | `mode: conductor-managed`, `conductor-hosts` |
| `--mist`, `--registration-code/-r` | `mode: mist-managed`, `registration-code` |
| `--router-name` | `name` |
| `--interface` | `interface-name` |
| `--ip ADDR/PREFIX` | `node-ip` |
| `--gateway` | `node-gateway` (must be in the `--ip` network) |
| `--dns-server` (repeatable) | `dns-servers` |

The options are checked before anything is written. `--ip` needs
`--interface`, and `--gateway` and `--dns-server` need `--ip`. `--dry-run`
prints the generated file. The file is written with mode 0600, because it
can contain the registration code.

## Boot partition: ISO install vs. upgrade mode

`unpacker.sh` behaves differently when it runs from the ISO installer
(`do_iso_install`) than when it runs on a live system (`do_normal_install`,
which the tool has to use). The ISO writes the whole boot partition from the
image. Upgrade mode only adds files for the new image and leaves
upgrade-specific state behind. After unpacker has run, the tool corrects the
`128T_BOOT` partition (`/boot`) so that the next boot looks like the first
boot after an ISO install. Before it changes anything, it backs up the GRUB
directory and the small `/boot` files to
`/var/lib/ssr-full-factory-reset/boot-backup-*` (on the old image).

| Upgrade-mode leftover | Correction |
|---|---|
| `/boot/skip_ssr_bootstrap` (stops the hardware bootstrapper on first boot) | removed (also `skip_bootstrap`) |
| `/boot/128t_boot_state` has `next_boot=<old>`, because the tool does not use `--set-active` | rewritten: `next_boot=<new>`, health check `IN_PROGRESS` |
| `128t_common_grub.vars`: `active_boot_entry="<new>"` | `active_boot_entry=<new>` (without quotes) |
| x86: `common_kernel_args` from the running system (e.g. hugepages, isolcpus) | rebuilt as on the ISO: `nomodeset rhgb quiet LANG=en_US.UTF-8` plus the existing `console=`, `cloud-init=` and `fips=` arguments |
| `<new>.vars`: `<new>_version=7.2.4-4.r2` and `source /grub2/<new>.vars.app` | `<new>_version=7.2.4`; the source line is removed |
| `<new>.vars.app`, `rescue.vars.app` (e.g. `crashkernel=192M`, copied from the running system) | removed |
| `<old>.vars`, `<old>.vars.app`, `/boot/image_<old>/` | removed: no menu entry for the previous image |
| `grub2/grubenv`, rotated `/boot/log/unpacker.log.*` | removed (the ISO deletes grubenv too) |

Not corrected, on purpose:
* The bootloader itself (MBR, EFI system partition, `grub.cfg`, the rescue
  kernel and `rescue.vars`) stays from the original ISO install. Replacing it
  from the image on a live system could leave the router unbootable.
* The saved package repository (`/var/lib/install128t/repos/saved`). The ISO
  fills it from its `Packages-multiarch` directory, and an IBU tar does not
  contain those packages.
* The `BOOTSTRAP` scriptlets that the ISO copies to `/etc/128technology`. They
  are on the install medium, not in the image.
* The unpacker options `--nopasswd`, `--overlay`, `--runfile` and
  `--eraseall` only work in ISO mode. `--unpacker-arg` cannot enable them.
* EFI boot entries (`efibootmgr`) remain as created by the original install.
* The `fstab`, `kdump` and `128T_ALTROOT` label edits for image b are needed
  for the system to boot from b and are correct.

Options:
* `--keep-old-boot-entry` keeps the entry and the `/boot/image_<old>`
  directory of the previous image. This is useful as a fallback with
  `--wipe none`. It is pointless with a wipe, because the entry would then
  point to an erased volume.
* `--keep-app-kernel-args` keeps the `*.vars.app` files and the source line.
* `--keep-common-kernel-args` keeps `common_kernel_args` from the running
  system (x86_64).

Without the old entry there is no menu fallback. If the new image does not
boot, select the old image by editing the GRUB entry on the console, or
reinstall.

## Wiping the previous image (`--wipe`)

| Mode | How it works | Risk |
|---|---|---|
| `none` (default) | The old volume stays intact. It is overwritten by the next upgrade. | Old data can be read by mounting the other LV. |
| `deferred` (recommended) | A one-shot systemd unit (`ssr-full-factory-reset-wipe.service`) is injected into the **new** image. On its first boot it overwrites the old LV (now inactive and unmounted) with `shred`, logs to `/var/log/ssr-full-factory-reset-wipe.log` and deletes itself. The unit refuses to touch the running root or a mounted device. | Low. The old data exists until the first boot of the new image, typically a few minutes. If the new image fails to boot, the old volume is still intact (its menu entry is removed unless you pass `--keep-old-boot-entry`). |
| `immediate` | The old root LV is wiped **during the reboot, after it has been unmounted**. The tool places a minimal RAM environment in `/run/initramfs` (bash, umount, shred, blkdiscard, dd and their libraries, plus a `/shutdown` script). After systemd has stopped all services and killed all processes, `systemd-shutdown` switches into that environment (the "return to initramfs" hook that dracut also uses) and runs `/shutdown`. The script unmounts `/oldroot`, checks that the device has the expected major:minor and is no longer mounted anywhere, wipes it and reboots via SysRq. Progress is shown on the console. `ssr-full-factory-reset.pyz cancel-wipe` (or `rm -rf /run/initramfs`) cancels a pending wipe before the reboot. | No fallback: if the new image does not boot, the router must be reinstalled from ISO. If a safety check fails, nothing is wiped and the router reboots normally. |

`--wipe-method`:
* `zero` (default): one pass of zeros.
* `random`: one pass of random data.
* `discard`: TRIM/discard the whole LV (`blkdiscard -f`), then zero the first
  64 MiB (metadata).
  This is fast on SSDs, but discarded blocks are not guaranteed to be
  unrecoverable on every device.

Only the LV of the previous image is wiped. `/boot` (kernels, GRUB environment)
is not touched.

> Version 1.0.0 (then named `ssr-factory-reset`) overwrote the *mounted* root directly. Because SSR mounts its
> root ext4 with `errors=panic`, that caused a kernel panic. Since 1.1.0 the
> filesystem is never written while it is mounted.

## Ember API

Ember serves a REST API on `/var/run/128technology/ember.sock`. Local requests
without an authorization header are accepted ("emergency authentication").
These endpoints were confirmed with PCLI `trace` and the ember journal:

| Purpose | Request |
|---|---|
| List versions | `GET /api/software/available?upgradesOnly=false&downgradesOnly=false` |
| Installed version | `GET /api/software/version` |
| Start download | `POST /api/software/download?id=<uuid>&version=<x.y.z>&skipVersionCheck=true&sequenced=false` |
| Download status | `GET /api/software/download/status?version=<x.y.z>` (PCLI adds `stream=true`) |
| Upgrade (not used) | `POST /api/software/upgrade?id=<uuid>&version=<x.y.z>&...` |

The tool detects a finished download by watching the cache: the `.tar` and its
`.sha256sum` exist and the size stays stable. This works regardless of the
status response format. For diagnostics:

```sh
ssr-full-factory-reset.pyz ember-api GET /api/software/available upgradesOnly=false downgradesOnly=false
ssr-full-factory-reset.pyz ember-api GET /api/software/download/status version=7.2.4
```

## Notes and limitations

* **HA routers:** reset each node separately. The peer node is not touched,
  and the reset node will no longer be part of the HA pair.
* The new image comes up exactly as built. Unpacker expires the default
  passwords (`t128`, `root`), so change them on first login.
* Factory-resetting to the *same* version as the running one is supported.
  The new volume is mounted with `nouuid` in case both XFS filesystems share a
  UUID.
* Tested against a simulated SSR (`tests/`) and with the wipe code on loop
  devices. **Test on a lab router before production use.**

## Development

```sh
python3 -m unittest discover -s tests     # unit tests
./build.sh && sudo tests/e2e_fake_ssr.sh  # end-to-end against stubbed SSR tools
sudo tests/loopdev_wipe_test.sh           # deferred + shutdown-time wipe on a real loop device
```

Environment variables `SSR_FR_*` (see `util.py`) redirect paths for testing
only.
