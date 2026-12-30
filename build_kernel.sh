#!/usr/bin/env bash
set -e

DEFCONFIG=comma_defconfig

# Get directories and make sure we're in the correct spot to start the build
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null && pwd)"
TOOLS=$DIR/tools
TMP_DIR=/tmp/agnos-builder-tmp
OUTPUT_DIR=$DIR/output
export CCACHE_DIR=${CCACHE_DIR:-$HOME/.cache/agnos-ccache}  # shared by all checkouts
BOOT_IMG=./boot.img
cd $DIR

if [[ "$(uname)" == 'Darwin' ]]; then
  BASE_VOLUME_PATH=$(echo $DIR | grep -o "^/Volumes/[^/]*" || echo "/")
  if ! diskutil info -plist $BASE_VOLUME_PATH | grep -q "<string>Case-sensitive APFS</string>"; then
    echo "---------------   macOS support   ---------------"
    echo "Ensure you are in a Case-sensitive APFS volume to build the AGNOS kernel."
    echo "https://github.com/commaai/agnos-builder?tab=readme-ov-file#macos"
    echo "-------------------------------------------------"
    exit 1
  fi
fi

# Setup kernel build container
echo "Building agnos-meta-builder docker image"
export DOCKER_BUILDKIT=1
docker build -f Dockerfile.builder -t agnos-meta-builder $DIR \
  --build-arg UNAME=$(id -nu) \
  --build-arg UID=$(id -u) \
  --build-arg GID=$(id -g)
echo "Starting agnos-meta-builder container"
mkdir -p $CCACHE_DIR
CONTAINER_ID=$(docker run -d -v $DIR:$DIR -v $CCACHE_DIR:$CCACHE_DIR -w $DIR \
  -e CCACHE_DIR -e CCACHE_MAXSIZE -e CCACHE_BASEDIR=$DIR -e CCACHE_NOHASHDIR=1 -e CCACHE_COMPILERCHECK=content \
  agnos-meta-builder)

# Cleanup container on exit
trap "echo \"Cleaning up container:\"; \
docker container rm -f $CONTAINER_ID" EXIT

# Clone kernel if not done already
if git submodule status --cached kernel/linux agnos-kernel-sdm845/ | grep "^-"; then
  echo "Cloning kernel/linux and agnos-kernel-sdm845"
  git submodule update --init --depth 1 kernel/linux agnos-kernel-sdm845
fi

# Reproducible: the date of the kernel's commit
export KBUILD_BUILD_TIMESTAMP="$(git -C kernel/linux log -1 --format=%cd)"

build_kernel() {
  cd kernel/linux

  # Build parameters
  ARCH=$(uname -m)
  if [ "$ARCH" != "arm64" ] && [ "$ARCH" != "aarch64" ]; then
    export CROSS_COMPILE=aarch64-linux-gnu-
  fi

  # Build arm64 arch
  export ARCH=arm64

  # ccache for the host and the target compiler
  export PATH="/usr/lib/ccache:$PATH"

  # Avoid LINUX_COMPILE_HOST to change on every run thus invalidating cache
  # https://patchwork.kernel.org/project/linux-kbuild/patch/1302015561-21047-8-git-send-email-mmarek@suse.cz/
  export KBUILD_BUILD_HOST="docker"

  # Disable all warnings
  export KCFLAGS="-w"

  # Load defconfig and build kernel
  echo "-- First make --"
  make $DEFCONFIG O=out
  echo "-- Second make: $(nproc --all) cores --"
  make -j$(nproc --all) O=out Image modules qcom/sdm845-comma-{mici,tizi}.dtb

  # Turn on if you want perf
  # LDFLAGS=-static make -j$(nproc --all) -C tools/perf

  # Make Image-dtb: the bootloader's header for an uncompressed kernel, the kernel, and the DTBs.
  # The bootloader picks the one whose qcom,board-id matches the device
  mkdir -p $TMP_DIR
  cd $TMP_DIR
  BOOT_DIR=$DIR/kernel/linux/out/arch/arm64/boot
  perl -e 'print "UNCOMPRESSED_IMG", pack("V", -s shift)' $BOOT_DIR/Image > Image-dtb
  cat $BOOT_DIR/Image $BOOT_DIR/dts/qcom/sdm845-comma-{mici,tizi}.dtb >> Image-dtb

  # Make boot image
  # fw_devlink.sync_state: turn off what the bootloader left on, though the GPU's GMU never gets a driver
  $TOOLS/mkbootimg \
    --kernel Image-dtb \
    --ramdisk /dev/null \
    --cmdline "console=ttyMSM0,115200n8 isolcpus=6,7 quiet loglevel=3 earlycon firmware_class.path=/firmware/image net.ifnames=0 reboot=warm fw_devlink.sync_state=timeout" \
    --pagesize 4096 \
    --base 0x80000000 \
    --kernel_offset 0x8000 \
    --ramdisk_offset 0x8000 \
    --tags_offset 0x100 \
    --output $BOOT_IMG.nonsecure

  # le signing
  openssl dgst -sha256 -binary $BOOT_IMG.nonsecure > $BOOT_IMG.sha256
  openssl pkeyutl -sign -in $BOOT_IMG.sha256 -inkey $DIR/vble-qti.key -out $BOOT_IMG.sig -pkeyopt digest:sha256 -pkeyopt rsa_padding_mode:pkcs1
  dd if=/dev/zero of=$BOOT_IMG.sig.padded bs=2048 count=1
  dd if=$BOOT_IMG.sig of=$BOOT_IMG.sig.padded conv=notrunc
  cat $BOOT_IMG.nonsecure $BOOT_IMG.sig.padded > $BOOT_IMG

  # Copy to output dir
  mkdir -p $OUTPUT_DIR
  mv $BOOT_IMG $OUTPUT_DIR/
  cd $DIR/kernel/linux

  echo "-- Install kernel UAPI headers --"
  rm -rf $OUTPUT_DIR/linux-headers
  make headers_install O=out INSTALL_HDR_PATH=$OUTPUT_DIR/linux-headers

  echo "-- Install kernel modules --"
  rm -rf $OUTPUT_DIR/kernel-modules
  export INSTALL_MOD_PATH=$OUTPUT_DIR/kernel-modules
  make modules_install O=out

  # The camera and video drivers are the 4.9 kernel's, built out of tree with their own UAPI headers
  cd $DIR/agnos-kernel-sdm845
  cp -r drivers/media/platform/msm/{camera,vidc} $TMP_DIR
  cp include/media/msm_vidc.h $TMP_DIR/vidc
  cd include/uapi
  UAPI="$(echo media/{cam_{cpas,defs,icp,isp,isp_ife,isp_vfe,req_mgr,sensor,sync},msm_camsensor_sdk,msm_media_info,msm_vidc}.h) linux/msm_vidc_v4l2.h"
  cp --parents $UAPI $OUTPUT_DIR/linux-headers/include
  for driver in camera vidc; do
    mkdir $TMP_DIR/$driver/uapi
    cp --parents $UAPI $TMP_DIR/$driver/uapi
    make -C $DIR/kernel/linux -j$(nproc --all) O=out M=$TMP_DIR/$driver modules
    make -C $DIR/kernel/linux O=out M=$TMP_DIR/$driver modules_install
  done

  # The names msm_vidc adds to V4L2 come with the standard headers, as on the 4.9 kernel
  echo "#include <linux/msm_vidc_v4l2.h>" | tee -a $OUTPUT_DIR/linux-headers/include/linux/{v4l2-controls,videodev2}.h
}

# Run build_kernel in container
docker exec -u $(id -nu) -e KBUILD_BUILD_TIMESTAMP $CONTAINER_ID bash -c "set -e; export DEFCONFIG=$DEFCONFIG DIR=$DIR TOOLS=$TOOLS TMP_DIR=$TMP_DIR OUTPUT_DIR=$OUTPUT_DIR BOOT_IMG=$BOOT_IMG; $(declare -f build_kernel); build_kernel"
