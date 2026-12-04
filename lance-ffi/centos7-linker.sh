#!/usr/bin/env bash
# Source this file in the CentOS7 build; keep the pinned GCC/sysroot but use
# Rust's bundled LLD to handle version scripts combined with --exclude-libs.
set -euo pipefail
rust_host=$(rustc -vV | sed -n 's/^host: //p')
rust_lld="$(rustc --print sysroot)/lib/rustlib/$rust_host/bin/rust-lld"
test -x "$rust_lld"
mkdir -p /opt/lance-linker
ln -sf "$rust_lld" /opt/lance-linker/ld.lld
export RUSTFLAGS="${RUSTFLAGS:-} -Clink-arg=-fuse-ld=lld -Clink-arg=-B/opt/lance-linker"
# Catch the old-binutils failure before compiling the full SDK. A dependency's
# no_mangle export must be hidden while the wrapper's API remains visible.
link_test=$(mktemp -d)
printf '%s\n' '#[no_mangle] pub extern "C" fn dependency_export() -> u32 { 42 }' > "$link_test/dependency.rs"
printf '%s\n' 'extern crate dependency; #[no_mangle] pub extern "C" fn wrapper_api() -> u32 { dependency::dependency_export() }' > "$link_test/wrapper.rs"
rustc --crate-type rlib --crate-name dependency "$link_test/dependency.rs" -o "$link_test/libdependency.rlib"
rustc --crate-type cdylib "$link_test/wrapper.rs" --extern "dependency=$link_test/libdependency.rlib" \
    -C "linker=$CC" -C link-arg=-fuse-ld=lld -C link-arg=-B/opt/lance-linker \
    -C link-arg=-Wl,--exclude-libs,ALL -o "$link_test/libwrapper.so"
[[ $(nm -D --defined-only "$link_test/libwrapper.so" | awk '{print $NF}') == wrapper_api ]]
rm -rf "$link_test"
echo 'CentOS7 LLD dependency-symbol isolation check passed'
