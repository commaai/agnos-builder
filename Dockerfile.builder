# check=error=true

FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    python3 \
    build-essential \
    $([ "$(uname -m)" = aarch64 ] || echo gcc-aarch64-linux-gnu) \
    bison \
    flex \
    git \
    kmod \
    zstd \
    rsync \
    libelf-dev \
    libssl-dev \
    bc \
    openssl \
    ccache \
    libcap2-bin \
    android-sdk-libsparse-utils \
    && rm -rf /var/lib/apt/lists/*

RUN CCACHE_PATH=$(which ccache) && \
    ln -s $CCACHE_PATH /usr/local/bin/gcc && \
    ln -s $CCACHE_PATH /usr/local/bin/g++ && \
    ln -s $CCACHE_PATH /usr/local/bin/cc && \
    ln -s $CCACHE_PATH /usr/local/bin/c++ && \
    ln -s $CCACHE_PATH /usr/local/bin/clang

ENTRYPOINT ["tail", "-f", "/dev/null"]
