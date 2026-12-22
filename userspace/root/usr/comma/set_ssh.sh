#!/bin/bash
# set_ssh.sh <0|1>

if [ "$1" == "1" ]; then
  echo "Enabling SSH"
  systemctl start ssh
else
  echo "Disabling SSH"
  systemctl stop ssh.socket ssh
fi
