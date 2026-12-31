#!/bin/bash -e

# Debian's Linux port of AOSP adbd, like ../build_adbd.sh. Alpine has no Android
# libraries, so those are built here too and linked statically.
mkdir -p /tmp/adbd-build
cd /tmp/adbd-build
url=https://deb.debian.org/debian/pool/main/a/android-platform-tools
curl -fsSLO "$url/android-platform-tools_34.0.5.orig.tar.xz"
curl -fsSLO "$url/android-platform-tools_34.0.5-12.debian.tar.xz"
curl -fsSLO "https://github.com/nmeum/android-tools/releases/download/35.0.2/android-tools-35.0.2.tar.xz"
echo '4893f6a85b205f1df2c35cde5d6ca3bedd5e9f19afdb3b5ac781e647aa2243f4  android-platform-tools_34.0.5.orig.tar.xz
3cc7d24e24c6b38f641f4ab13742ba86506aa6f15ce920c159c4ef8a1eefd722  android-platform-tools_34.0.5-12.debian.tar.xz
d2c3222280315f36d8bfa5c02d7632b47e365bfe2e77e99a3564fb6576f04097  android-tools-35.0.2.tar.xz' | sha256sum -c
tar -xf android-platform-tools_34.0.5.orig.tar.xz --strip-components=1
tar -xf android-platform-tools_34.0.5-12.debian.tar.xz
tar -xf android-tools-35.0.2.tar.xz --strip-components=2 android-tools-35.0.2/vendor/boringssl
while read -r patch; do
  patch -p1 < "debian/patches/$patch"
done < debian/patches/series
patch -p1 < /tmp/agnos/adbd-linux.patch
# no Android apps to debug, and this is all that needs protobuf's 4 MB of libraries
sed -i 's/^#if !defined(__ANDROID_RECOVERY__)/#if 0/' packages/modules/adb/daemon/jdwp_service.cpp

# runit doesn't wait for a ready message
mkdir -p stub/systemd
echo 'static inline int sd_notify(int, const char *) { return 0; }' > stub/systemd/sd-daemon.h
# not in musl
cat > stub/resolv.h <<'EOF'
#include <string.h>
#include <openssl/base64.h>
static inline int b64_pton(const char *in, uint8_t *out, size_t size) {
  size_t len;
  return EVP_DecodeBase64(out, &len, size, (const uint8_t *)in, strlen(in)) ? len : -1;
}
EOF

mkdir -p debian/out/system
cmake -S boringssl -B boringssl/build -G Ninja -DCMAKE_BUILD_TYPE=MinSizeRel -DBUILD_TESTING=OFF
ninja -C boringssl/build crypto ssl
(cd packages/modules/adb/proto && protoc --cpp_out=lite:. ./*.proto)

export PLATFORM_TOOLS_VERSION=34.0.5 DEB_VERSION=34.0.5-12
export CC=clang CXX=clang++
export CFLAGS='-Os -fPIC -ffunction-sections -fdata-sections'
export CXXFLAGS="$CFLAGS -std=gnu++20"
export CPPFLAGS='-DNDEBUG -UDEBUG -DANDROID_HOST_MUSL -D_LARGEFILE64_SOURCE -fno-exceptions -fno-strict-aliasing -Istub -Iboringssl/include'
for lib in liblog libbase libcutils libadb libcrypto_utils; do
  make -j"$(nproc)" -f debian/system/$lib.mk
done
# Debian makes shared libraries of these
rm debian/out/system/*.so*
ar rcs debian/out/system/liblog.a system/logging/liblog/*.o
ar rcs debian/out/system/libbase.a system/libbase/*.o external/fmtlib/src/*.o
ar rcs debian/out/system/libcutils.a system/core/libcutils/*.o
sed -i '/-lsystemd/d; /-rpath/d; s/-lprotobuf/-lprotobuf-lite/' debian/system/adbd.mk
export LDFLAGS='-fuse-ld=lld -Lboringssl/build -Wl,--gc-sections -Wl,--as-needed -Wl,-z,relro,-z,now'
make -j"$(nproc)" -f debian/system/adbd.mk
install -D -m 755 debian/out/system/adbd /tmp/agnos/adbd
strip /tmp/agnos/adbd
