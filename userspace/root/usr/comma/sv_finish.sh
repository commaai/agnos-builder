#!/bin/bash
# /etc/sv/*/finish, runs whenever a service has stopped or died: ends everything it left behind
procs() { cat /sys/fs/cgroup/{app,background}/"${PWD##*/}"/cgroup.procs 2> /dev/null; }

kill -TERM $(procs) 2> /dev/null
for _ in {1..20}; do
  [ -z "$(procs)" ] && exit 0
  sleep 0.1
done
kill -KILL $(procs) 2> /dev/null
exit 0
