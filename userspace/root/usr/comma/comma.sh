#/usr/bin/env bash

source /etc/profile

SETUP="/usr/comma/setup"
RESET="/usr/comma/reset"
OPENPILOT="/app/launch_openpilot.sh"
INSTALLER="/tmp/installer"
INSTALLER_ERROR="/tmp/installer_error"
RESET_TRIGGER="/data/__system_reset__"

echo "waiting for magic"
for i in {1..2000}; do
  if [ -S /tmp/drmfd.sock ]; then
    break
  fi
  sleep 0.01
done

if [ -S /tmp/drmfd.sock ]; then
  echo "magic ready after ${SECONDS}s"
else
  echo "timed out waiting for magic, ${SECONDS}s"
fi

handle_setup_keys () {
  # install default SSH key while still in setup
  if [[ ! -s /data/params/d/GithubSshKeys && ! -x $OPENPILOT ]]; then
    if [ ! -e /data/params/d ]; then
      mkdir -p /data/params/d_tmp
      ln -s /data/params/d_tmp /data/params/d
    fi

    echo -n 1 > /data/params/d/AdbEnabled
    echo -n 1 > /data/params/d/SshEnabled
    # a power cut can leave these empty. GithubSshKeys goes last and is checked above, so that redoes them next boot
    sync /data/params/d/AdbEnabled /data/params/d/SshEnabled
    cp /usr/comma/setup_keys /data/params/d/GithubSshKeys
  elif [[ -e /data/params/d/GithubSshKeys && -x $OPENPILOT ]]; then
    if cmp -s /data/params/d/GithubSshKeys /usr/comma/setup_keys; then
      rm /data/params/d/AdbEnabled
      rm /data/params/d/SshEnabled
      rm /data/params/d/GithubSshKeys
    fi
  fi
}

# factory reset handling
if [ ! -f /run/comma-booted ]; then
  sudo touch /run/comma-booted
  if [ -f "$RESET_TRIGGER" ]; then
    echo "launching system reset, reset trigger present"
    rm -f $RESET_TRIGGER
    $RESET
  elif (( "$(cat /sys/bus/platform/devices/894000.i2c/i2c-*/*/touch_count)" > 4 )); then
    echo "launching system reset, got taps"
    $RESET --tap-reset
  elif ! mountpoint -q /data; then
    echo "userdata not mounted. loading system reset"
    $RESET --recover
  fi
fi

# symlink vscode to userdata
mkdir -p /data/tmp/vscode-server
ln -s /data/tmp/vscode-server ~/.vscode-server
ln -s /data/tmp/vscode-server ~/.cursor-server
ln -s /data/tmp/vscode-server ~/.windsurf-server

handle_setup_keys

# there's none before setup, or after a factory reset
if [ -x "$OPENPILOT" ]; then
  exec "$OPENPILOT"
fi

# setup downloads an installer. that puts openpilot in the other slot and makes it the active one
sudo abctl --set_success
while true; do
  rm -f "$INSTALLER"
  "$SETUP"
  if [ -x "$INSTALLER" ]; then
    rm -f "$INSTALLER_ERROR"
    if "$INSTALLER"; then
      sync
      sudo reboot
      sleep infinity
    fi
    # setup shows this
    [ -s "$INSTALLER_ERROR" ] || echo "The installer failed" > "$INSTALLER_ERROR"
  fi
  sleep 1
done
