#!/bin/bash
# What has to run once per boot, but nothing waits for. The rest is in boot.sh

# boot fires thousands of uevents, each one would fork the helper
sleep 2
echo /usr/comma/uevent_helper.sh > /sys/kernel/uevent_helper
# catch up with what appeared after boot.sh's sweep
chmod 664 /dev/bus/usb/*/*
find /dev/input -maxdepth 1 -type c -exec chgrp input {} + -exec chmod 666 {} +

setpriv --reuid=comma --regid=comma --init-groups /usr/comma/debug.py &

# only on a UP: its TCAN4551s are in the devicetree
[ -e /sys/firmware/devicetree/base/soc/spi@880000/can@1 ] && /usr/comma/ultimate_provisioning.sh

# a service that exits is started again
exec sleep infinity
