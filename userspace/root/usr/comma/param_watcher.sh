#!/bin/bash
# Turns ssh and adb on and off with openpilot's params

# watch <param> <script>
# params are replaced, not written to, and their directory is a link that can move, so look at them instead of using inotify
function watch {
  local value last
  while true; do
    value=0
    { read -r value < "/data/params/d/$1"; } 2> /dev/null
    if [ "$value" != "$last" ]; then
      "$2" "$value"
      last=$value
    fi
    sleep 1
  done
}

watch SshEnabled /usr/comma/set_ssh.sh &
watch AdbEnabled /usr/comma/set_adb.sh &
wait -n
