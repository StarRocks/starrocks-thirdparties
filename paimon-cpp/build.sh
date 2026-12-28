#!/usr/bin/env bash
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

set -euo pipefail

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

if [[ ${1:-} == --metadata ]]; then
    python3 - "$source_dir/platforms.json" <<'PYMETA'
import json
import sys

config = json.loads(open(sys.argv[1]).read())
platforms = [
    os_name + '-' + arch
    for os_name, info in config['platforms'].items()
    if 'runtimes' in info
    for arch in ('x86_64', 'aarch64')
]
print(json.dumps({'version': config['version'], 'platforms': platforms}))
PYMETA
    exit 0
fi

output="$source_dir/dist"
cache_dir=""
package_platform=${PACKAGE_PLATFORM:-rocky9-$(uname -m)}

while (( $# )); do
    case "$1" in
        --platform)
            if (( $# < 2 )); then
                echo "Missing value for --platform" >&2
                exit 2
            fi
            package_platform=$2
            shift 2
            ;;
        --output)
            if (( $# < 2 )); then
                echo "Missing value for --output" >&2
                exit 2
            fi
            output=$2
            shift 2
            ;;
        --cache-dir)
            if (( $# < 2 )); then
                echo "Missing value for --cache-dir" >&2
                exit 2
            fi
            cache_dir=$2
            shift 2
            ;;
        *)
            echo "Usage: $0 [--metadata | --platform OS-ARCH [--output DIR] [--cache-dir DIR]]" >&2
            exit 2
            ;;
    esac
done

# Validate platform against platforms.json before checking OS/Docker so invalid
# platform names fail deterministically without creating output.
resolved=$(python3 - "$source_dir/platforms.json" "$package_platform" <<'PYPLATFORM'
import json
import sys

config = json.loads(open(sys.argv[1]).read())
platform_arg = sys.argv[2]
if '-' not in platform_arg:
    sys.exit('Unsupported Paimon build platform: ' + platform_arg)
build_os, target_arch = platform_arg.rsplit('-', 1)
platforms = config['platforms']
if (build_os not in platforms or 'runtimes' not in platforms[build_os]
        or target_arch not in ('x86_64', 'aarch64')):
    sys.exit('Unsupported Paimon build platform: ' + platform_arg)

selected = platforms[build_os]
print(config['version'])
print(build_os)
print(target_arch)
print(selected['image'])
for runtime in selected['runtimes']:
    print(runtime + '=' + platforms[runtime]['image'])
PYPLATFORM
)

lines=()
while IFS= read -r line; do
    lines+=("$line")
done <<< "$resolved"

version=${lines[0]}
build_os=${lines[1]}
target_arch=${lines[2]}
build_image=${lines[3]}
runtime_specs=("${lines[@]:4}")

arch=$(uname -m)
if [[ $(uname -s) != Linux || ( $arch != x86_64 && $arch != aarch64 ) ]]; then
    echo 'Build natively on Linux x86_64 or aarch64' >&2
    exit 1
fi
if [[ "$target_arch" != "$arch" ]]; then
    echo "Platform must match native architecture $arch" >&2
    exit 1
fi

mkdir -p "$output"
output=$(cd "$output" && pwd)
stage=$(mktemp -d "$output/.package-XXXXXX")
trap 'rm -rf "$stage"' EXIT

cache_args=()
if [[ -n "$cache_dir" ]]; then
    [[ ! -f "$cache_dir/index.json" ]] || cache_args+=(--cache-from "type=local,src=$cache_dir")
    cache_args+=(--cache-to "type=local,dest=$cache_dir-new,mode=max")
fi

build_args=(
    --build-arg "BUILD_IMAGE=$build_image"
    --build-arg "PAIMON_BUILD_OS=$build_os"
)
if [[ -n "${PAIMON_BUILD_JOBS:-}" ]]; then
    build_args+=(--build-arg "PAIMON_BUILD_JOBS=$PAIMON_BUILD_JOBS")
fi

docker buildx build \
    --progress plain \
    --target package \
    --output "type=local,dest=$stage" \
    "${build_args[@]}" \
    "${cache_args[@]}" \
    "$source_dir"

# check-package.py has already asserted the exact library set. Load each library
# in its own process, so that only $ORIGIN can resolve its siblings.
# On centos7, stage only the toolchain's libstdc++.so.6 and libgcc_s.so.1 in a
# private directory to mirror StarRocks BE's be/lib/cxx-runtime layout; other
# runtimes load directly against stock distro libraries without LD_LIBRARY_PATH.
for runtime_spec in "${runtime_specs[@]}"; do
    runtime_name=${runtime_spec%%=*}
    runtime_image=${runtime_spec#*=}
    docker run --rm --network none \
        -v "$stage/paimon-cpp:/opt/paimon-cpp:ro" \
        -v "$stage/.test/dlopen_check:/dlopen_check:ro" \
        "$runtime_image" /bin/sh -ec '
        unset LD_LIBRARY_PATH
        if [ "$1" = centos7 ]; then
            mkdir -p /tmp/cxx-runtime
            for rt in libstdc++.so.6 libgcc_s.so.1; do
                rt_path=$("${STARROCKS_GCC_HOME}/bin/g++" "-print-file-name=${rt}")
                test -f "$rt_path"
                cp -L "$rt_path" "/tmp/cxx-runtime/${rt}"
            done
            export LD_LIBRARY_PATH=/tmp/cxx-runtime
        fi
        for lib in /opt/paimon-cpp/lib/*.so; do
            /dlopen_check /opt/paimon-cpp/lib "${lib##*/}"
        done' _ "$runtime_name"
done

archive="paimon-cpp-$version-$package_platform.tar.gz"
tar -czf "$output/$archive" -C "$stage" paimon-cpp
(cd "$output" && sha256sum "$archive" > "$archive.sha256")

if [[ -n "$cache_dir" ]]; then
    rm -rf "$cache_dir"
    mv "$cache_dir-new" "$cache_dir"
fi
