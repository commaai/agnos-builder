#!/bin/bash
# service.sh app|background <user> <command>...
# What every /etc/sv/*/run ends with. Runs the command in a cgroup of its own, so that sv_finish.sh finds everything it started.
# background: cores 0-1, idle I/O and no realtime (see /etc/runit/1), and a memory limit.
# app: none of that.
tier=$1 user=$2
shift 2

# first, the app needs the cores while everything starts
if [ "$tier" = background ]; then
  echo $$ > /dev/cpusets/background/cgroup.procs
  ionice -c idle -p $$
fi

cgroup=/sys/fs/cgroup/$tier/${PWD##*/}
# if it's there, the last run may have left something in it: finish doesn't run when its runsv is killed
mkdir "$cgroup" 2> /dev/null || /usr/comma/sv_finish.sh
# Files a service leaves in /dev/shm or /run stay charged to it after it dies, and without this
# they pinned the whole background at its limit. Real services use ~20-30 MB
[ "$tier" = app ] || echo 128M > "$cgroup/memory.max"
echo $$ > "$cgroup/cgroup.procs"
# the supervisors are at -1000. a run script can ask for something else
echo "${OOM_SCORE_ADJ:-0}" > /proc/self/oom_score_adj

cd /
[ "$user" = root ] || set -- setpriv --reuid="$user" --regid="$user" --init-groups \
  env HOME="/home/$user" USER="$user" LOGNAME="$user" SHELL=/bin/bash "$@"
exec "$@"
