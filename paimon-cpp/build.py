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

"""Fetch, build, and stage the Apache Paimon C++ prebuilt package for StarRocks."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
ARROW_URL_ENV_RE = re.compile(r"^ARROW_[A-Z0-9_]+_URL$")


def load_config(path=None):
    config_path = Path(path) if path else HERE / "platforms.json"
    return json.loads(config_path.read_text())


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def download_verified(url, dest, expected_sha256, retries=3, timeout=180):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file():
        if sha256(dest).lower() == expected_sha256.lower():
            return dest
        dest.unlink()

    last_error = None
    tmp = dest.with_name(dest.name + ".part")
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "starrocks-thirdparties-paimon-cpp/1.0"}
            )
            digest = hashlib.sha256()
            with urllib.request.urlopen(req, timeout=timeout) as response, tmp.open("wb") as out:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    out.write(chunk)
            actual = digest.hexdigest()
            if actual.lower() != expected_sha256.lower():
                tmp.unlink()
                raise RuntimeError(
                    "SHA-256 mismatch for {}: expected {}, got {}".format(
                        url, expected_sha256, actual
                    )
                )
            tmp.rename(dest)
            return dest
        except (urllib.error.URLError, OSError) as err:
            last_error = err
            if tmp.exists():
                tmp.unlink()
            if attempt < retries:
                time.sleep(min(2 * attempt, 6))
        except Exception:
            if tmp.exists():
                tmp.unlink()
            raise

    raise RuntimeError(
        "Failed to download {} from {}: {}".format(dest.name, url, last_error)
    )


def _ensure_safe_extract_path(base_dir, member_name):
    base = Path(base_dir).resolve()
    target = (base / member_name).resolve()
    if target != base and base not in target.parents:
        raise RuntimeError("Unsafe archive member path: " + member_name)
    return target


def safe_extract_tar(archive_path, dest_dir):
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(str(archive_path), "r:*") as tar:
        for member in tar.getmembers():
            _ensure_safe_extract_path(dest, member.name)
            if member.issym() or member.islnk():
                link_parent = (dest / member.name).parent
                _ensure_safe_extract_path(dest, os.path.relpath(
                    os.path.normpath(os.path.join(str(link_parent), member.linkname)),
                    str(dest),
                ))
        tar.extractall(str(dest))
    return dest


def fetch_source(source_dir, config):
    """Download, SHA-256 verify, and extract the pinned Apache Paimon C++ source archive."""
    source_dir = Path(source_dir)
    source_dir.parent.mkdir(parents=True, exist_ok=True)
    src_cfg = config["source"]
    tarball = source_dir.parent / src_cfg["filename"]
    download_verified(src_cfg["url"], tarball, src_cfg["sha256"])

    extract_stage = Path(tempfile.mkdtemp(prefix=".paimon-src-", dir=str(source_dir.parent)))
    try:
        safe_extract_tar(tarball, extract_stage)
        top_dirs = [p for p in extract_stage.iterdir() if p.is_dir()]
        if len(top_dirs) != 1:
            raise RuntimeError("Unexpected source archive layout in " + str(tarball))
        if source_dir.exists():
            shutil.rmtree(str(source_dir))
        top_dirs[0].rename(source_dir)
    finally:
        if extract_stage.exists():
            shutil.rmtree(str(extract_stage))
        if tarball.exists():
            tarball.unlink()
    return source_dir


def create_install_parent(path):
    """Make new install ancestors traversable without changing existing directories."""
    try:
        path.mkdir()
    except FileNotFoundError:
        create_install_parent(path.parent)
        create_install_parent(path)
    except FileExistsError:
        if not path.is_dir():
            raise
    else:
        path.chmod(0o755)


def install(stage, prefix):
    """Atomically install staged package; never clobber an unowned directory."""
    if prefix.exists() and not (prefix / "share/paimon/manifest.json").is_file():
        if any(prefix.iterdir()):
            raise RuntimeError("Refusing to replace a non-Paimon installation: " + str(prefix))
    backup = stage.parent / (stage.name + "-previous")
    if prefix.exists():
        prefix.rename(backup)
    try:
        stage.rename(prefix)
    except OSError:
        if backup.exists():
            backup.rename(prefix)
        raise
    if backup.exists():
        shutil.rmtree(str(backup))


def prepare_build_env(base_env):
    """Sanitize environment and enforce StarRocks profiling/PIC compile flags."""
    env = {}
    for key, value in base_env.items():
        if ARROW_URL_ENV_RE.match(key):
            continue
        env[key] = value
    env.setdefault("CMAKE_POLICY_VERSION_MINIMUM", "3.5")
    for flag_var in ("CFLAGS", "CXXFLAGS"):
        existing = env.get(flag_var, "").strip()
        parts = [p for p in (existing, "-fno-omit-frame-pointer", "-fPIC") if p]
        env[flag_var] = " ".join(parts)
    return env


def cmake_configure_args(source_dir, build_dir, install_prefix, enable_lumina,
                         static_libstdcxx=False, generator="Ninja"):
    """Return the exact CMake configure command for StarRocks' paimon-cpp profile."""
    args = [
        "cmake",
        "-S", str(source_dir),
        "-B", str(build_dir),
        "-G", generator,
        "-DCMAKE_BUILD_TYPE=Release",
        "-DCMAKE_INSTALL_PREFIX=" + str(install_prefix),
        "-DCMAKE_INSTALL_LIBDIR=lib",
        "-DCMAKE_INSTALL_RPATH=$ORIGIN",
        "-DCMAKE_POSITION_INDEPENDENT_CODE=ON",
        "-DPAIMON_CXXFLAGS=-fno-omit-frame-pointer",
        "-DPAIMON_USE_CXX11_ABI=ON",
        "-DPAIMON_BUILD_SHARED=ON",
        "-DPAIMON_BUILD_STATIC=OFF",
        "-DPAIMON_BUILD_TESTS=OFF",
        "-DPAIMON_BUILD_BENCHMARKS=OFF",
        "-DPAIMON_USE_CCACHE=OFF",
        "-DPAIMON_DEPENDENCY_SOURCE=BUNDLED",
        "-DPAIMON_ENABLE_ORC=ON",
        "-DPAIMON_ENABLE_AVRO=ON",
        "-DPAIMON_ENABLE_LUMINA=" + ("ON" if enable_lumina else "OFF"),
        "-DPAIMON_ENABLE_MOSAIC=OFF",
        "-DPAIMON_ENABLE_LANCE=OFF",
        "-DPAIMON_ENABLE_VORTEX=OFF",
        "-DPAIMON_ENABLE_JINDO=OFF",
        "-DPAIMON_ENABLE_OSS=OFF",
        "-DPAIMON_ENABLE_S3=OFF",
        "-DPAIMON_ENABLE_LUCENE=OFF",
        "-DPAIMON_ENABLE_FULL_TEXT=OFF",
        "-DPAIMON_ENABLE_REST=OFF",
        # Prevent bundled glog from opportunistically linking host libunwind.so.
        "-DLIBUNWIND_LIBRARY=LIBUNWIND_LIBRARY-NOTFOUND",
    ]
    if static_libstdcxx:
        args.append("-DCMAKE_SHARED_LINKER_FLAGS=-static-libstdc++ -static-libgcc")
    return args


def strip_shared_libraries(lib_dir, env):
    strip_bin = shutil.which("strip", path=env.get("PATH"))
    if not strip_bin:
        raise RuntimeError("strip (binutils) is required to strip debug symbols")
    libraries = sorted(Path(lib_dir).glob("*.so*"))
    for lib in libraries:
        if lib.is_file() and not lib.is_symlink():
            subprocess.run([strip_bin, "--strip-debug", str(lib)], env=env, check=True)
    return libraries


def normalize_permissions(stage):
    for path in stage.rglob("*"):
        if path.is_symlink():
            continue
        if path.is_dir():
            path.chmod(0o755)
        elif path.parent.name == "lib" and ".so" in path.name:
            path.chmod(0o755)
        else:
            path.chmod(0o644)
    stage.chmod(0o755)


def copy_attributions(source_dir, build_dir, stage, enable_lumina):
    share_dir = stage / "share/paimon"
    share_dir.mkdir(parents=True, exist_ok=True)
    for name in ("LICENSE", "NOTICE"):
        src = Path(source_dir) / name
        if not src.is_file():
            raise RuntimeError("Missing upstream attribution file: " + str(src))
        shutil.copy2(str(src), str(share_dir / name))
    licenses_src = Path(source_dir) / "licenses"
    if licenses_src.is_dir():
        licenses_dst = share_dir / "licenses"
        if licenses_dst.exists():
            shutil.rmtree(str(licenses_dst))
        shutil.copytree(str(licenses_src), str(licenses_dst))
    if enable_lumina:
        lumina_src = Path(build_dir) / "lumina_ep-prefix/src/lumina_ep"
        lumina_dst = share_dir / "licenses/lumina"
        lumina_dst.mkdir(parents=True, exist_ok=True)
        for name in ("LICENSE.txt", "NOTICE.txt"):
            src = lumina_src / name
            if not src.is_file():
                raise RuntimeError("Missing Lumina attribution file: " + str(src))
            shutil.copy2(str(src), str(lumina_dst / name))


def compiler_version(env):
    cxx = env.get("CXX") or shutil.which("g++", path=env.get("PATH")) or "g++"
    try:
        out = subprocess.check_output([cxx, "--version"], env=env, universal_newlines=True)
        return out.splitlines()[0].strip() if out.strip() else cxx
    except OSError:
        return cxx


def build(args):
    config = load_config(args.config)
    platforms = config["platforms"]
    if args.build_os not in platforms or "runtimes" not in platforms[args.build_os]:
        raise RuntimeError("Unsupported Paimon build platform: " + args.build_os)
    plat_cfg = platforms[args.build_os]
    enable_lumina = bool(plat_cfg["enable_lumina"])
    static_libstdcxx = bool(plat_cfg.get("static_libstdcxx", False))

    system = platform.system()
    machine = {"arm64": "aarch64", "AMD64": "x86_64"}.get(platform.machine(), platform.machine())
    if system != "Linux" or machine not in ("x86_64", "aarch64"):
        raise RuntimeError("Paimon C++ builds require native Linux x86_64 or aarch64")

    env = prepare_build_env(os.environ)
    source_dir = args.source_dir.resolve()
    if not (source_dir / "CMakeLists.txt").is_file():
        fetch_source(source_dir, config)

    build_dir = args.build_dir.resolve()
    prefix = args.prefix.resolve()
    create_install_parent(prefix.parent)
    build_dir.mkdir(parents=True, exist_ok=True)

    generator = "Ninja" if shutil.which("ninja", path=env.get("PATH")) else "Unix Makefiles"

    stage = Path(tempfile.mkdtemp(prefix=".paimon-install-", dir=str(prefix.parent)))
    try:
        configure_cmd = cmake_configure_args(
            source_dir,
            build_dir,
            stage,
            enable_lumina,
            static_libstdcxx=static_libstdcxx,
            generator=generator,
        )
        subprocess.run(configure_cmd, env=env, check=True)
        subprocess.run(
            ["cmake", "--build", str(build_dir), "--parallel", str(args.jobs)],
            env=env,
            check=True,
        )
        subprocess.run(
            ["cmake", "--install", str(build_dir), "--prefix", str(stage)],
            env=env,
            check=True,
        )

        lib_dir = stage / "lib"
        stripped = strip_shared_libraries(lib_dir, env)
        copy_attributions(source_dir, build_dir, stage, enable_lumina)

        libraries_sha256 = {
            lib.name: sha256(lib)
            for lib in sorted(stripped)
            if lib.is_file() and not lib.is_symlink()
        }
        manifest = {
            "name": "paimon-cpp",
            "version": config["version"],
            "source_sha256": config["source"]["sha256"],
            "system": system,
            "arch": machine,
            "build_os": args.build_os,
            "enable_lumina": enable_lumina,
            "static_libstdcxx": static_libstdcxx,
            "compiler": compiler_version(env),
            "libraries": sorted(libraries_sha256.keys()),
            "libraries_sha256": libraries_sha256,
        }
        (stage / "share/paimon/manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        )

        normalize_permissions(stage)
        install(stage, prefix)
    finally:
        if stage.exists():
            shutil.rmtree(str(stage))

    print("Installed paimon-cpp {} ({}) to {}".format(config["version"], args.build_os, prefix))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=HERE / "platforms.json")
    parser.add_argument("--fetch-only", action="store_true",
                        help="Download and verify the Apache Paimon C++ source archive only")
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--build-dir", type=Path)
    parser.add_argument("--prefix", type=Path)
    parser.add_argument("--build-os")
    parser.add_argument("-j", "--jobs", type=int, default=max(1, os.cpu_count() or 1))
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    try:
        if args.fetch_only:
            fetch_source(args.source_dir, load_config(args.config))
            return
        if not args.build_dir or not args.prefix or not args.build_os:
            parser.error("--build-dir, --prefix, and --build-os are required unless --fetch-only is set")
        build(args)
    except (RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    main()
