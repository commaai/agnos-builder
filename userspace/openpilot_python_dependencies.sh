#!/bin/bash -e

echo "installing uv..."

export XDG_DATA_HOME="/usr/local"
export UV_INSTALL_DIR="/usr/local/bin"
export UV_PYTHON_INSTALL_DIR="/usr/local/uv/python"
export UV_NO_CACHE=1
export PATH="/usr/local/bin:$PATH"

curl -LsSf https://astral.sh/uv/install.sh | sh

PYTHON_VERSION="3.12"

# Ubuntu 26.04 ships Python 3.14 as system python3; use uv's standalone managed Python 3.12
# so openpilot's uv.lock (requires-python >=3.12.3,<3.13) stays fully compatible.
uv venv "$XDG_DATA_HOME/venv" --seed --python-preference only-managed --python="$PYTHON_VERSION"
chmod -R a+rX "$UV_PYTHON_INSTALL_DIR" "$XDG_DATA_HOME/venv"
