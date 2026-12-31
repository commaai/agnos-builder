#!/bin/bash -e

# Builds musl wheels for the packages in uv.lock that only have glibc ones on PyPI, into /wheels.
# Same sources and build scripts as those wheels.

export UV_NO_CACHE=1 UV_PYTHON=/usr/bin/python3.12 UV_EXCLUDE_NEWER=2026-12-29T00:00:00Z
export AUDITWHEEL_PLAT=musllinux_1_2_aarch64
export MAKEFLAGS="-j$(nproc)"
export CASADI_SETUP_CMAKE_ARGS=-DWITH_DEEPBIND=OFF  # musl doesn't have RTLD_DEEPBIND, only used for solver plugins

fetch() {  # dir, repo, commit
  git init -q "$1"
  git -C "$1" fetch -q --depth 1 "$2" "$3"
  git -C "$1" checkout -q FETCH_HEAD
}

# commaai/dependencies, the version's .postN is the number of commits
comma_deps() {  # commit, N, packages
  fetch "/tmp/deps$2" https://github.com/commaai/dependencies "$1"
  cd "/tmp/deps$2"
  python3 build_versions.py apply "$2" ./*/pyproject.toml
  # gcc 15 doesn't include this through other headers anymore
  sed -i 's/-std=c++11/& -include cstdint/' json11/build.sh
  # these follow a branch
  if [ "$2" = 105 ]; then
    sed -i 's/^X264_BRANCH=.*/X264_BRANCH=b35605ace3ddf7c1a5d67a2eb553f034aef41d55/' ffmpeg/build.sh
    fetch ffmpeg/nv-codec-headers-src https://github.com/FFmpeg/nv-codec-headers n12.2.72.0
    fetch ffmpeg/vulkan-headers-src https://github.com/KhronosGroup/Vulkan-Headers v1.4.309
  fi
  for p in "${@:3}"; do
    uv build --wheel --package "comma-deps-$p" --out-dir /wheels
  done
}

# The toolchain on PyPI is Arm's glibc build. Build its host tools from Arm's sources, the rest has no host code.
gcc_arm_none_eabi() {
  mkdir /tmp/arm && cd /tmp/arm
  curl -fsSLo src.tar.xz https://armkeil.blob.core.windows.net/developer/Files/downloads/gnu/13.2.rel1/srcrel/arm-gnu-toolchain-src-snapshot-13.2.rel1.tar.xz
  echo "1c8b6764ff9ebd49eea44495cb917a1e761783682d8db0095b43f6353d8f05fa  src.tar.xz" | sha256sum -c
  tar xf src.tar.xz arm-gnu-toolchain-src-snapshot-13.2.Rel1 binutils-gdb gmp mpfr mpc isl
  mv arm-gnu-toolchain-src-snapshot-13.2.Rel1 gcc
  ln -s ../gmp ../mpfr ../mpc ../isl gcc/

  # gmp's configure doesn't know C23. The flags are from the manifest in Arm's release
  export CC="gcc -std=gnu17" PATH="/tmp/arm/install/bin:$PATH"
  local flags=(--target=arm-none-eabi --prefix=/tmp/arm/install --with-sysroot=/tmp/arm/install/arm-none-eabi --disable-nls)
  mkdir -p build-binutils build-gcc install/arm-none-eabi/include
  (cd build-binutils && ../binutils-gdb/configure "${flags[@]}" --enable-initfini-array --enable-plugins --disable-gdb --disable-sim --disable-gprofng &&
    make && make install) > binutils.log 2>&1 || { tail -50 binutils.log; exit 1; }
  (cd build-gcc && ../gcc/configure "${flags[@]}" --disable-shared --disable-threads --disable-tls --enable-checking=release \
    --enable-languages=c --with-newlib --with-gnu-as --with-gnu-ld --with-headers=yes --with-native-system-header-dir=/include \
    --with-multilib-list=aprofile,rmprofile --without-zstd &&
    make all-gcc && make install-gcc) > gcc.log 2>&1 || { tail -50 gcc.log; exit 1; }
  unset CC

  comma_deps "$1" "$2"
  cd gcc-arm-none-eabi
  ./build.sh
  cd gcc_arm_none_eabi/toolchain
  find bin libexec arm-none-eabi/bin -type f -exec cp /tmp/arm/install/{} {} \; -exec strip {} +
  cd "/tmp/deps$2"
  uv build --wheel --package comma-deps-gcc-arm-none-eabi --out-dir /wheels
}

# same steps as its .github/workflows
tinymesa() {
  # Alpine only has the one for its newest LLVM
  fetch /tmp/llvm-spirv https://github.com/KhronosGroup/SPIRV-LLVM-Translator v20.1.0
  cmake -S /tmp/llvm-spirv -B /tmp/llvm-spirv/build -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/usr -DLLVM_DIR=/usr/lib/llvm20/lib/cmake/llvm
  cmake --build /tmp/llvm-spirv/build -j"$(nproc)" --target install

  fetch /tmp/tinymesa https://github.com/tinygrad/tinymesa 2d6cc117eea4f86e91bddbc5514b12920d04d0df
  cd /tmp/tinymesa
  fetch mesa https://gitlab.freedesktop.org/mesa/mesa.git 461196a1c827769168304ff3f5b36360f16618ca
  ./apply_patches.py mesa mesa-25.2.7
  PATH="/usr/lib/llvm20/bin:$PATH" meson setup mesa/build mesa -Db_staticpic=true -Dgallium-drivers=llvmpipe -Dplatforms="[]" -Dglx=disabled \
    -Dvulkan-drivers=swrast,nouveau,freedreno -Dopengl=false -Degl=disabled -Dgbm=disabled -Dvideo-codecs="[]"
  meson compile -C mesa/build tinymesa tinymesa_cpu
  ./build_wheel.py --tag v2 --platform "$AUDITWHEEL_PLAT" mesa-25.2.7 mesa/build/src/tinymesa/libtinymesa*.so
  cp dist/*.whl /wheels/
}

libdatachannel() {
  fetch /tmp/libdatachannel-py https://github.com/shiguredo/libdatachannel-py 7f9a3b82fe71bb9c8a4730724a7e2d5b9daab1a1
  uv build --wheel /tmp/libdatachannel-py --out-dir /wheels
}

mkdir -p /wheels
"$@"
