#/usr/bin/env bash

source /etc/profile

SETUP="/usr/comma/setup"
RESET="/usr/comma/reset"
CONTINUE="/data/continue.sh"
INSTALLER="/tmp/installer"
RESET_TRIGGER="/data/__system_reset__"

# blip power to ~5W to see if the PSU is stable
if grep -q mici /sys/firmware/devicetree/base/model; then
  sudo timeout --kill-after=2 5 /home/comma/power_burn_max 0.3 2 &
fi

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
  if [[ ! -s /data/params/d/GithubSshKeys && ! -e /data/continue.sh ]]; then
    if [ ! -e /data/params/d ]; then
      mkdir -p /data/params/d_tmp
      ln -sfn /data/params/d_tmp /data/params/d
    fi

    echo -n 1 > /data/params/d/AdbEnabled
    echo -n 1 > /data/params/d/SshEnabled
    # a power cut can leave these empty. GithubSshKeys goes last and is checked above, so that redoes them next boot
    sync /data/params/d/AdbEnabled /data/params/d/SshEnabled
    cp /usr/comma/setup_keys /data/params/d/GithubSshKeys
  elif [[ -e /data/params/d/GithubSshKeys && -e /data/continue.sh ]]; then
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
    $RESET
    rm -f $RESET_TRIGGER
  elif (( "$(cat /sys/devices/platform/soc/894000.i2c/i2c-*/*/touch_count)" > 4 )); then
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

while true; do
  # a power cut right after the install can leave it empty, that would be a boot to nothing
  [ -s $CONTINUE ] || rm -f $CONTINUE

  handle_setup_keys

  if [ -f $CONTINUE ]; then
    read -r start _ < /proc/uptime  # $SECONDS jumps when the clock is set
    "$CONTINUE"
    status=$?
    read -r end _ < /proc/uptime
    # openpilot doesn't end by itself. At once: it's damaged, on to setup. Later or by a signal: someone ended it
    (( status < 128 && ${end%.*} - ${start%.*} < 5 )) || exit
  fi

  # cleanup installers from previous runs
  rm -f $INSTALLER

  # run setup first, it only needs the screen. the rest can happen while it starts
  "$SETUP" &
  setup_pid=$!
  pkill -f $INSTALLER
  [ -f $CONTINUE ] || sudo abctl --set_success  # not for an update that openpilot doesn't start on, that one has to go back

  echo "waiting for installer"
  while [ ! -f $INSTALLER ]; do
    kill -0 $setup_pid 2> /dev/null || [ -f $INSTALLER ] || { sleep 1; continue 2; }  # it ended without one, start it again
    sleep 0.1
  done

  # run installer and wait for continue.sh
  chmod +x $INSTALLER
  rm -f $CONTINUE  # a damaged openpilot's, the installer does nothing if it's there
  $INSTALLER &
  echo "running installer"
  while [ ! -f $CONTINUE ] && ps -p $! > /dev/null; do
    sleep 0.1
  done
  pkill -f "$SETUP"
done
