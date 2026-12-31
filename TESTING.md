# testing

## Release PR template

openpilot PR titled `AGNOS <VERSION>`:

```
Diff from [release's AGNOS](https://github.com/commaai/agnos-builder/compare/<release AGNOS>...<commit>)
- <what changed, most noticeable first>

Diff from [master's AGNOS](https://github.com/commaai/agnos-builder/compare/<master AGNOS>...<commit>)
- <what changed, most noticeable first>

Build: agnos-builder <commit link>

## Release Checklist

## Diff-specific checks
```

## Release Checklist

- [ ] Boot time hasn't regressed: <before> -> <after>
- [ ] Image size hasn't regressed: <before> -> <after>
- [ ] [`/usr/comma/test_agnos.py`](userspace/root/usr/comma/test_agnos.py) passes after every boot
  - [ ] 10/10 cold boots
  - [ ] 10/10 warm boots
  - [ ] 10/10 warm boots after a reboot in the first 10 s of the last one
- [ ] [`test_onroad`](https://github.com/commaai/openpilot/blob/master/openpilot/selfdrive/test/test_onroad.py) passes 20/20
- [ ] Wi-Fi: lists networks and connects
- [ ] Modem sees the SIM and a cell tower, no data plan needed: `/dev/shm/modem` has an `iccid` and a `signal_strength`
- [ ] Sounds work: the mic picks up a sound played on the speaker: `pkill -f manager ; /app/scripts/disable-powersave.py && (arecord -q -d 3 -f S16_LE -r 48000 /tmp/rec.wav & aplay -q /app/openpilot/selfdrive/assets/sounds/engage.wav; wait)`
- [ ] Clean openpilot build: `scons -c && ./openpilot/system/manager/build.py`
- [ ] Factory reset
  - [ ] from openpilot menu
  - [ ] tapping on boot: `echo 5 > /tmp/taps && sudo mount --bind /tmp/taps /sys/bus/platform/devices/894000.i2c/i2c-*/*/touch_count && sudo rm /run/comma-booted && sudo sv restart comma`
  - [ ] corrupt userdata: `dd if=/dev/zero of=/dev/disk/by-partlabel/userdata count=10 bs=1M`
- [ ] Clean setup: factory reset -> install openpilot -> openpilot works (candidate is this PR)
  - [ ] release AGNOS, candidate openpilot
  - [ ] launch AGNOS, candidate openpilot: a device left in its box since launch
    - [ ] comma 3X: [AGNOS 8.2](https://github.com/commaai/openpilot/blob/v0.9.4/system/hardware/tici/agnos.json)
    - [ ] comma four: [AGNOS 15.1](https://github.com/commaai/openpilot/blob/v0.10.2/system/hardware/tici/all-partitions.json)
  - [ ] candidate AGNOS, release openpilot
  - [ ] candidate AGNOS, candidate openpilot

### ABL

- [ ] unchanged, or all of:
  - [ ] A/B slot fallback works
  - [ ] Boot time hasn't regressed (1s)

### XBL

- [ ] unchanged, or all of:
  - [ ] Display init works in cold and hot temperatures
  - [ ] Display works at 60FPS
  - [ ] Boot time hasn't regressed (2.4s)

### Setup

- Not a real URL (e.g. `comma`, `abc123`, `...`)
  - [ ] "Check the URL and the internet connection"
  - [ ] try again. tizi: Start over, mici: swipe down
  - [ ] Reboot device
- Website but not an installer URL (e.g. `github.com`, `comma.ai`, `installer.comma.ai`)
  - [ ] "No custom software found at this URL"
- An old installer, one that writes `/data/continue.sh`
  - [ ] "This software doesn't support this version of AGNOS yet"
- An installer that fails (e.g. one for a branch that doesn't exist)
  - [ ] back to setup, which shows why
- Valid installer URL (e.g. `openpilot.comma.ai`)
  - [ ] shows the progress, reboots, and boots into openpilot in the other slot
- After a factory reset
  - [ ] setup runs again

## Diff-specific checks

Review two diffs adversarially: from the AGNOS on openpilot master, and from the AGNOS on openpilot release. Predict where the bugs are and add a check for each one.
