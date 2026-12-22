#!/bin/bash
# Moves out of the background (see /etc/runit/1) into the app's group, which has every core.
# The app's services start through this, see /usr/comma/service.sh.
case "$PAM_TYPE" in
  "") pid=$$ ;;
  # pam_exec in sshd: the daemon stays in the background, the session it forks is the app
  open_session) pid=$PPID ;;
  *) exit 0 ;;
esac

echo $pid > /dev/cpusets/cgroup.procs
# and out of sshd's cgroup: its limits aren't for sessions, and they stay when ssh is turned off
[ -z "$PAM_TYPE" ] || echo $pid > /sys/fs/cgroup/app/sessions/cgroup.procs
ionice -c best-effort -n 4 -p $pid

# the command runs even if that failed
[ -n "$PAM_TYPE" ] || exec "$@"
