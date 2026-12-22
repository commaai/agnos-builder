#!/bin/bash
# /etc/sv/*/log/run: a service's output goes to the log under its name, see /etc/rsyslog.conf
cd ..
exec logger --size 8192 -t "${PWD##*/}"
