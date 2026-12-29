#!/bin/bash -e

# The same adbd as ../build_adbd.sh. Void has no Android libraries or BoringSSL, so they're built here and linked statically.
src=/tmp/adbd-build
mkdir -p $src/boringssl
cd $src
fetch() { curl -fsSL "https://snapshot.debian.org/archive/debian/20261215T000000Z/pool/main/a/$2" -o "$3"; echo "$1  $3" | sha256sum -c; }
ssl=android-platform-external-boringssl/android-platform-external-boringssl_14.0.0+r45
adb=android-platform-tools/android-platform-tools_34.0.5
fetch f9223e8c15ad5d9e3f1cd50861f4c272658864661e2332bea5d60952aa0930cd $ssl.orig.tar.xz ssl.tar.xz
fetch 0bb13a522d73ed6f71d54f02c2b3ac421e47c85b505b5e17e73fcdbdded52731 $ssl-3.debian.tar.xz ssl.debian.tar.xz
fetch 4893f6a85b205f1df2c35cde5d6ca3bedd5e9f19afdb3b5ac781e647aa2243f4 $adb.orig.tar.xz adb.tar.xz
fetch 3cc7d24e24c6b38f641f4ab13742ba86506aa6f15ce920c159c4ef8a1eefd722 $adb-12.debian.tar.xz adb.debian.tar.xz
tar -xf ssl.tar.xz -C boringssl --strip-components=1
tar -xf ssl.debian.tar.xz -C boringssl
tar -xf adb.tar.xz --strip-components=1
tar -xf adb.debian.tar.xz
while read -r patch; do
  patch -p1 < "debian/patches/$patch"
done < debian/patches/series
patch -p1 < /tmp/agnos/adbd-linux.patch

out=$src/debian/out/system
mkdir -p $out include/systemd
# runit has no readiness notification
echo 'static inline int sd_notify(int, const char *) { return 0; }' > include/systemd/sd-daemon.h
(cd packages/modules/adb/proto && protoc --cpp_out=. ./*.proto)

export DEB_HOST_ARCH=arm64 PLATFORM_TOOLS_VERSION=34.0.5 DEB_VERSION=34.0.5-12
export CC=clang CXX=clang++
export CFLAGS='-Os -fPIC -ffunction-sections -fdata-sections'
export CXXFLAGS="$CFLAGS -std=gnu++20"
export CPPFLAGS="-DNDEBUG -UDEBUG -fno-exceptions -fno-strict-aliasing -I$src/include -I$src/boringssl/src/include"

# Debian's makefiles make shared libraries, this turns their objects into static ones
static_lib() {
  local makefile=$1 name; shift
  name=$(basename "$makefile" .mk)
  make -j"$(nproc)" -f "$makefile" build
  ar -rcs "$out/$name.a" $(find "$@" -name '*.o')
  find "$@" -name '*.o' -delete
}
(cd boringssl && static_lib debian/libcrypto.mk . && static_lib debian/libssl.mk .)
static_lib debian/system/liblog.mk system/logging
static_lib debian/system/libbase.mk system/libbase external/fmtlib
static_lib debian/system/libcutils.mk system/core/libcutils
rm $out/*.so*

export LDFLAGS='-Wl,--gc-sections -Wl,-z,relro,-z,now -Wl,--start-group'
make -j"$(nproc)" -f debian/system/libadb.mk
make -j"$(nproc)" -f debian/system/libcrypto_utils.mk
sed -i '/-lsystemd/d; /rpath/d' debian/system/adbd.mk
make -j"$(nproc)" -f debian/system/adbd.mk
install -D -m 755 $out/adbd /tmp/agnos/adbd
llvm-strip /tmp/agnos/adbd
