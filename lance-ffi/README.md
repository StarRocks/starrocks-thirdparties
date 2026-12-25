# Lance FFI

Rust SDK wrapper with a C ABI for the StarRocks Lance connector. Arrow C Data
Interface batches let StarRocks read Lance datasets without embedding a JVM or
compiling Rust inside its own build.

Imported from https://github.com/beinan/starrocks-lance-ffi at commit
`f735a1904903ffdf1ce3dd197903d024ca40578a`. The implementation originally came
from StarRocks/starrocks#80977 at `2aeed88165dc13a8b0fbbf1b2e75d7c0545bfa60`.
The wrapper and Lance SDK are Apache-2.0 licensed. `LICENSE.txt` covers the
wrapper; `licenses/` retains Lance v12.0.0's LICENSE and upstream generated
third-party license inventory (upstream has no NOTICE file at this tag).
All are included under `share/lance/` in every archive.

## Build and release

Run `./lance-ffi/build.sh --platform ubuntu24-x86_64 --output /absolute/output/path`
from any directory. Select `centos7`, `rocky9` or `ubuntu24` with the native
`x86_64` / `aarch64` suffix. CI passes the same selection in `PACKAGE_PLATFORM`;
without either selection, the entrypoint defaults to Rocky9.
Docker with Buildx and Python 3 are the only host prerequisites. The entrypoint
builds, runs the Rust regressions and packaging tests, checks ELF compatibility,
and reads a real dataset through a C++ consumer on the selected runtime images.
A failed test prevents packaging. Optional `--cache-dir DIR` reuses Docker layers;
a clean build follows exactly the same validation path.

`Cargo.toml` is the single wrapper version declaration. `Cargo.lock` pins the
Lance 12.0.0 / Arrow 58.3.0 dependency graph and is always consumed with `--locked`.
The Rust 1.96.1 toolchain and StarRocks build/runtime images are digest-pinned in
`Dockerfile` / `platforms.json`; protoc is checksum-pinned in `ci-protoc.py`.
Version 0.1.5 adds `sr_lance_reader_open_with_reader_options` and
`sr_lance_take_rows`. Check `SR_LANCE_HAS_READER_OPTIONS` and
`SR_LANCE_HAS_TAKE_ROWS` respectively. Previous open functions retain their ABI.
Version 0.1.4 added `sr_lance_reader_open_with_options` and the header feature
macro `SR_LANCE_HAS_SCAN_OPTIONS`. Both older open functions remain available.
Version 0.1.3 added `sr_lance_reader_open_fragments` and the header feature macro
`SR_LANCE_HAS_FRAGMENT_SCAN`. All five existing C entry points remain available.
The wrapper uses the upstream Lance SDK without patches. Version 0.1.2 restored
explicit Ubuntu24 assets and added CentOS7 build targets.

| Build OS | Architectures | Maximum required glibc | Runtime checks |
| --- | --- | --- | --- |
| CentOS 7 | x86_64, aarch64 | 2.17 | CentOS 7, Rocky9, Ubuntu24 |
| Rocky Linux 9 | x86_64, aarch64 | 2.34 | Rocky9, Ubuntu24 |
| Ubuntu 24.04 | x86_64, aarch64 | 2.39 | Ubuntu24 |

`platforms.json` is the single source for the CI platform list, pinned images,
glibc floors and runtime checks. `PACKAGE_PLATFORM` actually selects the Docker
build environment, package filename and manifest. Each native build must pass
its Rust tests, ELF checks and C++ reads before any release is published.
CentOS7 uses the existing `main-20260707` StarRocks toolchain image; Python build
helpers support its Python 3.6 runtime. CC/CXX and Cargo linkers explicitly use
the image's GCC rather than the old system `cc`. CentOS7 links Rust code with
Rust 1.96.1's bundled LLD: its old system ld rejects the version script when
bundled dependency symbols are hidden. A small dependency-export regression
checks that combination before building the SDK. No toolchain is rebuilt from source.

Prefer the lower-glibc packages when one archive must run across distributions.
Ubuntu24 packages require glibc 2.39 and must not be used on Rocky9 or Ubuntu22.
The ELF check rejects requirements above the selected floor, any RPATH/RUNPATH,
and unexpected exported symbols. Only system glibc libraries, `libgcc_s` and
the ELF loader are allowed; no extra C++/SSL/shared Arrow runtime is required.
Native code uses frame pointers and PIC. Dependency archive symbols are hidden.

After merging, maintainers push `lance-ffi-<version>` on a commit reachable from
`main`. CI builds and tests that tag, then publishes each of these for both
`x86_64` and `aarch64`, with a matching `.sha256` file:

- `lance-ffi-<version>-centos7-<arch>.tar.gz`
- `lance-ffi-<version>-rocky9-<arch>.tar.gz`
- `lance-ffi-<version>-ubuntu24-<arch>.tar.gz`

Each archive has one root directory, `lance/`, with `lib/libstarrocks_lance.so`,
`include/lance_rs_ffi.h`, relocatable `lib/cmake/StarRocksLance/` configs, a
source/toolchain/hash manifest and a small integration-test dataset. StarRocks
pins release URLs and SHA-256 values only after the release exists. The CMake
package exposes the `lance_rust` target and `StarRocksLance_TEST_DATASET` fixture.
PR builds upload validation artifacts but never publish releases. Existing
referenced releases are immutable; never replace the earlier staging artifacts.

## Ownership and query semantics

- Strings, property arrays and fragment IDs are borrowed only during open.
- The caller owns a successful reader handle; calls on one handle cannot overlap.
- Each successful `sr_lance_reader_next` transfers Arrow release callbacks to C++.
  Imported buffers can outlive the reader. EOF, pending and errors transfer no buffers.
- The cancellation callback is borrowed during open and called on the calling
  thread. Next polls return within 100 ms while I/O is pending so C++ can check
  query cancellation. Open polls the same cancellation callback every 100 ms
  while pending and respects the BE query timeout through that callback.
- Rust unwinds are caught at fallible FFI boundaries. SDK error strings are not
  returned because they may contain credentials or signed URLs.
- By default each reader opens its own session and object store.
  The bounded Tokio runtime is shared. Readahead is limited to one batch and
  one fragment. Rust uses a private allocator to avoid BE thread-local allocator
  accounting across Tokio workers. Exported Arrow buffers are charged to the BE
  instance memory tracker until released. SDK-internal caches and temporary I/O
  allocations remain outside the query tracker; this is not a hard memory limit.
- `sr_lance_reader_open` reads the full dataset. Version zero resolves the latest
  snapshot once. Use the version captured with the schema for all readers in a query.
- `sr_lance_reader_open_fragments` reads a nonempty array of distinct fragment IDs
  at a positive version. StarRocks assigns disjoint ID sets from that snapshot to
  workers. For example, two workers can open IDs `[0, 2]` and `[1, 3]` at version 7.
  Each reader resolves its IDs against the pinned manifest, including deletion
  files, and passes the selected fragments to the SDK's `Scanner::with_fragments`.
  IDs need not be consecutive. An empty list, version zero, duplicate ID or ID
  missing from the selected snapshot fails the open with `SR_LANCE_ERROR`.
  A failed split must never be retried as a full scan.
- Initialize `SrLanceScanOptions` to zero and set `struct_size` to its size in
  bytes. The options entry point requires a positive version. Leave fragment
  IDs null and their count zero to scan a whole snapshot.
- StarRocks must recheck ordinary filters. If filtered stream creation fails,
  the wrapper retries once with the same version, fragments and projection
  without the filter. A read error after streaming starts remains fatal.
  Only the extended reader entry point can request an explicit row limit.
- A vector query selects index segment UUIDs instead of fragment IDs. Provide
  a finite float32 query vector, positive candidate count and distance metric.
  The caller verifies index coverage, assigns disjoint segments and ranks the
  projected candidates globally. Vector filters cannot be silently dropped.
- Optional cache callbacks serve single ranges up to 8 MiB in immutable Lance
  data files. Opaque binary keys include dataset, snapshot, storage options,
  object and range. Return true only after filling the whole buffer. A miss
  reads the original store. Leave `write` null to disable population.
  Callbacks must be thread-safe and must never throw. Retain and release
  manage the context independently of reader close, including after cancellation.

### Reader options and deferred columns

Zero-initialize `SrLanceReaderOptions`, then set both `struct_size` and
`scan.struct_size` to the corresponding structure sizes. Use a positive
snapshot version. The embedded scan has the same projection and fragment
contract as in 0.1.4.

- Leave `limit` zero if any residual or runtime filter can remove rows.
  A positive limit applies after a successful SDK filter and cannot be
  combined with vector search. Filter errors fail a limited scan.
- Set both dataset cache capacity and TTL to positive values to opt into
  process-local reuse. Use a consistent policy across all readers on the
  same worker. Keys cover the exact URI, version and normalized storage
  options including credentials. Expiry is measured from the initial load
  attempt and checked on access. Use a TTL below version retention and avoid
  replacing a dataset in place with another dataset using the same version.
  Outstanding readers survive eviction. Concurrent opens of the same slot
  share one load. Each scan gets a fresh scanner and its own range callbacks.
  The optional status reports a bypass, load, hit or wait at open time.
- To fetch deferred columns, project `_rowid` during the first scan and pass
  those unsigned 64-bit IDs to `sr_lance_take_rows` with the original URI and
  version. The caller owns both returned Arrow release callbacks. A short
  result fails the lookup. The lookup opens its own session.

Rust tests create real multi-fragment datasets and exercise the public ABI,
disjoint reads across appends, deletion files, snapshot stability, projection,
nulls, buffer ownership, cancellation and errors.
The thirdparty builder also generates a local fixture used by
`connector_lance_test` to exercise Rust through C++ and StarRocks column conversion.

## Reference implementation and attribution

The FFI contract also references
[`lance-format/lance-c`](https://github.com/lance-format/lance-c/blob/2089f6ffc7a138f52ac90c0592fdd3e85727d57d/include/lance/lance.h):
opaque reader handles, Arrow C Data Interface outputs with caller-owned outer
structures and release callbacks, and explicit close/free functions. A reader
must be closed exactly once; exported batches can outlive it. Callbacks must
return normally without throwing across the C ABI.

This wrapper retains length-delimited inputs, per-call sanitized errors and
bounded polling for StarRocks cancellation instead of adopting lance-c's full
dataset/scanner API or thread-local error channel. Function names, return codes
and signatures are not ABI-compatible with lance-c. DataCache callbacks remain
a separate integration task.

The native reader framework and naming follow the
[`lance-cp-sr-lance-dev` branch](https://github.com/tianfy17/starrocks/tree/lance-cp-sr-lance-dev)
submitted by @tianfy17 in [StarRocks #77326](https://github.com/StarRocks/starrocks/pull/77326),
as discussed in [#79428](https://github.com/StarRocks/starrocks/issues/79428).
The reference was inspected at `2bf405c23e5ec717f93c7b5cc961b3f4083fe636`.
Credit goes to lixianhai for the original native reader implementation
([01616406f109](https://github.com/StarRocks/starrocks/commit/01616406f109029d5a1822f36ca1f7b848f363d1),
cherry-picked there from `2af107159dd`) and to @tianfy17 for the contributed
branch and integration work.

The matching concepts use `lance_rs_ffi.h`, `SrLanceReader`, `SrLanceString`,
`SrLanceStringPair`, `sr_lance_reader_open/next/close`, `open_reader`,
`string_from_raw`, `strings_from_raw`, `storage_options_from_raw`, and
`export_batch`. The C++ adapter follows the same reader stages: `_init_read_fields`,
`_open_reader`, `_next_batch`, `_append_batch_to_read_chunk`, and
`_batch_is_exhausted`, with `_reader`, `_field_names`, `_arrow_batch`, and
`_batch_start_idx` holding the corresponding state.

This remains a private ABI, not a drop-in binary replacement for that branch.
The open arguments retain version selection, StarRocks cloud properties and
cancellation; next also returns a pending status. The adapter stays inside
ConnectorLance rather than depending on HdfsScanner/ParquetScanner. It converts
each batch slice with strict query error handling and explicit memory accounting.
StarRocks owns fragment scheduling, index selection and final ranking.
