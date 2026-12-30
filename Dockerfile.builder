# check=error=true

FROM ubuntu:24.04

ARG UNAME
ARG UID
ARG GID

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    python3 \
    build-essential \
    $([ "$(uname -m)" = aarch64 ] || echo gcc-aarch64-linux-gnu) \
    bison \
    flex \
    rsync \
    wireless-regdb \
    libssl-dev \
    bc \
    python-is-python3 \
    openssl \
    ccache \
    libcap2-bin \
    android-sdk-libsparse-utils \
    && rm -rf /var/lib/apt/lists/*

RUN if [ ${UID:-0} -ne 0 ] && [ ${GID:-0} -ne 0 ]; then \
    userdel -r `getent passwd ${UID} | cut -d : -f 1` > /dev/null 2>&1; \
    groupdel -f `getent group ${GID} | cut -d : -f 1` > /dev/null 2>&1; \
    groupadd -g ${GID} -o ${UNAME} && \
    useradd -u $UID -g $GID ${UNAME} \
;fi

RUN CCACHE_PATH=$(which ccache) && \
    ln -s $CCACHE_PATH /usr/local/bin/gcc && \
    ln -s $CCACHE_PATH /usr/local/bin/g++ && \
    ln -s $CCACHE_PATH /usr/local/bin/cc && \
    ln -s $CCACHE_PATH /usr/local/bin/c++ && \
    ln -s $CCACHE_PATH /usr/local/bin/clang

ENTRYPOINT ["tail", "-f", "/dev/null"]
