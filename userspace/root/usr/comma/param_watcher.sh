#!/bin/bash
# Turns ssh and adb on and off with openpilot's params

# watch <param> <service>
# params are replaced, not written to, and their directory is a link that can move, so look at them instead of using inotify
function watch {
  local value state last=unset
  while true; do
    value=0
    { read -r value < "/data/params/d/$1"; } 2> /dev/null
    # also if it's on and the service isn't
    state=
    { read -r state < "/run/service/$2/supervise/stat"; } 2> /dev/null
    if [ "$value" != "$last" ] || [ "$value$state" = 1down ]; then
      echo "$1 is $value"
      if [ "$value" = 1 ]; then sv up "$2"; else sv down "$2"; fi && last=$value
    fi
    sleep 1
  done
}

watch SshEnabled ssh &
watch AdbEnabled adbd &
wait -n
