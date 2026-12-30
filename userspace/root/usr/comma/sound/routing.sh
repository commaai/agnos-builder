#!/bin/bash
# routes the sound card and lets clients in. boot.sh runs it, and uevent_helper.sh
# when the card is back after the ADSP crashed: it's a new card then, with everything off and root only
set -e

amixer -D hw:0 -q cset "name='SEC_MI2S_RX Audio Mixer MultiMedia1'" 1
if grep -q mici /sys/firmware/devicetree/base/model; then
  amixer -D hw:0 -q cset "name='MultiMedia2 Mixer SEC_MI2S_TX'" 1
else
  amixer -D hw:0 -q cset "name='MultiMedia2 Mixer TERT_MI2S_TX'" 1
fi

find /dev/snd -maxdepth 1 -type c -exec chgrp audio {} + -exec chmod 660 {} +
