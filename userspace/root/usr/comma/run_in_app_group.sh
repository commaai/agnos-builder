#!/bin/bash
# pam_exec in sshd: the daemon stays in the background (see /usr/comma/service.sh), the session it forks
# moves into the app's group, which has every core.
[ "$PAM_TYPE" = open_session ] || exit 0

echo $PPID > /dev/cpusets/cgroup.procs
# and out of sshd's cgroup: its limits aren't for sessions, and they stay when ssh is turned off
echo $PPID > /sys/fs/cgroup/app/sessions/cgroup.procs
ionice -c best-effort -n 4 -p $PPID
