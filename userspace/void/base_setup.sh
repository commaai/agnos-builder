#!/bin/bash -e
# base_setup.sh, for Void. The packages are already there, see Dockerfile.void

USERNAME=comma
PASSWD=comma

# Identify this image to openpilot.
touch /TICI /AGNOS

# Create the privileged user and hardware access groups.
useradd -m -s /bin/bash "$USERNAME"
echo "$USERNAME:$PASSWD" | chpasswd
groupadd gpio
groupadd gpu
groupadd netdev
usermod -aG root,video,gpio,adm,gpu,audio,disk,dialout,netdev "$USERNAME"
echo "$USERNAME ALL=(ALL) NOPASSWD: ALL" >> /etc/sudoers

# Kernel and scheduling settings.
mkdir -p /etc/sysctl.d
cat > /etc/sysctl.d/99-comma.conf <<EOF
net.ipv4.conf.all.rp_filter = 2
net.ipv4.conf.all.arp_announce = 2
vm.dirty_expire_centisecs = 200
kernel.sched_boost = 1
kernel.pid_max = 4194304
net.unix.max_dgram_qlen = 512
vm.max_map_count = 1048576
kernel.core_pattern = |/usr/share/apport/apport -p%p -s%s -c%c -d%d -P%P -u%u -g%g -F%F -- %E
kernel.core_pipe_limit = 10
fs.suid_dumpable = 2
EOF
echo "$USERNAME - rtprio 100" >> /etc/security/limits.conf
echo "$USERNAME - nice -10" >> /etc/security/limits.conf

sed -i 's/^#en_US.UTF-8/en_US.UTF-8/' /etc/default/libc-locales
xbps-reconfigure -f glibc-locales
echo "LANG=en_US.UTF-8" | tee -a /etc/environment > /etc/locale.conf

install -d -o "$USERNAME" -g "$USERNAME" /data /persist
install -d /config

# Default C/C++ compilers.
ln -s /usr/bin/clang /usr/local/bin/cc
ln -s /usr/bin/clang++ /usr/local/bin/c++
