#!/bin/bash
# set_ssh.sh <0|1>

if [ "$1" == "1" ]; then
  echo "Enabling SSH"
  sv up ssh
else
  echo "Disabling SSH"
  sv down ssh
fi
