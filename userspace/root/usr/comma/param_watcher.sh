#!/bin/bash
# Turns ssh and adb on and off with openpilot's params

GADGET=/config/usb_gadget/g1

function set_ssh {
  if [ "$1" = 1 ]; then
    sv up ssh
  else
    stop ssh
  fi
}

function set_adb {
  if [ "$1" = 1 ]; then
    setup_gadget
    # setup_gadget unbinds the gadget if it's already bound, and adbd only binds it when it starts
    sv restart adbd
  else
    # adbd binds the gadget as long as it runs
    stop adbd || return
    [ -z "$(cat $GADGET/UDC 2> /dev/null)" ] || echo "" > $GADGET/UDC
  fi
}

# stop <service>
function stop {
  # sv doesn't know about one whose runsv died, but it's still in the cgroup. ssh sessions aren't
  sv force-stop "$1" && /usr/comma/services.sh finish "$1"
}

function setup_gadget {
  mountpoint -q /config || mount -t configfs none /config
  mkdir -p $GADGET/{strings/0x409,configs/c.1/strings/0x409,functions/{ncm.0,ffs.adb}}
  cd $GADGET

  echo 0x04D8 > idVendor
  echo 0x1234 > idProduct
  sed -e 's/^.*androidboot.serialno=//' -e 's/ .*$//' /proc/cmdline > strings/0x409/serialnumber
  echo "comma.ai" > strings/0x409/manufacturer
  echo "Linux USB Gadget" > strings/0x409/product
  echo 250 > configs/c.1/MaxPower
  echo "NCM+ADB" > configs/c.1/strings/0x409/configuration

  mkdir -p /dev/usb-ffs/adb
  mountpoint -q /dev/usb-ffs/adb || mount -t functionfs adb /dev/usb-ffs/adb

  rm -f configs/c.1/{ncm.0,ffs.adb}
  ln -s functions/{ncm.0,ffs.adb} configs/c.1/
}

# watch <param> <function> <service>
# params are replaced, not written to, and their directory is a link that can move, so look at them instead of using inotify
function watch {
  local value state last=unset
  while true; do
    value=0
    { read -r value < "/data/params/d/$1"; } 2> /dev/null
    # also if it's on and the service isn't
    state=
    { read -r state < "/run/service/$3/supervise/stat"; } 2> /dev/null
    # nothing to do if only this was restarted, and set_adb would unplug USB
    [ "$last$value$state" = unset1run ] && last=1
    if [ "$value" != "$last" ] || [ "$value$state" = 1down ]; then
      echo "$1 is $value"
      # a failed one can still have done something, so whatever comes next is a change
      "$2" "$value" && last=$value || last=failed
    fi
    sleep 1
  done
}

watch SshEnabled set_ssh ssh &
watch AdbEnabled set_adb adbd &
wait -n
