# Vapor 完整构建流程

本文档从零描述一次可上真机的 APK 构建：环境准备 → 运行时 → 原生层 → Python 资源 → 组装签名 → 验证。脚本参数细节见 [SCRIPTS.md](./SCRIPTS.md)，CI 细节见 [CI.md](./CI.md)。

---

## 1. 构建产物与组成

一次构建产出两个 APK：

| APK | 作用 | 主要内容 |
|---|---|---|
| `VaporRenderer.apk` | 主程序（渲染器 + Python 运行时） | CPython、stdlib、PyO3 扩展、Vapor 框架、业务应用、Rust `libvapor.so` |
| `VaporPackager.apk` | 打包器 | 独立的 CPython + 打包逻辑，用于生成/校验逻辑包 |

`VaporRenderer.apk` 内部结构（静态模式）：

```
lib/arm64-v8a/libvapor.so + libpython3.15.so
lib/armeabi-v7a/libvapor.so            # libpython 静态链入
assets/python/stdlib/stdlib.zip        # 全量 stdlib（.pyc，zipimport）
assets/python/stdlib/lib-dynload_arm64/
assets/python/stdlib/lib-dynload_arm32/
assets/python/pyext/<abi>/Vapor/       # _core/_ui/_sdk
assets/python/site-packages/           # rust.Vapor + 第三方
assets/app/                            # 逻辑包入口与 vapor_os 应用
res/                                   # 主题、splash
```

---

## 2. 环境准备

```bash
export ANDROID_HOME=/path/to/android-sdk        # 需 build-tools;35.0.0、platforms;android-35
export ANDROID_NDK_HOME=/path/to/android-ndk    # 27.2.12479018 验证可用
export CARGO_HOME=/path/to/cargo-home           # 若 cargo-ndk 装在自定义 CARGO_HOME
export PATH="$CARGO_HOME/bin:$HOME/.cargo/bin:/usr/local/go/bin:$PATH"
export RUSTUP_DIST_SERVER=https://static.rust-lang.org   # 镜像 404 时用官方源

rustup target add aarch64-linux-android armv7-linux-androideabi
cargo install cargo-ndk
```

其他依赖：`zip/unzip`、`patchelf`（静态模式，脚本可自动安装）、`javac` 17+、`keytool`、Python 3.10+（仅脚本侧使用）。

> 构建机需能访问 `itunes.apple.com` 之外的镜像源；离线构建把 Python/libffi 源包放进 `vendor/` 并设 `VAPOR_OFFLINE=1`。

---

## 3. 一键构建

```bash
# 动态 libpython（默认）
VAPOR_APP=vapor_os ./scripts/build_all.sh

# 静态 libpython（arm32 无独立 libpython，推荐出包）
VAPOR_APP=vapor_os VAPOR_STATIC_PYTHON=1 VAPOR_SKIP_PYEXT=1 ./scripts/build_all.sh
```

`VAPOR_APP` 选择逻辑包：`vapor_os`（Vapor OS）或 `showcase`（协议演示）。

### 3.1 七个阶段

| 阶段 | 做什么 | 关键产物 |
|---|---|---|
| 1/7 | 校验 SDK / NDK / `android.jar` / `aapt2` | 缺一即失败 |
| 2/7 | CPython 3.15.2 双架构 + 版本门禁 | `build/cpython/{arm64,arm32}` |
| 3/7 | `cargo ndk` 编译 `vapor-renderer`、`vapor-packager` | `build/jniLibs/all/<abi>/libvapor*.so` |
| 4/7 | 分发 libpython 到两个 APK 的 jniLibs | `build/jniLibs/{renderer,packager}/<abi>/` |
| 5/7 | 打 wheel、拷 `python/rust`、写入逻辑包 | `assets/python/rust`、`assets/app` |
| 6/7 | stdlib 打 zip、整理 lib-dynload / PyO3 扩展 / site-packages | `assets/python/*` |
| 7/7 | `assemble_apk.sh renderer` + `packager` | `build/output/*.apk` |

### 3.2 运行时：CPython 双架构

- **arm64**：直接复用官方 Android embeddable 包 `python-3.15.2-aarch64-linux-android.tar.gz`。
- **arm32**：官方无包，从 `Python-3.15.2.tgz` 交叉编译；需同版本宿主解释器（脚本自动构建到 `build/host-python`）。
- 交叉编译 `_ctypes` 需要静态 libffi 3.4.6（脚本自动编译到 `build/libffi/arm32`）。
- NDK 缺 zstd/lzma/readline 开发库，构建时从模块列表移除 `_remote_debugging`、`_zstd`、`_lzma`、`readline`；核心解释器、zlib、sqlite3、ctypes 保留。
- 默认把 Vapor 启动链冻结进 arm32 libpython（`VAPOR_FREEZE_VAPOR=1`），产物写 `.frozen-vapor` 标记。
- 门禁：双架构版本必须严格等于 `3.15.2`，两侧 `lib-dynload` 必须非空且含 `math`。

**新鲜度保护（重要）**：
- `_core.so` 等原生扩展若比 `rust/`、`crates/`、`Cargo*` 旧，构建会忽略 `VAPOR_SKIP_PYEXT` 并强制重建。
- 冻结产物若比 `python/Vapor` 旧，会自动强制重冻 arm32；开启冻结时也不复用 `lib/` 里的预置 libpython。

### 3.3 原生层：Rust 扩展

- `crates/vapor-renderer` → `libvapor.so`：EGL/GLES、Python 宿主、JNI 桥、帧循环。
- `crates/vapor-packager` → 打包器逻辑。
- `rust/vapor-reactive|ui|sdk` → PyO3 扩展 `Vapor._core/_ui/_sdk`（abi3-py310，不链接 libpython，符号由宿主提供）。
- 静态模式仅影响 **arm32**：把 `libpython3.15.a` 链入 `libvapor.so`，并用 `patchelf` 把 arm32 扩展的 `DT_NEEDED` 从 `libpython3.15.so` 改为 `libvapor.so`，随后硬校验不得残留依赖。

### 3.4 Python 资源打包

- `stdlib.zip`：`compileall -b` 的 legacy `.pyc` 布局，必须含 `os.pyc`，magic 与运行时一致。
- `lib-dynload_{arm64,arm32}`：两套 ABI 扩展分开存放，启动时按 `Build.SUPPORTED_ABIS` 选择。
- `pyext/<abi>/Vapor`：同一 APK 内两架构 `.so` 同名，安装后由 Java 侧按 ABI 复制到 `files/python/site-packages`。
- `assets/app`：`build_all.sh` 根据 `VAPOR_APP` 选择 `python/examples/vapor_os` 或 showcase 入口。

### 3.5 APK 组装与签名

`assemble_apk.sh` 不依赖 Gradle：

1. `aapt2 compile` 资源 → `aapt2 link`（`--java` 生成 `R.java`，最小 SDK 24 / 目标 35）。
2. `javac -source 17 -target 17` 编译 Java + 生成的 `R.java`。
3. `d8` 生成 `classes.dex`。
4. 以 `lib/<abi>/` 结构加入 jniLibs，并追加 `classes.dex`。
5. `zipalign -f -p 4`。
6. `apksigner` v1+v2 签名（默认 `packager_assets/release.keystore`，alias/pass 均为 `vapor`/`vapor123`，仅开发用）。

---

## 4. 安装与启动

```bash
adb install -r build/output/VaporRenderer.apk
adb logcat -s vapor VaporCrash
```

启动时 Java 侧：

1. 装崩溃看护 `VaporCrash`。
2. 取壁纸主色写入 `VAPOR_SYSTEM_SEED`。
3. 校验 `.vapor_assets_stamp`（APK 修改时间），只在首次安装/升级时解压 assets 到 `files/`。
4. `FrameLayout` = `SurfaceView` + splash 覆盖层；`nativeInit` 在子线程跑，Python `app.mount()` 后通过 `notifyFirstFrame()` 撤覆盖层。

> **升级后仍要用旧代码**：`解压=false` 表示复用旧解压目录。改了 Python/扩展后必须卸载重装或清除应用数据，否则会出现「新框架 + 旧资产」的错配。

---

## 5. 验证清单

```bash
PYTHONPATH=python python3 -m pytest -q python/tests   # 450 passed / 6 skipped
cargo test --workspace
python3 -m compileall -q python/Vapor python/examples
```

真机重点：

- 冷启动全程有画面（splash → 启动动画 → 桌面），无黑屏空窗。
- 首帧 `mount 首帧用时` 正常，无 `Canvas.__new__` / `AttributeError` 类 ABI 错配。
- 音乐：搜索、封面、30 秒自动下一首、切页继续播放。
- 壁纸：换图后桌面与锁屏一致。

---

## 6. 常用命令

| 目标 | 命令 |
|---|---|
| 日常出包 | `VAPOR_APP=vapor_os ./scripts/build_all.sh` |
| 静态出包 | `VAPOR_APP=vapor_os VAPOR_STATIC_PYTHON=1 VAPOR_SKIP_PYEXT=1 ./scripts/build_all.sh` |
| 只重建 Python 扩展 | `./scripts/build_android_pyext.sh` |
| 强制重建 CPython/冻结 | `VAPOR_REBUILD_CPYTHON=1 ./scripts/build_cpython.sh all` |
| 只重新签名组装 | `./scripts/assemble_apk.sh renderer && ./scripts/assemble_apk.sh packager` |
| 离线构建 | `VAPOR_OFFLINE=1 ./scripts/build_all.sh` |

---

## 7. 与 CI 的关系

CI 分两条工作流：`ci.yml` 跑 Python/Rust 测试；`apk.yml` 构建并上传两个 APK。CI 复用 `build/pyext` artifact 时会设 `VAPOR_SKIP_PYEXT=1`，源码新鲜度保护会自动兜底。详见 [CI.md](./CI.md)。
