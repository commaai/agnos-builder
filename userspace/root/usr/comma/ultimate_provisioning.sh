#!/bin/bash
# setup for the ultimate provisioning (UP) board

# at 1.2 GHz the gold cores run ~17 C cooler under full CAN load, same CAN throughput
if [ -w /sys/devices/system/cpu/cpufreq/policy4/scaling_max_freq ]; then
  echo 1209600 > /sys/devices/system/cpu/cpufreq/policy4/scaling_max_freq
fi

tlmm_gpio_base() {
  local chip label
  for chip in /sys/class/gpio/gpiochip*; do
    [ -r "$chip/label" ] || continue
    label=$(< "$chip/label")
    case "$label" in
      *3400000.pinctrl*|*tlmm*)
        cat "$chip/base"
        return 0
        ;;
    esac
  done
  return 1
}

BASE=$(tlmm_gpio_base) || exit 0
PIN=$((BASE + 134))

# the USB7002 hub leaves reset at power-on, before the host's SuperSpeed port is up, and on about
# half the boots only its USB 2.0 half enumerates, so there's no eth0. reset the hub until eth0 shows up
HUB_RST="/sys/class/gpio/gpio${PIN}"
[ -d "$HUB_RST" ] || echo "$PIN" > /sys/class/gpio/export
chgrp -f gpio "$HUB_RST" "$HUB_RST/active_low" "$HUB_RST/direction" "$HUB_RST/edge" "$HUB_RST/value"
chmod -f 770 "$HUB_RST" "$HUB_RST/active_low" "$HUB_RST/direction" "$HUB_RST/edge" "$HUB_RST/value"
for i in {1..5}; do
  for j in {1..100}; do
    [ -e /sys/class/net/eth0 ] && exit 0
    sleep 0.1
  done
  echo "no eth0, resetting the USB hub"
  echo high > "$HUB_RST/direction"
  sleep 0.2
  echo 0 > "$HUB_RST/value"
done
