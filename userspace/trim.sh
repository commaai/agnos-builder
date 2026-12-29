#!/bin/bash -e

lib=/usr/lib/aarch64-linux-gnu

/tmp/agnos/trim_venv.sh

# Static libraries that come with the -dev packages. Linking uses the shared ones next to them.
rm /usr/lib/python3.12/config-3.12-aarch64-linux-gnu/libpython3.12{,-pic}.a "$lib"/libpython3.12.a
rm "$lib"/lib{gio-2.0,glib-2.0,gobject-2.0,sepol,selinux,blkid,pcre2-8,pcre2-16,pcre2-32}.a
# Objective-C, and gcc's sanitizers: clang only looks for its own
rm /usr/lib/gcc/aarch64-linux-gnu/13/lib{asan,hwasan,lsan,tsan,ubsan,objc,objc_gc}.a

# Vim's translations, en_US is the only locale. Changelogs of the installed packages.
rm -r /usr/share/vim/vim91/lang
find /usr/share/doc -name 'changelog*' -delete

# Info pages without a reader, JavaScript for HTML docs that aren't installed, test data, package build logs,
# and gdb's instruction set simulator.
rm -r /usr/share/info/* /usr/share/javascript /usr/share/perl/5.38.2/unicore/TestNorm.pl \
  /usr/lib/python3/dist-packages/launchpadlib/{testing,tests} /usr/bin/aarch64-linux-gnu-run
find /usr/share/doc -xtype l -delete
find /var/log -type f -name '*.log' -delete

# Unused LLVM: the libclang C API (tinygrad only uses it to regenerate bindings),
# the Polly plugin, and the largest test/debug tools.
llvm=/usr/lib/llvm-20
rm -f /usr/lib/aarch64-linux-gnu/libclang-20.so* $llvm/lib/libclang-20.so* $llvm/lib/LLVMPolly.so \
  $llvm/bin/{obj2yaml,yaml2obj,llvm-tblgen,llvm-jitlink-executor,lli-child-target,llvm-pdbutil,llvm-exegesis}
find /usr/bin /usr/local/bin -xtype l -delete
# intrinsics for x86, PowerPC and s390
rm -r $llvm/lib/clang/20/include/{avx*.h,altivec.h,vecintrin.h,ppc_wrappers}

# stress-ng links to EGL, GLES and GBM, but nothing uses the Mesa drivers behind them.
rm -f "$lib"/libgallium-*.so "$lib"/libEGL_mesa.so* "$lib"/libGLX_mesa.so*
rm -rf "$lib"/dri "$lib"/gbm
rm /usr/share/glvnd/egl_vendor.d/50_mesa.json

# nothing reads these, see boot.sh and services.sh
rm -rf /usr/lib/udev /etc/udev /usr/lib/systemd /etc/systemd
# runit's own, for a keyboard's ctrl-alt-del
rm /etc/runit/ctrlaltdel

# goes over loglevel=3 from the kernel cmdline, the serial console is slow enough that printing errors stalls boot
rm /etc/sysctl.d/10-console-messages.conf

# These ship the same files twice.
hardlink -t /usr/bin /usr/lib/git-core
hardlink -t /usr/share/perl "$lib"/perl-base
hardlink -t /usr/share/doc
