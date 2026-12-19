#!/usr/bin/env python3
"""
Comma Four (mici) Power, CPU/GPU Utilization, Sleep Residency, Thermal & Camera Latency Benchmark Harness.

Standalone script (zero external dependencies beyond Python stdlib; optional `cereal` for camera/fan/harness
telemetry). Works on mainline Linux 7.x (`drm/msm` + PMI8998 FG + `qcom_stats` + PSCI `cpuidle`) as well as
legacy 4.9 / `tizi` (`kgsl` + `ina231`) for apples-to-apples A/B comparisons against vamOS or across
kernel/ISP/governor tuning stages.

Usage:
  /usr/local/venv/bin/python mici_power_bench.py --duration 120 --interval 1.0 --label gpu_isp --out bench.json
  /usr/local/venv/bin/python mici_power_bench.py --compare baseline.json gpu_isp.json
  /usr/local/venv/bin/python mici_power_bench.py --compare baseline.json gpu_isp.json --format markdown --md-out diff.md
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import glob
import json
import math
import os
from pathlib import Path
import re
import statistics
import sys
import threading
import time
from typing import Any, Callable


def _import_cereal() -> Any | None:
  for mod_name in ("openpilot.cereal.messaging", "cereal.messaging"):
    try:
      mod = __import__(mod_name, fromlist=["SubMaster"])
      if hasattr(mod, "SubMaster"):
        return mod
    except Exception:
      continue
  return None


messaging = _import_cereal()
HAS_CEREAL = messaging is not None

TARGET_PROCS = (
  "camerad",
  "modeld",
  "modeld_tinygrad",
  "dmonitoringmodeld",
  "encoderd",
  "ui",
  "pandad",
)
CAM_SERVICES = (
  "wideRoadCameraState",
  "narrowRoadCameraState",
  "cabinCameraState",
)
THERMAL_KEYS = (
  "cpu0-thermal",
  "cpu1-thermal",
  "cpu2-thermal",
  "cpu3-thermal",
  "cpu4-thermal",
  "cpu5-thermal",
  "cpu6-thermal",
  "cpu7-thermal",
  "gpu-top-thermal",
  "gpu-bottom-thermal",
  "mem-thermal",
  "pm8998-thermal",
  "pm8005-thermal",
  "intake",
  "exhaust",
  "bottom_soc",
  "gnss",
  # Legacy 4.9 fallback names
  "cpu0-silver-usr",
  "cpu0-gold-usr",
  "gpu0-usr",
  "ddr-usr",
  "pm8998_tz",
)

# Qualcomm XO timer frequency used by qcom_stats (19.2 MHz)
QCOM_XO_FREQ_HZ = 19_200_000.0


class SysEnv:
  """Filesystem abstraction rooted at `/` (or a temporary mock root for host-side unit tests)."""

  def __init__(
    self,
    root: str | Path = "/",
    clk_tck: int | None = None,
    readlink_fn: Callable[[str], str] | None = None,
  ) -> None:
    self.root = Path(root)
    self._is_default_root = str(root) in ("/", "")
    if clk_tck is not None:
      self.clk_tck = clk_tck
    else:
      sysconf = getattr(os, "sysconf", None)
      names = getattr(os, "sysconf_names", {})
      if sysconf is not None and "SC_CLK_TCK" in names:
        self.clk_tck = int(sysconf(names["SC_CLK_TCK"]))
      else:
        self.clk_tck = 100
    self._readlink_fn = readlink_fn

  def p(self, abs_linux_path: str) -> str:
    if self._is_default_root:
      return abs_linux_path
    rel = abs_linux_path.lstrip("/")
    return str(self.root / rel)

  def exists(self, abs_linux_path: str) -> bool:
    return os.path.exists(self.p(abs_linux_path))

  def isdir(self, abs_linux_path: str) -> bool:
    return os.path.isdir(self.p(abs_linux_path))

  def listdir(self, abs_linux_path: str) -> list[str]:
    try:
      return os.listdir(self.p(abs_linux_path))
    except OSError:
      return []

  def glob(self, abs_linux_pattern: str) -> list[str]:
    matches = sorted(glob.glob(self.p(abs_linux_pattern)))
    if self._is_default_root:
      return matches
    prefix = str(self.root)
    out: list[str] = []
    for m in matches:
      rel = os.path.relpath(m, prefix).replace("\\", "/")
      out.append("/" + rel.lstrip("/"))
    return out

  def read_text(self, abs_linux_path: str) -> str | None:
    try:
      with open(self.p(abs_linux_path), "r", encoding="utf-8", errors="replace") as f:
        return f.read().strip()
    except OSError:
      return None

  def read_raw(self, abs_linux_path: str) -> str | None:
    try:
      with open(self.p(abs_linux_path), "r", encoding="utf-8", errors="replace") as f:
        return f.read()
    except OSError:
      return None

  def read_int(self, abs_linux_path: str) -> int | None:
    s = self.read_text(abs_linux_path)
    if s is None:
      return None
    try:
      if s.startswith(("0x", "0X", "-0x", "-0X")):
        return int(s, 16)
      return int(s, 10)
    except ValueError:
      return None

  def readlink(self, abs_linux_path: str) -> str | None:
    real = self.p(abs_linux_path)
    if self._readlink_fn is not None:
      try:
        return self._readlink_fn(abs_linux_path)
      except OSError:
        return None
    try:
      return os.readlink(real)
    except OSError:
      # Fallback for host-side mock trees where symlinks cannot be created:
      # allow a plain file whose contents start with "symlink:" or "/dev/"
      if not self._is_default_root and os.path.isfile(real):
        txt = self.read_text(abs_linux_path)
        if txt:
          if txt.startswith("symlink:"):
            return txt[len("symlink:"):].strip()
          if txt.startswith("/"):
            return txt.strip()
      return None


def pct(vals: list[float], p: float) -> float:
  if not vals:
    return 0.0
  s = sorted(vals)
  idx = min(len(s) - 1, max(0, int(math.ceil((p / 100.0) * len(s))) - 1))
  return s[idx]


def _mean_or_none(vals: list[float], ndigits: int = 3) -> float | None:
  if not vals:
    return None
  return round(statistics.mean(vals), ndigits)


class PowerReader:
  """Reads PMI8998 FG/BMS SoM rail power, optional INA231 hwmon (`tizi`), and USB-C charger telemetry."""

  def __init__(self, env: SysEnv) -> None:
    self.env = env
    self.ina_dir: str | None = None
    for p in env.glob("/sys/class/hwmon/hwmon*/name"):
      name = (env.read_text(p) or "").lower()
      if "ina231" in name or "ina2xx" in name:
        self.ina_dir = os.path.dirname(p).replace("\\", "/")
        break
    self.bms_dir = "/sys/class/power_supply/bms" if env.isdir("/sys/class/power_supply/bms") else None
    self.chg_dir: str | None = None
    for cand in ("/sys/class/power_supply/pmi8998-charger", "/sys/class/power_supply/usb"):
      if env.isdir(cand):
        self.chg_dir = cand
        break

  def sample(self) -> dict[str, float | None]:
    out: dict[str, float | None] = {
      "som_power_w": None,
      "som_voltage_v": None,
      "som_current_a": None,
      "ina_power_w": None,
      "usbin_power_w": None,
    }
    if self.bms_dir:
      v = self.env.read_int(f"{self.bms_dir}/voltage_now")
      i = self.env.read_int(f"{self.bms_dir}/current_now")
      p = self.env.read_int(f"{self.bms_dir}/power_now")
      if v is not None:
        out["som_voltage_v"] = round(v / 1e6, 4)
      if i is not None:
        out["som_current_a"] = round(abs(i) / 1e6, 4)
      if p is not None:
        out["som_power_w"] = round(abs(p) / 1e6, 4)
      elif v is not None and i is not None:
        out["som_power_w"] = round(abs(v * i) / 1e12, 4)

    if self.ina_dir:
      p = self.env.read_int(f"{self.ina_dir}/power1_input")
      if p is not None:
        out["ina_power_w"] = round(abs(p) / 1e6, 4)
      else:
        v_mv = self.env.read_int(f"{self.ina_dir}/in1_input")
        i_ma = self.env.read_int(f"{self.ina_dir}/curr1_input")
        if v_mv is not None and i_ma is not None:
          out["ina_power_w"] = round(abs(v_mv * i_ma) / 1e6, 4)

    if self.chg_dir:
      v = self.env.read_int(f"{self.chg_dir}/voltage_now")
      i = self.env.read_int(f"{self.chg_dir}/current_now")
      if v is not None and i is not None and v > 0:
        out["usbin_power_w"] = round(abs(v * i) / 1e12, 4)
    return out


class CpuTracker:
  """Samples per-core utilization, frequency, governor, and PSCI cpuidle state residency."""

  def __init__(self, env: SysEnv) -> None:
    self.env = env
    self.prev_stat = self._read_proc_stat()
    self.prev_idle = self._read_cpuidle()

  def _read_proc_stat(self) -> dict[int, tuple[int, int]]:
    res: dict[int, tuple[int, int]] = {}
    raw = self.env.read_raw("/proc/stat")
    if not raw:
      return res
    for line in raw.splitlines():
      if line.startswith("cpu") and len(line) > 3 and line[3].isdigit():
        parts = line.split()
        cpu_id = int(parts[0][3:])
        vals = [int(x) for x in parts[1:9]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        total = sum(vals)
        res[cpu_id] = (total - idle, total)
    return res

  def _read_cpuidle(self) -> dict[int, dict[str, int]]:
    """Returns per-cpu mapping of state_key -> accumulated time in microseconds."""
    res: dict[int, dict[str, int]] = {}
    for cpu in range(8):
      states: dict[str, int] = {}
      for p in self.env.glob(f"/sys/devices/system/cpu/cpu{cpu}/cpuidle/state*/time"):
        state_dir = os.path.dirname(p).replace("\\", "/")
        state_id = os.path.basename(state_dir)
        state_name = self.env.read_text(f"{state_dir}/name") or state_id
        val = self.env.read_int(p)
        if val is not None:
          states[f"{state_id}:{state_name}"] = val
      res[cpu] = states
    return res

  def sample(self, dt_s: float) -> dict[str, Any]:
    cur_stat = self._read_proc_stat()
    cur_idle = self._read_cpuidle()
    per_core: dict[str, dict[str, Any]] = {}
    little_utils: list[float] = []
    gold_utils: list[float] = []
    little_freqs: list[float] = []
    gold_freqs: list[float] = []
    little_deep: list[float] = []
    gold_deep: list[float] = []

    cpu_ids = sorted(set(range(8)) | set(cur_stat.keys()))
    for cpu in cpu_ids:
      pb, pt = self.prev_stat.get(cpu, (0, 0))
      cb, ct = cur_stat.get(cpu, (pb, pt))
      dt_tot = ct - pt
      util = (100.0 * max(0, cb - pb) / dt_tot) if dt_tot > 0 else 0.0
      freq_khz = self.env.read_int(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/scaling_cur_freq")
      gov = self.env.read_text(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/scaling_governor")
      online = self.env.read_int(f"/sys/devices/system/cpu/cpu{cpu}/online")
      is_online = 1 if (cpu == 0 or online != 0) else 0

      # Compute per-state cpuidle residency % and aggregate non-WFI deep PSCI idle (state1+)
      prev_states = self.prev_idle.get(cpu, {})
      cur_states = cur_idle.get(cpu, {})
      state_pcts: dict[str, float] = {}
      deep_us = 0
      for skey, sval in sorted(cur_states.items()):
        d_us = max(0, sval - prev_states.get(skey, 0))
        spct = min(100.0, (100.0 * d_us / (dt_s * 1e6))) if dt_s > 0 else 0.0
        state_pcts[skey] = round(spct, 1)
        if not skey.startswith("state0:"):
          deep_us += d_us
      deep_pct = min(100.0, (100.0 * deep_us / (dt_s * 1e6))) if dt_s > 0 else 0.0
      freq_mhz = round(freq_khz / 1000.0, 1) if freq_khz else 0.0

      per_core[f"cpu{cpu}"] = {
        "util_pct": round(util, 2),
        "freq_mhz": freq_mhz,
        "governor": gov or ("online" if is_online else "offline"),
        "online": is_online,
        "psci_deep_idle_pct": round(deep_pct, 1),
        "cpuidle_states_pct": state_pcts,
      }
      if cpu < 4:
        little_utils.append(util)
        if freq_mhz > 0:
          little_freqs.append(freq_mhz)
        little_deep.append(deep_pct)
      else:
        gold_utils.append(util)
        if freq_mhz > 0:
          gold_freqs.append(freq_mhz)
        gold_deep.append(deep_pct)

    self.prev_stat = cur_stat
    self.prev_idle = cur_idle
    return {
      "little_avg_pct": round(statistics.mean(little_utils), 2) if little_utils else 0.0,
      "gold_avg_pct": round(statistics.mean(gold_utils), 2) if gold_utils else 0.0,
      "total_pct": round(sum(little_utils) + sum(gold_utils), 2),
      "little_freq_avg_mhz": round(statistics.mean(little_freqs), 1) if little_freqs else 0.0,
      "gold_freq_avg_mhz": round(statistics.mean(gold_freqs), 1) if gold_freqs else 0.0,
      "little_deep_idle_pct": round(statistics.mean(little_deep), 1) if little_deep else 0.0,
      "gold_deep_idle_pct": round(statistics.mean(gold_deep), 1) if gold_deep else 0.0,
      "cores": per_core,
    }


class QcomStatsTracker:
  """Reads mainline `qcom_stats` AOSD/CXSD (and optional subsystem) sleep residency counters."""

  CANDIDATE_PATHS = (
    "/sys/kernel/debug/qcom_stats/stats",
    "/sys/kernel/debug/qcom_stats/soc_sleep_stats",
    "/sys/kernel/debug/qcom_sleep_stats",
  )
  SUBSYSTEM_PATHS = (
    "/sys/kernel/debug/qcom_stats/subsystem_sleep_stats",
    "/sys/kernel/debug/qcom_stats/master_stats",
  )

  def __init__(self, env: SysEnv) -> None:
    self.env = env
    self.source_path = self._find_stats_path()
    self.subsys_path = self._find_subsys_path()
    self.start_ts = time.monotonic()
    self.start_snap = self.read_snapshot()

  def _find_stats_path(self) -> str | None:
    for cand in self.CANDIDATE_PATHS:
      if self.env.exists(cand):
        return cand
    for pattern in (
      "/sys/devices/platform/soc@0/*qcom_stats*/stats",
      "/sys/devices/platform/*qcom_stats*/stats",
      "/sys/devices/platform/soc@0/*stats*/soc_sleep_stats",
      "/sys/bus/platform/drivers/qcom_stats/*/stats",
    ):
      matches = self.env.glob(pattern)
      if matches:
        return matches[0]
    return None

  def _find_subsys_path(self) -> str | None:
    for cand in self.SUBSYSTEM_PATHS:
      if self.env.exists(cand):
        return cand
    return None

  @staticmethod
  def parse_stats_text(text: str) -> dict[str, dict[str, int]]:
    """
    Parses mainline `drivers/soc/qcom/qcom_stats.c` output, supporting both:
      AOSD
        Count                   :42
        Last Entered At         :123456
        Last Exited At          :123999
        Accumulated Duration    :98765432
    and compact/colon-header variants (`AOSD:`, hex values `0x...`, or `count=...`).
    """
    result: dict[str, dict[str, int]] = {}
    current_mode: str | None = None
    for raw_line in text.splitlines():
      line = raw_line.rstrip()
      if not line.strip():
        continue
      stripped = line.strip()
      # Header line: e.g. "AOSD", "CXSD", "AOSD:", "APSS", "MPSS", "ADSP", "CDSP", "SLPI", "WPSS"
      if not raw_line[0].isspace() and ":" not in stripped:
        current_mode = stripped.upper()
        result.setdefault(current_mode, {})
        continue
      hdr_match = re.match(r"^([A-Za-z0-9_]+)\s*:\s*$", stripped)
      if hdr_match and not raw_line[0].isspace():
        current_mode = hdr_match.group(1).upper()
        result.setdefault(current_mode, {})
        continue
      # Inline "AOSD: count=5 accumulated_duration=12345" style
      inline_hdr = re.match(r"^([A-Z]{3,8})\s*:\s+(.+)$", stripped)
      if inline_hdr and not raw_line[0].isspace() and "=" in inline_hdr.group(2):
        current_mode = inline_hdr.group(1).upper()
        result.setdefault(current_mode, {})
        for kv in inline_hdr.group(2).split():
          if "=" in kv:
            k, v = kv.split("=", 1)
            try:
              result[current_mode][k.strip().lower()] = int(v.strip(), 0)
            except ValueError:
              pass
        continue

      if current_mode is None:
        continue
      if ":" in stripped:
        key_raw, val_raw = stripped.split(":", 1)
        key_norm = re.sub(r"[^a-z0-9]+", "_", key_raw.strip().lower()).strip("_")
        val_tok = val_raw.strip().split()[0] if val_raw.strip() else ""
        try:
          val_int = int(val_tok, 0)
        except ValueError:
          continue
        if key_norm in ("count", "sleep_count"):
          result[current_mode]["count"] = val_int
        elif "accumulated" in key_norm or "duration" in key_norm:
          result[current_mode]["accumulated_duration"] = val_int
        elif "last_entered" in key_norm:
          result[current_mode]["last_entered_at"] = val_int
        elif "last_exited" in key_norm:
          result[current_mode]["last_exited_at"] = val_int
    return {k: v for k, v in result.items() if v}

  def read_snapshot(self) -> dict[str, dict[str, int]]:
    snap: dict[str, dict[str, int]] = {}
    if self.source_path:
      raw = self.env.read_raw(self.source_path)
      if raw:
        snap.update(self.parse_stats_text(raw))
    if self.subsys_path:
      raw_sub = self.env.read_raw(self.subsys_path)
      if raw_sub:
        for k, v in self.parse_stats_text(raw_sub).items():
          snap.setdefault(k, v)
    return snap

  def summarize(self, elapsed_s: float | None = None) -> dict[str, Any]:
    if not self.source_path:
      return {"available": False, "source_path": None, "modes": {}}
    dt_s = elapsed_s if (elapsed_s is not None and elapsed_s > 0) else max(1e-6, time.monotonic() - self.start_ts)
    end_snap = self.read_snapshot()
    modes: dict[str, dict[str, Any]] = {}
    for mode in sorted(set(self.start_snap.keys()) | set(end_snap.keys())):
      s0 = self.start_snap.get(mode, {})
      s1 = end_snap.get(mode, {})
      c0, c1 = s0.get("count", 0), s1.get("count", 0)
      d0, d1 = s0.get("accumulated_duration", 0), s1.get("accumulated_duration", 0)
      dc = max(0, c1 - c0)
      dd_ticks = max(0, d1 - d0)
      dd_s = dd_ticks / QCOM_XO_FREQ_HZ
      res_pct = min(100.0, 100.0 * dd_s / dt_s) if dt_s > 0 else 0.0
      modes[mode] = {
        "count_start": c0,
        "count_end": c1,
        "count_delta": dc,
        "duration_delta_s": round(dd_s, 3),
        "residency_pct": round(res_pct, 2),
      }
    out: dict[str, Any] = {
      "available": bool(modes),
      "source_path": self.source_path,
      "modes": modes,
    }
    for key in ("AOSD", "CXSD"):
      if key in modes:
        out[f"{key.lower()}_count_delta"] = modes[key]["count_delta"]
        out[f"{key.lower()}_residency_pct"] = modes[key]["residency_pct"]
    return out


class ProcessTracker:
  """Tracks CPU% (100% = 1 full core) for key openpilot processes and camerad `camss-*` threads."""

  def __init__(self, env: SysEnv, clock_fn: Callable[[], float] = time.monotonic) -> None:
    self.env = env
    self.clock_fn = clock_fn
    self.clk_tck = env.clk_tck
    self.prev_ticks = self._scan()
    self.prev_ts = self.clock_fn()

  @staticmethod
  def _match_name(comm: str, cmdline: str) -> str | None:
    if comm == "camerad" or "/camerad" in cmdline or "system/camerad" in cmdline:
      return "camerad"
    if "dmonitoringmodeld" in cmdline or comm == "dmonitoringmode":
      return "dmonitoringmodeld"
    if "modeld_v2/modeld" in cmdline or "modeld_v2/./modeld" in cmdline or "modeld_tinygrad" in cmdline:
      return "modeld_tinygrad"
    if "selfdrive.modeld.modeld" in cmdline or "selfdrive/modeld/modeld" in cmdline or comm == "modeld":
      return "modeld"
    if comm == "encoderd" or "/encoderd" in cmdline:
      return "encoderd"
    if "selfdrive.ui.ui" in cmdline or "selfdrive/ui/ui" in cmdline or comm == "_ui":
      return "ui"
    if comm == "pandad" or "pandad" in cmdline:
      return "pandad"
    return None

  @staticmethod
  def _parse_proc_stat_ticks(stat: str) -> int | None:
    rparen = stat.rfind(")")
    if rparen < 0:
      return None
    fields = stat[rparen + 2:].split()
    if len(fields) > 13:
      try:
        return int(fields[11]) + int(fields[12])
      except ValueError:
        return None
    return None

  def _scan(self) -> dict[str, int]:
    ticks: dict[str, int] = defaultdict(int)
    for pid in self.env.listdir("/proc"):
      if not pid.isdigit():
        continue
      comm = self.env.read_text(f"/proc/{pid}/comm")
      if not comm:
        continue
      cmdline_raw = self.env.read_raw(f"/proc/{pid}/cmdline") or ""
      cmdline = cmdline_raw.replace("\x00", " ").strip()
      key = self._match_name(comm, cmdline)
      if not key:
        continue
      stat = self.env.read_text(f"/proc/{pid}/stat")
      if not stat:
        continue
      pticks = self._parse_proc_stat_ticks(stat)
      if pticks is not None:
        ticks[key] += pticks
      if key == "camerad":
        task_dir = f"/proc/{pid}/task"
        for tid in self.env.listdir(task_dir):
          if not tid.isdigit():
            continue
          tcomm = self.env.read_text(f"{task_dir}/{tid}/comm") or ""
          if tcomm.startswith("camss-") or tcomm.startswith("gpu-isp") or tcomm.startswith("cam_isp"):
            tstat = self.env.read_text(f"{task_dir}/{tid}/stat") or ""
            tticks = self._parse_proc_stat_ticks(tstat)
            if tticks is not None:
              ticks[f"camerad:{tcomm}"] += tticks
    return dict(ticks)

  def sample(self) -> dict[str, float]:
    now = self.clock_fn()
    cur = self._scan()
    dt = max(1e-6, now - self.prev_ts)
    out: dict[str, float] = {}
    for name in sorted(set(cur.keys()) | set(TARGET_PROCS)):
      if name in cur and name in self.prev_ticks:
        d_ticks = max(0, cur[name] - self.prev_ticks[name])
        out[name] = round(100.0 * (d_ticks / self.clk_tck) / dt, 2)
      elif name in cur:
        out[name] = 0.0
    self.prev_ticks, self.prev_ts = cur, now
    return out


class GpuTracker:
  """Reads mainline `drm/msm` fdinfo per-client GPU busy% + devfreq clock, with KGSL fallback."""

  DEVFREQ_DIR = "/sys/class/devfreq/5000000.gpu"
  KGSL_DIR = "/sys/class/kgsl/kgsl-3d0"

  def __init__(self, env: SysEnv, clock_ns_fn: Callable[[], int] = time.monotonic_ns) -> None:
    self.env = env
    self.clock_ns_fn = clock_ns_fn
    self.devfreq_dir = self._find_devfreq_dir()
    self.prev_clients: dict[str, tuple[int, str]] = {}
    self.prev_ns = self.clock_ns_fn()
    self.prev_clients = self._read_drm_clients()

  def _find_devfreq_dir(self) -> str:
    if self.env.isdir(self.DEVFREQ_DIR):
      return self.DEVFREQ_DIR
    for cand in self.env.glob("/sys/class/devfreq/*gpu*"):
      if self.env.isdir(cand):
        return cand
    return self.DEVFREQ_DIR

  @staticmethod
  def _parse_drm_engine_ns(val_str: str) -> int | None:
    parts = val_str.strip().split()
    if not parts:
      return None
    try:
      num = float(parts[0])
    except ValueError:
      return None
    unit = parts[1].lower() if len(parts) > 1 else "ns"
    if unit == "ns":
      return int(num)
    if unit in ("us", "µs"):
      return int(num * 1_000)
    if unit == "ms":
      return int(num * 1_000_000)
    if unit == "s":
      return int(num * 1_000_000_000)
    return int(num)

  def _read_drm_clients(self) -> dict[str, tuple[int, str]]:
    clients: dict[str, tuple[int, str]] = {}
    for pid in self.env.listdir("/proc"):
      if not pid.isdigit():
        continue
      fd_dir = f"/proc/{pid}/fd"
      fds = self.env.listdir(fd_dir)
      if not fds:
        continue
      proc_name: str | None = None
      for fd in fds:
        target = self.env.readlink(f"{fd_dir}/{fd}")
        if not target or not target.startswith("/dev/dri/"):
          continue
        fdinfo = self.env.read_raw(f"/proc/{pid}/fdinfo/{fd}")
        if not fdinfo:
          continue
        cid: str | None = None
        gpu_ns: int | None = None
        for line in fdinfo.splitlines():
          if line.startswith("drm-client-id:"):
            cid = line.split(":", 1)[1].strip()
          elif line.startswith("drm-engine-gpu:") or line.startswith("drm-engine-render:"):
            gpu_ns = self._parse_drm_engine_ns(line.split(":", 1)[1])
        if cid is not None and gpu_ns is not None:
          if proc_name is None:
            cmd = (self.env.read_raw(f"/proc/{pid}/cmdline") or "").replace("\x00", " ").strip()
            comm = self.env.read_text(f"/proc/{pid}/comm") or pid
            proc_name = ProcessTracker._match_name(comm, cmd) or comm
          prev_ns_val = clients.get(cid, (-1, proc_name))[0]
          if gpu_ns >= prev_ns_val:
            clients[cid] = (gpu_ns, proc_name)
    return clients

  def sample(self) -> dict[str, Any]:
    now_ns = self.clock_ns_fn()
    dt_ns = max(1, now_ns - self.prev_ns)
    cur_freq = self.env.read_int(f"{self.devfreq_dir}/cur_freq")
    min_freq = self.env.read_int(f"{self.devfreq_dir}/min_freq")
    max_freq = self.env.read_int(f"{self.devfreq_dir}/max_freq")
    gov = self.env.read_text(f"{self.devfreq_dir}/governor")
    total_busy_pct = 0.0
    per_proc: dict[str, float] = defaultdict(float)
    backend = "drm-fdinfo"

    kgsl_busy_path = f"{self.KGSL_DIR}/gpubusy"
    if self.env.exists(kgsl_busy_path):
      backend = "kgsl"
      raw = self.env.read_text(kgsl_busy_path)
      if raw:
        parts = raw.split()
        if len(parts) >= 2:
          try:
            u, t = int(parts[0]), int(parts[1])
            total_busy_pct = min(100.0, (100.0 * u / t)) if t > 0 else 0.0
          except ValueError:
            pass
      kgsl_clk = self.env.read_int(f"{self.KGSL_DIR}/gpuclk")
      if kgsl_clk is not None:
        cur_freq = kgsl_clk
      if gov is None:
        gov = self.env.read_text(f"{self.KGSL_DIR}/devfreq/governor")
    else:
      cur_clients = self._read_drm_clients()
      total_ns = 0
      for cid, (ns, pname) in cur_clients.items():
        prev_ns_val = self.prev_clients.get(cid, (None, ""))[0]
        if prev_ns_val is not None and ns > prev_ns_val:
          d_ns = ns - prev_ns_val
          total_ns += d_ns
          per_proc[pname] += 100.0 * d_ns / dt_ns
      total_busy_pct = min(100.0, 100.0 * total_ns / dt_ns)
      self.prev_clients = cur_clients
      if not cur_clients and cur_freq is None:
        backend = "none"

    self.prev_ns = now_ns
    return {
      "backend": backend,
      "busy_pct": round(total_busy_pct, 2),
      "freq_mhz": round(cur_freq / 1e6, 1) if cur_freq else 0.0,
      "min_freq_mhz": round(min_freq / 1e6, 1) if min_freq else None,
      "max_freq_mhz": round(max_freq / 1e6, 1) if max_freq else None,
      "governor": gov or "unknown",
      "per_process_pct": {k: round(v, 2) for k, v in sorted(per_proc.items())},
    }


def read_thermals(env: SysEnv) -> dict[str, float]:
  zones: dict[str, float] = {}
  for z in env.glob("/sys/devices/virtual/thermal/thermal_zone*"):
    ztype = env.read_text(f"{z}/type")
    temp = env.read_int(f"{z}/temp")
    if ztype and temp is not None and ztype in THERMAL_KEYS and temp > -100_000:
      zones[ztype] = round(temp / 1000.0, 1)
  return zones


class CerealCollector:
  """Background thread collecting camera FPS/drops/latency, fan RPM/PWM, and 12V harness power."""

  def __init__(self, messaging_mod: Any | None = None, enabled: bool = True) -> None:
    self.messaging_mod = messaging_mod if messaging_mod is not None else messaging
    self.enabled = enabled and (self.messaging_mod is not None)
    self.lock = threading.Lock()
    self.stop_evt = threading.Event()
    self.cam_stats: dict[str, dict[str, Any]] = {
      c: {
        "frames": 0,
        "dropped": 0,
        "last_fid": None,
        "proc_ms": [],
        "eof_to_pub_ms": [],
        "t0": None,
        "t1": None,
      }
      for c in CAM_SERVICES
    }
    self.fan_rpm: list[int] = []
    self.fan_pwm_pct: list[int] = []
    self.panda_fan_power: list[int] = []
    self.harness_power_w: list[float] = []
    self.thread: threading.Thread | None = None

  def start(self) -> None:
    if not self.enabled:
      return
    self.thread = threading.Thread(target=self._run, daemon=True)
    self.thread.start()

  def stop(self) -> None:
    self.stop_evt.set()
    if self.thread:
      self.thread.join(timeout=2.0)

  def _process_submaster(self, sm: Any, now: float) -> None:
    with self.lock:
      for c in CAM_SERVICES:
        if sm.updated.get(c, False):
          st = self.cam_stats[c]
          msg = sm[c]
          fid = int(msg.frameId)
          if st["last_fid"] is not None and fid > st["last_fid"] + 1:
            st["dropped"] += (fid - st["last_fid"] - 1)
          st["last_fid"] = fid
          st["frames"] += 1
          if st["t0"] is None:
            st["t0"] = now
          st["t1"] = now
          proc_time = getattr(msg, "processingTime", 0.0)
          if proc_time and proc_time > 0:
            st["proc_ms"].append(float(proc_time) * 1000.0)
          ts_eof = getattr(msg, "timestampEof", 0)
          lmt = sm.logMonoTime.get(c, 0) if isinstance(sm.logMonoTime, dict) else sm.logMonoTime[c]
          if ts_eof and lmt and lmt > ts_eof:
            dt_ms = (lmt - ts_eof) * 1e-6
            if 0.0 < dt_ms < 250.0:
              st["eof_to_pub_ms"].append(dt_ms)

      if sm.updated.get("peripheralState", False):
        ps = sm["peripheralState"]
        rpm = getattr(ps, "fanSpeedRpm", None)
        if rpm is not None:
          self.fan_rpm.append(int(rpm))
        volts_mv = getattr(ps, "voltage", 0)
        curr_ma = getattr(ps, "current", 0)
        if volts_mv > 0 and curr_ma > 0:
          self.harness_power_w.append((volts_mv * curr_ma) / 1e6)

      if sm.updated.get("pandaStates", False):
        pstates = sm["pandaStates"]
        if pstates:
          fp = getattr(pstates[0], "fanPower", None)
          if fp is not None:
            self.panda_fan_power.append(int(fp))

      if sm.updated.get("deviceState", False):
        ds = sm["deviceState"]
        fpct = getattr(ds, "fanSpeedPercentDesired", None)
        if fpct is not None:
          self.fan_pwm_pct.append(int(fpct))

  def _run(self) -> None:
    socks = list(CAM_SERVICES) + ["peripheralState", "pandaStates", "deviceState"]
    sm = self.messaging_mod.SubMaster(socks)
    while not self.stop_evt.is_set():
      sm.update(100)
      self._process_submaster(sm, time.monotonic())

  def summary(self) -> dict[str, Any]:
    with self.lock:
      cams: dict[str, dict[str, Any]] = {}
      for c, st in self.cam_stats.items():
        span = (st["t1"] - st["t0"]) if (st["t0"] is not None and st["t1"] is not None and st["t1"] > st["t0"]) else 0.0
        total_exp = st["frames"] + st["dropped"]
        cams[c] = {
          "frames": st["frames"],
          "dropped": st["dropped"],
          "drop_pct": round(100.0 * st["dropped"] / total_exp, 3) if total_exp > 0 else 0.0,
          "fps": round((st["frames"] - 1) / span, 2) if (span > 0 and st["frames"] > 1) else 0.0,
          "proc_ms_avg": round(statistics.mean(st["proc_ms"]), 2) if st["proc_ms"] else 0.0,
          "proc_ms_p50": round(pct(st["proc_ms"], 50), 2),
          "proc_ms_p95": round(pct(st["proc_ms"], 95), 2),
          "proc_ms_p99": round(pct(st["proc_ms"], 99), 2),
          "eof_to_pub_ms_p50": round(pct(st["eof_to_pub_ms"], 50), 2),
          "eof_to_pub_ms_p95": round(pct(st["eof_to_pub_ms"], 95), 2),
          "eof_to_pub_ms_p99": round(pct(st["eof_to_pub_ms"], 99), 2),
        }
      return {
        "cameras": cams,
        "fan_rpm_avg": round(statistics.mean(self.fan_rpm), 0) if self.fan_rpm else None,
        "fan_rpm_max": max(self.fan_rpm) if self.fan_rpm else None,
        "fan_pwm_pct_avg": round(statistics.mean(self.fan_pwm_pct), 1) if self.fan_pwm_pct else None,
        "panda_fan_power_avg": round(statistics.mean(self.panda_fan_power), 1) if self.panda_fan_power else None,
        "harness_power_w_avg": round(statistics.mean(self.harness_power_w), 3) if self.harness_power_w else None,
        "harness_power_w_p95": round(pct(self.harness_power_w, 95), 3) if self.harness_power_w else None,
      }


def run_benchmark(
  duration_s: float,
  interval_s: float,
  label: str,
  out_path: str | None = None,
  env: SysEnv | None = None,
  use_cereal: bool = True,
  quiet: bool = False,
  cereal_collector: CerealCollector | None = None,
) -> dict[str, Any]:
  env = env or SysEnv()
  pwr = PowerReader(env)
  cpu = CpuTracker(env)
  proc = ProcessTracker(env)
  gpu = GpuTracker(env)
  qstats = QcomStatsTracker(env)
  cereal = cereal_collector if cereal_collector is not None else CerealCollector(enabled=use_cereal)
  cereal.start()

  samples: list[dict[str, Any]] = []
  t_start = time.monotonic()
  next_t = t_start + interval_s

  if not quiet:
    print(
      f"[{label}] Sampling for {duration_s:.1f}s "
      f"(interval={interval_s:.2f}s, cereal={cereal.enabled}, qcom_stats={qstats.source_path is not None})..."
    )
  try:
    while True:
      now = time.monotonic()
      if now - t_start >= duration_s and samples:
        break
      sleep_s = next_t - now
      if sleep_s > 0:
        time.sleep(min(sleep_s, max(0.0, duration_s - (now - t_start))))
      next_t += interval_s
      t_now = time.monotonic()
      rec = {
        "t_s": round(t_now - t_start, 2),
        "power": pwr.sample(),
        "cpu": cpu.sample(interval_s),
        "procs_cpu_pct": proc.sample(),
        "gpu": gpu.sample(),
        "thermals_c": read_thermals(env),
      }
      samples.append(rec)
      if not quiet:
        pw_som = rec["power"]["som_power_w"]
        pw_ina = rec["power"]["ina_power_w"]
        pw = pw_som if pw_som is not None else (pw_ina if pw_ina is not None else 0.0)
        cam_cpu = rec["procs_cpu_pct"].get("camerad", 0.0)
        mdl_cpu = rec["procs_cpu_pct"].get("modeld", rec["procs_cpu_pct"].get("modeld_tinygrad", 0.0))
        max_t = max(rec["thermals_c"].values(), default=0.0)
        print(
          f"  t={rec['t_s']:5.1f}s | SoM={pw:5.2f}W | "
          f"CPU L={rec['cpu']['little_avg_pct']:4.1f}% G={rec['cpu']['gold_avg_pct']:4.1f}% "
          f"(camerad={cam_cpu:5.1f}% modeld={mdl_cpu:4.1f}%) | "
          f"GPU={rec['gpu']['busy_pct']:4.1f}%@{rec['gpu']['freq_mhz']:5.1f}MHz | maxT={max_t:4.1f}C"
        )
      if t_now - t_start >= duration_s:
        break
  except KeyboardInterrupt:
    pass
  finally:
    cereal.stop()

  elapsed_s = max(1e-3, time.monotonic() - t_start)
  qstats_summary = qstats.summarize(elapsed_s=elapsed_s)

  som_w = [s["power"]["som_power_w"] for s in samples if s["power"]["som_power_w"] is not None]
  ina_w = [s["power"]["ina_power_w"] for s in samples if s["power"]["ina_power_w"] is not None]
  usb_w = [s["power"]["usbin_power_w"] for s in samples if s["power"]["usbin_power_w"] is not None]
  gpu_b = [s["gpu"]["busy_pct"] for s in samples]
  gpu_f = [s["gpu"]["freq_mhz"] for s in samples]
  l_cpu = [s["cpu"]["little_avg_pct"] for s in samples]
  g_cpu = [s["cpu"]["gold_avg_pct"] for s in samples]
  tot_cpu = [s["cpu"]["total_pct"] for s in samples]
  l_freq = [s["cpu"]["little_freq_avg_mhz"] for s in samples if s["cpu"]["little_freq_avg_mhz"] > 0]
  g_freq = [s["cpu"]["gold_freq_avg_mhz"] for s in samples if s["cpu"]["gold_freq_avg_mhz"] > 0]
  l_idle = [s["cpu"]["little_deep_idle_pct"] for s in samples]
  g_idle = [s["cpu"]["gold_deep_idle_pct"] for s in samples]

  proc_avgs = {
    k: round(statistics.mean([s["procs_cpu_pct"].get(k, 0.0) for s in samples]), 2)
    for k in sorted({pk for s in samples for pk in s["procs_cpu_pct"]})
  }
  gpu_proc_avgs = {
    k: round(statistics.mean([s["gpu"]["per_process_pct"].get(k, 0.0) for s in samples]), 2)
    for k in sorted({pk for s in samples for pk in s["gpu"]["per_process_pct"]})
  }
  therm_avgs = {
    k: round(statistics.mean([s["thermals_c"][k] for s in samples if k in s["thermals_c"]]), 1)
    for k in sorted({tk for s in samples for tk in s["thermals_c"]})
  }
  last_cores = samples[-1]["cpu"]["cores"] if samples else {}
  cpu_govs = {
    "little": last_cores.get("cpu0", {}).get("governor", "unknown"),
    "gold": last_cores.get("cpu4", {}).get("governor", "unknown"),
  }
  gpu_gov = samples[-1]["gpu"]["governor"] if samples else "unknown"
  gpu_backend = samples[-1]["gpu"]["backend"] if samples else "none"

  cereal_summary = cereal.summary() if cereal.enabled else None

  report: dict[str, Any] = {
    "schema_version": 2,
    "label": label,
    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    "kernel": env.read_text("/proc/version"),
    "cmdline": env.read_text("/proc/cmdline"),
    "duration_s": round(elapsed_s, 2),
    "interval_s": interval_s,
    "sample_count": len(samples),
    "summary": {
      "som_power_w_avg": _mean_or_none(som_w, 3),
      "som_power_w_p95": round(pct(som_w, 95), 3) if som_w else None,
      "ina_power_w_avg": _mean_or_none(ina_w, 3),
      "usbin_power_w_avg": _mean_or_none(usb_w, 3),
      "cpu_little_avg_pct": _mean_or_none(l_cpu, 2),
      "cpu_gold_avg_pct": _mean_or_none(g_cpu, 2),
      "cpu_total_avg_pct": _mean_or_none(tot_cpu, 2),
      "cpu_little_freq_avg_mhz": _mean_or_none(l_freq, 1),
      "cpu_gold_freq_avg_mhz": _mean_or_none(g_freq, 1),
      "cpu_little_deep_idle_pct": _mean_or_none(l_idle, 1),
      "cpu_gold_deep_idle_pct": _mean_or_none(g_idle, 1),
      "cpu_governors": cpu_govs,
      "gpu_backend": gpu_backend,
      "gpu_governor": gpu_gov,
      "gpu_busy_avg_pct": _mean_or_none(gpu_b, 2),
      "gpu_freq_avg_mhz": _mean_or_none(gpu_f, 1),
      "gpu_proc_avg_pct": gpu_proc_avgs,
      "proc_cpu_avg_pct": proc_avgs,
      "qcom_stats": qstats_summary,
      "thermals_avg_c": therm_avgs,
      "max_thermal_avg_c": max(therm_avgs.values()) if therm_avgs else None,
      "cereal": cereal_summary,
    },
    "samples": samples,
  }

  if not quiet:
    print("\n=== SUMMARY ===")
    print(json.dumps(report["summary"], indent=2))
  if out_path:
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if not quiet:
      print(f"Saved full report to {out_path}")
  return report


def _fmt_num(val: float | int | None, fmt: str = ".2f", suffix: str = "") -> str:
  if val is None:
    return "N/A"
  return f"{val:{fmt}}{suffix}"


def _fmt_delta(va: float | int | None, vb: float | int | None, fmt: str = "+.2f", suffix: str = "", show_pct: bool = True) -> str:
  if va is None or vb is None:
    return "N/A"
  diff = vb - va
  s = f"{diff:{fmt}}{suffix}"
  if show_pct and abs(va) > 1e-9:
    rel = 100.0 * diff / va
    s += f" ({rel:+.1f}%)"
  return s


def _diff_cmdline(cmd_a: str | None, cmd_b: str | None) -> tuple[list[str], list[str]]:
  toks_a = set((cmd_a or "").split())
  toks_b = set((cmd_b or "").split())
  removed = sorted(toks_a - toks_b)
  added = sorted(toks_b - toks_a)
  return removed, added


def build_comparison(report_a: dict[str, Any], report_b: dict[str, Any]) -> dict[str, Any]:
  """Builds structured comparison rows plus rendered Terminal and Markdown A/B diff tables."""
  la = report_a.get("label", "base")
  lb = report_b.get("label", "new")
  sa = report_a.get("summary", {})
  sb = report_b.get("summary", {})

  rows: list[tuple[str, str, str, str]] = []

  def add_row(name: str, va: float | int | None, vb: float | int | None, fmt: str = ".2f", suffix: str = "", show_pct: bool = True, skip_if_both_none: bool = False) -> None:
    if skip_if_both_none and va is None and vb is None:
      return
    dfmt = "+" + fmt if not fmt.startswith("+") else fmt
    rows.append((name, _fmt_num(va, fmt, suffix), _fmt_num(vb, fmt, suffix), _fmt_delta(va, vb, dfmt, suffix, show_pct=show_pct)))

  # Power
  add_row("SoM Power Avg", sa.get("som_power_w_avg"), sb.get("som_power_w_avg"), ".3f", " W")
  add_row("SoM Power P95", sa.get("som_power_w_p95"), sb.get("som_power_w_p95"), ".3f", " W", skip_if_both_none=True)
  add_row("INA231 Power Avg", sa.get("ina_power_w_avg"), sb.get("ina_power_w_avg"), ".3f", " W", skip_if_both_none=True)
  ca = sa.get("cereal") or {}
  cb = sb.get("cereal") or {}
  add_row("12V Harness Power Avg", ca.get("harness_power_w_avg"), cb.get("harness_power_w_avg"), ".3f", " W", skip_if_both_none=True)

  # CPU
  add_row("CPU Little Avg (0-3)", sa.get("cpu_little_avg_pct"), sb.get("cpu_little_avg_pct"), ".2f", "%")
  add_row("CPU Gold Avg (4-7)", sa.get("cpu_gold_avg_pct"), sb.get("cpu_gold_avg_pct"), ".2f", "%")
  add_row("CPU Total (0-7 sum)", sa.get("cpu_total_avg_pct"), sb.get("cpu_total_avg_pct"), ".2f", "%", skip_if_both_none=True)
  add_row("CPU Little Freq Avg", sa.get("cpu_little_freq_avg_mhz"), sb.get("cpu_little_freq_avg_mhz"), ".1f", " MHz", skip_if_both_none=True)
  add_row("CPU Gold Freq Avg", sa.get("cpu_gold_freq_avg_mhz"), sb.get("cpu_gold_freq_avg_mhz"), ".1f", " MHz", skip_if_both_none=True)
  add_row("PSCI Deep Idle (Little)", sa.get("cpu_little_deep_idle_pct"), sb.get("cpu_little_deep_idle_pct"), ".1f", "%", show_pct=False, skip_if_both_none=True)
  add_row("PSCI Deep Idle (Gold)", sa.get("cpu_gold_deep_idle_pct"), sb.get("cpu_gold_deep_idle_pct"), ".1f", "%", show_pct=False, skip_if_both_none=True)

  # qcom_stats AOSD/CXSD
  qa = sa.get("qcom_stats") or {}
  qb = sb.get("qcom_stats") or {}
  add_row("qcom_stats AOSD Residency", qa.get("aosd_residency_pct"), qb.get("aosd_residency_pct"), ".2f", "%", show_pct=False, skip_if_both_none=True)
  add_row("qcom_stats CXSD Residency", qa.get("cxsd_residency_pct"), qb.get("cxsd_residency_pct"), ".2f", "%", show_pct=False, skip_if_both_none=True)

  # GPU
  add_row("GPU Busy Avg", sa.get("gpu_busy_avg_pct"), sb.get("gpu_busy_avg_pct"), ".2f", "%")
  add_row("GPU Freq Avg", sa.get("gpu_freq_avg_mhz"), sb.get("gpu_freq_avg_mhz"), ".1f", " MHz")
  gov_a = sa.get("gpu_governor", "N/A")
  gov_b = sb.get("gpu_governor", "N/A")
  if gov_a != "N/A" or gov_b != "N/A":
    rows.append(("GPU Governor", str(gov_a), str(gov_b), "changed" if gov_a != gov_b else "same"))

  # Thermals & Fan
  add_row("Max SoC Thermal Avg", sa.get("max_thermal_avg_c"), sb.get("max_thermal_avg_c"), ".1f", " C", show_pct=False, skip_if_both_none=True)
  add_row("Fan RPM Avg", ca.get("fan_rpm_avg"), cb.get("fan_rpm_avg"), ".0f", " RPM", show_pct=False, skip_if_both_none=True)
  add_row("Fan PWM Avg", ca.get("fan_pwm_pct_avg"), cb.get("fan_pwm_pct_avg"), ".1f", "%", show_pct=False, skip_if_both_none=True)

  # Per-process CPU%
  pa = sa.get("proc_cpu_avg_pct") or {}
  pb = sb.get("proc_cpu_avg_pct") or {}
  proc_rows: list[tuple[str, str, str, str]] = []
  for pname in sorted(set(pa.keys()) | set(pb.keys())):
    va, vb = pa.get(pname, 0.0), pb.get(pname, 0.0)
    proc_rows.append((pname, _fmt_num(va, ".2f", "%"), _fmt_num(vb, ".2f", "%"), _fmt_delta(va, vb, "+.2f", "%", show_pct=False)))

  # Per-process GPU%
  gpa = sa.get("gpu_proc_avg_pct") or {}
  gpb = sb.get("gpu_proc_avg_pct") or {}
  gpu_proc_rows: list[tuple[str, str, str, str]] = []
  for pname in sorted(set(gpa.keys()) | set(gpb.keys())):
    va, vb = gpa.get(pname, 0.0), gpb.get(pname, 0.0)
    gpu_proc_rows.append((pname, _fmt_num(va, ".2f", "%"), _fmt_num(vb, ".2f", "%"), _fmt_delta(va, vb, "+.2f", "%", show_pct=False)))

  # Camera latency / FPS rows
  cam_rows: list[tuple[str, str, str, str]] = []
  cams_a = ca.get("cameras") or {}
  cams_b = cb.get("cameras") or {}
  for cname in CAM_SERVICES:
    da = cams_a.get(cname)
    db = cams_b.get(cname)
    if not da and not db:
      continue
    if (da or {}).get("frames", 0) == 0 and (db or {}).get("frames", 0) == 0:
      continue
    short = cname.replace("CameraState", "")
    cam_rows.append((f"{short} FPS", _fmt_num((da or {}).get("fps"), ".2f", " Hz"), _fmt_num((db or {}).get("fps"), ".2f", " Hz"), _fmt_delta((da or {}).get("fps"), (db or {}).get("fps"), "+.2f", " Hz", show_pct=False)))
    cam_rows.append((f"{short} Drop%", _fmt_num((da or {}).get("drop_pct"), ".3f", "%"), _fmt_num((db or {}).get("drop_pct"), ".3f", "%"), _fmt_delta((da or {}).get("drop_pct"), (db or {}).get("drop_pct"), "+.3f", "%", show_pct=False)))
    cam_rows.append((f"{short} proc_ms P99", _fmt_num((da or {}).get("proc_ms_p99"), ".2f", " ms"), _fmt_num((db or {}).get("proc_ms_p99"), ".2f", " ms"), _fmt_delta((da or {}).get("proc_ms_p99"), (db or {}).get("proc_ms_p99"), "+.2f", " ms")))
    cam_rows.append((f"{short} eof_to_pub P99", _fmt_num((da or {}).get("eof_to_pub_ms_p99"), ".2f", " ms"), _fmt_num((db or {}).get("eof_to_pub_ms_p99"), ".2f", " ms"), _fmt_delta((da or {}).get("eof_to_pub_ms_p99"), (db or {}).get("eof_to_pub_ms_p99"), "+.2f", " ms")))

  removed_cmd, added_cmd = _diff_cmdline(report_a.get("cmdline"), report_b.get("cmdline"))

  # Render Terminal table
  def _term_table(title: str, trows: list[tuple[str, str, str, str]]) -> list[str]:
    if not trows:
      return []
    w0 = max(len("Metric"), max(len(r[0]) for r in trows))
    w1 = max(len(la), max(len(r[1]) for r in trows))
    w2 = max(len(lb), max(len(r[2]) for r in trows))
    w3 = max(len("Delta"), max(len(r[3]) for r in trows))
    sep = f"+-{'-' * w0}-+-{'-' * w1}-+-{'-' * w2}-+-{'-' * w3}-+"
    lines = [
      f"\n{title}",
      sep,
      f"| {'Metric':<{w0}} | {la:>{w1}} | {lb:>{w2}} | {'Delta':>{w3}} |",
      sep,
    ]
    for r in trows:
      lines.append(f"| {r[0]:<{w0}} | {r[1]:>{w1}} | {r[2]:>{w2}} | {r[3]:>{w3}} |")
    lines.append(sep)
    return lines

  term_lines = [
    f"=== A/B Power & Performance Comparison: {la}  -->  {lb} ===",
    f"  Duration : {report_a.get('duration_s', '?')}s  -->  {report_b.get('duration_s', '?')}s",
  ]
  if removed_cmd or added_cmd:
    term_lines.append(f"  Cmdline -: {' '.join(removed_cmd) if removed_cmd else '(none)'}")
    term_lines.append(f"  Cmdline +: {' '.join(added_cmd) if added_cmd else '(none)'}")
  term_lines.extend(_term_table("System Power, CPU, GPU, Sleep & Thermals", rows))
  term_lines.extend(_term_table("Per-Process CPU% (100% = 1 core)", proc_rows))
  term_lines.extend(_term_table("Per-Process GPU% (drm-engine-gpu)", gpu_proc_rows))
  term_lines.extend(_term_table("Camera Pipeline (cereal)", cam_rows))

  # Render Markdown table (PR-ready)
  def _md_table(title: str, trows: list[tuple[str, str, str, str]]) -> list[str]:
    if not trows:
      return []
    lines = [
      f"\n#### {title}\n",
      f"| Metric | `{la}` | `{lb}` | Delta |",
      "| :--- | ---: | ---: | ---: |",
    ]
    for r in trows:
      lines.append(f"| {r[0]} | {r[1]} | {r[2]} | **{r[3]}** |")
    return lines

  md_lines = [
    f"### Comma Four (`mici`) A/B Power & Performance Diff: `{la}` vs `{lb}`",
    "",
    f"- **Duration:** `{report_a.get('duration_s', '?')}s` vs `{report_b.get('duration_s', '?')}s`",
  ]
  if removed_cmd:
    md_lines.append(f"- **Removed cmdline flags:** `{' '.join(removed_cmd)}`")
  if added_cmd:
    md_lines.append(f"- **Added cmdline flags:** `{' '.join(added_cmd)}`")
  md_lines.extend(_md_table("System Power, CPU, GPU, Sleep & Thermals", rows))
  md_lines.extend(_md_table("Per-Process CPU% (100% = 1 core)", proc_rows))
  md_lines.extend(_md_table("Per-Process GPU% (`drm-engine-gpu`)", gpu_proc_rows))
  md_lines.extend(_md_table("Camera Pipeline (`cereal`)", cam_rows))

  return {
    "terminal": "\n".join(term_lines),
    "markdown": "\n".join(md_lines),
    "rows": rows,
    "proc_rows": proc_rows,
    "gpu_proc_rows": gpu_proc_rows,
    "cam_rows": cam_rows,
    "cmdline_removed": removed_cmd,
    "cmdline_added": added_cmd,
  }


def compare_reports(
  path_a: str,
  path_b: str,
  fmt: str = "both",
  md_out: str | None = None,
) -> dict[str, Any]:
  a = json.loads(Path(path_a).read_text(encoding="utf-8"))
  b = json.loads(Path(path_b).read_text(encoding="utf-8"))
  res = build_comparison(a, b)
  if fmt in ("both", "terminal"):
    print(res["terminal"])
  if fmt in ("both", "markdown"):
    if fmt == "both":
      print("\n--- MARKDOWN (PR-READY) ---\n")
    print(res["markdown"])
  if md_out:
    Path(md_out).parent.mkdir(parents=True, exist_ok=True)
    Path(md_out).write_text(res["markdown"] + "\n", encoding="utf-8")
    print(f"\nSaved Markdown diff to {md_out}")
  return res


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
  ap = argparse.ArgumentParser(
    description="Comma Four (mici) Power, CPU/GPU Utilization, Sleep Residency, Thermal & Camera Latency Benchmark Harness"
  )
  ap.add_argument("--duration", type=float, default=60.0, help="Benchmark sampling duration in seconds (default: 60)")
  ap.add_argument("--interval", type=float, default=1.0, help="Sampling interval in seconds (default: 1.0)")
  ap.add_argument("--label", type=str, default="run", help="Label for this benchmark run (e.g. baseline_739, gpu_isp)")
  ap.add_argument("--out", type=str, default=None, help="Output JSON report path")
  ap.add_argument("--compare", nargs=2, metavar=("BASE_JSON", "NEW_JSON"), help="Compare two JSON benchmark reports")
  ap.add_argument(
    "--format",
    choices=("both", "terminal", "markdown"),
    default="both",
    help="Output format for --compare (default: both)",
  )
  ap.add_argument("--md-out", type=str, default=None, help="Optional file path to save Markdown diff when using --compare")
  ap.add_argument("--sys-root", type=str, default="/", help="Root prefix for /sys and /proc (default: /; override for mocked tests)")
  ap.add_argument("--no-cereal", action="store_true", help="Disable cereal subscription even if installed")
  ap.add_argument("--quiet", action="store_true", help="Suppress per-sample stdout progress lines")
  return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
  args = parse_args(argv)
  if args.compare:
    compare_reports(args.compare[0], args.compare[1], fmt=args.format, md_out=args.md_out)
    return 0
  env = SysEnv(root=args.sys_root)
  run_benchmark(
    duration_s=args.duration,
    interval_s=args.interval,
    label=args.label,
    out_path=args.out,
    env=env,
    use_cereal=not args.no_cereal,
    quiet=args.quiet,
  )
  return 0


if __name__ == "__main__":
  sys.exit(main())
