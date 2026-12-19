#!/usr/bin/env bash
set -eo pipefail

UBUNTU_BASE_URL="https://cdimage.ubuntu.com/ubuntu-base/releases/26.04/release/"
UBUNTU_FILE="ubuntu-base-26.04.1-base-arm64.tar.gz"
UBUNTU_FILE_CHECKSUM="5a1906794ced63a71a8119c3f211ef5f0bbe0a243001b4bbd41fdf80c5b219fd"
ROOTFS_IMAGE_SIZE="${ROOTFS_IMAGE_SIZE:-3584M}"

# Make sure we're in the correct spot
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null && pwd)"
cd "$DIR"

BUILD_DIR="$DIR/build"
OUTPUT_DIR="$DIR/output"

OUT_IMAGE="$OUTPUT_DIR/system.img"

# Ensure kernel headers and modules tarballs have been built first
if [ ! -f "$OUTPUT_DIR/linux-headers.tar.gz" ] || [ ! -f "$OUTPUT_DIR/modules.tar.gz" ]; then
  echo "Missing kernel build outputs in $OUTPUT_DIR (expected linux-headers.tar.gz and modules.tar.gz)."
  echo "Run ./build_kernel.sh first."
  exit 1
fi

# Create temp dir if non-existent
mkdir -p "$BUILD_DIR" "$OUTPUT_DIR"

# Download Ubuntu Base if not done already
if [ ! -f "$UBUNTU_FILE" ]; then
  echo -e "Downloading Ubuntu Base: $UBUNTU_FILE"
  if ! curl -C - -o "$UBUNTU_FILE" "${UBUNTU_BASE_URL}${UBUNTU_FILE}" --silent --remote-time --fail; then
    echo "Download failed, please check Ubuntu releases: $UBUNTU_BASE_URL"
    exit 1
  fi
fi

# Check SHA256 sum
if command -v sha256sum >/dev/null 2>&1; then
  ACTUAL_SHA="$(sha256sum "$UBUNTU_FILE" | awk '{print $1}')"
else
  ACTUAL_SHA="$(shasum -a 256 "$UBUNTU_FILE" | awk '{print $1}')"
fi
if [ "$ACTUAL_SHA" != "$UBUNTU_FILE_CHECKSUM" ]; then
  echo "Checksum mismatch, please check Ubuntu releases: $UBUNTU_BASE_URL"
  exit 1
fi

# Setup qemu multiarch, not needed for remote arm64 builds
if [ "$(uname -m)" = "x86_64" ] && [ -z "$NS" ]; then
  echo "Registering emulator"
  docker run --rm --privileged tonistiigi/binfmt --install all
fi

# Ensure every git symlink (mode 120000) under userspace/root is either a real
# symlink on disk or explicitly restored in Dockerfile.agnos (Windows core.symlinks=false).
if command -v git >/dev/null 2>&1 && [ -d "$DIR/.git" ]; then
  while read -r mode _ _ relpath; do
    [ "$mode" = "120000" ] || continue
    if [ ! -L "$DIR/$relpath" ]; then
      rootfs_path="/${relpath#userspace/root/}"
      if ! grep -Fq "\"${rootfs_path}:" "$DIR/Dockerfile.agnos"; then
        echo "ERROR: $relpath is a git symlink checked out as a regular file and not listed in Dockerfile.agnos."
        echo "Enable git symlinks (git config core.symlinks true && git checkout -- .) or add $rootfs_path to Dockerfile.agnos."
        exit 1
      fi
    fi
  done < <(git -C "$DIR" ls-files -s userspace/root)
fi

# Check agnos-builder Dockerfile
export DOCKER_BUILDKIT=1
docker buildx build -f Dockerfile.agnos --check "$DIR"

# Build the system image in docker, only the sparse image is exported
echo "Building system image (size: $ROOTFS_IMAGE_SIZE)"
BUILD="docker buildx build --output type=local,dest=$BUILD_DIR/image"
if [ -n "$NS" ]; then
  if ! command -v zstd &> /dev/null; then
    echo "zstd missing, please install it"
    exit 1
  fi
  BUILD="nsc build --region ${NS_REGION:-us} --output-local $BUILD_DIR/image --build-arg ZSTD=1"
fi
GIT_HASH=${GIT_HASH:-$(git --git-dir="$DIR/.git" rev-parse HEAD)}
rm -rf "$BUILD_DIR/image"
$BUILD -f Dockerfile.agnos "$DIR" --platform=linux/arm64 \
  --build-arg UBUNTU_BASE_IMAGE="$UBUNTU_FILE" \
  --build-arg ROOTFS_IMAGE_SIZE="$ROOTFS_IMAGE_SIZE" \
  --build-arg GIT_HASH="$GIT_HASH" \
  --build-arg BUILD_DATETIME="$(date '+%Y-%m-%dT%H:%M:%S')"
if [ -f "$BUILD_DIR/image/system.img.zst" ]; then
  zstd -q -d -f "$BUILD_DIR/image/system.img.zst" -o "$OUT_IMAGE"
else
  mv "$BUILD_DIR/image/system.img" "$OUT_IMAGE"
fi
rm -rf "$BUILD_DIR/image"

echo "Done!"
