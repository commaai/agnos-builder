#!/bin/bash

# ******************************************************************************************
# boot.sh: a single script to boot comma devices. the boot.sh philosophy:
# > booting is effectively kernel -> boot.sh -> app (e.g. openpilot). boot.sh should be able
#   to function as an init directly without a traditional init system like systemd.
# > for speed, each init function starts immediately and runs in the background
# > for locality, each init function manages its own dependencies
# > no late handling. the state once boot.sh is done is the state the system will remain in,
#   with specific exceptions, such as USB devices the user may hotplug.
# > fail loudly. nothing is optional and any failure results in a failed exit code
# > failures should be contained and have defined error states. a single failed mount or 
#   subsystem boot does not hang the whole process or impact the rest of the system
# ******************************************************************************************

# boot.service's systemd timeout has to stay above this
INIT_TIMEOUT=120
PARTITION_TIMEOUT=5
# above PARTITION_TIMEOUT, a mount still has to find its partition and maybe format it
MOUNT_TIMEOUT=10
SOUND_TIMEOUT=20
# a DSP comes up in ~0.2s
SUBSYS_TIMEOUT=10

PIDS=()

# run_init <function>
# runs the function in the background, reporting how it went. it stops at its first failure,
# unless it opts out with set +e. a stuck open can't be killed
# and timeout would wait on it, so this gives up on reading its status instead
function run_init {
  local name=$1
  (
    start=${EPOCHREALTIME/./}
    if ! read -r -t "$INIT_TIMEOUT" ret < <((set -e; "$name") >&2; echo $?); then
      echo -e "\e[31m$name timed out\e[0m"
      exit 1
    fi
    ms=$(( (${EPOCHREALTIME/./} - start) / 1000 ))
    printf -v took '%d.%02ds' $(( ms / 1000 )) $(( ms % 1000 / 10 ))
    if [ "$ret" != 0 ]; then
      echo -e "\e[31m$name failed in $took\e[0m"
      exit 1
    fi
    echo -e "\e[32m$name done in $took\e[0m"
  ) & PIDS+=($!)
}

# part_dev <partition>
# prints the partition's device. it's found through sysfs so this doesn't wait for udev's links
function part_dev {
  local uevent start=$SECONDS
  until uevent=$(grep -lx "PARTNAME=$1" /sys/class/block/sd*/uevent 2>/dev/null); do
    (( SECONDS - start < PARTITION_TIMEOUT )) || { echo "no partition $1" >&2; return 1; }
    sleep 0.1
  done
  uevent=${uevent%/uevent}
  echo "/dev/${uevent##*/}"
}

# mount_part <partition> <mount point> [mount options]
# partitions are mounted here, not in fstab: a mount from fstab waits for its device unit,
# and systemd only gets those from udev
function mount_part {
  local dev
  dev=$(part_dev "$1")
  mount "${@:3}" "$dev" "$2"
}

# wait_mount <mount point>
function wait_mount {
  local start=$SECONDS
  until mountpoint -q "$1"; do
    (( SECONDS - start < MOUNT_TIMEOUT )) || { echo "$1 not mounted"; return 1; }
    sleep 0.01
  done
}

# OTAs don't write these, so both slots use slot a's copy
function mount_dsp {
  mount_part dsp_a /dsp -o ro
}

function mount_firmware {
  mount_part modem_a /firmware -o ro
}

function mount_persist {
  mount_part persist /persist -o ro,discard,nosuid,nodev,noexec
}

function mount_data {
  mount_part userdata /data -o discard,noatime,nodiratime,nosuid,nodev
  # first, so comma.sh can still clean up /data if something below fails
  chown comma: /data
  rm -rf /data/tmp
  # the rootfs symlinks /etc paths to these
  mkdir -p /data/etc/netplan /data/etc/NetworkManager/system-connections /data/ssh /data/tmp
  touch /data/etc/timezone /data/etc/localtime
  chown comma: /data/ssh /data/tmp
}

function mount_cache {
  local opts=(-t ext4 -o relatime,data=ordered,noauto_da_alloc,discard,noexec,nodev,nosuid)
  if ! mount_part cache /cache "${opts[@]}"; then
    # it's blank on first boot, and it only holds debug logs, so format it whenever it won't mount
    mkfs.ext4 -F -q "$(part_dev cache)"
    mount_part cache /cache "${opts[@]}"
  fi
  chown comma: /cache
}

function mount_tmp {
  # openpilot's queues are in /dev/shm and its sockets in /tmp. at ~1 kB of memory per file,
  # something leaking files hits its memory limit before it takes the last inode
  mount -t tmpfs -o rw,nosuid,nodev,size=150M,nr_inodes=1M,mode=1777 tmpfs /tmp
  mount -o remount,nr_inodes=1M /dev/shm
}

function mount_var {
  mount -t tmpfs -o rw,nosuid,nodev,size=128M,mode=755 tmpfs /var
  mkdir /var/log
  mount -t tmpfs -o rw,nosuid,nodev,size=128M,mode=755 tmpfs /var/log
  # the rest of /var, enough for services and apt to be happy. systemd-tmpfiles-setup makes some of it too, but only
  # after this is done, and clients like openpilot's D-Bus connection use /var/run paths right away
  ln -s ../run /var/run
  ln -s ../run/lock /var/lock
  mkdir -p /var/{cache,lib/dpkg,spool/cron/atjobs}
  touch /var/lib/dpkg/{lock-frontend,status}
  mkdir -m 1777 /var/tmp
  mkdir -m 3777 /var/crash
  install -d -o comma -g comma -m 700 /var/tmp/xdg
  # the first units with a mount namespace all try to create this, and systemd before v257 fails the ones that lose the race
  mkdir -p /run/systemd/incoming
}

function mount_home {
  mount -t tmpfs -o rw,nosuid,nodev,size=100M,mode=1777 tmpfs /rwtmp
  mkdir /rwtmp/home_work /rwtmp/home_upper
  mount -t overlay overlay -o lowerdir=/usr/default/home,upperdir=/rwtmp/home_upper,workdir=/rwtmp/home_work /home
}

# wait_restart_levels
# a subsystem booted before these are set would take the whole SoC down if it crashes
function wait_restart_levels {
  local start=$SECONDS
  while true; do
    if grep -qvx RELATED /sys/bus/msm_subsys/devices/subsys*/restart_level; then
      : # at least one subsystem is not ready
    elif [ "$?" = 1 ]; then
      return 0
    fi
    # Read errors can be transient too; retry until the same deadline.
    (( SECONDS - start < PARTITION_TIMEOUT )) || { echo "restart levels not set"; return 1; }
    sleep 0.01
  done
}

# wait_subsys <name>
# a subsystem is up once the kernel marks it ONLINE, after its firmware is running and has
# reported in. subsystem_get() finishes in a kernel worker, so the boot_*dsp writes return before that
function wait_subsys {
  local d state start=$SECONDS
  for d in /sys/bus/msm_subsys/devices/subsys*; do
    [ "$(< "$d/name")" = "$1" ] && break
  done
  [ "$(< "$d/name")" = "$1" ] || { echo "no subsystem $1"; return 1; }
  until state=$(< "$d/state"); [ "$state" = ONLINE ]; do
    (( SECONDS - start < SUBSYS_TIMEOUT )) || { echo "$1 is $state"; return 1; }
    sleep 0.01
  done
}

function set_restart_levels {
  # don't restart whole SoC on subsystem crash
  echo related | tee /sys/bus/msm_subsys/devices/subsys*/restart_level > /dev/null
}

function start_venus {
  wait_mount /firmware
  until [ -e /dev/video33 ]; do
    sleep 0.01
  done
  # opening the node boots the venus encoder
  : < /dev/video33
}

function start_cdsp {
  wait_mount /firmware
  wait_restart_levels
  echo 1 > /sys/kernel/boot_cdsp/boot
  wait_subsys cdsp
}

function start_sound {
  wait_mount /firmware
  wait_restart_levels

  # TODO: is this debug flag needed?
  echo 1 > /sys/module/subsystem_restart/parameters/enable_debug
  echo 1 > /sys/kernel/boot_adsp/boot

  # the card registers long before the ADSP is up. it says ONLINE from then on, so only the ADSP's own state says it's up
  local start=$SECONDS
  until amixer -D hw:0 controls 2>/dev/null | grep -q "SEC_MI2S_RX Audio Mixer MultiMedia1"; do
    (( SECONDS - start < SOUND_TIMEOUT )) || { echo "sound card not ready"; return 1; }
    sleep 0.01
  done

  amixer -D hw:0 -q cset "name='SEC_MI2S_RX Audio Mixer MultiMedia1'" 1
  if grep -q mici /sys/firmware/devicetree/base/model; then
    amixer -D hw:0 -q cset "name='MultiMedia1 Mixer SEC_MI2S_TX'" 1
  else
    amixer -D hw:0 -q cset "name='MultiMedia1 Mixer TERT_MI2S_TX'" 1
    amixer -D hw:0 -q cset "name='TERT_MI2S_TX Channels'" Two
  fi

  # mici has no amp config, and starting Python to find that out is most of this job
  grep -q mici /sys/firmware/devicetree/base/model || /usr/local/venv/bin/python /usr/comma/sound/amplifier.py

  # sound is ready, let clients in. opening a PCM before the ADSP is up floods the console with errors
  wait_subsys adsp
  find /dev/snd -maxdepth 1 -type c -exec chgrp audio {} + -exec chmod 660 {} +
}

function set_firmware_timeout {
  # nothing in userspace provides firmware, a request for a missing one would wait 60s
  echo 1 > /sys/class/firmware/timeout
}

function set_sysctls {
  sysctl -q --system
}

function setup_network {
  ip link set lo up
  # the firewall goes up before anything can bring up another interface
  iptables-restore /etc/iptables/rules.v4
  ip6tables-restore /etc/iptables/rules.v6
}

function set_hostname {
  local serial
  serial=$(sed -e 's/^.*androidboot.serialno=//' -e 's/ .*$//' /proc/cmdline)
  echo "comma-$serial" > /proc/sys/kernel/hostname
}

function setup_devices {
  # all of these should be there, so a missing one fails boot and the command that hit it says which.
  # keep going so it doesn't take the rest with it, and fail at the end
  set +e
  local ret=0
  trap 'ret=1' ERR

  # qcom_wifi reads the EFS partitions by name. the others are for the updater, reset and hardware.h
  local efs=(modemst1 modemst2 fsc fsg)
  local parts=("${efs[@]}" persist ssd userdata {abl,aop,boot,devcfg,system,xbl,xbl_config}_{a,b})
  local pattern
  pattern="^PARTNAME=($(IFS='|'; echo "${parts[*]}"))\$"

  # the UFS LUNs might still be probing
  local found start=$SECONDS
  while mapfile -t found < <(grep -HE "$pattern" /sys/class/block/sd*/uevent); do
    (( ${#found[@]} < ${#parts[@]} && SECONDS - start < PARTITION_TIMEOUT )) || break
    sleep 0.01
  done
  if (( ${#found[@]} < ${#parts[@]} )); then
    echo "only found ${#found[@]} of ${#parts[@]} partitions"
    ret=1
  fi

  chgrp gpu /dev/adsprpc-smd /dev/ion /dev/kgsl-3d0 /dev/dri/{card,controlD,renderD}*
  # the 3X has no high speed UART
  local uart=()
  [ -e /dev/ttyHS0 ] && uart=(/dev/ttyHS*)
  # /sys/class/gpio is for provisioning, it exports its pins as comma
  chgrp gpio /dev/gpiochip0 /dev/i2c-* "${uart[@]}" /sys/class/gpio/{export,unexport}
  chgrp input /dev/input/{event,mouse}* /dev/input/mice
  chgrp video /dev/media* /dev/v4l-subdev* /dev/video*
  chgrp disk /dev/sd* /dev/sg*
  chgrp dialout /dev/ttyMSM*
  chmod 660 /dev/adsprpc-smd /dev/ion /dev/kgsl-3d0 /dev/dri/{card,controlD,renderD}* \
    /dev/gpiochip0 /dev/i2c-* "${uart[@]}" /sys/class/gpio/{export,unexport} \
    /dev/media* /dev/v4l-subdev* /dev/video* \
    /dev/sd* /dev/sg* \
    /dev/ttyMSM*
  chmod 666 /dev/input/{event,mouse}* /dev/input/mice /dev/fuse /dev/net/tun /dev/spidev*
  chmod 664 /dev/rfkill

  # not every display and LED is on every device
  local attr video_attrs=()
  for attr in /sys/class/backlight/panel0-backlight/{brightness,bl_power} \
      /sys/class/leds/led:{torch,switch}_2/brightness \
      /sys/devices/platform/soc/soc:qcom,dsi-display@0/max_brightness_percent; do
    [ -e "$attr" ] && video_attrs+=("$attr")
  done
  chgrp video "${video_attrs[@]}"
  chmod 664 "${video_attrs[@]}"

  mkdir -p /dev/disk/by-partlabel /dev/block/bootdevice/by-name /dev/input/by-path /dev/v4l/by-path

  local line path dev name
  for line in "${found[@]}"; do
    IFS== read -r path name <<< "$line"
    dev=${path%/uevent:PARTNAME}
    dev=${dev##*/}
    case " ${efs[*]} " in
      *" $name "*) ln -sf "../../../$dev" "/dev/block/bootdevice/by-name/$name" ;;
      *) ln -sf "../../$dev" "/dev/disk/by-partlabel/$name" ;;
    esac
  done

  # the touchscreen and cameras can enumerate in any order
  path=$(ls -d /sys/devices/platform/soc/894000.i2c/i2c-*/*/input/input*/event*)
  ln -sf "../${path##*/}" /dev/input/by-path/platform-894000.i2c-event
  path=$(ls -d /sys/devices/platform/soc/soc:qcom,cam-req-mgr/video4linux/video*)
  ln -sf "../../${path##*/}" /dev/v4l/by-path/platform-soc:qcom_cam-req-mgr-video-index0
  path=$(ls -d /sys/devices/platform/cam_sync/video4linux/video*)
  ln -sf "../../${path##*/}" /dev/v4l/by-path/platform-cam_sync-video-index0
  ln -sf ../../video33 /dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1

  return $ret
}

function setup_gpios {
  # a UP's TCAN driver owns some of these and nothing there uses them, it exports its own
  grep -q "ultimate provisioning" /sys/firmware/devicetree/base/model && return 0

  # keep going so one bad pin doesn't take the rest with it, and fail at the end
  set +e
  local ret=0
  trap 'ret=1' ERR

  local pins=(
    49   # SOM_ST_IO
    134  # ST_BOOT0
    50   # LTE_RST_N
    116  # LTE_PWRKEY
    124  # ST_RST_N
    34   # GPS_PWR_EN, not connected on mici but pigeond still drives it
    52   # LTE_BOOT
  )
  if grep -q mici /sys/firmware/devicetree/base/model; then
    pins+=(
      33   # GPS_SAFEBOOT_N
      32   # GPS_RST_N
    )
  elif grep -q tizi /sys/firmware/devicetree/base/model; then
    pins+=(1264) # POWER ALERT
  fi

  local p d nodes=()
  for p in "${pins[@]}"; do
    echo "$p" > /sys/class/gpio/export
    d=/sys/class/gpio/gpio$p
    nodes+=("$d" "$d"/{active_low,direction,edge,value})
  done
  chgrp -f gpio "${nodes[@]}"
  chmod -f 770 "${nodes[@]}"

  return $ret
}

run_init mount_dsp
run_init mount_firmware
run_init mount_persist
run_init mount_data
run_init mount_cache
run_init mount_tmp
run_init mount_var
run_init mount_home
run_init set_restart_levels
run_init start_venus
run_init start_cdsp
run_init start_sound
run_init set_firmware_timeout
run_init set_sysctls
run_init setup_network
run_init set_hostname
run_init setup_devices
run_init setup_gpios

RET=0
for pid in "${PIDS[@]}"; do
  wait "$pid" || RET=1
done
exit $RET
