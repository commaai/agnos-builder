#!/bin/bash -e
# Like uv sync in Dockerfile.agnos, but not every package has a wheel for musl. Ours are in /tmp/agnos/wheels

cd /tmp/agnos/uv
export UV_NO_CACHE=1 UV_PROJECT_ENVIRONMENT=/usr/local/venv
uv venv $UV_PROJECT_ENVIRONMENT --seed --python-preference only-system --python=3.12

skip=()
for package in openpilot msgq-ipc opendbc pandacan rednose teleoprtc tinygrad $(ls /tmp/agnos/wheels | sed 's/-.*//'); do
  skip+=(--no-install-package $package)
done
uv sync --frozen --inexact --compile-bytecode "${skip[@]}"
uv pip install --python $UV_PROJECT_ENVIRONMENT --no-deps --compile-bytecode /tmp/agnos/wheels/*.whl

# nothing for glibc
! scanelf -RqF '%i %n %F' $UV_PROJECT_ENVIRONMENT | grep -E 'ld-linux|libc\.so\.6'
