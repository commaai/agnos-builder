# Spectra camera driver

The downstream Qualcomm Spectra (CAMSS v170) camera stack, ported to mainline
and built as one out-of-tree module, `spectra_camera.ko`. It provides the
request-manager, sync, sensor, ISP (IFE) and ICP ABI that openpilot's camerad
uses. Mainline CAMSS can only capture RAW, so this driver stays until mainline
has an ISP.

`build_kernel.sh` takes the stack from the 4.9 kernel (`agnos-kernel-sdm845`)
and applies `spectra.patch`. Only the objects listed in `Kbuild` are built,
which leaves out every block openpilot's camerad never opens.

- `spectra_module.c` registers the components in dependency order and
  unregisters them in reverse.
- `uapi/` holds the camera headers that `build_kernel.sh` installs into
  `output/linux-headers`. The patch makes them what `headers_install` would.
- The device tree nodes live in `../dts/sdm845-comma-spectra.dtsi`.
- `CONFIG_GPIO_SHARED` must stay off, because Spectra arbitrates its shared
  sensor GPIOs itself. The patch "gpio: allow disabling automatic shared GPIO
  ownership" makes it selectable.
- `CONFIG_VIDEO_QCOM_CAMSS=m` is only there because it selects
  `VIDEO_V4L2_SUBDEV_API`, a hidden option that out-of-tree modules can't
  select. Without it Spectra's subdevices get no `/dev/v4l-subdev*` nodes. The
  CAMSS module itself never loads.
- The ICP loads `CAMERA_ICP.elf` through the firmware loader.
