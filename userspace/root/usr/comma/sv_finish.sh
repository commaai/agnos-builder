#!/bin/bash
# sv_finish.sh [<exit code> <signal>]
# /etc/sv/*/finish, runs whenever a service has stopped or died: ends everything it left behind
[ $# = 0 ] || echo "exited: code $1, signal $2"
procs() { cat /sys/fs/cgroup/{app,background}/"${PWD##*/}"/cgroup.procs 2> /dev/null; }

kill -TERM $(procs) 2> /dev/null
for i in {1..30}; do
  [ -z "$(procs)" ] && break
  (( i > 20 )) && kill -KILL $(procs) 2> /dev/null
  sleep 0.1
done
exit 0
