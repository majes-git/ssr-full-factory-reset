#!/bin/bash
# End-to-end test of the built zipapp against a simulated SSR.
# All router tools (lvm, findmnt, unpacker.sh, mount, shutdown, ...) are
# replaced by stubs that record their invocations. Run as root (the tool
# checks for it), e.g.:  sudo tests/e2e_fake_ssr.sh
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
PYZ=${PYZ:-$HERE/dist/ssr-full-factory-reset.pyz}
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin" "$T/cache" "$T/lv/altroot/etc" "$T/lv/factory-ibu/images" "$T/work" \
         "$T/boot/grub2" "$T/dev" "$T/mnt/stick"
echo 'NAME="Oracle Linux Server"' > "$T/lv/altroot/etc/os-release"
touch "$T/dev/vg00-factory-ibu"
CALLS="$T/calls.log"; : > "$CALLS"
G=$T/boot/grub2

grub_fresh() {  # GRUB vars as after a fresh ISO install of image a
    rm -rf "$G"/* "$T/boot/image_a" "$T/boot/image_b" "$T/boot/log"
    rm -f "$T/boot/128t_boot_state" "$T/boot"/skip_*
    mkdir -p "$T/boot/image_a" "$T/boot/log"; touch "$T/boot/image_a/vmlinuz"
    printf 'next_boot=a\nhealth_check_enabled=1\n' > "$T/boot/128t_boot_state"
    printf 'active_boot_entry=a\ncommon_kernel_args="console=ttyS0,115200"\n' > "$G/128t_common_grub.vars"
    printf 'source /grub2/a.vars.app\na_version=7.2.4\n' > "$G/a.vars"
}
grub_fresh

stub() { printf '#!/bin/bash\necho "%s $*" >> %s\n%s\n' "$1" "$CALLS" "$2" > "$T/bin/$1"; chmod +x "$T/bin/$1"; }
stub lvm 'echo "{\"report\":[{\"lv\":[{\"lv_name\":\"altroot\",\"lv_size\":\"33.71G\"},{\"lv_name\":\"factory-ibu\",\"lv_size\":\"4.00G\"},{\"lv_name\":\"root\",\"lv_size\":\"33.72G\"}]}],\"log\":[]}"'
stub findmnt 'case "$*" in *"--target /boot"*) echo /dev/sda2;; *"--target /"*) echo /dev/mapper/vg00-root;; *) exit 1;; esac'
stub rpm 'case "$*" in *_arch*) echo ${FAKE_ARCH:-x86_64};; *) exit 1;; esac'
stub blkid 'echo xfs'
stub systemctl 'true'
stub shutdown 'true'
stub sync 'true'
# mount <opts> <dev> <mnt>: expose the fake LV directory ($T/lv/<lv>) at <mnt>
stub mount 'lv=${3##*/}; lv=${lv#vg00-}; rmdir "$4"; ln -s '"$T"'/lv/$lv "$4"'
stub umount 'rm -f "$1"'

# unpacker stub: keeps the boot state in the GRUB vars like the real one
cat > "$T/bin/unpacker.sh" <<EOF
#!/bin/bash
echo "unpacker.sh \$*" >> $CALLS
case "\$1" in
  --get-current-image) echo a;;
  --get-boot-image) sed -n 's/^active_boot_entry="\?\([ab]\)"\?\$/\1/p' $G/128t_common_grub.vars;;
  --set-boot-image) sed -i "s/^active_boot_entry=.*/active_boot_entry=\"\$2\"/" $G/128t_common_grub.vars;;
  --install-image)
    echo "Building for x86_64"; echo "Active boot image : a"
    echo "Installing into   : b [volume /dev/mapper/vg00-altroot]"; echo "Updating boot files"
    printf 'source /grub2/b.vars.app\nb_version=7.2.5-9.r2\nb_kernel=vmlinuz-x\n' > $G/b.vars
    echo 'b_app_kernel_args="crashkernel=192M"' > $G/b.vars.app
    echo 'rescue_app_kernel_args="crashkernel=192M"' > $G/rescue.vars.app
    mkdir -p $T/boot/image_b; touch $T/boot/skip_ssr_bootstrap $T/boot/log/unpacker.log.1 $G/grubenv
    printf 'next_boot=a\nhealth_check_enabled=1\nhealth_check_retries=3\nhealth_check_status=IN_PROGRESS\n' > $T/boot/128t_boot_state;;
  --help) echo "--overlay tar";;
esac
EOF
chmod +x "$T/bin/unpacker.sh"

# Fake images: cache (7.2.5 both arches), factory LV (7.2.4), plain dir (7.1.8)
python3 - "$T" "$CALLS" <<'PYEOF'
import hashlib, io, sys, tarfile, os
t = sys.argv[1]
unp = ('#!/bin/bash\necho "image-unpacker $*" >> %s\n' % sys.argv[2]).encode()
def make(d, name):
    p = os.path.join(d, name)
    with tarfile.open(p, "w") as tf:
        for m, data in (("unpacker.sh", unp), ("slice1", b"x" * 4096)):
            ti = tarfile.TarInfo(m); ti.size = len(data); tf.addfile(ti, io.BytesIO(data))
    open(p + ".sha256sum", "w").write("%s  %s\n" % (hashlib.sha256(open(p, "rb").read()).hexdigest(), name))
for arch in ("x86_64", "aarch64"):
    make(t + "/cache", "SSR-7.2.5-9.r2.el9.%s.ibu-v1.tar" % arch)
make(t + "/lv/factory-ibu/images", "SSR-7.2.4-4.r2.el9.x86_64.ibu-v1.tar")
make(t + "/mnt/stick", "SSR-7.1.8-9.r2.el9.x86_64.ibu-v1.tar")
PYEOF

export PATH="$T/bin:$PATH"
export SSR_FR_IMAGE_CACHE="$T/cache" SSR_FR_UNPACKER="$T/bin/unpacker.sh" \
       SSR_FR_EMBER_SOCKET="$T/none.sock" SSR_FR_WORK_DIR="$T/work" SSR_FR_REPO_DIRS="$T/none" \
       SSR_FR_RELEASE_KEY="$T/none.key" SSR_FR_GRUB_DIRS="$G" SSR_FR_FACTORY_DEV="$T/dev/vg00-factory-ibu"

fail() { echo "FAIL: $*"; echo "--- calls:"; cat "$CALLS"; exit 1; }
no_mounts_left() { [ -z "$(ls "$T/work" | grep -E '^(mnt|factory|usb)-' || true)" ] || fail "mounts left: $(ls "$T/work")"; }
check_grub() {  # $1 = expected plain version; menu must look like a fresh install of b
    [ "$(ls "$G" | tr '\n' ' ')" = "128t_common_grub.vars b.vars " ] || fail "grub files: $(ls "$G" | tr '\n' ' ')"
    grep -q '^active_boot_entry=b$' "$G/128t_common_grub.vars" || fail "active_boot_entry: $(cat "$G/128t_common_grub.vars")"
    grep -q "^b_version=$1\$" "$G/b.vars" || fail "b_version: $(cat "$G/b.vars")"
    if grep -q source "$G/b.vars"; then fail "source line left in b.vars"; fi
    head -1 "$T/boot/128t_boot_state" | grep -q '^next_boot=b$' || fail "boot state: $(cat "$T/boot/128t_boot_state")"
    if ls "$T/boot"/skip_* >/dev/null 2>&1; then fail "skip_bootstrap file left"; fi
    [ ! -e "$T/boot/image_a" ] || fail "old image_a dir left"
    [ -d "$T/boot/image_b" ] || fail "image_b removed"
    [ ! -e "$T/boot/log/unpacker.log.1" ] || fail "unpacker log rotation left"
}

echo "== list"
python3 "$PYZ" list --offline | tee "$T/list.out"
grep -q "7.2.5-9 .*cache" "$T/list.out" || fail "cached image not listed"
grep -q "7.2.4-4 .*factory-ibu" "$T/list.out" || fail "factory LV image not listed"
grep -q "factory image LV: *$" "$T/list.out" && fail "factory LV not shown in state"
if grep -q "aarch64" "$T/list.out"; then fail "foreign arch listed"; fi
python3 "$PYZ" list --offline --search-dir "$T/mnt" | grep -q "7.1.8-9 .*dir:" || fail "search dir not listed"
python3 "$PYZ" list --offline --image "$T/mnt" | grep -q "7.1.8-9 .*dir:" || fail "list --image DIR"
python3 "$PYZ" list --offline --image "$T/mnt/stick/SSR-7.1.8-9.r2.el9.x86_64.ibu-v1.tar" | grep -q "7.1.8-9 .*file" || fail "list --image FILE"
no_mounts_left

echo "== reset (dry-run)"
python3 "$PYZ" --log-file "$T/log" reset --version 7.2.5 --dry-run --wipe deferred
if grep -q -- "--install-image" "$CALLS"; then fail "dry-run executed install"; fi
grep -q '^active_boot_entry=a$' "$G/128t_common_grub.vars" || fail "dry-run changed boot image"

echo "== reset (deferred wipe, no reboot)"
python3 "$PYZ" --log-file "$T/log" reset --version 7.2.5 --yes --wipe deferred --no-reboot
grep -q -- "unpacker.sh --install-image $T/cache/SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar" "$CALLS" || fail "install not called"
grep -q "systemctl stop 128T" "$CALLS" || fail "128T not stopped"
check_grub 7.2.5
[ -L "$T/lv/altroot/etc/systemd/system/multi-user.target.wants/ssr-full-factory-reset-wipe.service" ] || fail "wipe job not injected"
grep -q "TARGET_DEVICE=/dev/mapper/vg00-root" "$T/lv/altroot/etc/ssr-full-factory-reset/wipe.conf" || fail "wrong wipe target"
if grep -q "^shutdown" "$CALLS"; then fail "rebooted despite --no-reboot"; fi
no_mounts_left

echo "== reset (reboot now, image from file:// URL)"
grub_fresh; : > "$CALLS"
mkdir "$T/dl"
python3 "$PYZ" --log-file "$T/log" reset --url "file://$T/cache/SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar" \
    --download-dir "$T/dl" --yes --reboot-delay 0
[ -f "$T/dl/SSR-7.2.5-9.r2.el9.x86_64.ibu-v1.tar.sha256sum" ] || fail "checksum not fetched with URL"
grep -q "shutdown --reboot now" "$CALLS" || fail "no reboot"

echo "== wrong architecture must be refused"
cp "$T/cache/SSR-7.2.5-9.r2.el9.aarch64.ibu-v1.tar" "$T/dl/"
if python3 "$PYZ" --log-file "$T/log" reset --image "$T/dl/SSR-7.2.5-9.r2.el9.aarch64.ibu-v1.tar" --yes --no-reboot 2>"$T/err"; then
    fail "aarch64 image accepted on x86_64"
fi
grep -q "built for aarch64" "$T/err" || fail "unexpected error: $(cat "$T/err")"

echo "== aarch64 router"
grub_fresh; : > "$CALLS"
FAKE_ARCH=aarch64 python3 "$PYZ" --log-file "$T/log" reset --version 7.2.5 --yes --no-reboot
grep -q "aarch64.ibu-v1.tar" "$CALLS" || fail "aarch64 image not selected"

echo "== --factory (image from the factory LV)"
grub_fresh; : > "$CALLS"
python3 "$PYZ" --log-file "$T/log" reset --factory --yes --no-reboot
grep -q -- "--install-image $T/work/factory-.*/images/SSR-7.2.4-4" "$CALLS" || fail "factory image not used"
check_grub 7.2.4
no_mounts_left

echo "== --version finds an image on the factory LV"
grub_fresh; : > "$CALLS"
python3 "$PYZ" --log-file "$T/log" reset --version 7.2.4 --yes --no-reboot --no-download
grep -q -- "--install-image $T/work/factory-" "$CALLS" || fail "factory LV not searched for --version"

echo "== --image DIR and --search-dir"
grub_fresh; : > "$CALLS"
python3 "$PYZ" --log-file "$T/log" reset --image "$T/mnt" --yes --no-reboot
grep -q -- "--install-image $T/mnt/stick/SSR-7.1.8-9" "$CALLS" || fail "--image DIR"
check_grub 7.1.8
grub_fresh; : > "$CALLS"
python3 "$PYZ" --log-file "$T/log" reset --version 7.1.8 --search-dir "$T/mnt" --yes --no-reboot --no-download
grep -q -- "--install-image $T/mnt/stick/SSR-7.1.8-9" "$CALLS" || fail "--search-dir"

echo "== --keep-old-boot-entry --keep-app-kernel-args"
grub_fresh; : > "$CALLS"
python3 "$PYZ" --log-file "$T/log" reset --version 7.2.5 --yes --no-reboot --keep-old-boot-entry --keep-app-kernel-args
[ -f "$G/a.vars" ] && [ -f "$G/b.vars.app" ] || fail "keep options ignored"
grep -q "^b_version=7.2.5$" "$G/b.vars" || fail "version not set with keep options"

echo "== onboarding config"
grub_fresh; : > "$CALLS"
python3 "$PYZ" --log-file "$T/log" reset --version 7.2.5 --yes --no-reboot --conductor 198.51.100.1 \
    --interface ge-0-0 --ip 192.0.2.10/24 --gateway 192.0.2.1 --dns-server 192.0.2.53
OB="$T/lv/altroot/etc/128T-hardware-bootstrapper/onboarding-config.json"
python3 -c 'import json,sys; c=json.load(open(sys.argv[1])); assert c=={"mode":"conductor-managed","conductor-hosts":["198.51.100.1"],"interface-name":"ge-0-0","node-ip":"192.0.2.10/24","node-gateway":"192.0.2.1","dns-servers":["192.0.2.53"]}, c' "$OB" \
    || fail "onboarding config: $(cat "$OB")"
rm -rf "$T/lv/altroot/etc/128T-hardware-bootstrapper"
if python3 "$PYZ" reset --version 7.2.5 --yes --no-reboot --mist --ip 192.0.2.10/24 >/dev/null 2>&1; then
    fail "--ip without --interface accepted"; fi
grep -q "install-image" "$CALLS" && [ "$(grep -c install-image "$CALLS")" = 1 ] || fail "invalid onboarding options still installed"

echo "== unpacker from image"
grub_fresh; : > "$CALLS"
printf 'b_version=old\n' > "$G/b.vars"   # the image's unpacker stub writes no boot files
python3 "$PYZ" --log-file "$T/log" reset --version 7.2.5 --yes --no-reboot --unpacker image
grep -q "^image-unpacker --install-image" "$CALLS" || fail "image unpacker not used"

echo "ALL E2E TESTS PASSED"
