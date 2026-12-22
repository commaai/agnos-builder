#!/bin/bash -e

site=/usr/local/venv/lib/python3.12/site-packages

# GNU strip corrupts the layout of the patched tinymesa libraries.
find "$site"/{tinymesa,capnp,zstandard,kiwisolver,fontTools} -type f -name '*.so' \
  -exec llvm-strip --strip-debug {} +

# Keep runtime helpers such as numpy.testing and sympy.testing.
find "$site"/{sympy,numpy,matplotlib,mpmath,setuptools} -type d \( -name tests -o -name test \) \
  -prune -exec rm -rf {} +

# Unused LLVM: the libclang C API (tinygrad only uses it to regenerate bindings),
# the Polly plugin, and the largest test/debug tools.
llvm=/usr/lib/llvm-20
rm -f /usr/lib/aarch64-linux-gnu/libclang-20.so* $llvm/lib/libclang-20.so* $llvm/lib/LLVMPolly.so \
  $llvm/bin/{obj2yaml,yaml2obj,llvm-tblgen,llvm-jitlink-executor,lli-child-target,llvm-pdbutil,llvm-exegesis}
find /usr/bin /usr/local/bin -xtype l -delete

# stress-ng links to EGL, GLES and GBM, but nothing uses the Mesa drivers behind them.
lib=/usr/lib/aarch64-linux-gnu
rm -f "$lib"/libgallium-*.so "$lib"/libEGL_mesa.so* "$lib"/libGLX_mesa.so*
rm -rf "$lib"/dri "$lib"/gbm
rm /usr/share/glvnd/egl_vendor.d/50_mesa.json

# nothing reads these, see boot.sh and /etc/sv
rm -rf /usr/lib/udev /etc/udev /usr/lib/systemd /etc/systemd
# runit's own, for a keyboard's ctrl-alt-del
rm /etc/runit/ctrlaltdel

# these take chrony offline, or write to resolv.conf beside dns.sh
rm /etc/ppp/ip-{up,down}.d/{chrony,0000usepeerdns} /usr/lib/NetworkManager/dispatcher.d/20-chrony-*

# goes over loglevel=3 from the kernel cmdline, the serial console is slow enough that printing errors stalls boot
rm /etc/sysctl.d/10-console-messages.conf
