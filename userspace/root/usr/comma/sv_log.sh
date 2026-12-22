#!/bin/bash
# /etc/sv/*/log/run: a service's output goes to the log under its name, see /etc/rsyslog.conf
cd ..
# logger drops everything until rsyslog is up. without it, better that than services waiting to print
for _ in {1..100}; do
  [ -S /dev/log ] && break
  sleep 0.05
done
exec logger --size 8192 -t "${PWD##*/}"
