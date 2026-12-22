#!/usr/bin/env python3
"""
Sets the clock from NTP servers. Every boot starts at the wrong time, and TLS doesn't work until it's
right, so this asks as soon as there's a route, and is done once two operators agree on the time.
"""
import os
import select
import socket
import struct
import threading
import time

# by address first, so nothing waits for DNS
SERVERS = (
  ("time.google.com", "216.239.35.0", "2001:4860:4806::"),
  ("time.cloudflare.com", "162.159.200.1", "2606:4700:f1::1"),
  ("time.facebook.com", "129.134.26.123", "2a03:2880:ff08::123"),
)
# only asked once those don't answer
BACKUP_SERVERS = (
  ("ntp.se", "194.58.200.20", "2a01:3f7::1"),
  ("time.aws.com",),
  ("ntp.aliyun.com",),
  ("ntp.tencent.com",),
)
NO_ROUTE_INTERVAL = 0.2  # s, nothing is sent
MAX_TIMEOUT = 8  # s, it doubles from 1 s
MAX_SYNC_INTERVAL = 1024  # s, it doubles from 2 s. the first time can be off by a second while LTE wakes up
MIN_TIME = 1767225600  # 2026, a server that says it's earlier is wrong
NTP_EPOCH = 2208988800  # 1970 in seconds since 1900

resolved = {}  # (name, family): address


def resolve():
  for name, *_ in SERVERS + BACKUP_SERVERS:
    try:
      for family, _, _, _, address in socket.getaddrinfo(name, 123, type=socket.SOCK_DGRAM):
        resolved[name, family] = address[0]
    except OSError:
      pass


def parse(response, cookie, round_trip):
  """Returns the time and how wrong it can be, None if the answer is no good."""
  if len(response) != 48:
    return None
  flags, stratum, delay, dispersion, origin, receive, transmit = struct.unpack("!BB2xII12x8sQQ", response)
  held = (transmit - receive) / 2**32
  # from a server (mode 4) with a synced clock (leap isn't 3, stratum is 1 to 15) that's within 5 s
  if origin != cookie or flags & 7 != 4 or flags >> 6 == 3 or not 1 <= stratum <= 15 or \
     (delay / 2 + dispersion) / 2**16 > 5 or not receive or not 0 <= held <= round_trip:
    return None
  # the way back is taken as half of the time on the network. NTP's seconds wrap in 2036
  error = (round_trip - held) / 2
  now = (transmit - (NTP_EPOCH << 32)) % 2**64 / 2**32 + error
  return (now, error) if now > MIN_TIME else None


def ask(servers, timeout, need_two):
  """Returns the time at time.monotonic() == 0 and how wrong it can be, False without that, None without a route."""
  cookie = os.urandom(8)
  # version 4, client. servers send the last field, our time, back as it is, so it can be anything
  request = bytes([4 << 3 | 3]).ljust(40, b"\0") + cookie
  sent = time.monotonic()
  socks = {}
  for name, address in servers:
    try:
      sock = socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_DGRAM | socket.SOCK_NONBLOCK)
      sock.connect((address, 123))
      sock.send(request)
      socks[sock] = name
    except OSError:
      pass
  if not socks:
    return None

  answers = {}
  while (left := sent + timeout - time.monotonic()) > 0:
    for sock in select.select(socks, [], [], left)[0]:
      try:
        response = sock.recv(48)
      except OSError:  # e.g. rejected on the way, or a bad checksum
        continue
      received = time.monotonic()
      if not (answer := parse(response, cookie, received - sent)):
        continue
      base, error = answer[0] - received, answer[1]
      for name, (other_base, other_error) in answers.items():
        if name != socks[sock] and abs(base - other_base) < error + other_error + 1:
          return other_base, other_error
      answers.setdefault(socks[sock], (base, error))
  return next(iter(answers.values()), False) if not need_two else False


def main():
  main_servers = [(name, a) for name, *addresses in SERVERS for a in addresses]
  backup_servers = [(name, a) for name, *addresses in BACKUP_SERVERS for a in addresses]
  resolver = threading.Thread(target=resolve, daemon=True)
  timeout, interval = 1, 2
  while True:
    first = timeout == 1
    servers = main_servers if first else main_servers + backup_servers + [(k[0], a) for k, a in list(resolved.items())]
    answer = ask(servers, timeout, need_two=first)
    if answer is None:
      timeout = 1
      time.sleep(NO_ROUTE_INTERVAL)
    elif answer:
      base, error = answer
      offset = base + time.monotonic() - time.time()
      if abs(offset) > error:
        time.clock_settime(time.CLOCK_REALTIME, base + time.monotonic())
        print(f"moved the clock by {offset:.3f} s", flush=True)
      timeout = 1
      time.sleep(interval)
      interval = min(interval * 2, MAX_SYNC_INTERVAL)
    else:
      timeout = min(timeout * 2, MAX_TIMEOUT)
      # a dead DNS can block for a long time, so not here
      if not resolver.is_alive():
        resolver = threading.Thread(target=resolve, daemon=True)
        resolver.start()


if __name__ == "__main__":
  main()
