#/usr/bin/env bash

source /etc/profile

SETUP="/usr/comma/setup"
RESET="/usr/comma/reset"
CONTINUE="/data/continue.sh"
INSTALLER="/tmp/installer"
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
  if [[ ! -s /data/params/d/GithubSshKeys && ! -e /data/continue.sh ]]; then
    if [ ! -e /data/params/d ]; then
      mkdir -p /data/params/d_tmp
      ln -s /data/params/d_tmp /data/params/d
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

# openpilots for an AGNOS before 21.1 have an updater that can't draw without /dev/ion, so install the AGNOS they want with ours
update_old_openpilot () {
  local op=/data/openpilot staging=/data/safe_staging wanted dir
  # the same check as in launch_chffrplus.sh: any other version is an update, also none at all or a fork's own, like 20.8-sunnypilot.2
  if ! grep -qsE '^[^#]*/VERSION.*!=.*AGNOS_VERSION' $op/launch_chffrplus.sh; then
    return
  fi
  wanted=$(env -u AGNOS_VERSION bash -c "cd $op; DIR=$op; source ./launch_env.sh; echo \"\$AGNOS_VERSION\"" 2>/dev/null | tail -n 1)
  if [[ $wanted == "$(< /VERSION)" || ( $wanted =~ ^[0-9.]+ && $(printf '%s\n21.1\n' "${BASH_REMATCH[0]}" | sort -V | head -n 1) == 21.1 ) ]]; then
    return
  fi

  # launch_chffrplus.sh is about to install another openpilot, by the same conditions
  if [[ -f $op/.overlay_init && -z $(find $op/.git -newer $op/.overlay_init 2>/dev/null | head -n 1) &&
        -f $staging/finalized/.overlay_consistent && ! -d $staging/old_openpilot ]]; then
    return
  fi

  for dir in openpilot/common/hardware/comma openpilot/common/hardware/tici common/hardware/tici system/hardware/tici; do
    dir=$op/$dir
    if [[ -x $dir/agnos.py && -f $dir/agnos.json ]]; then
      sudo abctl --set_success
      if PYTHONPATH=$op $dir/agnos.py --verify $dir/agnos.json; then
        sudo reboot
        sleep infinity
      fi
      PYTHONPATH=$op /usr/comma/updater $dir/agnos.py $dir/agnos.json  # reboots when it's done
      return
    fi
  done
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

while true; do
  # a power cut right after the install can leave it empty
  if [ ! -s $CONTINUE ]; then
    rm -f $CONTINUE
  fi

  handle_setup_keys

  if [ -f $CONTINUE ]; then
    update_old_openpilot
    exec "$CONTINUE"
  fi

  # cleanup installers from previous runs
  rm -f $INSTALLER

  # run setup first, it only needs the screen. the rest can happen while it starts
  "$SETUP" &
  setup_pid=$!
  pkill -f $INSTALLER
  sudo abctl --set_success

  echo "waiting for installer"
  while [ ! -f $INSTALLER ] && ps -p $setup_pid > /dev/null; do
    sleep 0.1
  done

  if [ ! -f $INSTALLER ]; then
    echo "setup ended without an installer, starting it again"
    sleep 1  # don't spin if it crashes right away
    continue
  fi

  # run installer and wait for continue.sh
  chmod +x $INSTALLER
  $INSTALLER &
  echo "running installer"
  while [ ! -f $CONTINUE ] && ps -p $! > /dev/null; do
    sleep 0.1
  done
  pkill -f "$SETUP"
done
