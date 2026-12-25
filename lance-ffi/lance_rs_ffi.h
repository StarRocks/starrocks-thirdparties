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

#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define SR_LANCE_HAS_FRAGMENT_SCAN 1
#define SR_LANCE_HAS_SCAN_OPTIONS 1
#define SR_LANCE_HAS_READER_OPTIONS 1
#define SR_LANCE_HAS_TAKE_ROWS 1

#ifdef __cplusplus
extern "C" {
#endif

enum { SR_LANCE_ERROR = -1, SR_LANCE_NEXT_EOF = 0, SR_LANCE_NEXT_BATCH = 1, SR_LANCE_NEXT_PENDING = 2 };

struct ArrowArray;
struct ArrowSchema;
typedef struct SrLanceReader SrLanceReader;
typedef struct SrLanceString {
    const char* data;
    size_t len;
} SrLanceString;
typedef struct SrLanceStringPair {
    SrLanceString key;
    SrLanceString value;
} SrLanceStringPair;

typedef struct SrLanceCancellation {
    // Called during open on the calling thread. Must return normally without throwing.
    bool (*check)(void* context);
    void* context;
} SrLanceCancellation;

enum { SR_LANCE_L2 = 0, SR_LANCE_COSINE = 1, SR_LANCE_DOT = 2 };

typedef struct SrLanceVectorQuery {
    SrLanceString column;
    const float* values;
    size_t dimension;
    size_t k;
    int32_t metric;
    const SrLanceString* segments; // distinct UUIDs of one logical vector index
    size_t segment_count;
    size_t nprobes; // zero leaves the SDK default
    uint32_t refine_factor; // zero leaves the SDK default
    bool prefilter;
} SrLanceVectorQuery;

// The context must support concurrent calls from IO workers. Each retained reference
// is released when the last wrapped store using it is dropped, possibly after close.
// No callback may throw. A missing write callback disables cache population.
typedef struct SrLanceCache {
    void* context;
    void (*retain)(void* context);
    void (*release)(void* context);
    bool (*read)(void* context, SrLanceString key, uint8_t* out, size_t len);
    void (*write)(void* context, SrLanceString key, const uint8_t* data, size_t len);
} SrLanceCache;

typedef struct SrLanceScanOptions {
    size_t struct_size; // initialize to sizeof(SrLanceScanOptions), zero all unused fields
    const uint64_t* fragment_ids;
    size_t fragment_count;
    SrLanceString filter; // Lance SQL, empty disables filtering
    const SrLanceVectorQuery* vector_query;
    const SrLanceCache* cache;
} SrLanceScanOptions;

enum {
    SR_LANCE_DATASET_BYPASS = 0, SR_LANCE_DATASET_MISS = 1, SR_LANCE_DATASET_HIT = 2, SR_LANCE_DATASET_WAIT = 3
};

// Zero initialize both option structs and set both struct sizes. A nonzero
// limit requires all filtering to be completed by the reader before limiting.
typedef struct SrLanceReaderOptions {
    size_t struct_size;
    SrLanceScanOptions scan;
    uint64_t limit;
    uint32_t dataset_cache_max_entries; // zero disables dataset reuse
    uint32_t dataset_cache_ttl_seconds; // zero disables dataset reuse
    int32_t* dataset_cache_status; // optional output, written during open
} SrLanceReaderOptions;

int sr_lance_reader_open_with_reader_options(SrLanceString dataset_uri, uint64_t version,
                                            const SrLanceReaderOptions* options, const SrLanceString* columns,
                                            size_t column_count, int32_t batch_size, int32_t cloud_type,
                                            const SrLanceStringPair* properties, size_t property_count,
                                            SrLanceCancellation cancellation, SrLanceReader** out_reader, char** error);

// Fetch pinned rows in input order, including duplicates. The caller must
// release both Arrow outputs on success. Missing or deleted rows fail the call.
int sr_lance_take_rows(SrLanceString dataset_uri, uint64_t version, const uint64_t* row_ids, size_t row_count,
                       const SrLanceString* columns, size_t column_count, int32_t cloud_type,
                       const SrLanceStringPair* properties, size_t property_count, SrLanceCancellation cancellation,
                       struct ArrowArray* out_array, struct ArrowSchema* out_schema, char** error);

// Requires a pinned version. Fragment and vector selections are mutually exclusive.
// A normal filter is a hint. Callers must always recheck it. Vector filters are mandatory.
// The SDK returns only requested columns. A vector scan selects candidates for global reranking.
int sr_lance_reader_open_with_options(SrLanceString dataset_uri, uint64_t version, const SrLanceScanOptions* options,
                                     const SrLanceString* columns, size_t column_count, int32_t batch_size,
                                     int32_t cloud_type, const SrLanceStringPair* properties, size_t property_count,
                                     SrLanceCancellation cancellation, SrLanceReader** out_reader, char** error);

// Input buffers are borrowed during open only. A handle must not be used concurrently.
// version=0 resolves latest once. All batches of this reader use that immutable version.
// Returns 1 on success, -1 on error. Error strings must be freed with sr_lance_free_error.
int sr_lance_reader_open(SrLanceString dataset_uri, uint64_t version, const SrLanceString* columns, size_t column_count,
                         int32_t batch_size, int32_t cloud_type, const SrLanceStringPair* properties,
                         size_t property_count, SrLanceCancellation cancellation, SrLanceReader** out_reader,
                         char** error);
// Same ownership, cancellation and result contract as sr_lance_reader_open.
// Read only the supplied fragment IDs at an explicit, positive dataset version.
// IDs are borrowed during open, must be unique and present in that snapshot.
// Empty or invalid selections fail. Use sr_lance_reader_open for a full scan.
int sr_lance_reader_open_fragments(SrLanceString dataset_uri, uint64_t version, const uint64_t* fragment_ids,
                                   size_t fragment_count, const SrLanceString* columns, size_t column_count,
                                   int32_t batch_size, int32_t cloud_type, const SrLanceStringPair* properties,
                                   size_t property_count, SrLanceCancellation cancellation, SrLanceReader** out_reader,
                                   char** error);
// Returns 1=batch, 0=EOF, 2=pending (check cancellation and poll again), -1=error.
// Outputs must be zero-initialized. On a batch, the caller must invoke each non-null
// Arrow release callback exactly once before reusing its output. The caller retains
// the outer ArrowArray/ArrowSchema storage; the callbacks only release their contents.
int sr_lance_reader_next(SrLanceReader* reader, struct ArrowArray* out_array, struct ArrowSchema* out_schema,
                         char** error);
uint64_t sr_lance_reader_version(const SrLanceReader* reader);
// Close each non-null handle exactly once; null is accepted. Exported Arrow arrays remain valid.
void sr_lance_reader_close(SrLanceReader* reader);
void sr_lance_free_error(char* error);

#ifdef __cplusplus
}
#endif
