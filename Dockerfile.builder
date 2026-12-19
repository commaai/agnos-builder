# check=error=true

FROM ubuntu:24.04

ARG UNAME=builder
ARG UID=1000
ARG GID=1000

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      android-sdk-libsparse-utils \
      bc \
      bison \
      build-essential \
      ca-certificates \
      ccache \
      cpio \
      curl \
      device-tree-compiler \
      file \
      flex \
      gawk \
      git \
      kmod \
      libcap2-bin \
      libelf-dev \
      libssl-dev \
      openssl \
      patch \
      python-is-python3 \
      python3 \
      rsync \
      xz-utils \
      zstd && \
    if [ "$(dpkg --print-architecture)" != "arm64" ]; then \
      apt-get install -y --no-install-recommends \
        binutils-aarch64-linux-gnu \
        gcc-aarch64-linux-gnu; \
    fi && \
    rm -rf /var/lib/apt/lists/*

RUN if [ "${UID:-0}" -ne 0 ] && [ "${GID:-0}" -ne 0 ]; then \
      EXISTING_USER="$(getent passwd "${UID}" | cut -d : -f 1 || true)"; \
      if [ -n "${EXISTING_USER}" ]; then userdel -r "${EXISTING_USER}" >/dev/null 2>&1 || true; fi; \
      EXISTING_GROUP="$(getent group "${GID}" | cut -d : -f 1 || true)"; \
      if [ -n "${EXISTING_GROUP}" ]; then groupdel -f "${EXISTING_GROUP}" >/dev/null 2>&1 || true; fi; \
      groupadd -g "${GID}" -o "${UNAME}" && \
      useradd -m -u "${UID}" -g "${GID}" "${UNAME}"; \
    fi

RUN CCACHE_PATH="$(command -v ccache)" && \
    ln -sf "${CCACHE_PATH}" /usr/local/bin/gcc && \
    ln -sf "${CCACHE_PATH}" /usr/local/bin/g++ && \
    ln -sf "${CCACHE_PATH}" /usr/local/bin/cc && \
    ln -sf "${CCACHE_PATH}" /usr/local/bin/c++ && \
    if [ -x /usr/bin/aarch64-linux-gnu-gcc ]; then \
      ln -sf "${CCACHE_PATH}" /usr/local/bin/aarch64-linux-gnu-gcc; \
    fi

ENTRYPOINT ["tail", "-f", "/dev/null"]
