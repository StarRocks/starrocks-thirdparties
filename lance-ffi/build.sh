#!/usr/bin/env bash
# Copyright 2021-present StarRocks, Inc. Licensed under the Apache License, Version 2.0.
set -euo pipefail
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
version=$(python3 -c 'import pathlib,re,sys; print(re.search(r"^version = \"([^\"]+)\"$", pathlib.Path(sys.argv[1]).read_text(), re.M).group(1))' "$source_dir/Cargo.toml")
if [[ ${1:-} == --metadata ]]; then
    python3 - "$source_dir/platforms.json" "$version" <<'PYMETA'
import json, sys
platforms = json.load(open(sys.argv[1]))
print(json.dumps(dict(version=sys.argv[2], platforms=[
    distro + '-' + arch for distro in platforms for arch in ['x86_64', 'aarch64']])))
PYMETA
    exit 0
fi
output="$source_dir/dist"
cache_dir=""
package_platform=${PACKAGE_PLATFORM:-rocky9-$(uname -m)}
while (( $# )); do
    case "$1" in
        --platform) package_platform=$2; shift 2 ;;
        --output) output=$2; shift 2 ;;
        --cache-dir) cache_dir=$2; shift 2 ;;
        *) echo "Usage: $0 [--metadata | --platform OS-ARCH --output DIR [--cache-dir DIR]]" >&2; exit 2 ;;
    esac
done
arch=$(uname -m)
[[ $(uname -s) == Linux && ( $arch == x86_64 || $arch == aarch64 ) ]] || {
    echo 'Build natively on Linux x86_64 or aarch64' >&2; exit 1;
}
build_os=${package_platform%-*}
[[ ${package_platform##*-} == "$arch" ]] || { echo "Platform must match native architecture $arch" >&2; exit 1; }
# Select the actual builder, compatibility floor and runtime tests from one pinned table.
# Parse before invoking Docker so invalid names fail without creating output.
settings=$(python3 - "$source_dir/platforms.json" "$build_os" <<'PYPLATFORM'
import json, sys
platforms = json.load(open(sys.argv[1]))
if sys.argv[2] not in platforms:
    sys.exit('Unsupported Lance build platform: ' + sys.argv[2])
selected = platforms[sys.argv[2]]
print(selected['image'])
for runtime in selected['runtimes']:
    print(platforms[runtime]['image'])
PYPLATFORM
)
mapfile -t images <<< "$settings"
mkdir -p "$output"
output=$(cd "$output" && pwd)
stage=$(mktemp -d "$output/.package-XXXXXX")
trap 'rm -rf "$stage"' EXIT
cache_args=()
if [[ -n "$cache_dir" ]]; then
    [[ ! -f "$cache_dir/index.json" ]] || cache_args+=(--cache-from "type=local,src=$cache_dir")
    cache_args+=(--cache-to "type=local,dest=$cache_dir-new,mode=max")
fi
docker buildx build --progress plain --target package --output "type=local,dest=$stage" \
    --build-arg "BUILD_IMAGE=${images[0]}" --build-arg "LANCE_BUILD_OS=$build_os" \
    "${cache_args[@]}" "$source_dir"
# Read the SAME package on its build OS and each supported newer runtime.
for runtime_image in "${images[@]:1}"; do
    docker run --rm --network none -v "$stage/lance:/opt/lance:ro" \
        -v "$source_dir/package_test.cpp:/test.cpp:ro" "$runtime_image" bash -ec '
        export PATH="${STARROCKS_GCC_HOME}/bin:$PATH"
        g++ -std=c++17 -fno-omit-frame-pointer -static-libstdc++ /test.cpp \
            -I/opt/lance/include -L/opt/lance/lib -lstarrocks_lance -Wl,-rpath,/opt/lance/lib -o /tmp/lance-test
        /tmp/lance-test /opt/lance/share/lance/testdata/rows.lance'
done
archive="lance-ffi-$version-$package_platform.tar.gz"
tar -czf "$output/$archive" -C "$stage" lance
(cd "$output" && sha256sum "$archive" > "$archive.sha256")
if [[ -n "$cache_dir" ]]; then
    rm -rf "$cache_dir"
    mv "$cache_dir-new" "$cache_dir"
fi
