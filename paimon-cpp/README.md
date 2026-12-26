# Apache Paimon C++ (`paimon-cpp`)

Prebuilt [Apache Paimon C++](https://github.com/apache/paimon-cpp) shared
libraries, headers, and relocatable CMake configs for the StarRocks BE Paimon
native connector (`libstarrocks_paimon.so`).

## Upstream source, version, and license

- **Upstream repository**: https://github.com/apache/paimon-cpp
- **Upstream release**: Apache Paimon C++ `0.4.0`
  (`apache-paimon-cpp-0.4.0-src.tgz`, tag `v0.4.0`)
- **Single version declaration**: [`platforms.json`](platforms.json) (`version`
  field). Release tags follow `paimon-cpp-<version>` (for example
  `paimon-cpp-0.4.0`).
- **License**: Apache License 2.0. Every release archive includes upstream
  `LICENSE`, `NOTICE`, and `licenses/` under `paimon-cpp/share/paimon/`. The
  `rocky9` packages also bundle Lumina's `LICENSE.txt` and `NOTICE.txt` under
  `paimon-cpp/share/paimon/licenses/lumina/` (Lumina is Apache-2.0 licensed,
  Copyright 2025-present Alibaba Inc.).

## Build profile

The CMake profile matches StarRocks' `thirdparty/build-thirdparty.sh`
(`build_paimon_cpp`) feature set:

- Shared libraries only (`PAIMON_BUILD_SHARED=ON`, `PAIMON_BUILD_STATIC=OFF`),
  C++11 ABI (`PAIMON_USE_CXX11_ABI=ON`), `-fno-omit-frame-pointer`, `-fPIC`,
  and `CMAKE_INSTALL_RPATH=$ORIGIN`.
- Enabled formats: built-in Parquet and Blob, plus ORC (`PAIMON_ENABLE_ORC=ON`)
  and Avro (`PAIMON_ENABLE_AVRO=ON`), file/global indexes, and local FS.
- All other optional formats/filesystems/indexes are disabled (`MOSAIC`,
  `LANCE`, `VORTEX`, `JINDO`, `OSS`, `S3`, `LUCENE`, `FULL_TEXT`, `REST`).
- Bundled third-party dependencies (`PAIMON_DEPENDENCY_SOURCE=BUNDLED`) are
  linked statically into `libpaimon*.so` with hidden visibility and
  `src/paimon/symbols.map` (`-Wl,--exclude-libs,ALL -Wl,-Bsymbolic`).
  `LIBUNWIND_LIBRARY=LIBUNWIND_LIBRARY-NOTFOUND` prevents `glog` from
  opportunistically linking host `libunwind.so`.
- Upstream tests and benchmarks are disabled (`PAIMON_BUILD_TESTS=OFF`,
  `PAIMON_BUILD_BENCHMARKS=OFF`); packaging unit tests, ELF ABI/symbol checks,
  and clean-container `dlopen` checks run on every build.
- Debug sections are stripped (`strip --strip-debug`) to keep release archives
  compact while retaining dynamic symbols and frame pointers.

## Supported platforms and ABI floors

| Build OS | Architectures | Pinned GCC | Lumina vector index | Max `GLIBC` | Max `GLIBCXX` | Max `CXXABI` | Runtime checks |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `centos7` | `x86_64`, `aarch64` | `10.2.1` | Disabled (`PAIMON_ENABLE_LUMINA=OFF`) | `2.17` | `3.4.19` | `1.3.7` | `centos7`, `rocky9`, `ubuntu24` |
| `rocky9` | `x86_64`, `aarch64` | `11.5.0` | Enabled (`PAIMON_ENABLE_LUMINA=ON`, bundles `liblumina.so` 0.4.0) | `2.34` | `3.4.29` | `1.3.13` | `rocky9`, `ubuntu24` |

### Why two build distributions (`centos7` and `rocky9`)

- Upstream prebuilt `liblumina.so` (`lumina_release-0.4.0.tar.gz`) requires
  `GLIBC_2.29`, `GLIBCXX_3.4.28`, and `CXXABI_1.3.11`, so it cannot load on
  CentOS 7 (`glibc 2.17`, `GLIBCXX_3.4.19`).
- The **`centos7`** builds omit Lumina and compile inside official
  `quay.io/pypa/manylinux2014_{x86_64,aarch64}` (`devtoolset-10` GCC 10.2.1 with
  `libstdc++_nonshared.a`), producing a portable package that runs on CentOS 7,
  Rocky Linux 9, Ubuntu 22.04, and Ubuntu 24.04.
- The **`rocky9`** builds enable Lumina and compile inside official
  `rockylinux/rockylinux:9.7` using Rocky 9's native distro GCC `11.5.0`
  (`/usr/bin/gcc`, `/usr/bin/g++`, version-pinned and enforced in `Dockerfile`)
  rather than `starrocks/toolchains-rocky9` (whose GCC 14.3 stamps `GLIBCXX_3.4.32`). This
  keeps `GLIBC <= 2.34` and `GLIBCXX <= 3.4.29`, so one `rocky9` binary runs
  across Rocky Linux 9, Ubuntu 22.04, and Ubuntu 24.04.

## Build and release

Run natively on Linux `x86_64` or `aarch64` from any working directory:

```bash
./paimon-cpp/build.sh --platform rocky9-x86_64 --output /absolute/output/path
```

Select `centos7` or `rocky9` with the native `x86_64` or `aarch64` suffix
(or pass `PACKAGE_PLATFORM`). Optional `--cache-dir DIR` reuses Docker Buildx
layers. Docker with Buildx and Python 3 are the only host prerequisites.

Release assets published per `paimon-cpp-<version>` tag (each paired with a
`.sha256` file):

- `paimon-cpp-<version>-centos7-x86_64.tar.gz`
- `paimon-cpp-<version>-centos7-aarch64.tar.gz`
- `paimon-cpp-<version>-rocky9-x86_64.tar.gz`
- `paimon-cpp-<version>-rocky9-aarch64.tar.gz`

## Archive layout

Each archive unpacks into a single top-level directory `paimon-cpp/`:

```
paimon-cpp/
+-- include/paimon/...             Public C++ headers
+-- lib/
|   +-- libpaimon.so               Core Paimon C++ library
|   +-- libpaimon_file_index.so
|   +-- libpaimon_global_index.so
|   +-- libpaimon_local_file_system.so
|   +-- libpaimon_blob_file_format.so
|   +-- libpaimon_orc_file_format.so
|   +-- libpaimon_parquet_file_format.so
|   +-- libpaimon_avro_file_format.so
|   +-- libpaimon_lumina_index.so  (rocky9 only)
|   +-- liblumina.so               (rocky9 only)
|   +-- cmake/Paimon/              Relocatable CMake config & targets
+-- share/paimon/
    +-- LICENSE
    +-- NOTICE
    +-- licenses/                  Upstream third-party licenses (+ lumina/ on rocky9)
    +-- manifest.json              Build metadata, SHA-256s, ELF floors & NEEDED
```

## Shared library `NEEDED` entries and ABI notes for StarRocks

Beyond standard glibc (`libc.so.6`, `libm.so.6`, `libpthread.so.0`, `libdl.so.2`,
`librt.so.1`), `libgcc_s.so.1`, and the dynamic linker (`ld-linux-*`), the
shared libraries declare the following `NEEDED` entries:

- **`libstdc++.so.6`**: `libpaimon*.so` exposes a C++17 STL public API
  (`std::string`, `std::vector`, `std::shared_ptr`, etc.) with
  `_GLIBCXX_USE_CXX11_ABI=1` consumed by StarRocks' `libstarrocks_paimon.so`
  shim, and prebuilt `liblumina.so` also links `libstdc++.so.6` dynamically.
  Keeping `libstdc++.so.6` dynamic (while capping symbol versions at
  `GLIBCXX_3.4.19` on `centos7` and `GLIBCXX_3.4.29` on `rocky9`) ensures
  proper RTTI/exception interoperability and cross-distro portability.
- **Sibling libraries via `RUNPATH=$ORIGIN`**: Plugin libraries
  (`libpaimon_*.so`) depend on `libpaimon.so` (plus `libpaimon_file_index.so`
  for `libpaimon_global_index.so`, and `liblumina.so` for
  `libpaimon_lumina_index.so`). `RUNPATH=$ORIGIN` resolves all sibling `.so`
  files from the same directory without requiring `LD_LIBRARY_PATH`.

### StarRocks consumer notes

- StarRocks BE loads Paimon through `libstarrocks_paimon.so` (`dlopen`),
  which links `libpaimon.so` and its plugin `.so` files with
  `--no-as-needed` and `-Wl,-rpath,$ORIGIN`.
- Never `dlclose()` loaded `libpaimon*.so` libraries: plugins register into
  `libpaimon`'s global `FactoryCreator` singleton on load, and reloading after
  `dlclose` aborts on duplicate registration.
- On `centos7` packages (`libpaimon_lumina_index.so` absent), StarRocks'
  `be/cmake_modules/ThirdParty.cmake` should treat `paimon_lumina_index` as
  optional when linking `libstarrocks_paimon.so`; at runtime,
  `GlobalIndexerFactory::Get("lumina", ...)` returns `nullptr` and
  `PaimonGlobalIndexScanner` already reports `Status::NotSupported`.
