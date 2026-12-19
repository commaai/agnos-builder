#!/usr/bin/env python3
"""
Host-side unit test suite for `mici_power_bench.py` and `verify_vfe170_pix.py`.

Verifies both scripts against realistic mocked `/sys`, `/proc`, `/sys/kernel/debug`, `/data/params`,
`media-ctl`, `v4l2-ctl`, `dmesg`, and `cereal` outputs — runs cleanly on Windows and Linux with
zero external dependencies.

Run:
  python test_bench_scripts.py
  python -m unittest -v test_bench_scripts.py
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import py_compile
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
import zlib

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
  sys.path.insert(0, str(SCRIPTS_DIR))

import mici_power_bench as bench
import verify_vfe170_pix as vfe


# ---------------------------------------------------------------------------
# Helpers to build realistic mocked sysfs/procfs/media-ctl/NV12 fixtures
# ---------------------------------------------------------------------------

def _write_file(root: Path, linux_path: str, content: str | bytes) -> Path:
  p = root / linux_path.lstrip("/")
  p.parent.mkdir(parents=True, exist_ok=True)
  if isinstance(content, bytes):
    p.write_bytes(content)
  else:
    p.write_text(content, encoding="utf-8")
  return p


def _make_proc_stat_line(name: str, busy: int, idle: int) -> str:
  # user nice system idle iowait irq softirq steal
  u = busy // 2
  s = busy - u
  return f"{name} {u} 0 {s} {idle} 0 0 0 0 0 0"


def _make_pid_stat(pid: int, comm: str, utime: int, stime: int) -> str:
  # Fields after "(comm) ": state(0) ppid(1) pgrp(2) session(3) tty(4) tpgid(5)
  # flags(6) minflt(7) cminflt(8) majflt(9) cmajflt(10) utime(11) stime(12) cutime(13) cstime(14)
  return f"{pid} ({comm}) S 1 1 1 0 -1 4194304 0 0 0 0 {utime} {stime} 0 0 20 0 4 0 100 0 0"


def _build_colorbars_nv12(width: int = 1344, height: int = 760, y_stride: int = 1408, venus_slice: bool = False) -> bytes:
  """Generates a realistic 8-bar SMPTE-like NV12 frame with strong luma & chroma variance."""
  # (Y, U, V) for White, Yellow, Cyan, Green, Magenta, Red, Blue, Black
  bars = [
    (235, 128, 128),
    (210, 16, 146),
    (170, 166, 16),
    (145, 54, 34),
    (106, 202, 222),
    (81, 90, 240),
    (41, 240, 110),
    (16, 128, 128),
  ]
  y_rows = ((height + 31) // 32) * 32 if venus_slice else height
  uv_h = height // 2
  uv_rows = ((uv_h + 15) // 16) * 16 if venus_slice else uv_h
  buf = bytearray(y_stride * (y_rows + uv_rows))

  # Precompute one Y scanline and one UV scanline
  y_line = bytearray(y_stride)
  uv_line = bytearray(y_stride)
  bar_w = width // len(bars)
  for x in range(width):
    b_idx = min(len(bars) - 1, x // bar_w)
    y_val, u_val, v_val = bars[b_idx]
    y_line[x] = y_val
    if (x & 1) == 0:
      uv_line[x] = u_val
      uv_line[x + 1] = v_val

  for r in range(height):
    off = r * y_stride
    buf[off:off + y_stride] = y_line

  uv_off = y_stride * y_rows
  for r in range(uv_h):
    off = uv_off + r * y_stride
    buf[off:off + y_stride] = uv_line

  return bytes(buf)


def _build_scene_nv12(width: int = 1344, height: int = 760, y_stride: int = 1408) -> bytes:
  """Generates a natural-looking gradient scene NV12 frame with healthy luma histogram spread."""
  uv_h = height // 2
  buf = bytearray(y_stride * (height + uv_h))
  for r in range(height):
    # Sky gradient top -> road mid -> hood dark bottom (Y in ~30..215)
    base_y = 210 - int(170 * r / max(1, height - 1))
    row_bytes = bytes((max(20, min(230, base_y + ((x * 23) // max(1, width)) - 11)) for x in range(width)))
    off = r * y_stride
    buf[off:off + width] = row_bytes
  uv_off = y_stride * height
  uv_line = bytes([120, 134] * (width // 2))
  for r in range(uv_h):
    off = uv_off + r * y_stride
    buf[off:off + width] = uv_line
  return bytes(buf)


REALISTIC_MEDIA_CTL_P = """\
Media controller API version 7.3.9

Media device information
------------------------
driver          qcom-camss
model           Qualcomm Camera Subsystem
serial
bus info        platform:acb3000.camss
hw revision     0x0
driver version  7.3.9

Device topology
- entity 1: msm_csiphy0 (2 pads, 2 links, 0 routes)
            type V4L2 subdev subtype Unknown flags 0
            device node name /dev/v4l-subdev0
\tpad0: SINK
\t\t<- "os04c10 1-0036":0 [ENABLED,IMMUTABLE]
\tpad1: SOURCE
\t\t-> "msm_csid0":0 [ENABLED]

- entity 4: msm_csiphy1 (2 pads, 2 links, 0 routes)
            type V4L2 subdev subtype Unknown flags 0
            device node name /dev/v4l-subdev1
\tpad0: SINK
\t\t<- "ox03c10 1-0010":0 [ENABLED,IMMUTABLE]
\tpad1: SOURCE
\t\t-> "msm_csid1":0 []

- entity 7: msm_csiphy2 (2 pads, 2 links, 0 routes)
            type V4L2 subdev subtype Unknown flags 0
            device node name /dev/v4l-subdev2
\tpad0: SINK
\t\t<- "os04c10 2-0036":0 [ENABLED,IMMUTABLE]
\tpad1: SOURCE
\t\t-> "msm_csid2":0 []

- entity 10: msm_csid0 (5 pads, 5 links, 0 routes)
             type V4L2 subdev subtype Unknown flags 0
             device node name /dev/v4l-subdev3
\tpad0: SINK
\t\t<- "msm_csiphy0":1 [ENABLED]
\tpad1: SOURCE
\t\t-> "msm_vfe0_rdi0":0 []
\tpad4: SOURCE
\t\t-> "msm_vfe0_pix":0 [ENABLED]

- entity 16: msm_csid1 (5 pads, 5 links, 0 routes)
             type V4L2 subdev subtype Unknown flags 0
             device node name /dev/v4l-subdev4
\tpad0: SINK
\t\t<- "msm_csiphy1":1 []
\tpad1: SOURCE
\t\t-> "msm_vfe1_rdi0":0 []
\tpad4: SOURCE
\t\t-> "msm_vfe1_pix":0 []

- entity 22: msm_csid2 (5 pads, 2 links, 0 routes)
             type V4L2 subdev subtype Unknown flags 0
             device node name /dev/v4l-subdev5
\tpad0: SINK
\t\t<- "msm_csiphy2":1 []
\tpad1: SOURCE
\t\t-> "msm_vfe2_rdi0":0 []

- entity 30: msm_vfe0_rdi0 (2 pads, 2 links, 0 routes)
             type V4L2 subdev subtype Unknown flags 0
             device node name /dev/v4l-subdev6
\tpad0: SINK
\t\t<- "msm_csid0":1 []
\tpad1: SOURCE
\t\t-> "msm_vfe0_video0":0 [ENABLED,IMMUTABLE]

- entity 33: msm_vfe0_video0 (1 pad, 1 link)
             type Node subtype V4L flags 0
             device node name /dev/video0
\tpad0: SINK
\t\t<- "msm_vfe0_rdi0":1 [ENABLED,IMMUTABLE]

- entity 40: msm_vfe0_pix (2 pads, 2 links, 0 routes)
             type V4L2 subdev subtype Unknown flags 0
             device node name /dev/v4l-subdev9
\tpad0: SINK
\t\t<- "msm_csid0":4 [ENABLED]
\tpad1: SOURCE
\t\t-> "msm_vfe0_video3":0 [ENABLED,IMMUTABLE]

- entity 43: msm_vfe0_video3 (1 pad, 1 link)
             type Node subtype V4L flags 0
             device node name /dev/video3
\tpad0: SINK
\t\t<- "msm_vfe0_pix":1 [ENABLED,IMMUTABLE]

- entity 50: msm_vfe1_pix (2 pads, 2 links, 0 routes)
             type V4L2 subdev subtype Unknown flags 0
             device node name /dev/v4l-subdev13
\tpad0: SINK
\t\t<- "msm_csid1":4 []
\tpad1: SOURCE
\t\t-> "msm_vfe1_video3":0 [ENABLED,IMMUTABLE]

- entity 53: msm_vfe1_video3 (1 pad, 1 link)
             type Node subtype V4L flags 0
             device node name /dev/video7
\tpad0: SINK
\t\t<- "msm_vfe1_pix":1 [ENABLED,IMMUTABLE]

- entity 60: msm_vfe2_rdi0 (2 pads, 2 links, 0 routes)
             type V4L2 subdev subtype Unknown flags 0
             device node name /dev/v4l-subdev14
\tpad0: SINK
\t\t<- "msm_csid2":1 []
\tpad1: SOURCE
\t\t-> "msm_vfe2_video0":0 [ENABLED,IMMUTABLE]

- entity 63: msm_vfe2_video0 (1 pad, 1 link)
             type Node subtype V4L flags 0
             device node name /dev/video8
\tpad0: SINK
\t\t<- "msm_vfe2_rdi0":1 [ENABLED,IMMUTABLE]

- entity 70: os04c10 1-0036 (1 pad, 1 link, 0 routes)
             type V4L2 subdev subtype Sensor flags 0
             device node name /dev/v4l-subdev18
\tpad0: SOURCE
\t\t-> "msm_csiphy0":0 [ENABLED,IMMUTABLE]

- entity 72: ox03c10 1-0010 (1 pad, 1 link, 0 routes)
             type V4L2 subdev subtype Sensor flags 0
             device node name /dev/v4l-subdev19
\tpad0: SOURCE
\t\t-> "msm_csiphy1":0 [ENABLED,IMMUTABLE]

- entity 74: os04c10 2-0036 (1 pad, 1 link, 0 routes)
             type V4L2 subdev subtype Sensor flags 0
             device node name /dev/v4l-subdev20
\tpad0: SOURCE
\t\t-> "msm_csiphy2":0 [ENABLED,IMMUTABLE]
"""

V4L2_LIST_FORMATS_NV12_OK = """\
ioctl: VIDIOC_ENUM_FMT
\tType: Video Capture Multiplanar

\t[0]: 'NV12' (Y/UV 4:2:0)
\t[1]: 'NV21' (Y/VU 4:2:0)
\t[2]: 'NM12' (Y/UV 4:2:0 (N-C))
\t[3]: 'NM21' (Y/VU 4:2:0 (N-C))
"""

V4L2_GET_FMT_1344 = """\
Format Video Capture Multiplanar:
\tWidth/Height      : 1344/760
\tPixel Format      : 'NV12' (Y/UV 4:2:0)
\tField             : None
\tNumber of planes  : 1
\tPlane 0           :
\t   Bytes per Line : 1408
\t   Size Image     : 1605120
"""

V4L2_CTRLS_TPG = """\
Image Processing Controls

                   test_pattern 0x009f0903 (menu)   : min=0 max=4 default=0 value=0
\t\t\t\t0: Disabled
\t\t\t\t1: Incrementing
\t\t\t\t2: Vertical Color Bars
\t\t\t\t3: Pseudorandom Data
"""

GENPD_SUMMARY_CLEAN = """\
domain                          status          children                           performance
    /device                                             runtime status
----------------------------------------------------------------------------------------------
titan_top_gdsc                  on                                                 0
ife_0_gdsc                      on                                                 0
ife_1_gdsc                      on                                                 0
bps_gdsc                        off-0                                              0
ipe_0_gdsc                      off-0                                              0
ipe_1_gdsc                      off-0                                              0
icp_gdsc                        off-0                                              0
gpu_gx_gdsc                     on                                                 0
"""

GENPD_SUMMARY_BPS_LEAK = """\
domain                          status          children                           performance
----------------------------------------------------------------------------------------------
ife_0_gdsc                      on                                                 0
ife_1_gdsc                      on                                                 0
bps_gdsc                        on                                                 0
ipe_0_gdsc                      off-0                                              0
icp_gdsc                        off-0                                              0
"""


# ---------------------------------------------------------------------------
# 1. Syntax & CLI Smoke Tests
# ---------------------------------------------------------------------------

class TestSyntaxAndCli(unittest.TestCase):
  def test_py_compile_both_scripts(self) -> None:
    for script in ("mici_power_bench.py", "verify_vfe170_pix.py"):
      py_compile.compile(str(SCRIPTS_DIR / script), doraise=True)

  def test_mici_power_bench_cli_help(self) -> None:
    proc = subprocess.run(
      [sys.executable, str(SCRIPTS_DIR / "mici_power_bench.py"), "--help"],
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      text=True,
      check=False,
    )
    self.assertEqual(proc.returncode, 0, proc.stderr)
    for flag in ("--duration", "--interval", "--label", "--out", "--compare", "--format", "--md-out"):
      self.assertIn(flag, proc.stdout)

  def test_verify_vfe170_pix_cli_help(self) -> None:
    proc = subprocess.run(
      [sys.executable, str(SCRIPTS_DIR / "verify_vfe170_pix.py"), "--help"],
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      text=True,
      check=False,
    )
    self.assertEqual(proc.returncode, 0, proc.stderr)
    for flag in ("--stage", "--vfe", "--frames", "--save-png", "--duration", "--stop-camerad", "--out"):
      self.assertIn(flag, proc.stdout)


# ---------------------------------------------------------------------------
# 2. mici_power_bench.py Unit Tests
# ---------------------------------------------------------------------------

class TestMiciPowerBench(unittest.TestCase):
  def test_power_reader_bms_direct_and_fallback_and_ina231(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      # Direct power_now (negative discharge polarity) + INA231 + USB-C charger
      _write_file(root, "/sys/class/power_supply/bms/power_now", "-4850000\n")
      _write_file(root, "/sys/class/power_supply/bms/voltage_now", "3850000\n")
      _write_file(root, "/sys/class/power_supply/bms/current_now", "-1260000\n")
      _write_file(root, "/sys/class/hwmon/hwmon0/name", "ina231\n")
      _write_file(root, "/sys/class/hwmon/hwmon0/power1_input", "7450000\n")
      _write_file(root, "/sys/class/power_supply/pmi8998-charger/voltage_now", "5050000\n")
      _write_file(root, "/sys/class/power_supply/pmi8998-charger/current_now", "1400000\n")

      env = bench.SysEnv(root=root)
      pr = bench.PowerReader(env)
      s = pr.sample()
      self.assertAlmostEqual(s["som_power_w"], 4.85, places=3)
      self.assertAlmostEqual(s["som_voltage_v"], 3.85, places=3)
      self.assertAlmostEqual(s["som_current_a"], 1.26, places=3)
      self.assertAlmostEqual(s["ina_power_w"], 7.45, places=3)
      self.assertAlmostEqual(s["usbin_power_w"], 7.07, places=3)

      # Remove power_now -> must fall back to abs(V * I) / 1e12
      (root / "sys/class/power_supply/bms/power_now").unlink()
      (root / "sys/class/hwmon/hwmon0/power1_input").unlink()
      _write_file(root, "/sys/class/hwmon/hwmon0/in1_input", "12000\n")
      _write_file(root, "/sys/class/hwmon/hwmon0/curr1_input", "600\n")
      s2 = pr.sample()
      self.assertAlmostEqual(s2["som_power_w"], 3.85 * 1.26, places=3)
      self.assertAlmostEqual(s2["ina_power_w"], 7.2, places=3)

  def test_cpu_tracker_cores_freq_and_psci_cpuidle(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      # Initial /proc/stat + cpufreq + cpuidle
      lines0 = ["cpu 1000 0 1000 6000 0 0 0 0 0 0"]
      for c in range(8):
        lines0.append(_make_proc_stat_line(f"cpu{c}", busy=100, idle=900))
        _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpufreq/scaling_cur_freq", "1056000" if c < 4 else "1689600")
        _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpufreq/scaling_governor", "schedutil")
        _write_file(root, f"/sys/devices/system/cpu/cpu{c}/online", "1")
        _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpuidle/state0/name", "WFI")
        _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpuidle/state0/time", "1000000")
        _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpuidle/state1/name", "cpu-sleep-0")
        _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpuidle/state1/time", "2000000")
        _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpuidle/state2/name", "cluster-sleep-0")
        _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpuidle/state2/time", "3000000")
      _write_file(root, "/proc/stat", "\n".join(lines0) + "\n")

      env = bench.SysEnv(root=root)
      ct = bench.CpuTracker(env)

      # Advance 1.0s: Little cores 20% busy, 70% deep PSCI idle; Gold cores 50% busy, 40% deep PSCI idle
      lines1 = ["cpu 1280 0 1280 6520 0 0 0 0 0 0"]
      for c in range(8):
        if c < 4:
          lines1.append(_make_proc_stat_line(f"cpu{c}", busy=120, idle=980))
          _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpuidle/state0/time", "1100000")
          _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpuidle/state1/time", "2500000")
          _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpuidle/state2/time", "3200000")
        else:
          lines1.append(_make_proc_stat_line(f"cpu{c}", busy=150, idle=950))
          _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpuidle/state0/time", "1100000")
          _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpuidle/state1/time", "2300000")
          _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpuidle/state2/time", "3100000")
      _write_file(root, "/proc/stat", "\n".join(lines1) + "\n")

      res = ct.sample(1.0)
      self.assertAlmostEqual(res["little_avg_pct"], 20.0, places=1)
      self.assertAlmostEqual(res["gold_avg_pct"], 50.0, places=1)
      self.assertAlmostEqual(res["total_pct"], 280.0, places=1)
      self.assertAlmostEqual(res["little_freq_avg_mhz"], 1056.0, places=1)
      self.assertAlmostEqual(res["gold_freq_avg_mhz"], 1689.6, places=1)
      self.assertAlmostEqual(res["little_deep_idle_pct"], 70.0, places=1)
      self.assertAlmostEqual(res["gold_deep_idle_pct"], 40.0, places=1)
      self.assertEqual(res["cores"]["cpu0"]["governor"], "schedutil")
      self.assertAlmostEqual(res["cores"]["cpu0"]["cpuidle_states_pct"]["state1:cpu-sleep-0"], 50.0, places=1)
      self.assertAlmostEqual(res["cores"]["cpu0"]["cpuidle_states_pct"]["state2:cluster-sleep-0"], 20.0, places=1)

  def test_qcom_stats_debugfs_and_platform_and_missing(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      # Missing case
      env_missing = bench.SysEnv(root=root)
      qt_missing = bench.QcomStatsTracker(env_missing)
      self.assertFalse(qt_missing.summarize(10.0)["available"])

      # Debugfs mainline format (19.2 MHz ticks: 10s = 192,000,000 ticks)
      stats_t0 = (
        "AOSD\n"
        "\tCount                   :100\n"
        "\tLast Entered At         :1000\n"
        "\tLast Exited At          :2000\n"
        "\tAccumulated Duration    :192000000\n"
        "CXSD\n"
        "\tCount                   :20\n"
        "\tAccumulated Duration    :0x0\n"
      )
      _write_file(root, "/sys/kernel/debug/qcom_stats/stats", stats_t0)
      qt = bench.QcomStatsTracker(bench.SysEnv(root=root))

      # Over 10.0s elapsed: AOSD +5s (50%), CXSD +2.5s (25%)
      stats_t1 = (
        "AOSD\n"
        "\tCount                   :115\n"
        "\tAccumulated Duration    :288000000\n"
        "CXSD\n"
        "\tCount                   :25\n"
        "\tAccumulated Duration    :48000000\n"
      )
      _write_file(root, "/sys/kernel/debug/qcom_stats/stats", stats_t1)
      summary = qt.summarize(elapsed_s=10.0)
      self.assertTrue(summary["available"])
      self.assertEqual(summary["aosd_count_delta"], 15)
      self.assertAlmostEqual(summary["aosd_residency_pct"], 50.0, places=1)
      self.assertEqual(summary["cxsd_count_delta"], 5)
      self.assertAlmostEqual(summary["cxsd_residency_pct"], 25.0, places=1)

    # Platform sysfs fallback path
    with tempfile.TemporaryDirectory() as td2:
      root2 = Path(td2)
      _write_file(
        root2,
        "/sys/devices/platform/soc@0/c3f0000.qcom_stats/stats",
        "AOSD:\n  Count: 1\n  Accumulated Duration: 0\n",
      )
      qt2 = bench.QcomStatsTracker(bench.SysEnv(root=root2))
      self.assertIsNotNone(qt2.source_path)
      self.assertIn("qcom_stats", qt2.source_path)

  def test_process_tracker_camss_threads_and_openpilot_procs(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      # PID 100 = camerad with camss-0, camss-1, camss-2 threads
      _write_file(root, "/proc/100/comm", "camerad\n")
      _write_file(root, "/proc/100/cmdline", "/data/openpilot/system/camerad/camerad\x00")
      _write_file(root, "/proc/100/stat", _make_pid_stat(100, "camerad", 100, 50))
      _write_file(root, "/proc/100/task/101/comm", "camss-0\n")
      _write_file(root, "/proc/100/task/101/stat", _make_pid_stat(101, "camss-0", 40, 10))
      _write_file(root, "/proc/100/task/102/comm", "camss-1\n")
      _write_file(root, "/proc/100/task/102/stat", _make_pid_stat(102, "camss-1", 30, 10))
      _write_file(root, "/proc/100/task/103/comm", "camss-2\n")
      _write_file(root, "/proc/100/task/103/stat", _make_pid_stat(103, "camss-2", 20, 10))

      # PID 200 = modeld_tinygrad
      _write_file(root, "/proc/200/comm", "python\n")
      _write_file(root, "/proc/200/cmdline", "/usr/local/venv/bin/python\x00sunnypilot/modeld_v2/modeld.py\x00")
      _write_file(root, "/proc/200/stat", _make_pid_stat(200, "python", 200, 20))

      now_box = [100.0]
      env = bench.SysEnv(root=root, clk_tck=100)
      pt = bench.ProcessTracker(env, clock_fn=lambda: now_box[0])

      # Advance 2.0s (200 ticks = 100% of 1 core)
      now_box[0] = 102.0
      _write_file(root, "/proc/100/stat", _make_pid_stat(100, "camerad", 140, 70))  # +60 ticks / 2s = 30%
      _write_file(root, "/proc/100/task/101/stat", _make_pid_stat(101, "camss-0", 50, 10))  # +10 ticks / 2s = 5%
      _write_file(root, "/proc/100/task/102/stat", _make_pid_stat(102, "camss-1", 40, 10))  # +10 ticks / 2s = 5%
      _write_file(root, "/proc/100/task/103/stat", _make_pid_stat(103, "camss-2", 36, 14))  # +20 ticks / 2s = 10%
      _write_file(root, "/proc/200/stat", _make_pid_stat(200, "python", 240, 20))  # +40 ticks / 2s = 20%

      s = pt.sample()
      self.assertAlmostEqual(s["camerad"], 30.0, places=1)
      self.assertAlmostEqual(s["camerad:camss-0"], 5.0, places=1)
      self.assertAlmostEqual(s["camerad:camss-1"], 5.0, places=1)
      self.assertAlmostEqual(s["camerad:camss-2"], 10.0, places=1)
      self.assertAlmostEqual(s["modeld_tinygrad"], 20.0, places=1)

  def test_gpu_tracker_drm_fdinfo_and_kgsl_fallback(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      _write_file(root, "/sys/class/devfreq/5000000.gpu/cur_freq", "596000000\n")
      _write_file(root, "/sys/class/devfreq/5000000.gpu/min_freq", "257000000\n")
      _write_file(root, "/sys/class/devfreq/5000000.gpu/max_freq", "710000000\n")
      _write_file(root, "/sys/class/devfreq/5000000.gpu/governor", "simple_ondemand\n")

      # PID 200 modeld_tinygrad + PID 100 camerad (GPU ISP)
      _write_file(root, "/proc/200/comm", "python\n")
      _write_file(root, "/proc/200/cmdline", "python\x00modeld_v2/modeld.py\x00")
      _write_file(root, "/proc/200/fd/7", "/dev/dri/renderD128\n")
      _write_file(root, "/proc/200/fd/8", "/dev/dri/renderD128\n")  # duplicate fd same client-id
      _write_file(root, "/proc/200/fdinfo/7", "drm-driver:\tmsm\ndrm-client-id:\t42\ndrm-engine-gpu:\t100000000 ns\n")
      _write_file(root, "/proc/200/fdinfo/8", "drm-driver:\tmsm\ndrm-client-id:\t42\ndrm-engine-gpu:\t100000000 ns\n")

      _write_file(root, "/proc/100/comm", "camerad\n")
      _write_file(root, "/proc/100/cmdline", "/data/openpilot/system/camerad/camerad\x00")
      _write_file(root, "/proc/100/fd/5", "/dev/dri/renderD128\n")
      _write_file(root, "/proc/100/fdinfo/5", "drm-driver:\tmsm\ndrm-client-id:\t99\ndrm-engine-gpu:\t50000 us\n")

      ns_box = [1_000_000_000]
      env = bench.SysEnv(root=root)
      gt = bench.GpuTracker(env, clock_ns_fn=lambda: ns_box[0])

      # Advance 1.0s: modeld +250 ms (25%), camerad +30 ms = 30000 us (3%) -> total 28%
      ns_box[0] = 2_000_000_000
      _write_file(root, "/proc/200/fdinfo/7", "drm-driver:\tmsm\ndrm-client-id:\t42\ndrm-engine-gpu:\t350000000 ns\n")
      _write_file(root, "/proc/200/fdinfo/8", "drm-driver:\tmsm\ndrm-client-id:\t42\ndrm-engine-gpu:\t350000000 ns\n")
      _write_file(root, "/proc/100/fdinfo/5", "drm-driver:\tmsm\ndrm-client-id:\t99\ndrm-engine-gpu:\t80000 us\n")

      g = gt.sample()
      self.assertEqual(g["backend"], "drm-fdinfo")
      self.assertAlmostEqual(g["busy_pct"], 28.0, places=1)
      self.assertAlmostEqual(g["freq_mhz"], 596.0, places=1)
      self.assertEqual(g["governor"], "simple_ondemand")
      self.assertAlmostEqual(g["per_process_pct"]["modeld_tinygrad"], 25.0, places=1)
      self.assertAlmostEqual(g["per_process_pct"]["camerad"], 3.0, places=1)

      # Legacy KGSL fallback
      _write_file(root, "/sys/class/kgsl/kgsl-3d0/gpubusy", "350 1000\n")
      _write_file(root, "/sys/class/kgsl/kgsl-3d0/gpuclk", "675000000\n")
      g_kgsl = gt.sample()
      self.assertEqual(g_kgsl["backend"], "kgsl")
      self.assertAlmostEqual(g_kgsl["busy_pct"], 35.0, places=1)
      self.assertAlmostEqual(g_kgsl["freq_mhz"], 675.0, places=1)

  def test_read_thermals(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      _write_file(root, "/sys/devices/virtual/thermal/thermal_zone0/type", "cpu7-thermal")
      _write_file(root, "/sys/devices/virtual/thermal/thermal_zone0/temp", "64200")
      _write_file(root, "/sys/devices/virtual/thermal/thermal_zone1/type", "gpu-top-thermal")
      _write_file(root, "/sys/devices/virtual/thermal/thermal_zone1/temp", "58900")
      _write_file(root, "/sys/devices/virtual/thermal/thermal_zone2/type", "unrelated-sensor")
      _write_file(root, "/sys/devices/virtual/thermal/thermal_zone2/temp", "45000")
      _write_file(root, "/sys/devices/virtual/thermal/thermal_zone3/type", "exhaust")
      _write_file(root, "/sys/devices/virtual/thermal/thermal_zone3/temp", "-273000")

      th = bench.read_thermals(bench.SysEnv(root=root))
      self.assertEqual(th, {"cpu7-thermal": 64.2, "gpu-top-thermal": 58.9})

  def test_cereal_collector_cameras_fan_and_harness_power(self) -> None:
    fake_mod = SimpleNamespace(SubMaster=object)
    cc = bench.CerealCollector(messaging_mod=fake_mod, enabled=True)

    # Feed 21 frames @ 20 Hz with 1 dropped frame ID (skip fid=5) on wideRoadCameraState
    t = 10.0
    for idx in range(21):
      fid = idx + 1 if idx < 4 else idx + 2  # skips frameId 5 -> 1 drop out of 22 expected
      eof_ns = int(t * 1e9)
      lmt_ns = eof_ns + int(2.5e6)  # 2.5 ms eof_to_pub
      wide_msg = SimpleNamespace(frameId=fid, processingTime=0.0012, timestampEof=eof_ns)
      cabin_msg = SimpleNamespace(frameId=idx + 1, processingTime=0.0014, timestampEof=eof_ns)
      ps_msg = SimpleNamespace(fanSpeedRpm=3100, voltage=12200, current=450)
      ds_msg = SimpleNamespace(fanSpeedPercentDesired=42)
      panda_msg = [SimpleNamespace(fanPower=40)]

      sm = SimpleNamespace(
        updated={
          "wideRoadCameraState": True,
          "narrowRoadCameraState": False,
          "cabinCameraState": True,
          "peripheralState": True,
          "deviceState": True,
          "pandaStates": True,
        },
        logMonoTime={"wideRoadCameraState": lmt_ns, "cabinCameraState": lmt_ns},
        _data={
          "wideRoadCameraState": wide_msg,
          "cabinCameraState": cabin_msg,
          "peripheralState": ps_msg,
          "deviceState": ds_msg,
          "pandaStates": panda_msg,
        },
      )
      sm.__getitem__ = lambda self_s, k: self_s._data[k]  # type: ignore[attr-defined]
      # Use dict-like wrapper since SimpleNamespace doesn't use instance __getitem__
      class _SM:
        def __init__(self, upd, lmt, data):
          self.updated = upd
          self.logMonoTime = lmt
          self._data = data
        def __getitem__(self, k):
          return self._data[k]

      cc._process_submaster(_SM(sm.updated, sm.logMonoTime, sm._data), t)
      t += 0.05

    summ = cc.summary()
    wide = summ["cameras"]["wideRoadCameraState"]
    self.assertEqual(wide["frames"], 21)
    self.assertEqual(wide["dropped"], 1)
    self.assertAlmostEqual(wide["fps"], 20.0, places=1)
    self.assertAlmostEqual(wide["proc_ms_p50"], 1.2, places=2)
    self.assertAlmostEqual(wide["eof_to_pub_ms_p50"], 2.5, places=2)
    self.assertEqual(summ["fan_rpm_avg"], 3100)
    self.assertAlmostEqual(summ["fan_pwm_pct_avg"], 42.0, places=1)
    self.assertAlmostEqual(summ["panda_fan_power_avg"], 40.0, places=1)
    self.assertAlmostEqual(summ["harness_power_w_avg"], 5.49, places=2)

  def test_end_to_end_run_and_compare_cli(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      root_a = Path(td) / "base_sys"
      root_b = Path(td) / "new_sys"
      for root, pw_uw, gov, gpu_gov, gpu_freq, cmdline in (
        (root_a, "-6200000", "performance", "performance", "710000000", "console=ttyMSM0 clk_ignore_unused pd_ignore_unused"),
        (root_b, "-4350000", "schedutil", "simple_ondemand", "596000000", "console=ttyMSM0"),
      ):
        _write_file(root, "/proc/version", "Linux version 7.3.9-mici")
        _write_file(root, "/proc/cmdline", cmdline)
        _write_file(root, "/sys/class/power_supply/bms/power_now", pw_uw)
        _write_file(root, "/sys/class/power_supply/bms/voltage_now", "3850000")
        _write_file(root, "/sys/class/power_supply/bms/current_now", "-1200000")
        _write_file(root, "/sys/class/devfreq/5000000.gpu/cur_freq", gpu_freq)
        _write_file(root, "/sys/class/devfreq/5000000.gpu/governor", gpu_gov)
        _write_file(root, "/sys/devices/virtual/thermal/thermal_zone0/type", "gpu-top-thermal")
        _write_file(root, "/sys/devices/virtual/thermal/thermal_zone0/temp", "68000" if root == root_a else "56000")
        stat_lines = ["cpu 100 0 100 800 0 0 0 0 0 0"] + [_make_proc_stat_line(f"cpu{c}", 100, 900) for c in range(8)]
        _write_file(root, "/proc/stat", "\n".join(stat_lines))
        for c in range(8):
          _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpufreq/scaling_cur_freq", "1689600")
          _write_file(root, f"/sys/devices/system/cpu/cpu{c}/cpufreq/scaling_governor", gov)
          _write_file(root, f"/sys/devices/system/cpu/cpu{c}/online", "1")
        _write_file(root, "/sys/kernel/debug/qcom_stats/stats", "AOSD\n\tCount :10\n\tAccumulated Duration :0\n")

      base_json = Path(td) / "base.json"
      new_json = Path(td) / "new.json"
      md_out = Path(td) / "diff.md"

      bench.run_benchmark(0.05, 0.02, "baseline_739", str(base_json), env=bench.SysEnv(root=root_a), use_cereal=False, quiet=True)
      bench.run_benchmark(0.05, 0.02, "gpu_isp_schedutil", str(new_json), env=bench.SysEnv(root=root_b), use_cereal=False, quiet=True)

      proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "mici_power_bench.py"), "--compare", str(base_json), str(new_json), "--md-out", str(md_out)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
      )
      self.assertEqual(proc.returncode, 0, proc.stderr)
      self.assertIn("baseline_739", proc.stdout)
      self.assertIn("gpu_isp_schedutil", proc.stdout)
      self.assertIn("-1.850 W", proc.stdout)
      self.assertIn("clk_ignore_unused", proc.stdout)
      self.assertTrue(md_out.exists())
      md_text = md_out.read_text(encoding="utf-8")
      self.assertIn("| SoM Power Avg |", md_text)
      self.assertIn("performance", md_text)
      self.assertIn("simple_ondemand", md_text)

  def test_compare_full_metrics_and_partial_missing_fields(self) -> None:
    rep_a = {
      "label": "vamos_baseline",
      "duration_s": 180.0,
      "cmdline": "console=ttyMSM0 clk_ignore_unused",
      "summary": {
        "som_power_w_avg": 5.800,
        "som_power_w_p95": 6.100,
        "ina_power_w_avg": None,
        "cpu_little_avg_pct": 38.0,
        "cpu_gold_avg_pct": 64.0,
        "cpu_total_avg_pct": 408.0,
        "cpu_little_freq_avg_mhz": 1689.6,
        "cpu_gold_freq_avg_mhz": 1689.6,
        "cpu_little_deep_idle_pct": 12.0,
        "cpu_gold_deep_idle_pct": 5.0,
        "gpu_governor": "performance",
        "gpu_busy_avg_pct": 22.0,
        "gpu_freq_avg_mhz": 710.0,
        "gpu_proc_avg_pct": {"modeld_tinygrad": 18.0, "dmonitoringmodeld": 4.0},
        "proc_cpu_avg_pct": {"camerad": 155.0, "camerad:camss-0": 58.0, "camerad:camss-1": 55.0, "camerad:camss-2": 42.0, "modeld_tinygrad": 18.0},
        "qcom_stats": {"available": False},
        "max_thermal_avg_c": 69.5,
        "cereal": None,
      },
    }
    rep_b = {
      "label": "linux739_vfe170_gpu_isp",
      "duration_s": 180.0,
      "cmdline": "console=ttyMSM0",
      "summary": {
        "som_power_w_avg": 3.950,
        "som_power_w_p95": 4.120,
        "ina_power_w_avg": None,
        "cpu_little_avg_pct": 22.5,
        "cpu_gold_avg_pct": 14.0,
        "cpu_total_avg_pct": 146.0,
        "cpu_little_freq_avg_mhz": 902.4,
        "cpu_gold_freq_avg_mhz": 1152.0,
        "cpu_little_deep_idle_pct": 58.0,
        "cpu_gold_deep_idle_pct": 74.0,
        "gpu_governor": "simple_ondemand",
        "gpu_busy_avg_pct": 24.5,
        "gpu_freq_avg_mhz": 520.0,
        "gpu_proc_avg_pct": {"modeld_tinygrad": 18.0, "dmonitoringmodeld": 4.0, "camerad": 2.5},
        "proc_cpu_avg_pct": {"camerad": 4.2, "camerad:camss-0": 0.9, "camerad:camss-1": 0.9, "camerad:camss-2": 2.1, "modeld_tinygrad": 17.5},
        "qcom_stats": {"available": True, "aosd_residency_pct": 14.2, "cxsd_residency_pct": 0.0},
        "max_thermal_avg_c": 56.2,
        "cereal": {
          "fan_rpm_avg": 1850,
          "fan_pwm_pct_avg": 25.0,
          "harness_power_w_avg": 4.650,
          "cameras": {
            "wideRoadCameraState": {"frames": 3600, "dropped": 0, "drop_pct": 0.0, "fps": 20.0, "proc_ms_p99": 0.4, "eof_to_pub_ms_p99": 1.1},
            "narrowRoadCameraState": {"frames": 3600, "dropped": 0, "drop_pct": 0.0, "fps": 20.0, "proc_ms_p99": 0.4, "eof_to_pub_ms_p99": 1.2},
            "cabinCameraState": {"frames": 3600, "dropped": 0, "drop_pct": 0.0, "fps": 20.0, "proc_ms_p99": 1.5, "eof_to_pub_ms_p99": 2.4},
          },
        },
      },
    }
    cmp_res = bench.build_comparison(rep_a, rep_b)
    self.assertIn("camerad:camss-0", cmp_res["markdown"])
    self.assertIn("wideRoad FPS", cmp_res["markdown"])
    self.assertIn("qcom_stats AOSD Residency", cmp_res["markdown"])
    self.assertIn("Per-Process GPU%", cmp_res["terminal"])
    self.assertEqual(cmp_res["cmdline_removed"], ["clk_ignore_unused"])


# ---------------------------------------------------------------------------
# 3. verify_vfe170_pix.py Unit Tests
# ---------------------------------------------------------------------------

class TestVerifyVfe170Pix(unittest.TestCase):
  def _make_base_offroad_root(self, root: Path) -> None:
    _write_file(root, "/data/params/d/IsOffroad", "1\n")
    _write_file(root, "/sys/kernel/debug/clk/cam_cc_camnoc_axi_clk/clk_rate", "320000000\n")
    _write_file(root, "/sys/kernel/debug/clk/cam_cc_ife_0_clk/clk_rate", "404000000\n")
    _write_file(root, "/proc/device-tree/soc@0/camss@acb3000/interconnect-names", b"ahb\x00hf_0_mnoc\x00hf_1_mnoc\x00sf_mnoc\x00")
    _write_file(root, "/sys/kernel/debug/pm_genpd/pm_genpd_summary", GENPD_SUMMARY_CLEAN)
    _write_file(root, "/dev/dri/renderD128", "")
    _write_file(root, "/sys/class/devfreq/5000000.gpu/governor", "simple_ondemand\n")
    _write_file(root, "/sys/class/devfreq/5000000.gpu/cur_freq", "596000000\n")
    _write_file(root, "/proc/stat", "cpu 100 0 100 800 0 0 0 0 0 0\n")

  def test_offroad_safety_guard_blocks_all_onroad_signals(self) -> None:
    # 1. IsOffroad == "0"
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      _write_file(root, "/data/params/d/IsOffroad", "0\n")
      cmds_called: list[list[str]] = []
      env = vfe.DeviceEnv(root=root, cmd_runner=lambda c, t: (cmds_called.append(c), vfe.CmdResult(0, "", ""))[1], disable_cereal=True)
      rc = vfe.main(["--stage", "2", "--vfe", "0", "--stop-camerad"], env=env)
      self.assertEqual(rc, 2)
      self.assertEqual(cmds_called, [], "Must never run media-ctl or kill when IsOffroad=0!")

    # 2. IsOnroad == "1"
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      _write_file(root, "/data/params/d/IsOnroad", "1\n")
      st = vfe.check_offroad_safety(vfe.DeviceEnv(root=root, disable_cereal=True))
      self.assertFalse(st.is_safe_offroad)

    # 3. Active driving process (`controlsd` / `selfdrived`)
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      _write_file(root, "/data/params/d/IsOffroad", "1\n")
      _write_file(root, "/proc/555/comm", "selfdrived\n")
      _write_file(root, "/proc/555/cmdline", "python\x00selfdrive/selfdrived/selfdrived.py\x00")
      st = vfe.check_offroad_safety(vfe.DeviceEnv(root=root, disable_cereal=True))
      self.assertFalse(st.is_safe_offroad)
      self.assertTrue(any("selfdrived" in r for r in st.reasons))

    # 4. Cereal reports deviceState.started / vEgo / ignition
    class _FakeCereal:
      def __init__(self, started=False, v_ego=0.0, ign=False):
        self._started = started
        self._v_ego = v_ego
        self._ign = ign
      def SubMaster(self, socks):
        outer = self
        class _SM:
          def __init__(self):
            self.updated = {k: True for k in socks}
            self.recv_frame = {k: 1 for k in socks}
          def update(self, timeout=0):
            pass
          def __getitem__(self, k):
            if k == "deviceState":
              return SimpleNamespace(started=outer._started)
            if k == "carState":
              return SimpleNamespace(vEgo=outer._v_ego)
            if k == "pandaStates":
              return [SimpleNamespace(ignitionLine=outer._ign, ignitionCan=False)]
            return SimpleNamespace()
        return _SM()

    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      _write_file(root, "/data/params/d/IsOffroad", "1\n")
      self.assertFalse(vfe.check_offroad_safety(vfe.DeviceEnv(root=root, cereal_mod=_FakeCereal(started=True))).is_safe_offroad)
      self.assertFalse(vfe.check_offroad_safety(vfe.DeviceEnv(root=root, cereal_mod=_FakeCereal(v_ego=8.5))).is_safe_offroad)
      self.assertFalse(vfe.check_offroad_safety(vfe.DeviceEnv(root=root, cereal_mod=_FakeCereal(ign=True))).is_safe_offroad)
      self.assertTrue(vfe.check_offroad_safety(vfe.DeviceEnv(root=root, cereal_mod=_FakeCereal())).is_safe_offroad)

    # 5. Offroad with camerad running: blocked without --stop-camerad, stops cleanly with --stop-camerad
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      _write_file(root, "/data/params/d/IsOffroad", "1\n")
      _write_file(root, "/proc/777/comm", "camerad\n")
      _write_file(root, "/proc/777/cmdline", "/data/openpilot/system/camerad/camerad\x00")
      cmds: list[list[str]] = []
      env = vfe.DeviceEnv(root=root, cmd_runner=lambda c, t: (cmds.append(c), vfe.CmdResult(0, "", ""))[1], disable_cereal=True)
      allowed_no, _, _ = vfe.enforce_offroad_guard(env, stop_camerad=False)
      self.assertFalse(allowed_no)
      self.assertEqual(cmds, [])
      allowed_yes, _, _ = vfe.enforce_offroad_guard(env, stop_camerad=True)
      self.assertTrue(allowed_yes)
      self.assertEqual(cmds, [["kill", "-TERM", "777"]])

  def test_stage1_pass_and_failure_cases(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      self._make_base_offroad_root(root)
      dmesg_ok = "[   12.345] qcom-camss acb3000.camss: vfe170 DMI readback self-test PASSED (0 mismatches across 670 entries)\n"

      def runner_ok(cmd: list[str], timeout: float) -> vfe.CmdResult:
        if cmd[:1] == ["media-ctl"] and "-p" in cmd:
          return vfe.CmdResult(0, REALISTIC_MEDIA_CTL_P, "")
        if cmd[:1] == ["dmesg"]:
          return vfe.CmdResult(0, dmesg_ok, "")
        if cmd[:1] == ["v4l2-ctl"] and "--list-formats-ext" in cmd:
          return vfe.CmdResult(0, V4L2_LIST_FORMATS_NV12_OK, "")
        if cmd[:1] == ["v4l2-ctl"] and "--list-ctrls" in cmd:
          return vfe.CmdResult(
            0,
            "isp_preset 0x00981b50 (menu) : min=0 max=3 default=0 value=0\n"
            "lens_shading_correction 0x00981b51 (bool) : default=0 value=0\n",
            "",
          )
        return vfe.CmdResult(0, "", "")

      res = vfe.run_stage1(vfe.DeviceEnv(root=root, cmd_runner=runner_ok, disable_cereal=True))
      self.assertTrue(res["passed"], res)
      by_name = {c["name"]: c for c in res["checks"]}
      self.assertEqual(by_name["vfe_pix_entities"]["status"], "PASS")
      self.assertEqual(by_name["dmesg_dmi_selftest"]["status"], "PASS")
      self.assertEqual(by_name["camnoc_axi_and_icc"]["status"], "PASS")
      self.assertEqual(by_name["formats_msm_vfe0_video3"]["status"], "PASS")
      self.assertEqual(by_name["formats_msm_vfe1_video3"]["status"], "PASS")
      self.assertEqual(by_name["vfe_pix_isp_controls"]["status"], "PASS")

      # Failure case: DMI mismatch + missing NV12M
      def runner_fail(cmd: list[str], timeout: float) -> vfe.CmdResult:
        if cmd[:1] == ["media-ctl"] and "-p" in cmd:
          return vfe.CmdResult(0, REALISTIC_MEDIA_CTL_P, "")
        if cmd[:1] == ["dmesg"]:
          return vfe.CmdResult(0, "[ 12.4] qcom-camss: vfe170 DMI readback self-test FAILED (3 mismatches)\n", "")
        if cmd[:1] == ["v4l2-ctl"] and "--list-formats-ext" in cmd:
          return vfe.CmdResult(0, "\t[0]: 'NV12' (Y/UV 4:2:0)\n", "")
        return vfe.CmdResult(0, "", "")

      res_fail = vfe.run_stage1(vfe.DeviceEnv(root=root, cmd_runner=runner_fail, disable_cereal=True))
      self.assertFalse(res_fail["passed"])
      by_name_f = {c["name"]: c for c in res_fail["checks"]}
      self.assertEqual(by_name_f["dmesg_dmi_selftest"]["status"], "FAIL")
      self.assertEqual(by_name_f["formats_msm_vfe0_video3"]["status"], "FAIL")

      # Direct DMI regex edge cases: "0 mismatches" must PASS; "1 mismatch" and bare "mismatch" must FAIL
      self.assertEqual(vfe.scan_dmesg_dmi_selftest(["[1.0] vfe170 DMI readback self-test PASSED (0 mismatches)"])[0], "PASS")
      self.assertEqual(vfe.scan_dmesg_errors(["[1.0] vfe170 DMI readback self-test PASSED (0 mismatches)"]), [])
      self.assertEqual(vfe.scan_dmesg_dmi_selftest(["[1.0] vfe170 DMI readback 1 mismatch at bank 9"])[0], "FAIL")
      self.assertEqual(vfe.scan_dmesg_dmi_selftest(["[1.0] vfe170 DMI mismatch at idx 5"])[0], "FAIL")
      self.assertTrue(vfe.scan_dmesg_errors(["[1.0] vfe170 DMI mismatch at idx 5"]))

      # Missing msm_vfe1_pix entity & 80 MHz camnoc_axi warning
      _write_file(root, "/sys/kernel/debug/clk/cam_cc_camnoc_axi_clk/clk_rate", "80000000\n")
      topo_no_vfe1 = REALISTIC_MEDIA_CTL_P.replace("msm_vfe1_pix", "msm_vfe1_missing")
      def runner_missing_ent(cmd: list[str], timeout: float) -> vfe.CmdResult:
        if cmd[:1] == ["media-ctl"] and "-p" in cmd:
          return vfe.CmdResult(0, topo_no_vfe1, "")
        return runner_ok(cmd, timeout)
      res_me = vfe.run_stage1(vfe.DeviceEnv(root=root, cmd_runner=runner_missing_ent, disable_cereal=True))
      self.assertFalse(res_me["passed"])
      by_me = {c["name"]: c for c in res_me["checks"]}
      self.assertEqual(by_me["vfe_pix_entities"]["status"], "FAIL")
      self.assertEqual(by_me["camnoc_axi_and_icc"]["status"], "WARN")

  def test_stage2_tpg_colorbars_pass_png_and_error_detection(self) -> None:
    colorbars_frame = _build_colorbars_nv12(1344, 760, 1408)
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      self._make_base_offroad_root(root)
      png_out = Path(td) / "tpg_preview.png"
      cmds_seen: list[list[str]] = []
      dmesg_lines = ["[  1.0] qcom-camss: probed"]

      def runner(cmd: list[str], timeout: float) -> vfe.CmdResult:
        cmds_seen.append(cmd)
        if cmd[0] == "media-ctl" and "-p" in cmd:
          return vfe.CmdResult(0, REALISTIC_MEDIA_CTL_P, "")
        if cmd[0] == "dmesg":
          return vfe.CmdResult(0, "\n".join(dmesg_lines) + "\n", "")
        if cmd[0] == "v4l2-ctl" and "--list-ctrls-menus" in cmd:
          return vfe.CmdResult(0, V4L2_CTRLS_TPG, "")
        if cmd[0] == "v4l2-ctl" and "--get-fmt-video" in cmd:
          return vfe.CmdResult(0, V4L2_GET_FMT_1344, "")
        if cmd[0] == "v4l2-ctl" and any(a.startswith("--stream-to=") for a in cmd):
          out_f = next(a.split("=", 1)[1] for a in cmd if a.startswith("--stream-to="))
          cnt = int(next(a.split("=", 1)[1] for a in cmd if a.startswith("--stream-count=")))
          Path(out_f).write_bytes(colorbars_frame * cnt)
          dmesg_lines.append("[ 20.1] qcom-camss: vfe170 DMI readback self-test PASSED (0 mismatches)")
          return vfe.CmdResult(0, "", "CAP: ts: 100.000000\nCAP: ts: 100.050000\n")
        return vfe.CmdResult(0, "", "")

      env = vfe.DeviceEnv(root=root, cmd_runner=runner, disable_cereal=True)
      res = vfe.run_stage2(env, vfe_sel="0", frames=4, save_png=str(png_out))
      self.assertTrue(res["passed"], res)
      by_name = {c["name"]: c for c in res["checks"]}
      self.assertEqual(by_name["vfe0_stride_align"]["status"], "PASS")
      self.assertEqual(by_name["vfe0_tpg_colorbars"]["status"], "PASS")
      self.assertEqual(by_name["vfe0_dmesg_clean"]["status"], "PASS")
      # Verify TPG color bar index 2 was selected and disabled back to 0
      self.assertTrue(any("--set-ctrl=test_pattern=2" in c for c in cmds_seen))
      self.assertTrue(any("--set-ctrl=test_pattern=0" in c for c in cmds_seen))

      # Validate genuine PNG file (magic, IHDR 1344x760, zlib-decompressible IDAT, IEND)
      png_bytes = png_out.read_bytes()
      self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
      self.assertEqual(png_bytes[12:16], b"IHDR")
      w, h, depth, ctype = struct.unpack(">IIBB", png_bytes[16:26])
      self.assertEqual((w, h, depth, ctype), (1344, 760, 8, 2))
      # Parse IDAT chunk and verify decompression
      idat_len = struct.unpack(">I", png_bytes[33:37])[0]
      self.assertEqual(png_bytes[37:41], b"IDAT")
      raw_scanlines = zlib.decompress(png_bytes[41:41 + idat_len])
      self.assertEqual(len(raw_scanlines), (1344 * 3 + 1) * 760)

      # Failure test: flat black NV12 frame + dmesg STATUS0_OVERFLOW
      flat_frame = bytes(1408 * (760 + 380))
      dmesg_err = ["[  1.0] qcom-camss: probed"]

      def runner_bad(cmd: list[str], timeout: float) -> vfe.CmdResult:
        if cmd[0] == "media-ctl" and "-p" in cmd:
          return vfe.CmdResult(0, REALISTIC_MEDIA_CTL_P, "")
        if cmd[0] == "dmesg":
          return vfe.CmdResult(0, "\n".join(dmesg_err) + "\n", "")
        if cmd[0] == "v4l2-ctl" and "--get-fmt-video" in cmd:
          return vfe.CmdResult(0, V4L2_GET_FMT_1344, "")
        if cmd[0] == "v4l2-ctl" and any(a.startswith("--stream-to=") for a in cmd):
          out_f = next(a.split("=", 1)[1] for a in cmd if a.startswith("--stream-to="))
          cnt = int(next(a.split("=", 1)[1] for a in cmd if a.startswith("--stream-count=")))
          Path(out_f).write_bytes(flat_frame * cnt)
          dmesg_err.append("[ 30.2] qcom-camss: VFE0 STATUS0_OVERFLOW bus overflow detected!")
          return vfe.CmdResult(0, "", "")
        return vfe.CmdResult(0, "", "")

      res_bad = vfe.run_stage2(vfe.DeviceEnv(root=root, cmd_runner=runner_bad, disable_cereal=True), vfe_sel="0", frames=2)
      self.assertFalse(res_bad["passed"])
      by_name_b = {c["name"]: c for c in res_bad["checks"]}
      self.assertEqual(by_name_b["vfe0_tpg_colorbars"]["status"], "FAIL")
      self.assertEqual(by_name_b["vfe0_dmesg_clean"]["status"], "FAIL")

  def test_stage2_both_vfes_nv12m_venus_2plane(self) -> None:
    # 2-plane Venus NV12M: y_stride=1408, y_slice=768 (1081344 B), uv_slice=384 (540672 B)
    venus_frame = _build_colorbars_nv12(1344, 760, 1408, venus_slice=True)
    v4l2_nv12m_fmt = (
      "Format Video Capture Multiplanar:\n"
      "\tWidth/Height      : 1344/760\n"
      "\tPixel Format      : 'NM12' (Y/UV 4:2:0 (N-C))\n"
      "\tNumber of planes  : 2\n"
      "\tPlane 0           :\n"
      "\t   Bytes per Line : 1408\n"
      "\t   Size Image     : 1081344\n"
      "\tPlane 1           :\n"
      "\t   Bytes per Line : 1408\n"
      "\t   Size Image     : 540672\n"
    )
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      self._make_base_offroad_root(root)
      png_base = Path(td) / "bars.png"

      def runner(cmd: list[str], timeout: float) -> vfe.CmdResult:
        if cmd[0] == "media-ctl" and "-p" in cmd:
          return vfe.CmdResult(0, REALISTIC_MEDIA_CTL_P, "")
        if cmd[0] == "dmesg":
          return vfe.CmdResult(0, "[ 1.0] qcom-camss: ok\n", "")
        if cmd[0] == "v4l2-ctl" and "--list-ctrls-menus" in cmd:
          return vfe.CmdResult(0, V4L2_CTRLS_TPG, "")
        if cmd[0] == "v4l2-ctl" and "--get-fmt-video" in cmd:
          return vfe.CmdResult(0, v4l2_nv12m_fmt, "")
        if cmd[0] == "v4l2-ctl" and any(a.startswith("--stream-to=") for a in cmd):
          out_f = next(a.split("=", 1)[1] for a in cmd if a.startswith("--stream-to="))
          cnt = int(next(a.split("=", 1)[1] for a in cmd if a.startswith("--stream-count=")))
          Path(out_f).write_bytes(venus_frame * cnt)
          return vfe.CmdResult(0, "", "")
        return vfe.CmdResult(0, "", "")

      res = vfe.run_stage2(
        vfe.DeviceEnv(root=root, cmd_runner=runner, disable_cereal=True),
        vfe_sel="both",
        frames=3,
        pixfmt="NV12M",
        save_png=str(png_base),
      )
      self.assertTrue(res["passed"], res)
      self.assertTrue((Path(td) / "bars_vfe0.png").exists())
      self.assertTrue((Path(td) / "bars_vfe1.png").exists())

  def test_stage3_live_os04c10_pix_and_rdi0_compare(self) -> None:
    scene_frame = _build_scene_nv12(1344, 760, 1408)
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      self._make_base_offroad_root(root)
      stat_step = [0]

      def runner(cmd: list[str], timeout: float) -> vfe.CmdResult:
        if cmd[0] == "media-ctl" and "-p" in cmd:
          return vfe.CmdResult(0, REALISTIC_MEDIA_CTL_P, "")
        if cmd[0] == "dmesg":
          return vfe.CmdResult(0, "[ 1.0] qcom-camss: ok\n", "")
        if cmd[0] == "v4l2-ctl" and "--get-fmt-video" in cmd:
          return vfe.CmdResult(0, V4L2_GET_FMT_1344, "")
        if cmd[0] == "v4l2-ctl" and any(a.startswith("--stream-to=") for a in cmd):
          out_f = next(a.split("=", 1)[1] for a in cmd if a.startswith("--stream-to="))
          cnt = int(next(a.split("=", 1)[1] for a in cmd if a.startswith("--stream-count=")))
          # Simulate /proc/stat advancing (low CPU during PIX, slightly higher during RDI0)
          stat_step[0] += 1
          if "/dev/video3" in cmd:
            Path(out_f).write_bytes(scene_frame * cnt)
            _write_file(root, "/proc/stat", "cpu 105 0 105 1790 0 0 0 0 0 0\n")
          else:
            Path(out_f).write_bytes(bytes(4032 * 100))
            _write_file(root, "/proc/stat", "cpu 145 0 145 2710 0 0 0 0 0 0\n")
          ts_out = "\n".join(f"CAP: seq={i} ts: {200.0 + i * 0.05:.6f}" for i in range(cnt))
          return vfe.CmdResult(0, "", ts_out)
        return vfe.CmdResult(0, "", "")

      res = vfe.run_stage3(vfe.DeviceEnv(root=root, cmd_runner=runner, disable_cereal=True), frames=10)
      self.assertTrue(res["passed"], res)
      by_name = {c["name"]: c for c in res["checks"]}
      self.assertEqual(by_name["cam0_pix_fps_cadence"]["status"], "PASS")
      self.assertAlmostEqual(by_name["cam0_pix_fps_cadence"]["data"]["fps"], 20.0, places=1)
      self.assertEqual(by_name["cam0_luma_histogram_sanity"]["status"], "PASS")
      self.assertEqual(by_name["pix_vs_rdi0_comparison"]["status"], "PASS")
      self.assertGreater(by_name["pix_vs_rdi0_comparison"]["data"]["ddr_write_saved_pct"], 70.0)

      # Failure test: slow 10 Hz FPS
      def runner_slow(cmd: list[str], timeout: float) -> vfe.CmdResult:
        r = runner(cmd, timeout)
        if cmd[0] == "v4l2-ctl" and any(a.startswith("--stream-to=") for a in cmd):
          cnt = int(next(a.split("=", 1)[1] for a in cmd if a.startswith("--stream-count=")))
          ts_slow = "\n".join(f"CAP: seq={i} ts: {200.0 + i * 0.10:.6f}" for i in range(cnt))
          return vfe.CmdResult(0, "", ts_slow)
        return r

      res_slow = vfe.run_stage3(vfe.DeviceEnv(root=root, cmd_runner=runner_slow, disable_cereal=True), frames=6, skip_rdi_compare=True)
      self.assertFalse(res_slow["passed"])
      by_name_s = {c["name"]: c for c in res_slow["checks"]}
      self.assertEqual(by_name_s["cam0_pix_fps_cadence"]["status"], "FAIL")

  def test_stage4_dual_pix_soak_and_icp_bps_gdsc_off(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      self._make_base_offroad_root(root)
      cmds_seen: list[list[str]] = []

      def runner(cmd: list[str], timeout: float) -> vfe.CmdResult:
        cmds_seen.append(cmd)
        if cmd[0] == "media-ctl" and "-p" in cmd:
          return vfe.CmdResult(0, REALISTIC_MEDIA_CTL_P, "")
        if cmd[0] == "dmesg":
          return vfe.CmdResult(0, "[ 1.0] qcom-camss: ok\n", "")
        if cmd[0] == "v4l2-ctl" and "--stream-mmap=4" in cmd:
          cnt = int(next(a.split("=", 1)[1] for a in cmd if a.startswith("--stream-count=")))
          ts_out = "\n".join(f"CAP: seq={i} ts: {300.0 + i * 0.05:.6f}" for i in range(cnt))
          return vfe.CmdResult(0, "", ts_out)
        return vfe.CmdResult(0, "", "")

      res = vfe.run_stage4(vfe.DeviceEnv(root=root, cmd_runner=runner, disable_cereal=True), duration_s=0.5)
      self.assertTrue(res["passed"], res)
      by_name = {c["name"]: c for c in res["checks"]}
      self.assertEqual(by_name["icp_bps_gdsc_off_pre"]["status"], "PASS")
      self.assertEqual(by_name["icp_bps_gdsc_off_post"]["status"], "PASS")
      self.assertEqual(by_name["soak_cam0_vfe0_pix"]["status"], "PASS")
      self.assertEqual(by_name["soak_cam1_vfe1_pix"]["status"], "PASS")
      self.assertEqual(by_name["soak_cam2_vfe2_rdi0"]["status"], "PASS")
      # Verify OX03C10 Cam 1 CSID1 VCROP (0,2)/1928x1208 was programmed!
      self.assertTrue(
        any('"msm_csid1":4[crop:(0,2)/1928x1208]' in " ".join(c) for c in cmds_seen),
        f"Expected OX03C10 CSID1 VCROP in cmds: {cmds_seen}",
      )

      # Failure test: bps_gdsc powered ON!
      _write_file(root, "/sys/kernel/debug/pm_genpd/pm_genpd_summary", GENPD_SUMMARY_BPS_LEAK)
      res_leak = vfe.run_stage4(vfe.DeviceEnv(root=root, cmd_runner=runner, disable_cereal=True), duration_s=0.5)
      self.assertFalse(res_leak["passed"])
      by_name_l = {c["name"]: c for c in res_leak["checks"]}
      self.assertEqual(by_name_l["icp_bps_gdsc_off_pre"]["status"], "FAIL")
      self.assertEqual(by_name_l["icp_bps_gdsc_off_post"]["status"], "FAIL")

  def test_stage_all_cli_and_json_report(self) -> None:
    colorbars = _build_colorbars_nv12(1344, 760, 1408)
    scene = _build_scene_nv12(1344, 760, 1408)
    with tempfile.TemporaryDirectory() as td:
      root = Path(td) / "sys"
      self._make_base_offroad_root(root)
      out_json = Path(td) / "verify_all.json"

      def runner(cmd: list[str], timeout: float) -> vfe.CmdResult:
        if cmd[0] == "media-ctl" and "-p" in cmd:
          return vfe.CmdResult(0, REALISTIC_MEDIA_CTL_P, "")
        if cmd[0] == "dmesg":
          return vfe.CmdResult(0, "[ 10.0] qcom-camss: vfe170 DMI readback self-test PASSED (0 mismatches)\n", "")
        if cmd[0] == "v4l2-ctl" and "--list-formats-ext" in cmd:
          return vfe.CmdResult(0, V4L2_LIST_FORMATS_NV12_OK, "")
        if cmd[0] == "v4l2-ctl" and "--list-ctrls-menus" in cmd:
          return vfe.CmdResult(0, V4L2_CTRLS_TPG, "")
        if cmd[0] == "v4l2-ctl" and "--get-fmt-video" in cmd:
          return vfe.CmdResult(0, V4L2_GET_FMT_1344, "")
        if cmd[0] == "v4l2-ctl" and "--stream-mmap=4" in cmd:
          cnt = int(next(a.split("=", 1)[1] for a in cmd if a.startswith("--stream-count=")))
          for a in cmd:
            if a.startswith("--stream-to="):
              out_f = a.split("=", 1)[1]
              if "tpg" in out_f:
                Path(out_f).write_bytes(colorbars * cnt)
              elif "rdi0" in out_f:
                Path(out_f).write_bytes(bytes(4032 * 50))
              else:
                Path(out_f).write_bytes(scene * cnt)
          ts_out = "\n".join(f"CAP: seq={i} ts: {400.0 + i * 0.05:.6f}" for i in range(cnt))
          return vfe.CmdResult(0, "", ts_out)
        return vfe.CmdResult(0, "", "")

      env = vfe.DeviceEnv(root=root, cmd_runner=runner, disable_cereal=True)
      rc = vfe.main(["--stage", "all", "--vfe", "0", "--frames", "4", "--duration", "0.5", "--out", str(out_json)], env=env)
      self.assertEqual(rc, 0)
      report = json.loads(out_json.read_text(encoding="utf-8"))
      self.assertTrue(report["overall_passed"])
      self.assertEqual([s["stage"] for s in report["stages"]], [1, 2, 3, 4])


if __name__ == "__main__":
  unittest.main(verbosity=2)
