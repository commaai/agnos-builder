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
import base64
import fcntl
import glob
import gpiod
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

from contextlib import ExitStack, contextmanager
from urllib.parse import urlsplit

from enum import Enum

WEBBING_ICCID_PREFIX = "8985235"

logging.basicConfig(
  level=logging.INFO,
  format="%(asctime)s.%(msecs)03d %(levelname)-7s modem: %(message)s",
  datefmt="%H:%M:%S",
)

# modem control GPIOs, named in the board DT (RST_N and PWRKEY are active-high via inverter)
LTE_RST_N = "LTE_RST_N"
LTE_BOOT = "LTE_BOOT"
LTE_PWRKEY = "LTE_PWRKEY"
POWER_ON_TIMEOUT = 30.0

# links to whichever ports answer AT, see _sync_ports
AT_PORT = "/dev/modem_at0"
DOORBELL_PORT = "/dev/modem_at1"
STATE_PATH = "/dev/shm/modem"
AT_LOCK = "/dev/shm/modem.lock"  # shared with LPA
AT_INIT = [
  "ATE0",          # disable command echo
  "ATV1",          # verbose result codes
  "AT+CMEE=1",     # numeric +CME ERROR codes on failures (per 3GPP 27.007)
  "AT+CREG=0",     # no registration URCs: they carry the cell, which changes as the car moves, and each wakes the link
  "AT+CGREG=0",
  "AT+QSSLCLOSE=1",  # a doorbell left behind
]
# 3GPP TS 27.007 +COPS <AcT> -> network type
NETWORK_TYPE = {0: "gsm", 1: "gsm", 3: "gsm", 8: "gsm",
                2: "utran", 4: "utran", 5: "utran", 6: "utran",
                7: "lte", 9: "lte", 10: "lte",
                11: "nr", 12: "nr", 13: "nr"}

DIAL_CID = 1
# the modem's LAN on its USB Ethernet, where it's .1 and we're .2, and its DNS relays there, by modem
ECM_LAN = {"EG916": ("192.168.10", ["192.168.10.3", "192.168.10.4"]), "EG25": ("192.168.225", ["192.168.225.1"])}
# while the link sleeps behind the doorbell, every AT exchange wakes it: poll the modem only this often
SLEEP_POLL_INTERVAL = 120.0
# without data this long, reset the modem: it won't retry by itself after a SIM it didn't see at boot or that came loose,
# or a reject that latched (3GPP TS 24.301 5.5.1.2.5, like for a deactivated SIM). Doubles while that keeps happening,
# so one with no SIM, no coverage or roaming off abroad resets hourly at most
RESET_AFTER_MIN, RESET_AFTER_MAX = 300.0, 3600.0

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


_gpio_lines: dict[str, gpiod.Line] = {}


def _gpio(name: str, value: int):
  # held for the life of the process, so nothing else can take the line
  line = _gpio_lines.get(name)
  if line is None:
    line = gpiod.find_line(name)
    if line is None:
      raise RuntimeError(f"no GPIO line {name}")
    line.request(consumer="modem", type=gpiod.LINE_REQ_DIR_OUT, default_val=value)
    _gpio_lines[name] = line
  line.set_value(value)


def _pulse(name: str):
  _gpio(name, 1)
  try:
    time.sleep(1)
  finally:
    _gpio(name, 0)


def _modem_usb_present() -> bool:
  for p in glob.glob("/sys/bus/usb/devices/*/idVendor"):
    try:
      with open(p) as f:
        if f.read().strip() == "2c7c":  # Quectel
          return True
    except OSError:
      continue
  return False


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
  LAN and relays DNS there. The call survives the USB link suspending, so while the Doorbell is open the link
  autosuspends and the modem sleeps with it (AT+QSCLK=1) while LTE stays up. A host TCP connection that gets downlink
  data while the link sleeps is reset, so athenad only asks for the doorbell once it's disconnecting."""
  IFACE = "wwan0"  # an unmanaged name for NetworkManager, and the one the cellular firewall rules (rules.v4) name

  def __init__(self):
    self._sleep: bool | None = None

  def _power(self, attr: str, value: str):
    path = f"/sys/class/net/{self.IFACE}/device/../power/{attr}"  # the modem's USB device
    subprocess.run(["sudo", "tee", path], input=value, text=True, capture_output=True)

  def start(self, lan: str, dns: list[str]) -> bool:
    self._sleep = None
    if not (netdev := ecm_netdev()):
      logging.warning("no ECM interface, retrying")
      return False
    if netdev != self.IFACE:
      subprocess.run(["sudo", "ip", "link", "set", netdev, "down"], capture_output=True)
      subprocess.run(["sudo", "ip", "link", "set", netdev, "name", self.IFACE], capture_output=True)
    self.cleanup()
    # no route to the modem's LAN: a Wi-Fi LAN may be on the same subnet.
    # the default route's metric is its own, so replace can't take over another interface's default:
    # it comes after Wi-Fi (600) and a dev or rack usb0 (1000)
    for cmd in (["ip", "link", "set", self.IFACE, "up"],
                ["ip", "addr", "add", f"{lan}.2/24", "dev", self.IFACE, "noprefixroute"],
                ["ip", "route", "replace", "default", "via", f"{lan}.1", "dev", self.IFACE, "onlink", "metric", "2000"],
                ["ip", "route", "replace", "default", "via", f"{lan}.1", "dev", self.IFACE, "onlink", "table", "1000"],
                ["ip", "rule", "add", "from", f"{lan}.2", "table", "1000"],
                ["resolvectl", "dns", self.IFACE, *dns],
                ["resolvectl", "default-route", self.IFACE, "yes"]):
      if (r := subprocess.run(["sudo", *cmd], capture_output=True, text=True)).returncode != 0:
        logging.warning(f"{' '.join(cmd)} failed: {r.stderr.strip()}")
    self._power("autosuspend_delay_ms", "4000")  # after the last packet, for answers to come back
    logging.info(f"data on {self.IFACE} {lan}.2, DNS {dns}")
    return self.present()

  def present(self) -> bool:
    return os.path.exists(f"/sys/class/net/{self.IFACE}")

  def kill(self):
    if self.present():
      self._power("control", "on")
      subprocess.run(["sudo", "ip", "link", "set", self.IFACE, "down"], capture_output=True)
    self.cleanup()

  def cleanup(self):
    subprocess.run(["sudo", "ip", "-4", "addr", "flush", "dev", self.IFACE], capture_output=True)
    subprocess.run(["sudo", "ip", "route", "flush", "table", "1000"], capture_output=True)
    # rules don't have a flush; delete until none remain
    while subprocess.run(["sudo", "ip", "rule", "del", "table", "1000"], capture_output=True).returncode == 0:
      pass
    subprocess.run(["sudo", "resolvectl", "revert", self.IFACE], capture_output=True)

  def sleep(self, sleep: bool):
    if sleep != self._sleep:
      self._power("control", "auto" if sleep else "on")
      self._sleep = sleep


class Doorbell:
  """A websocket athena rings to wake the device while its modem sleeps, held open while athenad asks for it with
  ModemDoorbell (`<url> <jwt>`). It's on the modem's own TLS stack (AT+QSSL*), on its second AT port,
  in direct push mode: what athena sends comes in a URC, and a URC wakes the sleeping link. athena sends `hb` on
  connect and every 90 s, and `ring` when it wants the device, counted in doorbell_rings. A ring too many only costs
  athenad a reconnect."""
  HB, RING = b"\x81\x02hb", b"\x81\x04ring"  # unmasked websocket text frames
  SILENCE = 200.0  # without a heartbeat, then the connection is dead
  RETRY = 60.0

  def __init__(self):
    self.param = ""
    self.open = False  # athena answered, so the link can sleep
    self.rings = 0
    self._port = ExitStack()
    self._fd = -1
    self._buf = b""
    self._heard = self._retry_at = 0.0

  def update(self, param: str):
    """Opens, keeps open, or closes the doorbell for param."""
    if param != self.param:
      self.close()
      self.param = param
    elif self._fd >= 0 and time.monotonic() - self._heard > self.SILENCE:
      logging.info("doorbell: athena went quiet")
      self._fail()
    elif param and self._fd < 0 and time.monotonic() > self._retry_at:
      try:
        self._open(param)
      except Exception as e:
        logging.info(f"doorbell: {e!r}")
        self._fail()

  def _fail(self):
    self.close()
    self._retry_at = time.monotonic() + self.RETRY

  def _cmd(self, cmd: str, done: bytes = b"OK\r\n", timeout: float = 5.0):
    if cmd:
      os.write(self._fd, (cmd + "\r").encode())
    deadline = time.monotonic() + timeout
    while done not in self._buf:
      if b"ERROR" in self._buf or time.monotonic() > deadline:
        raise RuntimeError(f"{cmd or done!r}: {self._buf!r}")
      if select.select([self._fd], [], [], 0.2)[0]:
        self._buf += os.read(self._fd, 4096)
    self._buf = self._buf.split(done, 1)[1]

  def _open(self, param: str):
    url, _, jwt = param.partition(" ")
    u = urlsplit(url)
    self._fd = self._port.enter_context(_serial_port(DOORBELL_PORT, 460800, os.O_NONBLOCK))
    for cmd in ("ATE0", 'AT+QURCCFG="urcport","usbmodem"', 'AT+QSSLCFG="seclevel",1,0', 'AT+QSSLCFG="sni",1,1',
                "AT+QSSLCLOSE=1"):
      self._cmd(cmd)
    self._cmd(f'AT+QSSLOPEN=1,1,1,"{u.hostname}",{u.port or 443},1', b"+QSSLOPEN: 1,0\r\n", 30)
    request = (f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}\r\nSec-WebSocket-Version: 13\r\n"
               f"Cookie: jwt={jwt}\r\n\r\n").encode()
    self._cmd(f"AT+QSSLSEND=1,{len(request)}", b">")
    os.write(self._fd, request)
    self._cmd("", b"SEND OK\r\n", 10)
    self._heard = time.monotonic()

  def close(self):
    if self._fd >= 0:
      self._buf = b""  # not a failed open's ERROR
      try:
        self._cmd("AT+QSSLCLOSE=1", timeout=10)
        self._cmd('AT+QURCCFG="urcport","usbat"')
      except Exception as e:
        logging.info(f"doorbell close: {e!r}")
      self._port.close()
    self._fd, self._buf, self.open = -1, b"", False

  def wait(self, timeout: float):
    """Waits up to timeout for athena."""
    if self._fd < 0:
      time.sleep(timeout)
      return
    if select.select([self._fd], [], [], timeout)[0]:
      self._buf = (self._buf + os.read(self._fd, 4096))[-4096:]
      self._heard = time.monotonic()
    # what's already in _buf too: the first hb can come in with SEND OK
    if b'+QSSLURC: "closed"' in self._buf:
      logging.info("doorbell closed by athena")
      self._fail()
    elif not self.open:
      self.open = self.HB in self._buf
      if self.open:
        logging.info(f"doorbell open to {urlsplit(self.param).hostname}")
        self._buf = self._buf.rsplit(self.HB, 1)[1]  # a ring may follow
    elif self.RING in self._buf:
      self.rings += 1
      logging.info(f"doorbell rang ({self.rings})")
      self._buf = self._buf.rsplit(self.RING, 1)[1]
    self._buf = self._buf[-64:]  # what may be the start of the next frame or URC


class Modem:
  def __init__(self):
    self._data = EcmSession()
    self._reset_for: list[str] = []  # what the last reset was for
    self._silent_since: float | None = None  # the modem stopped answering AT, see _at
    self._apn = ""  # blank = network-provided via PCO
    self._roaming_allowed = True
    self._initializing = False  # see _at
    self._seen_at = 0.0
    self._next_poll = 0.0
    self._offline_since: float | None = None
    self._reset_after = RESET_AFTER_MIN
    self.running = True
    self.S = INITIAL_STATE.copy()
    self._doorbell = Doorbell()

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
    # qcautoconnect only dials if auto-connect names our context: an EG916 left on "3,0" stays registered without data.
    # Takes effect at once and is kept across resets. The EG25 doesn't have it and dials anyway
    if (ctl := self._atv("AT+QNETDEVCTL?", "+QNETDEVCTL:")) is not None and ctl.split(",")[:3] != ["3", str(DIAL_CID), "0"]:
      logging.warning(f"auto-connect was '{ctl}', setting it to CID {DIAL_CID}")
      self._at(f"AT+QNETDEVCTL=3,{DIAL_CID},0")  # no URCs: each one wakes the link
    if modem_version.startswith("EG25"):
      self._configure_eg25()
    self._at("AT+QSCLK=1")  # the modem sleeps when its USB link does
    if set(stale) <= set(self._reset_for):  # what's left didn't take with the last reset
      if stale:
        logging.warning(f"{stale} didn't take, going on without")
      self._reset_for = stale
      return True
    for c in stale:
      self._at(c)
    logging.warning(f"{stale}, resetting the modem to take them")
    if self._reset():
      self._reset_for = stale  # only a reset that happened counts
    return False

  def _reset(self) -> bool:
    """Returns once the modem is gone, or init would talk to the old one. False if it didn't go"""
    self._at("AT+CFUN=1,1")
    self._seen_at = time.monotonic()
    if self._silent_since:  # hung, it didn't hear that
      self._power_on()
    for _ in range(100):
      if not os.path.exists(AT_PORT):
        return True
      time.sleep(0.1)
    return False

  def _check_offline(self):
    if self.S["connected"]:
      self._offline_since, self._reset_after = None, RESET_AFTER_MIN
    elif not os.path.exists(AT_PORT):  # booting, or gone: nothing to reset
      self._offline_since = None
    elif not self._offline_since:
      self._offline_since = time.monotonic()
    elif time.monotonic() - self._offline_since > self._reset_after:
      logging.warning(f"no data for {self._reset_after:.0f} s, resetting the modem")
      self._doorbell.update("")  # off its port before that goes
      self._offline_since = None  # a reset that didn't take is retried after the same wait
      if self._reset():
        self._reset_after = min(self._reset_after * 2, RESET_AFTER_MAX)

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

    for link, tty in zip((AT_PORT, DOORBELL_PORT), reversed(ports)):
      subprocess.run(["sudo", "ln", "-sfn", os.path.basename(tty), link], capture_output=True)
    logging.info(f"AT port {ports[1]}, doorbell port {ports[0]}")
    return True

  def _power_on(self):
    logging.info("powering on modem")
    _gpio(LTE_BOOT, 0)  # regular boot mode
    _pulse(LTE_RST_N)
    if self.running:
      _pulse(LTE_PWRKEY)
    self._seen_at = time.monotonic()

  def _power_off(self):
    if _modem_usb_present():
      logging.info("powering off modem")
      _pulse(LTE_PWRKEY)

  def _do_initializing(self):
    if not glob.glob("/dev/ttyUSB*"):
      if time.monotonic() - self._seen_at >= POWER_ON_TIMEOUT:
        self._power_on()
      return State.INITIALIZING
    self._seen_at = time.monotonic()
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
    self._at('AT+QURCCFG="urcport","usbat"')  # the doorbell moves URCs to its port while it's open: back, if it didn't close
    logging.info(f"APN '{self._apn or '(network-provided)'}', roaming={'on' if self._roaming_allowed else 'off'}")
    if not self._data.start(*lan):
      return State.INITIALIZING
    self._publish_state()
    return State.CONNECTED

  def _resting(self) -> bool:
    """The link sleeps behind the doorbell, and every AT exchange would wake it: poll once a SLEEP_POLL_INTERVAL."""
    if self._doorbell.open and self.S["connected"] and time.monotonic() < self._next_poll:
      return True
    self._next_poll = time.monotonic() + SLEEP_POLL_INTERVAL
    return False

  def _stop_data(self):
    self._doorbell.update("")  # off its port before anything probes it
    self._data.kill()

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
    self._doorbell.update(self._read_param("ModemDoorbell"))
    if self._resting():
      return State.CONNECTED
    if (iccid := (self._atv("AT+QCCID", "+QCCID:") or "").rstrip("F")) and iccid != self.S["iccid"]:
      logging.warning(f"iccid changed: {self.S['iccid']} -> {iccid}")
      return self._reconnect()
    self._poll()
    if self._silent_since and time.monotonic() - self._silent_since > 60:  # hard-reset: the modem stuck
      return self._reconnect(reset=True)
    return State.CONNECTED

  def _reconnect(self, reset: bool = False):
    logging.warning("reconnecting")
    self._stop_data()
    self._silent_since = None
    self._publish_state(**INITIAL_STATE)
    if reset:
      self._power_on()
    else:
      self._seen_at = time.monotonic()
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
    self._power_on()
    state = State.INITIALIZING
    while self.running:
      try:
        prev = state
        state = self._do_connected() if state == State.CONNECTED else self._do_initializing()
        self._check_offline()
        if state != prev:
          self._publish_state(state=state.value)
          logging.info(f"{prev.value} -> {state.value}")
        self._doorbell.wait(STATE_WAIT)
        door = {"doorbell": self._doorbell.open, "doorbell_rings": self._doorbell.rings}
        if any(self.S.get(k) != v for k, v in door.items()):
          self._publish_state(**door)
        self._data.sleep(self._doorbell.open)
      except Exception:
        logging.exception(f"error in {state.value}")
        state = self._reconnect()
        time.sleep(STATE_WAIT)

  def stop(self):
    self.running = False
    self._stop_data()
    self._power_off()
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
