# comma mainline kernel

The mainline kernel that will replace `agnos-kernel-sdm845`. CI builds it, but AGNOS doesn't ship it yet.

```sh
./kernel/build.sh
```

This puts `boot.img`, `kernel-modules/` and `linux-headers/` in `output/mainline/`.

- `linux`: the linux-stable v7.3.11 tag, unmodified
- `patches`: applied in order on top of `linux`. Just the one fix it needs to not hang when idle
- `dts`: the comma four (mici) and comma 3X (tizi). Only what works without our own drivers and patches, so there's no display, GPU, camera, video, sound or USB-C host yet
- `configs/comma_defconfig`: `make savedefconfig` output, shared by both
