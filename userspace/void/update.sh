#!/bin/bash -e
# Pins the packages in ./packages* and everything they depend on to what Void's mirror has now. Void only has the
# latest version of everything, so this is also how security updates get in: all of it moves at once.
cd "$(dirname "$0")"
docker buildx build --platform=linux/arm64 --no-cache-filter=void-lock --target=void-lock-file --output=. \
  -f ../../Dockerfile.void ../..
git diff --stat packages.lock
