# Building the native Linux port

This repository contains the native port and build recipes, **not the commercial client**. `NativeBuild/full_build.py` obtains the exact pinned inputs from their publishers (or verifies lawfully supplied original archives), compiles the real native libraries/workers and FFI, prepares the application, builds its manifest-specific integrity checker, and finalizes a usable image. No existing client, extracted source cache, account, or developer workspace is a build prerequisite. Building and running proprietary inputs still requires the applicable rights; a successful build is not desktop or account acceptance.

The HIT examples below use `hit-native-linux-ia32-r45.18`; ordinary WeLink uses its separate `welink-native-linux-ia32-r46.N` identity and explicit input/override locks shown below. Do not substitute a stock x64 Electron build: the user-supplied cached bytecode requires the recorded ia32 Electron/V8 configuration. Source availability is not a claim that the obsolete Electron 22 runtime is secure for arbitrary content.

## Host prerequisites

For the self-contained build use an x86_64 Linux host with Python **3.12 or later**, Node.js **20.19.0** (or a compatible Node 20+), npm, Bash, GNU make, CMake 3.16+, pkg-config, GNU binutils, `dpkg-deb`, tar/xz, **innoextract 1.9 or later**, and a C/C++ host toolchain. On Ubuntu 24.04 the build tools can be installed explicitly:

```sh
sudo apt-get update
sudo apt-get install --yes build-essential cmake pkg-config python3 xz-utils binutils git curl ca-certificates innoextract
```

Install Node/npm separately from a trusted distribution. Bootstrap never installs host packages and never executes Debian maintainer scripts or npm lifecycle scripts. It extracts pinned packages into an isolated prefix. Native dependencies use Debian 13/Trixie ia32; the FFI and Electron compiler sysroot is the separately pinned Bullseye ia32 sysroot. These are deliberately not interchangeable.

Compilation on an x86_64 host does not require executing ia32 programs. Running the result requires an ia32 glibc loader with the GLIBC symbol versions printed by `assemble_app.py`; a Debian 13 desktop with `libc6:i386` is the intended native-dependency baseline. The image does not bundle a competing glibc or loader. Display, audio, GPU and desktop-service requirements still apply to application acceptance.

Graphics dependencies are explicit host/container requirements: the image does
not bundle `libgbm.so.1` or `libdrm.so.2`. Debian-family runtime environments need
`libgbm1:i386`, `libdrm2:i386`, and `libgl1-mesa-dri:i386` with their matching
package-managed backends. Enable the i386 package architecture explicitly if it
is not already available; the launcher never enables architectures or upgrades
graphics packages. APM must satisfy these dependencies inside its container,
not by overlaying libraries from the outer host. Other runtime dependencies
remain part of the verified image closure.

APM conversion pins graphics packages already installed in the selected base.
If its repositories cannot resolve matching multi-architecture packages without
changing those versions, conversion refuses rather than upgrading the base.
Prepare a consistent base/repository explicitly; the builder does not change
repository priorities or relax the pinned versions.

In-client updates additionally require system Python 3, OpenSSL (`/usr/bin/openssl`), `systemd-run` with a working user session, and polkit's `pkexec` with a graphical authorization agent when sandbox authorization is needed. On a Debian-family desktop these are normally supplied by `python3`, `openssl`, `systemd`, `polkitd` and `pkexec`. The application can be launched directly, but its updater supervisor uses the user service manager to survive old-app exit. Build acquisition never disables TLS or the Chromium sandbox, runs the Windows installer, or requests root installation of the application.

Use a checkout path without whitespace for GNU make's existing source layout. All commands below start at the repository root.

## Precompiled DEB and APM packages

`Packaging/build_deb.py` builds an amd64 Debian package in the Spark/Deepin
`/opt/apps/PACKAGE` layout, with standard desktop/icon entries. HIT uses
`cn.edu.hit.welink.native`; ordinary WeLink uses `io.github.jiwangyihao.welink.native`.
It consumes a finalized image and the exact verified `image-inputs` directory,
derives the product from their identities, and rejects a conflicting `--product`.
It does not compile on the end user's machine or require an existing native release.

```sh
python3 Packaging/build_deb.py \
  --image "$BUILD/image" --inputs "$BUILD/image-inputs" \
  --source-commit "$SOURCE_COMMIT" --output "$OUT"
# Run on a build machine with APM and its amber-pm-trixie base installed:
bash Packaging/build_apm.sh \
  --deb "$OUT/cn.edu.hit.welink.native_45.18-1_amd64.deb" --output "$OUT"
```

For ordinary WeLink, pass `--product welink` to both builders and give the APM
builder `io.github.jiwangyihao.welink.native_46.0-1_amd64.deb` for the `r46.0`
release. Its launcher is `welink-native-standard`; HIT retains `welink-native`.

These are system-package commands; a user-local launcher can have a different
basename. Resolve the actual launcher and `.native-product.json` before choosing
an image or account directory. Normal HIT data belongs under
`~/.local/share/hit-welink-native/profile`; normal WeLink data belongs under
`~/.local/share/welink-native/profile`. A user's daily HIT APP is not a daily
WeLink installation and is not collateral for an ordinary-WeLink test. Do not
stop, activate, migrate, or modify HIT while upgrading the separate WeLink target;
preserve HIT's launchers and existing protocol defaults as well.

The public seed contains first-party/open-source binaries and minimal adaptation
recipes. Unchanged proprietary files and provider/model input bytes are references
to hash-pinned lawful upstream inputs, never literal public payloads. New/changed
proprietary executables and near-whole upstream replacement literals are rejected.
Reconstruction must match every sealed image byte, link and executable mode.

The standard (non-APM) package uses the existing protected SUID sandbox, installed by dpkg;
one bounded privileged helper copies only that trusted sandbox to a private user
staging directory. Neither the full installer nor the application runs as root.
APM selects Chromium's nested user-namespace backend for windows that request
renderer sandboxing. The launcher does not append a global `--no-sandbox` flag
or retry with sandboxing disabled when namespace creation fails. Legacy vendor
Node-integrated renderers remain unsandboxed; this work does not claim complete
Chromium isolation of the client. Verify each relevant window's actual preferences,
process identity and kernel sandbox state rather than inferring them from startup flags.
APM has its own launcher, profile and release directory and must remain inside the
container for warm activation, URLs, autostart and update/restart.

For real-account acceptance, prefer an in-place normal WeLink upgrade using the
real HOME and its existing persistent WeLink directory. Moving to a new APM
profile does not establish that the normal installation has lost authentication.
Do not substitute a blank HOME/profile or ask for repeated login to work around
a runtime issue. Reuse only the same product's directory in place; a verified
upstream-asset cache may be shared, but HIT, Wine, or other profiles' account data
must not be copied into it.

Before extracting converter output, the APM builder translates kernel `0:0`
whiteouts into empty OCI `.wh.*` files, retaining file deletions and opaque
directories without requiring device creation during installation. Other special
files and conflicting marker content are rejected rather than discarded.
`python3 Packaging/verify_apm_layer.py` checks this archive boundary; actual APM
installation, layered visibility and nested sandbox acceptance are still required.

First user launch asks for upstream-use authorization and can acquire the fixed
inputs itself. For lawful offline inputs, run `welink-native-setup` (HIT) or
`welink-native-standard-setup` (ordinary WeLink) with
`--accept-vendor-terms --vendor-installer FILE --hrtc-bundle FILE
--background-archive FILE --background-license FILE`; `--no-launch` prepares and
activates without opening WeLink. Do not run either entry as root. Package removal
retains user images, profiles and backups rather than walking or deleting homes.

The package manages public bootstrap components; in-client signed updates manage
the user's application images. Existing running sessions are not terminated by
package installation or activation. A currently running application must exit
normally before the package bootstrap can switch its per-user desktop entry.

Activation revalidates `.native-product.json` under the exclusive profile gate
before backing up data or changing desktop entries. A valid current native
profile does not require the legacy `.welink-native-profile` marker; legacy
ownership evidence is handled by the shared product validator. Do not create
marker files manually to bypass an identity failure.

## One-command complete image build

Read the [HIT application distribution page](https://app.hit.edu.cn/) and the applicable Huawei/provider terms first. `--accept-vendor-terms` is your explicit confirmation of authorization to obtain and use those inputs, **not** a license grant or a redistribution permission.

From a new checkout, after installing the host prerequisites:

```sh
python3 NativeBuild/full_build.py \
  --work "$PWD/.work/full-build" \
  --cache "$PWD/.inputs/full-build-archives" \
  --build-id hit-native-linux-ia32-r45.18 \
  --accept-vendor-terms --jobs 2
```

For ordinary **WeLink 7.59.1**, use the ordinary locks rather than renaming a HIT image.
Review the [Huawei WeLink download page](https://www.huaweicloud.com/product/welink-download.html)
and applicable terms before accepting acquisition:

```sh
python3 NativeBuild/full_build.py \
  --work "$PWD/.work/full-build-welink" \
  --cache "$PWD/.inputs/full-build-archives" \
  --input-lock NativeBuild/image-inputs.welink.lock.json \
  --overrides-manifest NativeBuild/vendor-overrides.welink.json \
  --build-id welink-native-linux-ia32-r46.1 \
  --accept-vendor-terms --jobs 2
```

The ordinary lock pins installer **7.59.1.612** (embedded frontend **7.59.1**),
317,204,456 bytes, SHA-256
`8c702e5dd83fbb1e8c2ee6564be41212abc4dd3f2600fccba993b5a3856cf217`.
Its original module definitions are acquired as data and included in the compiled
native integrity manifest. The original main process's same-image
`resources/bin/pedestal/wk_login.dll` identifier maps only to that verified
`pedestal/config.json`; no Windows library is loaded and no Windows signature
verification is claimed. Package, profile and update identities remain separate
from HIT.

The same installer payload supplies the hash/size-pinned
`resources/bin/globalSearch/data/pinyin.txt`. Acquisition stages it at
`providers/globalSearch/data/pinyin.txt`; assembly keeps it under
`resources/app/native/vendor/globalSearch/data/pinyin.txt`. This is an unchanged
private provider input, not first-party source or a literal Debian/APM payload.
The package recipe requires authorized acquisition to reconstruct it.

Choose the build ID deliberately for the source/release being built. The default `--runtime-mode binary` uses the project's [published custom Electron dependency](https://github.com/jiwangyihao/welink-native-linux/releases/tag/runtime-electron-22.3.26-ia32-v1), verified against `NativeBuild/electron-runtime/runtime-binary.lock.json`. It does **not** claim to compile Chromium. It does compile this checkout's native implementations and genuine FFI addons. The dependency archive contains the open-source runtime and notices, not the commercial client, provider bundle, models, or account data.

The command performs all of these required steps:

1. Hash/size-verify the selected original installer without executing Windows code: extract HIT with `innoextract`, or recover ordinary WeLink's pinned PE archive, ASAR, original module configuration and search dictionary using its explicit input lock.
2. Acquire the exact HRTC chunk, MediaPipe archive, and original MediaPipe license; verify every required model/WASM/JavaScript asset against the existing manifest.
3. Acquire the custom runtime archive and verify its source-lock/build-arguments identities; extract it freshly and normalize the distribution's `chrome-sandbox` filename to the assembler's `chrome_sandbox` input. Setuid bits are not imported from archives.
4. Bootstrap pinned compiler/sysroots, native dependencies, JSON-C and SQLite3MC, FFI source archives/notices, runtime packages, and a fresh locked meeting-management npm tree. No npm lifecycle scripts or package maintainer scripts are run.
5. Compile every non-checker native target and both real FFI addons; reconstruct private overrides from the exact original vendor files.
6. Run `assemble_app.py prepare`, compile `sqlite_plugin.dll.so` against **that prepared image's generated manifest**, then run `assemble_app.py finalize`. A placeholder checker or manually invented manifest is never used.

Success prints the image at `.work/full-build/image` and build-side input provenance at `.work/full-build/build-inputs.json`. The workspace also retains the real checker header and immutable preparation records under `integrity/`. No application is started; no profile, desktop launcher, MIME default, or running client is changed.

`--work` must **not exist**, including after a failed build. Use a different workspace for each attempt; partial outputs remain diagnostic failures, never reusable trusted inputs. The separate cache contains original archives, each reverified before use; it may be shared between builds. All extracted inputs, generated overrides, objects and npm installations are fresh and workspace-local. Existing repository `vendor/`, `Conference/vendor` provider files, `.inputs` extracted trees, `NativeIntegration/app-overrides`, and old images are not selected by the full builder.

To compile the custom Electron/Chromium runtime from source as well:

```sh
python3 NativeBuild/full_build.py \
  --work "$PWD/.work/full-source-build" \
  --cache "$PWD/.inputs/full-build-archives" \
  --build-id hit-native-linux-ia32-r45.18 \
  --runtime-mode source --accept-vendor-terms --jobs 2
```

Source-runtime mode clones the pinned depot_tools revision into the new workspace, runs the existing source-preparation/patch recipe, acquires the pinned ia32 toolchain, and builds `electron:electron_dist_zip` with GN/autoninja before assembling the image. It does not accept an existing Chromium checkout or a prebuilt runtime override. Install the additional [Electron Linux source-build prerequisites](https://www.electronjs.org/docs/latest/development/build-instructions-linux) before selecting it; Chromium 108 needs compatible host tools and substantial disk/memory. See the source-runtime details below.

### Exact acquisition provenance and authorized local inputs

`NativeBuild/image-inputs.lock.json` pins these actual publisher artifacts. Neither a moving “latest” version nor a different generic WeLink installer is accepted:

| Input | Authoritative discovery and exact bytes |
| --- | --- |
| HIT APP Windows **7.47.6.95** | The Windows button on [app.hit.edu.cn](https://app.hit.edu.cn/) links [this exact Huawei CDN installer](https://cdn02.welink.huaweicloud.com/appstore/file/web/free/down/042c58f954f04f60aa7cc242e2a1e33a/HIT%20APP_Win_custom_202412060307_3848_7_47_6_95.exe). 301,766,336 bytes; SHA-256 `5e90fc8822af697a50617daab233a42aedc98787c9564f9dbe05b782072f9c10`. The website's visible version label can differ from its actual link; the installer and embedded package version are the pin. |
| HRTC **1.10.96** | Huawei's [meeting asset manifest](https://meeting.huaweicloud.com/webrtc/asset-manifest.json) lists `static/js/12.eb3d2838.chunk.js`, acquired [unchanged from the provider](https://meeting.huaweicloud.com/webrtc/static/js/12.eb3d2838.chunk.js) and locally named `hrtc-12.eb3d2838.js`. 597,966 bytes; SHA-256 `ac223517d8cd516c2113181a5035093c9f30680380a61c518d08e79fd6c535f4`. |
| MediaPipe Selfie Segmentation **0.1.1675465747** | The [official npm version metadata](https://registry.npmjs.org/@mediapipe/selfie_segmentation/0.1.1675465747) identifies the [exact archive](https://registry.npmjs.org/@mediapipe/selfie_segmentation/-/selfie_segmentation-0.1.1675465747.tgz) and SHA-512 integrity string. 4,049,373 bytes; SHA-256 `7767b33eaa68990ee06c28bbb89f39a13a47ebb07ff0f1fd4947d9e817bb9bf9`. Both hashes are checked. |
| Original MediaPipe license | The package declares Apache-2.0 but omits the license file. Acquire the [upstream v0.10.0 LICENSE](https://raw.githubusercontent.com/google-ai-edge/mediapipe/v0.10.0/LICENSE), 12,331 bytes, SHA-256 `8707eef0533987efc5b155d64761eeb6e20793f50b9bd1a68dad1cf4719d0ed8`. Preserve it with the unmodified assets. |

The recorded custom-background integrity manifest is metadata, not redistributed model data. Its SHA-256 remains `96ee5943a35ab3888fcf75ac84ab239ada21d9e6705cf4134122aa3dba1f691e`; acquisition copies it byte-for-byte and checks its nine asset hashes. No background model is fetched at application runtime.

The publisher URLs above served the pinned bytes during acquisition research without authentication. That does not imply permission for every use or permanent availability. If an organization/upstream later requires authentication, visit the legitimate publisher page in your own browser and use its normal authorized download flow, or request the **exact pinned version** from the organization's administrator. Never supply credentials to an alternate mirror, bypass access controls, accept an HTML login response as an installer, or replace the lock with an arbitrary new hash.

The full builder supports these hash-checked local originals instead of those downloads:

```sh
python3 NativeBuild/full_build.py \
  --work "$PWD/.work/full-local-inputs" --cache "$PWD/.inputs/full-build-archives" \
  --build-id hit-native-linux-ia32-r45.18 --accept-vendor-terms \
  --vendor-installer /absolute/path/to/original-HIT-installer.exe \
  --hrtc-bundle /absolute/path/to/12.eb3d2838.chunk.js \
  --background-archive /absolute/path/to/selfie_segmentation-0.1.1675465747.tgz \
  --background-license /absolute/path/to/mediapipe-LICENSE \
  --runtime-archive /absolute/path/to/custom-electron-dist.zip
```

Each local flag is optional and only replaces acquisition of that exact artifact. Files are copied into the archive cache and reverified; arbitrary already-extracted vendor/runtime directories are not accepted. The runtime archive must match the project's binary lock, not a stock Electron download. Public compiler/dependency/npm inputs are still acquired normally. If the pinned original is no longer lawfully available, the build fails honestly; there is no dummy provider, empty model replacement, “skip verification”, or silently upgraded baseline.

For acquisition without compilation, use `python3 NativeBuild/acquire_image_inputs.py --output NEW_DIRECTORY --cache ARCHIVE_CACHE --accept-vendor-terms` with the same vendor/provider local-file options. It produces `vendor-app/`, `providers/` and the input lock copy, without executing the installer or starting the application.
For ordinary WeLink, also pass `--input-lock NativeBuild/image-inputs.welink.lock.json`; the default lock continues to select HIT.


## Clean source-only smoke

```sh
npm ci --ignore-scripts --no-audit --no-fund
npm run test:smoke
```

This checks first-party Python/JavaScript/shell syntax, JSON and acquisition lock consistency, and the existing offline issued-meeting-site registry test. It does **not** execute the commercial application, Electron, media SDKs or accounts, nor certify bytecode compatibility, login, meetings or the seal-specific integrity checker. Acorn is a locked local npm dependency; renderer verification scripts no longer reach into a developer's Electron tree.

The `source-smoke` CI job runs exactly this scope. The separate `native-build` job compiles the actual implementations and both FFI addons, then checks their ELF32/i386 headers without executing them. Neither job uploads releases, receives publication credentials, or represents a skipped vendor-dependent test as passing.

## Acquire and compile the public inputs

```sh
python3 NativeBuild/bootstrap.py \
  --component toolchain --component deps --component sources \
  --component ffi --component npm --component json-c

export WELINK_NATIVE_DEPS="$PWD/.inputs/native-deps"
export WELINK_ELECTRON_SOURCE="$PWD/.inputs/electron-toolchain"
export WELINK_JSON_PREFIX="$PWD/NativeBuild/json-c"
export WELINK_SQLITE_SOURCE="$PWD/vendor/sqlite3mc-1.4.6"

./build.sh .work/native-libs native-only
NativeBuild/build_ffi.sh \
  --build-dir .work/ffi --output .work/ffi-output \
  --electron-source "$WELINK_ELECTRON_SOURCE"
```

`native-only` builds all 16 non-checker libraries/workers. It does not create a fake integrity manifest. The remaining `sqlite_plugin.dll.so` target must be compiled after image preparation, as described below. FFI build output must be a new directory; it preserves the paired upstream ffi-napi 4.0.3/ref-napi 3.0.3 JavaScript and native code, real Linux ABI, and notices. It never loads a downloaded foreign prebuild or aliases unavailable proprietary FFI extensions.

The native checker is compiled with `PEDESTAL_NATIVE_INTEGRITY` and includes only the generated `native_integrity_manifest.h`; it does not require the vendor-derived whitebox tables. Legacy vendor-mode integrity/oracle experiments require a privately extracted `LoginSecurity/pedestal_integrity_vendor.h` from the exact lawfully obtained original binary. That optional input is ignored, is not distributed, and must not be supplied as a substitute for the native generated manifest or made a public-CI prerequisite.

`bootstrap.py` with no `--component` acquires all of the above plus the locked Electron runtime Debian packages. To acquire only those later:

```sh
python3 NativeBuild/bootstrap.py --component runtime
```

All downloads are HTTPS and verified before extraction:

* `NativeBuild/sources.lock.json`: JSON-C 0.19, SQLite3MC 1.4.6 / SQLite 3.39.1, Chromium's pinned LLVM compiler archive, and the Electron Bullseye ia32 sysroot (SHA-256).
* `NativeBuild/dependencies.lock.json`: exact Debian ia32 development/runtime package versions, URLs and SHA-256. Acquisition never re-resolves a moving APT package set.
* `NativeBuild/ffi/package-lock.json` plus `source-lock.json`: npm source archives (SHA-512), Electron 22.3.26 headers and legal notices (SHA-256), compiler identity, and ABI/compatibility boundaries. The source assembler excludes foreign `.node` prebuilds.
* Root `package-lock.json` and `Conference/vendor/management/package-lock.json`: Acorn and the existing pure-JavaScript meeting-management dependency tree. `npm ci --ignore-scripts --omit=optional` preserves the required `Conference/vendor/management/node_modules` layout.
* `NativeBuild/electron-runtime/packages.lock.json`: the original Debian snapshot runtime selection, including the supplementary D-Bus, accessibility, audio, keyring and keyboard libraries formerly held in a separate cache. `libgnome-keyring0` uses Debian Snapshot's immutable content address; every package is also SHA-256 checked. Package legal notices remain with the extracted inputs.

If a fixed Debian pool URL has been retired, its lock entry uses the official content-addressed Debian Snapshot file URL only after verifying the original SHA-256. This changes the acquisition location, not the package version, architecture or trusted bytes; a different package or checksum is not an acceptable substitute.

The lockfiles are the reviewed trust root. A missing upstream archive or hash mismatch fails the command; it is not replaced with another version. To update dependencies, deliberately update the pins and review the corresponding ABI, licensing and acceptance results. The full builder reuses only reverified original archives, never extracted trees. The lower-level bootstrap compares reused compiler, sysroot and source trees against fresh extraction of the pinned archive (including files, symlinks and executable bits), rather than trusting a stamp. Native dependency reuse requires the original recorded file inventory; legacy stamp-only or manually prepared prefixes must be replaced with fresh ones. Reproducible acquisition does not promise identical final binary bytes across arbitrary host tooling.

Electron runtime-package cache reuse checks every recorded file hash and symlink against the saved original inventory. A missing root/inventory, changed or added file, deleted file, or changed symlink fails without regenerating trusted metadata. Select a fresh runtime prefix to reacquire damaged inputs; a stamp alone is not evidence that an extracted runtime is intact.

### Explicit locations and existing caches

No developer-specific directory is a default. `bootstrap.py --help` exposes `--cache`, `--deps-prefix`, `--deps-archives`, `--toolchain-prefix`, `--json-prefix`, `--sqlite-source`, `--ffi-archives`, `--runtime-prefix`, `--runtime-archives`, `--work` and `--jobs`. The toolchain prefix has the same relative LLVM/sysroot layout as an Electron source checkout, but it does not need a built Electron executable to compile native C or FFI.

To use already prepared inputs instead of acquiring/building them again:

```sh
export WELINK_NATIVE_DEPS=/absolute/path/to/native-deps
export WELINK_ELECTRON_SOURCE=/absolute/path/to/electron/src
export WELINK_JSON_PREFIX=/absolute/path/to/json-c-prefix
export WELINK_SQLITE_SOURCE=/absolute/path/to/source-cache/vendor/sqlite3mc-1.4.6
./build.sh .work/native-libs native-only

NativeBuild/build_ffi.sh \
  --build-dir .work/ffi --output .work/ffi-output \
  --electron-source "$WELINK_ELECTRON_SOURCE" \
  --archives /absolute/path/to/verified-ffi-archives
```

`WELINK_SQLITE_SOURCE` selects both the SQLite3MC C source and its header include directory; a stale repository-local source tree must not shadow that explicit input. `WELINK_NATIVE_CC=/absolute/path/to/clang` can override the native C compiler; otherwise the explicit Electron/toolchain prefix supplies it, or `clang` is resolved from PATH. FFI intentionally verifies the pinned compiler and sysroot rather than accepting an arbitrary host compiler.

For direct make use the corresponding variables: `DEPS_ROOT`, `ELECTRON_SOURCE`, `NATIVE_CC`, `JSON_PREFIX`, `SQLITE_SOURCE`, `OUTPUT` and `INTEGRITY_INCLUDE`. The `NativeBuild/cc-ia32` wrapper uses `WELINK_NATIVE_DEPS`, `WELINK_ELECTRON_SOURCE` and optional `WELINK_NATIVE_CC` for the existing standalone C verification drivers. Changing compiler/dependency inputs requires a fresh native output directory; do not mix object caches across configurations.

An old FFI archive cache may lack the separately acquired legal notices. Populate it with `bootstrap.py --component ffi --ffi-archives DIR` before building, or use the default freshly acquired cache. No old cache is required by any command.

## Build the bytecode-compatible Electron runtime

This step is much larger than the native build and is what `full_build.py --runtime-mode source` orchestrates. It acquires upstream Electron/Chromium sources through `gclient`; the source repository does **not** contain a Chromium checkout or a prebuilt runtime. The separately published and hash-pinned binary dependency used by the default full build is an explicit alternative, not a claim to compile upstream Chromium. Follow the [Electron Linux build prerequisites](https://www.electronjs.org/docs/latest/development/build-instructions-linux) for the host; old Chromium 108 can require compatible versions of those host tools. These commands do not use an installed vendor client or account.

`NativeBuild/electron-runtime/source-lock.json` pins Electron **22.3.26**, Chromium **108.0.5359.215**, Node **16.17.1**, V8's upstream commit and the depot_tools revision. Electron's own hooks apply its checked-in upstream patch stack. The recipe verifies the exact resulting Git **tree** hashes, not machine-dependent patch-commit metadata, before applying our three small patches. The tracked `args.gn` is the actual ia32 build configuration (`use_v8_context_snapshot=false`). Upstream licenses govern the upstream sources and patch context; MPL-2.0 does not replace them.

```sh
mkdir -p .inputs .work
ROOT=$PWD
git clone https://chromium.googlesource.com/chromium/tools/depot_tools.git .inputs/depot_tools
git -C .inputs/depot_tools checkout --detach 7a339079d178fbc9c6f6230082843d6e00b2551f
python3 NativeBuild/electron-runtime/prepare_source.py \
  --checkout "$ROOT/.work/electron" --depot-tools "$ROOT/.inputs/depot_tools"

# gclient's host hooks may not acquire the ia32 sysroot; fetch the exact pin.
python3 NativeBuild/bootstrap.py --component toolchain \
  --toolchain-prefix "$ROOT/.work/electron/src"
export DEPOT_TOOLS_UPDATE=0
export PATH="$ROOT/.inputs/depot_tools:$PATH"
export SOURCE_DATE_EPOCH=1616074138
cd "$ROOT/.work/electron/src"
gn gen out/ia32
autoninja -C out/ia32 electron:electron_dist_zip
cd "$ROOT"
```

The source preparer requires a **new empty** checkout and never edits an existing source tree. The build must produce the runtime assets and legal notices enumerated by `assemble_app.py`; a partial build is not a usable runtime. Use `--electron-out "$ROOT/.work/electron/src/out/ia32"` when assembling.

The port patches enable Linux x86/libatomic linkage, select the correct non-context V8 snapshot, and preserve the existing **opt-in** `V8_ACCEPT_FOREIGN_FLAG_HASH` compatibility exception. A V8 flag hash is not a source signature or authenticity check. The exception does not prove arbitrary cached data is safe or compatible. Do not enable it for arbitrary downloaded code or untrusted bytecode. Only the exact trusted, lawfully supplied baseline accepted by the vendor-override recipe may be assembled; all ordinary asset hashes, manifest generation, and prepare/build/finalize integrity checks remain required. Source-only CI does not exercise that exception or certify the runtime against vendor bytecode.

## Vendor-dependent image preparation and acceptance

This section is **not run by public CI**. Prefer the full entry point above; the following shows the underlying phases for maintainers. It requires the public native/FFI inputs already built, the exact custom runtime (binary or source), and fresh paths. Acquire the proprietary/provider originals rather than pointing at an arbitrary installed application:

```sh
ROOT=$PWD
python3 NativeBuild/acquire_image_inputs.py \
  --output "$ROOT/.work/manual-inputs" --cache "$ROOT/.inputs/image-archives" \
  --accept-vendor-terms
VENDOR_APP="$ROOT/.work/manual-inputs/vendor-app"
PROVIDERS="$ROOT/.work/manual-inputs/providers"
ELECTRON_OUT=/absolute/path/to/verified-custom-runtime
IMAGE="$ROOT/.work/manual-image"
MANIFEST="$ROOT/.work/manual-integrity"
OVERRIDES="$ROOT/.work/manual-overrides"

python3 NativeBuild/prepare_overrides.py \
  --vendor-app "$VENDOR_APP" --output "$OVERRIDES"
python3 NativeBuild/bootstrap.py --component runtime --component npm

# Build the real non-checker implementations first; use the public-input
# environment and fresh FFI output described above.
./build.sh .work/manual-native-libs native-only

python3 NativeBuild/assemble_app.py prepare \
  --vendor-app "$VENDOR_APP" --vendor-overrides "$OVERRIDES" \
  --provider-inputs "$PROVIDERS" \
  --native-integration "$ROOT/NativeIntegration" --conference "$ROOT/Conference" \
  --management-input "$ROOT/Conference/vendor/management" \
  --sqlite-source "$WELINK_SQLITE_SOURCE" \
  --ffi-output "$ROOT/.work/ffi-output" --electron-out "$ELECTRON_OUT" \
  --native-libs "$ROOT/.work/manual-native-libs" --deps-prefix "$WELINK_NATIVE_DEPS" \
  --electron-prefix "$ROOT/.inputs/electron-runtime/root" \
  --output "$IMAGE" --manifest-dir "$MANIFEST" \
  --build-id hit-native-linux-ia32-r45.18 --native-license "$ROOT/LICENSE"

WELINK_NATIVE_INTEGRITY_INCLUDE="$MANIFEST" \
  ./build.sh .work/manual-native-libs sqlite_plugin.dll.so
python3 NativeBuild/assemble_app.py finalize \
  --output "$IMAGE" --manifest-dir "$MANIFEST" \
  --checker "$ROOT/.work/manual-native-libs/sqlite_plugin.dll.so"
```

Do not alter the prepared image between these phases or hand-generate a substitute header. If preparation fails it leaves a diagnostic partial output; choose fresh output/manifest paths rather than blessing or reusing it. Additional lawful runtime inputs can be passed through `--extra-runtime-prefix`, with real notices or an exact-hash `--notice-map` when required. They are not discovered from the developer's host library paths.

After finalization, acceptance is still separate. Relevant existing drivers include:

```sh
node NativeIntegration/verify_renderer_data.js --app "$IMAGE/resources/app"
node NativeIntegration/verify_renderer_repairs.js --app "$IMAGE/resources/app"
python3 NativeBuild/verify_desktop.py --image "$IMAGE" --output "$ROOT/.work/desktop-acceptance"
```

The renderer/static drivers require the exact assembled vendor files; the desktop driver starts the real application and needs an isolated graphical test session. Do not run it in a user's active profile or treat successful source compilation as its result. The storage oracle generator has explicit `--vendor-root`, `--wine-runtime`, `--cc`, `--bwrap` and `--output-dir` inputs and requires lawfully obtained original Windows DLLs; it is not a normal Linux build prerequisite. Its sandbox-internal `/tmp/work` and `/opt/wine` paths are not workstation cache defaults. No account, message, meeting, provider or live-network acceptance is implied by any build command above.

For an ordinary WeLink image, the search contract regression uses the genuine
ia32 FFI and native encrypted storage with new synthetic profiles. It does not
log in or access a real account. Use the same bundled library path as the image
launcher:

```sh
ELECTRON_RUN_AS_NODE=1 LD_LIBRARY_PATH="$IMAGE:$IMAGE/resources/app/native/lib/runtime" "$IMAGE/electron" Search/verify_search.js --app "$IMAGE/resources/app"
```

Passing this check does not replace real contact-search, message, file or meeting
acceptance in the application.

The separate first-convolution numerical oracle requires `--sdk-root /absolute/path/to/pinned/HwmSdk`; its original DLL/model inputs are private and are hash-checked before use. The HTTP bridge's isolated loopback verifier requires an explicit `--electron /absolute/path/to/custom/ia32/electron` alongside `--library` and `--ffi`. Neither verifier falls back to a workstation-specific vendor/runtime directory.

## Isolated synthetic media acceptance

`NativeBuild/validation/tier0_media/cli.py` prepares controlled sources and a
finite, synthetic-only Linux acceptance runtime. It is not an installed app
launcher, a device provisioner, or a substitute for real two-peer acceptance.
No command grants authentication or media permissions automatically.

The empty-profile renderer plan below is a development proof, not a user account
acceptance window. When validating an existing login, use the normal persistent
installation, real HOME, and original product-owned profile while isolating the
synthetic media routes. Do not create an empty substitute or a separate proof
window merely to satisfy an account-workflow prerequisite. Inspect the actual
application and report each renderer's real privilege rather than inventing a
sandboxed SSO view in an already-authenticated session. Only report authentication
as required after the normal persistent application itself shows that it is needed;
the presence of cookies alone does not prove that a session is valid.

For the persistent workflow, generate ownership metadata with `persistent-runtime`
using explicit `--home`, `--image`, `--profile`, and `--out` paths. Select the
`persistent_schema` reported by `config-schema` and embed that descriptor under
`persistent`. After `prepare`, create and execute only the synthetic `--mode probe`
plan, then `approve` with its `--probe-root` and `--parent-verified` run identity;
do not supply `--renderer-root`. The subsequent `--mode run` plan observes the
actual persistent application before enabling record controls. Admission of the
owned application PID to synthetic routes is not proof of login or reception.

The build and offline checks do not need a client bridge or media devices:

```sh
MEDIA=NativeBuild/validation/tier0_media/cli.py
mkdir -p .work
BUILD_PARENT=$(mktemp -d "$PWD/.work/tier0-native-XXXXXX")
python3 -I -B "$MEDIA" dependencies
python3 -I -B "$MEDIA" build --out "$BUILD_PARENT/native"
"$BUILD_PARENT/native/exact-rx-cases"
python3 -I -B "$MEDIA" self-test

FIXTURE_PARENT=$(mktemp -d "$PWD/.work/tier0-fixtures-XXXXXX")
python3 -I -B "$MEDIA" fixtures --run-id TIER0-PREVIEW \
  --out "$FIXTURE_PARENT/source" --ffmpeg /usr/bin/ffmpeg
```

The native build needs matching PipeWire/SPA headers and a linkable library.
For packages extracted into a private dependency overlay, add
`--sysroot "$DEPS" --pkg-config-libdir "$DEPS/usr/lib/x86_64-linux-gnu/pkgconfig:$DEPS/usr/share/pkgconfig"`
to `build`; use the matching runtime library path when running its output.
This is a pkg-config overlay, not a replacement libc/compiler sysroot. Nothing
is downloaded or installed by the CLI. Build for the target's compatible ABI
before deployment rather than assuming another host's binaries are portable.

`fixtures` and live `prepare` use the same generator: a session-coded 12-second
48-kHz mono PCM16 WAV and a labeled 640×360, 15-fps video with a frame counter.
The output directory must be new. `fixtures.json` records real file hashes and
explicitly sets runtime readiness and peer acceptance to false; it is not a
session or launch approval. Native no-device cases model backend calls; policy
cases exercise fail-closed decisions. Neither establishes live routing.

Live preparation requires an explicitly configured non-root desktop UID, the
original image/profile, a current X11 display/Xauthority path, an already
provisioned exclusive-capability V4L2 loopback endpoint, and the actual native
build. Run `config-schema` for all required fields and reviewed executable
hashes. The runtime requires x86-64 Linux, unprivileged namespaces, Landlock
ABI 6 or newer, seccomp and pidfds. Physical devices, shared media services and
default/alternate-source fallback are not permitted.

Use fresh absolute output paths beneath the configured private artifact root:

1. `prepare --config "$PRIVATE_CONFIG" --out "$SESSION"` generates sources and
   binds the session to the current boot, configuration, code, native build,
   complete image and a fresh nonce.
2. Create separate plans with `plan --session "$SESSION" --mode renderer`
   and `--mode probe`, each with its own `--out`. `validate --plan PLAN --offline`
   checks metadata and freshness; `renderer --plan PLAN` and `probe --plan PLAN`
   perform the actual finite proofs. The renderer proof uses an empty profile
   and a namespace-local test entry, not the account application's meeting UI.
3. After inspecting the actual proofs, use `approve --session "$SESSION"`
   with `--renderer-root`, `--probe-root`, `--out` and `--parent-verified RUN_ID`.
   Probe collection requires a successful identity-, format- and hash-bound
   exact PCM match; successful process termination alone is insufficient.
4. Create a `--mode run` plan with the approval and `--cold-launch-ack RUN_ID`
   only after normally closing the original app. Run it with `--control-stdin`.
   Keep the control channel open; `{"command":"record","seconds":5}` requests
   bounded exact-monitor capture and `{"command":"stop"}` requests teardown.
5. `collect --plan PLAN --out RECEIPT` retains success or failure evidence;
   missing or incomplete artifacts are not promoted to success.

A reboot, expired session, changed source/build/image or changed device identity
requires fresh proof. Old PID handles and approvals must not be replayed.
Renderer proof and account launch use identical graphics settings and the
declared ia32 host graphics stack. A GPU-process crash fails the proof even if
a later fallback produces an image. Disabling namespace, seccomp or GPU
sandboxing is not a recovery procedure.
Real peer membership and direction-bound received audio/video remain separate
acceptance requirements even when every local check passes.

### Two-peer evidence and resumable work

`NativeBuild/validation/run_tier0_meeting.py` manages immutable evidence bundles
and a resumable ledger. It does not automate login, permission decisions or Join.
Start with `config-schema`: the production configuration needs actual conference,
participant, source and non-default device identities. Do not invent them just
to initialize a live acceptance run; offline fixture and regression commands do
not require a live conference.

```sh
python3 -B NativeBuild/validation/verify_tier0_meeting.py self-test
LEDGER_PARENT=$(mktemp -d "$PWD/.work/tier0-ledger-XXXXXX")
python3 -B NativeBuild/validation/run_tier0_meeting.py offline-scenario \
  --out "$LEDGER_PARENT/scenario"
python3 -B NativeBuild/validation/run_tier0_meeting.py config-schema
```

For a configured real run, `init --config CONFIG --ledger NEW_DIR --offline linux
--existing-e2e ORIGINAL.json` retains the original search/message/file receipts
without rewriting them. `commands` emits concrete bounded helper argv but does
not execute media. After `prepare`, `bind-media-session` binds the newly generated
Linux source hashes; `reconfigure` invalidates only affected client bindings.
Run `observe` on each actual client, then `update` its ledger observation.
`pending` records an offline or blocked step without freezing work on the other
client. Unknown availability is not evidence that a client is offline.

`request` and `collect` use an explicitly bound existing CDP target or the native
Windows HWND. The native PowerShell collector checks PID, process start, image
hash and HWND ownership, saves two real PrintWindow captures and UIA observations,
and sends no input or focus requests. It opens no media devices and has no
whole-desktop fallback. `ingest` preserves the resulting bundle and `status`
evaluates it; successful collection alone is not meeting membership.

Native images need an actual source/roster review bound to the retained bytes.
`attach-native-audio` measures actual captured PCM against remote and local
controls; `review-native` creates a new reviewed bundle rather than changing the
original captures. `retain-windows-inspection` can retain a real no-Start native
initialization failure without retrying devices or claiming that application
capture was tested. Producer, local loopback and fixture evidence never become
peer evidence. A denied or absent capture remains incomplete.

Pair selection uses overlapping actual roster/frame observations, not broad
collection envelopes. All four audio/video directions require the correct peer,
source, current identities and received signal or visible advancing surface.
`allFourPassedEndToEnd` additionally requires supported retained real search,
message and file evidence. Compilation, local checks and submitted Join requests
cannot satisfy those gates.

### Real SDK proof on an isolated development host

`tier0_media/host_live.py` runs the unchanged packaged HRTC SDK and its packaged
output-selection helper against a private PipeWire/Pulse graph and a uniquely
owned virtual V4L2 endpoint. It is not a replacement `getUserMedia` demo. Root
constructs the isolated desktop/namespaces; SDK, audio and display processes run
as the dedicated non-root test UID with no effective capabilities.

```sh
sudo python3 -I -B NativeBuild/validation/tier0_media/host_live.py \
  --image "$IMAGE" --deps "$PRIVATE_MATCHING_RUNTIME" \
  --build "$TARGET_NATIVE_BUILD" --out "$NEW_HOST_EVIDENCE_DIR"
```

The host runner requires the exact-kernel signed virtual video backend and its
runtime dependencies; it must refuse a pre-existing endpoint rather than take
it over. Its vivid frames are kernel-generated synthetic input, not the MP4
fixture. Actual SDK track settings, changing frames, captured PCM and private RX
monitor evidence establish the local route. Ordinary SDK DSP means audio is
measured by waveform correlation, not falsely reported as pre-DSP byte equality.

This host can use the existing root-unshare → non-root UID → protected packaged
SUID-helper sandbox pattern. The observed main process may have NNP=0; renderer
NNP=1, seccomp, capabilities and namespace separation must be measured directly.
That result does not relax the separate target bwrap/NNP approval requirements.
Temporary privileged copies must be retired without changing the sealed image;
profiles and raw proof artifacts are retained. No account consent, enterprise
admission, rina V4L2-loopback qualification or peer reception is inferred.

## Private candidate deployment and installation rehearsal

`Packaging/deploy_candidate.py` is for an explicitly approved local candidate,
not the signed public release channel. Supply its exact SHA256 out of band; the
tool never discovers a substitute package. It accepts only the ordinary WeLink
amd64 package, verifies package/seed/build identity, freezes and verifies the
source-tools archive before safe extraction, and rejects writable ancestry,
links, duplicate members and archive traversal.

```sh
python3 -I -B Packaging/deploy_candidate.py inspect \
  --package "$CANDIDATE_DEB" --package-sha256 "$APPROVED_PACKAGE_SHA256"

# Run as the approved desktop user, not root. WORK must be a new private
# directory beneath that user's canonical HOME. The expected identity is an
# approved target, not a value guessed from whichever machine runs the command.
python3 -I -B Packaging/deploy_candidate.py deploy \
  --package "$CANDIDATE_DEB" --package-sha256 "$APPROVED_PACKAGE_SHA256" \
  --tools-archive "$SOURCE_TOOLS" --tools-sha256 "$APPROVED_TOOLS_SHA256" \
  --expected-host "$APPROVED_HOST" --expected-uid "$APPROVED_UID" \
  --work "$NEW_PRIVATE_WORK" --install-package --accept-vendor-terms \
  --vendor-installer "$VENDOR_INSTALLER" --hrtc-bundle "$HRTC_BUNDLE" \
  --background-archive "$BACKGROUND_ARCHIVE" --background-license "$BACKGROUND_LICENSE"
```

Pass `--accept-vendor-terms` only with the existing lawful-input authorization.
The exact offline input options are optional when authorized acquisition/cache
use is intended. `--profile` may select an explicitly approved native profile;
no cross-product migration is attempted. Package installation uses noninteractive
sudo/apt with removals and downgrade disallowed. User-image setup calls the
existing packaged installer with `--no-launch --no-gui`, preserving its profile
gate, backup/activation transaction and desktop-default behavior.

Success requires a full installed-image verification, including an already
installed same-version image. A matching version string alone is not success.
`deployment.json` retains the actual boot, package, staging and installation
result, but always leaves runtime readiness and peer acceptance false. Build
the staged native helpers for the target ABI and obtain fresh media proofs
before starting the account app in the acceptance boundary.

`Packaging/verify_candidate_install.py` exercises the real package's offline
user-image installation in new mount/PID/network namespaces and a fresh HOME:

```sh
sudo python3 -I -B Packaging/verify_candidate_install.py \
  --package "$CANDIDATE_DEB" --package-sha256 "$APPROVED_PACKAGE_SHA256" \
  --offline-archives "$PINNED_ARCHIVE_DIRECTORY" --out "$NEW_REHEARSAL_DIR" \
  --user "$EXISTING_NONROOT_TEST_USER"
```

It does not register a host system package or start the application. It uses the
real protected sandbox-copy path and exact upstream inputs, then checks complete
image integrity, preserved profile/defaults and rejection of controlled
same-version corruption. The test profile is synthetic and all proof artifacts
remain separate from actual account data.

After the rehearsal exits, only exact-hash, single-link, root-owned sandbox
helper copies beneath its private output directory lose setuid/setgid bits.
Original packages and finalized images are not modified. The retained test HOME
is evidence, not a pre-approved runnable installation; a new sandbox setup is
required before any later runtime use.

