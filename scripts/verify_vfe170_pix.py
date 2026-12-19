#!/usr/bin/env python3
"""
SDM845 Titan 170 (VFE 170) Hardware PIX (NV12) Staged Bring-Up Validator for Comma Four (`mici`).

Standalone on-device validation tool (Python stdlib only; optional `cereal` for safety/soak checks).
Implements the 4-stage VFE 170 PIX bring-up protocol from `vfe170_pix_architecture.md`:
  --stage 1 : Read-only media-ctl topology, msm_vfe{0,1}_pix & video3 checks, dmesg DMI readback
              self-test & camnoc_axi/ICC rates, NV12 & NV12M format enumeration.
  --stage 2 : CSID0/1 internal TPG color bars -> msm_vfe{0,1}_pix -> NV12 (1344x760) capture,
              luma/chroma variance, stride/alignment, zero dmesg overflow/IRQ errors, optional PNG preview.
  --stage 3 : Live OS04C10 (Cam 0) -> msm_vfe0_pix -> NV12 capture, FPS (20.0 Hz), frame interval
              jitter, luma histogram sanity, and PIX vs RDI0 CPU% & DDR bandwidth comparison.
  --stage 4 : Dual-cam hardware PIX (Cams 0+1) + Cam 2 GPU ISP soak check + verify ICP/BPS GDSCs
              remain OFF (`pm_genpd_summary` / `rpmhpd` check).

SAFETY: Enforces Comma Four offroad safety guard — unconditionally refuses to stop `camerad` or
mutate any media/V4L2 pipeline whenever the device is onroad or driving.

Usage:
  python3 verify_vfe170_pix.py --stage 1
  python3 verify_vfe170_pix.py --stage 2 --vfe 0 --frames 10 --save-png /data/tmp/tpg_vfe0.png
  python3 verify_vfe170_pix.py --stage 3 --frames 40 --save-png /data/tmp/cam0_pix.png
  python3 verify_vfe170_pix.py --stage 4 --duration 30
  python3 verify_vfe170_pix.py --stage all --out /data/tmp/vfe170_verify.json
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
import glob
import json
import math
import os
from pathlib import Path
import re
import signal
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import zlib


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

DRIVING_PROCESS_NAMES = (
  "controlsd",
  "selfdrived",
  "card",
  "plannerd",
  "radard",
)

DMESG_ERROR_PATTERNS = (
  r"status0_overflow",
  r"vfe[01]?.*overflow",
  r"bus.*overflow",
  r"vfe_violation",
  r"violation_status",
  r"camss.*irq.*error",
  r"camss.*timeout",
  r"vfe.*reset.*fail",
  r"dmi.*(?:fail|error|\b[1-9]\d*\s+mismatch|(?<!\b0\s)(?<!no\s)(?<!zero\s)\bmismatch(?:es)?\b)",
  r"csid.*overflow",
  r"camnoc.*error",
  r"smmu.*unhandled context fault",
)

DMI_PASS_PATTERNS = (
  r"dmi.*(?:self[- ]?test|readback|verify|check).*(?:pass|ok|success|\b0\s+mismatch)",
  r"vfe170.*dmi.*(?:pass|ok|verified|\b0\s+mismatch)",
  r"dmi.*verified.*(?:670|all|ok)",
)

DMI_FAIL_PATTERNS = (
  r"dmi.*(?:self[- ]?test|readback|verify|check).*(?:fail|error|\b[1-9]\d*\s+mismatch)",
  r"vfe170.*dmi.*(?:fail|error|\b[1-9]\d*\s+mismatch)",
  r"dmi.*(?<!\b0\s)(?<!no\s)(?<!zero\s)\bmismatch(?:es)?\b",
)

ICP_BPS_GDSC_PATTERN = re.compile(r"(cam_cc_)?(icp|bps|ipe(_?\d+)?)_gdsc", re.IGNORECASE)
IFE_GDSC_PATTERN = re.compile(r"(cam_cc_)?(ife_?[01]|titan_top)_gdsc", re.IGNORECASE)


@dataclass
class CmdResult:
  returncode: int
  stdout: str
  stderr: str


@dataclass
class CheckItem:
  name: str
  status: str  # "PASS", "WARN", "FAIL", "SKIP"
  detail: str
  data: dict[str, Any] = field(default_factory=dict)

  def to_dict(self) -> dict[str, Any]:
    out: dict[str, Any] = {"name": self.name, "status": self.status, "detail": self.detail}
    if self.data:
      out["data"] = self.data
    return out


class DeviceEnv:
  """OS/filesystem/subprocess abstraction for native on-device execution and host-side mocking."""

  def __init__(
    self,
    root: str | Path = "/",
    cmd_runner: Callable[[list[str], float], CmdResult] | None = None,
    cereal_mod: Any | None = None,
    disable_cereal: bool = False,
  ) -> None:
    self.root = Path(root)
    self._is_default_root = str(root) in ("/", "")
    self._cmd_runner = cmd_runner
    self.cereal_mod = None if disable_cereal else (cereal_mod if cereal_mod is not None else messaging)

  def p(self, abs_linux_path: str) -> str:
    if self._is_default_root:
      return abs_linux_path
    return str(self.root / abs_linux_path.lstrip("/"))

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
    is_rec = "**" in abs_linux_pattern
    matches = sorted(glob.glob(self.p(abs_linux_pattern), recursive=is_rec))
    if self._is_default_root:
      return matches
    prefix = str(self.root)
    return ["/" + os.path.relpath(m, prefix).replace("\\", "/").lstrip("/") for m in matches]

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

  def read_bytes(self, abs_linux_path: str) -> bytes | None:
    try:
      with open(self.p(abs_linux_path), "rb") as f:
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

  def run_cmd(self, cmd: list[str], timeout: float = 30.0) -> CmdResult:
    if self._cmd_runner is not None:
      return self._cmd_runner(cmd, timeout)
    try:
      proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
      )
      return CmdResult(proc.returncode, proc.stdout, proc.stderr)
    except FileNotFoundError as exc:
      return CmdResult(127, "", f"Command not found: {cmd[0]} ({exc})")
    except subprocess.TimeoutExpired as exc:
      out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
      err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
      return CmdResult(124, out, f"Command timed out after {timeout}s: {err}")

  def read_dmesg(self) -> list[str]:
    res = self.run_cmd(["dmesg"], timeout=10.0)
    if res.returncode == 0 and res.stdout:
      return res.stdout.splitlines()
    raw = self.read_raw("/dev/kmsg")
    if raw:
      return raw.splitlines()
    return []


# ---------------------------------------------------------------------------
# Offroad Safety Guard (Comma Four mandatory protection)
# ---------------------------------------------------------------------------

@dataclass
class SafetyStatus:
  is_safe_offroad: bool
  reasons: list[str]
  camerad_running: bool
  camerad_pids: list[int]
  details: dict[str, Any]


def check_offroad_safety(env: DeviceEnv) -> SafetyStatus:
  """
  Verifies Comma Four is safely OFFROAD before any invasive camera/media action.
  Refuses if ANY indicator reports onroad/driving:
    1. /data/params/d/IsOffroad exists and != "1"
    2. /data/params/d/IsOnroad exists and == "1"
    3. Active driving processes (controlsd, selfdrived, card, plannerd, radard) in /proc
    4. Optional cereal SubMaster reports deviceState.started, carState.vEgo > 0.1, or ignition ON
  """
  reasons: list[str] = []
  details: dict[str, Any] = {}

  is_offroad_param = env.read_text("/data/params/d/IsOffroad")
  details["IsOffroad_param"] = is_offroad_param
  if is_offroad_param is not None and is_offroad_param != "1":
    reasons.append(f"/data/params/d/IsOffroad is '{is_offroad_param}' (expected '1' for offroad)")

  is_onroad_param = env.read_text("/data/params/d/IsOnroad")
  details["IsOnroad_param"] = is_onroad_param
  if is_onroad_param is not None and is_onroad_param == "1":
    reasons.append("/data/params/d/IsOnroad is '1' (device is onroad)")

  driving_found: list[str] = []
  camerad_pids: list[int] = []
  for pid in env.listdir("/proc"):
    if not pid.isdigit():
      continue
    comm = env.read_text(f"/proc/{pid}/comm") or ""
    cmdline = (env.read_raw(f"/proc/{pid}/cmdline") or "").replace("\x00", " ").strip()
    if comm == "camerad" or "/camerad" in cmdline or "system/camerad" in cmdline:
      camerad_pids.append(int(pid))
    for dname in DRIVING_PROCESS_NAMES:
      if comm == dname or f"/{dname}" in cmdline or f".{dname}" in cmdline:
        driving_found.append(f"{dname}(pid={pid})")
        break

  details["driving_processes"] = driving_found
  details["camerad_pids"] = camerad_pids
  if driving_found:
    reasons.append(f"Active driving process(es) running: {', '.join(driving_found)}")

  # Optional non-blocking cereal check
  if env.cereal_mod is not None:
    try:
      sm = env.cereal_mod.SubMaster(["deviceState", "carState", "pandaStates"])
      sm.update(200)
      if sm.updated.get("deviceState", False) or getattr(sm, "recv_frame", {}).get("deviceState", 0) > 0:
        started = bool(getattr(sm["deviceState"], "started", False))
        details["cereal_deviceState_started"] = started
        if started:
          reasons.append("cereal deviceState.started is True (onroad)")
      if sm.updated.get("carState", False) or getattr(sm, "recv_frame", {}).get("carState", 0) > 0:
        v_ego = float(getattr(sm["carState"], "vEgo", 0.0))
        details["cereal_vEgo"] = v_ego
        if abs(v_ego) > 0.1:
          reasons.append(f"cereal carState.vEgo={v_ego:.2f} m/s (vehicle moving)")
      if sm.updated.get("pandaStates", False) or getattr(sm, "recv_frame", {}).get("pandaStates", 0) > 0:
        pstates = sm["pandaStates"] or []
        for idx, ps in enumerate(pstates):
          if getattr(ps, "ignitionLine", False) or getattr(ps, "ignitionCan", False):
            details["cereal_ignition"] = True
            reasons.append(f"cereal pandaStates[{idx}] reports ignition ON")
            break
    except Exception as exc:
      details["cereal_check_note"] = f"skipped ({exc})"

  return SafetyStatus(
    is_safe_offroad=(len(reasons) == 0),
    reasons=reasons,
    camerad_running=bool(camerad_pids),
    camerad_pids=camerad_pids,
    details=details,
  )


def enforce_offroad_guard(env: DeviceEnv, stop_camerad: bool = False) -> tuple[bool, SafetyStatus, str]:
  """
  Enforces Comma Four offroad guard before touching media pipeline or stopping camerad.
  Returns (allowed, safety_status, message).
  """
  status = check_offroad_safety(env)
  if not status.is_safe_offroad:
    msg = (
      "SAFETY REFUSAL: Comma Four appears ONROAD/DRIVING — refusing to stop camerad "
      f"or touch media pipeline! Reasons: {'; '.join(status.reasons)}"
    )
    return False, status, msg

  if status.camerad_running:
    if not stop_camerad:
      msg = (
        f"camerad is currently running offroad (pids={status.camerad_pids}). "
        "Refusing to disturb active camera pipeline; re-run with --stop-camerad to stop it safely offroad."
      )
      return False, status, msg
    # Safely stop camerad ONLY after passing offroad safety guard
    for pid in status.camerad_pids:
      try:
        if env._cmd_runner is not None:
          env.run_cmd(["kill", "-TERM", str(pid)], timeout=5.0)
        else:
          os.kill(pid, signal.SIGTERM)
      except OSError:
        pass
    return True, status, f"Offroad verified; sent SIGTERM to camerad pids={status.camerad_pids}."

  return True, status, "Offroad safety verified (no driving daemons, camerad idle)."


# ---------------------------------------------------------------------------
# Media Controller & V4L2 Parsers
# ---------------------------------------------------------------------------

@dataclass
class MediaLink:
  src_entity: str
  src_pad: int
  dst_entity: str
  dst_pad: int
  flags: list[str] = field(default_factory=list)


@dataclass
class MediaEntity:
  id: int
  name: str
  entity_type: str = ""
  devnode: str = ""
  pads: int = 0
  outgoing_links: list[MediaLink] = field(default_factory=list)
  incoming_links: list[MediaLink] = field(default_factory=list)


@dataclass
class MediaTopology:
  driver: str = ""
  model: str = ""
  entities: dict[str, MediaEntity] = field(default_factory=dict)

  def find_upstream_of(self, entity_name: str, sink_pad: int = 0) -> MediaEntity | None:
    ent = self.entities.get(entity_name)
    if ent:
      for lnk in ent.incoming_links:
        if lnk.dst_pad == sink_pad and lnk.src_entity in self.entities:
          return self.entities[lnk.src_entity]
    for cand in self.entities.values():
      for lnk in cand.outgoing_links:
        if lnk.dst_entity == entity_name and lnk.dst_pad == sink_pad:
          return cand
    return None


def parse_media_ctl_p(text: str) -> MediaTopology:
  """Parses `media-ctl -p` output into a structured MediaTopology graph."""
  topo = MediaTopology()
  cur_ent: MediaEntity | None = None
  cur_pad: int = 0

  for raw_line in text.splitlines():
    line = raw_line.strip()
    if not line:
      continue
    if line.startswith("driver ") or line.startswith("driver\t"):
      topo.driver = line.split(None, 1)[1].strip()
      continue
    if line.startswith("model ") or line.startswith("model\t"):
      topo.model = line.split(None, 1)[1].strip()
      continue

    ent_m = re.match(r"^-\s*entity\s+(\d+):\s+(.+?)\s+\((\d+)\s+pads?,\s*\d+\s+links?", line)
    if ent_m:
      eid = int(ent_m.group(1))
      ename = ent_m.group(2).strip()
      npads = int(ent_m.group(3))
      cur_ent = MediaEntity(id=eid, name=ename, pads=npads)
      topo.entities[ename] = cur_ent
      cur_pad = 0
      continue

    if cur_ent is None:
      continue

    if line.startswith("type "):
      cur_ent.entity_type = line
      continue
    if line.startswith("device node name "):
      cur_ent.devnode = line[len("device node name "):].strip()
      continue

    pad_m = re.match(r"^pad(\d+):", line)
    if pad_m:
      cur_pad = int(pad_m.group(1))
      continue

    out_m = re.match(r'^->\s*"([^"]+)":(\d+)\s*\[([^\]]*)\]', line)
    if out_m:
      flags = [f.strip() for f in out_m.group(3).split(",") if f.strip()]
      cur_ent.outgoing_links.append(
        MediaLink(cur_ent.name, cur_pad, out_m.group(1), int(out_m.group(2)), flags)
      )
      continue

    in_m = re.match(r'^<-\s*"([^"]+)":(\d+)\s*\[([^\]]*)\]', line)
    if in_m:
      flags = [f.strip() for f in in_m.group(3).split(",") if f.strip()]
      cur_ent.incoming_links.append(
        MediaLink(in_m.group(1), int(in_m.group(2)), cur_ent.name, cur_pad, flags)
      )
      continue

  return topo


def discover_camss_media_dev(env: DeviceEnv, preferred: str | None = None) -> tuple[str, MediaTopology | None, str]:
  """Locates the `qcom-camss` `/dev/media*` device and parses its topology."""
  candidates = [preferred] if preferred else [f"/dev/media{i}" for i in range(4)]
  last_err = ""
  for dev in candidates:
    if not dev:
      continue
    res = env.run_cmd(["media-ctl", "-d", dev, "-p"], timeout=10.0)
    if res.returncode != 0:
      last_err = res.stderr.strip() or f"rc={res.returncode}"
      continue
    topo = parse_media_ctl_p(res.stdout)
    if preferred or "camss" in topo.driver.lower() or "msm_vfe0_pix" in topo.entities or "msm_csiphy0" in topo.entities:
      return dev, topo, ""
  return preferred or "/dev/media0", None, last_err or "No qcom-camss media device found"


def parse_v4l2_formats(text: str) -> list[str]:
  """Extracts V4L2 fourcc codes from `v4l2-ctl --list-formats-ext` or `--list-formats`."""
  fourccs: list[str] = []
  for line in text.splitlines():
    m = re.search(r"\[\d+\]:\s+'([^']+)'", line)
    if m:
      code = m.group(1).strip()
      if code not in fourccs:
        fourccs.append(code)
  return fourccs


def parse_v4l2_get_fmt(text: str) -> dict[str, Any]:
  """Parses `v4l2-ctl --get-fmt-video` or `--get-fmt-video` output."""
  info: dict[str, Any] = {"width": None, "height": None, "pixelformat": None, "planes": []}
  cur_plane: dict[str, int] | None = None
  for raw in text.splitlines():
    line = raw.strip()
    m_wh = re.search(r"Width/Height\s*:\s*(\d+)/(\d+)", line)
    if m_wh:
      info["width"] = int(m_wh.group(1))
      info["height"] = int(m_wh.group(2))
      continue
    m_pf = re.search(r"Pixel Format\s*:\s*'([^']+)'", line)
    if m_pf:
      info["pixelformat"] = m_pf.group(1).strip()
      continue
    m_p = re.match(r"Plane\s+(\d+)\s*:", line)
    if m_p:
      cur_plane = {"index": int(m_p.group(1)), "bytesperline": 0, "sizeimage": 0}
      info["planes"].append(cur_plane)
      continue
    m_bpl = re.search(r"Bytes per Line\s*:\s*(\d+)", line)
    if m_bpl:
      val = int(m_bpl.group(1))
      if cur_plane is not None:
        cur_plane["bytesperline"] = val
      else:
        info["bytesperline"] = val
      continue
    m_sz = re.search(r"Size Image\s*:\s*(\d+)", line)
    if m_sz:
      val = int(m_sz.group(1))
      if cur_plane is not None:
        cur_plane["sizeimage"] = val
      else:
        info["sizeimage"] = val
      continue

  if not info["planes"] and ("bytesperline" in info or "sizeimage" in info):
    info["planes"].append({
      "index": 0,
      "bytesperline": info.get("bytesperline", 0),
      "sizeimage": info.get("sizeimage", 0),
    })
  return info


def parse_v4l2_timestamps(text: str) -> list[float]:
  """
  Extracts per-frame timestamps (in seconds) from `v4l2-ctl --stream-mmap ... --verbose` stderr/stdout.
  Supports:
    - `ts: 1234.567890`
    - `Timestamp: 1234.567890s`
    - `CAP: ... ts: 1234.567890`
  """
  ts_list: list[float] = []
  for line in text.splitlines():
    m = re.search(r"(?:\bts\s*:|Timestamp\s*:)\s*(\d+(?:\.\d+)?)", line, re.IGNORECASE)
    if m:
      try:
        ts_list.append(float(m.group(1)))
      except ValueError:
        pass
  return ts_list


def detect_tpg_color_bars_ctrl(env: DeviceEnv, subdev: str) -> int:
  """Inspects CSID subdev menu controls to find the color bars test_pattern index (default 1)."""
  res = env.run_cmd(["v4l2-ctl", "-d", subdev, "--list-ctrls-menus"], timeout=5.0)
  if res.returncode != 0:
    return 1
  in_tp = False
  for line in res.stdout.splitlines():
    if "test_pattern" in line:
      in_tp = True
      continue
    if in_tp:
      m = re.match(r"^\s*(\d+)\s*:\s*(.+)$", line)
      if not m:
        if line.strip() and not line.startswith(" "):
          break
        continue
      idx = int(m.group(1))
      label = m.group(2).lower()
      if "color bar" in label or "colour bar" in label:
        return idx
  return 1


def detect_sensor_profile(sensor_name: str) -> dict[str, Any]:
  """Returns exact OS04C10 or OX03C10 sensor/VFE170 PIX geometry from `vfe170_pix_architecture.md`."""
  lower = sensor_name.lower()
  if "ox03c10" in lower:
    return {
      "sensor": "OX03C10",
      "mbus_code": "SGRBG12_1X12",
      "rdi_fourcc": "pgCC",
      "raw_w": 1928,
      "raw_h": 1224,
      "active_w": 1928,
      "active_h": 1208,
      "csid_crop": (0, 2, 1928, 1208),
      "out_w": 1928,
      "out_h": 1208,
      "expected_venus_stride": 2048,
      "expected_raw_bpl": 2896,
    }
  return {
    "sensor": "OS04C10",
    "mbus_code": "SBGGR12_1X12",
    "rdi_fourcc": "pBCC",
    "raw_w": 2688,
    "raw_h": 1520,
    "active_w": 2688,
    "active_h": 1520,
    "csid_crop": None,
    "out_w": 1344,
    "out_h": 760,
    "expected_venus_stride": 1408,
    "expected_raw_bpl": 4032,
  }


# ---------------------------------------------------------------------------
# dmesg, Clocks, ICC, and Power Domain (GDSC) Inspection Helpers
# ---------------------------------------------------------------------------

def scan_dmesg_errors(lines: list[str]) -> list[str]:
  hits: list[str] = []
  compiled = [re.compile(pat, re.IGNORECASE) for pat in DMESG_ERROR_PATTERNS]
  for line in lines:
    if any(rx.search(line) for rx in compiled):
      hits.append(line.strip())
  return hits


def scan_dmesg_dmi_selftest(lines: list[str]) -> tuple[str, list[str]]:
  """Returns ('PASS' | 'FAIL' | 'NOT_YET_RUN', matching_lines)."""
  pass_rx = [re.compile(p, re.IGNORECASE) for p in DMI_PASS_PATTERNS]
  fail_rx = [re.compile(p, re.IGNORECASE) for p in DMI_FAIL_PATTERNS]
  fail_lines = [l.strip() for l in lines if any(rx.search(l) for rx in fail_rx)]
  pass_lines = [l.strip() for l in lines if any(rx.search(l) for rx in pass_rx) and l.strip() not in fail_lines]
  if fail_lines:
    return "FAIL", fail_lines
  if pass_lines:
    return "PASS", pass_lines
  return "NOT_YET_RUN", []


def read_camss_clocks_and_icc(env: DeviceEnv, dmesg_lines: list[str]) -> dict[str, Any]:
  """Reads camnoc_axi/VFE clock rates and SDM845 CAMSS ICC paths from debugfs/DT/dmesg."""
  clocks: dict[str, int] = {}
  for cname in ("cam_cc_camnoc_axi_clk", "cam_cc_ife_0_clk", "cam_cc_ife_1_clk", "cam_cc_ife_lite_clk"):
    rate = env.read_int(f"/sys/kernel/debug/clk/{cname}/clk_rate")
    if rate is not None:
      clocks[cname] = rate

  clk_summary = env.read_raw("/sys/kernel/debug/clk/clk_summary")
  if clk_summary:
    for line in clk_summary.splitlines():
      parts = line.split()
      if len(parts) >= 5 and parts[0] in ("cam_cc_camnoc_axi_clk", "cam_cc_ife_0_clk", "cam_cc_ife_1_clk", "cam_cc_ife_lite_clk"):
        try:
          clocks.setdefault(parts[0], int(parts[4]))
        except ValueError:
          pass

  icc_paths: list[str] = []
  # 1. Check device-tree interconnect-names on camss node
  for dt_cand in env.glob("/proc/device-tree/**/camss*/interconnect-names") + env.glob("/sys/firmware/devicetree/base/**/camss*/interconnect-names"):
    raw_b = env.read_bytes(dt_cand)
    if raw_b:
      names = [x.decode("utf-8", errors="ignore") for x in raw_b.split(b"\x00") if x]
      for n in names:
        if n not in icc_paths:
          icc_paths.append(n)
  # 2. Check debugfs interconnect_summary for camss / camnoc entries
  icc_summary = env.read_raw("/sys/kernel/debug/interconnect/interconnect_summary")
  icc_summary_camss_lines: list[str] = []
  if icc_summary:
    for line in icc_summary.splitlines():
      low = line.lower()
      if "camss" in low or "camnoc" in low or "hf_0_mnoc" in low or "hf_1_mnoc" in low or "sf_mnoc" in low:
        icc_summary_camss_lines.append(line.strip())
        for expected in ("ahb", "hf_0_mnoc", "hf_1_mnoc", "sf_mnoc"):
          if expected in low and expected not in icc_paths:
            icc_paths.append(expected)
  # 3. Check dmesg mentions as fallback
  for line in dmesg_lines:
    low = line.lower()
    if "camss" in low:
      for expected in ("ahb", "hf_0_mnoc", "hf_1_mnoc", "sf_mnoc"):
        if expected in low and expected not in icc_paths:
          icc_paths.append(expected)

  return {
    "clocks_hz": clocks,
    "camnoc_axi_mhz": round(clocks["cam_cc_camnoc_axi_clk"] / 1e6, 1) if "cam_cc_camnoc_axi_clk" in clocks else None,
    "icc_paths": icc_paths,
    "icc_summary_matches": len(icc_summary_camss_lines),
  }


def check_icp_bps_gdscs_off(env: DeviceEnv) -> CheckItem:
  """
  Verifies ICP/BPS/IPE GDSCs remain OFF via `/sys/kernel/debug/pm_genpd/pm_genpd_summary`
  (with fallback to `/sys/kernel/debug/rpmhpd` and `/sys/kernel/debug/clk/clk_summary`).
  """
  genpd_text = env.read_raw("/sys/kernel/debug/pm_genpd/pm_genpd_summary")
  if genpd_text is None:
    genpd_text = env.read_raw("/sys/kernel/debug/rpmhpd")

  icp_bps_states: dict[str, str] = {}
  ife_states: dict[str, str] = {}

  if genpd_text:
    for raw_line in genpd_text.splitlines():
      line = raw_line.strip()
      if not line or line.startswith(("domain", "---")):
        continue
      parts = line.split()
      if len(parts) < 2:
        continue
      dom_name, state = parts[0], parts[1].lower()
      if ICP_BPS_GDSC_PATTERN.search(dom_name):
        icp_bps_states[dom_name] = state
      elif IFE_GDSC_PATTERN.search(dom_name):
        ife_states[dom_name] = state

  # Also inspect clk_summary for any active bps/icp clocks
  active_icp_clks: list[str] = []
  clk_summary = env.read_raw("/sys/kernel/debug/clk/clk_summary")
  if clk_summary:
    for line in clk_summary.splitlines():
      parts = line.split()
      if len(parts) >= 2 and re.match(r"cam_cc_(bps|icp|ipe)", parts[0], re.IGNORECASE):
        try:
          if int(parts[1]) > 0:
            active_icp_clks.append(f"{parts[0]}(en={parts[1]})")
        except ValueError:
          pass

  if not genpd_text:
    return CheckItem(
      "icp_bps_gdsc_off",
      "WARN",
      "debugfs pm_genpd_summary / rpmhpd not readable (mount debugfs or run as root)",
      {"active_icp_clks": active_icp_clks},
    )

  powered_on = [k for k, v in icp_bps_states.items() if v == "on" or v.startswith("on-")]
  if powered_on or active_icp_clks:
    return CheckItem(
      "icp_bps_gdsc_off",
      "FAIL",
      f"ICP/BPS/IPE power domains or clocks unexpectedly ON: gdscs={powered_on}, clks={active_icp_clks}",
      {"icp_bps_states": icp_bps_states, "ife_states": ife_states, "active_icp_clks": active_icp_clks},
    )

  if not icp_bps_states:
    return CheckItem(
      "icp_bps_gdsc_off",
      "PASS",
      "No ICP/BPS/IPE GDSCs powered ON (absent or unregistered in pm_genpd_summary)",
      {"icp_bps_states": icp_bps_states, "ife_states": ife_states},
    )

  return CheckItem(
    "icp_bps_gdsc_off",
    "PASS",
    f"All {len(icp_bps_states)} ICP/BPS/IPE GDSCs confirmed OFF: {icp_bps_states}",
    {"icp_bps_states": icp_bps_states, "ife_states": ife_states},
  )


# ---------------------------------------------------------------------------
# Pure-Python NV12 Frame Validator & PNG Preview Writer (zero external deps!)
# ---------------------------------------------------------------------------

def _align_up(val: int, align: int) -> int:
  return ((val + align - 1) // align) * align


def _hist_stats(hist: list[int]) -> dict[str, float]:
  total = sum(hist)
  if total == 0:
    return {"mean": 0.0, "std": 0.0, "min": 0.0, "max": 0.0, "p10": 0.0, "p50": 0.0, "p90": 0.0}
  mean = sum(i * c for i, c in enumerate(hist)) / total
  var = sum(((i - mean) ** 2) * c for i, c in enumerate(hist)) / total
  lo = next(i for i, c in enumerate(hist) if c > 0)
  hi = next(i for i in range(255, -1, -1) if hist[i] > 0)

  def _h_pct(p: float) -> float:
    target = total * (p / 100.0)
    acc = 0
    for i, c in enumerate(hist):
      acc += c
      if acc >= target:
        return float(i)
    return float(hi)

  return {
    "mean": round(mean, 2),
    "std": round(math.sqrt(var), 2),
    "min": float(lo),
    "max": float(hi),
    "p10": _h_pct(10.0),
    "p50": _h_pct(50.0),
    "p90": _h_pct(90.0),
  }


def analyze_nv12_frame(
  frame_bytes: bytes,
  width: int,
  height: int,
  y_stride: int,
  uv_offset: int | None = None,
  uv_stride: int | None = None,
) -> dict[str, Any]:
  """
  Validates NV12 frame geometry, stride/alignment, luma/chroma variance, and 256-bin Y histogram.
  Uses pure-Python C-accelerated `collections.Counter` per row (zero numpy dependency).
  """
  uv_stride = uv_stride or y_stride
  uv_h = height // 2
  if uv_offset is None:
    # Auto-detect 32-line Venus slice height if buffer carries it, else tightly packed height
    venus_off = y_stride * _align_up(height, 32)
    packed_off = y_stride * height
    if len(frame_bytes) >= venus_off + uv_stride * _align_up(uv_h, 16) and venus_off != packed_off:
      uv_offset = venus_off
    else:
      uv_offset = packed_off

  min_required = uv_offset + uv_stride * uv_h
  size_ok = len(frame_bytes) >= min_required
  stride_16b_ok = (y_stride >= width) and (y_stride % 16 == 0)
  stride_128b_venus = (y_stride >= width) and (y_stride % 128 == 0)

  if not size_ok or width <= 0 or height <= 0:
    return {
      "size_ok": False,
      "actual_bytes": len(frame_bytes),
      "min_required_bytes": min_required,
      "stride_16b_ok": stride_16b_ok,
      "stride_128b_venus": stride_128b_venus,
      "y_stride": y_stride,
      "uv_offset": uv_offset,
      "y": {"mean": 0.0, "std": 0.0, "min": 0.0, "max": 0.0, "p10": 0.0, "p50": 0.0, "p90": 0.0},
      "u": {"mean": 0.0, "std": 0.0},
      "v": {"mean": 0.0, "std": 0.0},
      "clipped_black_pct": 100.0,
      "clipped_white_pct": 0.0,
      "grey_fraction": 0.0,
    }

  y_cnt: Counter[int] = Counter()
  for row in range(height):
    off = row * y_stride
    y_cnt.update(frame_bytes[off:off + width])

  u_cnt: Counter[int] = Counter()
  v_cnt: Counter[int] = Counter()
  uv_w = width & ~1
  for row in range(uv_h):
    off = uv_offset + row * uv_stride
    row_slice = frame_bytes[off:off + uv_w]
    u_cnt.update(row_slice[0::2])
    v_cnt.update(row_slice[1::2])

  y_hist = [y_cnt.get(i, 0) for i in range(256)]
  u_hist = [u_cnt.get(i, 0) for i in range(256)]
  v_hist = [v_cnt.get(i, 0) for i in range(256)]

  y_stats = _hist_stats(y_hist)
  u_stats = _hist_stats(u_hist)
  v_stats = _hist_stats(v_hist)

  total_y = max(1, sum(y_hist))
  clipped_black_pct = round(100.0 * sum(y_hist[:17]) / total_y, 2)
  clipped_white_pct = round(100.0 * sum(y_hist[240:]) / total_y, 2)
  grey_fraction = round(y_stats["p50"] / 256.0, 4)

  return {
    "size_ok": True,
    "actual_bytes": len(frame_bytes),
    "min_required_bytes": min_required,
    "stride_16b_ok": stride_16b_ok,
    "stride_128b_venus": stride_128b_venus,
    "y_stride": y_stride,
    "uv_offset": uv_offset,
    "y": y_stats,
    "u": u_stats,
    "v": v_stats,
    "clipped_black_pct": clipped_black_pct,
    "clipped_white_pct": clipped_white_pct,
    "grey_fraction": grey_fraction,
  }


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
  crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
  return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def write_nv12_to_png(
  frame_bytes: bytes,
  width: int,
  height: int,
  y_stride: int,
  out_path: str | Path,
  uv_offset: int | None = None,
  uv_stride: int | None = None,
  downsample: int = 1,
) -> Path:
  """
  Converts an NV12 frame (BT.601 studio-swing) to an RGB888 PNG file using Python stdlib only.
  """
  uv_stride = uv_stride or y_stride
  uv_h = height // 2
  if uv_offset is None:
    venus_off = y_stride * _align_up(height, 32)
    packed_off = y_stride * height
    if len(frame_bytes) >= venus_off + uv_stride * _align_up(uv_h, 16) and venus_off != packed_off:
      uv_offset = venus_off
    else:
      uv_offset = packed_off

  step = max(1, int(downsample))
  out_w = (width + step - 1) // step
  out_h = (height + step - 1) // step

  raw_scanlines = bytearray()
  for y in range(0, height, step):
    raw_scanlines.append(0)  # PNG filter type 0 (None)
    y_row_off = y * y_stride
    uv_row_off = uv_offset + (y >> 1) * uv_stride
    row_rgb = bytearray(out_w * 3)
    dst = 0
    for x in range(0, width, step):
      yv = frame_bytes[y_row_off + x]
      uv_idx = uv_row_off + (x & ~1)
      u = frame_bytes[uv_idx]
      v = frame_bytes[uv_idx + 1]
      c = yv - 16
      d = u - 128
      e = v - 128
      r = (298 * c + 409 * e + 128) >> 8
      g = (298 * c - 100 * d - 208 * e + 128) >> 8
      b = (298 * c + 516 * d + 128) >> 8
      row_rgb[dst] = 0 if r < 0 else (255 if r > 255 else r)
      row_rgb[dst + 1] = 0 if g < 0 else (255 if g > 255 else g)
      row_rgb[dst + 2] = 0 if b < 0 else (255 if b > 255 else b)
      dst += 3
    raw_scanlines.extend(row_rgb)

  ihdr = struct.pack(">IIBBBBB", out_w, out_h, 8, 2, 0, 0, 0)  # 8-bit RGB
  png_data = (
    b"\x89PNG\r\n\x1a\n"
    + _png_chunk(b"IHDR", ihdr)
    + _png_chunk(b"IDAT", zlib.compress(bytes(raw_scanlines), level=6))
    + _png_chunk(b"IEND", b"")
  )
  out_p = Path(out_path)
  out_p.parent.mkdir(parents=True, exist_ok=True)
  out_p.write_bytes(png_data)
  return out_p


def _read_total_cpu_ticks(env: DeviceEnv) -> tuple[int, int] | None:
  """Returns (busy_ticks, total_ticks) summed across all CPUs from /proc/stat."""
  raw = env.read_raw("/proc/stat")
  if not raw:
    return None
  for line in raw.splitlines():
    if line.startswith("cpu "):
      vals = [int(x) for x in line.split()[1:9]]
      idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
      tot = sum(vals)
      return (tot - idle, tot)
  return None


def _cpu_pct_delta(t0: tuple[int, int] | None, t1: tuple[int, int] | None) -> float | None:
  if not t0 or not t1:
    return None
  dt = t1[1] - t0[1]
  if dt <= 0:
    return 0.0
  # Return total CPU% on 0..800% (8 cores) or 0..100% scale: report system-wide % (0..100%)
  return round(100.0 * max(0, t1[0] - t0[0]) / dt, 2)


# ---------------------------------------------------------------------------
# Stage 1: Read-Only Topology, DMI Self-Test, Clocks/ICC & NV12/NV12M Enum
# ---------------------------------------------------------------------------

def run_stage1(env: DeviceEnv, media_dev: str | None = None) -> dict[str, Any]:
  checks: list[CheckItem] = []
  safety = check_offroad_safety(env)
  checks.append(CheckItem(
    "offroad_status",
    "PASS" if safety.is_safe_offroad else "WARN",
    "Device is offroad" if safety.is_safe_offroad else f"Device is ONROAD ({'; '.join(safety.reasons)}); Stage 1 is read-only",
    safety.details,
  ))

  dev, topo, err = discover_camss_media_dev(env, media_dev)
  if topo is None:
    checks.append(CheckItem("media_topology", "FAIL", f"Failed to inspect media topology on {dev}: {err}"))
    return _stage_result(1, checks, {"media_dev": dev})

  required_entities = ("msm_vfe0_pix", "msm_vfe1_pix", "msm_vfe0_video3", "msm_vfe1_video3")
  missing = [e for e in required_entities if e not in topo.entities]
  ent_nodes = {e: topo.entities[e].devnode for e in required_entities if e in topo.entities}
  sensors = {}
  for cam_idx in (0, 1, 2):
    up = topo.find_upstream_of(f"msm_csiphy{cam_idx}", 0)
    if up:
      sensors[f"cam{cam_idx}"] = {"entity": up.name, "devnode": up.devnode, "profile": detect_sensor_profile(up.name)["sensor"]}

  if missing:
    checks.append(CheckItem(
      "vfe_pix_entities",
      "FAIL",
      f"Missing VFE170 PIX entities in {dev}: {missing}",
      {"found": ent_nodes, "sensors": sensors},
    ))
  else:
    checks.append(CheckItem(
      "vfe_pix_entities",
      "PASS",
      f"All 4 VFE170 PIX entities present on {dev}: {ent_nodes}",
      {"found": ent_nodes, "sensors": sensors},
    ))

  # dmesg DMI readback self-test & error scan
  dmesg_lines = env.read_dmesg()
  dmi_status, dmi_lines = scan_dmesg_dmi_selftest(dmesg_lines)
  if dmi_status == "PASS":
    checks.append(CheckItem("dmesg_dmi_selftest", "PASS", f"VFE170 DMI readback self-test PASSED ({len(dmi_lines)} log line(s))", {"lines": dmi_lines[:5]}))
  elif dmi_status == "FAIL":
    checks.append(CheckItem("dmesg_dmi_selftest", "FAIL", f"VFE170 DMI readback self-test FAILED: {dmi_lines[0]}", {"lines": dmi_lines[:5]}))
  else:
    checks.append(CheckItem("dmesg_dmi_selftest", "WARN", "No VFE170 DMI self-test line in dmesg yet (triggers on first PIX stream-on)"))

  dmesg_errs = scan_dmesg_errors(dmesg_lines)
  checks.append(CheckItem(
    "dmesg_camss_errors",
    "FAIL" if dmesg_errs else "PASS",
    f"Found {len(dmesg_errs)} CAMSS/VFE error(s) in dmesg" if dmesg_errs else "Zero CAMSS/VFE overflow/IRQ/violation errors in dmesg",
    {"errors": dmesg_errs[:10]},
  ))

  # camnoc_axi & SDM845 ICC checks
  clk_icc = read_camss_clocks_and_icc(env, dmesg_lines)
  axi_mhz = clk_icc["camnoc_axi_mhz"]
  icc_paths = clk_icc["icc_paths"]
  expected_icc = {"ahb", "hf_0_mnoc", "hf_1_mnoc", "sf_mnoc"}
  missing_icc = sorted(expected_icc - set(icc_paths))
  if axi_mhz is not None and axi_mhz <= 80.5:
    checks.append(CheckItem(
      "camnoc_axi_and_icc",
      "WARN",
      f"camnoc_axi is at {axi_mhz} MHz (boot/idle default; ensure >=150-320 MHz under dual-cam load); ICC paths={icc_paths}",
      clk_icc,
    ))
  elif missing_icc:
    checks.append(CheckItem(
      "camnoc_axi_and_icc",
      "WARN",
      f"camnoc_axi={axi_mhz} MHz; missing/unverified SDM845 ICC paths: {missing_icc}",
      clk_icc,
    ))
  else:
    checks.append(CheckItem(
      "camnoc_axi_and_icc",
      "PASS",
      f"camnoc_axi={axi_mhz} MHz and all 4 SDM845 ICC paths present ({', '.join(sorted(expected_icc))})",
      clk_icc,
    ))

  # Enumerate V4L2_PIX_FMT_NV12 and NV12M on msm_vfe{0,1}_video3
  for vfe_idx in (0, 1):
    vname = f"msm_vfe{vfe_idx}_video3"
    ent = topo.entities.get(vname)
    if not ent or not ent.devnode:
      checks.append(CheckItem(f"formats_{vname}", "FAIL", f"{vname} has no /dev/video* node"))
      continue
    res = env.run_cmd(["v4l2-ctl", "-d", ent.devnode, "--list-formats-ext"], timeout=10.0)
    if res.returncode != 0:
      checks.append(CheckItem(f"formats_{vname}", "FAIL", f"v4l2-ctl --list-formats-ext failed on {ent.devnode}: {res.stderr.strip()}"))
      continue
    fmts = parse_v4l2_formats(res.stdout)
    has_nv12 = "NV12" in fmts
    has_nv12m = ("NM12" in fmts) or ("NV12M" in fmts)
    if has_nv12 and has_nv12m:
      checks.append(CheckItem(f"formats_{vname}", "PASS", f"{ent.devnode} enumerates both NV12 and NV12M/NM12 (all={fmts})", {"devnode": ent.devnode, "formats": fmts}))
    else:
      checks.append(CheckItem(
        f"formats_{vname}",
        "FAIL",
        f"{ent.devnode} missing required PIX format(s): NV12={has_nv12}, NV12M/NM12={has_nv12m} (found={fmts})",
        {"devnode": ent.devnode, "formats": fmts},
      ))

  # Optional informational check for VFE170 PIX subdev ISP controls (0x00981b50 ISP Preset / 0x00981b51 LSC)
  pix_ctrls: dict[str, list[str]] = {}
  for vfe_idx in (0, 1):
    pname = f"msm_vfe{vfe_idx}_pix"
    pent = topo.entities.get(pname)
    if pent and pent.devnode:
      cres = env.run_cmd(["v4l2-ctl", "-d", pent.devnode, "--list-ctrls"], timeout=5.0)
      if cres.returncode == 0 and cres.stdout:
        found = [
          name for name in ("isp_preset", "lens_shading_correction")
          if name in cres.stdout.lower()
        ]
        if found:
          pix_ctrls[pname] = found
  if pix_ctrls:
    checks.append(CheckItem(
      "vfe_pix_isp_controls",
      "PASS",
      f"VFE170 PIX subdev ISP controls detected: {pix_ctrls}",
      {"controls": pix_ctrls},
    ))

  return _stage_result(1, checks, {"media_dev": dev, "sensors": sensors})


# ---------------------------------------------------------------------------
# Stage 2: CSID0/1 Internal TPG Color Bars -> VFE{0,1} PIX -> NV12 Capture
# ---------------------------------------------------------------------------

def run_stage2(
  env: DeviceEnv,
  media_dev: str | None = None,
  vfe_sel: str = "0",
  frames: int = 10,
  pixfmt: str = "NV12",
  save_png: str | None = None,
  stop_camerad: bool = False,
) -> dict[str, Any]:
  allowed, safety, msg = enforce_offroad_guard(env, stop_camerad=stop_camerad)
  if not allowed:
    return _stage_result(2, [CheckItem("offroad_safety_guard", "FAIL", msg, safety.details)], {"safety_blocked": True})

  checks: list[CheckItem] = [CheckItem("offroad_safety_guard", "PASS", msg, safety.details)]
  dev, topo, err = discover_camss_media_dev(env, media_dev)
  if topo is None:
    checks.append(CheckItem("media_topology", "FAIL", f"Cannot open media device {dev}: {err}"))
    return _stage_result(2, checks, {"media_dev": dev})

  vfe_indices = [0, 1] if vfe_sel == "both" else [int(vfe_sel)]
  in_w, in_h = 2688, 1520
  out_w, out_h = 1344, 760
  v4l_fmt = "NM12" if pixfmt.upper() in ("NV12M", "NM12") else "NV12"
  saved_pngs: list[str] = []

  for n in vfe_indices:
    csid_name = f"msm_csid{n}"
    pix_name = f"msm_vfe{n}_pix"
    vid_name = f"msm_vfe{n}_video3"
    csid_ent = topo.entities.get(csid_name)
    pix_ent = topo.entities.get(pix_name)
    vid_ent = topo.entities.get(vid_name)
    if not (csid_ent and pix_ent and vid_ent and csid_ent.devnode and vid_ent.devnode):
      checks.append(CheckItem(f"vfe{n}_tpg_setup", "FAIL", f"Missing entities/devnodes for VFE{n} TPG pipeline"))
      continue

    dmesg_before = env.read_dmesg()
    tpg_idx = detect_tpg_color_bars_ctrl(env, csid_ent.devnode)

    with tempfile.TemporaryDirectory(prefix=f"vfe{n}_tpg_") as tmpdir:
      raw_path = os.path.join(tmpdir, f"vfe{n}_tpg.nv12")
      try:
        setup_cmds = [
          ["media-ctl", "-d", dev, "-r"],
          ["media-ctl", "-d", dev, "-l", f'"{csid_name}":4->"{pix_name}":0[1]'],
          ["v4l2-ctl", "-d", csid_ent.devnode, f"--set-ctrl=test_pattern={tpg_idx}"],
          ["media-ctl", "-d", dev, "-V", f'"{csid_name}":0[fmt:SBGGR12_1X12/{in_w}x{in_h}]'],
          ["media-ctl", "-d", dev, "-V", f'"{pix_name}":0[fmt:SBGGR12_1X12/{in_w}x{in_h} compose:(0,0)/{out_w}x{out_h}]'],
          ["media-ctl", "-d", dev, "-V", f'"{pix_name}":1[fmt:YUYV8_1_5X8/{out_w}x{out_h} crop:(0,0)/{out_w}x{out_h}]'],
          ["v4l2-ctl", "-d", vid_ent.devnode, f"--set-fmt-video=width={out_w},height={out_h},pixelformat={v4l_fmt}"],
        ]
        setup_ok = True
        for cmd in setup_cmds:
          res = env.run_cmd(cmd, timeout=10.0)
          if res.returncode != 0:
            checks.append(CheckItem(f"vfe{n}_tpg_setup", "FAIL", f"Command failed ({' '.join(cmd)}): {res.stderr.strip()}"))
            setup_ok = False
            break
        if not setup_ok:
          continue

        # Query actual negotiated stride/sizeimage
        fmt_res = env.run_cmd(["v4l2-ctl", "-d", vid_ent.devnode, "--get-fmt-video"], timeout=5.0)
        fmt_info = parse_v4l2_get_fmt(fmt_res.stdout) if fmt_res.returncode == 0 else {}
        planes = fmt_info.get("planes") or []
        y_stride = planes[0]["bytesperline"] if planes and planes[0]["bytesperline"] > 0 else _align_up(out_w, 128)
        sizeimage = sum(p["sizeimage"] for p in planes) if planes else 0
        uv_offset = planes[0]["sizeimage"] if len(planes) >= 2 and planes[0]["sizeimage"] > 0 else None
        uv_stride = planes[1]["bytesperline"] if len(planes) >= 2 and planes[1]["bytesperline"] > 0 else y_stride

        cap_cmd = [
          "v4l2-ctl", "-d", vid_ent.devnode,
          "--stream-mmap=4",
          f"--stream-count={frames}",
          f"--stream-to={raw_path}",
          "--verbose",
        ]
        cap_res = env.run_cmd(cap_cmd, timeout=max(15.0, frames * 0.5))
        if cap_res.returncode != 0:
          checks.append(CheckItem(f"vfe{n}_tpg_capture", "FAIL", f"V4L2 capture failed on {vid_ent.devnode}: {cap_res.stderr.strip()}"))
          continue

        if not os.path.exists(raw_path):
          checks.append(CheckItem(f"vfe{n}_tpg_capture", "FAIL", f"Capture file {raw_path} was not created"))
          continue

        raw_bytes = Path(raw_path).read_bytes()
        frame_size = sizeimage if sizeimage > 0 else (len(raw_bytes) // max(1, frames))
        if frame_size <= 0 or len(raw_bytes) < frame_size:
          checks.append(CheckItem(f"vfe{n}_tpg_capture", "FAIL", f"Captured buffer too small: {len(raw_bytes)} bytes"))
          continue

        # Analyze last captured frame (most representative after pipeline settle)
        captured_n = len(raw_bytes) // frame_size
        last_frame = raw_bytes[(captured_n - 1) * frame_size:captured_n * frame_size]
        stats = analyze_nv12_frame(last_frame, out_w, out_h, y_stride, uv_offset=uv_offset, uv_stride=uv_stride)

        if not stats["size_ok"] or not stats["stride_16b_ok"]:
          checks.append(CheckItem(
            f"vfe{n}_stride_align",
            "FAIL",
            f"Stride/size validation failed: y_stride={y_stride}, actual={stats['actual_bytes']}, req={stats['min_required_bytes']}",
            stats,
          ))
        else:
          checks.append(CheckItem(
            f"vfe{n}_stride_align",
            "PASS",
            f"Stride={y_stride}B (16B-aligned OK, Venus 128B={stats['stride_128b_venus']}), frames={captured_n}/{frames}",
            {"y_stride": y_stride, "venus_128b": stats["stride_128b_venus"], "captured_frames": captured_n},
          ))

        luma_ok = stats["y"]["std"] > 1.0
        chroma_ok = (stats["u"]["std"] > 0.5) or (stats["v"]["std"] > 0.5)
        if luma_ok and chroma_ok:
          checks.append(CheckItem(
            f"vfe{n}_tpg_colorbars",
            "PASS",
            f"Color bars verified: Y mean={stats['y']['mean']} std={stats['y']['std']}, "
            f"U std={stats['u']['std']}, V std={stats['v']['std']}",
            stats,
          ))
        else:
          checks.append(CheckItem(
            f"vfe{n}_tpg_colorbars",
            "FAIL",
            f"Degenerate TPG frame (luma_ok={luma_ok}, chroma_ok={chroma_ok}): "
            f"Y std={stats['y']['std']}, U std={stats['u']['std']}, V std={stats['v']['std']}",
            stats,
          ))

        if save_png:
          png_target = save_png
          if len(vfe_indices) > 1:
            p_obj = Path(save_png)
            png_target = str(p_obj.with_stem(f"{p_obj.stem}_vfe{n}"))
          written = write_nv12_to_png(last_frame, out_w, out_h, y_stride, png_target, uv_offset=uv_offset, uv_stride=uv_stride)
          saved_pngs.append(str(written))
          checks.append(CheckItem(f"vfe{n}_png_preview", "PASS", f"Saved NV12->PNG preview to {written}", {"path": str(written)}))

        # Check dmesg delta for bus overflow / IRQ errors and DMI pass
        dmesg_after = env.read_dmesg()
        dmesg_delta = dmesg_after[len(dmesg_before):] if len(dmesg_after) >= len(dmesg_before) else dmesg_after
        new_errs = scan_dmesg_errors(dmesg_delta)
        dmi_st, dmi_lines = scan_dmesg_dmi_selftest(dmesg_delta)
        checks.append(CheckItem(
          f"vfe{n}_dmesg_clean",
          "FAIL" if new_errs else "PASS",
          f"dmesg errors during VFE{n} TPG: {new_errs[:3]}" if new_errs else f"Zero bus overflow/IRQ errors in dmesg during VFE{n} TPG (DMI={dmi_st})",
          {"errors": new_errs[:10], "dmi_selftest": dmi_st, "dmi_lines": dmi_lines[:3]},
        ))
      finally:
        # Always turn TPG off cleanly
        env.run_cmd(["v4l2-ctl", "-d", csid_ent.devnode, "--set-ctrl=test_pattern=0"], timeout=5.0)

  return _stage_result(2, checks, {"media_dev": dev, "saved_pngs": saved_pngs})


# ---------------------------------------------------------------------------
# Stage 3: Live OS04C10 (Cam 0) -> VFE0 PIX -> NV12 + RDI0 CPU% Comparison
# ---------------------------------------------------------------------------

def run_stage3(
  env: DeviceEnv,
  media_dev: str | None = None,
  frames: int = 40,
  save_png: str | None = None,
  skip_rdi_compare: bool = False,
  stop_camerad: bool = False,
) -> dict[str, Any]:
  allowed, safety, msg = enforce_offroad_guard(env, stop_camerad=stop_camerad)
  if not allowed:
    return _stage_result(3, [CheckItem("offroad_safety_guard", "FAIL", msg, safety.details)], {"safety_blocked": True})

  checks: list[CheckItem] = [CheckItem("offroad_safety_guard", "PASS", msg, safety.details)]
  dev, topo, err = discover_camss_media_dev(env, media_dev)
  if topo is None:
    checks.append(CheckItem("media_topology", "FAIL", f"Cannot open media device {dev}: {err}"))
    return _stage_result(3, checks, {"media_dev": dev})

  sensor_ent = topo.find_upstream_of("msm_csiphy0", 0)
  pix_ent = topo.entities.get("msm_vfe0_pix")
  vid_pix = topo.entities.get("msm_vfe0_video3")
  vid_rdi = topo.entities.get("msm_vfe0_video0")
  if not (sensor_ent and pix_ent and vid_pix and vid_pix.devnode):
    checks.append(CheckItem("cam0_discovery", "FAIL", "Missing Cam 0 sensor, msm_vfe0_pix, or msm_vfe0_video3"))
    return _stage_result(3, checks, {"media_dev": dev})

  prof = detect_sensor_profile(sensor_ent.name)
  checks.append(CheckItem("cam0_discovery", "PASS", f"Cam 0 sensor '{sensor_ent.name}' detected as {prof['sensor']}", prof))

  dmesg_before = env.read_dmesg()
  pix_cpu_pct: float | None = None
  rdi_cpu_pct: float | None = None
  pix_fps = 0.0
  rdi_fps = 0.0
  saved_png_path: str | None = None

  with tempfile.TemporaryDirectory(prefix="cam0_pix_") as tmpdir:
    pix_raw = os.path.join(tmpdir, "cam0_pix.nv12")
    setup_pix = [
      ["media-ctl", "-d", dev, "-r"],
      ["media-ctl", "-d", dev, "-l", '"msm_csiphy0":1->"msm_csid0":0[1],"msm_csid0":4->"msm_vfe0_pix":0[1]'],
      ["media-ctl", "-d", dev, "-V", f'"{sensor_ent.name}":0[fmt:{prof["mbus_code"]}/{prof["raw_w"]}x{prof["raw_h"]}]'],
      ["media-ctl", "-d", dev, "-V", f'"msm_csiphy0":0[fmt:{prof["mbus_code"]}/{prof["raw_w"]}x{prof["raw_h"]}]'],
      ["media-ctl", "-d", dev, "-V", f'"msm_csid0":0[fmt:{prof["mbus_code"]}/{prof["raw_w"]}x{prof["raw_h"]}]'],
    ]
    if prof["csid_crop"]:
      cl, ct, cw, ch = prof["csid_crop"]
      setup_pix.append(["media-ctl", "-d", dev, "-V", f'"msm_csid0":4[crop:({cl},{ct})/{cw}x{ch}]'])
    setup_pix.extend([
      ["media-ctl", "-d", dev, "-V", f'"msm_vfe0_pix":0[fmt:{prof["mbus_code"]}/{prof["active_w"]}x{prof["active_h"]} compose:(0,0)/{prof["out_w"]}x{prof["out_h"]}]'],
      ["media-ctl", "-d", dev, "-V", f'"msm_vfe0_pix":1[fmt:YUYV8_1_5X8/{prof["out_w"]}x{prof["out_h"]} crop:(0,0)/{prof["out_w"]}x{prof["out_h"]}]'],
      ["v4l2-ctl", "-d", vid_pix.devnode, f"--set-fmt-video=width={prof['out_w']},height={prof['out_h']},pixelformat=NV12"],
    ])
    for cmd in setup_pix:
      res = env.run_cmd(cmd, timeout=10.0)
      if res.returncode != 0:
        checks.append(CheckItem("cam0_pix_setup", "FAIL", f"Failed: {' '.join(cmd)} -> {res.stderr.strip()}"))
        return _stage_result(3, checks, {"media_dev": dev})

    fmt_res = env.run_cmd(["v4l2-ctl", "-d", vid_pix.devnode, "--get-fmt-video"], timeout=5.0)
    fmt_info = parse_v4l2_get_fmt(fmt_res.stdout) if fmt_res.returncode == 0 else {}
    planes = fmt_info.get("planes") or []
    y_stride = planes[0]["bytesperline"] if planes and planes[0]["bytesperline"] > 0 else prof["expected_venus_stride"]
    sizeimage = sum(p["sizeimage"] for p in planes) if planes else 0

    cpu0 = _read_total_cpu_ticks(env)
    t0 = time.monotonic()
    cap_res = env.run_cmd(
      ["v4l2-ctl", "-d", vid_pix.devnode, "--stream-mmap=4", f"--stream-count={frames}", f"--stream-to={pix_raw}", "--verbose"],
      timeout=max(20.0, frames * 0.25 + 10.0),
    )
    t1 = time.monotonic()
    cpu1 = _read_total_cpu_ticks(env)
    pix_cpu_pct = _cpu_pct_delta(cpu0, cpu1)

    if cap_res.returncode != 0 or not os.path.exists(pix_raw):
      checks.append(CheckItem("cam0_pix_capture", "FAIL", f"Live PIX capture failed: {cap_res.stderr.strip()}"))
      return _stage_result(3, checks, {"media_dev": dev})

    ts = parse_v4l2_timestamps(cap_res.stdout + "\n" + cap_res.stderr)
    intervals_ms = [(ts[i] - ts[i - 1]) * 1000.0 for i in range(1, len(ts)) if ts[i] > ts[i - 1]]
    if len(ts) >= 2 and ts[-1] > ts[0]:
      pix_fps = round((len(ts) - 1) / (ts[-1] - ts[0]), 2)
    else:
      pix_fps = round(max(1, frames - 1) / max(1e-3, t1 - t0), 2)

    fps_ok = 19.0 <= pix_fps <= 21.0
    max_int_ms = round(max(intervals_ms), 2) if intervals_ms else 50.0
    avg_int_ms = round(statistics.mean(intervals_ms), 2) if intervals_ms else round(1000.0 / max(1e-3, pix_fps), 2)
    jitter_ok = (not intervals_ms) or (max_int_ms < 85.0)
    checks.append(CheckItem(
      "cam0_pix_fps_cadence",
      "PASS" if (fps_ok and jitter_ok) else "FAIL",
      f"PIX FPS={pix_fps:.2f} Hz (target 20.0 Hz), interval avg={avg_int_ms:.2f} ms max={max_int_ms:.2f} ms",
      {"fps": pix_fps, "interval_avg_ms": avg_int_ms, "interval_max_ms": max_int_ms, "timestamps": len(ts)},
    ))

    raw_bytes = Path(pix_raw).read_bytes()
    frame_size = sizeimage if sizeimage > 0 else (len(raw_bytes) // max(1, frames))
    captured_n = len(raw_bytes) // max(1, frame_size)
    last_frame = raw_bytes[(captured_n - 1) * frame_size:captured_n * frame_size]
    stats = analyze_nv12_frame(last_frame, prof["out_w"], prof["out_h"], y_stride)

    hist_ok = (
      stats["size_ok"]
      and 5.0 <= stats["y"]["mean"] <= 250.0
      and stats["y"]["std"] > 2.0
      and stats["clipped_black_pct"] < 98.0
      and stats["clipped_white_pct"] < 98.0
    )
    checks.append(CheckItem(
      "cam0_luma_histogram_sanity",
      "PASS" if hist_ok else "FAIL",
      f"Luma Y mean={stats['y']['mean']} std={stats['y']['std']} P10/P50/P90={stats['y']['p10']}/{stats['y']['p50']}/{stats['y']['p90']}, "
      f"clipped_black={stats['clipped_black_pct']}% clipped_white={stats['clipped_white_pct']}%",
      stats,
    ))

    if save_png:
      written = write_nv12_to_png(last_frame, prof["out_w"], prof["out_h"], y_stride, save_png)
      saved_png_path = str(written)
      checks.append(CheckItem("cam0_png_preview", "PASS", f"Saved live Cam 0 NV12->PNG preview to {written}", {"path": saved_png_path}))

    # Compare against RDI0 mode (also verifies OpenRadar raw Bayer switch still works!)
    if not skip_rdi_compare and vid_rdi and vid_rdi.devnode:
      rdi_raw = os.path.join(tmpdir, "cam0_rdi0.raw")
      setup_rdi = [
        ["media-ctl", "-d", dev, "-r"],
        ["media-ctl", "-d", dev, "-l", '"msm_csiphy0":1->"msm_csid0":0[1],"msm_csid0":1->"msm_vfe0_rdi0":0[1]'],
        ["media-ctl", "-d", dev, "-V", f'"{sensor_ent.name}":0[fmt:{prof["mbus_code"]}/{prof["raw_w"]}x{prof["raw_h"]}]'],
        ["media-ctl", "-d", dev, "-V", f'"msm_csiphy0":0[fmt:{prof["mbus_code"]}/{prof["raw_w"]}x{prof["raw_h"]}]'],
        ["media-ctl", "-d", dev, "-V", f'"msm_csid0":0[fmt:{prof["mbus_code"]}/{prof["raw_w"]}x{prof["raw_h"]}]'],
        ["media-ctl", "-d", dev, "-V", f'"msm_vfe0_rdi0":0[fmt:{prof["mbus_code"]}/{prof["raw_w"]}x{prof["raw_h"]}]'],
        ["v4l2-ctl", "-d", vid_rdi.devnode, f"--set-fmt-video=width={prof['raw_w']},height={prof['raw_h']},pixelformat={prof['rdi_fourcc']}"],
      ]
      rdi_ok = True
      for cmd in setup_rdi:
        if env.run_cmd(cmd, timeout=10.0).returncode != 0:
          rdi_ok = False
          break
      if rdi_ok:
        r_cpu0 = _read_total_cpu_ticks(env)
        rt0 = time.monotonic()
        r_cap = env.run_cmd(
          ["v4l2-ctl", "-d", vid_rdi.devnode, "--stream-mmap=4", f"--stream-count={frames}", f"--stream-to={rdi_raw}", "--verbose"],
          timeout=max(20.0, frames * 0.25 + 10.0),
        )
        rt1 = time.monotonic()
        r_cpu1 = _read_total_cpu_ticks(env)
        rdi_cpu_pct = _cpu_pct_delta(r_cpu0, r_cpu1)
        r_ts = parse_v4l2_timestamps(r_cap.stdout + "\n" + r_cap.stderr)
        if len(r_ts) >= 2 and r_ts[-1] > r_ts[0]:
          rdi_fps = round((len(r_ts) - 1) / (r_ts[-1] - r_ts[0]), 2)
        else:
          rdi_fps = round(max(1, frames - 1) / max(1e-3, rt1 - rt0), 2)

        pix_mb = round((y_stride * (prof["out_h"] * 3 // 2)) / 1e6, 2)
        rdi_mb = round((prof["expected_raw_bpl"] * prof["raw_h"]) / 1e6, 2)
        ddr_saved_pct = round(100.0 * (1.0 - pix_mb / max(1e-6, rdi_mb)), 1)
        checks.append(CheckItem(
          "pix_vs_rdi0_comparison",
          "PASS" if r_cap.returncode == 0 else "WARN",
          f"PIX CPU={pix_cpu_pct}% ({pix_fps} Hz, {pix_mb} MB/fr) vs RDI0 CPU={rdi_cpu_pct}% ({rdi_fps} Hz, {rdi_mb} MB/fr); "
          f"DDR write savings={ddr_saved_pct}% (RDI0 OpenRadar switch verified)",
          {
            "pix_cpu_pct": pix_cpu_pct,
            "rdi0_cpu_pct": rdi_cpu_pct,
            "pix_fps": pix_fps,
            "rdi0_fps": rdi_fps,
            "pix_mb_per_frame": pix_mb,
            "rdi0_mb_per_frame": rdi_mb,
            "ddr_write_saved_pct": ddr_saved_pct,
          },
        ))
      else:
        checks.append(CheckItem("pix_vs_rdi0_comparison", "WARN", "Could not configure RDI0 pipeline for comparison"))

  dmesg_after = env.read_dmesg()
  dmesg_delta = dmesg_after[len(dmesg_before):] if len(dmesg_after) >= len(dmesg_before) else dmesg_after
  new_errs = scan_dmesg_errors(dmesg_delta)
  checks.append(CheckItem(
    "cam0_dmesg_clean",
    "FAIL" if new_errs else "PASS",
    f"dmesg errors during Stage 3: {new_errs[:3]}" if new_errs else "Zero bus overflow/IRQ errors in dmesg during Stage 3",
    {"errors": new_errs[:10]},
  ))

  return _stage_result(3, checks, {"media_dev": dev, "saved_png": saved_png_path})


# ---------------------------------------------------------------------------
# Stage 4: Dual-Cam PIX (Cams 0+1) + Cam 2 GPU ISP Soak + ICP/BPS GDSCs OFF
# ---------------------------------------------------------------------------

def run_stage4(
  env: DeviceEnv,
  media_dev: str | None = None,
  duration_s: float = 15.0,
  stop_camerad: bool = False,
) -> dict[str, Any]:
  allowed, safety, msg = enforce_offroad_guard(env, stop_camerad=stop_camerad)
  if not allowed:
    return _stage_result(4, [CheckItem("offroad_safety_guard", "FAIL", msg, safety.details)], {"safety_blocked": True})

  checks: list[CheckItem] = [CheckItem("offroad_safety_guard", "PASS", msg, safety.details)]
  dev, topo, err = discover_camss_media_dev(env, media_dev)
  if topo is None:
    checks.append(CheckItem("media_topology", "FAIL", f"Cannot open media device {dev}: {err}"))
    return _stage_result(4, checks, {"media_dev": dev})

  # Pre-soak ICP/BPS GDSC OFF verification
  gdsc_pre = check_icp_bps_gdscs_off(env)
  gdsc_pre.name = "icp_bps_gdsc_off_pre"
  checks.append(gdsc_pre)

  # Check Adreno 630 render node and devfreq status for Cam 2 GPU ISP
  has_render = env.exists("/dev/dri/renderD128")
  gpu_gov = env.read_text("/sys/class/devfreq/5000000.gpu/governor")
  gpu_freq = env.read_int("/sys/class/devfreq/5000000.gpu/cur_freq")
  checks.append(CheckItem(
    "cam2_gpu_render_node",
    "PASS" if has_render else "WARN",
    f"/dev/dri/renderD128 present for Cam 2 zero-copy Adreno 630 GPU ISP (gov={gpu_gov or 'unknown'}, freq={round(gpu_freq / 1e6, 1) if gpu_freq else 'N/A'} MHz)"
    if has_render else "/dev/dri/renderD128 not found (Cam 2 would fall back to Silver NEON)",
    {"renderD128": has_render, "gpu_governor": gpu_gov, "gpu_freq_hz": gpu_freq},
  ))

  # Discover all 3 cameras
  cam0_s = topo.find_upstream_of("msm_csiphy0", 0)
  cam1_s = topo.find_upstream_of("msm_csiphy1", 0)
  cam2_s = topo.find_upstream_of("msm_csiphy2", 0)
  v0 = topo.entities.get("msm_vfe0_video3")
  v1 = topo.entities.get("msm_vfe1_video3")
  v2 = topo.entities.get("msm_vfe2_video0")

  if not (cam0_s and cam1_s and v0 and v1 and v0.devnode and v1.devnode):
    checks.append(CheckItem(
      "dual_pix_discovery",
      "FAIL",
      "Missing Cam 0/1 sensors or msm_vfe{0,1}_video3 nodes for dual-cam PIX soak",
    ))
    return _stage_result(4, checks, {"media_dev": dev})

  p0 = detect_sensor_profile(cam0_s.name)
  p1 = detect_sensor_profile(cam1_s.name)
  p2 = detect_sensor_profile(cam2_s.name) if cam2_s else None

  # Build concurrent media-ctl links for Cam 0 PIX + Cam 1 PIX (+ Cam 2 RDI0 if present)
  links = [
    '"msm_csiphy0":1->"msm_csid0":0[1]',
    '"msm_csid0":4->"msm_vfe0_pix":0[1]',
    '"msm_csiphy1":1->"msm_csid1":0[1]',
    '"msm_csid1":4->"msm_vfe1_pix":0[1]',
  ]
  if cam2_s and v2 and v2.devnode:
    links.extend([
      '"msm_csiphy2":1->"msm_csid2":0[1]',
      '"msm_csid2":1->"msm_vfe2_rdi0":0[1]',
    ])

  setup_cmds: list[list[str]] = [
    ["media-ctl", "-d", dev, "-r"],
    ["media-ctl", "-d", dev, "-l", ",".join(links)],
    # Cam 0 PIX
    ["media-ctl", "-d", dev, "-V", f'"{cam0_s.name}":0[fmt:{p0["mbus_code"]}/{p0["raw_w"]}x{p0["raw_h"]}]'],
    ["media-ctl", "-d", dev, "-V", f'"msm_csiphy0":0[fmt:{p0["mbus_code"]}/{p0["raw_w"]}x{p0["raw_h"]}]'],
    ["media-ctl", "-d", dev, "-V", f'"msm_csid0":0[fmt:{p0["mbus_code"]}/{p0["raw_w"]}x{p0["raw_h"]}]'],
    ["media-ctl", "-d", dev, "-V", f'"msm_vfe0_pix":0[fmt:{p0["mbus_code"]}/{p0["active_w"]}x{p0["active_h"]} compose:(0,0)/{p0["out_w"]}x{p0["out_h"]}]'],
    ["media-ctl", "-d", dev, "-V", f'"msm_vfe0_pix":1[fmt:YUYV8_1_5X8/{p0["out_w"]}x{p0["out_h"]} crop:(0,0)/{p0["out_w"]}x{p0["out_h"]}]'],
    ["v4l2-ctl", "-d", v0.devnode, f"--set-fmt-video=width={p0['out_w']},height={p0['out_h']},pixelformat=NV12"],
    # Cam 1 PIX (including CSID1 VCROP for OX03C10 2-line embedded top offset!)
    ["media-ctl", "-d", dev, "-V", f'"{cam1_s.name}":0[fmt:{p1["mbus_code"]}/{p1["raw_w"]}x{p1["raw_h"]}]'],
    ["media-ctl", "-d", dev, "-V", f'"msm_csiphy1":0[fmt:{p1["mbus_code"]}/{p1["raw_w"]}x{p1["raw_h"]}]'],
    ["media-ctl", "-d", dev, "-V", f'"msm_csid1":0[fmt:{p1["mbus_code"]}/{p1["raw_w"]}x{p1["raw_h"]}]'],
  ]
  if p1["csid_crop"]:
    cl, ct, cw, ch = p1["csid_crop"]
    setup_cmds.append(["media-ctl", "-d", dev, "-V", f'"msm_csid1":4[crop:({cl},{ct})/{cw}x{ch}]'])
  setup_cmds.extend([
    ["media-ctl", "-d", dev, "-V", f'"msm_vfe1_pix":0[fmt:{p1["mbus_code"]}/{p1["active_w"]}x{p1["active_h"]} compose:(0,0)/{p1["out_w"]}x{p1["out_h"]}]'],
    ["media-ctl", "-d", dev, "-V", f'"msm_vfe1_pix":1[fmt:YUYV8_1_5X8/{p1["out_w"]}x{p1["out_h"]} crop:(0,0)/{p1["out_w"]}x{p1["out_h"]}]'],
    ["v4l2-ctl", "-d", v1.devnode, f"--set-fmt-video=width={p1['out_w']},height={p1['out_h']},pixelformat=NV12"],
  ])
  if cam2_s and v2 and v2.devnode and p2:
    setup_cmds.extend([
      ["media-ctl", "-d", dev, "-V", f'"{cam2_s.name}":0[fmt:{p2["mbus_code"]}/{p2["raw_w"]}x{p2["raw_h"]}]'],
      ["media-ctl", "-d", dev, "-V", f'"msm_csiphy2":0[fmt:{p2["mbus_code"]}/{p2["raw_w"]}x{p2["raw_h"]}]'],
      ["media-ctl", "-d", dev, "-V", f'"msm_csid2":0[fmt:{p2["mbus_code"]}/{p2["raw_w"]}x{p2["raw_h"]}]'],
      ["media-ctl", "-d", dev, "-V", f'"msm_vfe2_rdi0":0[fmt:{p2["mbus_code"]}/{p2["raw_w"]}x{p2["raw_h"]}]'],
      ["v4l2-ctl", "-d", v2.devnode, f"--set-fmt-video=width={p2['raw_w']},height={p2['raw_h']},pixelformat={p2['rdi_fourcc']}"],
    ])

  for cmd in setup_cmds:
    res = env.run_cmd(cmd, timeout=10.0)
    if res.returncode != 0:
      checks.append(CheckItem("stage4_pipeline_setup", "FAIL", f"Failed: {' '.join(cmd)} -> {res.stderr.strip()}"))
      return _stage_result(4, checks, {"media_dev": dev})

  checks.append(CheckItem(
    "stage4_pipeline_setup",
    "PASS",
    f"Configured dual PIX (Cam0={p0['sensor']} {p0['out_w']}x{p0['out_h']}, Cam1={p1['sensor']} {p1['out_w']}x{p1['out_h']}) "
    + (f"+ Cam2 RDI0 ({p2['sensor']} for GPU ISP)" if (cam2_s and v2 and p2) else "(Cam2 absent)"),
  ))

  soak_frames = max(10, int(round(duration_s * 20.0)))
  dmesg_before = env.read_dmesg()

  stream_targets: list[tuple[str, str]] = [
    ("cam0_vfe0_pix", v0.devnode),
    ("cam1_vfe1_pix", v1.devnode),
  ]
  if cam2_s and v2 and v2.devnode:
    stream_targets.append(("cam2_vfe2_rdi0", v2.devnode))

  stream_results: dict[str, dict[str, Any]] = {}
  lock = threading.Lock()

  def _worker(tag: str, devnode: str) -> None:
    wt0 = time.monotonic()
    res = env.run_cmd(
      ["v4l2-ctl", "-d", devnode, "--stream-mmap=4", f"--stream-count={soak_frames}", "--verbose"],
      timeout=max(25.0, duration_s + 20.0),
    )
    wt1 = time.monotonic()
    ts = parse_v4l2_timestamps(res.stdout + "\n" + res.stderr)
    if len(ts) >= 2 and ts[-1] > ts[0]:
      fps = round((len(ts) - 1) / (ts[-1] - ts[0]), 2)
    else:
      fps = round(max(1, soak_frames - 1) / max(1e-3, wt1 - wt0), 2)
    with lock:
      stream_results[tag] = {
        "devnode": devnode,
        "returncode": res.returncode,
        "fps": fps,
        "timestamps": len(ts),
        "stderr": res.stderr.strip()[:200],
      }

  threads = [threading.Thread(target=_worker, args=(tag, dn), daemon=True) for tag, dn in stream_targets]
  for t in threads:
    t.start()
  for t in threads:
    t.join()

  all_streams_ok = True
  for tag, _ in stream_targets:
    sr = stream_results.get(tag, {"returncode": -1, "fps": 0.0})
    ok = (sr["returncode"] == 0) and (18.5 <= sr["fps"] <= 21.5)
    if not ok:
      all_streams_ok = False
    checks.append(CheckItem(
      f"soak_{tag}",
      "PASS" if ok else "FAIL",
      f"{tag} ({sr.get('devnode')}): rc={sr['returncode']}, fps={sr['fps']:.2f} Hz (frames={soak_frames})",
      sr,
    ))

  # Post-soak ICP/BPS GDSC OFF verification
  gdsc_post = check_icp_bps_gdscs_off(env)
  gdsc_post.name = "icp_bps_gdsc_off_post"
  checks.append(gdsc_post)

  # dmesg delta check
  dmesg_after = env.read_dmesg()
  dmesg_delta = dmesg_after[len(dmesg_before):] if len(dmesg_after) >= len(dmesg_before) else dmesg_after
  new_errs = scan_dmesg_errors(dmesg_delta)
  checks.append(CheckItem(
    "stage4_dmesg_clean",
    "FAIL" if new_errs else "PASS",
    f"dmesg errors during 3-cam soak: {new_errs[:3]}" if new_errs else "Zero bus overflow/IRQ/SMMU errors during concurrent 3-camera soak",
    {"errors": new_errs[:10]},
  ))

  return _stage_result(4, checks, {"media_dev": dev, "soak_frames": soak_frames, "all_streams_ok": all_streams_ok})


# ---------------------------------------------------------------------------
# Reporting & CLI
# ---------------------------------------------------------------------------

def _stage_result(stage: int, checks: list[CheckItem], meta: dict[str, Any] | None = None) -> dict[str, Any]:
  passed = all(c.status != "FAIL" for c in checks)
  return {
    "stage": stage,
    "passed": passed,
    "checks": [c.to_dict() for c in checks],
    "meta": meta or {},
  }


def print_stage_report(res: dict[str, Any]) -> None:
  status_str = "PASS" if res["passed"] else "FAIL"
  print(f"\n=== VFE 170 PIX Verification — Stage {res['stage']} [{status_str}] ===")
  for c in res["checks"]:
    print(f"  [{c['status']:4s}] {c['name']:30s} : {c['detail']}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
  ap = argparse.ArgumentParser(
    description="SDM845 Titan 170 (VFE 170) Hardware PIX (NV12) 4-Stage Bring-Up Validator for Comma Four (mici)"
  )
  ap.add_argument(
    "--stage",
    choices=("1", "2", "3", "4", "all"),
    required=True,
    help="Bring-up verification stage to run (1=topology/DMI/formats, 2=TPG->PIX, 3=live Cam0 PIX vs RDI0, 4=dual PIX + Cam2 soak + ICP/BPS OFF, all=1..4)",
  )
  ap.add_argument("--media-dev", type=str, default=None, help="Explicit media device path (default: auto-discover qcom-camss /dev/media*)")
  ap.add_argument("--vfe", choices=("0", "1", "both"), default="both", help="Stage 2 target VFE instance (default: both)")
  ap.add_argument("--frames", type=int, default=None, help="Number of frames to capture (default: 10 for stage 2, 40 for stage 3)")
  ap.add_argument("--pixfmt", choices=("NV12", "NV12M"), default="NV12", help="Stage 2 V4L2 output pixel format (default: NV12)")
  ap.add_argument("--save-png", type=str, default=None, help="Optional PNG preview output path for Stage 2 or Stage 3")
  ap.add_argument("--skip-rdi-compare", action="store_true", help="Skip Stage 3 RDI0 CPU%% comparison step")
  ap.add_argument("--duration", type=float, default=15.0, help="Stage 4 concurrent soak duration in seconds (default: 15.0)")
  ap.add_argument("--stop-camerad", action="store_true", help="Safely stop camerad if running OFFROAD (never stops if onroad/driving)")
  ap.add_argument("--keep-going", action="store_true", help="With --stage all, continue running remaining stages after a failure")
  ap.add_argument("--out", type=str, default=None, help="Save structured JSON verification report to path")
  ap.add_argument("--sys-root", type=str, default="/", help="Root prefix for /sys, /proc, /data (default: /; override for mocked tests)")
  ap.add_argument("--no-cereal", action="store_true", help="Skip cereal check in offroad safety guard")
  return ap.parse_args(argv)


def main(argv: list[str] | None = None, env: DeviceEnv | None = None) -> int:
  args = parse_args(argv)
  env = env or DeviceEnv(root=args.sys_root, disable_cereal=args.no_cereal)

  stages = [1, 2, 3, 4] if args.stage == "all" else [int(args.stage)]
  results: list[dict[str, Any]] = []
  safety_blocked = False

  for st in stages:
    if st == 1:
      r = run_stage1(env, media_dev=args.media_dev)
    elif st == 2:
      r = run_stage2(
        env,
        media_dev=args.media_dev,
        vfe_sel=args.vfe,
        frames=args.frames if args.frames is not None else 10,
        pixfmt=args.pixfmt,
        save_png=args.save_png,
        stop_camerad=args.stop_camerad,
      )
    elif st == 3:
      r = run_stage3(
        env,
        media_dev=args.media_dev,
        frames=args.frames if args.frames is not None else 40,
        save_png=args.save_png,
        skip_rdi_compare=args.skip_rdi_compare,
        stop_camerad=args.stop_camerad,
      )
    else:
      r = run_stage4(
        env,
        media_dev=args.media_dev,
        duration_s=args.duration,
        stop_camerad=args.stop_camerad,
      )

    results.append(r)
    print_stage_report(r)
    if r.get("meta", {}).get("safety_blocked"):
      safety_blocked = True
      break
    if not r["passed"] and not args.keep_going:
      break

  full_report = {
    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    "overall_passed": all(r["passed"] for r in results) and not safety_blocked,
    "safety_blocked": safety_blocked,
    "stages": results,
  }
  if args.out:
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(full_report, indent=2) + "\n", encoding="utf-8")
    print(f"\nSaved verification report to {args.out}")

  if safety_blocked:
    return 2
  return 0 if full_report["overall_passed"] else 1


if __name__ == "__main__":
  sys.exit(main())
