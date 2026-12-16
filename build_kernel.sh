#!/usr/bin/env bash
set -euo pipefail

# Get directories and make sure we're in the correct spot to start the build
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null && pwd)"
TOOLS="$DIR/tools"
TMP_DIR="/tmp/agnos-builder-tmp"
OUTPUT_DIR="$DIR/output"
SRC_CACHE_DIR="${SRC_CACHE_DIR:-$DIR/.linux-src}"
CCACHE_DIR="${CCACHE_DIR:-$DIR/.ccache}"
DOCKER_SRC_VOLUME="${DOCKER_SRC_VOLUME:-}"
DOCKER_CCACHE_VOLUME="${DOCKER_CCACHE_VOLUME:-}"
BOOT_IMG="$TMP_DIR/boot.img"
KERNEL_TAG="$(tr -d '[:space:]' < "$DIR/kernel/VERSION")"
KERNEL_VER="${KERNEL_TAG#v}"
KERNEL_MAJOR="${KERNEL_VER%%.*}"
DTB_NAME="qcom/sdm845-comma-mici.dtb"
cd "$DIR"

if [ "${AGNOS_IN_CONTAINER:-0}" != "1" ]; then
  if [[ "$(uname)" == 'Darwin' ]]; then
    BASE_VOLUME_PATH=$(echo "$DIR" | grep -o "^/Volumes/[^/]*" || echo "/")
    if ! diskutil info -plist "$BASE_VOLUME_PATH" | grep -q "<string>Case-sensitive APFS</string>"; then
      echo "---------------   macOS support   ---------------"
      echo "Ensure you are in a Case-sensitive APFS volume to build the AGNOS kernel."
      echo "https://github.com/commaai/agnos-builder?tab=readme-ov-file#macos"
      echo "-------------------------------------------------"
      exit 1
    fi
  fi
fi

build_kernel() {
  set -euo pipefail

  local kernel_src="$SRC_CACHE_DIR/linux-$KERNEL_VER"
  local tarball="$SRC_CACHE_DIR/linux-$KERNEL_VER.tar.xz"
  local tarball_url="https://cdn.kernel.org/pub/linux/kernel/v${KERNEL_MAJOR}.x/linux-${KERNEL_VER}.tar.xz"

  mkdir -p "$SRC_CACHE_DIR" "$OUTPUT_DIR" "$TMP_DIR"

  # Fetch and cache mainline Linux source
  if [ ! -f "$kernel_src/Makefile" ]; then
    if [ ! -f "$tarball" ]; then
      echo "-- Downloading Linux $KERNEL_TAG tarball --"
      if curl -fL --retry 3 --retry-delay 5 -o "${tarball}.tmp" "$tarball_url"; then
        mv "${tarball}.tmp" "$tarball"
      else
        rm -f "${tarball}.tmp"
        echo "-- Tarball unavailable, falling back to git clone ($KERNEL_TAG) --"
        rm -rf "$kernel_src"
        git clone --depth 1 --branch "$KERNEL_TAG" https://github.com/torvalds/linux.git "$kernel_src"
      fi
    fi

    if [ ! -f "$kernel_src/Makefile" ] && [ -f "$tarball" ]; then
      echo "-- Extracting $tarball --"
      rm -rf "$kernel_src"
      tar -xJf "$tarball" -C "$SRC_CACHE_DIR"
    fi
  fi

  cd "$kernel_src"

  # Copy board DTS and out-of-tree drivers (always refresh from repo)
  echo "-- Overlaying comma mici DTS and drivers --"
  cp -f "$DIR/kernel/dts/sdm845-comma-mici.dts" arch/arm64/boot/dts/qcom/sdm845-comma-mici.dts
  shopt -s nullglob
  for drv in "$DIR"/kernel/drivers/panel-*.c; do
    cp -f "$drv" drivers/gpu/drm/panel/
  done
  for drv in "$DIR"/kernel/drivers/cam-*.c "$DIR"/kernel/drivers/cam-*.h; do
    cp -f "$drv" drivers/media/i2c/
  done
  for drv in "$DIR"/kernel/drivers/qcom-pmi8998-fg.c; do
    cp -f "$drv" drivers/power/supply/
  done

  # Apply kernel patches idempotently in sorted order (handles stacked patches on cached trees)
  echo "-- Applying kernel patches --"
  local patches=("$DIR"/kernel/patches/*.patch)
  local patches_hash=""
  if [ "${#patches[@]}" -gt 0 ]; then
    patches_hash="$(sha256sum "${patches[@]}" | sha256sum | awk '{print $1}')"
  fi
  if [ -n "$patches_hash" ] && [ -f .agnos-patches.sha256 ] && [ "$(cat .agnos-patches.sha256)" = "$patches_hash" ]; then
    echo "Kernel patches unchanged — already applied"
  else
    # First unapply any already-applied stacked patches in reverse order so
    # earlier patches sharing a file with later patches apply/verify cleanly.
    for (( i=${#patches[@]}-1; i>=0; i-- )); do
      local rev_patch="${patches[$i]}"
      if patch -p1 --dry-run --reverse --silent < "$rev_patch" >/dev/null 2>&1; then
        echo "Unapplying $(basename "$rev_patch") before re-applying stack"
        patch -p1 --reverse --batch < "$rev_patch" >/dev/null
      fi
    done
    for patch_file in "${patches[@]}"; do
      if patch -p1 --dry-run --forward --silent < "$patch_file" >/dev/null 2>&1; then
        echo "Applying $(basename "$patch_file")"
        patch -p1 --forward --batch < "$patch_file"
      elif patch -p1 --dry-run --reverse --silent < "$patch_file" >/dev/null 2>&1; then
        echo "Already applied: $(basename "$patch_file")"
      else
        echo "ERROR: Patch failed to apply cleanly: $(basename "$patch_file")" >&2
        patch -p1 --dry-run --forward < "$patch_file" || true
        exit 1
      fi
    done
    if [ -n "$patches_hash" ]; then
      printf '%s\n' "$patches_hash" > .agnos-patches.sha256
    fi
  fi
  shopt -u nullglob

  # Build parameters (supports native arm64 and x86_64 cross-compile)
  local host_arch
  host_arch="$(uname -m)"
  if [ "$host_arch" != "arm64" ] && [ "$host_arch" != "aarch64" ]; then
    export CROSS_COMPILE="aarch64-linux-gnu-"
  fi

  export ARCH="arm64"
  export CCACHE_DIR="${CCACHE_DIR:-$DIR/.ccache}"
  export CCACHE_MAXSIZE="${CCACHE_MAXSIZE:-5G}"
  export PATH="/usr/local/bin:/usr/lib/ccache:$PATH"
  export HOSTCC="ccache gcc"
  export HOSTCXX="ccache g++"
  export KBUILD_BUILD_HOST="docker"
  export KBUILD_BUILD_USER="comma"
  export KBUILD_BUILD_TIMESTAMP="1970-01-01 00:00:00 UTC"

  # Configure: upstream arm64 defconfig + mici fragment
  echo "-- Configuring Linux $KERNEL_TAG for comma mici --"
  make O=out defconfig
  ./scripts/kconfig/merge_config.sh -m -O out out/.config "$DIR/kernel/configs/mici_defconfig.fragment"
  make O=out olddefconfig

  # Verify critical built-in configs were not silently downgraded or dropped
  for req in \
    CONFIG_SCSI_UFS_QCOM=y \
    CONFIG_PHY_QCOM_QMP_UFS=y \
    CONFIG_DRM_MSM=y \
    CONFIG_DRM_PANEL_DWO_240X536=y \
    CONFIG_TOUCHSCREEN_EDT_FT5X06=y \
    CONFIG_SPI_SPIDEV=y \
    CONFIG_GPIO_SYSFS=y \
    CONFIG_USB_CONFIGFS_F_FS=y \
    CONFIG_USB_CONFIGFS_NCM=y \
    CONFIG_CGROUP_FAVOR_DYNMODS=y \
    CONFIG_BATTERY_QCOM_PMI8998_FG=y \
    CONFIG_DETECT_HUNG_TASK=y; do
    if ! grep -qx "$req" out/.config; then
      echo "ERROR: Required kernel config missing after olddefconfig: $req" >&2
      grep "^${req%%=*}" out/.config || true
      exit 1
    fi
  done

  local nproc_count
  nproc_count="$(nproc --all)"
  echo "-- Building Image, modules, and $DTB_NAME ($nproc_count cores) --"
  make -j"$nproc_count" O=out Image modules "$DTB_NAME"

  # Install modules to container-local ext4 tmpdir and pack tarball (case-sensitivity safe across host filesystems)
  echo "-- Installing kernel modules --"
  rm -rf "$TMP_DIR/modules" "$OUTPUT_DIR/modules" "$OUTPUT_DIR/modules.tar.gz"
  make O=out INSTALL_MOD_PATH="$TMP_DIR/modules" INSTALL_MOD_STRIP=1 modules_install
  rm -f "$TMP_DIR/modules/lib/modules/"*/build "$TMP_DIR/modules/lib/modules/"*/source
  tar -C "$TMP_DIR/modules/lib/modules" --owner=0 --group=0 -czf "$OUTPUT_DIR/modules.tar.gz" .

  # Install UAPI headers to container-local ext4 tmpdir and pack tarball (preserves case-colliding netfilter headers)
  echo "-- Installing kernel UAPI headers --"
  rm -rf "$TMP_DIR/linux-headers" "$OUTPUT_DIR/linux-headers" "$OUTPUT_DIR/linux-headers.tar.gz"
  make O=out INSTALL_HDR_PATH="$TMP_DIR/linux-headers" headers_install
  tar -C "$TMP_DIR/linux-headers/include" --owner=0 --group=0 -czf "$OUTPUT_DIR/linux-headers.tar.gz" .

  # Concatenate Qualcomm UNCOMPRESSED_IMG header + Image + DTB for Qualcomm ABL
  # (matches downstream agnos-kernel-sdm845 arch/arm64/boot/Makefile Image-dtb-hdr)
  echo "-- Assembling Image-dtb and boot.img --"
  python3 -c '
import struct, sys
from pathlib import Path
img = Path(sys.argv[1]).read_bytes()
dtb = Path(sys.argv[2]).read_bytes()
hdr = b"UNCOMPRESSED_IMG" + struct.pack("<I", len(img))
Path(sys.argv[3]).write_bytes(hdr + img + dtb)
' "out/arch/arm64/boot/Image" "out/arch/arm64/boot/dts/$DTB_NAME" "$TMP_DIR/Image-dtb"

  cd "$TMP_DIR"
  python3 "$TOOLS/mkbootimg" \
    --kernel "$TMP_DIR/Image-dtb" \
    --ramdisk /dev/null \
    --cmdline "console=tty0 console=ttyMSM0,115200n8 fbcon=rotate:1 fbcon=font:SUN12x22 loglevel=6 panic=0 reboot=cold systemd.show_status=true isolcpus=6,7 firmware_class.path=/firmware/image net.ifnames=0 clk_ignore_unused pd_ignore_unused regulator_ignore_unused module_blacklist=icc_bwmon,qcom_rng,qcom_eud,qcom_wdt,qcom_stats,qcom_pbs,qcom_pd_mapper,pmic_glink,qcom_usb_vbus_regulator,nvmem_sec_qfprom,fastrpc,pm8916_wdt" \
    --pagesize 4096 \
    --base 0x80000000 \
    --kernel_offset 0x8000 \
    --ramdisk_offset 0x8000 \
    --tags_offset 0x100 \
    --output "${BOOT_IMG}.nonsecure"

  # Sign boot image with comma/QTI vble key
  openssl dgst -sha256 -binary "${BOOT_IMG}.nonsecure" > "${BOOT_IMG}.sha256"
  openssl pkeyutl -sign -in "${BOOT_IMG}.sha256" -inkey "$DIR/vble-qti.key" -out "${BOOT_IMG}.sig" -pkeyopt digest:sha256 -pkeyopt rsa_padding_mode:pkcs1
  dd if=/dev/zero of="${BOOT_IMG}.sig.padded" bs=2048 count=1 status=none
  dd if="${BOOT_IMG}.sig" of="${BOOT_IMG}.sig.padded" conv=notrunc status=none
  cat "${BOOT_IMG}.nonsecure" "${BOOT_IMG}.sig.padded" > "$BOOT_IMG"

  mv -f "$BOOT_IMG" "$OUTPUT_DIR/boot.img"
  ls -lh "$OUTPUT_DIR/boot.img" "$OUTPUT_DIR/modules.tar.gz" "$OUTPUT_DIR/linux-headers.tar.gz"
}

if [ "${AGNOS_IN_CONTAINER:-0}" = "1" ]; then
  build_kernel
  exit 0
fi

# Setup kernel build container
echo "Building agnos-meta-builder docker image"
export DOCKER_BUILDKIT=1
docker build -f Dockerfile.builder -t agnos-meta-builder "$DIR" \
  --build-arg UNAME="$(id -nu)" \
  --build-arg UID="$(id -u)" \
  --build-arg GID="$(id -g)"

echo "Starting agnos-meta-builder container"
DOCKER_VOL_ARGS=(-v "$DIR:$DIR")
CONTAINER_SRC_CACHE_DIR="$SRC_CACHE_DIR"
CONTAINER_CCACHE_DIR="$CCACHE_DIR"
if [ -n "$DOCKER_SRC_VOLUME" ]; then
  CONTAINER_SRC_CACHE_DIR="/var/cache/agnos-linux-src"
  DOCKER_VOL_ARGS+=(-v "$DOCKER_SRC_VOLUME:$CONTAINER_SRC_CACHE_DIR")
fi
if [ -n "$DOCKER_CCACHE_VOLUME" ]; then
  CONTAINER_CCACHE_DIR="/var/cache/agnos-ccache"
  DOCKER_VOL_ARGS+=(-v "$DOCKER_CCACHE_VOLUME:$CONTAINER_CCACHE_DIR")
fi
CONTAINER_ID="$(docker run -d "${DOCKER_VOL_ARGS[@]}" -w "$DIR" agnos-meta-builder)"

# Cleanup container on exit
cleanup() {
  echo "Cleaning up container:"
  docker container rm -f "$CONTAINER_ID" >/dev/null 2>&1 || true
}
trap cleanup EXIT

DOCKER_USER_ARGS=()
if [ "$(id -u)" -ne 0 ]; then
  if [ -n "$DOCKER_SRC_VOLUME" ] || [ -n "$DOCKER_CCACHE_VOLUME" ]; then
    docker exec "$CONTAINER_ID" bash -c "mkdir -p '$CONTAINER_SRC_CACHE_DIR' '$CONTAINER_CCACHE_DIR' && chown '$(id -u):$(id -g)' '$CONTAINER_SRC_CACHE_DIR' '$CONTAINER_CCACHE_DIR'"
  fi
  DOCKER_USER_ARGS=(-u "$(id -nu)")
fi

# Run build_kernel in container
docker exec ${DOCKER_USER_ARGS[@]+"${DOCKER_USER_ARGS[@]}"} "$CONTAINER_ID" bash -c \
  "set -euo pipefail; \
   export AGNOS_IN_CONTAINER=1 \
          DIR='$DIR' TOOLS='$TOOLS' TMP_DIR='$TMP_DIR' OUTPUT_DIR='$OUTPUT_DIR' \
          SRC_CACHE_DIR='$CONTAINER_SRC_CACHE_DIR' CCACHE_DIR='$CONTAINER_CCACHE_DIR' \
          BOOT_IMG='$BOOT_IMG' KERNEL_TAG='$KERNEL_TAG' KERNEL_VER='$KERNEL_VER' \
          KERNEL_MAJOR='$KERNEL_MAJOR' DTB_NAME='$DTB_NAME' \
          CCACHE_MAXSIZE='${CCACHE_MAXSIZE:-5G}'; \
   bash '$DIR/build_kernel.sh'"
