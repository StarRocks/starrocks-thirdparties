# syntax=docker/dockerfile:1
ARG BUILD_IMAGE
FROM rust:1.96.1-slim-bookworm@sha256:e18a79fc84dfcfc3ab5ba72290398a644c135c97eaa881447fddc354ee4701a3 AS rust-toolchain
FROM ${BUILD_IMAGE} AS builder
ARG LANCE_BUILD_OS
ENV RUSTUP_HOME=/opt/rustup CARGO_HOME=/opt/cargo
ENV PATH=/opt/cargo/bin:${STARROCKS_GCC_HOME}/bin:${PATH}
# CentOS7 still has /usr/bin/cc pointing to GCC 4.8; PATH alone does not
# select the toolchain's gcc when a crate asks for "cc".
ENV CC=${STARROCKS_GCC_HOME}/bin/gcc CXX=${STARROCKS_GCC_HOME}/bin/g++
ENV CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER=${CC}
ENV CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER=${CC}
RUN "$CC" --version && "$CXX" --version
COPY --from=rust-toolchain /usr/local/rustup/ /opt/rustup/
COPY --from=rust-toolchain /usr/local/cargo/ /opt/cargo/
WORKDIR /src
COPY ci-protoc.py /src/
RUN python3 ci-protoc.py
COPY Cargo.toml Cargo.lock ./
RUN mkdir -p src && touch src/lib.rs && cargo fetch --locked
COPY . .
SHELL ["/bin/bash", "-e", "-c"]
RUN python3 -m unittest discover -p 'test_*.py'; \
    if [ "$LANCE_BUILD_OS" = centos7 ]; then . ./centos7-linker.sh; fi; \
    python3 build.py --prefix /out/lance --protoc /opt/protoc/bin/protoc -j 2; \
    python3 check-package.py /out/lance "$LANCE_BUILD_OS"
FROM scratch AS package
COPY --from=builder /out/ /
