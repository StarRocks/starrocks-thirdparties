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
ARG CENTOS7_GCC_VERSION=10.2.1
ARG ROCKY9_GCC_VERSION=11.5.0
ARG PAIMON_BUILD_JOBS=

SHELL ["/bin/bash", "-euo", "pipefail", "-c"]

# Install native distro build prerequisites on rocky9 (including pinned GCC,
# cmake, and ninja-build from crb, omitting curl to avoid conflicting with
# curl-minimal). On centos7 (official manylinux2014), devtoolset-10 GCC 10.2.1,
# cmake, make, and binutils are already preinstalled; ensure python3 is on PATH.
RUN if [ "$PAIMON_BUILD_OS" = rocky9 ]; then \
        dnf -y --enablerepo=crb install --setopt=install_weak_deps=0 \
            "gcc-${ROCKY9_GCC_VERSION}" "gcc-c++-${ROCKY9_GCC_VERSION}" \
            cmake ninja-build make patch tar gzip bzip2 xz \
            perl python3 binutils findutils which; \
        dnf clean all; \
    elif [ "$PAIMON_BUILD_OS" = centos7 ]; then \
        if ! command -v python3 >/dev/null 2>&1; then \
            py=$(ls -d /opt/python/cp3*[0-9]/bin/python3 2>/dev/null | sort -V | tail -n 1); \
            test -n "$py"; \
            ln -sf "$py" /usr/local/bin/python3; \
        fi; \
    else \
        echo "Unsupported PAIMON_BUILD_OS: $PAIMON_BUILD_OS" >&2; \
        exit 1; \
    fi && \
    cmake --version && (ninja --version || make --version)

WORKDIR /src
COPY platforms.json build.py /src/

# Fetch and SHA-256 verify the pinned Apache Paimon C++ source archive in its
# own cached layer. Bundled third-party dependencies are fetched and SHA-256
# verified on demand by paimon-cpp's CMake ExternalProject rules during build.
RUN python3 /src/build.py --fetch-only --source-dir /work/src/paimon-cpp

COPY check-package.py dlopen_check.c test_package.py build.sh README.md /src/

# Run packaging unit tests, compile the clean-runtime dlopen checker, build and
# stage paimon-cpp, and validate the resulting ELF package before export.
RUN if [ "$PAIMON_BUILD_OS" = centos7 ]; then \
        export PATH="/opt/rh/devtoolset-10/root/usr/bin:${PATH}"; \
        export CC=/opt/rh/devtoolset-10/root/usr/bin/gcc; \
        export CXX=/opt/rh/devtoolset-10/root/usr/bin/g++; \
        expected_gcc="$CENTOS7_GCC_VERSION"; \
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
