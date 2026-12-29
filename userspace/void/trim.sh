#!/bin/bash -e
# most of what's trimmed doesn't get installed in the first place, see root/etc/xbps.d/agnos.conf

/tmp/agnos/trim_venv.sh

# uv's Python: everything is linked into its executable. Tk
python=$(dirname "$(readlink -f /usr/local/venv/bin/python)")/../lib
rm -r "$python"/{libpython3*,libtcl*,tcl*,tk*,itcl*,thread*} "$python"/python3.12/{ensurepip,idlelib,tkinter,turtledemo}

# the sources of the locales. en_US is already made
rm -r /usr/share/i18n

# links to what wasn't installed
find /usr/bin -xtype l -delete

# the same files twice
hardlink -t /usr/bin /usr/libexec/git-core
