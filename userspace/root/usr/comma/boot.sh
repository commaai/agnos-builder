#!/bin/bash

# ******************************************************************************************
# boot.sh: a single script to boot comma devices on mainline Linux v7.0 + Ubuntu 26.04.
# > each init function starts immediately and runs in the background
# > each init function manages its own dependencies
# > critical mounts fail loudly; mainline subsystem/driver bring-up is fail-safe and
#   non-blocking so a missing firmware or optional subsystem never hangs boot
# ******************************************************************************************

# boot.service's systemd timeout has to stay above this
INIT_TIMEOUT=120
PARTITION_TIMEOUT=5
# above PARTITION_TIMEOUT, a mount still has to find its partition and maybe format it
MOUNT_TIMEOUT=10
SOUND_TIMEOUT=5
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
# partitions are mounted here, not in fstab: a mount from fstab waits for its device unit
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

# tlmm_gpio_base
# Linux 6.x/7.0 uses dynamic GPIO bases (often 512+). Resolve the SDM845 TLMM chip
# (3400000.pinctrl) base dynamically so pin offsets never hit the wrong GPIO controller.
function tlmm_gpio_base {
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

# OTAs don't write these, so both slots use slot a's copy
function mount_dsp {
  mount_part dsp_a /dsp -o ro
}

function mount_firmware {
  mount_part modem_a /firmware -o ro
}

function mount_persist {
  mount_part persist /persist -o ro,nosuid,nodev,noexec
}

function mount_data {
  mount_part userdata /data -o discard,noatime,nodiratime,nosuid,nodev
  # first, so recovery/tools have ownership of /data; NEVER overwrite /data/openpilot or /data/params
  chown comma: /data
  rm -rf /data/tmp
  # the rootfs symlinks /etc paths to these, and /data/persist is served to the modem and DSPs
  # through /system/rfs
  mkdir -p /data/etc/netplan /data/etc/NetworkManager/system-connections /data/ssh /data/tmp \
    /data/persist/hlos_rfs/shared /data/persist/rfs/shared \
    /data/persist/rfs/msm/adsp /data/persist/rfs/msm/mpss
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
  systemd-tmpfiles --create /usr/comma/tmpfiles.conf
}

function mount_home {
  mount -t tmpfs -o rw,nosuid,nodev,size=100M,mode=1777 tmpfs /rwtmp
  mkdir /rwtmp/home_work /rwtmp/home_upper
  mount -t overlay overlay -o lowerdir=/usr/default/home,upperdir=/rwtmp/home_upper,workdir=/rwtmp/home_work /home
}

# start_subsystems
# Mainline Linux remoteproc & Qualcomm driver bring-up (replaces downstream msm_subsys).
# Loads modular drivers after /firmware is mounted, enables remoteproc crash recovery,
# and starts ADSP if offline (CDSP is disabled in DTS on mici). The modem remoteproc
# (4080000.remoteproc / mss) is intentionally left for wifi.sh + rmtfs -P -r -s after
# EFS/TFTP/PD-mapper are ready.
function start_subsystems {
  set +e
  wait_mount /firmware || return 0

  # Load mainline Qualcomm drivers cleanly (tolerate built-in or absent modules).
  # qcom_q6v5_mss and ath10k_snoc are loaded in wifi.sh after tqftpserv/pd-mapper/rmtfs are up.
  local mod
  for mod in qrtr qrtr_smd qrtr_tun qcom_rmtfs_mem \
             qcom_q6v5_pas \
             venus_core venus_dec venus_enc; do
    modprobe -q "$mod" 2>/dev/null || true
  done

  # Enable crash recovery on all registered remoteprocs so a DSP crash does not reboot the SoC.
  local rp name state
  shopt -s nullglob
  for rp in /sys/class/remoteproc/remoteproc*; do
    if [ -w "$rp/recovery" ]; then
      echo enabled > "$rp/recovery" 2>/dev/null || true
    fi
  done

  # Boot ADSP if it was not auto-booted by qcom_q6v5_pas (CDSP is disabled on mici).
  local started=()
  for rp in /sys/class/remoteproc/remoteproc*; do
    name=$(cat "$rp/name" 2>/dev/null || true)
    state=$(cat "$rp/state" 2>/dev/null || true)
    case "$name" in
      *mss*|*mpss*|*modem*|*4080000*)
        # Owned by wifi.sh + rmtfs -s after EFS partitions and QRTR daemons are up.
        continue
        ;;
      *adsp*)
        if [ "$state" = "offline" ] && [ -w "$rp/state" ]; then
          echo "remoteproc: starting $name ($rp)"
          if echo start > "$rp/state" 2>/dev/null; then
            started+=("$rp")
          else
            echo "warn: failed to start remoteproc $name ($rp)"
          fi
        fi
        ;;
    esac
  done

  # Brief non-blocking wait for started DSPs to report running (never fail boot).
  local start=$SECONDS
  for rp in "${started[@]}"; do
    name=$(cat "$rp/name" 2>/dev/null || echo "$rp")
    until state=$(cat "$rp/state" 2>/dev/null); [ "$state" = "running" ]; do
      if (( SECONDS - start >= SUBSYS_TIMEOUT )); then
        echo "warn: remoteproc $name state is '${state:-unknown}' after ${SUBSYS_TIMEOUT}s"
        break
      fi
      sleep 0.05
    done
  done

  return 0
}

function start_sound {
  set +e
  wait_mount /firmware || return 0

  modprobe -q snd_soc_spdif 2>/dev/null || true
  modprobe -q snd_soc_sdm845 2>/dev/null || true

  if [ -d /dev/snd ]; then
    find /dev/snd -maxdepth 1 -type c -exec chgrp -f audio {} + -exec chmod -f 660 {} + 2>/dev/null || true
  fi

  # Best-effort ALSA mixer setup; tolerate unavailable ADSP sound cleanly.
  local start=$SECONDS
  local mixer_ready=0
  while (( SECONDS - start < SOUND_TIMEOUT )); do
    if amixer -D hw:0 controls 2>/dev/null | grep -q "SEC_MI2S_RX Audio Mixer MultiMedia1"; then
      mixer_ready=1
      break
    fi
    sleep 0.1
  done

  if (( mixer_ready )); then
    amixer -D hw:0 -q cset "name='SEC_MI2S_RX Audio Mixer MultiMedia1'" 1 2>/dev/null || true
    if grep -qa mici /sys/firmware/devicetree/base/model 2>/dev/null; then
      amixer -D hw:0 -q cset "name='MultiMedia2 Mixer SEC_MI2S_TX'" 1 2>/dev/null || true
    else
      amixer -D hw:0 -q cset "name='MultiMedia1 Mixer TERT_MI2S_TX'" 1 2>/dev/null || true
      amixer -D hw:0 -q cset "name='TERT_MI2S_TX Channels'" Two 2>/dev/null || true
    fi
    if ! grep -qa mici /sys/firmware/devicetree/base/model 2>/dev/null && [ -x /usr/local/venv/bin/python ]; then
      /usr/local/venv/bin/python /usr/comma/sound/amplifier.py 2>/dev/null || true
    fi
  else
    echo "warn: ALSA SEC_MI2S mixer controls not present within ${SOUND_TIMEOUT}s (continuing)"
  fi

  if [ -d /dev/snd ]; then
    find /dev/snd -maxdepth 1 -type c -exec chgrp -f audio {} + -exec chmod -f 660 {} + 2>/dev/null || true
  fi

  return 0
}

function set_firmware_timeout {
  # /sys/class/firmware/timeout only exists when CONFIG_FW_LOADER_USER_HELPER is enabled
  if [ -w /sys/class/firmware/timeout ]; then
    echo 1 > /sys/class/firmware/timeout 2>/dev/null || true
  fi
}

function set_hostname {
  local serial
  serial=$(sed -n 's/^.*androidboot\.serialno=\([^ ]*\).*$/\1/p' /proc/cmdline)
  echo "comma-${serial:-unknown}" > /proc/sys/kernel/hostname
}

function setup_devices {
  set +e
  shopt -s nullglob
  local ret=0

  apply_perms() {
    local grp=$1 mode=$2
    shift 2
    local existing=() p
    for p in "$@"; do
      [ -e "$p" ] && existing+=("$p")
    done
    if (( ${#existing[@]} > 0 )); then
      [ "$grp" != "-" ] && chgrp -f "$grp" "${existing[@]}"
      chmod -f "$mode" "${existing[@]}"
    fi
  }

  # EFS partitions (used by rmtfs -P in /dev/disk/by-partlabel and legacy /dev/block/bootdevice/by-name)
  # plus updater, abctl, and userdata partitions.
  local efs=(modemst1 modemst2 fsc fsg)
  local parts=("${efs[@]}" persist ssd userdata {abl,aop,boot,devcfg,system,xbl,xbl_config}_{a,b})
  local pattern
  pattern="^PARTNAME=($(IFS='|'; echo "${parts[*]}"))\$"

  # the UFS LUNs might still be probing
  local found start=$SECONDS
  while mapfile -t found < <(grep -HE "$pattern" /sys/class/block/sd*/uevent 2>/dev/null); do
    (( ${#found[@]} < ${#parts[@]} && SECONDS - start < PARTITION_TIMEOUT )) || break
    sleep 0.01
  done
  if (( ${#found[@]} < ${#parts[@]} )); then
    echo "warn: only found ${#found[@]} of ${#parts[@]} partitions"
  fi

  # Apply permissions ONLY to device nodes that exist on this kernel (mainline Linux 7.0 + legacy fallback).
  apply_perms gpu 660 /dev/dri/card* /dev/dri/renderD* /dev/dri/controlD* /dev/dma_heap/* \
    /dev/adsprpc-smd /dev/ion /dev/kgsl-3d0
  apply_perms gpio 660 /dev/gpiochip* /dev/i2c-* /dev/ttyHS* /sys/class/gpio/export /sys/class/gpio/unexport
  if [ -e /dev/ttyHS1 ] && [ ! -e /dev/ttyHS0 ]; then
    ln -sf ttyHS1 /dev/ttyHS0
  fi
  apply_perms input 666 /dev/input/event* /dev/input/mouse* /dev/input/mice
  apply_perms video 660 /dev/media* /dev/v4l-subdev* /dev/video*
  apply_perms disk 660 /dev/sd* /dev/sg*
  apply_perms dialout 660 /dev/ttyMSM* /dev/ttyUSB*
  apply_perms - 666 /dev/fuse /dev/net/tun /dev/spidev*
  apply_perms - 664 /dev/rfkill

  # Backlight and LEDs (panel0-backlight, mainline LPG/flash LEDs, legacy display attr if present)
  apply_perms video 664 \
    /sys/class/backlight/panel0-backlight/brightness \
    /sys/class/backlight/panel0-backlight/bl_power \
    /sys/class/leds/*/brightness \
    /sys/devices/platform/soc/soc:qcom,dsi-display@0/max_brightness_percent

  mkdir -p /dev/disk/by-partlabel /dev/block/bootdevice/by-name /dev/input/by-path /dev/v4l/by-path

  # Populate BOTH /dev/disk/by-partlabel/* (required by upstream linux-msm/rmtfs -P for EFS and abctl/updater)
  # AND /dev/block/bootdevice/by-name/* immediately (even before systemd-udevd coldplug finishes).
  local line path dev name
  for line in "${found[@]}"; do
    IFS== read -r path name <<< "$line"
    dev=${path%/uevent:PARTNAME}
    dev=${dev##*/}
    ln -sf "../../$dev" "/dev/disk/by-partlabel/$name"
    ln -sf "../../../$dev" "/dev/block/bootdevice/by-name/$name"
  done

  # Touchscreen event symlink: upstream sdm845.dtsi nests 894000.i2c under soc@0/8c0000.geniqup/,
  # while /sys/bus/platform/devices/894000.i2c works regardless of DT nesting depth.
  local ts_candidates=(
    /sys/bus/platform/devices/894000.i2c/i2c-*/*/input/input*/event*
    /sys/devices/platform/soc@0/8c0000.geniqup/894000.i2c/i2c-*/*/input/input*/event*
    /sys/devices/platform/soc@0/894000.i2c/i2c-*/*/input/input*/event*
    /sys/devices/platform/soc/894000.i2c/i2c-*/*/input/input*/event*
  )
  if (( ${#ts_candidates[@]} > 0 )); then
    ln -sf "../${ts_candidates[0]##*/}" /dev/input/by-path/platform-894000.i2c-event
  else
    echo "warn: touchscreen event device under 894000.i2c not yet present"
  fi

  # Optional downstream camera/vidc V4L symlinks (only created if downstream nodes exist)
  local cam_nodes=(/sys/devices/platform/soc/soc:qcom,cam-req-mgr/video4linux/video*)
  if (( ${#cam_nodes[@]} > 0 )); then
    ln -sf "../../${cam_nodes[0]##*/}" /dev/v4l/by-path/platform-soc:qcom_cam-req-mgr-video-index0
  fi
  local sync_nodes=(/sys/devices/platform/cam_sync/video4linux/video*)
  if (( ${#sync_nodes[@]} > 0 )); then
    ln -sf "../../${sync_nodes[0]##*/}" /dev/v4l/by-path/platform-cam_sync-video-index0
  fi
  if [ -e /dev/video33 ]; then
    ln -sf ../../video33 /dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1
  fi

  return $ret
}

function setup_gpios {
  # a UP's TCAN driver owns some of these and nothing there uses them, it exports its own
  grep -qa "ultimate provisioning" /sys/firmware/devicetree/base/model 2>/dev/null && return 0

  set +e

  if [ ! -w /sys/class/gpio/export ]; then
    echo "info: /sys/class/gpio/export unavailable (using /dev/gpiochip* cdev)"
    return 0
  fi

  local base
  if ! base=$(tlmm_gpio_base); then
    echo "warn: could not locate TLMM (3400000.pinctrl) gpiochip base; skipping sysfs GPIO export"
    return 0
  fi

  local tlmm_pins=(
    49   # SOM_ST_IO
    134  # ST_BOOT0
    50   # LTE_RST_N
    116  # LTE_PWRKEY
    124  # ST_RST_N
    34   # GPS_PWR_EN, not connected on mici but pigeond still drives it
    52   # LTE_BOOT
  )
  if grep -qa mici /sys/firmware/devicetree/base/model 2>/dev/null; then
    tlmm_pins+=(
      33   # GPS_SAFEBOOT_N
      32   # GPS_RST_N
    )
  fi

  local p sysfs_num d nodes=()
  for p in "${tlmm_pins[@]}"; do
    sysfs_num=$((base + p))
    d="/sys/class/gpio/gpio${sysfs_num}"
    if [ ! -d "$d" ]; then
      echo "$sysfs_num" > /sys/class/gpio/export 2>/dev/null || echo "warn: failed to export TLMM GPIO $p (sysfs $sysfs_num)"
    fi
    if [ -d "$d" ]; then
      nodes+=("$d" "$d"/{active_low,direction,edge,value})
    fi
  done

  # Legacy tizi PMIC power-alert GPIO (only valid when downstream static base == 0)
  if [ "$base" = "0" ] && grep -qa tizi /sys/firmware/devicetree/base/model 2>/dev/null; then
    d="/sys/class/gpio/gpio1264"
    [ -d "$d" ] || echo 1264 > /sys/class/gpio/export 2>/dev/null || true
    [ -d "$d" ] && nodes+=("$d" "$d"/{active_low,direction,edge,value})
  fi

  # Assert SOM_ST_IO (TLMM 49) high cleanly so Panda/fan knows the SOM is awake
  local som_st_dir="/sys/class/gpio/gpio$((base + 49))/direction"
  if [ -w "$som_st_dir" ]; then
    echo high > "$som_st_dir" 2>/dev/null || true
  fi

  if (( ${#nodes[@]} > 0 )); then
    chgrp -f gpio "${nodes[@]}"
    chmod -f 770 "${nodes[@]}"
  fi

  return 0
}

function wake_display {
  # On mainline DRM/MSM (panel-dwo-240x536), fb0 may start blanked (4) until an
  # explicit blank->unblank cycle triggers panel_prepare() once DSI is ready.
  if [ -w /sys/class/graphics/fb0/blank ] && [ "$(cat /sys/class/graphics/fb0/blank 2>/dev/null)" != "0" ]; then
    echo 4 > /sys/class/graphics/fb0/blank 2>/dev/null || true
    sleep 0.1
    echo 0 > /sys/class/graphics/fb0/blank 2>/dev/null || true
  fi
  return 0
}

run_init mount_dsp
run_init mount_firmware
run_init mount_persist
run_init mount_data
run_init mount_cache
run_init mount_tmp
run_init mount_var
run_init mount_home
run_init start_subsystems
run_init start_sound
run_init set_firmware_timeout
run_init set_hostname
run_init setup_devices
run_init setup_gpios
run_init wake_display

RET=0
for pid in "${PIDS[@]}"; do
  wait "$pid" || RET=1
done
exit $RET
