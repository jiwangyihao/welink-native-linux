#!/usr/bin/env python3
"""Build and exercise the real synchronous native-image asset reader.

Uses the production manifest-header generator and the actual checker source with
small authored assets, never proprietary config data or an implementation mock.
The driver loads the checker from an application layout and calls the ABI before
any initialization, callback registration or event-loop pump. The caller may
select ia32 compiler/dependency flags; default compilation uses the host ABI.
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "NativeBuild"))
from assemble_app import manifest_header


CONFIG = b'["{\\"name\\":\\"asset-reader-regression\\",\\"version\\":1}"]\n'
ASSETS = {
    "pedestal/config.json": CONFIG,
    "assets/deep/binary.dat": bytes(range(256)) * 513 + b"\x00end",
    "assets/empty.dat": b"",
}
LIMIT = 1024 * 1024

DRIVER_C = r'''
#define _GNU_SOURCE
#include "pedestal_integrity.h"
#include <dirent.h>
#include <dlfcn.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define REQUIRE(condition) do { if(!(condition)) { \
    fprintf(stderr,"asset-reader assertion failed at line %d: %s\n",__LINE__,#condition); \
    exit(1); \
} } while(0)

typedef int (*read_asset_fn)(const char *,size_t,void **,size_t *);
typedef void (*release_asset_fn)(void *);

static size_t entries(const char *path)
{
    DIR *directory=opendir(path);
    REQUIRE(directory);
    size_t count=0;
    struct dirent *entry;
    while((entry=readdir(directory))) {
        if(strcmp(entry->d_name,".") && strcmp(entry->d_name,"..")) count++;
    }
    REQUIRE(!closedir(directory));
    return count;
}

static void compare_bytes(const void *data,size_t length,const char *path)
{
    REQUIRE(data);
    FILE *file=fopen(path,"rb");
    REQUIRE(file);
    unsigned char chunk[4096];
    size_t offset=0,count;
    while((count=fread(chunk,1,sizeof(chunk),file))) {
        REQUIRE(offset<=length && count<=length-offset);
        REQUIRE(!memcmp((const unsigned char *)data+offset,chunk,count));
        offset+=count;
    }
    REQUIRE(!ferror(file) && offset==length);
    REQUIRE(!fclose(file));
}

int main(int argc,char **argv)
{
    REQUIRE(argc==8);
    void *library=dlopen(argv[1],RTLD_NOW|RTLD_LOCAL);
    if(!library) { fprintf(stderr,"%s\n",dlerror()); return 1; }
    read_asset_fn read_asset=(read_asset_fn)dlsym(library,"pedestal_integrity_read_asset");
    release_asset_fn release_asset=(release_asset_fn)dlsym(library,"pedestal_integrity_release_asset");
    REQUIRE(read_asset && release_asset);
    REQUIRE(dlsym(library,"pedestal_integrity_execute"));
    REQUIRE(dlsym(library,"pedestal_integrity_dispatch"));
    REQUIRE(dlsym(library,"pedestal_integrity_shutdown"));
    size_t descriptors=entries("/proc/self/fd"),threads=entries("/proc/self/task");
    char *end=NULL;
    uintmax_t parsed=strtoumax(argv[3],&end,10);
    REQUIRE(end && !*end && parsed<=SIZE_MAX);
    size_t limit=(size_t)parsed;
    const char *mode=argv[6],*relative=argv[2];
    if(!strcmp(mode,"null-path")) relative=NULL;
    if(!strcmp(mode,"huge-limit")) limit=SIZE_MAX;
    void *data=(void *)(uintptr_t)1;
    size_t length=SIZE_MAX;
    void **output=!strcmp(mode,"null-data") || !strcmp(mode,"null-both")?NULL:&data;
    size_t *output_length=!strcmp(mode,"null-length") || !strcmp(mode,"null-both")?NULL:&length;
    int expected=atoi(argv[4]);
    int result=read_asset(relative,limit,output,output_length);
    if(result!=expected) fprintf(stderr,"expected %d, received %d\n",expected,result);
    REQUIRE(result==expected);
    if(!result) {
        REQUIRE(output && output_length && data && length<=limit);
        if(strcmp(argv[7],"-")) {
            FILE *file=fopen(argv[7],"wb");
            static const char changed[]="changed-after-read\n";
            REQUIRE(file);
            REQUIRE(fwrite(changed,1,sizeof(changed)-1,file)==sizeof(changed)-1);
            REQUIRE(!fclose(file));
        }
        compare_bytes(data,length,argv[5]);
        release_asset(data);
        if(strcmp(argv[7],"-")) {
            data=(void *)(uintptr_t)1; length=SIZE_MAX;
            REQUIRE(read_asset(relative,limit,&data,&length)==101);
            REQUIRE(!data && !length);
        }
    } else {
        if(output) REQUIRE(!data);
        if(output_length) REQUIRE(!length);
    }
    release_asset(NULL);
    REQUIRE(entries("/proc/self/fd")==descriptors);
    REQUIRE(entries("/proc/self/task")==threads);
    /* No worker was started; keep the loaded ABI pinned until process exit. */
    return 0;
}
'''


def run(command, **kwargs):
    return subprocess.run([str(item) for item in command], check=True, **kwargs)


def build(args, base: Path, app: Path) -> tuple[Path, Path, Path]:
    build_dir = base / "build"
    build_dir.mkdir()
    # Isolate the generated test header from any private source-tree baseline.
    for source in (ROOT / "native_rpc.h", ROOT / "LoginSecurity/pedestal_integrity.c",
                   ROOT / "LoginSecurity/pedestal_integrity.h"):
        shutil.copy2(source, build_dir / source.name)
    header = build_dir / "native_integrity_manifest.h"
    trusted = {name: hashlib.sha256(data).hexdigest() for name, data in ASSETS.items()}
    header.write_bytes(manifest_header(trusted, "authored-asset-reader-regression"))
    driver_source = build_dir / "driver.c"
    driver_source.write_text(DRIVER_C)
    packages = ["openssl"]
    json_flags = []
    if args.json_c_dir:
        prefix = args.json_c_dir.resolve(strict=True)
        json_flags = ["-I" + str(prefix / "include"), str(prefix / "lib/libjson-c.a")]
    else:
        packages.append("json-c")
    dependency_flags = shlex.split(subprocess.check_output(
        ["pkg-config", "--cflags", "--libs", *packages], text=True))
    cc = shlex.split(args.cc)
    common = ["-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror", "-pthread",
              "-fvisibility=hidden", "-I" + str(build_dir), *shlex.split(args.cflags)]
    libraries = [*json_flags, *dependency_flags, *shlex.split(args.ldflags),
                 "-Wl,-z,defs", "-Wl,--exclude-libs,ALL", "-lm", "-ldl"]
    library = app / "native/lib/sqlite_plugin.dll.so"
    library.parent.mkdir(parents=True)
    run([*cc, *common, "-shared", "-fPIC", "-DPEDESTAL_NATIVE_INTEGRITY",
         build_dir / "pedestal_integrity.c", *libraries, "-o", library])
    driver = build_dir / "asset-reader-driver"
    run([*cc, *common, driver_source, *libraries, "-o", driver])
    return driver, library, header


def verify(args, base: Path):
    app = base / "image/resources/app"
    golden = base / "golden"
    unrelated = base / "unrelated-cwd"
    for tree in (app, golden, unrelated):
        for relative, data in ASSETS.items():
            path = tree / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    driver, library, header = build(args, base, app)
    count = 0

    def probe(relative="pedestal/config.json", expected=0, *, limit=LIMIT,
              mode="normal", mutate=None):
        nonlocal count
        run([driver, library, relative, limit, expected, golden / relative,
             mode, mutate or "-"], cwd=unrelated, timeout=10)
        count += 1

    # No native/database init or callbacks: the bytes must be available immediately.
    for relative, data in ASSETS.items():
        probe(relative, limit=max(1, len(data)))
        if data:
            probe(relative, 102, limit=len(data)-1)
    for mode in ("null-path", "null-data", "null-length", "null-both", "huge-limit"):
        probe(expected=102, mode=mode)
    probe(expected=102, limit=0)
    probe("assets/empty.dat", 102, limit=0)
    for relative in ("", ".", "..", "../pedestal/config.json", "pedestal/../pedestal/config.json",
                     "pedestal/./config.json", "pedestal//config.json", "pedestal/config.json/",
                     "pedestal\\config.json", str(app / "pedestal/config.json"), "x" * 4096):
        probe(relative, 102)
    unlisted = app / "pedestal/not-in-manifest.json"
    unlisted.write_bytes(CONFIG)
    probe("pedestal/not-in-manifest.json", 102)

    config = app / "pedestal/config.json"
    config.write_bytes(CONFIG.replace(b"version", b"Version"))
    # Neither a runtime sidecar nor rewriting the build header can authorize tampering.
    changed = {name: hashlib.sha256((app / name).read_bytes()).hexdigest() for name in ASSETS}
    sidecar = manifest_header(changed, "untrusted-runtime-replacement")
    (app / "native_integrity_manifest.h").write_bytes(sidecar)
    header.write_bytes(sidecar)
    probe(expected=101)
    config.write_bytes(CONFIG[:-1])
    probe(expected=101)
    config.write_bytes(CONFIG + b"extra")
    probe(expected=101)
    config.write_bytes(b"x" * (LIMIT + 1))
    probe(expected=102)
    config.unlink()
    probe(expected=102)  # Healthy cwd and golden copies are not an application root.
    config.mkdir()
    probe(expected=102)
    config.rmdir()
    os.mkfifo(config)
    probe(expected=102)  # Must not block opening a nonregular file.
    config.unlink()
    for target in (unlisted, golden / "pedestal/config.json"):
        config.symlink_to(target)
        probe(expected=102)  # Reject even symlinks to byte-identical regular files.
        config.unlink()
    config.write_bytes(CONFIG)

    pedestal = app / "pedestal"
    pedestal.rename(app / "saved-pedestal")
    for target in (app / "saved-pedestal", golden / "pedestal"):
        pedestal.symlink_to(target, target_is_directory=True)
        probe(expected=102)
        pedestal.unlink()
    (app / "saved-pedestal").rename(pedestal)
    deep = app / "assets/deep"
    deep.rename(app / "assets/saved-deep")
    deep.symlink_to(app / "assets/saved-deep", target_is_directory=True)
    probe("assets/deep/binary.dat", 102)
    deep.unlink()
    (app / "assets/saved-deep").rename(deep)

    # A successful buffer is a stable snapshot; a second call must see the change.
    probe(mutate=config)
    config.write_bytes(CONFIG)
    probe()
    print(f"Verified native asset-reader boundary: {count} real-library cases")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cc", default=os.environ.get("CC", "cc"))
    parser.add_argument("--cflags", default=os.environ.get("CFLAGS", ""),
                        help="compiler/target flags, e.g. --cflags=-m32")
    parser.add_argument("--ldflags", default=os.environ.get("LDFLAGS", ""))
    parser.add_argument("--json-c-dir", type=Path,
                        help="optional private JSON-C prefix (include/ and lib/libjson-c.a)")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="welink-asset-reader-") as temporary:
        verify(args, Path(temporary))


if __name__ == "__main__":
    main()
