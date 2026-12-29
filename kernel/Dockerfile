# check=error=true

FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    python3 \
    build-essential \
    gcc-aarch64-linux-gnu \
    bison \
    flex \
    kmod \
    zstd \
    rsync \
    libelf-dev \
    libssl-dev \
    bc \
    openssl \
    ccache \
    && rm -rf /var/lib/apt/lists/*
