#!/usr/local/venv/bin/python
# run with openpilot stopped
import fcntl
import glob
import importlib
import importlib.metadata
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest

PARAMS = "/data/params/d"
LOG = "/var/log/messages"
APPS = ("/usr/comma/setup", "/usr/comma/reset", "/usr/comma/updater")

# signs of a crash, restart loop or broken filesystem
LOG_ERRORS = ["segfault", "core dumped", "Traceback (most recent call last)", "Out of memory", "Memory cgroup out of memory", "oom-kill",
              "EXT4-fs error", "I/O error"]
# process names allowed to listen on anything but loopback
LISTENERS = {"sshd", "avahi-daemon"}
MAX_BOOT_TIME = 5  # seconds from kernel start to magic
DRM_IOCTL_WAIT_VBLANK = 0xC018643A
DRM_VBLANK_RELATIVE = 0x1
# without /data/pythonpath, like after a factory reset
NO_DATA_ENV = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}


def run(*cmd):
  return subprocess.run(cmd, capture_output=True, text=True).stdout.strip()

def wait_for(f, timeout=10):
  end = time.monotonic() + timeout
  while time.monotonic() < end:
    if f():
      return True
    time.sleep(0.1)
  return f()

def service_pid(name):
  """None if it isn't running."""
  m = re.match(r"run: .*?: \(pid (\d+)\)", run("sudo", "sv", "status", name))
  return int(m[1]) if m else None

def service_started(name):
  """Seconds after the kernel started."""
  with open(f"/proc/{service_pid(name)}/stat") as f:
    return int(f.read().rsplit(")", 1)[1].split()[19]) / os.sysconf("SC_CLK_TCK")

def read(path):
  with open(path) as f:
    return f.read().strip("\0\n ")

def read_log():
  log = ""
  for path in (LOG + ".1", LOG):
    if os.path.exists(path):
      with open(path, errors="replace") as f:
        log += f.read()
  return log

def refresh_rate(n=60):
  """The panel's vblanks per second, whoever's drawing."""
  with open("/dev/dri/card0", "rb", buffering=0) as f:
    def vblank():
      # struct drm_wait_vblank, with the request {type, sequence, signal} replaced by {type, sequence, sec, usec}
      buf = bytearray(struct.pack("IIQ8x", DRM_VBLANK_RELATIVE, 1, 0))
      fcntl.ioctl(f, DRM_IOCTL_WAIT_VBLANK, buf)
      _, seq, sec, usec = struct.unpack("IIqq", buf)
      return seq, sec + usec / 1e6
    s0, t0 = vblank()
    for _ in range(n):
      s1, t1 = vblank()
  return (s1 - s0) / (t1 - t0)


class ParamToggle:
  """Flips a param and puts it, and whether its service runs, back as they were. Something else can run the service
  without the param, like the rack starting sshd for one boot, so restoring the param alone could stop it."""
  def __init__(self, name, service):
    self.path = os.path.join(PARAMS, name)
    self.service = service

  def __enter__(self):
    # the rack stops the watcher so it can always log in
    if service_pid("param_watcher") is None:
      raise unittest.SkipTest("nothing watches the params")
    self.was_active = service_pid(self.service) is not None
    try:
      with open(self.path) as f:
        self.orig = f.read()
    except FileNotFoundError:
      self.orig = None
    return self

  def set(self, enabled, check):
    with open(self.path, "w") as f:
      f.write("1" if enabled else "0")
    return wait_for(check)

  def __exit__(self, *args):
    if self.orig is None:
      os.remove(self.path)
    else:
      with open(self.path, "w") as f:
        f.write(self.orig)
    time.sleep(3)  # param_watcher.sh looks once a second
    if (service_pid(self.service) is not None) != self.was_active:
      subprocess.run(["sudo", "sv", "up" if self.was_active else "down", self.service], check=True)


class TestAgnos(unittest.TestCase):
  def test_boot_jobs(self):
    log = read_log()
    for job in re.findall(r"^run_init (\w+)$", read("/usr/comma/boot.sh"), re.M):
      with self.subTest(job=job):
        self.assertTrue(re.search(rf" boot: \S*{job} done in", log))

  def test_services_running(self):
    # started by params, not on every device, stopped by the rack, and done once the clock is right
    skip = {"ssh", "adbd", "power_drop_monitor", "param_watcher", "timesync"}
    log = read_log()
    for name in set(glob.glob("*", root_dir="/etc/service")) - skip:
      with self.subTest(service=name):
        self.assertIsNotNone(service_pid(name))
        # comma is restarted by hand, and console after every login
        if name not in ("comma", "console"):
          self.assertNotIn(f" {name}: exited:", log)

  def test_init(self):
    self.assertEqual(run("sudo", "readlink", "/proc/1/exe"), "/usr/sbin/runit")
    # installing a package does this, and it must not end anything
    services = run("pgrep", "-o", "runsvdir")
    subprocess.run(["sudo", "kill", "-ALRM", "1"], check=True)
    time.sleep(1)
    self.assertEqual(run("pgrep", "-o", "runsvdir"), services)
    # a package can bring these back
    for path in ("/usr/lib/systemd/systemd", "/usr/bin/udevadm", "/usr/lib/polkit-1/polkitd"):
      self.assertFalse(os.path.exists(path), path)

  def test_limits(self):
    self.assertEqual(int(read("/proc/irq/default_smp_affinity"), 16), 3)
    background = "/sys/fs/cgroup/background"
    self.assertEqual(read(f"{background}/memory.max"), str(512 * 1024**2))
    self.assertEqual(read(f"{background}/pids.max"), "512")
    self.assertEqual(read(f"{background}/networkd/memory.max"), str(128 * 1024**2))
    self.assertEqual(run("sudo", "bash", "-c", "ulimit -Hn"), "524288")
    for path in ("/dev/pts", "/dev/shm", "/sys/kernel/debug", "/sys/fs/pstore"):
      self.assertTrue(os.path.ismount(path), path)

  def test_background(self):
    # services.sh puts them there. everything else is the app's
    app = {"adbd", "comma", "console", "magic"}
    cpusets = "/dev/cpusets/background"
    self.assertEqual(read(f"{cpusets}/cpuset.cpus"), "0-1")
    self.assertEqual(read(f"{cpusets}/cpu.shares"), "64")
    self.assertEqual(read(f"{cpusets}/cpu.rt_runtime_us"), "0")
    background = set(read(f"{cpusets}/cgroup.procs").split())
    for d in glob.glob("/etc/service/*") + glob.glob("/etc/service/*/log"):
      name = d.removeprefix("/etc/service/")
      pid = service_pid(name)
      if pid is None:
        continue
      with self.subTest(service=name):
        self.assertEqual(str(pid) in background, name not in app)
        self.assertEqual(run("ionice", "-p", str(pid)) == "idle", name not in app)

  def test_uevent_helper(self):
    self.assertEqual(read("/sys/kernel/uevent_helper"), "/usr/comma/uevent_helper.sh")

  def test_no_log_errors(self):
    log = read_log()
    for s in LOG_ERRORS:
      self.assertNotIn(s, log)

  def test_log(self):
    # a service, and the kernel from before anything could log
    log = read_log()
    self.assertRegex(log, r"(?m)^\S+ \d magic\S*: ")
    self.assertRegex(log, r"(?m)^\S+ \d kernel: .*Linux version ")
    line = f"test_agnos {time.monotonic()}"
    subprocess.run(["logger", "-p", "user.warning", "-t", "test_agnos", line], check=True)
    self.assertTrue(wait_for(lambda: f" 4 test_agnos: {line}\n" in read_log()))

  def test_no_kernel_crashes(self):
    dmesg = run("sudo", "dmesg")
    for s in ("Internal error: Oops", "BUG:", "Kernel panic"):
      self.assertNotIn(s, dmesg)

  def test_boot_time(self):
    self.assertLess(service_started("magic"), MAX_BOOT_TIME)

  def test_sysctls(self):
    self.assertEqual(read("/proc/sys/net/unix/max_dgram_qlen"), "512")
    self.assertEqual(read("/proc/sys/vm/dirty_expire_centisecs"), "200")
    self.assertTrue(read("/proc/sys/kernel/core_pattern").startswith("|/usr/share/apport/apport "))

  def test_firewall(self):
    self.assertTrue(int(read("/sys/class/net/lo/flags"), 16) & 1)
    for cmd in ("iptables-save", "ip6tables-save"):
      for interface in ("wwan0", "ppp0"):
        self.assertIn(f"-A INPUT -i {interface} -j DROP", run("sudo", cmd))

  def test_rootfs_readonly(self):
    self.assertTrue(os.statvfs("/").f_flag & os.ST_RDONLY)

  def test_open_ports(self):
    for line in run("sudo", "ss", "-tulpnH").splitlines():
      local = line.split()[4]
      if local.startswith(("127.", "[::1]")):
        continue
      self.assertTrue(any(f'"{p}"' in line for p in LISTENERS), line)

  def test_no_previous_panics(self):
    self.assertEqual([f for f in os.listdir("/sys/fs/pstore") if f.startswith("dmesg-")], [])

  def test_remoteprocs(self):
    # the ADSP and the modem
    procs = glob.glob("/sys/class/remoteproc/*")
    self.assertEqual(len(procs), 2)
    for d in procs:
      self.assertEqual(read(f"{d}/state"), "running", read(f"{d}/name"))
    # a crashed one recovers and runs again, so only the log says it crashed
    self.assertNotIn("crash detected", run("sudo", "dmesg"))

  def test_wifi(self):
    self.assertTrue(wait_for(lambda: os.path.exists("/sys/class/net/wlan0"), 20))

  def test_watchdog(self):
    wd = "/sys/class/watchdog/watchdog0"
    for name, value in {"state": "active", "timeout": "30", "pretimeout": "10", "pretimeout_governor": "panic"}.items():
      self.assertEqual(read(f"{wd}/{name}"), value, name)

  def test_boot_slot(self):
    with open("/proc/cmdline") as f:
      slot = f.read().split("androidboot.slot_suffix=")[1].split()[0]
    self.assertEqual(run("abctl", "--boot_slot"), slot)
    self.assertEqual(os.stat("/").st_dev, os.stat(f"/dev/disk/by-partlabel/system{slot}").st_rdev)

  def test_set_success_doesnt_write(self):
    # the slot flags are in the boot partitions' GPT
    disk = os.path.realpath("/dev/disk/by-partlabel/boot_a").rstrip("0123456789").split("/")[-1]
    def writes():
      os.sync()
      return int(read(f"/sys/block/{disk}/stat").split()[4])

    subprocess.run(["sudo", "abctl", "--set_success"], check=True)
    before = writes()
    subprocess.run(["sudo", "abctl", "--set_success"], check=True)
    self.assertEqual(writes(), before)

  def test_input_hotplug(self):
    # a fake input device that goes away with the process
    code = "import evdev, time; ui = evdev.UInput(name='test_agnos'); print(ui.device.path, flush=True); time.sleep(30)"
    p = subprocess.Popen(["sudo", sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
      node = p.stdout.readline().strip()
      self.assertTrue(node.startswith("/dev/input/event"), node)
      self.assertTrue(wait_for(lambda: os.access(node, os.R_OK | os.W_OK)))
    finally:
      p.terminate()
      p.wait()
      p.stdout.close()

  def test_magic_handoff(self):
    pid = service_pid("magic")
    self.assertIsNotNone(pid)
    for _ in range(5):
      with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(5)
        s.connect("/tmp/drmfd.sock")
        _, fds, _, _ = socket.recv_fds(s, 1, 1)
        self.assertEqual(len(fds), 1)
        os.close(fds[0])
    # the same magic, so it hasn't lost the screen calibration
    self.assertEqual(service_pid("magic"), pid)
    self.assertEqual(read("/sys/class/backlight/panel0-backlight/bl_power"), "0")
    self.assertGreater(int(read("/sys/class/backlight/panel0-backlight/brightness")), 0)
    self.assertAlmostEqual(refresh_rate(), 60, delta=2)

  def test_screen_calibration(self):
    log = read_log()
    if "mici" in read("/sys/firmware/devicetree/base/model"):
      # never skip this: every device must have its factory calibration, /persist/comma/dwo_gamma_curves
      self.assertTrue("Successfully setup screen calibration" in log, "magic didn't set the gamma curves")
    else:
      self.skipTest("the 3X's color correction needs the downstream display driver")

  def test_python_packages_import(self):
    mods = set()
    for d in importlib.metadata.distributions():
      for f in d.files or []:
        if len(f.parts) == 1 and (f.name.endswith(".py") or ".cpython-" in f.name):
          mods.add(f.name.split(".")[0])
        elif len(f.parts) == 2 and f.name == "__init__.py":
          mods.add(f.parts[0])

    # without /data/pythonpath, like after a factory reset
    path = sys.path[:]
    sys.path[:] = [p for p in sys.path if not p.startswith("/data")]
    try:
      for m in sorted(mods):
        if m.isidentifier() and not m.startswith("_"):
          with self.subTest(module=m):
            importlib.import_module(m)
    finally:
      sys.path[:] = path

  def test_standalone_apps_start(self):
    # Native apps cannot be imported through sys.path. Render two frames without
    # accessing DRM or waiting for a person, then let the normal render loop exit.
    env = NO_DATA_ENV | {"RAYLIB_BACKEND": "headless", "PROFILE_RENDER": "2", "PROFILE_STATS": "1"}
    for app in APPS:
      with self.subTest(app=app):
        p = subprocess.run([app, "/bin/false", "/nonexistent"], cwd="/", env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)

  def test_ssh_toggle(self):
    keys = "/tmp/authorized_keys"
    with tempfile.TemporaryDirectory() as d, ParamToggle("SshEnabled", "ssh") as p:
      key = os.path.join(d, "key")
      subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
      orig = os.path.join(d, "authorized_keys")
      if os.path.exists(keys):
        shutil.copy(keys, orig)
      subprocess.run(f"sudo tee -a {keys} < {key}.pub > /dev/null", shell=True, check=True)

      def can_ssh():
        return subprocess.run(["ssh", "-i", key, "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
                               "-o", "UserKnownHostsFile=/dev/null", "-o", "ConnectTimeout=2", "comma@127.0.0.1", "true"],
                              capture_output=True).returncode == 0

      try:
        self.assertTrue(p.set(False, lambda: not can_ssh()))
        self.assertTrue(p.set(True, can_ssh))
      finally:
        if os.path.exists(orig):
          subprocess.run(["sudo", "cp", orig, keys], check=True)
        else:
          subprocess.run(["sudo", "rm", "-f", keys], check=True)

  def test_adb_toggle(self):
    # adbd only talks over USB, so check it's running with the USB gadget bound to the port.
    # disabling ADB unbinds the gadget, which drops USB networking until it's re-enabled
    ssh = os.environ.get("SSH_CONNECTION", "").split()
    usb = read("/config/usb_gadget/g1/functions/ncm.0/ifname")  # the modem can be usb0
    if len(ssh) == 4 and f" {ssh[2]}/" in run("ip", "-o", "addr", "show", usb):
      self.skipTest("this SSH session runs over USB")

    def gadget_bound():
      try:
        with open("/config/usb_gadget/g1/UDC") as f:
          return f.read().strip() != ""
      except FileNotFoundError:
        return False

    with ParamToggle("AdbEnabled", "adbd") as p:
      self.assertTrue(p.set(False, lambda: service_pid("adbd") is None and not gadget_bound()))
      self.assertTrue(p.set(True, lambda: service_pid("adbd") is not None and gadget_bound()))


if __name__ == "__main__":
  unittest.main()
