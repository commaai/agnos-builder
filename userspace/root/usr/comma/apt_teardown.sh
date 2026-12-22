#!/bin/bash

# Skip unless this is a booted device.
if [ ! -e /run/runit.stopit ]; then
  exit 0
fi

sudo mount -o ro,remount / || true
