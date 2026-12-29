#!/bin/bash -e
# Like uv sync in Dockerfile.agnos, but not every package has a wheel for musl. Ours are in /tmp/agnos/wheels

cd /tmp/agnos/uv
export UV_NO_CACHE=1 UV_PROJECT_ENVIRONMENT=$XDG_DATA_HOME/venv
uv venv $UV_PROJECT_ENVIRONMENT --seed --python-preference only-system --python=3.12

skip=()
for package in openpilot msgq-ipc opendbc pandacan rednose teleoprtc tinygrad \
    comma-deps-{acados,capnproto,eigen,fastcapnp,ffmpeg,gcc-arm-none-eabi,git-lfs,imgui,json11,libusb,ncurses,raylib,zstd} \
    tinymesa libdatachannel-py matplotlib py-spy evdev spidev2; do
  skip+=(--no-install-package $package)
done
uv sync --frozen --inexact --compile-bytecode "${skip[@]}"
if ls /tmp/agnos/wheels/*.whl; then
  uv pip install --python $UV_PROJECT_ENVIRONMENT --no-deps --compile-bytecode /tmp/agnos/wheels/*.whl
fi
