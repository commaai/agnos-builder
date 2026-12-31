#!/bin/bash -e
# most of what's trimmed doesn't get installed in the first place, see root/etc/xbps.d/agnos.conf

/tmp/agnos/trim_venv.sh

# uv's Python: everything is linked into its executable. Tk
python=$(dirname "$(readlink -f /usr/local/venv/bin/python)")/../lib
rm -r "$python"/{libpython3*,libtcl*,tcl*,tk*,itcl*,thread*} "$python"/python3.12/{ensurepip,idlelib,tkinter,turtledemo}

# needs LLVM 20, and only a tinygrad renderer that openpilot doesn't use opens it
rm /usr/local/venv/lib/python3.12/site-packages/tinymesa/libtinymesa_cpu.so

# the sources of the locales. en_US is already made
rm -r /usr/share/i18n

# links to what wasn't installed
find /usr/bin -xtype l -delete

# neither Python comes with all of its bytecode, and a read-only rootfs can't cache it
/usr/local/venv/bin/python -m compileall -q "$python"/python3.12
/usr/bin/python3 -m compileall -q /usr/lib/python3.14

# the same files twice
hardlink -t /usr/bin /usr/libexec/git-core
