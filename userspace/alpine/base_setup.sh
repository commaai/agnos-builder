#!/bin/sh -e
# base_setup.sh, openpilot_dependencies.sh and install_extras.sh for Alpine

USERNAME=comma
PASSWD=comma

# Identify this image to openpilot.
touch /TICI /AGNOS

# /bin, /sbin and /lib become links into /usr, like on Ubuntu
apk add --no-cache merge-usr
merge-usr

# The first group replaces busybox's versions: the scripts in userspace/root use the full ones' options.
apk upgrade --no-cache
apk add --no-cache --allow-untrusted /tmp/agnos/musl.apk
apk add --no-cache \
    agetty bash coreutils findmnt findutils grep iproute2 iputils-ping kmod lsof procps-ng psmisc sed shadow \
    tar usbutils util-linux util-linux-login util-linux-misc \
    \
    alsa-utils \
    bc \
    binutils \
    ca-certificates \
    clang20 \
    curl \
    diffutils \
    dnsmasq \
    e2fsprogs \
    e2fsprogs-extra \
    gdb \
    git \
    iptables \
    iptables-legacy \
    jq \
    less \
    libdrm-dev \
    linux-headers \
    llvm20 \
    make \
    musl-locales \
    ncurses \
    ncurses-terminfo \
    openssh-client-default \
    openssh-keygen \
    openssh-server-pam \
    openssh-sftp-server \
    openssl \
    patch \
    pkgconf \
    portaudio \
    ppp-chat \
    ppp-daemon \
    python3 \
    rsync \
    rsyslog \
    runit \
    strace \
    sudo \
    tmux \
    tzdata \
    uv \
    vim \
    wget \
    wpa_supplicant \
    xz \
    \
    android-tools-adb \
    avahi \
    bash-completion \
    btop \
    hyperfine \
    iperf \
    iperf3 \
    ncdu \
    ripgrep \
    socat \
    stress-ng \
    tree \
    wavemon

# openpilot needs Python 3.12, which Alpine 3.23 was the last one to have. Its packages work here too, next to our python3
PYTHON_VERSION=3.12.16-r0
apk add --no-cache gdbm
apk add --no-cache --no-scripts --root /tmp/python --initdb --keys-dir /etc/apk/keys \
    --repository https://dl-cdn.alpinelinux.org/alpine/v3.23/main python3=$PYTHON_VERSION python3-dev=$PYTHON_VERSION
cd /tmp/python/usr
cp -a --parents bin/python3.12 bin/python3.12-config include/python3.12 lib/python3.12 lib/libpython3.12.so* \
    lib/pkgconfig/python-3.12.pc lib/pkgconfig/python-3.12-embed.pc /usr
cd /
rm -r /tmp/python

# Create the privileged user and hardware access groups.
groupadd -g 1000 "$USERNAME"  # like on Ubuntu, for what's in /data
for group in sudo gpio gpu; do groupadd $group; done
useradd -u 1000 -g "$USERNAME" -G sudo,root,video,gpio,adm,gpu,audio,disk,dialout,netdev,input -m -s /bin/bash "$USERNAME"
echo "$USERNAME:$PASSWD" | chpasswd
echo "$USERNAME ALL=(ALL) NOPASSWD: ALL" >> /etc/sudoers

# Kernel and scheduling settings, see base_setup.sh
sed -i '/^kernel.panic /d' /usr/lib/sysctl.d/00-alpine.conf  # keep the kernel's
mkdir -p /etc/sysctl.d
cat > /etc/sysctl.d/99-comma.conf <<EOF
net.ipv4.conf.all.rp_filter = 2
net.ipv4.conf.all.arp_announce = 2
vm.dirty_expire_centisecs = 200
kernel.sched_boost = 1
kernel.pid_max = 4194304
net.unix.max_dgram_qlen = 512
kernel.core_pattern = |/usr/share/apport/apport -p%p -s%s -c%c -d%d -P%P -u%u -g%g -F%F -- %E
kernel.core_pipe_limit = 10
fs.suid_dumpable = 2
EOF
mkdir -p /etc/security
echo "$USERNAME - rtprio 100" >> /etc/security/limits.conf
echo "$USERNAME - nice -10" >> /etc/security/limits.conf

# ssh with PAM, for run_in_app_group.sh
ln -s sshd.pam /usr/sbin/sshd
ln -s ssh /usr/lib/openssh
cp /usr/lib/pam.d/sshd /etc/pam.d/sshd
echo "session required pam_limits.so" >> /etc/pam.d/sshd

# runit talks to reboot through these, and /etc is read-only
mkdir -p /etc/runit /usr/lib/runit
ln -s /run/runit.stopit /etc/runit/stopit
ln -s /run/runit.reboot /etc/runit/reboot
ln -s /usr/sbin/runit-init /usr/lib/runit/runit-init

# the 4.9 kernel has no nftables
for tool in iptables ip6tables; do
  for suffix in "" -save -restore; do ln -sf xtables-legacy-multi /usr/sbin/$tool$suffix; done
done

# nothing uses D-Bus. avahi.sh announces ssh with a file
sed -i "s/^#enable-dbus=yes/enable-dbus=no/" /etc/avahi/avahi-daemon.conf
grep -qx enable-dbus=no /etc/avahi/avahi-daemon.conf
rm /etc/avahi/services/*

# for the motd
. /etc/os-release
echo "DISTRIB_DESCRIPTION=\"$PRETTY_NAME\"" > /etc/lsb-release

install -d -o "$USERNAME" -g "$USERNAME" /data /persist
install -d /config
ln -sf bash /bin/sh

# Default C/C++ compilers, and LLVM's tools without their version.
for tool in /usr/lib/llvm20/bin/*; do ln -sf "$tool" "/usr/local/bin/$(basename "$tool")"; done
ln -sf clang /usr/local/bin/cc
ln -sf clang++ /usr/local/bin/c++
# musl's threads have 128 KB of stack, give what's built on the device the 8 MB it has with glibc
echo '-Wl,-z,stack-size=8388608' >> /etc/clang20/aarch64-alpine-linux-musl.cfg
ln -s libgcc_s.so.1 /usr/lib/libgcc_s.so  # for linking, it's in the gcc package
