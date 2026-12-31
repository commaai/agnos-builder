#!/bin/sh -e
# Alpine's own musl package plus musl-*.patch

APORTS_COMMIT=23591324c1a3658d08c79dbf8ddda4dec89627a4  # v3.25.1

apk add --no-cache alpine-sdk
git init -q /tmp/aports
cd /tmp/aports
git fetch -q --depth 1 --filter=blob:none https://gitlab.alpinelinux.org/alpine/aports.git $APORTS_COMMIT
git sparse-checkout set main/musl
git checkout -q FETCH_HEAD
cd main/musl
cp /tmp/agnos/musl-*.patch .
sed -i 's/^\tldconfig$/\tmusl-prefer-ipv4.patch\n\tmusl-sched.patch\n\tmusl-stdio-write.patch\n&/' APKBUILD
abuild-keygen -an
cp ~/.config/abuild/*.pub /etc/apk/keys
abuild -F checksum
REPODEST=/tmp/packages abuild -F -r
cp /tmp/packages/main/aarch64/musl-1*.apk /tmp/agnos/musl.apk
