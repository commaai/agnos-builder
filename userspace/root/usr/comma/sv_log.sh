#!/bin/bash
# /etc/sv/*/log/run: a service's output goes to the log under its name, see /etc/rsyslog.conf
echo $$ > /dev/cpusets/background/cgroup.procs
ionice -c idle -p $$
cd ..
# the supervisors are at -1000 and in the root cgroup, that's not for this
echo 0 > /proc/self/oom_score_adj
mkdir -p /sys/fs/cgroup/background/log
echo $$ > /sys/fs/cgroup/background/log/cgroup.procs
# logger drops everything until rsyslog is up. without it, better that than services waiting to print
for _ in {1..100}; do
  [ -S /dev/log ] && break
  sleep 0.05
done
exec logger --size 8192 -t "${PWD##*/}"
