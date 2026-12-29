#!/bin/sh -e
# prints packages.lock: what installing these into an empty rootfs takes. Void's container has no bash
repo=https://repo-default.voidlinux.org/current/aarch64
mkdir -p /lock/var/db/xbps
cp -r /var/db/xbps/keys /lock/var/db/xbps/
xbps-install -r /lock -C "$PWD/xbps.d" -i -R $repo -S >&2
xbps-install -r /lock -C "$PWD/xbps.d" -i -R $repo -n $(grep -hv '^#' "$@") > /tmp/plan
while read -r pkgver _ arch _; do
  echo "$(xbps-query -r /lock -C "$PWD/xbps.d" -i --repository=$repo -p filename-sha256 "$pkgver")  $pkgver.$arch.xbps"
done < /tmp/plan | sort -k2
