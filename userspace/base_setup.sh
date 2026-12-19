#!/bin/bash -e

USERNAME=comma
PASSWD=comma
export DEBIAN_FRONTEND=noninteractive

# Identify this image to openpilot.
touch /TICI /AGNOS

# Install package management prerequisites.
apt-get update
apt-get install --no-install-recommends -yq ca-certificates curl sudo wget

# Base packages, development tools, Mesa Freedreno, mainline Qualcomm daemons, and networking.
apt-get upgrade -yq
apt-get install --no-install-recommends -yq \
    adduser \
    alsa-utils \
    apport \
    apport-retrace \
    bc \
    dnsmasq-base \
    ethtool \
    gdb \
    git \
    gpiod \
    i2c-tools \
    iproute2 \
    iptables-persistent \
    iputils-ping \
    iw \
    jq \
    kmod \
    less \
    libc6-dev \
    libdrm-dev \
    libdrm2 \
    libegl-dev \
    libegl-mesa0 \
    libegl1 \
    libgbm-dev \
    libgbm1 \
    libgl1-mesa-dri \
    libgles-dev \
    libgles1 \
    libgles2 \
    libgpiod-dev \
    libnss-myhostname \
    llvm-20 \
    locales \
    lsof \
    make \
    mesa-libgallium \
    network-manager \
    openssh-client \
    openssh-server \
    openssl \
    ppp \
    protection-domain-mapper \
    psmisc \
    qrtr-tools \
    rfkill \
    rmtfs \
    rsync \
    strace \
    systemd \
    systemd-resolved \
    systemd-timesyncd \
    tmux \
    tqftpserv \
    udev \
    usbutils \
    v4l-utils \
    vim \
    wpasupplicant \
    xz-utils

# Create the privileged user and hardware access groups.
useradd -G sudo -m -s /bin/bash "$USERNAME"
echo "$USERNAME:$PASSWD" | chpasswd
for grp in gpio gpu render input i2c netdev; do
  groupadd -f "$grp"
done
usermod -aG root,video,gpio,adm,gpu,audio,disk,dialout,systemd-journal,netdev,render,input,i2c "$USERNAME"
echo "$USERNAME ALL=(ALL) NOPASSWD: ALL" >> /etc/sudoers

# Udev permissions for mainline Linux devices so systemd-udev-trigger preserves access.
mkdir -p /etc/udev/rules.d
cat <<'EOF' > /etc/udev/rules.d/99-comma.rules
SUBSYSTEM=="drm", KERNEL=="card*|renderD*", GROUP="gpu", MODE="0660"
SUBSYSTEM=="dma_heap", GROUP="gpu", MODE="0660"
SUBSYSTEM=="input", KERNEL=="event*", MODE="0666"
SUBSYSTEM=="spidev", MODE="0666"
SUBSYSTEM=="i2c-dev", GROUP="gpio", MODE="0660"
SUBSYSTEM=="gpio", KERNEL=="gpiochip*", GROUP="gpio", MODE="0660"
SUBSYSTEM=="tty", KERNEL=="ttyHS*", GROUP="gpio", MODE="0660"
SUBSYSTEM=="tty", KERNEL=="ttyMSM*|ttyUSB*", GROUP="dialout", MODE="0660"
SUBSYSTEM=="video4linux", GROUP="video", MODE="0660"
SUBSYSTEM=="media", GROUP="video", MODE="0660"
SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", MODE="0664"
SUBSYSTEM=="backlight", KERNEL=="panel0-backlight", ACTION=="add|change", RUN+="/bin/chmod 0666 /sys$devpath/brightness /sys$devpath/bl_power"
EOF

# Kernel and scheduling settings (mainline-safe; drop downstream 4.9 kernel.sched_boost).
mkdir -p /etc/sysctl.d
cat <<'EOF' > /etc/sysctl.d/99-agnos.conf
net.ipv4.conf.all.rp_filter = 2
vm.dirty_expire_centisecs = 200
EOF
echo "$USERNAME - rtprio 100" >> /etc/security/limits.conf
echo "$USERNAME - nice -10" >> /etc/security/limits.conf

locale-gen en_US.UTF-8
update-locale LANG=en_US.UTF-8

install -d -o "$USERNAME" -g "$USERNAME" /data /persist
install -d /config
ln -sf /bin/bash /bin/sh

# Ensure merged /lib64 directory exists for dynamic loader symlinks.
mkdir -p /usr/lib64
[ -e /lib64 ] || ln -s usr/lib64 /lib64

# Install openpilot native build dependencies (clang-20, dbus/drm/gbm/portaudio).
/tmp/agnos/openpilot_dependencies.sh

# Versioned LLVM packages don't provide the unversioned commands.
for tool in /usr/lib/llvm-20/bin/*; do
  ln -sf "$tool" "/usr/local/bin/$(basename "$tool")"
done

# Default C/C++ compilers.
update-alternatives --install /usr/bin/cc cc /usr/bin/clang-20 100
update-alternatives --install /usr/bin/c++ c++ /usr/bin/clang++-20 100

rm -rf /var/lib/apt/lists/*
