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

use crate::{cache, items, string_from_raw, strings_from_raw, Result, SrLanceCache, SrLanceString};
use arrow_array::Float32Array;
use lance::dataset::scanner::Scanner;
use lance_linalg::distance::MetricType;
use std::collections::HashSet;
use uuid::Uuid;

#[repr(C)]
pub struct SrLanceVectorQuery {
    pub column: SrLanceString,
    pub values: *const f32,
    pub dimension: usize,
    pub k: usize,
    pub metric: i32,
    pub segments: *const SrLanceString,
    pub segment_count: usize,
    pub nprobes: usize,
    pub refine_factor: u32,
    pub prefilter: bool,
}

#[repr(C)]
pub struct SrLanceScanOptions {
    pub struct_size: usize,
    pub fragment_ids: *const u64,
    pub fragment_count: usize,
    pub filter: SrLanceString,
    pub vector_query: *const SrLanceVectorQuery,
    pub cache: *const SrLanceCache,
}

#[derive(Default)]
pub(crate) struct ScanOptions {
    pub limit: Option<i64>,
    pub dataset_cache: crate::datasets::Policy,
    pub fragments: Option<Vec<u64>>,
    pub filter: String,
    pub vector: Option<VectorQuery>,
    pub cache: Option<cache::Cache>,
}

impl ScanOptions {
    // Copy all user buffers before entering the async runtime.
    pub unsafe fn from_raw(raw: *const SrLanceScanOptions) -> Result<Self> {
        if raw.is_null() || (*raw).struct_size != std::mem::size_of::<SrLanceScanOptions>() {
            return Err("Invalid Lance scan options size");
        }
        let raw = &*raw;
        let fragments = match (raw.fragment_ids.is_null(), raw.fragment_count) {
            (true, 0) => None,
            (_, 0) => return Err("Lance fragment selection is empty"),
            (_, count) => Some(items(raw.fragment_ids, count)?.to_vec()),
        };
        let vector = if let Some(query) = raw.vector_query.as_ref() {
            if fragments.is_some() {
                // Combining these options can trigger a flat search of uncovered fragments.
                return Err("Cannot combine Lance fragments with vector segments");
            }
            Some(VectorQuery::from_raw(query)?)
        } else {
            None
        };
        Ok(Self {
            fragments,
            filter: string_from_raw(raw.filter)?,
            vector,
            cache: cache::Cache::acquire(raw.cache)?,
            ..Default::default()
        })
    }
}

pub(crate) struct VectorQuery {
    column: String,
    values: Float32Array,
    k: usize,
    metric: MetricType,
    segments: Vec<Uuid>,
    nprobes: usize,
    refine_factor: u32,
    prefilter: bool,
}

impl VectorQuery {
    unsafe fn from_raw(raw: &SrLanceVectorQuery) -> Result<Self> {
        let column = string_from_raw(raw.column)?;
        let values = items(raw.values, raw.dimension)?;
        if column.is_empty()
            || values.is_empty()
            || !values.iter().all(|v| v.is_finite())
            || raw.k == 0
            || raw.segment_count == 0
            || raw
                .k
                .checked_mul(raw.refine_factor.max(1) as usize)
                .is_none()
        {
            return Err("Invalid Lance vector search options");
        }
        let metric = match raw.metric {
            0 => MetricType::L2,
            1 => MetricType::Cosine,
            2 => MetricType::Dot,
            _ => return Err("Unknown Lance distance metric"),
        };
        let mut segments = Vec::new();
        let mut seen = HashSet::new();
        for segment in strings_from_raw(raw.segments, raw.segment_count)? {
            let id = Uuid::parse_str(&segment).map_err(|_| "Invalid Lance segment UUID")?;
            if !seen.insert(id) {
                return Err("Duplicate Lance segment UUID");
            }
            segments.push(id);
        }
        Ok(Self {
            column,
            values: Float32Array::from(values.to_vec()),
            k: raw.k,
            metric,
            segments,
            nprobes: raw.nprobes,
            refine_factor: raw.refine_factor,
            prefilter: raw.prefilter,
        })
    }

    pub fn apply(self, scanner: &mut Scanner) -> Result<()> {
        scanner
            .nearest(&self.column, &self.values, self.k)
            .map_err(|_| "Invalid Lance nearest-neighbor query")?
            .distance_metric(self.metric)
            .prefilter(self.prefilter)
            .disable_scoring_autoprojection();
        scanner
            .with_index_segments(self.segments)
            .map_err(|_| "Invalid Lance index segments")?;
        if self.nprobes > 0 {
            scanner.nprobes(self.nprobes);
        }
        if self.refine_factor > 0 {
            scanner.refine(self.refine_factor);
        }
        Ok(())
    }
}
