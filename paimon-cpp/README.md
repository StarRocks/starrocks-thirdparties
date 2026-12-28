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

| Build OS | Architectures | Pinned GCC | Lumina vector index | C++ / GCC runtime | Max `GLIBC` | Max `GLIBCXX` | Max `CXXABI` | Runtime checks |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `centos7` | `x86_64`, `aarch64` | `14.3.0` | Disabled (`PAIMON_ENABLE_LUMINA=OFF`) | Dynamic (`libstdc++.so.6`, `libgcc_s.so.1`) | `2.17` | `3.4.33` | `1.3.15` | `centos7` (paired `cxx-runtime`) |
| `rocky9` | `x86_64`, `aarch64` | `11.5.0` | Enabled (`PAIMON_ENABLE_LUMINA=ON`, bundles `liblumina.so` 0.4.0) | Dynamic (`libstdc++.so.6`, `libgcc_s.so.1`) | `2.34` | `3.4.29` | `1.3.13` | `rocky9`, `ubuntu24` |

### Why two build distributions (`centos7` and `rocky9`)

- Upstream prebuilt `liblumina.so` (`lumina_release-0.4.0.tar.gz`) requires
  `GLIBC_2.29`, `GLIBCXX_3.4.28`, and `CXXABI_1.3.11`, so it cannot load on
  CentOS 7 (`glibc 2.17`).
- The **`centos7`** builds are targeted specifically at CentOS 7 (`glibc 2.17`).
  They omit Lumina and compile inside `starrocks/toolchains-centos7` (StarRocks'
  source-built GNU GCC `14.3.0`, which enables the C++11 dual ABI
  `_GLIBCXX_USE_CXX11_ABI=1`, unlike Red Hat `devtoolset` toolchains that
  forcibly disable `_GLIBCXX_USE_DUAL_ABI` and produce legacy `std::string`
  symbols incompatible with StarRocks BE), paired with pinned
  `devtoolset-11-binutils` (`2.36.1-1.el7.2`, installed uniformly on both
  `x86_64` and `aarch64` because CentOS 7's base `as` 2.30 / `ld` 2.27 predates
  x86 `WAITPKG` `tpause` emitted by GCC 14 for bundled oneTBB). Each
  `libpaimon*.so` links `libstdc++.so.6` and `libgcc_s.so.1` dynamically so
  cross-DSO C++ exceptions (such as `std::bad_alloc` thrown by StarRocks'
  `WriteNativePool` and unwinding through `libpaimon*.so`) share a single C++
  exception/unwind runtime with the host rather than aborting inside an
  uninitialized static unwinder copy. Because CentOS 7's stock
  `/lib64/libstdc++.so.6` (`GLIBCXX_3.4.19`) lacks C++11 symbols, StarRocks BE's
  CentOS 7 packaging bundles the matching `starrocks/toolchains-centos7`
  `libstdc++.so.6` and `libgcc_s.so.1` under `be/lib/cxx-runtime` on
  `LD_LIBRARY_PATH` at BE startup.
- The **`rocky9`** builds enable Lumina and compile inside official
  `rockylinux/rockylinux:9.7` using Rocky 9's native distro GCC `11.5.0`
  (`/usr/bin/gcc`, `/usr/bin/g++`, version-pinned and enforced in `Dockerfile`)
  rather than `starrocks/toolchains-rocky9` (whose GCC 14.3 stamps `GLIBCXX_3.4.32`). This
  keeps `GLIBC <= 2.34` and `GLIBCXX <= 3.4.29`, so one `rocky9` binary runs
  across Rocky Linux 9, Ubuntu 22.04, and Ubuntu 24.04 without bundled C++
  runtime libraries.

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
`librt.so.1`) and the dynamic linker (`ld-linux-*`), the shared libraries
declare the following `NEEDED` entries:

- **`libstdc++.so.6` and `libgcc_s.so.1` (dynamically linked on both `centos7`
  and `rocky9`)**:
  - **Why dynamic instead of `-static-libstdc++ -static-libgcc`**: StarRocks BE
    relies on C++ exceptions crossing `libpaimon*.so` boundaries (for example,
    `WriteNativePool` throws `std::bad_alloc` at the write memory limit and
    catches it around `Write` or inside `ArrowMemPoolAdaptor`). Linking
    `-static-libstdc++ -static-libgcc` with hidden symbols embeds a separate,
    uninitialized `libgcc_eh` unwinder and `eh_globals` copy into each
    `libpaimon*.so`, causing cross-DSO exception unwinding to `abort()`.
    Keeping `libstdc++.so.6` and `libgcc_s.so.1` dynamic lets
    `libstarrocks_paimon.so`, `libpaimon*.so`, and `starrocks_be` (via
    `-rdynamic`) share one C++ exception/unwind runtime.
  - **`centos7` (`GLIBC <= 2.17`, `GLIBCXX <= 3.4.33`, `CXXABI <= 1.3.15`)**:
    Built with `starrocks/toolchains-centos7` (GCC `14.3.0`) so `libpaimon.so`
    exports C++11 `NSt7__cxx11` symbols matching StarRocks BE. On CentOS 7
    hosts, StarRocks BE bundles the matching toolchain `libstdc++.so.6` and
    `libgcc_s.so.1` under `be/lib/cxx-runtime` and prepends it to
    `LD_LIBRARY_PATH` before JNI/native readers load. `build.sh` mirrors this
    during the `centos7` `dlopen_check` by staging only those two libraries in
    `/tmp/cxx-runtime`.
  - **`rocky9` (`GLIBC <= 2.34`, `GLIBCXX <= 3.4.29`, `CXXABI <= 1.3.13`)**:
    Built with Rocky 9's native GCC `11.5.0` and bundles prebuilt
    `liblumina.so` (`GLIBCXX_3.4.28`). Runs directly against stock distro
    `libstdc++.so.6` / `libgcc_s.so.1` on Rocky Linux 9, Ubuntu 22.04, and
    Ubuntu 24.04 with `LD_LIBRARY_PATH` unset.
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
  optional when linking `libstarrocks_paimon.so`, and CentOS 7 BE deployments
  must provide the matching `starrocks/toolchains-centos7` `libstdc++.so.6` and
  `libgcc_s.so.1` on `LD_LIBRARY_PATH` at BE startup (e.g. `be/lib/cxx-runtime`
  ahead of JNI/native loading). At runtime without Lumina,
  `GlobalIndexerFactory::Get("lumina", ...)` returns `nullptr` and
  `PaimonGlobalIndexScanner` already reports `Status::NotSupported`.
