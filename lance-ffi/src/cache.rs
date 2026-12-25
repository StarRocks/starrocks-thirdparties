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

//! Read-through caching for the single-range reads issued by Lance's CloudObjectReader.
use super::SrLanceString;
use async_trait::async_trait;
use bytes::Bytes;
use futures::stream::BoxStream;
use lance::Dataset;
use lance_io::object_store::WrappingObjectStore;
use object_store::list::PaginatedListStore;
use object_store::path::Path;
use object_store::{
    CopyOptions, GetOptions, GetResult, ListResult, MultipartUpload, ObjectMeta, ObjectStore,
    PutMultipartOptions, PutOptions, PutPayload, PutResult, RenameOptions, Result,
};
use std::collections::HashMap;
use std::ffi::c_void;
use std::fmt;
use std::ops::Range;
use std::sync::Arc;
use tokio::task::spawn_blocking;

#[repr(C)]
#[derive(Clone, Copy)]
pub struct SrLanceCache {
    pub context: *mut c_void,
    pub retain: Option<unsafe extern "C" fn(*mut c_void)>,
    pub release: Option<unsafe extern "C" fn(*mut c_void)>,
    pub read: Option<unsafe extern "C" fn(*mut c_void, SrLanceString, *mut u8, usize) -> bool>,
    pub write: Option<unsafe extern "C" fn(*mut c_void, SrLanceString, *const u8, usize)>,
}

pub(crate) struct Cache(SrLanceCache);

// SAFETY: the C ABI requires callbacks (including release) to be thread-safe.
// The sole retained reference lives until the last store or blocking task drops it.
unsafe impl Send for Cache {}
unsafe impl Sync for Cache {}

impl Cache {
    pub(crate) unsafe fn acquire(ptr: *const SrLanceCache) -> super::Result<Option<Self>> {
        let Some(&callbacks) = ptr.as_ref() else {
            return Ok(None);
        };
        let (Some(retain), Some(_), Some(_)) =
            (callbacks.retain, callbacks.release, callbacks.read)
        else {
            return Err("Incomplete Lance cache callbacks");
        };
        if callbacks.context.is_null() {
            return Err("Missing Lance cache context");
        }
        retain(callbacks.context);
        Ok(Some(Self(callbacks)))
    }

    pub(crate) fn wrap(
        self,
        dataset: Dataset,
        uri: &str,
        options: &HashMap<String, String>,
    ) -> Dataset {
        let wrapper = Wrapper::new(self, uri, dataset.version().version, options);
        dataset.with_object_store_wrappers([Arc::new(wrapper) as Arc<dyn WrappingObjectStore>])
    }

    fn read(&self, key: &blake3::Hash, len: usize) -> Option<Bytes> {
        let mut buffer = vec![0; len];
        let hit = unsafe { (self.0.read?)(self.0.context, ffi_key(key), buffer.as_mut_ptr(), len) };
        hit.then(|| Bytes::from(buffer))
    }

    fn write(&self, key: &blake3::Hash, bytes: &Bytes) {
        if let Some(write) = self.0.write {
            unsafe { write(self.0.context, ffi_key(key), bytes.as_ptr(), bytes.len()) }
        }
    }
}

impl Drop for Cache {
    fn drop(&mut self) {
        unsafe { (self.0.release.unwrap())(self.0.context) }
    }
}

fn ffi_key(key: &blake3::Hash) -> SrLanceString {
    SrLanceString {
        data: key.as_bytes().as_ptr().cast(),
        len: key.as_bytes().len(),
    }
}

fn field(hasher: &mut blake3::Hasher, value: &str) {
    hasher.update(&(value.len() as u64).to_le_bytes());
    hasher.update(value.as_bytes());
}

struct Wrapper {
    cache: Arc<Cache>,
    scope: blake3::Hash,
}

impl Wrapper {
    fn new(cache: Cache, uri: &str, version: u64, options: &HashMap<String, String>) -> Self {
        // Separate endpoints and credentials even when the bucket and path are identical.
        // Only an opaque digest crosses the ABI. Don't retain a hasher containing options.
        let mut hasher = blake3::Hasher::new();
        hasher.update(b"starrocks-lance-range-v1");
        field(&mut hasher, uri);
        hasher.update(&version.to_le_bytes());
        let mut settings = options.iter().collect::<Vec<_>>();
        settings.sort_unstable();
        for (key, value) in settings {
            field(&mut hasher, key);
            field(&mut hasher, value);
        }
        Self {
            cache: Arc::new(cache),
            scope: hasher.finalize(),
        }
    }
}

impl fmt::Debug for Wrapper {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("LanceCache")
    }
}

impl WrappingObjectStore for Wrapper {
    fn wrap(&self, prefix: &str, inner: Arc<dyn ObjectStore>) -> Arc<dyn ObjectStore> {
        let mut hasher = blake3::Hasher::new();
        hasher.update(self.scope.as_bytes());
        field(&mut hasher, prefix);
        Arc::new(CachedStore {
            inner,
            cache: self.cache.clone(),
            scope: hasher.finalize(),
        })
    }

    fn wrap_paginated(
        &self,
        _: &str,
        original: Arc<dyn PaginatedListStore>,
    ) -> Option<Arc<dyn PaginatedListStore>> {
        Some(original)
    }
}

struct CachedStore {
    inner: Arc<dyn ObjectStore>,
    cache: Arc<Cache>,
    scope: blake3::Hash,
}

impl fmt::Display for CachedStore {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("LanceCachedStore")
    }
}

impl fmt::Debug for CachedStore {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        fmt::Display::fmt(self, f)
    }
}

// Lance data files are immutable. Accept the SDK's current random filenames
// (24 binary digits + 26 hex digits) and the older UUID format. Bypass arbitrary
// external paths, manifests, indexes and tombstones, which can have different lifetimes.
fn immutable_data_file(path: &Path) -> bool {
    let mut parts = path.as_ref().rsplit('/');
    let Some(id) = parts.next().and_then(|name| name.strip_suffix(".lance")) else {
        return false;
    };
    if parts.next() != Some("data") {
        return false;
    }
    match id.as_bytes() {
        bytes if bytes.len() == 50 => {
            bytes[..24].iter().all(|&b| matches!(b, b'0' | b'1'))
                && bytes[24..].iter().all(u8::is_ascii_hexdigit)
        }
        bytes if bytes.len() == 36 => bytes.iter().enumerate().all(|(i, &b)| match i {
            8 | 13 | 18 | 23 => b == b'-',
            _ => b.is_ascii_hexdigit(),
        }),
        _ => false,
    }
}

#[async_trait]
impl ObjectStore for CachedStore {
    async fn get_ranges(&self, location: &Path, ranges: &[Range<u64>]) -> Result<Vec<Bytes>> {
        // Bound transient memory per read and leave bulk/coalesced I/O to the original store.
        const MAX_RANGE: u64 = 8 * 1024 * 1024;
        let [range] = ranges else {
            return self.inner.get_ranges(location, ranges).await;
        };
        let len = range.end.saturating_sub(range.start);
        if !(1..=MAX_RANGE).contains(&len) || !immutable_data_file(location) {
            return self.inner.get_ranges(location, ranges).await;
        }
        let mut hasher = blake3::Hasher::new();
        hasher.update(self.scope.as_bytes());
        field(&mut hasher, location.as_ref());
        hasher.update(&range.start.to_le_bytes());
        hasher.update(&range.end.to_le_bytes());
        let key = hasher.finalize();
        let cache = self.cache.clone();
        // Disk I/O must not block the SDK runtime. A cancelled scan may outlive the
        // reader while a callback is running, so each task owns an Arc.
        if let Ok(Some(bytes)) = spawn_blocking(move || cache.read(&key, len as usize)).await {
            return Ok(vec![bytes]);
        }
        let result = self.inner.get_ranges(location, ranges).await?;
        if let [bytes] = result.as_slice() {
            if self.cache.0.write.is_some() && bytes.len() == len as usize {
                let cache = self.cache.clone();
                let bytes = bytes.clone();
                let _ = spawn_blocking(move || cache.write(&key, &bytes)).await;
            }
        }
        Ok(result)
    }

    async fn get_opts(&self, location: &Path, opts: GetOptions) -> Result<GetResult> {
        self.inner.get_opts(location, opts).await
    }
    async fn put_opts(
        &self,
        location: &Path,
        payload: PutPayload,
        opts: PutOptions,
    ) -> Result<PutResult> {
        self.inner.put_opts(location, payload, opts).await
    }
    async fn put_multipart_opts(
        &self,
        location: &Path,
        opts: PutMultipartOptions,
    ) -> Result<Box<dyn MultipartUpload>> {
        self.inner.put_multipart_opts(location, opts).await
    }
    fn delete_stream(
        &self,
        locations: BoxStream<'static, Result<Path>>,
    ) -> BoxStream<'static, Result<Path>> {
        self.inner.delete_stream(locations)
    }
    fn list(&self, prefix: Option<&Path>) -> BoxStream<'static, Result<ObjectMeta>> {
        self.inner.list(prefix)
    }
    fn list_with_offset(
        &self,
        prefix: Option<&Path>,
        offset: &Path,
    ) -> BoxStream<'static, Result<ObjectMeta>> {
        self.inner.list_with_offset(prefix, offset)
    }
    async fn list_with_delimiter(&self, prefix: Option<&Path>) -> Result<ListResult> {
        self.inner.list_with_delimiter(prefix).await
    }
    async fn copy_opts(&self, from: &Path, to: &Path, opts: CopyOptions) -> Result<()> {
        self.inner.copy_opts(from, to, opts).await
    }
    async fn rename_opts(&self, from: &Path, to: &Path, opts: RenameOptions) -> Result<()> {
        self.inner.rename_opts(from, to, opts).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use lance_io::{object_reader::CloudObjectReader, traits::Reader};
    use object_store::{memory::InMemory, ObjectStoreExt};
    use std::sync::{
        atomic::{AtomicUsize, Ordering},
        Mutex,
    };

    #[derive(Default)]
    struct State {
        data: Mutex<HashMap<Vec<u8>, Vec<u8>>>,
        reads: AtomicUsize,
    }

    unsafe extern "C" fn retain(ctx: *mut c_void) {
        Arc::increment_strong_count(ctx.cast::<State>());
    }
    unsafe extern "C" fn release(ctx: *mut c_void) {
        Arc::decrement_strong_count(ctx.cast::<State>());
    }
    unsafe extern "C" fn read(
        ctx: *mut c_void,
        key: SrLanceString,
        out: *mut u8,
        len: usize,
    ) -> bool {
        let state = &*ctx.cast::<State>();
        state.reads.fetch_add(1, Ordering::Relaxed);
        let key = std::slice::from_raw_parts(key.data.cast::<u8>(), key.len);
        let data = state.data.lock().unwrap();
        if let Some(value) = data.get(key).filter(|v| v.len() == len) {
            std::ptr::copy_nonoverlapping(value.as_ptr(), out, len);
            return true;
        }
        false
    }
    unsafe extern "C" fn write(ctx: *mut c_void, key: SrLanceString, src: *const u8, len: usize) {
        let state = &*ctx.cast::<State>();
        let key = std::slice::from_raw_parts(key.data.cast::<u8>(), key.len);
        let bytes = std::slice::from_raw_parts(src, len);
        state
            .data
            .lock()
            .unwrap()
            .insert(key.to_vec(), bytes.to_vec());
    }
    fn callbacks(state: &Arc<State>) -> SrLanceCache {
        SrLanceCache {
            context: Arc::as_ptr(state).cast_mut().cast(),
            retain: Some(retain),
            release: Some(release),
            read: Some(read),
            write: Some(write),
        }
    }
    fn wrapper(callbacks: &SrLanceCache, version: u64, endpoint: &str) -> Wrapper {
        Wrapper::new(
            unsafe { Cache::acquire(callbacks).unwrap().unwrap() },
            "s3://bucket/table",
            version,
            &HashMap::from([("endpoint".into(), endpoint.into())]),
        )
    }

    #[test]
    fn validates_and_retains_the_context_until_the_last_store_drops() {
        let state = Arc::new(State::default());
        let mut cb = callbacks(&state);
        assert!(unsafe { Cache::acquire(std::ptr::null()) }
            .unwrap()
            .is_none());
        let store = wrapper(&cb, 1, "one").wrap("s3", Arc::new(InMemory::new()));
        assert_eq!(Arc::strong_count(&state), 2);
        drop(store);
        cb.release = None;
        assert!(unsafe { Cache::acquire(&cb) }.is_err());
        assert_eq!(Arc::strong_count(&state), 1);
    }

    #[test]
    fn sdk_range_reads_hit_only_the_same_immutable_file_and_scope() {
        crate::runtime().unwrap().block_on(async {
            let state = Arc::new(State::default());
            let mut cb = callbacks(&state);
            let inner = Arc::new(InMemory::new());
            let path =
                Path::from("table/data/0000111100001111000011110123456789abcdef0123456789.lance");
            inner
                .put(&path, Bytes::from_static(b"0123456789").into())
                .await
                .unwrap();
            let reader = |wrapper: Wrapper| {
                CloudObjectReader::new(
                    wrapper.wrap("bucket", inner.clone()),
                    path.clone(),
                    4096,
                    Some(10),
                    0,
                )
                .unwrap()
            };
            let cold = reader(wrapper(&cb, 1, "one"));
            assert_eq!(cold.get_range(2..5).await.unwrap(), "234");
            assert_eq!(cold.get_range(3..6).await.unwrap(), "345");
            assert_eq!(state.data.lock().unwrap().len(), 2);
            cb.write = None;
            assert_eq!(
                reader(wrapper(&cb, 2, "one"))
                    .get_range(2..5)
                    .await
                    .unwrap(),
                "234"
            );
            assert_eq!(state.data.lock().unwrap().len(), 2);
            // Remove the source to prove a warm read doesn't issue a storage GET.
            inner.delete(&path).await.unwrap();
            assert_eq!(
                reader(wrapper(&cb, 1, "one"))
                    .get_range(2..5)
                    .await
                    .unwrap(),
                "234"
            );
            assert!(reader(wrapper(&cb, 2, "one"))
                .get_range(2..5)
                .await
                .is_err());
            assert!(reader(wrapper(&cb, 1, "two"))
                .get_range(2..5)
                .await
                .is_err());
            assert!(cold.get_range(2..6).await.is_err());
        });
    }

    #[test]
    fn bypasses_metadata_arbitrary_names_and_multi_range_reads() {
        crate::runtime().unwrap().block_on(async {
            let state = Arc::new(State::default());
            let store = wrapper(&callbacks(&state), 1, "one").wrap("s3", Arc::new(InMemory::new()));
            let path = Path::from("data/5a887732-8f90-43da-bdb2-8380c376cc03.lance");
            assert!(immutable_data_file(&path));
            assert!(store.get_ranges(&path, &[0..1, 2..3]).await.is_err());
            for name in [
                "_versions/1.manifest",
                "data/latest.lance",
                "_indices/metadata.lance",
            ] {
                let path = Path::from(name);
                store
                    .put(&path, Bytes::from_static(b"abc").into())
                    .await
                    .unwrap();
                let range = 1..3;
                assert_eq!(
                    store
                        .get_ranges(&path, std::slice::from_ref(&range))
                        .await
                        .unwrap()[0],
                    "bc"
                );
            }
            assert_eq!(state.reads.load(Ordering::Relaxed), 0);
        });
    }
}
