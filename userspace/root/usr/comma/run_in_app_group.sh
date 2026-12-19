#!/bin/bash
# Promotes app units and SSH sessions out of idle I/O priority (see /usr/comma/init).
# On Linux 7.0 + Ubuntu 26.04 (unified cgroup v2), systemd Slice=app.slice owns
# cgroup placement; legacy cgroup v1 /dev/cpusets is skipped cleanly when absent.
case "$PAM_TYPE" in
  "") pid=$$ ;;
  # pam_exec in sshd: the daemon stays in the background, the session it forks is the app
  open_session) pid=$PPID ;;
  *) exit 0 ;;
esac

if [ -w /dev/cpusets/cgroup.procs ]; then
  echo "$pid" > /dev/cpusets/cgroup.procs 2>/dev/null || true
fi
ionice -c best-effort -n 4 -p "$pid" 2>/dev/null || true

# the command runs even if any isolation tweak failed
[ -n "$PAM_TYPE" ] || exec "$@"
