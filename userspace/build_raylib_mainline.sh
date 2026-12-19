#!/usr/bin/env bash
# Rebuild comma-deps-raylib's PLATFORM_COMMA native extensions (_raylib_cffi_comma
# and raylib_nb._raylib_comma) against mainline Linux DRM dumb buffers + CPU tiled
# rotation (replacing downstream 4.9 /dev/ion + /dev/video2 sde_rotator).
set -euo pipefail

RAYLIB_COMMIT="eed079308644246c9655b74422c1a4cec26d65c1"
BUILD_ROOT="/tmp/agnos/raylib-mainline-build"
OUT_DIR="/tmp/agnos/raylib-mainline-out"
SITE_PACKAGES="/usr/local/venv/lib/python3.12/site-packages"
PYTHON="/usr/local/venv/bin/python"

rm -rf "$BUILD_ROOT" "$OUT_DIR"
mkdir -p "$BUILD_ROOT" "$OUT_DIR"

curl -fsSL "https://github.com/commaai/raylib/archive/${RAYLIB_COMMIT}.tar.gz" \
  | tar -xz -C "$BUILD_ROOT" --strip-components=1

cp -f /tmp/agnos/raylib_mainline_display.c "$BUILD_ROOT/src/platforms/rcore_comma_display.c"

"$PYTHON" - <<'PY'
from pathlib import Path

p = Path("/tmp/agnos/raylib-mainline-build/src/platforms/rcore_comma.c")
s = p.read_text()

old_touch = '''  platform.touch.fd = open(dev_path, O_RDONLY|O_NONBLOCK);
  if (platform.touch.fd < 0) {
    TRACELOG(LOG_WARNING, "COMMA: Failed to open touch device at %s", dev_path);
    return -1;
  }'''
new_touch = '''  const char *touch_paths[] = {
    "/dev/input/by-path/platform-894000.i2c-event",
    dev_path,
    "/dev/input/event1",
  };
  platform.touch.fd = -1;
  for (int i = 0; i < (int)(sizeof(touch_paths) / sizeof(touch_paths[0])); i++) {
    if (!touch_paths[i]) continue;
    platform.touch.fd = open(touch_paths[i], O_RDONLY|O_NONBLOCK);
    if (platform.touch.fd >= 0) {
      TRACELOG(LOG_INFO, "COMMA: Opened touch device at %s", touch_paths[i]);
      break;
    }
  }
  if (platform.touch.fd < 0) {
    TRACELOG(LOG_WARNING, "COMMA: Failed to open touch device at %s", dev_path);
    return -1;
  }'''
assert old_touch in s, "old_touch not found in rcore_comma.c"
s = s.replace(old_touch, new_touch, 1)

old_som = '''  } else {
    TRACELOG(LOG_WARNING, "COMMA: Failed to open screen origin");
    platform.canonical_zero = false;
  }'''
new_som = '''  } else {
    FILE *mf = fopen("/sys/firmware/devicetree/base/model", "r");
    char model[128] = {0};
    if (mf) {
      size_t n = fread(model, 1, sizeof(model) - 1, mf);
      model[n] = '\\0';
      fclose(mf);
    }
    platform.canonical_zero = (strstr(model, "mici") != NULL);
    TRACELOG(LOG_INFO, "COMMA: som_id unavailable, model='%s' -> canonical_zero=%d", model, (int)platform.canonical_zero);
  }'''
assert old_som in s, "old_som not found in rcore_comma.c"
s = s.replace(old_som, new_som, 1)

old_inc = "#include <unistd.h>\n"
new_inc = "#include <unistd.h>\n#include <poll.h>\n"
assert old_inc in s, "old_inc not found in rcore_comma.c"
s = s.replace(old_inc, new_inc, 1)

old_present = '''// show a framebuffer at the next vblank, and wait for it
static bool present_framebuffer(uint32_t framebuffer) {
  // Closing another client's DRM file can remove the active framebuffer and
  // disable the CRTC. Restore it when page flipping is no longer possible.
  if (platform.drm.needs_modeset ||
      drmModePageFlip(platform.drm.fd, platform.drm.crtc_id, framebuffer, 0, NULL) != 0) {
    if (!platform.drm.needs_modeset) TRACELOG(LOG_WARNING, "COMMA: Failed to page flip");
    if (drmModeSetCrtc(platform.drm.fd, platform.drm.crtc_id, framebuffer, 0, 0, &platform.drm.connector_id, 1, &platform.drm.mode) != 0) {
      TRACELOG(LOG_WARNING, "COMMA: Failed to set CRTC");
      platform.drm.needs_modeset = true;
      return false;
    }
    platform.drm.needs_modeset = false;
  }

  static uint32_t vblank_id = 0;
  drmVBlank v = {0};
  v.request.type = DRM_VBLANK_RELATIVE;
  v.request.sequence = 1;
  drmWaitVBlank(platform.drm.fd, &v);
  if (platform.debug_mode) {
    if ((v.reply.sequence - vblank_id) > 1) {
      TRACELOG(LOG_WARNING, "%i FRAME(s) DROPPED!", (v.reply.sequence - vblank_id) - 1);
    }
  }
  vblank_id = v.reply.sequence;
  return true;
}'''
new_present = '''static void comma_page_flip_handler(int fd, unsigned int frame, unsigned int sec, unsigned int usec, void *data) {
  (void)fd; (void)frame; (void)sec; (void)usec;
  if (data) *(bool *)data = true;
}

// show a framebuffer at the next vblank, and wait for flip completion
static bool present_framebuffer(uint32_t framebuffer) {
  bool used_page_flip = false;
  bool flip_done = false;
  // Closing another client's DRM file can remove the active framebuffer and
  // disable the CRTC. Restore it when page flipping is no longer possible.
  if (platform.drm.needs_modeset ||
      drmModePageFlip(platform.drm.fd, platform.drm.crtc_id, framebuffer, DRM_MODE_PAGE_FLIP_EVENT, &flip_done) != 0) {
    if (!platform.drm.needs_modeset) TRACELOG(LOG_WARNING, "COMMA: Failed to page flip");
    if (drmModeSetCrtc(platform.drm.fd, platform.drm.crtc_id, framebuffer, 0, 0, &platform.drm.connector_id, 1, &platform.drm.mode) != 0) {
      TRACELOG(LOG_WARNING, "COMMA: Failed to set CRTC");
      platform.drm.needs_modeset = true;
      return false;
    }
    platform.drm.needs_modeset = false;
  } else {
    used_page_flip = true;
  }

  if (used_page_flip) {
    drmEventContext ev = {0};
    ev.version = DRM_EVENT_CONTEXT_VERSION;
    ev.page_flip_handler = comma_page_flip_handler;
    while (!flip_done) {
      struct pollfd pfd = { .fd = platform.drm.fd, .events = POLLIN };
      int pr = poll(&pfd, 1, 100);
      if (pr < 0) {
        if (errno == EINTR) continue;
        break;
      }
      if (pr == 0) break;
      drmHandleEvent(platform.drm.fd, &ev);
    }
    return true;
  }

  drmVBlank v = {0};
  v.request.type = DRM_VBLANK_RELATIVE;
  v.request.sequence = 1;
  drmWaitVBlank(platform.drm.fd, &v);
  return true;
}'''
assert old_present in s, "old_present not found in rcore_comma.c"
s = s.replace(old_present, new_present, 1)
p.write_text(s)
PY

make -C "$BUILD_ROOT/src" -j"$(nproc)" \
  PLATFORM=PLATFORM_COMMA \
  GRAPHICS=GRAPHICS_API_OPENGL_SOFTWARE \
  CC=clang

cd "$BUILD_ROOT"
"$PYTHON" - <<'PY'
import os, sys
from pathlib import Path
import nanobind
from setuptools import Extension, setup

src = Path("/tmp/agnos/raylib-mainline-build")
nb = Path(nanobind.__file__).resolve().parent
sys.argv = ["setup.py", "build_ext", "--build-lib", "/tmp/agnos/raylib-mainline-out", "--build-temp", str(src / "nb-build")]
os.environ["CC"] = "clang"
os.environ["CXX"] = "clang++"
setup(
  name="raylib_nb_comma",
  packages=[],
  ext_modules=[Extension(
    "raylib_nb._raylib_comma",
    sources=[str(src / "python" / "bindings.cc"), str(nb / "src" / "nb_combined.cpp")],
    include_dirs=[str(src / "src"), str(nb / "include"), str(nb / "ext" / "robin_map" / "include")],
    define_macros=[("RAYLIB_MODULE", "_raylib_comma"), ("Py_LIMITED_API", "0x030C0000")],
    extra_objects=[str(src / "src" / "libraylib.a")],
    extra_compile_args=["-std=c++17", "-fvisibility=hidden", "-O2"],
    extra_link_args=["-Wl,--as-needed", "-lm", "-lpthread", "-lrt", "-ldl", "-latomic", "-ldrm"],
    py_limited_api=True,
    language="c++",
  )],
)
PY

"$PYTHON" - <<'PY'
import os, re, subprocess
from cffi import FFI

os.environ["CC"] = "clang"
inc = "/tmp/agnos/raylib-mainline-build/src"
lib = "/tmp/agnos/raylib-mainline-build/src/libraylib.a"

def preprocess(fn, strip_bodies=False):
  with open(fn) as f:
    txt = "".join(l for l in f if "#include" not in l)
  cmd = ["clang", "-CC", "-P", "-undef", "-nostdinc",
         "-DRL_MATRIX_TYPE", "-DRL_QUATERNION_TYPE", "-DRL_VECTOR4_TYPE", "-DRL_VECTOR3_TYPE", "-DRL_VECTOR2_TYPE",
         "-DRLAPI=", "-DPHYSACDEF=", "-DRMAPI=", "-dDI", "-E", "-"]
  txt = subprocess.run(cmd, text=True, input=txt, stdout=subprocess.PIPE, check=True).stdout
  txt = txt.replace("va_list", "void *")
  if strip_bodies:
    txt = re.sub(r'\n\{\n(.|\n)*?\n\}\n', ';', txt)
  return "\n".join(l for l in txt.splitlines() if not l.startswith("#"))

ffibuilder = FFI()
ffibuilder.cdef(preprocess(f"{inc}/raylib.h"))
ffibuilder.cdef(preprocess(f"{inc}/rlgl.h"))
ffibuilder.cdef(preprocess(f"{inc}/raymath.h", True))
ffibuilder.set_source(
  "raylib._raylib_cffi_comma",
  '#include "raylib.h"\n#include "rlgl.h"\n#include "raymath.h"\n',
  py_limited_api=True,
  include_dirs=[inc],
  extra_compile_args=["-Wno-incompatible-pointer-types", "-O2"],
  extra_link_args=[lib, "-Wl,--as-needed", "-lm", "-lpthread", "-lrt", "-ldl", "-latomic", "-ldrm"],
  libraries=[],
)
ffibuilder.compile(verbose=False, tmpdir="/tmp/agnos/raylib-mainline-out")
PY

strip --strip-unneeded "$OUT_DIR/raylib/_raylib_cffi_comma.abi3.so" "$OUT_DIR/raylib_nb/_raylib_comma.abi3.so"
install -m 755 "$OUT_DIR/raylib/_raylib_cffi_comma.abi3.so" "$SITE_PACKAGES/raylib/_raylib_cffi_comma.abi3.so"
install -m 755 "$OUT_DIR/raylib_nb/_raylib_comma.abi3.so" "$SITE_PACKAGES/raylib_nb/_raylib_comma.abi3.so"
install -m 644 "$BUILD_ROOT/src/libraylib.a" "$SITE_PACKAGES/raylib/install/lib/libraylib_comma.a"

rm -rf "$BUILD_ROOT" "$OUT_DIR"
