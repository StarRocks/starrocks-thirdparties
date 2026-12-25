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
    for arch in info['arches']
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
if build_os not in platforms or target_arch not in platforms[build_os]['arches']:
    sys.exit('Unsupported Paimon build platform: ' + platform_arg)

selected = platforms[build_os]
runtime_images = config['runtime_images']
print(config['version'])
print(build_os)
print(target_arch)
print('1' if selected['enable_lumina'] else '0')
print(selected['build_images'][target_arch])
for runtime in selected['runtimes']:
    print(runtime_images[runtime][target_arch])
PYPLATFORM
)

lines=()
while IFS= read -r line; do
    lines+=("$line")
done <<< "$resolved"

version=${lines[0]}
build_os=${lines[1]}
target_arch=${lines[2]}
enable_lumina=${lines[3]}
build_image=${lines[4]}
runtime_images=("${lines[@]:5}")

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

expected_libs=(
    libpaimon.so
    libpaimon_file_index.so
    libpaimon_global_index.so
    libpaimon_local_file_system.so
    libpaimon_blob_file_format.so
    libpaimon_orc_file_format.so
    libpaimon_parquet_file_format.so
    libpaimon_avro_file_format.so
)
if [[ "$enable_lumina" == "1" ]]; then
    expected_libs+=(
        liblumina.so
        libpaimon_lumina_index.so
    )
fi

# Verify that the exact staged package dlopen()s cleanly on its build OS and
# every declared newer runtime image without network access or LD_LIBRARY_PATH.
for runtime_image in "${runtime_images[@]}"; do
    docker run --rm --network none \
        -v "$stage/paimon-cpp:/opt/paimon-cpp:ro" \
        -v "$stage/.test/dlopen_check:/dlopen_check:ro" \
        "$runtime_image" \
        /dlopen_check /opt/paimon-cpp/lib "${expected_libs[@]}"
done

archive="paimon-cpp-$version-$package_platform.tar.gz"
tar -czf "$output/$archive" -C "$stage" paimon-cpp
(cd "$output" && sha256sum "$archive" > "$archive.sha256")

if [[ -n "$cache_dir" ]]; then
    rm -rf "$cache_dir"
    mv "$cache_dir-new" "$cache_dir"
fi
