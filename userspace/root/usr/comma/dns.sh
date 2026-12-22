#!/bin/bash
# dns.sh [<interface> [server]...]
# Writes /run/dns-servers, what the dns service asks: NetworkManager's servers, then those set here for an interface that it
# doesn't manage, like the modem's. NetworkManager calls this when its own change.
# In /run/resolv.conf they come after that one, for when that isn't running or passes on a server's failure. libc only
# uses the first three, so the first server of each network comes before the others.
exec 9> /run/dns-lock
flock 9

if [ -n "$1" ]; then
  for server in "${@:2}"; do echo "nameserver $server"; done > "/run/dns.$1"
fi
cat /run/NetworkManager/resolv.conf /run/dns.* 2> /dev/null > /run/dns-servers.new
mv /run/dns-servers.new /run/dns-servers
(
  echo "nameserver 127.0.0.1"
  grep -hm1 ^nameserver /run/NetworkManager/resolv.conf /run/dns.* 2> /dev/null
  cat /run/dns-servers
) | awk '!seen[$0]++' > /run/resolv.conf.new
mv /run/resolv.conf.new /run/resolv.conf
