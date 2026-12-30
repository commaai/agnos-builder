#!/usr/bin/env python3
import select
import time

# limit display brightness with display uptime to prevent burn in

BL_OFF = 4
BL_POWER_PATH = "/sys/class/backlight/panel0-backlight/bl_power"
BRIGHTNESS_PATH = "/sys/class/backlight/panel0-backlight/brightness"
ACTUAL_BRIGHTNESS_PATH = "/sys/class/backlight/panel0-backlight/actual_brightness"
MAX_BRIGHTNESS_PATH = "/sys/class/backlight/panel0-backlight/max_brightness"

MAX_PERCENT = 90
MIN_PERCENT = 30
HOURLY_PERC_DECREASE = 5

def read(path: str) -> int:
  try:
    with open(path) as f:
      return int(f.read())
  except Exception:
    return 0


if __name__ == "__main__":
  last_off_ts = time.monotonic()
  while True:
    try:
      # the kernel notifies this file's readers of every brightness write
      actual = open(ACTUAL_BRIGHTNESS_PATH)
      actual.read()

      # sample brightness and backlight power
      bl_power = read(BL_POWER_PATH)
      brightness = read(BRIGHTNESS_PATH)
      if bl_power == BL_OFF or brightness == 0:
        last_off_ts = time.monotonic()

      # calculate new max
      uptime_hours = (time.monotonic() - last_off_ts) / (60*60)
      clipped_perc = MAX_PERCENT - (HOURLY_PERC_DECREASE*uptime_hours)
      clipped_perc = int(max(min(clipped_perc, MAX_PERCENT), MIN_PERCENT))

      # the kernel has no cap, so undo a write above it right away
      max_brightness = read(MAX_BRIGHTNESS_PATH) * clipped_perc // 100
      if brightness > max_brightness:
        with open(BRIGHTNESS_PATH, 'w') as f:
          f.write(f"{max_brightness}\n")

      select.select([], [], [actual], 5)
    except Exception:
      time.sleep(5)
