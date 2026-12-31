#!/bin/bash -e
# after the root filesystem overlays: what's different from Ubuntu in the shared files, trimming, and the read-only rootfs

# runit's paths. Debian patches them to these
ln -s /run/runit.stopit /etc/runit/stopit
ln -s /run/runit.reboot /etc/runit/reboot
# sv and sshd have these compiled in, and what's installed stays in the rootfs
sed -i 's|^  mkdir -m 1777 /var/tmp$|&\n  mkdir -p /var/chroot/ssh /var/db\n  ln -s /run/service /var/service\n  ln -s /usr/default/var/db/xbps /var/db/xbps|' /usr/comma/boot.sh
grep -q /var/chroot/ssh /usr/comma/boot.sh
# Void has no nss-myhostname, so our hostname goes in /etc/hosts, a link to this
sed -i 's|^  echo "comma-$serial" > /proc/sys/kernel/hostname$|&\n  echo "127.0.0.1 localhost.localdomain localhost comma comma-$serial" > /run/hosts|' /usr/comma/boot.sh
grep -q /run/hosts /usr/comma/boot.sh

sed -i 's|/usr/lib/openssh/sftp-server|/usr/libexec/sftp-server|' /etc/ssh/sshd_config
# the venv's Python is uv's, not the system's
sed -i 's/^export UV_PYTHON_PREFERENCE=only-system/export UV_PYTHON_PREFERENCE=only-managed/' /etc/profile
# nothing uses D-Bus. avahi.sh announces ssh with a file
sed -i 's/^enable-dbus=warn/enable-dbus=no/' /etc/avahi/avahi-daemon.conf
grep -qx enable-dbus=no /etc/avahi/avahi-daemon.conf
rm /etc/avahi/services/sftp-ssh.service
# the modem's peer isn't on the local network
sed -i '/^proxyarp/d' /etc/ppp/options

# Promote SSH sessions, leaving the listening daemon in the background.
echo "session optional pam_exec.so /usr/comma/run_in_app_group.sh" >> /etc/pam.d/sshd
# pam_motd only does this in Debian
echo "session optional pam_exec.so stdout type=open_session /usr/bin/run-parts /etc/update-motd.d" >> /etc/pam.d/sshd
echo 'DISTRIB_DESCRIPTION="Void Linux"' > /etc/lsb-release

# Prefer ipv4 over ipv6
echo "precedence ::ffff:0:0/96 100" >> /etc/gai.conf

/tmp/agnos/trim.sh
ldconfig

# Read-only rootfs, see readonly_setup.sh
rm -f /etc/ssh/ssh_host*
rm -rf /var/cache/* /var/log/* /tmp /home/comma/.cache /root/.cache
mkdir /usr/default
mv /var /home /usr/default
mkdir -p /var /home /tmp /cache /firmware /rwtmp
