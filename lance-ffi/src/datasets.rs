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

//! Bounded reuse of immutable, version-pinned datasets. Never share a scanner,
//! a caller callback or storage settings between different identities.
use super::{load_snapshot, Result};
use lance::Dataset;
use std::collections::HashMap;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};
use tokio::sync::OnceCell;

pub const BYPASS: i32 = 0;
pub const MISS: i32 = 1;
pub const HIT: i32 = 2;
pub const WAIT: i32 = 3;

#[derive(Default, Copy, Clone)]
pub struct Policy {
    pub capacity: u32,
    pub ttl: u32,
}

struct Entry {
    created: Instant,
    used: Instant,
    dataset: Arc<OnceCell<Dataset>>,
}

#[derive(Default)]
struct Pool(Mutex<HashMap<blake3::Hash, Entry>>);

fn key(uri: &str, version: u64, options: &HashMap<String, String>) -> blake3::Hash {
    let mut digest = blake3::Hasher::new();
    digest.update(&version.to_le_bytes());
    let mut put = |value: &str| {
        digest.update(&(value.len() as u64).to_le_bytes());
        digest.update(value.as_bytes());
    };
    put(uri);
    let mut pairs = options.iter().collect::<Vec<_>>();
    pairs.sort_unstable();
    for (name, value) in pairs {
        put(name);
        put(value);
    }
    digest.finalize()
}

impl Pool {
    fn slot(
        &self,
        key: blake3::Hash,
        policy: Policy,
        now: Instant,
    ) -> Result<Arc<OnceCell<Dataset>>> {
        let mut entries = self
            .0
            .lock()
            .map_err(|_| "Lance dataset cache lock failed")?;
        let ttl = Duration::from_secs(policy.ttl as u64);
        entries.retain(|_, entry| now.saturating_duration_since(entry.created) < ttl);
        if let Some(entry) = entries.get_mut(&key) {
            entry.used = now;
            return Ok(entry.dataset.clone());
        }
        while entries.len() >= policy.capacity as usize {
            let Some(oldest) = entries
                .iter()
                .min_by_key(|(_, entry)| entry.used)
                .map(|(k, _)| *k)
            else {
                break;
            };
            entries.remove(&oldest);
        }
        let dataset = Arc::new(OnceCell::new());
        entries.insert(
            key,
            Entry {
                created: now,
                used: now,
                dataset: dataset.clone(),
            },
        );
        Ok(dataset)
    }
}

pub async fn open(
    uri: &str,
    version: u64,
    options: &HashMap<String, String>,
    policy: Policy,
) -> Result<(Dataset, i32)> {
    static POOL: OnceLock<Pool> = OnceLock::new();
    if policy.capacity == 0 || policy.ttl == 0 || version == 0 {
        return Ok((load_snapshot(uri, version, options).await?, BYPASS));
    }
    let slot =
        POOL.get_or_init(Pool::default)
            .slot(key(uri, version, options), policy, Instant::now())?;
    if let Some(dataset) = slot.get() {
        return Ok((dataset.clone(), HIT));
    }
    // The mutex never spans I/O. If a loader is cancelled or fails, OnceCell
    // lets a waiter retry and never publishes a partial or negative result.
    let mut status = WAIT;
    let dataset = slot
        .get_or_try_init(|| {
            status = MISS;
            load_snapshot(uri, version, options)
        })
        .await?;
    Ok((dataset.clone(), status))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn isolate_storage_options_and_versions() {
        let a = HashMap::from([
            ("endpoint".into(), "a".into()),
            ("token".into(), "1".into()),
        ]);
        let b = HashMap::from([
            ("token".into(), "1".into()),
            ("endpoint".into(), "a".into()),
        ]);
        let mut c = b.clone();
        c.insert("token".into(), "2".into());
        assert_eq!(key("table", 1, &a), key("table", 1, &b));
        assert_ne!(key("table", 1, &a), key("table", 1, &c));
        assert_ne!(key("table", 1, &a), key("table", 2, &a));
        assert_ne!(key("table", 1, &a), key("other", 1, &a));
    }

    #[test]
    fn concurrent_opens_share_one_pinned_load() {
        use arrow_array::{Int32Array, RecordBatch, RecordBatchIterator};
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("concurrent.lance");
        let uri = path.to_str().unwrap();
        let batch = RecordBatch::try_from_iter([(
            "id",
            Arc::new(Int32Array::from(vec![7])) as arrow_array::ArrayRef,
        )])
        .unwrap();
        let schema = batch.schema();
        crate::runtime().unwrap().block_on(async {
            Dataset::write(RecordBatchIterator::new(vec![Ok(batch)], schema), uri, None)
                .await
                .unwrap();
            let policy = Policy {
                capacity: 8,
                ttl: 60,
            };
            let options = HashMap::new();
            let load = || open(uri, 1, &options, policy);
            let (left, right) = futures::future::join(load(), load()).await;
            let (_, first) = left.unwrap();
            let (_, second) = right.unwrap();
            assert_eq!(first, MISS);
            assert!(matches!(second, WAIT | HIT));
        });
    }

    #[test]
    fn hard_expiry_and_lru_eviction_do_not_invalidate_open_readers() {
        let pool = Pool::default();
        let p = Policy {
            capacity: 2,
            ttl: 10,
        };
        let now = Instant::now();
        let slot = |version: u64, age| {
            pool.slot(
                key("table", version, &HashMap::new()),
                p,
                now + Duration::from_secs(age),
            )
            .unwrap()
        };
        let first = slot(1, 0);
        let second = slot(2, 1);
        assert!(Arc::ptr_eq(&first, &slot(1, 2)));
        slot(3, 3);
        assert!(!Arc::ptr_eq(&second, &slot(2, 4)));
        let current = slot(1, 5);
        assert!(Arc::ptr_eq(&current, &slot(1, 14)));
        assert!(!Arc::ptr_eq(&current, &slot(1, 15)));
    }
}
