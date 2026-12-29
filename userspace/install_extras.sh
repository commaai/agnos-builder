#!/bin/bash -e

# for all the non-essential nice to haves

apt-get update && apt-get install -y --no-install-recommends \
  bash-completion \
  btop \
  hyperfine \
  iperf \
  iperf3 \
  ripgrep \
  ncdu \
  ncurses-bin \
  socat \
  stress-ng \
  tree \
  wavemon \
  avahi-daemon \
  adb

# nothing uses D-Bus. avahi.sh announces ssh with a file
sed -i "s/^#enable-dbus=yes/enable-dbus=no/" /etc/avahi/avahi-daemon.conf
grep -qx enable-dbus=no /etc/avahi/avahi-daemon.conf

/tmp/agnos/install_terminfo.sh

# color prompt
sed -i 's/#force_color_prompt=yes/force_color_prompt=yes/g' /home/comma/.bashrc
