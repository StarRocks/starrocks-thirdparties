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

"""Offline unit tests for paimon-cpp metadata, fetching, building, and ELF checks."""
from contextlib import contextmanager
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent


def _load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


builder = _load_module("paimon_build", "build.py")
checker = _load_module("paimon_check_package", "check-package.py")


@contextmanager
def restrictive_umask():
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


def _create_fake_package(root, enable_lumina, extra_files=None, cmake_content=None):
    lib_dir = root / "lib"
    lib_dir.mkdir(parents=True)
    for lib_name in sorted(checker.expected_libraries(enable_lumina)):
        (lib_dir / lib_name).write_bytes(b"ELF")

    for rel in checker.REQUIRED_HEADERS:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// header\n")

    for rel in checker.REQUIRED_CMAKE_FILES:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(cmake_content if cmake_content is not None else "# relocatable\n")

    share_dir = root / "share/paimon"
    share_dir.mkdir(parents=True, exist_ok=True)
    (share_dir / "LICENSE").write_text("Apache-2.0\n")
    (share_dir / "NOTICE").write_text("Apache Paimon C++\n")
    (share_dir / "manifest.json").write_text("{}\n")
    if enable_lumina:
        lumina_lic = share_dir / "licenses/lumina"
        lumina_lic.mkdir(parents=True, exist_ok=True)
        (lumina_lic / "LICENSE.txt").write_text("Apache-2.0\n")
        (lumina_lic / "NOTICE.txt").write_text("Lumina\n")

    if extra_files:
        for rel, content in extra_files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)


def _mock_elf_outputs(enable_lumina, static_libstdcxx=False, glibc="2.17",
                      glibcxx="3.4.19", cxxabi="1.3.7", override_by_lib=None):
    """Build deterministic subprocess.check_output responses for check-package.py."""
    overrides = override_by_lib or {}
    responses = []
    for lib_name in sorted(checker.expected_libraries(enable_lumina)):
        lib_ovr = overrides.get(lib_name, {})
        if lib_name == "libpaimon.so":
            needed_lines = [
                " 0x0000000000000001 (NEEDED) Shared library: [libm.so.6]",
                " 0x0000000000000001 (NEEDED) Shared library: [libgcc_s.so.1]",
                " 0x0000000000000001 (NEEDED) Shared library: [libc.so.6]",
                " 0x000000000000001d (RUNPATH) Library runpath: [$ORIGIN]",
            ]
            if not static_libstdcxx:
                needed_lines.insert(
                    0, " 0x0000000000000001 (NEEDED) Shared library: [libstdc++.so.6]"
                )
            nm_out = (
                "0000000000001000 T _ZN6paimon6Status2OKEv\n"
                "0000000000001200 T _ZN6paimon17FileSystemFactory3GetERKNSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEEES6_RKSt3mapIS4_S4_St4lessIS4_ESaISt4pairIS5_S4_EEE\n"
                "0000000000000000 A Base\n"
            )
        elif lib_name == "liblumina.so":
            needed_lines = [
                " 0x0000000000000001 (NEEDED) Shared library: [libm.so.6]",
                " 0x0000000000000001 (NEEDED) Shared library: [libgcc_s.so.1]",
                " 0x0000000000000001 (NEEDED) Shared library: [libc.so.6]",
                " 0x000000000000001d (RUNPATH) Library runpath: [$ORIGIN]",
            ]
            if not static_libstdcxx:
                needed_lines.insert(
                    0, " 0x0000000000000001 (NEEDED) Shared library: [libstdc++.so.6]"
                )
            nm_out = "0000000000001000 T _ZN6lumina6Engine4OpenEv\n"
        else:
            needed_lines = [
                " 0x0000000000000001 (NEEDED) Shared library: [libpaimon.so]",
                " 0x0000000000000001 (NEEDED) Shared library: [libc.so.6]",
                " 0x000000000000001d (RUNPATH) Library runpath: [$ORIGIN]",
            ]
            if not static_libstdcxx:
                needed_lines.insert(
                    1, " 0x0000000000000001 (NEEDED) Shared library: [libstdc++.so.6]"
                )
            if lib_name == "libpaimon_lumina_index.so":
                needed_lines.insert(1, " 0x0000000000000001 (NEEDED) Shared library: [liblumina.so]")
            nm_out = "0000000000001000 T _ZN6paimon12PluginHelper4InitEv\n"

        dynamic_out = lib_ovr.get("dynamic", "\n".join(needed_lines) + "\n")
        version_parts = ["Name: GLIBC_{}".format(glibc)]
        if glibcxx is not None:
            version_parts.append("Name: GLIBCXX_{}".format(glibcxx))
        if cxxabi is not None:
            version_parts.append("Name: CXXABI_{}".format(cxxabi))
        version_out = lib_ovr.get("version", "  ".join(version_parts) + "\n")
        symbols_out = lib_ovr.get("symbols", nm_out)
        responses.extend([dynamic_out, version_out, symbols_out])
    return responses


class PlatformsAndMetadataTest(unittest.TestCase):
    def test_metadata_works_from_any_directory_and_matches_platforms(self):
        output = subprocess.check_output(
            ["bash", str(ROOT / "build.sh"), "--metadata"],
            cwd="/tmp",
            universal_newlines=True,
        )
        data = json.loads(output)
        config = json.loads((ROOT / "platforms.json").read_text())
        self.assertEqual(config["version"], data["version"])
        self.assertEqual(
            [
                "centos7-x86_64",
                "centos7-aarch64",
                "rocky9-x86_64",
                "rocky9-aarch64",
            ],
            data["platforms"],
        )

    def test_invalid_platform_rejected_before_os_or_docker(self):
        for bad in ("unknown-" + platform.machine(), "ubuntu24-x86_64", "nodash"):
            with self.subTest(bad=bad):
                result = subprocess.run(
                    ["bash", str(ROOT / "build.sh"), "--platform", bad],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    universal_newlines=True,
                )
                self.assertNotEqual(0, result.returncode)
                self.assertIn("Unsupported Paimon build platform", result.stderr)

    def test_platforms_json_pins_all_images_by_tag_and_digest_and_valid_sha256s(self):
        config = json.loads((ROOT / "platforms.json").read_text())
        sha256_re = re.compile(r"^[0-9a-f]{64}$")
        image_re = re.compile(r"^[^:@]+:[^:@]+@sha256:[0-9a-f]{64}$")

        self.assertRegex(config["source"]["sha256"], sha256_re)
        self.assertNotIn("fallback_urls", config["source"])

        for distro, plat in config["platforms"].items():
            ref = plat["image"]
            self.assertRegex(ref, image_re, distro)
            self.assertNotIn(":latest@", ref)
            for runtime in plat.get("runtimes", []):
                self.assertIn(runtime, config["platforms"])

        self.assertIn("runtimes", config["platforms"]["centos7"])
        self.assertIn("runtimes", config["platforms"]["rocky9"])
        self.assertNotIn("runtimes", config["platforms"]["ubuntu24"])
        self.assertFalse(config["platforms"]["centos7"]["enable_lumina"])
        self.assertTrue(config["platforms"]["centos7"]["static_libstdcxx"])
        self.assertIsNone(config["platforms"]["centos7"].get("glibcxx_floor"))
        self.assertIsNone(config["platforms"]["centos7"].get("cxxabi_floor"))
        self.assertTrue(config["platforms"]["rocky9"]["enable_lumina"])
        self.assertFalse(config["platforms"]["rocky9"]["static_libstdcxx"])


class BuildPyTest(unittest.TestCase):
    def test_download_verified_rejects_checksum_mismatch_and_cleans_partial(self):
        payload = b"corrupted payload"
        expected = hashlib.sha256(b"real payload").hexdigest()

        class FakeResponse(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.close()

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "archive.tar.gz"
            with patch.object(builder.urllib.request, "urlopen", return_value=FakeResponse(payload)):
                with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                    builder.download_verified("https://example.com/archive.tar.gz", dest, expected)
            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_name(dest.name + ".part").exists())

    def test_fetch_source_extracts_verified_archive_and_rejects_path_traversal(self):
        class FakeResponse(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.close()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                body = b"cmake_minimum_required(VERSION 3.22)\n"
                info = tarfile.TarInfo(name="apache-paimon-cpp-0.4.0-src/CMakeLists.txt")
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
            raw = buf.getvalue()
            cfg = {
                "source": {
                    "filename": "apache-paimon-cpp-0.4.0-src.tgz",
                    "url": "https://example.com/apache-paimon-cpp-0.4.0-src.tgz",
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
            }
            source_dir = root / "src/paimon-cpp"
            with patch.object(builder.urllib.request, "urlopen", return_value=FakeResponse(raw)):
                builder.fetch_source(source_dir, cfg)
            self.assertTrue((source_dir / "CMakeLists.txt").is_file())
            self.assertFalse((root / "src/apache-paimon-cpp-0.4.0-src.tgz").exists())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_tar = root / "bad.tar.gz"
            with tarfile.open(str(bad_tar), "w:gz") as tar:
                body = b"evil"
                info = tarfile.TarInfo(name="../escape.txt")
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
            with self.assertRaisesRegex(RuntimeError, "Unsafe archive member path"):
                builder.safe_extract_tar(bad_tar, root / "extract")

    def test_prepare_build_env_strips_arrow_urls_and_enforces_flags(self):
        raw = {
            "PATH": "/usr/bin",
            "ARROW_ZSTD_URL": "/bad/zstd.tar.gz",
            "ARROW_PARQUET_URL": "/bad/parquet.tar.gz",
            "PAIMON_LUMINA_URL": "/keep/lumina.tar.gz",
            "CFLAGS": "-O2",
        }
        cleaned = builder.prepare_build_env(raw)
        self.assertNotIn("ARROW_ZSTD_URL", cleaned)
        self.assertNotIn("ARROW_PARQUET_URL", cleaned)
        self.assertEqual("/keep/lumina.tar.gz", cleaned["PAIMON_LUMINA_URL"])
        self.assertEqual("3.5", cleaned["CMAKE_POLICY_VERSION_MINIMUM"])
        self.assertIn("-fno-omit-frame-pointer", cleaned["CFLAGS"])
        self.assertIn("-fPIC", cleaned["CFLAGS"])
        self.assertIn("-fno-omit-frame-pointer", cleaned["CXXFLAGS"])
        self.assertIn("-fPIC", cleaned["CXXFLAGS"])

    def test_cmake_configure_args_for_centos7_and_rocky9(self):
        centos_args = builder.cmake_configure_args(
            "/src", "/bld", "/stage", enable_lumina=False, static_libstdcxx=True
        )
        rocky_args = builder.cmake_configure_args(
            "/src", "/bld", "/stage", enable_lumina=True, static_libstdcxx=False,
            generator="Unix Makefiles",
        )
        for required in (
            "-DPAIMON_BUILD_TESTS=OFF",
            "-DPAIMON_BUILD_BENCHMARKS=OFF",
            "-DPAIMON_BUILD_SHARED=ON",
            "-DPAIMON_BUILD_STATIC=OFF",
            "-DPAIMON_ENABLE_ORC=ON",
            "-DPAIMON_ENABLE_AVRO=ON",
            "-DPAIMON_DEPENDENCY_SOURCE=BUNDLED",
            "-DPAIMON_USE_CXX11_ABI=ON",
            "-DCMAKE_INSTALL_RPATH=$ORIGIN",
            "-DLIBUNWIND_LIBRARY=LIBUNWIND_LIBRARY-NOTFOUND",
            "-DPAIMON_CXXFLAGS=-fno-omit-frame-pointer",
        ):
            self.assertIn(required, centos_args)
            self.assertIn(required, rocky_args)
        self.assertIn("Ninja", centos_args)
        self.assertIn("Unix Makefiles", rocky_args)
        self.assertIn("-DPAIMON_ENABLE_LUMINA=OFF", centos_args)
        self.assertIn("-DPAIMON_ENABLE_LUMINA=ON", rocky_args)
        self.assertIn(
            "-DCMAKE_SHARED_LINKER_FLAGS=-static-libstdc++ -static-libgcc",
            centos_args,
        )
        self.assertNotIn(
            "-DCMAKE_SHARED_LINKER_FLAGS=-static-libstdc++ -static-libgcc",
            rocky_args,
        )

    def test_install_preserves_unowned_prefix_and_restores_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage, prefix = root / "stage", root / "installed"
            stage.mkdir()
            prefix.mkdir()
            (prefix / "unrelated").write_text("keep")
            with self.assertRaisesRegex(RuntimeError, "non-Paimon"):
                builder.install(stage, prefix)
            self.assertEqual("keep", (prefix / "unrelated").read_text())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage, prefix = root / "missing-stage", root / "installed"
            (prefix / "share/paimon").mkdir(parents=True)
            (prefix / "share/paimon/manifest.json").write_text("previous")
            with self.assertRaises(FileNotFoundError):
                builder.install(stage, prefix)
            self.assertEqual("previous", (prefix / "share/paimon/manifest.json").read_text())

    def test_build_stages_strips_and_normalizes_permissions_under_restrictive_umask(self):
        for has_ninja, expected_gen in ((True, "Ninja"), (False, "Unix Makefiles")):
            with self.subTest(has_ninja=has_ninja), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source_dir = root / "src"
                source_dir.mkdir()
                (source_dir / "CMakeLists.txt").write_text("project(paimon)\n")
                (source_dir / "LICENSE").write_text("Apache-2.0\n")
                (source_dir / "NOTICE").write_text("Apache Paimon C++\n")
                (source_dir / "licenses").mkdir()
                (source_dir / "licenses/LICENSE-xxhash.txt").write_text("BSD\n")

                prefix = root / "nested/out/paimon-cpp"
                build_dir = root / "build"
                args = SimpleNamespace(
                    config=ROOT / "platforms.json",
                    source_dir=source_dir,
                    build_dir=build_dir,
                    prefix=prefix,
                    build_os="rocky9",
                    jobs=2,
                )
                stripped_calls = []
                seen_generators = []

                def fake_which(name, path=None):
                    if name == "ninja":
                        return "/usr/bin/ninja" if has_ninja else None
                    if name == "strip":
                        return "/usr/bin/strip"
                    return "/usr/bin/" + name

                def fake_run(cmd, env=None, check=False):
                    self.assertTrue(check)
                    if cmd[0] == "cmake" and "-G" in cmd:
                        seen_generators.append(cmd[cmd.index("-G") + 1])
                    elif cmd[0] == "cmake" and "--build" in cmd:
                        lumina_ep_src = build_dir / "lumina_ep-prefix/src/lumina_ep"
                        lumina_ep_src.mkdir(parents=True, exist_ok=True)
                        (lumina_ep_src / "LICENSE.txt").write_text("Apache-2.0\n")
                        (lumina_ep_src / "NOTICE.txt").write_text("Lumina\n")
                    elif cmd[0] == "cmake" and "--install" in cmd:
                        stage_dir = Path(cmd[cmd.index("--prefix") + 1])
                        (stage_dir / "lib").mkdir(parents=True, exist_ok=True)
                        (stage_dir / "include/paimon").mkdir(parents=True, exist_ok=True)
                        (stage_dir / "include/paimon/api.h").write_text("// api\n")
                        for lib in checker.expected_libraries(enable_lumina=True):
                            (stage_dir / "lib" / lib).write_bytes(b"ELF")
                    elif cmd[0].endswith("strip"):
                        self.assertEqual("--strip-debug", cmd[1])
                        stripped_calls.append(Path(cmd[2]).name)

                with patch.object(builder.platform, "system", return_value="Linux"), \
                        patch.object(builder.platform, "machine", return_value="x86_64"), \
                        patch.object(builder.shutil, "which", side_effect=fake_which), \
                        patch.object(builder.subprocess, "run", side_effect=fake_run), \
                        patch.object(builder.subprocess, "check_output", return_value="g++ 11.4.1\n"), \
                        restrictive_umask():
                    builder.build(args)

                self.assertEqual([expected_gen], seen_generators)
                self.assertEqual(sorted(checker.expected_libraries(True)), sorted(stripped_calls))
                self.assertEqual(0o755, prefix.stat().st_mode & 0o777)
                self.assertEqual(0o755, (prefix / "lib/libpaimon.so").stat().st_mode & 0o777)
                self.assertEqual(0o644, (prefix / "include/paimon/api.h").stat().st_mode & 0o777)
                self.assertEqual(0o644, (prefix / "share/paimon/LICENSE").stat().st_mode & 0o777)
                self.assertTrue((prefix / "share/paimon/licenses/lumina/LICENSE.txt").is_file())
                self.assertTrue((prefix / "share/paimon/licenses/lumina/NOTICE.txt").is_file())
                manifest = json.loads((prefix / "share/paimon/manifest.json").read_text())
                self.assertEqual("rocky9", manifest["build_os"])
                self.assertTrue(manifest["enable_lumina"])
                self.assertEqual([], list(prefix.parent.glob(".paimon-install-*")))


class CheckPackageTest(unittest.TestCase):
    def test_valid_centos7_and_rocky9_packages_pass(self):
        cases = [
            ("centos7", False, True, "2.17", None, None),
            ("rocky9", True, False, "2.34", "3.4.29", "1.3.13"),
        ]
        for build_os, enable_lumina, static_libstdcxx, glibc, glibcxx, cxxabi in cases:
            with self.subTest(build_os=build_os), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _create_fake_package(root, enable_lumina)
                responses = _mock_elf_outputs(
                    enable_lumina,
                    static_libstdcxx=static_libstdcxx,
                    glibc=glibc,
                    glibcxx=glibcxx,
                    cxxabi=cxxabi,
                )
                with patch.object(checker.subprocess, "check_output", side_effect=responses):
                    checker.check(root, build_os)
                manifest = json.loads((root / "share/paimon/manifest.json").read_text())
                self.assertEqual(build_os, manifest["build_os"])
                self.assertEqual(static_libstdcxx, manifest["static_libstdcxx"])
                self.assertEqual(glibc, manifest["max_glibc"])
                self.assertEqual(glibcxx, manifest["max_glibcxx"])
                self.assertEqual(cxxabi, manifest["max_cxxabi"])

    def test_rejects_glibc_glibcxx_and_cxxabi_floor_violations(self):
        cases = [
            ("centos7", False, True, "2.18", None, None, "GLIBC_2.18"),
            ("centos7", False, True, "2.17", "3.4.19", None, "GLIBCXX_3.4.19"),
            ("centos7", False, True, "2.17", None, "1.3.7", "CXXABI_1.3.7"),
            ("rocky9", True, False, "2.35", "3.4.29", "1.3.13", "GLIBC_2.35"),
            ("rocky9", True, False, "2.34", "3.4.30", "1.3.13", "GLIBCXX_3.4.30"),
            ("rocky9", True, False, "2.34", "3.4.29", "1.3.14", "CXXABI_1.3.14"),
        ]
        for build_os, enable_lumina, static_libstdcxx, glibc, glibcxx, cxxabi, expected_err in cases:
            with self.subTest(build_os=build_os, expected_err=expected_err), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _create_fake_package(root, enable_lumina)
                responses = _mock_elf_outputs(
                    enable_lumina,
                    static_libstdcxx=static_libstdcxx,
                    glibc=glibc,
                    glibcxx=glibcxx,
                    cxxabi=cxxabi,
                )
                with patch.object(checker.subprocess, "check_output", side_effect=responses):
                    with self.assertRaisesRegex(RuntimeError, expected_err):
                        checker.check(root, build_os)

    def test_rejects_unexpected_needed_build_rpath_leaked_symbol_and_static_lib(self):
        # 1. Unexpected DT_NEEDED (e.g. libunwind.so.8)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_fake_package(root, False)
            responses = _mock_elf_outputs(
                False,
                static_libstdcxx=True,
                glibcxx=None,
                cxxabi=None,
                override_by_lib={
                    "libpaimon.so": {
                        "dynamic": "(NEEDED) Shared library: [libunwind.so.8]\n"
                                   "(NEEDED) Shared library: [libc.so.6]\n"
                                   "(RUNPATH) Library runpath: [$ORIGIN]\n"
                    }
                },
            )
            with patch.object(checker.subprocess, "check_output", side_effect=responses):
                with self.assertRaisesRegex(RuntimeError, "libunwind.so.8"):
                    checker.check(root, "centos7")

        # 1b. Dynamic libstdc++.so.6 rejected on centos7 (static_libstdcxx=true)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_fake_package(root, False)
            responses = _mock_elf_outputs(
                False,
                static_libstdcxx=False,
                glibcxx=None,
                cxxabi=None,
            )
            with patch.object(checker.subprocess, "check_output", side_effect=responses):
                with self.assertRaisesRegex(RuntimeError, r"libstdc\+\+\.so\.6"):
                    checker.check(root, "centos7")

        # 2. Non-relocatable RUNPATH pointing at build directory
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_fake_package(root, False)
            responses = _mock_elf_outputs(
                False,
                static_libstdcxx=True,
                glibcxx=None,
                cxxabi=None,
                override_by_lib={
                    "libpaimon_orc_file_format.so": {
                        "dynamic": "(NEEDED) Shared library: [libpaimon.so]\n"
                                   "(RUNPATH) Library runpath: [/work/build/release]\n"
                    }
                },
            )
            with patch.object(checker.subprocess, "check_output", side_effect=responses):
                with self.assertRaisesRegex(RuntimeError, "non-relocatable RPATH/RUNPATH"):
                    checker.check(root, "centos7")

        # 3. Leaked third-party symbol (e.g. arrow::Status)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_fake_package(root, False)
            responses = _mock_elf_outputs(
                False,
                static_libstdcxx=True,
                glibcxx=None,
                cxxabi=None,
                override_by_lib={
                    "libpaimon.so": {
                        "symbols": "0000000000001000 T _ZN6paimon6Status2OKEv\n"
                                   "0000000000002000 T _ZN5arrow6Status2OKEv\n"
                    }
                },
            )
            with patch.object(checker.subprocess, "check_output", side_effect=responses):
                with self.assertRaisesRegex(RuntimeError, "leaked non-paimon"):
                    checker.check(root, "centos7")

        # 3b. Missing C++11 ABI (NSt7__cxx11) symbols in libpaimon.so (legacy COW std::string ABI)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_fake_package(root, False)
            responses = _mock_elf_outputs(
                False,
                static_libstdcxx=True,
                glibcxx=None,
                cxxabi=None,
                override_by_lib={
                    "libpaimon.so": {
                        "symbols": "0000000000001000 T _ZN6paimon6Status2OKEv\n"
                                   "0000000000001200 T _ZN6paimon17FileSystemFactory3GetERKSsS1_RKSt3mapISsSsSt4lessISsESaISt4pairIKSsSsEEE\n"
                    }
                },
            )
            with patch.object(checker.subprocess, "check_output", side_effect=responses):
                with self.assertRaisesRegex(RuntimeError, "NSt7__cxx11"):
                    checker.check(root, "centos7")

        # 4. Unexpected static archive in lib/
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_fake_package(root, False, extra_files={"lib/libpaimon.a": b"!<arch>\n"})
            with self.assertRaisesRegex(RuntimeError, "static archives"):
                checker.check(root, "centos7")

        # 5. Hardcoded build or toolchain path in installed CMake config
        for bad_cmake in (
            'set(FOO "/work/build/lib")\n',
            'set(FOO "/opt/rh/gcc-toolset-10/root/usr/lib64")\n',
        ):
            with self.subTest(bad_cmake=bad_cmake), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _create_fake_package(root, False, cmake_content=bad_cmake)
                with self.assertRaisesRegex(RuntimeError, "Non-relocatable build path"):
                    checker.check(root, "centos7")

        # 6. Lumina mistakenly present in centos7 package
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_fake_package(root, True)
            with self.assertRaisesRegex(RuntimeError, "Shared library mismatch"):
                checker.check(root, "centos7")


if __name__ == "__main__":
    unittest.main()
