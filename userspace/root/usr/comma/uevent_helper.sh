#!/bin/sh
# uevent-helper.service points the kernel at this when CONFIG_UEVENT_HELPER is enabled
# (skipped automatically on mainline Linux 7.0 where systemd-udevd handles device events).
# Keep cheap: runs for every uevent when active.
[ "$ACTION" = add ] || exit 0
case "$SUBSYSTEM" in
  input)
    case "$DEVNAME" in
      input/*)
        chgrp input "/dev/$DEVNAME"
        chmod 666 "/dev/$DEVNAME"
        ;;
    esac
    ;;
  drm|dma_heap)
    [ -e "/dev/$DEVNAME" ] && chgrp gpu "/dev/$DEVNAME" && chmod 660 "/dev/$DEVNAME"
    ;;
  usb)
    [ "$DEVTYPE" = usb_device ] && chmod 664 "/dev/$DEVNAME"
    ;;
  tty)
    # the modem's ports come back when it resets, modem.py only fixes them up when it starts over
    case "$DEVNAME" in
      ttyUSB*)
        chgrp dialout "/dev/$DEVNAME"
        chmod 660 "/dev/$DEVNAME"
        ;;
    esac
    ;;
  gpio)
    d=/sys$DEVPATH
    chgrp -f gpio "$d" "$d/active_low" "$d/direction" "$d/edge" "$d/value"
    chmod -f 770 "$d" "$d/active_low" "$d/direction" "$d/edge" "$d/value"
    ;;
esac
