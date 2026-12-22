#!/bin/bash
# dns.sh [<interface> [server]...]
# Writes /run/resolv.conf: NetworkManager's servers, then those set here for an interface that it doesn't manage, like the
# modem's. The next one is only asked when one doesn't answer. NetworkManager calls this when its own change.
exec 9> /run/dns-lock
flock 9

if [ -n "$1" ]; then
  for server in "${@:2}"; do echo "nameserver $server"; done > "/run/dns.$1"
fi
cat /run/NetworkManager/resolv.conf /run/dns.* 2> /dev/null > /run/resolv.conf.new
mv /run/resolv.conf.new /run/resolv.conf
