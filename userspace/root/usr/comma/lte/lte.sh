#!/bin/bash

function gpio {
  echo "out" > /sys/class/gpio/gpio$1/direction
  echo $2 > /sys/class/gpio/gpio$1/value
}

# the number of the SoC's first pin depends on the kernel
TLMM_BASE=$(cat /sys/bus/platform/devices/3400000.pinctrl/gpio/gpiochip*/base)
LTE_RST_N=$((TLMM_BASE + 50))
LTE_BOOT=$((TLMM_BASE + 52))
LTE_PWRKEY=$((TLMM_BASE + 116))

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

    # no waiting, services.sh gives this 5 s and the pulse has to finish. one that isn't up gets reset at the next start
    if is_modem_up; then
      power_button
    fi

    ;;
  *)
    echo "Specify either start or stop as first argument!"
    exit 1
    ;;
esac
