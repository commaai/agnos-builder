#!/usr/bin/env bash
set -e

# Builds the mainline kernel to output/mainline/. AGNOS doesn't ship it yet, see README.md

export DEFCONFIG=comma_defconfig
export DTBS="sdm845-comma-mici sdm845-comma-tizi"
export CMDLINE="console=ttyMSM0,115200n8 isolcpus=6,7 quiet loglevel=3 earlycon firmware_class.path=/firmware/image net.ifnames=0 reboot=warm fw_devlink.sync_state=timeout"

export DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." >/dev/null && pwd)"
export SRC_DIR=$DIR/build/linux
export OUT_DIR=$DIR/build/kernel-out
export OUTPUT_DIR=$DIR/output/mainline
export CCACHE_DIR=${CCACHE_DIR:-$HOME/.cache/agnos-ccache}  # shared by all checkouts
cd $DIR

# --checkout: .gitmodules has update = none, so that only this script downloads it
git submodule update --init --checkout --depth 1 kernel/linux

# The kernel source with our patches and files added, regenerated only when one of them changes.
# Objects live in $OUT_DIR, so a regenerated source tree still builds incrementally.
SOURCE_ID=$(cat <(git -C kernel/linux rev-parse HEAD) kernel/patches/*.patch kernel/dts/* kernel/configs/* | sha256sum)
if [ "$(cat $SRC_DIR/.agnos-source 2>/dev/null)" != "$SOURCE_ID" ]; then
  echo "Preparing kernel source"
  rm -rf $SRC_DIR
  mkdir -p $SRC_DIR
  git -C kernel/linux archive HEAD | tar -xm -C $SRC_DIR  # -m: or objects of a dropped patch look up to date
  git -C $SRC_DIR init -q
  git -C $SRC_DIR apply --whitespace=error $DIR/kernel/patches/*.patch
  cp kernel/dts/* $SRC_DIR/arch/arm64/boot/dts/qcom/
  cp kernel/configs/$DEFCONFIG $SRC_DIR/arch/arm64/configs/
  echo "$SOURCE_ID" > $SRC_DIR/.agnos-source
fi

# Reproducible: timestamp the build with the kernel pin's commit date
export KBUILD_BUILD_TIMESTAMP="$(git -C kernel/linux log -1 --format=%cd)"

echo "Building agnos-kernel-builder docker image"
export DOCKER_BUILDKIT=1
docker build -t agnos-kernel-builder - < kernel/Dockerfile

build_kernel() {
  export ARCH=arm64
  if [ "$(uname -m)" != "aarch64" ]; then
    export CROSS_COMPILE=aarch64-linux-gnu-
  fi
  export PATH="/usr/lib/ccache:$PATH"  # ccache for the host and the target compiler
  export KBUILD_BUILD_USER=comma
  export KBUILD_BUILD_HOST=agnos
  export LOCALVERSION=-agnos
  local make=(make -C $SRC_DIR O=$OUT_DIR)
  local dtbs=$(for d in $DTBS; do echo qcom/$d.dtb; done)

  "${make[@]}" $DEFCONFIG
  "${make[@]}" -j$(nproc) Image modules $dtbs

  # The bootloader picks the appended DTB whose qcom,board-id matches the device
  local boot=$DIR/build/mainline-boot
  local image=$OUT_DIR/arch/arm64/boot/Image
  mkdir -p $boot $OUTPUT_DIR
  python3 -c "import os, struct, sys; sys.stdout.buffer.write(b'UNCOMPRESSED_IMG' + struct.pack('<I', os.path.getsize(sys.argv[1])))" $image > $boot/Image-dtb
  (cat $image; cd $OUT_DIR/arch/arm64/boot/dts && cat $dtbs) >> $boot/Image-dtb

  python3 $DIR/tools/mkbootimg \
    --kernel $boot/Image-dtb \
    --ramdisk /dev/null \
    --cmdline "$CMDLINE" \
    --pagesize 4096 \
    --base 0x80000000 \
    --kernel_offset 0x8000 \
    --ramdisk_offset 0x8000 \
    --tags_offset 0x100 \
    --output $boot/boot.img.nonsecure

  # le signing
  openssl dgst -sha256 -binary $boot/boot.img.nonsecure > $boot/boot.img.sha256
  openssl pkeyutl -sign -in $boot/boot.img.sha256 -inkey $DIR/vble-qti.key -out $boot/boot.img.sig -pkeyopt digest:sha256 -pkeyopt rsa_padding_mode:pkcs1
  dd if=/dev/zero of=$boot/boot.img.sig.padded bs=2048 count=1 status=none
  dd if=$boot/boot.img.sig of=$boot/boot.img.sig.padded conv=notrunc status=none
  cat $boot/boot.img.nonsecure $boot/boot.img.sig.padded > $OUTPUT_DIR/boot.img

  echo "-- Install kernel UAPI headers and modules --"
  rm -rf $OUTPUT_DIR/linux-headers $OUTPUT_DIR/kernel-modules
  "${make[@]}" headers_install INSTALL_HDR_PATH=$OUTPUT_DIR/linux-headers
  "${make[@]}" modules_install INSTALL_MOD_PATH=$OUTPUT_DIR/kernel-modules INSTALL_MOD_STRIP=1
  find $OUTPUT_DIR/kernel-modules -type l -name build -delete
}

mkdir -p $CCACHE_DIR
docker run --rm -u $(id -u):$(id -g) -v $DIR:$DIR -v $CCACHE_DIR:$CCACHE_DIR -w $DIR \
  -e CCACHE_DIR -e CCACHE_MAXSIZE -e CCACHE_BASEDIR=$DIR -e CCACHE_NOHASHDIR=1 -e CCACHE_COMPILERCHECK=content \
  -e DIR -e SRC_DIR -e OUT_DIR -e OUTPUT_DIR \
  -e DEFCONFIG -e DTBS -e CMDLINE -e KBUILD_BUILD_TIMESTAMP \
  agnos-kernel-builder bash -c "set -e; $(declare -f build_kernel); build_kernel"
