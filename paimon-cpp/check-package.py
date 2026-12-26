#!/usr/bin/env python3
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

"""Reject nonportable, leaking, incomplete, or nonrelocatable paimon-cpp ELF packages."""
import json
from pathlib import Path
import re
import subprocess
import sys

COMMON_LIBRARIES = (
    "libpaimon.so",
    "libpaimon_file_index.so",
    "libpaimon_global_index.so",
    "libpaimon_local_file_system.so",
    "libpaimon_blob_file_format.so",
    "libpaimon_orc_file_format.so",
    "libpaimon_parquet_file_format.so",
    "libpaimon_avro_file_format.so",
)

LUMINA_LIBRARIES = (
    "libpaimon_lumina_index.so",
    "liblumina.so",
)

REQUIRED_HEADERS = (
    "include/paimon/api.h",
    "include/paimon/status.h",
    "include/paimon/arrow/abi.h",
    "include/paimon/format/file_format_factory.h",
    "include/paimon/global_index/global_indexer_factory.h",
    "include/paimon/table/source/table_read.h",
)

REQUIRED_CMAKE_FILES = (
    "lib/cmake/Paimon/PaimonConfig.cmake",
    "lib/cmake/Paimon/PaimonConfigVersion.cmake",
    "lib/cmake/Paimon/PaimonTargets.cmake",
)

ALLOWED_SYSTEM_NEEDED = {
    "libc.so.6",
    "libm.so.6",
    "libpthread.so.0",
    "libdl.so.2",
    "librt.so.1",
    "libgcc_s.so.1",
    "ld-linux-x86-64.so.2",
    "ld-linux-aarch64.so.1",
}

IGNORED_ELF_SYMBOLS = {
    "_init",
    "_fini",
    "_edata",
    "_end",
    "__bss_start",
    "_GLOBAL_OFFSET_TABLE_",
    "__gmon_start__",
    "__cxa_finalize",
}

FORBIDDEN_CMAKE_PATH_PATTERNS = (
    re.compile(r"/work/"),
    re.compile(r"/tmp/"),
    re.compile(r"/out/"),
    re.compile(r"/opt/rh/"),
)


def expected_libraries(enable_lumina):
    libs = list(COMMON_LIBRARIES)
    if enable_lumina:
        libs.extend(LUMINA_LIBRARIES)
    return set(libs)


def _version_tuple(version_str):
    return tuple(int(part) for part in version_str.split("."))


def _check_symbol_versions(lib_name, version_info, prefix, floor_str):
    found = re.findall(r"\b" + re.escape(prefix) + r"_(\d+(?:\.\d+)+)\b", version_info)
    if not found:
        return None
    highest = max(found, key=_version_tuple)
    if floor_str is None:
        raise RuntimeError(
            "{} unexpectedly requires {}_{} despite static C++ runtime linkage".format(
                lib_name, prefix, highest
            )
        )
    floor = _version_tuple(floor_str)
    if _version_tuple(highest) > floor:
        raise RuntimeError(
            "{} requires {}_{} which exceeds {} floor {}".format(
                lib_name, prefix, highest, prefix, floor_str
            )
        )
    return highest


def _parse_defined_dynamic_symbols(nm_output):
    symbols = []
    for line in nm_output.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        if len(parts) >= 3:
            sym_type, sym_name = parts[1], parts[2]
        else:
            sym_type, sym_name = parts[0], parts[1]
        # Skip version-definition absolute tags (e.g. "0000000000000000 A Base").
        if sym_type == "A":
            continue
        base_name = sym_name.split("@", 1)[0]
        if base_name in IGNORED_ELF_SYMBOLS:
            continue
        symbols.append(base_name)
    return symbols


def _check_exported_symbols(lib_name, nm_output):
    symbols = _parse_defined_dynamic_symbols(nm_output)
    if not symbols:
        raise RuntimeError("No defined dynamic symbols found in " + lib_name)
    token = "lumina" if lib_name == "liblumina.so" else "paimon"
    leaked = [sym for sym in symbols if token not in sym.lower()]
    if leaked:
        raise RuntimeError(
            "Unexpected leaked non-{} symbols in {}: {}".format(
                token, lib_name, leaked[:10]
            )
        )
    if lib_name == "libpaimon.so":
        if not any("NSt7__cxx11" in sym for sym in symbols):
            raise RuntimeError(
                "libpaimon.so exports no C++11 ABI (NSt7__cxx11) symbols; "
                "built with legacy std::string ABI"
            )


def _check_rpath(lib_name, dynamic_output, require_origin):
    rpaths = re.findall(r"\((?:RPATH|RUNPATH)\).*?\[(.*?)\]", dynamic_output)
    for entry in rpaths:
        if entry != "$ORIGIN":
            raise RuntimeError(
                "{} contains non-relocatable RPATH/RUNPATH: {}".format(lib_name, entry)
            )
    if require_origin and "$ORIGIN" not in rpaths:
        raise RuntimeError(
            "{} is missing RUNPATH/RPATH=$ORIGIN".format(lib_name)
        )


def _check_needed(lib_name, needed, allowed_siblings, allow_libstdcxx):
    allowed = set(ALLOWED_SYSTEM_NEEDED)
    if allow_libstdcxx:
        allowed.add("libstdc++.so.6")
    if lib_name == "libpaimon.so":
        pass
    elif lib_name == "liblumina.so":
        pass
    else:
        allowed.update(allowed_siblings)
        allowed.discard(lib_name)
    unexpected = set(needed) - allowed
    if unexpected:
        raise RuntimeError(
            "Unexpected DT_NEEDED dependencies in {}: {}".format(
                lib_name, sorted(unexpected)
            )
        )


def check(root, build_os, config_path=None):
    root = Path(root)
    cfg_file = Path(config_path) if config_path else Path(__file__).with_name("platforms.json")
    config = json.loads(cfg_file.read_text())
    platforms = config["platforms"]
    if build_os not in platforms or "runtimes" not in platforms[build_os]:
        raise RuntimeError("Unsupported Paimon build platform: " + build_os)
    plat_cfg = platforms[build_os]
    enable_lumina = bool(plat_cfg["enable_lumina"])
    static_libstdcxx = bool(plat_cfg.get("static_libstdcxx", False))
    glibc_floor = plat_cfg["glibc_floor"]
    glibcxx_floor = plat_cfg.get("glibcxx_floor")
    cxxabi_floor = plat_cfg.get("cxxabi_floor")

    # 1. Verify exact set of shared libraries and absence of static archives.
    lib_dir = root / "lib"
    if not lib_dir.is_dir():
        raise RuntimeError("Missing lib directory: " + str(lib_dir))
    static_libs = sorted(p.name for p in lib_dir.glob("*.a"))
    if static_libs:
        raise RuntimeError("Unexpected static archives in lib/: " + str(static_libs))

    actual_libs = {p.name for p in lib_dir.glob("*.so*") if p.is_file() or p.is_symlink()}
    expected_libs = expected_libraries(enable_lumina)
    if actual_libs != expected_libs:
        missing = sorted(expected_libs - actual_libs)
        extra = sorted(actual_libs - expected_libs)
        raise RuntimeError(
            "Shared library mismatch for {}: missing={}, extra={}".format(
                build_os, missing, extra
            )
        )

    # 2. Verify required headers, CMake configs, and attribution files.
    for rel in REQUIRED_HEADERS:
        if not (root / rel).is_file():
            raise RuntimeError("Missing required header: " + rel)
    for rel in REQUIRED_CMAKE_FILES:
        if not (root / rel).is_file():
            raise RuntimeError("Missing required CMake file: " + rel)
    for cmake_file in sorted((root / "lib/cmake/Paimon").glob("*.cmake")):
        content = cmake_file.read_text()
        for pat in FORBIDDEN_CMAKE_PATH_PATTERNS:
            if pat.search(content):
                raise RuntimeError(
                    "Non-relocatable build path matched {} in {}".format(
                        pat.pattern, cmake_file.name
                    )
                )

    for rel in ("share/paimon/LICENSE", "share/paimon/NOTICE"):
        if not (root / rel).is_file():
            raise RuntimeError("Missing required attribution file: " + rel)
    if enable_lumina:
        for rel in (
            "share/paimon/licenses/lumina/LICENSE.txt",
            "share/paimon/licenses/lumina/NOTICE.txt",
        ):
            if not (root / rel).is_file():
                raise RuntimeError("Missing required Lumina attribution file: " + rel)

    manifest_path = root / "share/paimon/manifest.json"
    if not manifest_path.is_file():
        raise RuntimeError("Missing manifest: " + str(manifest_path))
    manifest = json.loads(manifest_path.read_text())

    # 3. Inspect ELF dynamic headers, symbol version floors, and exported symbols.
    needed_map = {}
    max_glibc = None
    max_glibcxx = None
    max_cxxabi = None

    for lib_name in sorted(expected_libs):
        lib_path = lib_dir / lib_name
        dynamic = subprocess.check_output(
            ["readelf", "-d", str(lib_path)], universal_newlines=True
        )
        needed = re.findall(r"\(NEEDED\).*?\[(.*?)\]", dynamic)
        _check_needed(
            lib_name, needed, expected_libs, allow_libstdcxx=not static_libstdcxx
        )
        require_origin = lib_name.startswith("libpaimon_")
        _check_rpath(lib_name, dynamic, require_origin=require_origin)
        needed_map[lib_name] = needed

        version_info = subprocess.check_output(
            ["readelf", "--version-info", str(lib_path)], universal_newlines=True
        )
        glibc_seen = _check_symbol_versions(lib_name, version_info, "GLIBC", glibc_floor)
        if not glibc_seen:
            raise RuntimeError("No GLIBC symbol versions found in " + lib_name)
        glibcxx_seen = _check_symbol_versions(lib_name, version_info, "GLIBCXX", glibcxx_floor)
        cxxabi_seen = _check_symbol_versions(lib_name, version_info, "CXXABI", cxxabi_floor)

        if max_glibc is None or _version_tuple(glibc_seen) > _version_tuple(max_glibc):
            max_glibc = glibc_seen
        if glibcxx_seen and (
            max_glibcxx is None or _version_tuple(glibcxx_seen) > _version_tuple(max_glibcxx)
        ):
            max_glibcxx = glibcxx_seen
        if cxxabi_seen and (
            max_cxxabi is None or _version_tuple(cxxabi_seen) > _version_tuple(max_cxxabi)
        ):
            max_cxxabi = cxxabi_seen

        symbols = subprocess.check_output(
            ["nm", "-D", "--defined-only", str(lib_path)], universal_newlines=True
        )
        _check_exported_symbols(lib_name, symbols)

    manifest.update(
        build_os=build_os,
        enable_lumina=enable_lumina,
        static_libstdcxx=static_libstdcxx,
        glibc_floor=glibc_floor,
        glibcxx_floor=glibcxx_floor,
        cxxabi_floor=cxxabi_floor,
        max_glibc=max_glibc,
        max_glibcxx=max_glibcxx,
        max_cxxabi=max_cxxabi,
        needed=needed_map,
    )
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("Usage: check-package.py <prefix> <build_os>")
    check(Path(sys.argv[1]), sys.argv[2])
