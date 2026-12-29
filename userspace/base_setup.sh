#!/bin/bash -e

USERNAME=comma
PASSWD=comma
export DEBIAN_FRONTEND=noninteractive

# Identify this image to openpilot.
touch /TICI /AGNOS

# Install package management prerequisites.
apt-get update
apt-get install --no-install-recommends -yq ca-certificates curl sudo wget

# Base packages, development tools, and networking.
apt-get upgrade -yq

# GNU's coreutils instead of the Rust ones
apt-get install --allow-remove-essential -yq coreutils-from-gnu coreutils-from-uutils- rust-coreutils-

# AGNOS uses runit, and has no udev or polkit. This stands in for them where other packages depend on them,
# so that they never get installed, neither here nor by apt on a device.
mkdir -p /tmp/no-systemd/DEBIAN
cat > /tmp/no-systemd/DEBIAN/control <<EOF
Package: agnos-no-systemd
Version: 1
Architecture: all
Protected: yes
Maintainer: comma
Depends: runit, sysuser-helper, systemd-standalone-sysusers
Description: stands in for systemd, udev and polkit
Provides: systemd (= 259.9), systemd-sysv, libpam-systemd, default-logind, logind, udev (= 259.9), polkitd
Conflicts: systemd, systemd-sysv, systemd-timesyncd, libpam-systemd, udev, polkitd
EOF
dpkg-deb --build /tmp/no-systemd
apt-get install -yq /tmp/no-systemd.deb
rm -r /tmp/no-systemd /tmp/no-systemd.deb

apt-get install --no-install-recommends -yq \
    adduser \
    alsa-utils \
    apport \
    apport-retrace \
    bc \
    dnsmasq-base \
    gdb \
    git \
    iproute2 \
    iptables \
    iputils-ping \
    jq \
    kmod \
    less \
    libc6-dev \
    libnss-myhostname \
    llvm-20 \
    locales \
    lsof \
    make \
    netplan-generator \
    openssh-client \
    openssh-server \
    openssl \
    ppp \
    psmisc \
    rsync \
    rsyslog \
    strace \
    tmux \
    usbutils \
    vim \
    wpasupplicant

# Create the privileged user and hardware access groups.
useradd -G sudo -m -s /bin/bash "$USERNAME"
echo "$USERNAME:$PASSWD" | chpasswd
groupadd gpio
groupadd gpu
groupadd input
usermod -aG root,video,gpio,adm,gpu,audio,disk,dialout,netdev "$USERNAME"
echo "$USERNAME ALL=(ALL) NOPASSWD: ALL" >> /etc/sudoers
# PAM checks whether the account expired in a helper, and without close_range in this kernel that's 65000 closes, 10 ms
echo "Defaults !pam_acct_mgmt" >> /etc/sudoers

# Kernel and scheduling settings.
ln -s /dev/null /etc/sysctl.d/55-bufferbloat.conf  # this kernel doesn't have fq_codel, and sysctl fails if one doesn't exist
echo "net.ipv4.conf.all.rp_filter = 2" >> /etc/sysctl.d/99-comma.conf
# after a switch from Wi-Fi to Ethernet, ask for the router with the new address. it can ignore the old one, and nothing gets out for 1-3 s
echo "net.ipv4.conf.all.arp_announce = 2" >> /etc/sysctl.d/99-comma.conf
echo "vm.dirty_expire_centisecs = 200" >> /etc/sysctl.d/99-comma.conf
echo "kernel.sched_boost = 1" >> /etc/sysctl.d/99-comma.conf
echo "kernel.pid_max = 4194304" >> /etc/sysctl.d/99-comma.conf
echo "net.unix.max_dgram_qlen = 512" >> /etc/sysctl.d/99-comma.conf
# native crashes go to apport, for openpilot's tombstoned. its own way to set this takes a slow Python start
echo "kernel.core_pattern = |/usr/share/apport/apport -p%p -s%s -c%c -d%d -P%P -u%u -g%g -F%F -- %E" >> /etc/sysctl.d/99-comma.conf
echo "kernel.core_pipe_limit = 10" >> /etc/sysctl.d/99-comma.conf
echo "fs.suid_dumpable = 2" >> /etc/sysctl.d/99-comma.conf
echo "fs.protected_hardlinks = 1" >> /etc/sysctl.d/99-comma.conf
echo "fs.protected_symlinks = 1" >> /etc/sysctl.d/99-comma.conf
echo "$USERNAME - rtprio 100" >> /etc/security/limits.conf
echo "$USERNAME - nice -10" >> /etc/security/limits.conf

locale-gen en_US.UTF-8
update-locale LANG=en_US.UTF-8

install -d -o "$USERNAME" -g "$USERNAME" /data /persist
install -d /config
ln -sf /bin/bash /bin/sh

# Ubuntu Base doesn't provide the merged /lib64 directory.
mkdir /usr/lib64
ln -s usr/lib64 /lib64

/tmp/agnos/openpilot_dependencies.sh

# Versioned LLVM packages don't provide the unversioned commands.
for tool in /usr/lib/llvm-20/bin/*; do
  ln -sf "$tool" "/usr/local/bin/$(basename "$tool")"
done

# Default C/C++ compilers.
update-alternatives --install /usr/bin/cc cc /usr/bin/clang-20 100
update-alternatives --install /usr/bin/c++ c++ /usr/bin/clang++-20 100

rm -rf /var/lib/apt/lists/*
