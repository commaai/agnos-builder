#!/usr/bin/env python3
# Source: commaai/openpilot@6b592ae2ccf68d1b3b89a8c544b12ecb074f3a8f
# openpilot/common/hardware/comma/modem.py; Webbing ICCID prefix inlined.
# Copyright (c) 2018, Comma.ai, Inc.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
import fcntl
import glob
import json
import logging
import os
import select
import signal
import string
import subprocess
import tempfile
import termios
import time

from contextlib import contextmanager

from enum import Enum

WEBBING_ICCID_PREFIX = "8985235"

logging.basicConfig(
  level=logging.INFO,
  format="%(asctime)s.%(msecs)03d %(levelname)-7s modem: %(message)s",
  datefmt="%H:%M:%S",
)

# links to whichever ports answer AT, see _sync_ports
AT_PORT = "/dev/modem_at0"
STATE_PATH = "/dev/shm/modem"
AT_LOCK = "/dev/shm/modem.lock"  # shared with LPA
AT_INIT = [
  "ATE0",          # disable command echo
  "ATV1",          # verbose result codes
  "AT+CMEE=1",     # numeric +CME ERROR codes on failures (per 3GPP 27.007)
  "AT+CREG=0",     # no registration URCs, nothing reads them
  "AT+CGREG=0",
]
# 3GPP TS 27.007 +COPS <AcT> -> network type
NETWORK_TYPE = {0: "gsm", 1: "gsm", 3: "gsm", 8: "gsm",
                2: "utran", 4: "utran", 5: "utran", 6: "utran",
                7: "lte", 9: "lte", 10: "lte",
                11: "nr", 12: "nr", 13: "nr"}

DIAL_CID = 1
# the modem's LAN on its USB Ethernet, where it's .1 and we're .2, and its DNS relays there, by modem
ECM_LAN = {"EG916": ("192.168.10", ["192.168.10.3", "192.168.10.4"]), "EG25": ("192.168.225", ["192.168.225.1"])}

INITIAL_STATE: dict[str, object] = {
  "seconds_since_boot": 0,
  "state": "INITIALIZING",
  "connected": False, "ip_address": "",
  "iccid": "", "mcc_mnc": "", "imei": "", "modem_version": "",
  "signal_strength": 0, "signal_quality": 0,
  "network_type": "unknown", "operator": "", "band": "", "channel": 0,
  "temperatures": [], "extra": "",
  "tx_bytes": 0, "rx_bytes": 0,
}


@contextmanager
def _serial_port(port: str, baudrate: int, flags: int = 0):
  fd = os.open(port, os.O_RDWR | os.O_NOCTTY | flags)
  try:
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0
    attrs[1] = 0
    attrs[2] = termios.CLOCAL | termios.CREAD | termios.CS8
    attrs[3] = 0
    attrs[4] = attrs[5] = getattr(termios, f"B{baudrate}")
    attrs[6][termios.VMIN] = 0
    attrs[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    yield fd
  finally:
    os.close(fd)


def _read_line(fd: int, timeout: float) -> bytes:
  data = bytearray()
  deadline = time.monotonic() + timeout
  while True:
    readable, _, _ = select.select([fd], [], [], max(0.0, deadline - time.monotonic()))
    if not readable:
      return bytes(data)
    byte = os.read(fd, 1)
    if not byte:
      return bytes(data)
    data.extend(byte)
    if byte == b"\n":
      return bytes(data)


def _answers_at(port: str, timeout: float = 0.3) -> bool:
  deadline = time.monotonic() + timeout
  try:
    with _serial_port(port, 9600, os.O_NONBLOCK) as fd:
      termios.tcflush(fd, termios.TCIFLUSH)
      os.write(fd, b"AT\r")
      while (remaining := deadline - time.monotonic()) > 0:
        if _read_line(fd, remaining).strip() == b"OK":
          return True
  except OSError:
    pass
  return False


class State(Enum):
  INITIALIZING = "INITIALIZING"
  CONNECTED = "CONNECTED"


STATE_WAIT = 1.0  # seconds to wait after each state handler returns


def ecm_netdev() -> str:
  """The modem's USB Ethernet (cdc_ether) interface, or "" if it has none."""
  for dev in glob.glob("/sys/class/net/*/device"):
    try:
      drv = os.path.basename(os.readlink(f"{dev}/driver"))
      with open(f"{dev}/../idVendor") as f:
        vendor = f.read().strip()
    except OSError:
      continue
    if drv == "cdc_ether" and vendor == "2c7c":  # Quectel
      return dev.split("/")[4]
  return ""


class EcmSession:
  """Data over the modem's USB Ethernet (ECM). The modem keeps the call up by itself (qcautoconnect), NATs it to its
  LAN and relays DNS there."""
  IFACE = "wwan0"  # an unmanaged name for NetworkManager, and the one the cellular firewall rules (rules.v4) name

  def start(self, lan: str, dns: list[str]) -> bool:
    if not (netdev := ecm_netdev()):
      logging.warning("no ECM interface, retrying")
      return False
    if netdev != self.IFACE:
      subprocess.run(["sudo", "ip", "link", "set", netdev, "down"], capture_output=True)
      subprocess.run(["sudo", "ip", "link", "set", netdev, "name", self.IFACE], capture_output=True)
    self.cleanup()
    # no route to the modem's LAN: a Wi-Fi LAN may be on the same subnet
    for cmd in (["ip", "link", "set", self.IFACE, "up"],
                ["ip", "addr", "add", f"{lan}.2/24", "dev", self.IFACE, "noprefixroute"],
                ["ip", "route", "add", "default", "via", f"{lan}.1", "dev", self.IFACE, "onlink", "metric", "1000"],
                ["ip", "route", "add", "default", "via", f"{lan}.1", "dev", self.IFACE, "onlink", "table", "1000"],
                ["ip", "rule", "add", "from", f"{lan}.2", "table", "1000"],
                ["resolvectl", "dns", self.IFACE, *dns],
                ["resolvectl", "default-route", self.IFACE, "yes"]):
      if (r := subprocess.run(["sudo", *cmd], capture_output=True, text=True)).returncode != 0:
        logging.warning(f"{' '.join(cmd)} failed: {r.stderr.strip()}")
    logging.info(f"data on {self.IFACE} {lan}.2, DNS {dns}")
    return self.present()

  def present(self) -> bool:
    return os.path.exists(f"/sys/class/net/{self.IFACE}")

  def kill(self):
    if self.present():
      subprocess.run(["sudo", "ip", "link", "set", self.IFACE, "down"], capture_output=True)
    self.cleanup()

  def cleanup(self):
    subprocess.run(["sudo", "ip", "-4", "addr", "flush", "dev", self.IFACE], capture_output=True)
    subprocess.run(["sudo", "ip", "route", "flush", "table", "1000"], capture_output=True)
    # rules don't have a flush; delete until none remain
    while subprocess.run(["sudo", "ip", "rule", "del", "table", "1000"], capture_output=True).returncode == 0:
      pass
    subprocess.run(["sudo", "resolvectl", "revert", self.IFACE], capture_output=True)


class Modem:
  def __init__(self):
    self._data = EcmSession()
    self._reset_for: list[str] = []  # what the last reset was for
    self._silent_since: float | None = None  # the modem stopped answering AT, see _at
    self._apn = ""  # blank = network-provided via PCO
    self._roaming_allowed = True
    self._initializing = False  # see _at
    self.running = True
    self.S = INITIAL_STATE.copy()

  @staticmethod
  def _read_param(key):
    try:
      with open(f"/data/params/d/{key}") as f:
        return f.read().strip()
    except FileNotFoundError:
      return ""

  def _is_roaming_allowed(self) -> bool:
    if self.S["iccid"].startswith(WEBBING_ICCID_PREFIX):
      return True
    return self._read_param("GsmRoaming") == "1"

  def _publish_state(self, **kwargs):
    self.S.update(kwargs)
    self.S["seconds_since_boot"] = time.monotonic()
    with tempfile.NamedTemporaryFile(mode="w", dir="/dev/shm", delete=False) as f:
      json.dump(self.S, f, indent=2)
    os.chmod(f.name, 0o644)
    os.replace(f.name, STATE_PATH)

  def _at(self, cmd):
    """Send AT command, return response lines. [] on error, or if another process (LPA, qcomgpsd) holds the port
    outside of initializing: there every command has to take effect, so it waits for the port."""
    fd = os.open(AT_LOCK, os.O_CREAT | os.O_RDWR, 0o666)
    try:
      fcntl.flock(fd, fcntl.LOCK_EX if self._initializing else fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
      os.close(fd)
      self._silent_since = None  # someone else is talking to it
      return []
    try:
      with _serial_port(AT_PORT, 9600) as serial_fd:
        termios.tcflush(serial_fd, termios.TCIFLUSH)
        command = (cmd + "\r").encode()
        while command:
          command = command[os.write(serial_fd, command):]
        lines = []
        while True:
          raw = _read_line(serial_fd, 5)
          if not raw:
            raise TimeoutError("AT timeout")
          line = raw.decode(errors="ignore").strip()
          if not line:
            continue
          if line == "OK":
            break
          if line == "ERROR" or line.startswith("+CME ERROR"):
            raise RuntimeError(line)
          lines.append(line)
        self._silent_since = None
        return lines
    except RuntimeError as e:
      self._silent_since = None
      logging.info(f"AT {cmd} failed: {e}")
      return []
    except (TimeoutError, OSError) as e:
      self._silent_since = self._silent_since or time.monotonic()
      logging.info(f"AT {cmd} failed: {e}")
      return []
    finally:
      fcntl.flock(fd, fcntl.LOCK_UN)
      os.close(fd)

  def _atv(self, cmd, pfx):
    for line in self._at(cmd):
      if pfx in line and ":" in line:
        return line.split(":", 1)[1].strip()
    return None

  def _init_at_channel(self) -> bool:
    """Run AT_INIT and confirm ATE0 took effect. Returns False if echo is still on."""
    for c in AT_INIT:
      self._at(c)
    r = self._at("AT+CGMI")
    return bool(r) and not r[0].startswith("AT")

  def _setup_data(self, modem_version: str) -> bool:
    """The modem brings data up by itself, on its USB Ethernet. Returns False if it isn't ready or that took a reset."""
    want = {'"usbnet"': "1", '"qcautoconnect"': "1",
            '"roamservice"': "2" if self._roaming_allowed else "1"}  # data while roaming, or not
    stale = []
    for key, value in want.items():
      if (v := self._atv(f"AT+QCFG={key}", "+QCFG:")) is None:
        logging.warning("modem not ready, retrying")  # errors for a few seconds after it boots
        return False
      if v.split(",")[-1].strip() != value:
        stale.append(f"AT+QCFG={key},{value}")
    if not (contexts := [ln for ln in self._at("AT+CGDCONT?") if ln.startswith("+CGDCONT:")]):
      logging.warning("modem not ready, retrying")
      return False
    cid = [[f.strip('"') for f in ln.split(",")[1:3]] for ln in contexts if ln.startswith(f"+CGDCONT: {DIAL_CID},")]
    if cid != [["IP", self._apn]]:  # IPv4 only: nothing here handles IPv6 on wwan0
      stale.append(f'AT+CGDCONT={DIAL_CID},"IP","{self._apn}"')  # blank lets the carrier supply one via PCO
    if modem_version.startswith("EG25"):
      self._configure_eg25()
    if set(stale) <= set(self._reset_for):  # what's left didn't take with the last reset
      if stale:
        logging.warning(f"{stale} didn't take, going on without")
      self._reset_for = stale
      return True
    for c in stale:
      self._at(c)
    logging.warning(f"{stale}, resetting the modem to take them")
    self._at("AT+CFUN=1,1")
    for _ in range(100):  # until it's gone, or init would talk to the old one
      if not os.path.exists(AT_PORT):
        self._reset_for = stale  # only a reset that happened counts
        break
      time.sleep(0.1)
    return False

  def _configure_eg25(self):
    cmds = [
      # clear initial EPS bearer APN (some carriers reject the default)
      'AT+CGDCONT=0,"IP",""',

      # SIM hot swap
      'AT+QSIMDET=1,0',
      'AT+QSIMSTAT=1',

      # configure modem as data-centric
      'AT+QNVW=5280,0,"0102000000000000"',
      'AT+QNVFW="/nv/item_files/ims/IMS_enable",00',
      'AT+QNVFW="/nv/item_files/modem/mmode/ue_usage_setting",01',
    ]
    for c in cmds:
      self._at(c)

  def _sync_ports(self) -> bool:
    """The modem's nodes come up root only every time it enumerates, and their numbers
    move if something is holding the old ones. Ask them which are AT ports and link those."""
    ttys = sorted(glob.glob("/dev/ttyUSB*"), key=lambda p: int(p.removeprefix("/dev/ttyUSB")), reverse=True)
    subprocess.run(["sudo", "chgrp", "dialout", *ttys], capture_output=True)
    subprocess.run(["sudo", "chmod", "660", *ttys], capture_output=True)

    fd = os.open(AT_LOCK, os.O_CREAT | os.O_RDWR, 0o666)
    try:
      fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
      os.close(fd)
      return False
    try:
      # the AT ports are the highest two, stop there to stay off the GPS and debug ports
      ports = []
      for tty in ttys:
        if _answers_at(tty):
          ports.append(tty)
        if len(ports) == 2:
          break
    finally:
      fcntl.flock(fd, fcntl.LOCK_UN)
      os.close(fd)
    if len(ports) != 2:
      logging.warning(f"found AT ports {ports} in {ttys}, retrying")
      return False

    subprocess.run(["sudo", "ln", "-sfn", os.path.basename(ports[1]), AT_PORT], capture_output=True)
    logging.info(f"AT port {ports[1]}")
    return True

  def _do_initializing(self):
    if not glob.glob("/dev/ttyUSB*"):
      return State.INITIALIZING
    self._initializing = True
    try:
      return self._initialize()
    finally:
      self._initializing = False

  def _initialize(self):
    logging.info("port found, initializing")

    if not self._sync_ports():
      return State.INITIALIZING

    if not self._init_at_channel():
      logging.warning("AT echo still on, retrying")
      return State.INITIALIZING

    identity = self._read_identity()
    if not identity["iccid"] or not identity["imei"]:
      logging.warning(f"identity read incomplete: {identity}, retrying")
      return State.INITIALIZING

    if not (lan := next((v for k, v in ECM_LAN.items() if identity["modem_version"].startswith(k)), None)):
      logging.warning(f"unknown modem {identity['modem_version']}, retrying")
      return State.INITIALIZING
    self.S.update(identity)
    self._apn = self._read_param("GsmApn")
    self._roaming_allowed = self._is_roaming_allowed()
    if not self._setup_data(identity["modem_version"]):
      return State.INITIALIZING
    logging.info(f"APN '{self._apn or '(network-provided)'}', roaming={'on' if self._roaming_allowed else 'off'}")
    if not self._data.start(*lan):
      return State.INITIALIZING
    self._publish_state()
    return State.CONNECTED

  def _read_identity(self):
    def first_line(cmd):
      r = self._at(cmd)
      return r[0].strip() if r else ""

    imei = first_line("AT+CGSN")
    if not (imei.isdigit() and 14 <= len(imei) <= 17):  # 3GPP TS 23.003
      imei = ""

    iccid = (self._atv("AT+QCCID", "+QCCID:") or "").rstrip("F")
    if not all(c in string.hexdigits for c in iccid):
      iccid = ""

    imsi = first_line("AT+CIMI")
    mcc_mnc = imsi[:6] if imsi.isdigit() and len(imsi) >= 6 else ""

    modem_version = first_line("AT+GMR")

    logging.info(f"imei={imei} iccid={iccid} mcc_mnc={mcc_mnc} ver={modem_version}")
    return {"imei": imei, "iccid": iccid, "mcc_mnc": mcc_mnc, "modem_version": modem_version}

  def _params_changed(self) -> bool:
    new_apn = self._read_param("GsmApn")
    if new_apn != self._apn:
      logging.info(f"GsmApn changed: '{self._apn}' -> '{new_apn}'")
      return True
    new_roaming = self._is_roaming_allowed()
    if new_roaming != self._roaming_allowed:
      logging.info(f"roaming changed: {self._roaming_allowed} -> {new_roaming}")
      return True
    return False

  def _do_connected(self):
    # the interface goes when the modem resets
    if not self._data.present() or not os.path.exists(AT_PORT) or self._params_changed():
      return self._reconnect()
    if (iccid := (self._atv("AT+QCCID", "+QCCID:") or "").rstrip("F")) and iccid != self.S["iccid"]:
      logging.warning(f"iccid changed: {self.S['iccid']} -> {iccid}")
      return self._reconnect()
    self._poll()
    if self._silent_since and time.monotonic() - self._silent_since > 60:  # set it up again: the modem stuck
      return self._reconnect()
    return State.CONNECTED

  def _reconnect(self):
    logging.warning("reconnecting")
    self._data.kill()
    self._publish_state(**INITIAL_STATE)
    return State.INITIALIZING

  def _poll_signal(self) -> dict:
    v = self._atv("AT+CSQ", "+CSQ:")
    if not v:
      return {}
    try:
      rssi = int(v.split(",")[0])
      if rssi == 99:
        return {}
      return {"signal_strength": rssi, "signal_quality": min(100, int(rssi / 31 * 100))}
    except (ValueError, IndexError):
      return {}

  def _poll_operator(self) -> dict:
    v = self._atv("AT+COPS?", "+COPS:")
    if not v:
      return {}
    p = v.split(",")
    out: dict = {}
    try:
      if len(p) >= 3:
        out["operator"] = p[2].strip('"')
      if len(p) >= 4:
        out["network_type"] = NETWORK_TYPE.get(int(p[3]), "unknown")
    except (ValueError, IndexError):
      pass
    return out

  def _poll_band(self) -> dict:
    v = self._atv("AT+QNWINFO", "+QNWINFO:")
    if not v:
      return {}
    info = v.replace('"', '').split(",")
    try:
      if len(info) >= 4:
        return {"band": info[2], "channel": int(info[3])}
    except ValueError:
      pass
    return {}

  def _poll_extra(self) -> dict:
    v = self._atv('AT+QENG="servingcell"', "+QENG:")
    return {"extra": v.replace('"', '')} if v else {}

  def _poll_temps(self) -> dict:
    v = self._atv("AT+QTEMP", "+QTEMP:")
    if not v:
      return {}
    try:
      return {"temperatures": [t for t in (int(x) for x in v.split(",") if x.strip()) if t != 255]}
    except (ValueError, IndexError):
      return {}

  def _poll_iface(self) -> dict:
    """Is the call up: `+QNETDEVSTATUS: 0` without one, more fields with one."""
    if (v := self._atv("AT+QNETDEVSTATUS?", "+QNETDEVSTATUS:")) is None:
      return {}
    if "," not in v:
      if self.S["connected"]:
        logging.warning("data call down")
      return {"connected": False, "ip_address": ""}
    # ours is on the modem's LAN, show the one the network gave
    ip = (self._atv(f"AT+CGPADDR={DIAL_CID}", "+CGPADDR:") or "").split(",")[-1].strip('" ')
    return {"ip_address": ip, "connected": True}

  def _poll_byte_counters(self) -> dict:
    try:
      with open(f"/sys/class/net/{self._data.IFACE}/statistics/tx_bytes") as f:
        tx = int(f.read().strip())
      with open(f"/sys/class/net/{self._data.IFACE}/statistics/rx_bytes") as f:
        rx = int(f.read().strip())
    except Exception:
      return {}
    return {"tx_bytes": tx, "rx_bytes": rx}

  def _poll(self):
    s: dict = {}
    for fn in (self._poll_signal, self._poll_operator, self._poll_band,
               self._poll_extra, self._poll_temps, self._poll_iface,
               self._poll_byte_counters):
      s.update(fn())
      if self._silent_since:  # the rest would time out too
        break
    if s:
      self._publish_state(**s)

  def run(self):
    logging.info("starting")
    self._publish_state(state=State.INITIALIZING.value)
    self._data.kill()  # what a previous run left
    state = State.INITIALIZING
    while self.running:
      try:
        prev = state
        state = self._do_connected() if state == State.CONNECTED else self._do_initializing()
        if state != prev:
          self._publish_state(state=state.value)
          logging.info(f"{prev.value} -> {state.value}")
      except Exception:
        logging.exception(f"error in {state.value}")
        state = self._reconnect()
      time.sleep(STATE_WAIT)

  def stop(self):
    self.running = False
    self._data.kill()
    try:
      os.remove(STATE_PATH)
    except FileNotFoundError:
      pass


def main():
  m = Modem()

  def _sig(*_):
    m.running = False

  signal.signal(signal.SIGINT, _sig)
  signal.signal(signal.SIGTERM, _sig)
  m.run()
  m.stop()


if __name__ == "__main__":
  main()
