#!/usr/bin/env bash
set -e

# sudo apt install ncdu android-sdk-libsparse-utils erofs-utils (1.9 or newer)

simg2img output/system.img build/system.img
sudo fsck.erofs --path=/ --extract=build/agnos-rootfs --overwrite build/system.img
sudo ncdu build/agnos-rootfs/ || true
sudo rm -rf build/agnos-rootfs
