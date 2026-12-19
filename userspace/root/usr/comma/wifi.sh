#!/bin/bash
# Bring up the mainline Linux v7.0 Wi-Fi / modem stack (ath10k_snoc + Qualcomm QRTR daemons).
# Replaces downstream irsc_util, rmt_storage, tftp_server, pdmappersvc, cnss_daemon.
#
# Runs after boot.service has mounted /firmware and created partition symlinks.
# Distro qrtr-ns/pd-mapper/rmtfs/tqftpserv systemd units are disabled/masked in services.sh
# so this script owns deterministic bring-up ordering without race conditions.

# Restart a daemon if it exits, logging under its own name
daemon() {
  local bin=$1
  if [ ! -x "$bin" ]; then
    echo "wifi: missing daemon binary $bin" >&2
    return 1
  fi
  while true; do
    systemd-cat -t "$(basename "$bin")" "$@"
    sleep 1
  done &
}

# Wait for /firmware mount (firmware_class.path=/firmware/image and /usr/lib/firmware/updates)
echo "wifi: waiting for /firmware mount"
start=$SECONDS
until mountpoint -q /firmware; do
  if (( SECONDS - start >= 30 )); then
    echo "wifi: timed out waiting for /firmware" >&2
    break
  fi
  sleep 0.1
done

# Ensure tqftpserv writable directory exists on /var tmpfs
mkdir -p /var/lib/tqftpserv

# Ensure core QRTR / rmtfs_mem drivers are loaded BEFORE launching QRTR daemons.
# qcom_q6v5_mss and ath10k_snoc are intentionally loaded AFTER tqftpserv, pd-mapper,
# and rmtfs are listening so the modem boots cleanly on the first attempt without crashes.
for mod in qrtr qrtr_smd qrtr_tun qcom_rmtfs_mem qcom_q6v5_pas; do
  modprobe -q "$mod" 2>/dev/null || true
done

# Wait for EFS partitions (/dev/disk/by-partlabel/{modemst1,modemst2,fsc,fsg})
echo "wifi: waiting for EFS partitions"
mkdir -p /dev/disk/by-partlabel
start=$SECONDS
for p in modemst1 modemst2 fsc fsg; do
  until [ -e "/dev/disk/by-partlabel/$p" ]; do
    if [ -e "/dev/block/bootdevice/by-name/$p" ]; then
      target=$(readlink -f "/dev/block/bootdevice/by-name/$p" 2>/dev/null)
      [ -n "$target" ] && ln -sf "$target" "/dev/disk/by-partlabel/$p" && break
    fi
    if (( SECONDS - start >= 15 )); then
      echo "wifi: timed out waiting for EFS partition $p" >&2
      break
    fi
    sleep 0.1
  done
done

# Stage compact read-only copies of EFS partitions in /run/rmtfs (8 MiB total).
# On Comma Four UFS LUN5, fsc spans the rest of the LUN (~1.53 GiB), which causes
# upstream `rmtfs -P -r` to copy 1.53 GiB into RAM and hit the 128 MiB cgroup OOM cap.
# Staging 2 MiB per partition in /run/rmtfs keeps rmtfs at ~2 MiB RSS while leaving
# the underlying UFS EFS partitions 100% untouched (read-only) during bring-up.
mkdir -p /run/rmtfs
if [ ! -f /run/rmtfs/modem_fs1 ] && [ -e /dev/disk/by-partlabel/modemst1 ]; then
  dd if=/dev/disk/by-partlabel/modemst1 of=/run/rmtfs/modem_fs1 bs=1M count=2 status=none
fi
if [ ! -f /run/rmtfs/modem_fs2 ] && [ -e /dev/disk/by-partlabel/modemst2 ]; then
  dd if=/dev/disk/by-partlabel/modemst2 of=/run/rmtfs/modem_fs2 bs=1M count=2 status=none
fi
if [ ! -f /run/rmtfs/modem_fsg ] && [ -e /dev/disk/by-partlabel/fsg ]; then
  dd if=/dev/disk/by-partlabel/fsg of=/run/rmtfs/modem_fsg bs=1M count=2 status=none
fi
if [ ! -f /run/rmtfs/modem_fsc ] && [ -e /dev/disk/by-partlabel/fsc ]; then
  dd if=/dev/disk/by-partlabel/fsc of=/run/rmtfs/modem_fsc bs=1M count=2 status=none
fi

# Wait briefly for /dev/qcom_rmtfs_mem1 and at least one remoteproc (adsp/cdsp)
# so pd-mapper enumerates /lib/firmware/updates/*.jsn (including modemuw.jsn).
start=$SECONDS
while (( SECONDS - start < 10 )); do
  if [ -e /dev/qcom_rmtfs_mem1 ] && compgen -G "/sys/class/remoteproc/remoteproc*" >/dev/null; then
    break
  fi
  sleep 0.1
done

# Start qrtr-ns once if installed. On Linux 7.0, net/qrtr includes an in-kernel nameservice,
# so qrtr-ns -f 1 may go dormant or exit if the kernel already bound the control port;
# run it without a restart loop to avoid log spam.
if [ -x /usr/bin/qrtr-ns ]; then
  systemd-cat -t qrtr-ns /usr/bin/qrtr-ns -f 1 &
fi

# Start TFTP, Protection Domain Mapper, and RMTFS BEFORE loading/booting modem remoteproc
daemon /usr/bin/tqftpserv
daemon /usr/bin/pd-mapper
sleep 0.3
daemon /usr/bin/rmtfs -o /run/rmtfs -s
sleep 0.5

# Load modem remoteproc (qcom_q6v5_mss), ensure it is running, and load ath10k_snoc for wlan0
(
  shopt -s nullglob
  echo "wifi: loading qcom_q6v5_mss"
  modprobe -q qcom_q6v5_mss 2>/dev/null || echo "wifi: modprobe qcom_q6v5_mss failed" >&2

  modem_rp=""
  start=$SECONDS
  while (( SECONDS - start < 10 )); do
    for rp in /sys/class/remoteproc/remoteproc*; do
      name=$(cat "$rp/name" 2>/dev/null || true)
      case "$name" in
        *mss*|*mpss*|*modem*|*4080000*)
          modem_rp="$rp"
          break 2
          ;;
      esac
    done
    sleep 0.1
  done

  if [ -n "$modem_rp" ]; then
    [ -w "$modem_rp/recovery" ] && echo enabled > "$modem_rp/recovery" 2>/dev/null || true
    sleep 1
    state=$(cat "$modem_rp/state" 2>/dev/null || true)
    if [ "$state" = "offline" ] && [ -w "$modem_rp/state" ]; then
      echo "wifi: starting modem remoteproc ($modem_rp)"
      echo start > "$modem_rp/state" 2>/dev/null || echo "wifi: failed to start modem remoteproc" >&2
    fi

    start=$SECONDS
    until state=$(cat "$modem_rp/state" 2>/dev/null); [ "$state" = "running" ]; do
      if (( SECONDS - start >= 15 )); then
        echo "wifi: modem remoteproc state is '${state:-unknown}' after 15s" >&2
        break
      fi
      sleep 0.2
    done
    echo "wifi: modem remoteproc state=${state:-unknown}"
  else
    echo "wifi: no modem remoteproc node found under /sys/class/remoteproc" >&2
  fi

  # Wait briefly for WLAN QMI service 69 to finish loading wlanmdsp.mbn via tqftpserv
  sleep 2
  echo "wifi: loading ath10k_snoc"
  modprobe -q ath10k_snoc 2>/dev/null || echo "wifi: modprobe ath10k_snoc failed" >&2

  # ath10k_snoc takes ~5-6s after QMI fw_version to download board-2.bin and register wlan0;
  # wait up to 20s cleanly so we never unload ath10k_snoc mid-initialization.
  for _ in $(seq 1 40); do
    if [ -d /sys/class/net/wlan0 ]; then
      if s=$(cat /sys/devices/soc0/serial_number 2>/dev/null) && [ -n "$s" ]; then
        printf -v h "%06x" $((s & 0xffffff))
        target_mac="00:0a:f5:${h:0:2}:${h:2:2}:${h:4:2}"
        cur_mac=$(cat /sys/class/net/wlan0/address 2>/dev/null || true)
        if [ "$cur_mac" != "$target_mac" ]; then
          ip link set dev wlan0 down 2>/dev/null || true
          ip link set dev wlan0 address "$target_mac" 2>/dev/null || true
          ip link set dev wlan0 up 2>/dev/null || true
        fi
        echo "wifi: wlan0 ready (mac=$(cat /sys/class/net/wlan0/address 2>/dev/null || echo unknown))"
      else
        echo "wifi: wlan interface ready"
      fi
      break
    fi
    sleep 0.5
  done
  if [ ! -d /sys/class/net/wlan0 ]; then
    echo "wifi: wlan interface not up after 20s" >&2
  fi
) &

wait
