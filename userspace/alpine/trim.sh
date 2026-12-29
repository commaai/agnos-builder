#!/bin/bash -e

# Unused LLVM: the largest test/debug tools, and intrinsics for x86, PowerPC and s390
llvm=/usr/lib/llvm20
rm -f $llvm/bin/{obj2yaml,yaml2obj,llvm-tblgen,llvm-jitlink-executor,lli-child-target,llvm-pdbutil,llvm-exegesis}
find /usr/bin /usr/local/bin -xtype l -delete
rm -r $llvm/lib/clang/20/include/{avx*.h,altivec.h,vecintrin.h,ppc_wrappers}

# The static libraries have debug info
find /usr/lib -name '*.a' -exec llvm-strip --strip-debug {} +
rm /usr/lib/python3.12/config-3.12-aarch64-linux-musl/libpython3.12.a

rm -rf /usr/share/{info,doc,man,gtk-doc,icons}/* /usr/share/vim/vim*/lang /root/.cache
