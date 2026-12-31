#!/bin/bash -e
# The rootfs can't be written. This makes /usr, /etc and /opt writable until the next reboot, to install or try something:
# changes go to /data/tmp, which is wiped on boot

for d in usr etc opt; do
  if ! grep -q "^overlay /$d " /proc/mounts; then
    # the merged directory gets this one's owner and mode
    install -d -o 0 -g 0 -m 755 /data/tmp/rootfs/$d /data/tmp/rootfs/$d.work
    mount -t overlay overlay -o lowerdir=/$d,upperdir=/data/tmp/rootfs/$d,workdir=/data/tmp/rootfs/$d.work /$d
  fi
done
