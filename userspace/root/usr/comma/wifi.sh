#!/bin/bash
# Bring up the Wi-Fi stack. The Wi-Fi firmware runs on the modem subsystem,
# so this boots the modem and runs qcom_wifi, which gives it what it needs.
#
# Each step runs in its own background job, so a subsystem that hangs
# while booting doesn't block the others.

# Boot a subsystem in the background, logging when it's up
boot() {
  local name=$1 node=$2
  (
    echo "$name: booting"
    echo 1 > "$node" && echo "$name: booted" || echo "$name: boot failed"
  ) &
}

boot ipa /dev/ipa
boot wlan /sys/kernel/boot_wlan/boot_wlan

# Opening /dev/subsys_modem boots the modem, and the kernel shuts it down
# when the last reference is released, so hold it open for good.
# https://github.com/commaai/agnos-kernel-sdm845/blob/8b0e4d289b246a5cc1b0484b25a3f9f8d4772544/drivers/soc/qcom/subsystem_restart.c#L1215-L1251
echo "modem: booting"
exec 3< /dev/subsys_modem || exit
echo "modem: booted"
exec sleep infinity
