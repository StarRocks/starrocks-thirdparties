# syntax=docker/dockerfile:1
# Copyright 2021-present StarRocks, Inc. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

ARG BUILD_IMAGE
FROM ${BUILD_IMAGE} AS builder

ARG PAIMON_BUILD_OS
ARG CENTOS7_GCC_VERSION=14.3.0
ARG CENTOS7_BINUTILS_VERSION=2.36.1-1.el7.2
ARG ROCKY9_GCC_VERSION=11.5.0
ARG PAIMON_BUILD_JOBS=

SHELL ["/bin/bash", "-euo", "pipefail", "-c"]

# Install native distro build prerequisites on rocky9 (including pinned GCC,
# cmake, and ninja-build from crb, omitting curl to avoid conflicting with
# curl-minimal). On centos7 (starrocks/toolchains-centos7), source-built GNU
# GCC 14.3.0 (with C++11 ABI enabled), cmake, make, and python3 are already
# preinstalled, but CentOS 7's base binutils (as 2.30 / ld 2.27) predates x86
# WAITPKG (tpause) emitted by GCC 14 for bundled oneTBB. Install pinned
# devtoolset-11-binutils uniformly on both x86_64 and aarch64 so the whole
# binutils suite (as/ld/ar/ranlib/strip/objcopy) moves together.
RUN if [ "$PAIMON_BUILD_OS" = rocky9 ]; then \
        dnf -y --enablerepo=crb install --setopt=install_weak_deps=0 \
            "gcc-${ROCKY9_GCC_VERSION}" "gcc-c++-${ROCKY9_GCC_VERSION}" \
            cmake ninja-build make patch tar gzip bzip2 xz \
            perl python3 binutils findutils which; \
        dnf clean all; \
    elif [ "$PAIMON_BUILD_OS" = centos7 ]; then \
        test -x "${STARROCKS_GCC_HOME}/bin/gcc"; \
        test -x "${STARROCKS_GCC_HOME}/bin/g++"; \
        command -v python3 >/dev/null 2>&1; \
        if [ "$(arch)" = aarch64 ]; then el7_dir=altarch; else el7_dir=centos; fi; \
        printf '[sclo-rh-vault]\nname=CentOS-7 SCLo rh (vault mirrors)\nbaseurl=https://mirrors.aliyun.com/centos-vault/%s/7/sclo/$basearch/rh/\n https://vault.centos.org/%s/7/sclo/$basearch/rh/\n https://archive.kernel.org/centos-vault/%s/7/sclo/$basearch/rh/\nenabled=1\ngpgcheck=0\n' \
            "$el7_dir" "$el7_dir" "$el7_dir" > /etc/yum.repos.d/sclo-rh-vault.repo; \
        yum install -y "devtoolset-11-binutils-${CENTOS7_BINUTILS_VERSION}"; \
        yum clean all && rm -rf /var/cache/yum /etc/yum.repos.d/sclo-rh-vault.repo; \
    else \
        echo "Unsupported PAIMON_BUILD_OS: $PAIMON_BUILD_OS" >&2; \
        exit 1; \
    fi && \
    python3 --version && cmake --version && (ninja --version || make --version)

WORKDIR /src
COPY platforms.json build.py /src/

# Fetch and SHA-256 verify the pinned Apache Paimon C++ source archive in its
# own cached layer. Bundled third-party dependencies are fetched and SHA-256
# verified on demand by paimon-cpp's CMake ExternalProject rules during build.
RUN python3 /src/build.py --fetch-only --source-dir /work/src/paimon-cpp

COPY check-package.py dlopen_check.c test_package.py build.sh /src/

# Run packaging unit tests, compile the clean-runtime dlopen checker, build and
# stage paimon-cpp, and validate the resulting ELF package before export.
RUN if [ "$PAIMON_BUILD_OS" = centos7 ]; then \
        export PATH="${STARROCKS_GCC_HOME}/bin:/opt/rh/devtoolset-11/root/usr/bin:${PATH}"; \
        export CC="${STARROCKS_GCC_HOME}/bin/gcc"; \
        export CXX="${STARROCKS_GCC_HOME}/bin/g++"; \
        # Needed only for build-time host tools (such as bundled protoc run
        # during ORC codegen); all staged shared libraries link libstdc++
        # statically and are verified in clean runtime containers without it.
        export LD_LIBRARY_PATH="${STARROCKS_GCC_HOME}/lib64${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"; \
        expected_gcc="$CENTOS7_GCC_VERSION"; \
        as --version | head -n 1 | grep -qF "$CENTOS7_BINUTILS_VERSION"; \
        ld --version | head -n 1 | grep -qF "$CENTOS7_BINUTILS_VERSION"; \
    else \
        export CC=/usr/bin/gcc; \
        export CXX=/usr/bin/g++; \
        expected_gcc="$ROCKY9_GCC_VERSION"; \
    fi; \
    "$CC" --version && "$CXX" --version; \
    test "$("$CC" -dumpfullversion -dumpversion)" = "$expected_gcc"; \
    test "$("$CXX" -dumpfullversion -dumpversion)" = "$expected_gcc"; \
    python3 -m unittest discover -s /src -p 'test_*.py' -v; \
    mkdir -p /out/.test; \
    "$CC" -std=c11 -O2 -Wall -Wextra -Werror -fno-omit-frame-pointer \
        /src/dlopen_check.c -ldl -o /out/.test/dlopen_check; \
    jobs="${PAIMON_BUILD_JOBS:-$(nproc)}"; \
    python3 /src/build.py \
        --source-dir /work/src/paimon-cpp \
        --build-dir /work/build \
        --prefix /out/paimon-cpp \
        --build-os "$PAIMON_BUILD_OS" \
        -j "$jobs"; \
    python3 /src/check-package.py /out/paimon-cpp "$PAIMON_BUILD_OS"

FROM scratch AS package
COPY --from=builder /out/ /
