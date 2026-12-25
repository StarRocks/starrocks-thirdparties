// Copyright 2021-present StarRocks, Inc. All rights reserved.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     https://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Lance-only C ABI. Arrow buffers retain their Rust release callbacks after reader close.
//! Handles are thread-confined; calls on one handle must not overlap.
mod cache;
mod datasets;
mod options;
mod storage;
mod take;
pub use cache::SrLanceCache;
use options::ScanOptions;
pub use options::{SrLanceScanOptions, SrLanceVectorQuery};

// Rust I/O runs on Tokio threads and its buffers are released on BE threads.
// Keep allocations out of BE's thread-local malloc hooks; charge exported
// buffers explicitly in the C++ adapter instead of freeing against the wrong query.
#[global_allocator]
static ALLOCATOR: mimalloc::MiMalloc = mimalloc::MiMalloc;

use std::collections::{HashMap, HashSet};
use std::ffi::{c_char, c_int, c_void, CString};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::ptr;
use std::slice;
use std::sync::OnceLock;
use std::time::Duration;

use arrow_array::ffi::FFI_ArrowArray;
use arrow_array::{Array, RecordBatch, StructArray};
use arrow_schema::ffi::FFI_ArrowSchema;
use arrow_schema::{DataType, Schema};
use futures::StreamExt;
use lance::dataset::builder::DatasetBuilder;
use lance::dataset::scanner::DatasetRecordBatchStream;
use std::sync::Arc;
use tokio::runtime::{Builder, Runtime};

const SR_LANCE_ERROR: c_int = -1;
const SR_LANCE_NEXT_EOF: c_int = 0;
const SR_LANCE_NEXT_BATCH: c_int = 1;
const SR_LANCE_NEXT_PENDING: c_int = 2;
type Result<T> = std::result::Result<T, &'static str>;

#[repr(C)]
#[derive(Clone, Copy)]
pub struct SrLanceString {
    data: *const c_char,
    len: usize,
}

#[repr(C)]
pub struct SrLanceStringPair {
    key: SrLanceString,
    value: SrLanceString,
}

#[repr(C)]
#[derive(Clone, Copy)]
pub struct SrLanceCancellation {
    check: Option<unsafe extern "C" fn(*mut c_void) -> bool>,
    context: *mut c_void,
}

pub struct SrLanceReader {
    stream: DatasetRecordBatchStream,
    version: u64,
    exhausted: bool,
    dataset_cache_status: i32,
}

#[repr(C)]
pub struct SrLanceReaderOptions {
    pub struct_size: usize,
    pub scan: SrLanceScanOptions,
    pub limit: u64,
    pub dataset_cache_max_entries: u32,
    pub dataset_cache_ttl_seconds: u32,
    pub dataset_cache_status: *mut i32,
}

fn runtime() -> Result<&'static Runtime> {
    static RUNTIME: OnceLock<Result<Runtime>> = OnceLock::new();
    RUNTIME
        .get_or_init(|| {
            Builder::new_multi_thread()
                .worker_threads(2)
                .enable_all()
                .thread_name("starrocks-lance-rs")
                .build()
                .map_err(|_| "Cannot initialize Lance runtime")
        })
        .as_ref()
        .map_err(|e| *e)
}

unsafe fn items<'a, T>(data: *const T, len: usize) -> Result<&'a [T]> {
    if len == 0 {
        return Ok(&[]);
    }
    if data.is_null() || len > isize::MAX as usize / std::mem::size_of::<T>() {
        return Err("Invalid Lance FFI buffer");
    }
    Ok(slice::from_raw_parts(data, len))
}

unsafe fn string_from_raw(value: SrLanceString) -> Result<String> {
    std::str::from_utf8(items(value.data.cast::<u8>(), value.len)?)
        .map(str::to_owned)
        .map_err(|_| "Invalid UTF-8 in Lance argument")
}

// Match the native reader's raw-argument decoding stages while validating lengths
// before constructing slices. These properties are mapped to SDK options below.
unsafe fn strings_from_raw(values: *const SrLanceString, len: usize) -> Result<Vec<String>> {
    items(values, len)?
        .iter()
        .map(|value| string_from_raw(*value))
        .collect()
}

unsafe fn storage_options_from_raw(
    values: *const SrLanceStringPair,
    len: usize,
) -> Result<HashMap<String, String>> {
    let mut options = HashMap::new();
    for pair in items(values, len)? {
        let value = string_from_raw(pair.value)?;
        if !value.is_empty() {
            options.insert(string_from_raw(pair.key)?, value);
        }
    }
    Ok(options)
}

// Never propagate SDK error text: object-store errors can contain SAS tokens,
// credentials or signed URLs. Stable messages identify the failed operation.
unsafe fn boundary(error: *mut *mut c_char, f: impl FnOnce() -> Result<c_int>) -> c_int {
    if !error.is_null() {
        *error = ptr::null_mut();
    }
    let result = catch_unwind(AssertUnwindSafe(f)).unwrap_or(Err("Lance reader panicked"));
    match result {
        Ok(code) => code,
        Err(message) => {
            if !error.is_null() {
                *error = CString::new(message)
                    .expect("static error has no NUL")
                    .into_raw();
            }
            SR_LANCE_ERROR
        }
    }
}

async fn load_snapshot(
    dataset_uri: &str,
    version: u64,
    storage_options: &HashMap<String, String>,
) -> Result<lance::Dataset> {
    let mut builder = DatasetBuilder::from_uri(dataset_uri)
        .with_storage_options(storage_options.clone())
        .with_index_cache_size_bytes(0)
        .with_metadata_cache_size_bytes(8 * 1024 * 1024);
    if version != 0 {
        builder = builder.with_version(version);
    }
    let dataset = builder
        .load()
        .await
        .map_err(|_| "Cannot open Lance dataset (check URI, version and credentials)")?;
    let resolved_version = dataset.version().version;
    if version != 0 && version != resolved_version {
        return Err("Lance dataset version mismatch");
    }
    Ok(dataset)
}

async fn open_reader(
    dataset_uri: String,
    version: u64,
    options: ScanOptions,
    columns: Vec<String>,
    batch_size: usize,
    storage_options: HashMap<String, String>,
) -> Result<SrLanceReader> {
    // Store only a plain dataset. Install query-local cache callbacks on its clone.
    let (dataset, dataset_cache_status) = datasets::open(
        &dataset_uri,
        version,
        &storage_options,
        options.dataset_cache,
    )
    .await?;
    let resolved_version = dataset.version().version;
    let dataset = if let Some(cache) = options.cache {
        cache.wrap(dataset, &dataset_uri, &storage_options)
    } else {
        dataset
    };
    let mut scanner = dataset.scan();
    let is_vector = options.vector.is_some();
    if let Some(query) = options.vector {
        if columns.is_empty() {
            return Err("Lance vector search requires a projection");
        }
        query.apply(&mut scanner)?;
    }
    if let Some(ids) = options.fragments.as_deref() {
        // Look up IDs in the pinned manifest. IDs can have gaps after deletes or
        // compaction, and the metadata includes each fragment's deletion file.
        let mut selected = Vec::with_capacity(ids.len());
        let mut seen = HashSet::new();
        for &id in ids {
            if ids.len() > 1 && !seen.insert(id) {
                return Err("Duplicate Lance fragment ID");
            }
            let id = usize::try_from(id).map_err(|_| "Invalid Lance fragment ID")?;
            let fragment = dataset
                .get_fragment(id)
                .ok_or("Lance fragment missing from dataset version")?;
            selected.push(fragment.metadata().clone());
        }
        scanner.with_fragments(selected);
    }
    if columns.is_empty() {
        scanner
            .empty_project()
            .map_err(|_| "Cannot create empty Lance projection")?;
    } else {
        scanner
            .project(&columns)
            .map_err(|_| "Cannot project Lance columns")?;
    }
    scanner.batch_size(batch_size);
    scanner.batch_readahead(1);
    scanner.fragment_readahead(1);
    if let Some(limit) = options.limit {
        scanner
            .limit(Some(limit), None)
            .map_err(|_| "Invalid Lance limit")?;
    }
    // Lance can defer filter validation until stream creation. Preserve all
    // split and projection settings for the unfiltered retry. StarRocks retains
    // ordinary predicates, but dropping a vector filter would change top-k.
    let retry = (!is_vector && options.limit.is_none() && !options.filter.is_empty())
        .then(|| scanner.clone());
    let result = async {
        if !options.filter.is_empty() {
            scanner.filter(&options.filter)?;
        }
        scanner.try_into_stream().await
    }
    .await;
    let stream = match (result, retry) {
        (Ok(stream), _) => stream,
        (Err(_), Some(unfiltered)) => unfiltered
            .try_into_stream()
            .await
            .map_err(|_| "Cannot create Lance scan stream")?,
        (Err(_), None) => return Err("Cannot create Lance scan stream"),
    };
    Ok(SrLanceReader {
        stream,
        version: resolved_version,
        exhausted: false,
        dataset_cache_status,
    })
}

/// All input buffers are borrowed for this call only; output owns the returned handle.
/// `version == 0` opens latest once; subsequent batches retain that snapshot.
/// # Safety
/// Pointer/length pairs must address valid buffers; out_reader and error must be writable.
#[no_mangle]
pub unsafe extern "C" fn sr_lance_reader_open(
    dataset_uri: SrLanceString,
    version: u64,
    columns: *const SrLanceString,
    column_count: usize,
    batch_size: i32,
    cloud_type: i32,
    properties: *const SrLanceStringPair,
    property_count: usize,
    cancellation: SrLanceCancellation,
    out_reader: *mut *mut SrLanceReader,
    error: *mut *mut c_char,
) -> c_int {
    open_from_raw(
        dataset_uri,
        version,
        Selection::Full,
        columns,
        column_count,
        batch_size,
        cloud_type,
        properties,
        property_count,
        cancellation,
        out_reader,
        error,
    )
}

/// Open a nonempty set of distinct fragments in one pinned snapshot.
/// # Safety
/// All buffers, including the aligned fragment ID array, must remain valid
/// throughout this call. The output pointers must be writable.
#[no_mangle]
pub unsafe extern "C" fn sr_lance_reader_open_fragments(
    dataset_uri: SrLanceString,
    version: u64,
    fragment_ids: *const u64,
    fragment_count: usize,
    columns: *const SrLanceString,
    column_count: usize,
    batch_size: i32,
    cloud_type: i32,
    properties: *const SrLanceStringPair,
    property_count: usize,
    cancellation: SrLanceCancellation,
    out_reader: *mut *mut SrLanceReader,
    error: *mut *mut c_char,
) -> c_int {
    open_from_raw(
        dataset_uri,
        version,
        Selection::Fragments(fragment_ids, fragment_count),
        columns,
        column_count,
        batch_size,
        cloud_type,
        properties,
        property_count,
        cancellation,
        out_reader,
        error,
    )
}

/// Open a scan with an explicit snapshot and optional filter, vector or cache settings.
/// # Safety
/// All inputs and nested buffers must remain valid and aligned during open. Cache callbacks
/// must retain and release a thread-safe context. Both outputs must be writable.
#[no_mangle]
pub unsafe extern "C" fn sr_lance_reader_open_with_options(
    dataset_uri: SrLanceString,
    version: u64,
    options: *const SrLanceScanOptions,
    columns: *const SrLanceString,
    column_count: usize,
    batch_size: i32,
    cloud_type: i32,
    properties: *const SrLanceStringPair,
    property_count: usize,
    cancellation: SrLanceCancellation,
    out_reader: *mut *mut SrLanceReader,
    error: *mut *mut c_char,
) -> c_int {
    open_from_raw(
        dataset_uri,
        version,
        Selection::Options(options),
        columns,
        column_count,
        batch_size,
        cloud_type,
        properties,
        property_count,
        cancellation,
        out_reader,
        error,
    )
}

/// Open an explicitly pinned scan with a safe row limit or bounded dataset reuse.
/// # Safety
/// Same requirements as sr_lance_reader_open_with_options. The optional cache status
/// output is borrowed only during open and must be writable if non-null.
#[no_mangle]
pub unsafe extern "C" fn sr_lance_reader_open_with_reader_options(
    dataset_uri: SrLanceString,
    version: u64,
    options: *const SrLanceReaderOptions,
    columns: *const SrLanceString,
    column_count: usize,
    batch_size: i32,
    cloud_type: i32,
    properties: *const SrLanceStringPair,
    property_count: usize,
    cancellation: SrLanceCancellation,
    out_reader: *mut *mut SrLanceReader,
    error: *mut *mut c_char,
) -> c_int {
    open_from_raw(
        dataset_uri,
        version,
        Selection::Reader(options),
        columns,
        column_count,
        batch_size,
        cloud_type,
        properties,
        property_count,
        cancellation,
        out_reader,
        error,
    )
}

enum Selection {
    Full,
    Fragments(*const u64, usize),
    Options(*const SrLanceScanOptions),
    Reader(*const SrLanceReaderOptions),
}

#[allow(clippy::too_many_arguments)]
unsafe fn open_from_raw(
    dataset_uri: SrLanceString,
    version: u64,
    selection: Selection,
    columns: *const SrLanceString,
    column_count: usize,
    batch_size: i32,
    cloud_type: i32,
    properties: *const SrLanceStringPair,
    property_count: usize,
    cancellation: SrLanceCancellation,
    out_reader: *mut *mut SrLanceReader,
    error: *mut *mut c_char,
) -> c_int {
    boundary(error, || {
        if out_reader.is_null() {
            return Err("Missing Lance reader output");
        }
        *out_reader = ptr::null_mut();
        if batch_size <= 0 {
            return Err("Lance batch size must be positive");
        }
        let mut cache_status: *mut i32 = ptr::null_mut();
        let options = match selection {
            Selection::Full => ScanOptions::default(),
            Selection::Fragments(..) if version == 0 => {
                return Err("Lance fragment scan requires a pinned version");
            }
            _ if version == 0 => return Err("Lance scan options require a pinned version"),
            Selection::Fragments(_, 0) => return Err("Lance fragment selection is empty"),
            Selection::Fragments(ids, count) => ScanOptions {
                fragments: Some(items(ids, count)?.to_vec()),
                ..Default::default()
            },
            Selection::Options(options) => ScanOptions::from_raw(options)?,
            Selection::Reader(raw) => {
                if raw.is_null()
                    || (*raw).struct_size != std::mem::size_of::<SrLanceReaderOptions>()
                {
                    return Err("Invalid Lance reader options size");
                }
                let raw = &*raw;
                let mut options = ScanOptions::from_raw(&raw.scan)?;
                if raw.limit != 0 {
                    if options.vector.is_some() {
                        return Err("Cannot combine Lance scan limit and vector search");
                    }
                    options.limit =
                        Some(i64::try_from(raw.limit).map_err(|_| "Invalid Lance scan limit")?);
                }
                options.dataset_cache = datasets::Policy {
                    capacity: raw.dataset_cache_max_entries,
                    ttl: raw.dataset_cache_ttl_seconds,
                };
                cache_status = raw.dataset_cache_status;
                options
            }
        };
        let dataset_uri = string_from_raw(dataset_uri)?;
        let columns = strings_from_raw(columns, column_count)?;
        let cloud = storage_options_from_raw(properties, property_count)?;
        let storage_options = storage::options(&dataset_uri, cloud_type, &cloud)?;
        let reader = runtime()?.block_on(async {
            let future = open_reader(
                dataset_uri,
                version,
                options,
                columns,
                batch_size as usize,
                storage_options,
            );
            let mut future = std::pin::pin!(future);
            loop {
                if cancellation
                    .check
                    .is_some_and(|check| check(cancellation.context))
                {
                    return Err("Lance scan cancelled");
                }
                // Keep the same future between polls; cancellation drops it and its resources.
                if let Ok(result) =
                    tokio::time::timeout(Duration::from_millis(100), &mut future).await
                {
                    break result;
                }
            }
        })?;
        if !cache_status.is_null() {
            *cache_status = reader.dataset_cache_status;
        }
        *out_reader = Box::into_raw(Box::new(reader));
        Ok(SR_LANCE_NEXT_BATCH)
    })
}

/// Return 1 for a batch, 0 for EOF, 2 to poll again, or -1 for an error.
/// Polling bounds cancellation latency without losing the stream between calls.
/// # Safety
/// Reader must be live, outputs writable and Arrow outputs released before reuse.
#[no_mangle]
pub unsafe extern "C" fn sr_lance_reader_next(
    reader: *mut SrLanceReader,
    out_array: *mut FFI_ArrowArray,
    out_schema: *mut FFI_ArrowSchema,
    error: *mut *mut c_char,
) -> c_int {
    boundary(error, || {
        if reader.is_null() || out_array.is_null() || out_schema.is_null() {
            return Err("Invalid Lance next argument");
        }
        let reader = &mut *reader;
        if reader.exhausted {
            return Ok(SR_LANCE_NEXT_EOF);
        }
        let result = runtime()?.block_on(async {
            tokio::time::timeout(Duration::from_millis(100), reader.stream.next()).await
        });
        let batch = match result {
            Err(_) => return Ok(SR_LANCE_NEXT_PENDING),
            Ok(None) => {
                reader.exhausted = true;
                return Ok(SR_LANCE_NEXT_EOF);
            }
            Ok(Some(Err(_))) => {
                reader.exhausted = true;
                return Err("Cannot read Lance batch");
            }
            Ok(Some(Ok(batch))) => batch,
        };
        export_batch(batch, out_array, out_schema)?;
        Ok(SR_LANCE_NEXT_BATCH)
    })
}

// FE maps UInt64 to DECIMAL(20,0). The generic BE Arrow converter otherwise
// falls back through signed BIGINT, losing the upper half of the UInt64 range.
// Normalize recursively inside Lance rather than changing other connectors.
fn export_type(data_type: &DataType) -> DataType {
    match data_type {
        DataType::UInt64 => DataType::Decimal128(20, 0),
        DataType::Dictionary(key, value) => {
            DataType::Dictionary(key.clone(), Box::new(export_type(value)))
        }
        DataType::List(field) => DataType::List(Arc::new(
            field
                .as_ref()
                .clone()
                .with_data_type(export_type(field.data_type())),
        )),
        DataType::LargeList(field) => DataType::LargeList(Arc::new(
            field
                .as_ref()
                .clone()
                .with_data_type(export_type(field.data_type())),
        )),
        DataType::FixedSizeList(field, size) => DataType::FixedSizeList(
            Arc::new(
                field
                    .as_ref()
                    .clone()
                    .with_data_type(export_type(field.data_type())),
            ),
            *size,
        ),
        DataType::Struct(fields) => DataType::Struct(
            fields
                .iter()
                .map(|field| {
                    field
                        .as_ref()
                        .clone()
                        .with_data_type(export_type(field.data_type()))
                })
                .collect(),
        ),
        DataType::Map(field, sorted) => DataType::Map(
            Arc::new(
                field
                    .as_ref()
                    .clone()
                    .with_data_type(export_type(field.data_type())),
            ),
            *sorted,
        ),
        _ => data_type.clone(),
    }
}

fn normalize_batch(batch: RecordBatch) -> Result<RecordBatch> {
    let fields = batch
        .schema()
        .fields()
        .iter()
        .map(|field| {
            field
                .as_ref()
                .clone()
                .with_data_type(export_type(field.data_type()))
        })
        .collect::<Vec<_>>();
    if fields
        .iter()
        .zip(batch.schema().fields())
        .all(|(a, b)| a.data_type() == b.data_type())
    {
        return Ok(batch);
    }
    let columns = batch
        .columns()
        .iter()
        .zip(&fields)
        .map(|(column, field)| {
            arrow_cast::cast(column, field.data_type())
                .map_err(|_| "Cannot widen Lance unsigned integers")
        })
        .collect::<Result<Vec<_>>>()?;
    let schema = Arc::new(Schema::new_with_metadata(
        fields,
        batch.schema().metadata().clone(),
    ));
    RecordBatch::try_new(schema, columns).map_err(|_| "Cannot normalize Lance batch")
}

unsafe fn export_batch(
    batch: RecordBatch,
    out_array: *mut FFI_ArrowArray,
    out_schema: *mut FFI_ArrowSchema,
) -> Result<()> {
    let batch = normalize_batch(batch)?;
    let ffi_schema = FFI_ArrowSchema::try_from(batch.schema().as_ref())
        .map_err(|_| "Cannot export Lance Arrow schema")?;
    let ffi_array = FFI_ArrowArray::new(&StructArray::from(batch).to_data());
    ptr::write(out_array, ffi_array);
    ptr::write(out_schema, ffi_schema);
    Ok(())
}

/// # Safety
/// Reader must be null or a live handle, with no simultaneous operations.
#[no_mangle]
pub unsafe extern "C" fn sr_lance_reader_version(reader: *const SrLanceReader) -> u64 {
    if reader.is_null() {
        0
    } else {
        (*reader).version
    }
}

/// # Safety
/// Reader must be null or a live handle; it must not be used again after close.
#[no_mangle]
pub unsafe extern "C" fn sr_lance_reader_close(reader: *mut SrLanceReader) {
    let _ = catch_unwind(AssertUnwindSafe(|| {
        if !reader.is_null() {
            // Stream cleanup may require a Tokio context, even on a BE worker thread.
            if let Ok(rt) = runtime() {
                let _guard = rt.enter();
                drop(Box::from_raw(reader));
            } else {
                drop(Box::from_raw(reader));
            }
        }
    }));
}

/// # Safety
/// Error must be null or an unreleased error returned by this library.
#[no_mangle]
pub unsafe extern "C" fn sr_lance_free_error(error: *mut c_char) {
    if !error.is_null() {
        drop(CString::from_raw(error));
    }
}

#[cfg(test)]
mod tests;
