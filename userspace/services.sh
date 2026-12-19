#!/bin/bash -e

disable_if_present() {
  local unit
  for unit in "$@"; do
    systemctl disable "$unit" 2>/dev/null || true
  done
}

# Enable our services
systemctl enable boot.service
systemctl enable uevent-helper.service
systemctl enable comma.service
systemctl enable agnos-debug.service
systemctl enable ultimate_provisioning.service
systemctl enable lte.service
systemctl enable modem.service
systemctl enable magic.service
systemctl enable wifi.service
systemctl enable power_monitor.service
systemctl enable power_drop_monitor.service
systemctl enable brightnessd.service
systemctl enable ssh-param-watcher.path
systemctl enable ssh-param-watcher.service
systemctl enable adb-param-watcher.path
systemctl enable adb-param-watcher.service
systemctl enable avahi-daemon
systemctl enable avahi-ssh-publish.service

# Disable SSH by default, ssh-param-watcher starts it
disable_if_present ssh ssh.service ssh.socket

# Disable and mask apt-installed Qualcomm daemon units so wifi.service (wifi.sh)
# launches them deterministically AFTER boot.service mounts /firmware and creates
# /dev/disk/by-partlabel/* EFS partition links.
disable_if_present qrtr-ns.service pd-mapper.service rmtfs.service tqftpserv.service
systemctl mask qrtr-ns.service pd-mapper.service rmtfs.service tqftpserv.service

# Prevent udev from auto-loading qcom_q6v5_mss and ath10k_snoc before wifi.sh has
# started tqftpserv, pd-mapper, and rmtfs (explicit modprobe in wifi.sh still loads them).
mkdir -p /etc/modprobe.d
cat <<'EOF' > /etc/modprobe.d/comma-wifi.conf
blacklist qcom_q6v5_mss
blacklist ath10k_snoc
EOF

mkdir -p /etc/udev/rules.d

# Expose u-blox GNSS UART (88c000.serial -> ttyHS1 on mainline) at legacy /dev/ttyHS0 path
cat <<'EOF' > /etc/udev/rules.d/99-comma-uart.rules
SUBSYSTEM=="tty", KERNEL=="ttyHS1", GROUP="gpio", MODE="0660", SYMLINK+="ttyHS0"
EOF

# Route SEC_MI2S playback (MultiMedia1) and capture (MultiMedia2) as soon as ADSP audio registers
cat <<'EOF' > /etc/udev/rules.d/99-comma-audio.rules
ACTION=="add", SUBSYSTEM=="sound", KERNEL=="controlC0", RUN+="/usr/comma/sound/init_audio.sh"
EOF

# Disable unused distro services/timers (tolerate unit renames across Ubuntu releases)
disable_if_present \
  apt-daily-upgrade.service \
  apt-daily.service \
  apt-daily-upgrade.timer \
  apt-daily.timer \
  serial-getty@ttyS0.service \
  remote-fs.target \
  remote-fs-pre.target \
  e2scrub_all.timer \
  fstrim.timer \
  motd-news.service \
  motd-news.timer \
  systemd-pstore.service \
  dpkg-db-backup.timer

systemctl mask systemd-backlight@.service
systemctl mask alsa-restore.service

# boot.sh mounts a fresh /tmp, and this would delete what's already using it
mkdir -p /etc/tmpfiles.d
ln -sfn /dev/null /etc/tmpfiles.d/tmp.conf

# unused, and mounting them all at once can trip systemd's mount rate limit, holding up everything else for up to 1s
systemctl mask sys-fs-fuse-connections.mount sys-kernel-tracing.mount sys-kernel-config.mount
# NetworkManager waits on this at startup and nothing uses it
systemctl mask systemd-hostnamed.service

# Promote SSH sessions, leaving the listening daemon in the background.
if ! grep -q '/usr/comma/run_in_app_group.sh' /etc/pam.d/sshd; then
  echo "session optional pam_exec.so /usr/comma/run_in_app_group.sh" >> /etc/pam.d/sshd
fi

# Generators run before systemd loads any unit. These never output anything here: no crypttab,
# init.d scripts or rc.local, and /etc/netplan is on /data, which isn't mounted yet. fstab and getty
# stay, and so do the debug and run generators, which act on systemd.mask=, systemd.debug_shell and
# systemd.run= on the kernel command line.
mkdir -p /etc/systemd/system-generators
for g in netplan sshd-socket-generator systemd-cryptsetup-generator \
    systemd-gpt-auto-generator systemd-hibernate-resume-generator systemd-integritysetup-generator \
    systemd-rc-local-generator systemd-system-update-generator \
    systemd-sysv-generator systemd-veritysetup-generator; do
  ln -sfn /dev/null /etc/systemd/system-generators/$g
done
