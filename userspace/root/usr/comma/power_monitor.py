#!/usr/bin/env python3
import os
import time
import fcntl
import struct
import threading
import subprocess
from datetime import datetime, timedelta

FN = "/var/tmp/power_watchdog"
PARAM_FILE = "/data/params/d/LastAgnosPowerMonitorShutdown"
TOUCH_EVENT_PATH = "/dev/input/by-path/platform-894000.i2c-event"
THRESHOLD = timedelta(hours=1.0)
timestamps = {}


def read(path: str, num: bool = False):
  try:
    with open(path) as f:
      if num:
        return float(f.read())
      return f.read()
  except Exception:
    return 0 if num else ""


def check_touches():
  global timestamps

  event_format = "llHHi"
  event_size = struct.calcsize(event_format)

  while True:
    try:
      with open(TOUCH_EVENT_PATH, "rb") as event_file:
        fcntl.fcntl(event_file, fcntl.F_SETFL, os.O_NONBLOCK)
        while True:
          while (event := event_file.read(event_size)):
            if len(event) == event_size:
              (sec, usec, etype, code, value) = struct.unpack(event_format, event)
              if etype != 0 or code != 0 or value != 0:
                timestamps['touch'] = time.monotonic()
          time.sleep(60)
    except OSError as e:
      print(f"Touch event device unavailable ({TOUCH_EVENT_PATH}): {e}; retrying in 5s")
      time.sleep(5)
    except Exception as e:
      print(f"Touch monitor error: {e}; retrying in 5s")
      time.sleep(5)


def ssh_active():
  try:
    r = subprocess.run(
      ["ss", "-Htn", "state", "established", "(", "sport", "=", ":22", ")"],
      capture_output=True, text=True, timeout=5,
    )
    if r.returncode == 0 and r.stdout.strip():
      return True
  except Exception:
    pass
  p = subprocess.run("ss | grep -qE '(:ssh|:22)\\b'", shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
  return p.returncode == 0


def write_param():
  try:
    os.umask(0)
    with open(os.open(PARAM_FILE, os.O_CREAT | os.O_WRONLY, 0o777), 'a') as f:
      f.write(f"SHUTDOWN datetime={datetime.now()}, time.monotonic={time.monotonic()}, {timestamps=}\n")
      f.flush()
      os.fdatasync(f.fileno())
      os.fsync(f.fileno())
  except Exception as e:
    print(f"Failed to write param: {e}")


if __name__ == "__main__":
  # we limit worst-case power usage when openpilot isn't managing it,
  # e.g. while building or during setup.

  threading.Thread(target=check_touches, daemon=True).start()

  timestamps['startup'] = time.monotonic()
  while True:
    timestamps['watchdog'] = read(FN, True)
    if ssh_active():
      timestamps['ssh'] = time.monotonic()
    if read("/data/params/d/IsEngaged").startswith("1"):
      timestamps['engaged'] = time.monotonic()

    # store a max such that we can't go backwards
    timestamps['max'] = max(timestamps.values())

    # time to shutoff?
    dt = timedelta(seconds=time.monotonic() - max(timestamps.values()))
    if dt > THRESHOLD:
      write_param()
      os.system("sudo poweroff")

    print((THRESHOLD - dt), "until shutdown", f"/ {timestamps=}")
    time.sleep(60)
