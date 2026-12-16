#!/usr/bin/env bash

source /etc/profile

SETUP="/usr/comma/setup"
RESET="/usr/comma/reset"
CONTINUE="/data/continue.sh"
INSTALLER="/tmp/installer"
RESET_TRIGGER="/data/__system_reset__"

# Resolve touchscreen touch_count sysfs attribute (mainline edt_ft5x06 or downstream fts_ts).
get_touch_count() {
  local path="" ev tc=""
  if [ -e /dev/input/by-path/platform-894000.i2c-event ]; then
    ev=$(basename "$(readlink -f /dev/input/by-path/platform-894000.i2c-event 2>/dev/null)")
    if [ -n "$ev" ] && [ -r "/sys/class/input/$ev/device/device/touch_count" ]; then
      path="/sys/class/input/$ev/device/device/touch_count"
    fi
  fi
  if [ -z "$path" ]; then
    local c
    for c in /sys/bus/i2c/drivers/edt_ft5x06/*/touch_count /sys/class/input/input*/device/touch_count; do
      if [ -r "$c" ]; then
        path="$c"
        break
      fi
    done
  fi
  if [ -n "$path" ] && [ -r "$path" ]; then
    tc=$(tr -dc '0-9' < "$path" 2>/dev/null)
  fi
  echo "${tc:-0}"
}

# blip power to ~5W to see if the PSU is stable
if [ -x /home/comma/power_burn_max ] && grep -qa mici /sys/firmware/devicetree/base/model 2>/dev/null; then
  sudo timeout --kill-after=2 5 /home/comma/power_burn_max 0.3 2 &
fi

# cleanup on exit
cleanup () {
  echo "cleaning up"
  pkill -f "$SETUP"
  pkill -f "$INSTALLER"
  exit
}
trap cleanup SIGINT SIGTERM

# set up SSH keys and ADB for setup mode
handle_setup_keys () {
  if [ ! -e /data/params/d/GithubSshKeys ] && [ ! -e /data/continue.sh ]; then
    mkdir -p /data/params/d
    echo -n 1 > /data/params/d/AdbEnabled
    echo -n 1 > /data/params/d/SshEnabled
    cp /usr/comma/setup_keys /data/params/d/GithubSshKeys
  elif [[ -e /data/params/d/GithubSshKeys && -e /data/continue.sh ]]; then
    if cmp -s /data/params/d/GithubSshKeys /usr/comma/setup_keys; then
      rm -f /data/params/d/AdbEnabled
      rm -f /data/params/d/SshEnabled
      rm -f /data/params/d/GithubSshKeys
    fi
  fi
}

# wait for /data to be mounted
while ! mountpoint -q /data; do
  sleep 0.1
done

# handle system reset
if [ ! -f /run/comma-booted ]; then
  sudo touch /run/comma-booted
  if [ -f "$RESET_TRIGGER" ]; then
    echo "launching system reset, reset trigger present"
    rm -f "$RESET_TRIGGER"
    "$RESET"
  elif (( "$(get_touch_count)" > 4 )); then
    echo "launching system reset, got taps"
    "$RESET" --tap-reset
  elif ! mountpoint -q /data; then
    echo "userdata not mounted. loading system reset"
    "$RESET" --recover
  fi
fi

# symlink vscode to userdata
if mountpoint -q /data; then
  mkdir -p /data/tmp/vscode-server
  ln -sfn /data/tmp/vscode-server ~/.vscode-server
  ln -sfn /data/tmp/vscode-server ~/.cursor-server
  ln -sfn /data/tmp/vscode-server ~/.windsurf-server
fi

while true; do
  handle_setup_keys

  if [ -f "$CONTINUE" ]; then
    exec "$CONTINUE"
  fi

  # cleanup installers from previous runs
  rm -f "$INSTALLER"

  # run setup first, it only needs the screen. the rest can happen while it starts
  "$SETUP" &
  pkill -f "$INSTALLER"
  sudo abctl --set_success

  echo "waiting for installer"
  while [ ! -f "$INSTALLER" ]; do
    sleep 0.1
  done

  # run installer and wait for continue.sh
  chmod +x "$INSTALLER"
  "$INSTALLER" &
  echo "running installer"
  while [ ! -f "$CONTINUE" ] && ps -p $! > /dev/null; do
    sleep 0.1
  done
  pkill -f "$SETUP"
done
