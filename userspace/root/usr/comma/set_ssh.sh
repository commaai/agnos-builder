#!/bin/bash
# set_ssh.sh <0|1>

if [ "$1" == "1" ]; then
  echo "Enabling SSH"
  sv up ssh
else
  echo "Disabling SSH"
  # sv doesn't know about an sshd whose runsv died, but it's still in the cgroup. sessions aren't
  sv force-stop ssh && cd /etc/sv/ssh && /usr/comma/sv_finish.sh
fi
