#!/bin/bash

SSH_PARAM="/data/params/d/SshEnabled"
if [ -f "$SSH_PARAM" ] && [ "$(< $SSH_PARAM)" == "1" ]; then
  echo "Enabling SSH"
  sv up ssh
else
  echo "Disabling SSH"
  sv down ssh
fi
