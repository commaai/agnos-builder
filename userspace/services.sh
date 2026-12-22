#!/bin/bash -e

# services.sh <name>...
# runit runs what's in /etc/service. Only ours are, packages' own services stay off
rm -f /etc/service/*
for name in "$@"; do
  sv=/etc/sv/$name
  ln -s "$sv" /etc/service/
  # the root filesystem is read-only
  ln -s "/run/sv/$name" "$sv/supervise"
  [ -e "$sv/finish" ] || ln -s /usr/comma/sv_finish.sh "$sv/finish"
  # rsyslog is the log
  [ "$name" = rsyslog ] && continue
  mkdir "$sv/log"
  ln -s "/run/sv/$name.log" "$sv/log/supervise"
  ln -s /usr/comma/sv_log.sh "$sv/log/run"
done

# runsvdir waits a second if this is newer than the clock
touch -d @0 /etc/service/

# param_watcher.sh starts these
touch /etc/sv/{ssh,adbd}/down

# it has to run with other options, see /etc/sv/wpa_supplicant
rm /usr/share/dbus-1/system-services/fi.w1.wpa_supplicant1.service

# Promote SSH sessions, leaving the listening daemon in the background.
echo "session optional pam_exec.so /usr/comma/run_in_app_group.sh" >> /etc/pam.d/sshd
