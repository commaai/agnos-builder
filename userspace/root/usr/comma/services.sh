#!/bin/bash

# ******************************************************************************************
# services.sh: everything that keeps running once boot.sh is done, one line each at the bottom
# > runit starts it as /etc/runit/2, and reboots if it ends. runit's runsvdir takes over from here:
#   it starts each service again when it ends, and pipes its output to a logger
# > like in boot.sh, each service manages its own dependencies
# > try sudo sv status comma, or sudo sv restart comma
# ******************************************************************************************

# services.sh run|log <name>, services.sh finish <name> [<exit code> <signal>]
# is what runsvdir runs for a service, see the end
ACTION=$1 NAME=$2 CODE=$3 SIGNAL=$4
NAMES=()
DBUS=/run/dbus/system_bus_socket

# run_service <app|background> <user> <name> <command>...
# background: cores 0-1, idle I/O and no realtime (see boot.sh), and a memory limit. app: none of that.
# before_<name> runs first, as root. after_<name> runs when the service has ended
function run_service {
  NAMES+=("$3")
  [ "$3" = "$NAME" ] || return
  "$ACTION" "$@"
  exit
}

function run {
  local tier=$1 user=$2 cgroup=/sys/fs/cgroup/$1/$3
  shift 3
  exec 2>&1
  # first, the app needs the cores while everything starts
  [ "$tier" = app ] || enter_background
  # if it's there, the last run may have left something in it: finish doesn't run when its runsv is killed
  mkdir "$cgroup" 2> /dev/null || kill_all "$cgroup"
  # Files a service leaves in /dev/shm or /run stay charged to it after it dies, and without this
  # they pinned the whole background at its limit. Real services use ~20-30 MB
  [ "$tier" = app ] || echo 128M > "$cgroup/memory.max"
  echo $$ > "$cgroup/cgroup.procs"
  cd /
  hook before
  if [ "$user" != root ]; then
    export HOME="/home/$user" USER="$user" LOGNAME="$user"
    set -- setpriv --reuid="$user" --regid="$user" --init-groups "$@"
  fi
  exec "$@"
}

function finish {
  [ -z "$CODE" ] || echo "exited: code $CODE, signal $SIGNAL"
  kill_all "/sys/fs/cgroup/$1/$3"
  hook after
}

# to the log under the service's name, see /etc/rsyslog.conf
function log {
  enter_background
  # logger drops everything until rsyslog is up. without it, better that than services waiting to print
  wait_socket /dev/log
  exec logger --size 8192 -t "$NAME"
}

function hook {
  ! declare -F "$1_$NAME" > /dev/null || "$1_$NAME"
}

function enter_background {
  echo $$ > /dev/cpusets/background/cgroup.procs
  ionice -c idle -p $$
}

# kill_all <cgroup>
function kill_all {
  local i
  for i in {0..30}; do
    [ -n "$(< "$1/cgroup.procs")" ] || break
    case $i in 0) kill -TERM $(< "$1/cgroup.procs") ;; 2?) kill -KILL $(< "$1/cgroup.procs") ;; esac
    sleep 0.1
  done 2> /dev/null
}

# wait_socket <path>
# gives up after 5 s. the UI and the loggers also run without it, the others fail and start again
function wait_socket {
  local i
  for i in {1..100}; do
    [ ! -S "$1" ] || break
    sleep 0.05
  done
}

# Everything that logs waits for this, sudo and sshd too, so if it hangs it's killed and starts again.
function before_rsyslog {
  while sleep 5; kill -0 $$ 2> /dev/null; do
    if rsyslog_hangs; then
      echo "rsyslogd hangs, killing it" > /dev/kmsg
      kill -KILL $$
    fi
  done &
}

# The probe is an empty message, rsyslog ignores those. A busy one takes and reads it in time, a hung one doesn't.
# 0x5411 is SIOCOUTQ, what's sent and not read yet.
function rsyslog_hangs {
  perl -MSocket -MErrno -e '
    socket S, AF_UNIX, SOCK_DGRAM, 0; setsockopt S, SOL_SOCKET, SO_SNDTIMEO, pack("l!2", 10, 0);
    connect S, sockaddr_un("/dev/log") or exit 1;
    defined send(S, "", 0) or exit !$!{EAGAIN};
    for (1..300) { ioctl S, 0x5411, $n = pack("i", 0); exit 1 if !unpack "i", $n; select undef, undef, undef, .1 }'
}

function before_magic {
  # debugfs is root only, so this hands magic the screen calibration node as fd 3. not every panel has it
  local node=/sys/kernel/debug/dsi_dwo_video_display/mipi_command
  if [ -e "$node" ] && exec 3<> "$node"; then
    export LISTEN_FDS=1 LISTEN_FDNAMES=mipi_command
  fi
  # below 0, so the kernel's lowmemorykiller never picks the app
  echo -500 > /proc/self/oom_score_adj
}

function before_comma {
  # the UI only tries to connect once. it runs without, but then there's no Wi-Fi
  wait_socket $DBUS
  ulimit -r 100  # realtime priority
  ulimit -e 30   # nice down to -10
  echo -500 > /proc/self/oom_score_adj
}

# the session is outside this service if tmux already had a server
function after_comma { timeout -k 1 1 sudo -u comma tmux kill-session -t comma 2> /dev/null; }

# With Ubuntu 24.04 and 4.9 Kernel, the console is not properly hung up when the getty is started. Force hangup with this.
function before_console { stty -F /dev/ttyMSM0 hupcl; }

function before_ssh {
  mkdir -p /data/etc/ssh /run/sshd
  ssh-keygen -A -f /data
}

function before_dbus { mkdir -p /run/dbus; }
function before_wpa_supplicant { wait_socket $DBUS; }
function before_avahi-daemon { wait_socket $DBUS; }
function before_avahi-ssh-publish { wait_socket /run/avahi-daemon/socket; }

function before_NetworkManager {
  wait_socket $DBUS
  # the mounts are shared so that unmounting /data reaches the copy in its namespace too, or factory reset can't format it
  mount --make-rshared /
}

function before_lte { /usr/comma/lte/lte.sh start; }
function after_lte { timeout 5 /usr/comma/lte/lte.sh stop; }

# done once the clock is right, anything else is a crash
function after_timesync { [ "$CODE" != 0 ] || sv down timesync; }

function before_power_drop_monitor {
  grep -q -E "tici|tizi" /sys/firmware/devicetree/base/model || exec sv down power_drop_monitor
}

# once per boot, but nothing waits for it. the rest is in boot.sh
function before_oneshots {
  # boot fires thousands of uevents, each one would fork the helper
  sleep 2
  echo /usr/comma/uevent_helper.sh > /sys/kernel/uevent_helper
  # catch up with what appeared after boot.sh's sweep
  chmod 664 /dev/bus/usb/*/*
  find /dev/input -maxdepth 1 -type c -exec chgrp input {} + -exec chmod 666 {} +

  setpriv --reuid=comma --regid=comma --init-groups /usr/comma/debug.py |& logger -t agnos-debug &

  # only on a UP: its TCAN4551s are in the devicetree
  [ ! -e /sys/firmware/devicetree/base/soc/spi@880000/can@1 ] || /usr/comma/ultimate_provisioning.sh |& logger -t ultimate_provisioning
}

PYTHON="/usr/local/venv/bin/python -u"

run_service background root rsyslog rsyslogd -n -i NONE
run_service app comma magic $PYTHON /usr/comma/magic.py
# this stays up when the session ends, so whoever ends it can run their own
run_service app comma comma bash -c "tmux new-session -s comma -d /usr/comma/comma.sh && exec sleep infinity"
run_service app root console setsid agetty -o '-p -- \u' --keep-baud 115200,57600,38400,9600 ttyMSM0 linux
run_service app root adbd /usr/comma/adbd
# sessions leave its cgroup, so they outlive it. see run_in_app_group.sh
run_service background root ssh /usr/sbin/sshd -D
run_service background root param_watcher /usr/comma/param_watcher.sh
run_service background root dbus dbus-daemon --system --nofork --nopidfile --syslog-only
run_service background root wifi /usr/comma/wifi.sh
run_service background root wpa_supplicant wpa_supplicant -u -s -O "DIR=/run/wpa_supplicant GROUP=netdev"
# it only waits for udev to initialize a device if /sys is writable, as it wouldn't be in a container
run_service background root NetworkManager unshare -m --propagation slave \
  bash -c "mount -o remount,bind,ro /sys && exec NetworkManager --no-daemon"
# libc asks one DNS server after the other and gives each 5 s, on every lookup, so a dead one makes everything slow. This asks
# them all at once and takes the first answer. No cache: that goes by the wall clock, which jumps once the time is known
run_service background root dns dnsmasq --keep-in-foreground --log-facility=- --conf-file=/dev/null \
  --no-hosts --listen-address=127.0.0.1 --bind-interfaces --resolv-file=/run/dns-servers --all-servers --cache-size=0 --pid-file=
run_service background root lte sleep infinity
run_service background comma modem /usr/bin/python3 -u /usr/comma/modem.py
run_service background root timesync /usr/bin/python3 -IS /usr/comma/timesync.py
run_service background root avahi-daemon avahi-daemon
run_service background comma avahi-ssh-publish /usr/comma/avahi-publish-service.sh
run_service background root brightnessd $PYTHON /usr/comma/brightnessd.py
run_service background root power_monitor $PYTHON /usr/comma/power_monitor.py
run_service background root power_drop_monitor $PYTHON /usr/comma/power_drop_monitor.py
run_service background root oneshots sleep infinity

# This is /etc/runit/2, a service doesn't get here. Give runsvdir a directory for each, /etc/service is a link to it
mkdir -p /run/service
cd /run/service
mkdir -p "${NAMES[@]/%//log}"
for name in "${NAMES[@]}"; do
  for action in run finish log/run; do
    echo "#!/bin/bash
. /usr/comma/services.sh ${action%/run} $name \"\$@\"" > "$name/$action"
  done
done
chmod +x ./*/{run,finish,log/run}
rm -r rsyslog/log
# param_watcher.sh starts these
touch ssh/down adbd/down
# runsvdir waits a second if this is newer than the clock
touch -d @0 .

# exec: runit passes on the ALRM that installing a package sends it, and a shell would die of that
export LANG=en_US.UTF-8 PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
exec runsvdir -P /run/service < /dev/null
