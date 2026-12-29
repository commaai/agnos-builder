#!/usr/bin/env bash
# Publishes what's in output/ for openpilot to build on. OUT/store has the files to upload, and
# OUT/manifest.json goes to openpilot/system/updated/os.json in openpilot.
#
#   scripts/publish.sh OUT URL [PARENT_MANIFEST...]
set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." >/dev/null && pwd)"
OPENPILOT="${OPENPILOT:?set this to an openpilot checkout, it has release_image.py}"
OUT="$(realpath -m "${1:?}")"
URL="${2:?}"
shift 2

PARENTS=()
for p in "$@"; do PARENTS+=(--parent "$(realpath "$p")"); done

mkdir -p "$OUT/images"
simg2img "$DIR/output/system.img" "$OUT/images/system.img"
cp "$DIR/output/boot.img" "$DIR"/firmware/{xbl,xbl_config,abl,aop,devcfg}.img "$OUT/images/"
PYTHONPATH="$OPENPILOT" python3 "$OPENPILOT/tools/release/release_image.py" publish "$OUT/images/system.img" "$OUT" \
  --url "$URL" --agnos "$(cat "$DIR/VERSION")" "${PARENTS[@]}"
