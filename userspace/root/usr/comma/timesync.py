#!/usr/bin/env python3
"""
Sets the clock from NTP servers. Every boot starts at the wrong time, and TLS doesn't work until it's
right, so this asks all servers as soon as there's a route to one, and takes the first good answer.
"""
import os
import select
import socket
import struct
import time

# Google and Cloudflare, by address so this doesn't wait for DNS
SERVERS = ("216.239.35.0", "162.159.200.1", "2001:4860:4806::", "2606:4700:f1::1")
NO_ROUTE_INTERVAL = 0.2  # s, nothing is sent
MAX_TIMEOUT = 16  # s, it doubles from 1 s
SYNC_INTERVAL = 1024  # s, the clock drifts ~20 ms in that time
NTP_EPOCH = 2208988800  # 1970 in seconds since 1900


def sync(timeout):
  """Returns whether the clock was set, None without a route."""
  cookie = os.urandom(8)
  # version 4, client. servers send the last field, our time, back as it is, so it can be anything
  request = bytes([4 << 3 | 3]).ljust(40, b"\0") + cookie
  sent = time.monotonic()
  socks = []
  for server in SERVERS:
    sock = socket.socket(socket.AF_INET6 if ":" in server else socket.AF_INET, socket.SOCK_DGRAM)
    try:
      sock.connect((server, 123))
      sock.send(request)
      socks.append(sock)
    except OSError:
      pass
  if not socks:
    return None

  while (left := sent + timeout - time.monotonic()) > 0:
    for sock in select.select(socks, [], [], left)[0]:
      try:
        response = sock.recv(48)
      except OSError:  # e.g. it was rejected on the way
        continue
      round_trip = time.monotonic() - sent
      if len(response) != 48:
        continue
      flags, stratum, origin, receive, transmit = struct.unpack("!BB22x8sQQ", response)
      held = (transmit - receive) / 2**32
      # from a server (mode 4) with a synced clock (leap isn't 3, stratum is 1 to 15)
      if origin != cookie or flags & 7 != 4 or flags >> 6 == 3 or not 1 <= stratum <= 15 or \
         not transmit or not 0 <= held <= round_trip:
        continue

      # it wraps in 2036. half of the time on the network was the way back
      now = (transmit - (NTP_EPOCH << 32)) % 2**64 / 2**32 + (round_trip - held) / 2
      offset = now - time.time()
      time.clock_settime(time.CLOCK_REALTIME, time.time() + offset)
      print(f"moved the clock by {offset:.3f} s", flush=True)
      return True
  return False


def main():
  timeout = 1
  while True:
    synced = sync(timeout)
    if synced is False:
      timeout = min(timeout * 2, MAX_TIMEOUT)
    else:
      timeout = 1
      time.sleep(SYNC_INTERVAL if synced else NO_ROUTE_INTERVAL)


if __name__ == "__main__":
  main()
