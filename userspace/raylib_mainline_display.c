// Mainline Linux DRM/KMS display backend for raylib's software renderer (rlsw),
// included by rcore_comma.c. Replaces downstream 4.9 /dev/ion + /dev/video2 sde_rotator
// with standard DRM dumb buffers and a cache-tiled CPU rotation/vflip (~0.2 ms for 536x240).
#include <stdlib.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <drm_fourcc.h>

typedef struct {
  uint32_t handle;
  uint32_t pitch;
  uint64_t size;
  uint8_t *map;
} drm_dumb_buffer;

static struct {
  uint8_t *target;
  size_t target_size;
  drm_dumb_buffer panel[2];
  uint32_t framebuffers[2];  // of the panel buffers, on the platform's own DRM render_fd
  int back;
} display = {0};

static int dumb_alloc(drm_dumb_buffer *buf, int width, int height) {
  struct drm_mode_create_dumb creq = {
    .width = (uint32_t)width,
    .height = (uint32_t)height,
    .bpp = 32,
  };
  if (ioctl(platform.drm.render_fd, DRM_IOCTL_MODE_CREATE_DUMB, &creq) < 0) return -errno;
  buf->handle = creq.handle;
  buf->pitch = creq.pitch;
  buf->size = creq.size;

  struct drm_mode_map_dumb mreq = { .handle = buf->handle };
  if (ioctl(platform.drm.render_fd, DRM_IOCTL_MODE_MAP_DUMB, &mreq) < 0) return -errno;

  void *map = mmap(NULL, buf->size, PROT_READ | PROT_WRITE, MAP_SHARED, platform.drm.render_fd, mreq.offset);
  if (map == MAP_FAILED) return -errno;
  buf->map = (uint8_t *)map;
  memset(buf->map, 0, buf->size);
  return 0;
}

static void dumb_free(drm_dumb_buffer *buf) {
  if (buf->map) munmap(buf->map, buf->size);
  if (buf->handle && platform.drm.render_fd >= 0) {
    struct drm_mode_destroy_dumb dreq = { .handle = buf->handle };
    ioctl(platform.drm.render_fd, DRM_IOCTL_MODE_DESTROY_DUMB, &dreq);
  }
  *buf = (drm_dumb_buffer){0};
}

static void display_close(void) {
  for (int i = 0; i < 2; i++) {
    if (display.framebuffers[i] && platform.drm.render_fd >= 0) {
      drmModeRmFB(platform.drm.render_fd, display.framebuffers[i]);
    }
    dumb_free(&display.panel[i]);
  }
  free(display.target);
  memset(&display, 0, sizeof(display));
}

static int display_setup(void) {
  int panel_width = platform.drm.mode.hdisplay;   // 240 on mici
  int panel_height = platform.drm.mode.vdisplay;  // 536 on mici
  size_t target_bytes = (size_t)panel_height * (size_t)panel_width * 4;
  size_t alloc_bytes = (target_bytes + 63) & ~(size_t)63;

  display.target = (uint8_t *)aligned_alloc(64, alloc_bytes);
  if (!display.target) return -ENOMEM;
  display.target_size = target_bytes;
  memset(display.target, 0, target_bytes);

  for (int i = 0; i < 2; i++) {
    int ret = dumb_alloc(&display.panel[i], panel_width, panel_height);
    if (ret) return ret;
    uint32_t handles[4] = { display.panel[i].handle };
    uint32_t pitches[4] = { display.panel[i].pitch };
    uint32_t offsets[4] = { 0 };
    if (drmModeAddFB2(platform.drm.render_fd, panel_width, panel_height, DRM_FORMAT_ABGR8888,
                      handles, pitches, offsets, &display.framebuffers[i], 0) != 0) {
      return -errno;
    }
  }
  return 0;
}

// 0 or a negative errno
static int display_init(void) {
  int ret = display_setup();
  if (ret) display_close();
  return ret;
}

// the target to draw into, when it's width x height
static uint8_t *display_target(int width, int height) {
  bool fits = width == platform.drm.mode.vdisplay && height == platform.drm.mode.hdisplay;
  return fits ? display.target : NULL;
}

// set a property of the CRTC to a blob, or clear it when data is NULL. 0 or a negative errno
static int set_crtc_blob(const char *name, const void *data, uint32_t size) {
  drmModeObjectProperties *properties = drmModeObjectGetProperties(platform.drm.fd, platform.drm.crtc_id, DRM_MODE_OBJECT_CRTC);
  if (!properties) return -errno;
  int ret = -ENOENT;
  for (uint32_t i = 0; i < properties->count_props && ret == -ENOENT; i++) {
    drmModePropertyRes *property = drmModeGetProperty(platform.drm.fd, properties->props[i]);
    if (property && strcmp(property->name, name) == 0) {
      uint32_t blob = 0;
      if (data && drmModeCreatePropertyBlob(platform.drm.fd, data, size, &blob)) {
        ret = -errno;
      } else {
        bool set = drmModeObjectSetProperty(platform.drm.fd, platform.drm.crtc_id, DRM_MODE_OBJECT_CRTC, property->prop_id, blob) == 0;
        ret = set ? 0 : -errno;
      }
      if (blob) drmModeDestroyPropertyBlob(platform.drm.fd, blob);
    }
    drmModeFreeProperty(property);
  }
  drmModeFreeObjectProperties(properties);
  return ret;
}

// Rotate rlsw's bottom-up landscape target (W x H) into portrait panel buffer (H x W)
// with VFLIP + 270 deg CW (canonical_zero / mici) or 90 deg CW (tici/tizi).
static int display_rotate(uint32_t *framebuffer) {
  const int W = platform.drm.mode.vdisplay;  // 536 (landscape width)
  const int H = platform.drm.mode.hdisplay;  // 240 (landscape height)
  const uint32_t *src = (const uint32_t *)display.target;
  uint32_t *dst = (uint32_t *)display.panel[display.back].map;
  const size_t dst_stride = display.panel[display.back].pitch / 4;
  const int TILE = 16;

  if (platform.canonical_zero) {
    // 270 deg CW + VFLIP: dst[py, px] = src[(H - 1 - px), (W - 1 - py)]
    for (int py0 = 0; py0 < W; py0 += TILE) {
      int py1 = (py0 + TILE < W) ? (py0 + TILE) : W;
      for (int px0 = 0; px0 < H; px0 += TILE) {
        int px1 = (px0 + TILE < H) ? (px0 + TILE) : H;
        for (int py = py0; py < py1; py++) {
          uint32_t *drow = dst + (size_t)py * dst_stride;
          int sx = (W - 1) - py;
          for (int px = px0; px < px1; px++) {
            drow[px] = src[(size_t)((H - 1) - px) * W + sx];
          }
        }
      }
    }
  } else {
    // 90 deg CW + VFLIP: dst[py, px] = src[px, py]
    for (int py0 = 0; py0 < W; py0 += TILE) {
      int py1 = (py0 + TILE < W) ? (py0 + TILE) : W;
      for (int px0 = 0; px0 < H; px0 += TILE) {
        int px1 = (px0 + TILE < H) ? (px0 + TILE) : H;
        for (int py = py0; py < py1; py++) {
          uint32_t *drow = dst + (size_t)py * dst_stride;
          for (int px = px0; px < px1; px++) {
            drow[px] = src[(size_t)px * W + py];
          }
        }
      }
    }
  }

  __sync_synchronize();
  *framebuffer = display.framebuffers[display.back];
  return 0;
}

// the back panel buffer is on screen, the other one is the back now
static void display_shown(void) {
  display.back ^= 1;
}
