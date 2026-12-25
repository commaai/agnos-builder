#!/usr/bin/env python3
"""
Sets the clock from NTP servers, then exits. Every boot starts at the wrong time, and TLS doesn't work
until it's right, so this asks as soon as there's a route. It's done once two operators agree that the
clock is right. A single one that nobody contradicts sets it too, but then this keeps asking.
"""
import os
import select
import socket
import struct
import threading
import time

# by address, so nothing waits for DNS. {address: operator}
SERVERS = {
  "216.239.35.0": "time.google.com", "2001:4860:4806::": "time.google.com",
  "162.159.200.1": "time.cloudflare.com", "2606:4700:f1::1": "time.cloudflare.com",
  "129.134.26.123": "time.facebook.com", "2a03:2880:ff09::123": "time.facebook.com",
}
# only asked when one round of those wasn't enough
BACKUP_SERVERS = {"194.58.200.20": "ntp.se", "2a01:3f7::1": "ntp.se"}
BACKUP_NAMES = ("ntp.aliyun.com", "ntp.tencent.com", "time.aws.com",
                "ntp.se", "time.google.com", "time.cloudflare.com", "time.facebook.com")
MIN_TIME, MAX_TIME = 1767225600, 2051222400  # 2026 to 2035, where openpilot's valid dates end
NTP_EPOCH = 2208988800  # 1970 in seconds since 1900

resolved = {}  # (name, family): address


def resolve():
  resolved.clear()  # they can be from another network
  for name in BACKUP_NAMES:
    try:
      for family, _, _, _, address in socket.getaddrinfo(name, 123, type=socket.SOCK_DGRAM):
        if not address[0].startswith(("0.", "127.", "::")):  # ad blockers answer these, they work without a route
          resolved[name, family] = address[0]
    except OSError:
      pass


def parse(response, cookie, round_trip):
  """Returns how wrong the time can be and the time, None if the answer is no good."""
  if len(response) != 48:
    return None
  flags, stratum, delay, dispersion, origin, receive, transmit = struct.unpack("!BB2xiI12x8sQQ", response)
  held = (transmit - receive) / 2**32
  # half of the time on the network is taken as the way back
  error = (round_trip - held) / 2
  now = transmit / 2**32 - NTP_EPOCH + error
  # from a server (mode 4) with a synced clock (leap isn't 3, stratum is 1 to 15) that's within 5 s
  good = origin == cookie and flags & 7 == 4 and flags >> 6 != 3 and 1 <= stratum <= 15 and \
    (delay / 2 + dispersion) / 2**16 < 5 and 0 <= held <= round_trip and MIN_TIME < now < MAX_TIME
  return (error, now) if good else None


def ask(servers, timeout):
  """Returns whether two operators agreed, and (error, time at time.monotonic() == 0) if so or if there was only one."""
  cookie = os.urandom(8)
  # version 4, client. servers send the last field, our time, back as it is, so it can be anything
  request = bytes([4 << 3 | 3]).ljust(40, b"\0") + cookie
  sent = time.monotonic()
  socks = {}
  for address, name in servers.items():
    try:
      sock = socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_DGRAM | socket.SOCK_NONBLOCK)
      sock.connect((address, 123))
      sock.send(request)
      socks[sock] = name
    except OSError:
      sock = None  # closes it, it's bound to a port already
  if not socks:
    raise ConnectionError("no route")

  answers = []
  while (left := sent + timeout - time.monotonic()) > 0:
    for sock in select.select(socks, [], [], left)[0]:
      try:
        response = sock.recv(48)
      except OSError:  # e.g. rejected on the way, or a bad checksum
        continue
      received = time.monotonic()
      if answer := parse(response, cookie, received - sent):
        error, base, name = answer[0], answer[1] - received, socks.pop(sock)
        for other in answers:
          if name != other[2] and abs(base - other[1]) < error + other[0] + 1:
            # the time of the more exact one, but it's only as sure as the other
            return True, (max(error, other[0]), min((error, base), other)[1])
        answers.append((error, base, name))
  return False, min(answers)[:2] if len({name for *_, name in answers}) == 1 else None


def main():
  wait, confirmed = 1, False
  while True:
    servers = SERVERS
    if wait > 1:
      servers = SERVERS | BACKUP_SERVERS
      for (name, _), address in list(resolved.items()):
        servers.setdefault(address, name)  # an address only has one vote
      # a dead DNS can block for a long time, so not here
      if threading.active_count() == 1:
        threading.Thread(target=resolve, daemon=True).start()

    start = time.monotonic()
    try:
      agreed, answer = ask(servers, min(wait, 8))
    except ConnectionError:
      wait = 1
      time.sleep(0.2)
      continue
    if answer and (agreed or not confirmed):  # one operator can't overrule two
      error, base = answer
      confirmed = agreed
      offset = base + time.monotonic() - time.time()
      if abs(offset) > error + 0.1:
        time.clock_settime(time.CLOCK_REALTIME, base + time.monotonic())
        print(f"moved the clock by {offset:.3f} s", flush=True)
      if agreed and error < 0.25:  # not while LTE wakes up or is busy, nothing corrects it later
        return
    time.sleep(max(0, start + wait - time.monotonic()))
    # faster while the clock is wrong and nobody answers: setup waits for it once there's internet
    wait = min(wait * 1.5, 30 if MIN_TIME < time.time() < MAX_TIME else 5)


if __name__ == "__main__":
  main()
