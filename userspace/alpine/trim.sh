#!/bin/bash -e

# Unused LLVM: the largest test/debug tools, and intrinsics for x86, PowerPC and s390
llvm=/usr/lib/llvm20
rm -f $llvm/bin/{obj2yaml,yaml2obj,llvm-tblgen,llvm-jitlink-executor,lli-child-target,llvm-pdbutil,llvm-exegesis}
find /usr/bin /usr/local/bin -xtype l -delete
rm -r $llvm/lib/clang/20/include/{avx*.h,altivec.h,vecintrin.h,ppc_wrappers}

# The packages' wheels each have their own copy of GCC's libraries
find /usr/local/venv -path '*.libs/libstdc++-*' -exec ln -sf /usr/lib/libstdc++.so.6 {} \;
find /usr/local/venv -path '*.libs/libgcc_s-*' -exec ln -sf /usr/lib/libgcc_s.so.1 {} \;

# The static libraries have debug info
find /usr/lib -name '*.a' -exec llvm-strip --strip-debug {} +
rm /usr/lib/python3.12/config-3.12-aarch64-linux-musl/libpython3.12.a
# Ubuntu's Python doesn't have these either. And gdb's instruction set simulator
rm -r /usr/lib/python3.12/{ensurepip,idlelib,lib2to3,test,turtledemo} /usr/bin/run

rm -rf /usr/share/{info,doc,man,gtk-doc,icons}/* /usr/share/vim/vim*/lang /root/.cache
