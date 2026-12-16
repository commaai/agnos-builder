#!/bin/bash
set -e
chgrp -f audio /dev/snd/* 2>/dev/null || true
chmod -f 660 /dev/snd/* 2>/dev/null || true

for _ in 1 2 3 4 5 6 7 8 9 10; do
  if amixer -D hw:0 -q cset "name='SEC_MI2S_RX Audio Mixer MultiMedia1'" 1 2>/dev/null && \
     amixer -D hw:0 -q cset "name='MultiMedia2 Mixer SEC_MI2S_TX'" 1 2>/dev/null; then
    exit 0
  fi
  sleep 0.5
done
exit 0
