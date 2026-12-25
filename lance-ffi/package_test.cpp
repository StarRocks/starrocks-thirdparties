// Copyright 2021-present StarRocks, Inc. All rights reserved.
// Licensed under the Apache License, Version 2.0.

#include <lance_rs_ffi.h>

#include <cassert>
#include <chrono>
#include <cstdint>
#include <cstring>
#include <iostream>
#include <thread>

struct ArrowArray {
    int64_t length, null_count, offset, n_buffers, n_children;
    const void** buffers;
    ArrowArray** children;
    ArrowArray* dictionary;
    void (*release)(ArrowArray*);
    void* private_data;
};
struct ArrowSchema {
    const char* format;
    const char* name;
    const char* metadata;
    int64_t flags, n_children;
    ArrowSchema** children;
    ArrowSchema* dictionary;
    void (*release)(ArrowSchema*);
    void* private_data;
};

int main(int argc, char** argv) {
    assert(argc == 2);
    SrLanceString uri{argv[1], std::strlen(argv[1])};
    SrLanceString id{"id", 2};
    static_assert(SR_LANCE_HAS_FRAGMENT_SCAN == 1);
    static_assert(SR_LANCE_HAS_SCAN_OPTIONS == 1);
    static_assert(SR_LANCE_HAS_READER_OPTIONS == 1);
    static_assert(SR_LANCE_HAS_TAKE_ROWS == 1);
    SrLanceReader* invalid = nullptr;
    char* invalid_error = nullptr;
    int status = sr_lance_reader_open_fragments(uri, 1, nullptr, 1, &id, 1, 2, 0, nullptr, 0, {nullptr, nullptr},
                                                &invalid, &invalid_error);
    assert(status == SR_LANCE_ERROR && invalid == nullptr && invalid_error != nullptr);
    sr_lance_free_error(invalid_error);
    const uint64_t fragments[] = {1, 3}; // IDs 2, 3 and 6 in the packaged fixture.
    struct Scan {
        uint64_t version;
        const uint64_t* ids;
        int64_t rows;
        int64_t sum;
        bool filtered = false;
        uint64_t limit = 0;
    };
    const Scan scans[] = {{1, nullptr, 7, 21}, {1, fragments, 3, 11}, {1, fragments, 2, 9, true},
                          {1, fragments, 1, 3, true, 1}, {999999, nullptr, 0, 0}};
    for (const auto& scan : scans) {
        SrLanceReader* reader = nullptr;
        char* error = nullptr;
        int result;
        if (scan.limit) {
            int32_t state = -1;
            SrLanceReaderOptions options{};
            options.struct_size = sizeof(options);
            options.scan.struct_size = sizeof(options.scan);
            options.scan.fragment_ids = scan.ids;
            options.scan.fragment_count = 1;
            options.scan.filter = {"id >= 3", 7};
            options.limit = scan.limit;
            options.dataset_cache_max_entries = 4;
            options.dataset_cache_ttl_seconds = 60;
            options.dataset_cache_status = &state;
            result = sr_lance_reader_open_with_reader_options(uri, scan.version, &options, &id, 1, 2, 0, nullptr,
                                                              0, {nullptr, nullptr}, &reader, &error);
            assert(state == SR_LANCE_DATASET_MISS);
        } else if (scan.filtered) {
            SrLanceScanOptions options{};
            options.struct_size = sizeof(options);
            options.fragment_ids = scan.ids;
            options.fragment_count = 2;
            options.filter = {"id >= 3", 7};
            result = sr_lance_reader_open_with_options(uri, scan.version, &options, &id, 1, 2, 0, nullptr, 0,
                                                       {nullptr, nullptr}, &reader, &error);
        } else if (scan.ids) {
            result = sr_lance_reader_open_fragments(uri, scan.version, scan.ids, 2, &id, 1, 2, 0, nullptr, 0,
                                                    {nullptr, nullptr}, &reader, &error);
        } else {
            result = sr_lance_reader_open(uri, scan.version, &id, 1, 2, 0, nullptr, 0, {nullptr, nullptr},
                                          &reader, &error);
        }
        if (scan.version == 999999) {
            assert(result == SR_LANCE_ERROR && reader == nullptr && error != nullptr);
            sr_lance_free_error(error);
            continue;
        }
        if (result != SR_LANCE_NEXT_BATCH) {
            std::cerr << (error ? error : "open failed") << '\n';
            return 1;
        }
        assert(sr_lance_reader_version(reader) == scan.version);
        int64_t rows = 0, sum = 0;
        auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(30);
        for (;;) {
            assert(std::chrono::steady_clock::now() < deadline);
            ArrowArray array{};
            ArrowSchema schema{};
            result = sr_lance_reader_next(reader, &array, &schema, &error);
            if (result == SR_LANCE_NEXT_PENDING) {
                std::this_thread::sleep_for(std::chrono::milliseconds(1));
                continue;
            }
            if (result == SR_LANCE_NEXT_EOF) break;
            assert(result == SR_LANCE_NEXT_BATCH && array.n_children == 1);
            assert(std::strcmp(schema.children[0]->format, "i") == 0);
            auto* values = static_cast<const int32_t*>(array.children[0]->buffers[1]);
            for (int64_t row = 0; row < array.length; ++row) sum += values[array.children[0]->offset + row];
            rows += array.length;
            array.release(&array);
            schema.release(&schema);
        }
        assert(rows == scan.rows && sum == scan.sum);
        sr_lance_reader_close(reader);
    }
    std::cout << "Full and fragment scans and missing-version rejection passed through the published C ABI\n";
}
