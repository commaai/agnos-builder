#!/usr/bin/perl
# Feeds the PMIC's watchdog, which resets the device when this doesn't get to run for 30 s. 10 s before that the
# kernel panics, so there's a log in /sys/fs/pstore. Nothing can turn it off again: it also resets a shutdown that hangs
use strict;
use warnings;

open my $wd, "+<", "/dev/watchdog" or die "/dev/watchdog: $!";
my ($timeout, $pretimeout) = (pack("i", 30), pack("i", 10));
ioctl $wd, 0xC0045706, $timeout or warn "timeout: $!";        # WDIOC_SETTIMEOUT
ioctl $wd, 0xC0045708, $pretimeout or warn "pretimeout: $!";  # WDIOC_SETPRETIMEOUT
syscall(230, 3) == 0 or warn "mlockall: $!";  # so it doesn't wait for storage

while (1) {
  syswrite $wd, "\0";
  # never picked by the OOM killer. in the loop because this starts before /proc is mounted
  if (open my $oom, ">", "/proc/self/oom_score_adj") { print $oom -1000 }
  sleep 5;
}
