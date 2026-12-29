# msm_vidc video driver

The downstream Qualcomm video encoder and decoder driver, ported to mainline
and built as one out-of-tree module, `msm-vidc.ko` (`msm_vidc` for modprobe).
It keeps the downstream V4L2 ABI, so openpilot's encoder and decoder run
unmodified: `/dev/video32` is the decoder and `/dev/video33` the encoder.

`build_kernel.sh` takes the driver from the 4.9 kernel (`agnos-kernel-sdm845`,
`drivers/media/platform/msm/vidc`) and applies `vidc.patch`, which keeps only
what the comma four and comma 3X use: SDM845, H.264 and HEVC, no protected
content.

- `msm_v4l2_vidc.c`, `msm_vidc.c`, `msm_venc.c` and `msm_vdec.c` are the V4L2
  side. `msm_vidc_common.c` runs each session's state machine.
- `venus_hfi.c` powers the video core and talks to its firmware.
  `hfi_packetization.c` and `hfi_response_handler.c` are the messages.
- While the core is powered, `venus_hfi.c` keeps the CPUs out of deep idle with a
  100 us PM QoS request. Without it each frame waits for a CPU to wake up, and
  decoding is a third slower. The core powers off 1.5 s after the last command.
- `msm_vidc_clocks.c` picks the clock rate, and `msm_vidc_bus.c` the memory
  bandwidth.
- `msm_smem.c` maps the clients' dma-bufs. A mapping is kept until the client
  frees the port's buffers with `REQBUFS(0)` or closes the session. One whose
  dma-buf nobody else holds any more goes when the next new buffer is mapped.
- `vidc_firmware.c` loads the firmware through TZ. The first open does that, and
  it stays loaded until the module goes.
- `uapi/` holds the headers that `build_kernel.sh` installs into
  `output/linux-headers`. `linux/msm_vidc_v4l2.h` has what the downstream
  kernel added to the V4L2 headers.
- The device tree node is mainline's `&venus`, with another compatible, in
  `../dts/sdm845-comma-common.dtsi`.
- vb2 comes from mainline. `CONFIG_VIDEO_QCOM_CAMSS=m` selects the part for
  scattered buffers.
- The buffer flags `V4L2_QCOM_BUF_DROP_FRAME` and
  `V4L2_QCOM_BUF_END_OF_SUBFRAME` use bits that mainline's V4L2 took for
  itself, so clients don't get them. openpilot doesn't use them.
- There are no msm_vidc trace events, so openpilot's
  `system/loggerd/tests/vidc_debug.sh` doesn't work. For the same messages,
  write 0x7fffffff to `/sys/kernel/debug/msm_vidc/debug_level` and 0x3f to
  `/sys/class/video4linux/video33/dev_debug`, and read `dmesg`.
