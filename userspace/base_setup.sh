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
    systemd \
    systemd-resolved \
    systemd-sysv \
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
usermod -aG root,video,gpio,adm,gpu,audio,disk,dialout,systemd-journal,netdev "$USERNAME"
echo "$USERNAME ALL=(ALL) NOPASSWD: ALL" >> /etc/sudoers

# Kernel and scheduling settings. not in /etc/sysctl.conf: systemd links that into sysctl.d, so sysctl would read it twice,
# and the kernel refuses to set sched_boost again
rm /etc/sysctl.d/10-bufferbloat.conf  # this kernel doesn't have fq_codel, and sysctl fails if one doesn't exist
echo "net.ipv4.conf.all.rp_filter = 2" >> /etc/sysctl.d/99-comma.conf
echo "vm.dirty_expire_centisecs = 200" >> /etc/sysctl.d/99-comma.conf
echo "kernel.sched_boost = 1" >> /etc/sysctl.d/99-comma.conf
# native crashes go to apport, for openpilot's tombstoned. its own way to set this takes a slow Python start
echo "kernel.core_pattern = |/usr/share/apport/apport -p%p -s%s -c%c -d%d -P%P -u%u -g%g -F%F -- %E" >> /etc/sysctl.d/99-comma.conf
echo "kernel.core_pipe_limit = 10" >> /etc/sysctl.d/99-comma.conf
echo "fs.suid_dumpable = 2" >> /etc/sysctl.d/99-comma.conf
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
