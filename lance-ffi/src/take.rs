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

use super::*;

/// Fetch a batch of deferred columns by row ID, preserving duplicates and order.
/// # Safety
/// All input buffers must be readable for the duration of this call, and both
/// Arrow outputs must be writable and have no live release callbacks.
#[no_mangle]
pub unsafe extern "C" fn sr_lance_take_rows(
    dataset_uri: SrLanceString,
    version: u64,
    row_ids: *const u64,
    row_count: usize,
    columns: *const SrLanceString,
    column_count: usize,
    cloud_type: c_int,
    properties: *const SrLanceStringPair,
    property_count: usize,
    cancellation: SrLanceCancellation,
    out_array: *mut FFI_ArrowArray,
    out_schema: *mut FFI_ArrowSchema,
    error: *mut *mut c_char,
) -> c_int {
    boundary(error, || {
        if version == 0 || row_count == 0 || column_count == 0 {
            return Err("Lance lookup requires a pinned snapshot, row IDs and columns");
        }
        if out_array.is_null() || out_schema.is_null() {
            return Err("Missing Lance lookup output");
        }
        let ids = items(row_ids, row_count)?;
        let uri = string_from_raw(dataset_uri)?;
        let columns = strings_from_raw(columns, column_count)?;
        let cloud = storage_options_from_raw(properties, property_count)?;
        let options = storage::options(&uri, cloud_type, &cloud)?;
        let batch = runtime()?.block_on(async {
            let lookup = async {
                let dataset = load_snapshot(&uri, version, &options).await?;
                let schema = dataset
                    .schema()
                    .project(&columns)
                    .map_err(|_| "Invalid Lance lookup projection")?;
                let result = dataset
                    .take_rows(ids, schema)
                    .await
                    .map_err(|_| "Cannot fetch Lance rows")?;
                // The SDK can omit deleted rows. A short batch would shift
                // every subsequent row in the fetch response.
                if result.num_rows() != ids.len() {
                    return Err("Missing row in Lance lookup snapshot");
                }
                Ok(result)
            };
            let mut pending = std::pin::pin!(lookup);
            loop {
                if cancellation.check.is_some_and(|f| f(cancellation.context)) {
                    return Err("Lance lookup cancelled");
                }
                if let Ok(result) =
                    tokio::time::timeout(Duration::from_millis(100), &mut pending).await
                {
                    break result;
                }
            }
        })?;
        export_batch(batch, out_array, out_schema)?;
        Ok(SR_LANCE_NEXT_BATCH)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use arrow_array::{Int32Array, RecordBatchIterator, UInt64Array};
    use lance::dataset::{WriteMode, WriteParams};
    use lance::Dataset;

    fn view(value: &str) -> SrLanceString {
        SrLanceString {
            data: value.as_ptr().cast(),
            len: value.len(),
        }
    }

    unsafe fn fetch(uri: &str, version: u64, ids: &[u64]) -> Option<RecordBatch> {
        let mut array = FFI_ArrowArray::empty();
        let mut schema = FFI_ArrowSchema::empty();
        let mut error = ptr::null_mut();
        let status = sr_lance_take_rows(
            view(uri),
            version,
            ids.as_ptr(),
            ids.len(),
            &view("value"),
            1,
            0,
            ptr::null(),
            0,
            SrLanceCancellation {
                check: None,
                context: ptr::null_mut(),
            },
            &mut array,
            &mut schema,
            &mut error,
        );
        if status == SR_LANCE_ERROR {
            assert!(!error.is_null());
            sr_lance_free_error(error);
            return None;
        }
        assert_eq!(status, SR_LANCE_NEXT_BATCH);
        let data = arrow_array::ffi::from_ffi(array, &schema).unwrap();
        Some(RecordBatch::from(StructArray::from(data)))
    }

    #[test]
    fn take_uses_scanned_row_ids_in_request_order_at_the_original_version() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("take.lance");
        let uri = path.to_str().unwrap();
        let ids = runtime().unwrap().block_on(async {
            let write = |start: i32, mode| {
                let batch = RecordBatch::try_from_iter([(
                    "value",
                    Arc::new(Int32Array::from_iter_values(start..start + 6))
                        as arrow_array::ArrayRef,
                )])
                .unwrap();
                let input = RecordBatchIterator::new(vec![Ok(batch.clone())], batch.schema());
                Dataset::write(
                    input,
                    uri,
                    Some(WriteParams {
                        mode,
                        max_rows_per_file: 2,
                        ..Default::default()
                    }),
                )
            };
            let dataset = write(10, WriteMode::Create).await.unwrap();
            let mut scanner = dataset.scan();
            scanner.project(&["value", "_rowid"]).unwrap();
            let mut stream = scanner.try_into_stream().await.unwrap();
            let mut by_value = HashMap::new();
            while let Some(batch) = stream.next().await {
                let batch = batch.unwrap();
                let values = batch
                    .column(0)
                    .as_any()
                    .downcast_ref::<Int32Array>()
                    .unwrap();
                let ids = batch
                    .column(1)
                    .as_any()
                    .downcast_ref::<UInt64Array>()
                    .unwrap();
                for i in 0..batch.num_rows() {
                    by_value.insert(values.value(i), ids.value(i));
                }
            }
            write(20, WriteMode::Overwrite).await.unwrap();
            [by_value[&15], by_value[&11], by_value[&15]]
        });
        unsafe {
            let batch = fetch(uri, 1, &ids).unwrap();
            assert_eq!(batch.num_columns(), 1);
            let values = batch
                .column(0)
                .as_any()
                .downcast_ref::<Int32Array>()
                .unwrap();
            assert_eq!(values.values().as_ref(), &[15, 11, 15]);
            assert!(fetch(uri, 0, &ids).is_none());
            assert!(fetch(uri, 99, &ids).is_none());
            assert!(fetch(uri, 1, &[]).is_none());
        }
    }
}
