#!/bin/bash
# set_adb.sh <0|1>

setup() {
  # Check if /config is already mounted
  if ! mountpoint -q /config; then
    sudo mount -t configfs none /config
  else
    echo "/config is already mounted."
  fi

  # Create USB gadget directory structure
  sudo mkdir -p /config/usb_gadget/g1
  cd /config/usb_gadget/g1
  sudo mkdir -p strings/0x409
  sudo mkdir -p configs/c.1/strings/0x409
  sudo mkdir -p functions/ncm.0

  # Set Vendor and Product ID
  echo 0x04D8 | sudo tee idVendor
  echo 0x1234 | sudo tee idProduct

  # Set strings
  echo "$(cat /proc/cmdline | sed -e 's/^.*androidboot.serialno=//' -e 's/ .*$//')" | sudo tee strings/0x409/serialnumber
  echo "comma.ai" | sudo tee strings/0x409/manufacturer
  echo "Linux USB Gadget" | sudo tee strings/0x409/product
  echo 250 | sudo tee configs/c.1/MaxPower

  # Create ADB function
  sudo mkdir -p functions/ffs.adb
  sudo mkdir -p /dev/usb-ffs/adb
  if ! mountpoint -q /dev/usb-ffs/adb; then
    sudo mount -t functionfs adb /dev/usb-ffs/adb
  else
    echo "/dev/usb-ffs/adb is already mounted"
  fi

  # Link both functions to configuration
  echo "NCM+ADB" | sudo tee configs/c.1/strings/0x409/configuration
  sudo rm -f configs/c.1/ncm.0
  sudo rm -f configs/c.1/ffs.adb
  sudo ln -s functions/ncm.0 configs/c.1/
  sudo ln -s functions/ffs.adb configs/c.1/
}

stop() {
  if [ -d "/config/usb_gadget/g1" ] && [ -n "$(cat /config/usb_gadget/g1/UDC)" ]; then
    cd /config/usb_gadget/g1
    echo "" | sudo tee UDC
  fi
}

if [ "$1" == "1" ]; then
  echo "Enabling ADB"

  setup
  # setup unbinds the gadget if it's already bound, and adbd only binds it when it starts
  sv restart adbd
else
  echo "Disabling ADB"

  # adbd binds the gadget as long as it runs. sv doesn't know about one whose runsv died, but it's still in the cgroup
  sv force-stop adbd && cd /etc/sv/adbd && /usr/comma/sv_finish.sh && stop
fi
