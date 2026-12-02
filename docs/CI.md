# Vapor CI 构建文档

本文档完整描述 Vapor 的持续集成与构建体系：两条 GitHub Actions 工作流、四个构建脚本的职责与数据流、缓存策略、产物、失败不变量，以及本机复现方式。

> 脚本的完整参数、环境变量开关与常见问题见 [SCRIPTS.md](./SCRIPTS.md)。

---

## 1. 总览

仓库用 **两条工作流** 覆盖「Python 框架验证 → 原生扩展 → Android 交叉编译 → fat APK」的完整链路：

| 工作流 | 文件 | 触发 | 作用 |
|---|---|---|---|
| `ci` | [.github/workflows/ci.yml](../.github/workflows/ci.yml) | push `main`、push tag `v*`、PR、手动 | 4 个 job：纯 Python 回退测试、原生扩展构建与测试、Android PyO3 交叉编译、tag 发布 wheel |
| `android` | [.github/workflows/android.yml](../.github/workflows/android.yml) | 仅手动 `workflow_dispatch` | 2 个 job：arm64/armv7 PyO3 扩展；可选组装并发布两个 APK |

调用关系（脚本层面）：

```
ci.yml / android.yml
   ├─ scripts/build_android_pyext.sh   三个 PyO3 扩展 → build/pyext/<abi>/Vapor/*.so
   ├─ scripts/build_cpython.sh         CPython 3.15.2 双架构 → build/cpython/{arm64,arm32}
   ├─ scripts/build_all.sh             一键：CPython + Rust + 资源 + 组装 APK
   │     ├─ scripts/build_cpython.sh
   │     ├─ scripts/check_cpython_version.py
   │     ├─ scripts/build_android_pyext.sh
   │     ├─ scripts/install_to_cpython.py
   │     └─ scripts/assemble_apk.sh    aapt2 → javac → d8 → zipalign → apksigner
```

---

## 2. 工作流一：`ci`

### 2.1 触发与并发

```yaml
on:
  push:
    branches: [main]
    tags: ["v*"]
  pull_request:
  workflow_dispatch:
concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true
env:
  CARGO_TERM_COLOR: always
```

同一 ref 上新的运行会取消旧运行。

### 2.2 job `fallback` — 纯 Python 回退层

- **目标**：不编译 Rust，验证 `Vapor._core` / `Vapor._ui` 走纯 Python 回退实现时框架逻辑仍正确。
- **矩阵**：`os ∈ {ubuntu, macos, windows}` × `python ∈ {3.10, 3.13}`（共 6 组），`fail-fast: false`。
- **步骤**：`checkout` → `setup-python` → 安装 `pip/pytest` → 跑测试。
- **环境**：`PYTHONPATH=python`。
- **测试集合**：`test_vapor_core / ui / touch / font / component / presets / sdk`。

> Windows 仅由本 job 覆盖（见 native job 说明）。

### 2.3 job `native` — 原生扩真正跑 Rust

- **目标**：构建三个 maturin/PyO3 扩展 wheel，安装后**强制**使用 Rust 实现跑同一套测试。
- **矩阵**：`os ∈ {ubuntu, macos}` × `python ∈ {3.10, 3.13}`，`fail-fast: false`。
  - 不包含 Windows：`maturin-action` 在 Windows 探测 `python3` 会命中 WindowsApps 存根导致 EACCES；原生 wheel 不在交付范围，Windows 由 fallback 覆盖。
- **构建**：对 `rust/vapor-reactive`(`Vapor._core`)、`rust/vapor-ui`(`Vapor._ui`)、`rust/vapor-sdk`(`Vapor._sdk`) 各跑一次
  `PyO3/maturin-action@v1`：`command: build`、`args: --release --out dist`、`manylinux: auto`。
- **纯 Python wheel**：`pip wheel ./python --no-deps -w dist-py`（包名 `vapor-runtime`）。
- **安装**：把 3 个扩展 wheel + 1 个纯 Python wheel 用 `pip install --no-deps` 装入环境。
- **诊断**：打印 `Vapor.__file__` 目录、`find_spec('Vapor._core')`、`pip show -f vapor-reactive`。
- **断言 Rust**：`Vapor.status()` 必须 `core=='rust' and ui=='rust'`，否则失败。
- **测试**：`VAPOR_STRICT_NATIVE=1` 下跑与 fallback 相同的 7 个测试文件。
- **冒烟**：`VAPOR_STRICT_NATIVE=1 VAPOR_DEMO_FRAMES=12 python python/examples/counter.py`（无头渲染 12 帧）。

### 2.4 job `android-pyext` — Android PyO3 交叉编译

- **runner**：`ubuntu-latest`。
- **工具链**：`dtolnay/rust-toolchain@stable`，targets `aarch64-linux-android,armv7-linux-androideabi`；`nttld/setup-ndk@v1`（`r27c`，加入 PATH）；`cargo install cargo-ndk --locked`。
- **构建**：`ANDROID_NDK_HOME=<ndk>`、`VAPOR_ANDROID_API=24` 下运行 `./scripts/build_android_pyext.sh`。
- **校验**：`file` 检查 `.so`，并断言 `build/pyext/arm64-v8a/Vapor/_core.so` 与 `armeabi-v7a/Vapor/_core.so` 存在。
- **产物**：上传 artifact `vapor-pyext-android`（`build/pyext/**/Vapor/*.so`，缺失即失败）。

### 2.5 job `wheels` — tag 发布全平台 wheel

- **条件**：`if: startsWith(github.ref, 'refs/tags/v')`，仅 tag `v*` 触发。
- **矩阵（4 目标）**：`x86_64-manylinux`、`aarch64-manylinux`、`universal2-apple-darwin`、`x64-windows`。
- **构建**：三个 crate 各 `maturin build --release --out dist --strip`（带 `target`），再 `pip wheel ./python`。
- **产物**：artifact `wheels-<target>`，包含 3 个扩展 wheel + 1 个纯 Python wheel。

---

## 3. 工作流二：`android`

### 3.1 触发与权限

```yaml
on:
  workflow_dispatch:
    inputs:
      build_apk:
        type: boolean
        default: false     # 是否同时组装两个 APK（需 Android SDK，耗时）
concurrency:
  group: android-${{ github.ref }}
  cancel-in-progress: true
permissions:
  contents: write          # 发布 Release 需要
```

### 3.2 job `pyext` — 扩展构建（带缓存）

与 `ci` 的 `android-pyext` 等价，但**增加了三层缓存**：

| 缓存 | 路径 | key 依据 |
|---|---|---|
| Cargo registry/git + `cargo-ndk` | `~/.cargo/registry`、`~/.cargo/git`、`~/.cargo/bin/cargo-ndk` | `Cargo.lock`、各 `Cargo.toml`/`Cargo.lock` 哈希 |
| PyO3 构建产物 | `build/target-pyext` | Rust 源码与清单哈希 |
| （安装兜底） | `command -v cargo-ndk \|\| cargo install` | 命中缓存则跳过 |

产物：artifact `vapor-pyext-android`。

### 3.3 job `apk` — 组装并发布 APK

- **条件**：`if: inputs.build_apk`，且 `needs: pyext`（先拿到扩展 artifact）。
- **runner**：`ubuntu-latest`；`actions/setup-java@v4`（temurin 17）。
- **安装 SDK**：解析 `ANDROID_HOME`/`ANDROID_SDK_ROOT`，接受 license，安装 `platforms;android-35`、`build-tools;35.0.0`、`platform-tools`。
- **缓存**：
  - CPython 相关：`build/cpython`、`build/host-python`、`build/libffi`、`build/downloads`，key 含 `scripts/build_cpython.sh`、`check_cpython_version.py` 哈希；
  - pip：`~/.cache/pip`；
  - Cargo 与 PyO3 构建产物：同上。
- **工具链**：Rust targets、NDK `r27c`、`cargo-ndk`。
- **下载扩展**：`actions/download-artifact` 把 `vapor-pyext-android` 解到 `build/pyext`。
- **构建 CPython**：`VAPOR_OFFLINE=1 ./scripts/build_cpython.sh all`（离线，从 `vendor/` 取源）。
- **组装 APK**：`VAPOR_OFFLINE=1 ANDROID_HOME=… ./scripts/build_all.sh`。
- **产物上传**：`vapor-apks`（`build/output/*.apk`）。
- **按提交号重命名**：复制为 `build/release/<name>-<GITHUB_SHA 前7位>.apk`，避免 CDN/浏览器缓存旧包。
- **发布**：`softprops/action-gh-release@v2` 发布到 tag `android-latest`（prerelease，标题「Vapor Android 最新构建」）。

---

## 4. 构建脚本详解

### 4.1 `scripts/build_android_pyext.sh` — PyO3 扩展交叉编译

- **输入**：`ANDROID_NDK_HOME`（r27c+）、`cargo-ndk`；`VAPOR_ANDROID_API`（默认 24）。
- **产物**：`build/pyext/<abi>/Vapor/{_core,_ui,_sdk}.so`（abi ∈ `arm64-v8a`、`armeabi-v7a`）。
- **关键环境变量**（避免寻找不存在的 `-lpython3.15`）：

  ```sh
  PYO3_CROSS=1
  PYO3_CROSS_PYTHON_VERSION=3.15
  PYO3_NO_PYTHON=1
  PYO3_BUILD_EXTENSION_MODULE=1
  CARGO_TARGET_DIR=$ROOT/build/target-pyext
  ```

- **`pyo3-<abi>.txt` 配置**：`abi3=true`、`lib_name=python3.15`、`pointer_width=64/32`、`suppress_build_script_link_lines=true`（Android 上由宿主 `dlopen` 提供符号）。
- **构建命令**（每 crate × 每 abi）：

  ```sh
  PYO3_CONFIG_FILE=… cargo ndk --platform $API -t $abi -o $RAW \
    build --release --features pyo3/extension-module --manifest-path rust/$crate/Cargo.toml
  ```

- **整理**：把 `raw/<abi>/lib{_core,_ui,_sdk}.so` 复制到 `build/pyext/<abi>/Vapor/`。

### 4.2 `scripts/build_cpython.sh` — CPython 3.15.2 双架构（版本强一致）

**锁定版本 `3.15.2`，禁止降级匹配。**

| 架构 | 来源 | 说明 |
|---|---|---|
| arm64 (`aarch64`) | 官方 Android embeddable 包 `python-3.15.2-aarch64-linux-android.tar.gz` | 解压即用；优先复用 `lib/arm64-v8a/libpython3.15.so` |
| arm32 (`armeabi-v7a`) | **官方无包**，从 3.15.2 源码交叉编译 | 优先复用 `lib/armeabi-v7a/libpython3.15.so` + 已有 `lib-dynload`；否则源码构建 |

- **下载与校验**：`download()` 先查 `build/downloads` 缓存 → 再查 `vendor/`（离线必需）→ 最后 `curl`；每个输入都有 SHA256（Python tgz、arm64 包、libffi 3.4.6），不匹配即 `exit 1`。
- **离线模式**：`VAPOR_OFFLINE=1` 时缺 `vendor/<name>` 直接失败。仓库 `vendor/` 已备全三件套。
- **arm32 源码构建要点**：
  1. `ensure_host_python`：缺同版本宿主解释器时，从同一份源码 `./configure --without-ensurepip && make -k && make install` 构建，并用 `--with-build-python=` 传入；宿主版本 ≠ 3.15.2 直接失败。
  2. `build_libffi_arm32`：CPython 3.15 的 `_ctypes` 依赖 libffi，NDK sysroot 无 ffi.h，故交叉编译静态 `libffi.a`。
  3. `configure` 显式关闭 NDK 缺的头/库：lzma、zstd、bzlib、readline、ncurses、getentropy、sigaltstack、ptmx/ptc 等。
  4. **Makefile 后处理**（内嵌 Python 脚本）：从 `SHAREDMODS / MODBUILT_NAMES / MODSHARED_NAMES` 移除 `_remote_debugging`、`_zstd`、`_lzma`、`readline`，并把对应 `MODULE__*_STATE=no`（核心解释器 + zlib + sqlite3 + ctypes 保留）。
  5. `install_built_extensions`：把 `Modules/*.so` 与 `build/*.so` 收进 `lib/python3.15/lib-dynload/`（缺了 `import math` 会报 ModuleNotFoundError，真机同症状）。
- **版本标记**：每架构写 `build/cpython/<arch>.version`，供 `check_cpython_version.py` 使用。
- **`verify_both`**：两架构版本必须都等于 `3.15.2` 且相等；两架构 `lib-dynload` 必须非空，否则失败。
- **用法**：`./scripts/build_cpython.sh [arm64|arm32|all|reuse]`（默认 `all`）。

### 4.3 `scripts/check_cpython_version.py` — 版本一致性门禁

读取 `build/cpython/{arm64,arm32}.version`，与目标 `3.15.2` 比对；任一缺失、不符或两架构不一致 → 非零退出。CI/打包前必跑（`build_all.sh` 第 2 步）。

### 4.4 `scripts/build_all.sh` — 一键构建（7 步）

前置：`ANDROID_HOME`、`ANDROID_NDK_HOME`（r27c）、SDK 组件 `platforms;android-35` + `build-tools;35.0.0`、Rust 双 target、`cargo-ndk`。

| 步骤 | 内容 |
|---|---|
| `[1/7]` 前置检查 | 校验 `ANDROID_HOME`、`NDK`、`android-35/android.jar`、`build-tools/35.0.0/aapt2` |
| `[2/7]` CPython | `build_cpython.sh all` + `check_cpython_version.py` |
| `[3/7]` Rust 交叉编译 | `cargo ndk -t arm64-v8a -t armeabi-v7a` 编译 `vapor-renderer`→`libvapor.so`、`vapor-packager`→`libvapor_packager.so` |
| `[4/7]` 注入 libpython | `copy_libpython` 按优先级（`build/cpython/*` → `lib/<abi>/`）把 `libpython3.15.so` 复制进 `jniLibs/{renderer,packager}/<abi>`；packager 复用 renderer |
| `[5/7]` Python 包与示例 | `pip wheel ./python` → `build/output`；`python/rust` → `assets/python/rust`；`protocol/showcase` → `assets/app` |
| `[6/7]` 标准库 + 扩展 | 纯 Python stdlib 用 arm64；各自 `lib-dynload` 按 ABI 分目录 `lib-dynload_arm64` / `lib-dynload_arm32`；校验两者都含 `math.*.so`；`build_android_pyext.sh` 产扩展 → `assets/python/pyext/<abi>`；`install_to_cpython.py` 装进本机运行时树 |
| `[7/7]` 组装 APK | `assemble_apk.sh renderer`、`assemble_apk.sh packager` |

产物：`build/output/VaporRenderer.apk`、`VaporPackager.apk`、`rust.Vapor.whl`。

### 4.5 `scripts/assemble_apk.sh` — 不用 Gradle 手动组装

`./scripts/assemble_apk.sh renderer|packager`，只依赖 Android SDK 工具链：

1. **aapt2**：`compile --dir res` → `link`（`--min-sdk 24 --target-sdk 35 --version-code 1 --version-name 1.0.0`，带入 `-A assets`）生成 `base.apk`。
2. **javac**：`-source/-target 17 -classpath android.jar` 编译 `src/main/java/**/*.java` 与生成代码。
3. **d8**：生成 `classes.dex`（无 Java 源码时写最小 dex 头）。
4. **合并**：把 `jniLibs/<app>/<abi>/*.so` 打到 APK 的 `lib/<abi>/`，并加入 `classes.dex`。
5. **zipalign**：`-f -p 4`。
6. **签名**：`apksigner`（v1 + v2），keystore 缺省时用 `keytool` 生成 `packager_assets/release.keystore`（口令 `vapor123`，**仅开发用**）。
7. **产物**：`build/output/VaporRenderer.apk` / `VaporPackager.apk`。

> 仓库虽有 `android/*/build.gradle`，但 CI 路径**不走 Gradle**，走上述手动工具链，以获得双 ABI fat APK 与完全可控的步骤。

### 4.6 `scripts/install_to_cpython.py` — 装进运行时树

把 `python/Vapor`、`python/rust` 及 `build/pyext/<abi>/Vapor/*.so` 复制进目标 `site-packages`，并 `compileall`。供 `build_all.sh` 第 6 步写在 `build/cpython/<arch>` 中用于本机/模拟器验证。

---

## 5. 构建数据流

```mermaid
flowchart TD
  A[vendor/ 源码 + lib/ 预置 libpython] --> B[build_cpython.sh]
  B --> C[build/cpython/arm64 + arm32<br/>stdlib + lib-dynload + .version]
  C --> D[check_cpython_version.py]
  D -->|一致 3.15.2| E[build_all.sh]
  R[rust/ 源码] --> P[build_android_pyext.sh]
  P --> Q[build/pyext/&lt;abi&gt;/Vapor/*.so]
  Q --> E
  R --> N[cargo ndk 编译<br/>libvapor.so / libvapor_packager.so]
  N --> E
  PY[python/ 纯 Python 包] --> E
  E --> J[jniLibs/&lt;app&gt;/&lt;abi&gt;]
  E --> AS[android/renderer assets<br/>rust + stdlib + pyext + app]
  J --> S[assemble_apk.sh]
  AS --> S
  S --> APK[build/output/VaporRenderer.apk<br/>build/output/VaporPackager.apk]
  APK --> REL[android-latest Release]
```

---

## 6. 缓存策略汇总

| 缓存对象 | 路径 | 失效依据 |
|---|---|---|
| Cargo registry/git/`cargo-ndk` | `~/.cargo/registry`、`~/.cargo/git`、`~/.cargo/bin/cargo-ndk` | `Cargo.lock` + 各 `Cargo.toml`/`Cargo.lock` |
| PyO3 构建产物 | `build/target-pyext` | Rust 源码 + 清单 |
| CPython/host-python/libffi/downloads | `build/cpython`、`build/host-python`、`build/libffi`、`build/downloads` | `scripts/build_cpython.sh`、`check_cpython_version.py` 哈希（key 前缀 `cpython-3.15.2-`） |
| pip | `~/.cache/pip` | `python/pyproject.toml` |

---

## 7. 失败不变量（CI 红线）

以下任一条件不满足，构建即失败，避免产出「能装但跑不起来」的 APK：

1. **CPython 双架构版本必须同为 `3.15.2`**（`assert_version` / `check_cpython_version.py` / `verify_both` 三重校验），禁止降级匹配。
2. **两架构 `lib-dynload` 必须非空**，且 APK 的 `stdlib/lib-dynload_{arm64,arm32}` 均含 `math.*.so`（否则真机 `import math` 报 ModuleNotFoundError）。
3. **Native job 必须真正用 Rust 实现**：`Vapor.status()` 断言 `core/ui == rust`。
4. **PyO3 扩展产物存在**：`build/pyext/<abi>/Vapor/_core.so` 等缺一即失败（`if-no-files-found: error`）。
5. **离线构建自包含**：`VAPOR_OFFLINE=1` 时，所需输入必须已在 `vendor/`，缺失直接失败。

---

## 8. 产物一览

| 产物 | 来源 | 说明 |
|---|---|---|
| `build/pyext/<abi>/Vapor/{_core,_ui,_sdk}.so` | `build_android_pyext.sh` | Android PyO3 扩展 |
| `build/cpython/{arm64,arm32}/` | `build_cpython.sh` | 双架构 CPython 运行时 |
| `build/output/VaporRenderer.apk` | `assemble_apk.sh renderer` | 纯渲染器，arm32+arm64 fat APK |
| `build/output/VaporPackager.apk` | `assemble_apk.sh packager` | 纯打包器，fat APK |
| `build/output/rust.Vapor.whl` | `pip wheel ./python` | 内置 Python 包 |
| `wheels-<target>` artifact | `ci` / `wheels` job | 全平台 wheel（tag 时） |
| `vapor-apks` / `android-latest` Release | `android` workflow | 提交号命名的 APK |

---

## 9. 本机复现

### 9.1 只验证 Python 框架（最快）

```bash
PYTHONPATH=python python3 -m pytest \
  python/tests/test_vapor_core.py python/tests/test_vapor_ui.py \
  python/tests/test_vapor_touch.py python/tests/test_vapor_font.py \
  python/tests/test_vapor_component.py python/tests/test_vapor_presets.py \
  python/tests/test_vapor_sdk.py -q
```

### 9.2 构建原生扩展并强制 Rust

```bash
maturin build --release --manifest-path rust/vapor-reactive/Cargo.toml
maturin build --release --manifest-path rust/vapor-ui/Cargo.toml
maturin build --release --manifest-path rust/vapor-sdk/Cargo.toml
python -m pip wheel ./python --no-deps -w dist-py
python -m pip install --no-deps rust/*/dist/*.whl dist-py/*.whl
VAPOR_STRICT_NATIVE=1 python -c "import Vapor; s=Vapor.status(); assert s['core']=='rust' and s['ui']=='rust', s"
VAPOR_STRICT_NATIVE=1 VAPOR_DEMO_FRAMES=12 python python/examples/counter.py
```

### 9.3 Android 扩展交叉编译

```bash
export ANDROID_NDK_HOME=/path/to/android-ndk-r27c
rustup target add aarch64-linux-android armv7-linux-androideabi
cargo install cargo-ndk --locked
VAPOR_ANDROID_API=24 ./scripts/build_android_pyext.sh
```

### 9.4 完整 APK

```bash
export ANDROID_HOME=/path/to/android-sdk
export ANDROID_NDK_HOME=/path/to/android-ndk-r27c
sdkmanager "platforms;android-35" "build-tools;35.0.0" "platform-tools"
rustup target add aarch64-linux-android armv7-linux-androideabi
cargo install cargo-ndk
# 可选：离线
export VAPOR_OFFLINE=1
./scripts/build_all.sh
# 产物：build/output/VaporRenderer.apk、VaporPackager.apk
```

---

## 10. 注意事项

- **签名**：默认 keystore `packager_assets/release.keystore`（口令 `vapor123`）仅供开发/CI；生产请替换为正式密钥。
- **Windows 原生 wheel**：不在交付范围，由 `fallback` job 覆盖测试。
- **`wheels` job** 仅在推送 `v*` tag 时执行，普通 PR/`main` 推送不产出全平台 wheel。
- **`android` workflow** 默认只构建扩展；要出 APK 需手动触发并勾选 `build_apk=true`，且会向 `android-latest` 发布 prerelease。
- **Gradle 未参与 CI**：`android/*/build.gradle` 保留但 CI 走手写工具链（`assemble_apk.sh`）。
- **离线构建**：`VAPOR_OFFLINE=1` 依赖 `vendor/` 中的三件源码包；更新 CPython/libffi 版本时需同步更新 `build_cpython.sh` 中的下载名与 SHA256，并把新包放入 `vendor/`。
