#!/bin/bash -e

echo "Installing openpilot dependencies"

# Install necessary libs
apt-get update
apt-get install --no-install-recommends -yq \
    clang-20 \
    curl \
    libdrm-dev \
    libglib2.0-0t64 \
    make \
    pkg-config \
    wget

# From Ubuntu 24.04: openpilot needs Python 3.12, and 26.04 only has 3.14.
# 26.04's PortAudio doesn't work without a PulseAudio server.
cat > /etc/apt/sources.list.d/noble.sources <<EOF
Types: deb
URIs: http://ports.ubuntu.com/ubuntu-ports/
Suites: noble noble-updates noble-security
Components: main universe
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
EOF
cat > /etc/apt/preferences.d/noble <<EOF
Package: *
Pin: release n=noble
Pin-Priority: -1

Package: src:python3.12 src:portaudio19
Pin: release n=noble
Pin-Priority: 900
EOF
apt-get update
apt-get install --no-install-recommends -yq libportaudio2 python3.12-dev
