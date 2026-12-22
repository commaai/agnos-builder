#!/bin/bash
# dns.sh [ppp0 [server]...]
# Writes /run/resolv.conf: NetworkManager's servers, then the modem's. The next one is only asked when one doesn't answer.
# modem.py calls this when its servers change, and NetworkManager when its own do.
exec 9> /run/dns.lock
flock 9

if [ "$1" = ppp0 ]; then
  for server in "${@:2}"; do echo "nameserver $server"; done > /run/dns.ppp0
fi
cat /run/NetworkManager/resolv.conf /run/dns.ppp0 2> /dev/null > /run/resolv.conf.new
mv /run/resolv.conf.new /run/resolv.conf
