#!/bin/bash

# SDM845 TLMM (3400000.pinctrl) pin offsets for the Quectel LTE modem
LTE_RST_N=50
LTE_BOOT=52
LTE_PWRKEY=116

# Linux 6.x/7.0 uses dynamic GPIO bases (often 512+). Resolve TLMM dynamically.
TLMM_BASE=""
TLMM_CHIP=""

detect_tlmm() {
  local chip label devname
  for chip in /sys/class/gpio/gpiochip*; do
    [ -r "$chip/label" ] || continue
    label=$(< "$chip/label")
    case "$label" in
      *3400000.pinctrl*|*tlmm*)
        TLMM_BASE=$(< "$chip/base")
        if [ -r "$chip/device/uevent" ]; then
          devname=$(sed -n 's/^DEVNAME=//p' "$chip/device/uevent" 2>/dev/null)
        fi
        if [ -n "$devname" ] && [ -e "/dev/$devname" ]; then
          TLMM_CHIP="/dev/$devname"
        fi
        return 0
        ;;
    esac
  done

  # Fallback when CONFIG_GPIO_SYSFS is disabled: locate TLMM gpiochip via gpiodetect
  if command -v gpiodetect >/dev/null 2>&1; then
    devname=$(gpiodetect 2>/dev/null | awk '/3400000\.pinctrl|tlmm/ {print $1; exit}')
    if [ -n "$devname" ] && [ -e "/dev/$devname" ]; then
      TLMM_CHIP="/dev/$devname"
      return 0
    fi
  fi

  return 1
}

function gpio {
  local offset=$1 val=$2

  if [ -n "$TLMM_BASE" ] && [ -w /sys/class/gpio/export ]; then
    local pin=$((TLMM_BASE + offset))
    local dir="/sys/class/gpio/gpio${pin}"
    if [ ! -d "$dir" ]; then
      echo "$pin" > /sys/class/gpio/export 2>/dev/null || true
    fi
    if [ -w "$dir/direction" ]; then
      if [ "$val" = "1" ]; then
        echo high > "$dir/direction" 2>/dev/null || { echo out > "$dir/direction" && echo 1 > "$dir/value"; }
      else
        echo low > "$dir/direction" 2>/dev/null || { echo out > "$dir/direction" && echo 0 > "$dir/value"; }
      fi
      return 0
    fi
  fi

  # libgpiod v2 fallback (gpiod 2.x on Ubuntu 26.04: -t0 sets value and exits immediately)
  if [ -n "$TLMM_CHIP" ] && command -v gpioset >/dev/null 2>&1; then
    gpioset -t0 -c "$TLMM_CHIP" "${offset}=${val}"
    return $?
  fi

  echo "lte.sh: unable to drive TLMM GPIO $offset=$val (no sysfs or gpiod chip found)" >&2
  return 1
}

function is_modem_up {
  if lsusb -d "0x2c7c:" >/dev/null 2>&1; then
    return 0
  else
    return 1
  fi
}

function reset {
  echo " Resetting..."
  gpio $LTE_RST_N 1
  sleep 1
  gpio $LTE_RST_N 0
}

function power_button {
  echo " Pulsing power button..."
  gpio $LTE_PWRKEY 1
  sleep 1
  gpio $LTE_PWRKEY 0
}

function is_online {
  echo " Waiting until the modem comes online..."

  for i in {0..30}; do
    if is_modem_up; then
      echo "  Modem is online!"
      return 0
    fi

    echo "  Waiting..."
    sleep 1
  done

  return 1
}

function is_offline {
  echo " Waiting until the modem goes offline..."

  for i in {0..30}; do
    if ! is_modem_up; then
      echo "  Modem is offline!"
      return 0
    fi

    echo "  Waiting..."
    sleep 1
  done

  return 1
}

if ! detect_tlmm; then
  echo "lte.sh: could not detect TLMM (3400000.pinctrl) GPIO controller; refusing to toggle wrong GPIO" >&2
  exit 1
fi

# Boot into the regular mode
gpio $LTE_BOOT 0

case "$1" in
  start)
    echo "Starting LTE..."

    reset
    power_button
    until is_online; do
      reset
      power_button
    done

    ;;
  stop)
    echo "Stopping LTE..."

    if is_online; then
      power_button
    fi

    ;;
  stop_blocking)
    echo "Stopping LTE..."

    if is_online; then
      power_button
    fi

    until is_offline; do
      power_button
    done

    ;;
  *)
    echo "Specify either start or stop as first argument!"
    exit 1
    ;;
esac
