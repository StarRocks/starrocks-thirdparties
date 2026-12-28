/*
 * Copyright 2021-present StarRocks, Inc. All rights reserved.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     https://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

/*
 * Clean-runtime dlopen smoke checker for paimon-cpp shared libraries.
 *
 * Compiled inside the builder container (so its own glibc requirement matches
 * the package's build OS) and executed inside each supported target runtime
 * container with --network none to verify every .so loads with RTLD_NOW |
 * RTLD_LOCAL via $ORIGIN (with LD_LIBRARY_PATH unset on stock runtimes, or
 * restricted to only the paired cxx-runtime libraries on centos7).
 *
 * Libraries are intentionally never dlclose()d: paimon-cpp plugins register
 * themselves into libpaimon's global FactoryCreator singleton via static
 * constructors, and unloading/reloading triggers duplicate registration.
 */

#define _POSIX_C_SOURCE 200809L

#include <dlfcn.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>

#ifndef PATH_MAX
#define PATH_MAX 4096
#endif

int main(int argc, char** argv) {
    if (argc < 3) {
        fprintf(stderr, "Usage: %s <lib_dir> <lib1.so> [lib2.so ...]\n", argv[0]);
        return 2;
    }

    const char* lib_dir = argv[1];
    int loaded = 0;

    for (int i = 2; i < argc; ++i) {
        char path[PATH_MAX];
        int written = snprintf(path, sizeof(path), "%s/%s", lib_dir, argv[i]);
        if (written < 0 || (size_t)written >= sizeof(path)) {
            fprintf(stderr, "Library path too long: %s/%s\n", lib_dir, argv[i]);
            return 1;
        }

        dlerror();
        void* handle = dlopen(path, RTLD_NOW | RTLD_LOCAL);
        if (handle == NULL) {
            const char* err = dlerror();
            fprintf(stderr, "dlopen(%s) failed: %s\n", path, err ? err : "unknown error");
            return 1;
        }
        ++loaded;
    }

    printf("OK: loaded %d shared libraries from %s\n", loaded, lib_dir);
    return 0;
}
