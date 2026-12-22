#!/bin/bash
# Turns ssh and adb on and off with openpilot's params

# watch <param> <service> <script>
# params are replaced, not written to, and their directory is a link that can move, so look at them instead of using inotify
function watch {
  local value state last=unset
  while true; do
    value=0
    [ -e "/data/params/d/$1" ] && read -r value < "/data/params/d/$1"
    # also if it's on and the service isn't
    state=
    [ -e "/run/sv/$2/stat" ] && read -r state < "/run/sv/$2/stat"
    # nothing to do if only this was restarted, and set_adb.sh would unplug USB
    [ "$last$value$state" = unset1run ] && last=1
    if [ "$value" != "$last" ] || [ "$value$state" = 1down ]; then
      # a failed one can still have done something, so whatever comes next is a change
      "$3" "$value" && last=$value || last=failed
    fi
    sleep 1
  done
}

watch SshEnabled ssh /usr/comma/set_ssh.sh &
watch AdbEnabled adbd /usr/comma/set_adb.sh &
wait -n
