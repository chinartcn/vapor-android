# Vapor 构建脚本手册

本文档是 `scripts/` 下全部构建脚本的完整参考：职责、前置条件、用法、环境变量开关、产物、失败不变量与常见问题。CI 集成细节见 [CI.md](./CI.md)。

---

## 1. 脚本总览

```
build_all.sh            一键构建：CPython + Rust + 资源 + 两个 APK（7 步）
├─ build_cpython.sh       CPython 3.15.2 双架构（arm64 复用官方包 / arm32 源码交叉编译）
├─ check_cpython_version.py  双架构版本严格一致门禁
├─ build_android_pyext.sh  三个 PyO3 扩展（_core/_ui/_sdk）交叉编译
├─ install_to_cpython.py   把 Vapor 包装进 CPython 运行时树（供本机/模拟器验证）
└─ assemble_apk.sh         aapt2 → javac → d8 → zipalign → apksigner 手动组装 APK
```

| 脚本 | 语言 | 何时单独运行 |
|---|---|---|
| `build_all.sh` | bash | 日常完整出包 |
| `build_cpython.sh` | bash | 升级 Python、修复 stdlib、清理坏缓存 |
| `build_android_pyext.sh` | bash | 只改了 Rust 扩展（`rust/vapor-*`） |
| `assemble_apk.sh` | bash | assets/jniLibs 已就绪，仅重新组装/签名 |
| `check_cpython_version.py` | Python | 打包前校验、CI 门禁 |
| `install_to_cpython.py` | Python | 本机或模拟器直接跑运行时树 |

---

## 2. 前置条件

```bash
export ANDROID_HOME=/path/to/android-sdk        # 需 build-tools;35.0.0、platforms;android-35
export ANDROID_NDK_HOME=/path/to/android-ndk-r27c
rustup target add aarch64-linux-android armv7-linux-androideabi
cargo install cargo-ndk
```

还需要：`zip/unzip`、`patchelf`（静态模式，脚本可自动 pip 安装）、`javac`（17+，用于 `assemble_apk.sh`）。

`build_all.sh` 第 1 步会硬校验 `ANDROID_HOME`、`ANDROID_NDK_HOME`、`android.jar`、`aapt2`，缺一即退出。

---

## 3. 环境变量开关

| 变量 | 默认 | 作用域 | 说明 |
|---|---|---|---|
| `VAPOR_APP` | `showcase` | build_all | 逻辑包：`showcase`（协议演示）或 `vapor_os`（Vapor OS 系统界面） |
| `VAPOR_STATIC_PYTHON` | `0` | build_all / renderer build.rs | `1`：arm32 的 libpython 静态链入 `libvapor.so`，APK 内不再有独立 `libpython3.15.so`；arm64 仍用官方 `.so` |
| `VAPOR_SKIP_PYEXT` | `0` | build_all | `1` 且 `build/pyext/<abi>/Vapor/_core.so` 已存在时复用扩展；若 `rust/`、`crates/`、`Cargo.toml`、`Cargo.lock` 中有文件比该 `.so` 新，会自动忽略本开关并强制重建 |
| `VAPOR_REBUILD_CPYTHON` | `0` | build_cpython | `1`：忽略仓库 `lib/` 中预置的 libpython，强制从源码重建；不设时也会在 `python/Vapor` 比 `.frozen-vapor` 新时自动重冻 arm32 |
| `VAPOR_OFFLINE` | `0` | build_cpython | `1`：禁止联网，构建输入必须已在 `vendor/` |
| `VAPOR_FREEZE_VAPOR` | `1` | build_cpython | 把 Vapor 启动链冻结进 arm32 libpython，减少启动期编译；仅 arm32 生效 |
| `VAPOR_PATCHELF_PREFIX` | `/workspace/.pytools` | build_all | 静态模式下自动安装 `patchelf` 的前缀 |
| `VAPOR_ANDROID_API` | `24` | build_android_pyext | PyO3 扩展的目标 API level |
| `BUILD_PYTHON` | 空 | build_cpython | 指定同版本宿主解释器；缺省自动构建 `build/host-python` |
| `LIBFFI_VERSION` | `3.4.6` | build_cpython | arm32 `_ctypes` 依赖的 libffi 版本（非默认值跳过 SHA 校验） |

---

## 4. `scripts/build_all.sh` — 一键构建

### 4.1 用法

```bash
# 默认：Showcase + 动态 libpython
./scripts/build_all.sh

# Vapor OS 演示
VAPOR_APP=vapor_os ./scripts/build_all.sh

# 静态版（arm32 无独立 libpython，体积更小）
VAPOR_APP=vapor_os VAPOR_STATIC_PYTHON=1 VAPOR_SKIP_PYEXT=1 ./scripts/build_all.sh
```

### 4.2 七个步骤

| 步 | 动作 | 关键产物 |
|---|---|---|
| 1/7 | 校验 SDK/NDK/`android.jar`/`aapt2` | — |
| 2/7 | `build_cpython.sh all` + 版本门禁 | `build/cpython/{arm64,arm32}` |
| 3/7 | `cargo ndk build -p vapor-renderer -p vapor-packager` | `build/jniLibs/all/<abi>/libvapor*.so` |
| 4/7 | 注入 libpython 并分发到 renderer/packager | `build/jniLibs/{renderer,packager}/<abi>/` |
| 5/7 | 打 wheel、拷 `python/rust`、选择逻辑包写入 assets | `assets/python/rust`、`assets/app` |
| 6/7 | 打包 stdlib（`stdlib.zip`）、`lib-dynload_{arm64,arm32}`、PyO3 扩展、site-packages | `assets/python/{stdlib,pyext,site-packages}` |
| 7/7 | 调 `assemble_apk.sh renderer` 与 `packager` | `build/output/*.apk` |

### 4.3 静态模式（`VAPOR_STATIC_PYTHON=1`）做什么

1. `crates/vapor-renderer/build.rs` 只在 **arm32** 且该变量为 `1` 时，把 `build/cpython/arm32/libpython3.15.a` 静态链入 `libvapor.so`（找不到 `.a` 时打 warning 并跳过）。
2. 不向 renderer 注入 arm32 `libpython3.15.so`，并删除上一轮遗留的旧 `.so`。
3. packager 仍需独立 `libpython3.15.so`（走 dlopen），单独注入。
4. 用 `patchelf --replace-needed` 把 arm32 扩展（`lib-dynload_arm32`、`pyext/armeabi-v7a`）的 `DT_NEEDED` 从 `libpython3.15.so` 改为 `libvapor.so`（后者导出 `Py*` 符号）。
5. 硬校验：arm32 两处扩展不得残留对 `libpython3.15.so` 的依赖，否则构建失败。

静态版体积参考（arm32 省掉 24.8 MB 独立 libpython）：渲染器约 41 MB → 33 MB。

### 4.4 产物

| 产物 | 说明 |
|---|---|
| `build/output/VaporRenderer.apk` | 渲染器 fat APK（arm64-v8a + armeabi-v7a） |
| `build/output/VaporPackager.apk` | 打包器 APK |
| `build/output/vapor_runtime-*.whl` | 内置 `rust.Vapor` Python 包 |
| `build/pyext/<abi>/Vapor/*.so` | `Vapor._core` / `_ui` / `_sdk` |
| `android/renderer/app/src/main/assets/` | 最终打进 APK 的 Python 侧内容 |

### 4.5 失败不变量

- 双架构 CPython 版本必须完全一致（`3.15.2`），否则 `check_cpython_version.py` 非零退出。
- 两个 ABI 的 `lib-dynload` 必须存在且包含 `math.*.so`，否则真机启动即失败。
- `stdlib.zip` 必须含 `os.pyc`（仅 `.pyc`、`compileall -b` legacy 布局，magic 必须同版本）。
- 静态模式下 arm32 扩展不得依赖 `libpython3.15.so`。

---

## 5. `scripts/build_cpython.sh` — CPython 双架构

### 5.1 用法

```bash
./scripts/build_cpython.sh            # 等价 all：有预置库则复用
./scripts/build_cpython.sh reuse      # 显式复用模式
./scripts/build_cpython.sh arm64      # 仅 arm64（快；官方 embeddable 包）
./scripts/build_cpython.sh arm32      # 先构建 arm64 再交叉编译 arm32（慢）
```

### 5.2 策略

- **arm64**：官方 Android embeddable 包 `python-3.15.2-aarch64-linux-android.tar.gz`，解压即用。
- **arm32**：官方无包，从 `Python-3.15.2.tgz` 交叉编译，需要**同版本**宿主解释器（缺失时自动构建到 `build/host-python/install`）。
- **libffi**：CPython 3.15 的 `_ctypes` 依赖系统 libffi，NDK sysroot 没有头文件，脚本会交叉编译静态 libffi 3.4.6 到 `build/libffi/arm32`。
- **Makefile 修正**：NDK 缺少 zstd/lzma/readline 开发库，脚本从模块列表移除 `_remote_debugging`、`_zstd`、`_lzma`、`readline`（核心解释器、zlib、sqlite3、ctypes 保留）。
- **冻结**：`VAPOR_FREEZE_VAPOR=1`（默认）时把 Vapor 启动链冻结进 arm32 libpython，产物带 `.frozen-vapor` 标记。若 `python/Vapor` 下有文件比该标记新，脚本会判定冻结过期并**强制重建 arm32**；开启冻结时也不会复用 `lib/` 里预置的 libpython（其冻结内容无法保证与源码一致）。
- **下载校验**：tzg / arm64 包 / libffi 均有内置 SHA256；优先使用 `vendor/` 离线源。

### 5.3 产物与校验

- `build/cpython/arm64/`、`build/cpython/arm32/`：`libpython3.15.so`、`libpython3.15.a`（arm32）、`lib/python3.15/`（stdlib + `lib-dynload`）。
- `build/cpython/{arm64,arm32}.version`：版本标记，供 `check_cpython_version.py` 读取。
- `all`/`reuse` 结束时校验双架构版本一致、两边 `lib-dynload` 非空，否则退出非零。

---

## 6. `scripts/build_android_pyext.sh` — PyO3 扩展

```bash
./scripts/build_android_pyext.sh
```

- 为 `rust/vapor-reactive`、`vapor-ui`、`vapor-sdk` 交叉编译，产物 `build/pyext/<abi>/Vapor/{_core,_ui,_sdk}.so`。
- 统一 `abi3-py310` + `extension-module`，设置 `PYO3_CROSS=1`、`PYO3_NO_PYTHON=1`、`PYO3_BUILD_EXTENSION_MODULE=1`，扩展本身不链接 libpython（运行时由宿主 dlopen 提供符号）。
- 每个 ABI 生成 `build/pyext/pyo3-<abi>.txt` 配置（`abi3=true`、`lib_name=python3.15`、`pointer_width` 64/32）。
- 单独使用 `CARGO_TARGET_DIR=build/target-pyext`，不污染主 workspace 的 `target/`。
- 任一扩展缺失即失败；可用 `VAPOR_ANDROID_API` 调整目标 API（默认 24）。

---

## 7. `scripts/check_cpython_version.py` — 版本门禁

```bash
python3 scripts/check_cpython_version.py
```

读取 `build/cpython/{arm64,arm32}.version` 与源码 `patchlevel.h`，任一缺失或不等于 `3.15.2` 即以非零码退出。用于 CI 与打包前的强一致校验，禁止「降级匹配」。

---

## 8. `scripts/install_to_cpython.py` — 安装进运行时树

```bash
# 装进 Android 用的 CPython 树
python3 scripts/install_to_cpython.py --home build/cpython/arm64 --abi arm64 --pyext build/pyext

# 只装到指定 site-packages，不装原生扩展
python3 scripts/install_to_cpython.py --dest /tmp/sp --abi arm32 --no-native
```

安装内容：

- `<site-packages>/Vapor/`：框架纯 Python 包 + 对应 ABI 的 PyO3 扩展（`--no-native` 可跳过）。
- `<site-packages>/rust/`：底层 `rust.Vapor`（共享内存帧缓冲）。
- 自动做 `compileall`，ABI 目录映射 `arm64 → arm64-v8a`、`arm32 → armeabi-v7a`。

`build_all.sh` 第 6 步会自动对 `build/cpython/{arm64,arm32}` 各跑一次（失败不阻断，仅跳过）。

---

## 9. `scripts/assemble_apk.sh` — 手动组装 APK

```bash
./scripts/assemble_apk.sh renderer   # build/output/VaporRenderer.apk
./scripts/assemble_apk.sh packager   # build/output/VaporPackager.apk
```

前置：`build_all.sh` 的 1–6 步已完成（`build/jniLibs/<app>/` 与 `android/<app>/app/src/main/{assets,res,java}` 就位）。

流程：

1. `aapt2 compile` 资源（有 `res/` 时），`aapt2 link` 生成基础 APK；`--min-sdk-version 24`、`--target-sdk-version 35`。
2. `javac -source 17 -target 17` 编译 Java 源（含 aapt2 生成的 `R.java`）。
3. `d8` 生成 `classes.dex`。
4. 把 `jniLibs` 以 `lib/<abi>/` 结构 zip 进 APK，再追加 `classes.dex`。
5. `zipalign -f -p 4` 对齐。
6. `apksigner` v1+v2 签名。

签名：默认使用 `packager_assets/release.keystore`（alias `vapor`，口令 `vapor123`），不存在时用 `keytool` 自动生成。**仅用于开发/演示，正式发布请替换为生产密钥。**

产物体积取决于 `VAPOR_STATIC_PYTHON`：动态版 arm32 含 24.8 MB `libpython`，静态版将其链入 `libvapor.so`。

---

## 10. 常用配方

| 目标 | 命令 |
|---|---|
| 日常出包（Vapor OS） | `VAPOR_APP=vapor_os ./scripts/build_all.sh` |
| 静态版出包 | `VAPOR_APP=vapor_os VAPOR_STATIC_PYTHON=1 VAPOR_SKIP_PYEXT=1 ./scripts/build_all.sh` |
| 只改 Rust 扩展后重打 | `./scripts/build_android_pyext.sh && ./scripts/build_all.sh`（或加 `VAPOR_SKIP_PYEXT=1` 复用旧扩展） |
| CI 复用预置产物 | `VAPOR_SKIP_PYEXT=1 VAPOR_APP=vapor_os ./scripts/build_all.sh` |
| 离线构建 | 把 Python/libffi 源包放入 `vendor/`，`VAPOR_OFFLINE=1 ./scripts/build_all.sh` |
| 强制重建 CPython | `VAPOR_REBUILD_CPYTHON=1 ./scripts/build_cpython.sh all` |
| 只重建 arm64 运行时 | `./scripts/build_cpython.sh arm64` |
| 仅重新签名组装 | `./scripts/assemble_apk.sh renderer && ./scripts/assemble_apk.sh packager` |

---

## 11. 故障排查

| 现象 | 原因 / 处理 |
|---|---|
| `缺少 android.jar` / `缺少 aapt2` | `ANDROID_HOME` 未指向含 `platforms/android-35`、`build-tools/35.0.0` 的 SDK |
| `ModuleNotFoundError: math`（真机） | `lib-dynload_<abi>` 为空；运行 `build_cpython.sh arm32` 生成扩展模块 |
| `双架构版本不一致` | 两边 libpython 来源版本不同；删 `build/cpython` 后 `VAPOR_REBUILD_CPYTHON=1` 重建 |
| 静态模式 `仍有 N 个 arm32 扩展依赖 libpython3.15.so` | `patchelf` 不在 PATH 或改写失败；检查 `VAPOR_PATCHELF_PREFIX`，确认脚本走到「改写」步骤 |
| `VAPOR_STATIC_PYTHON=1 但未找到 arm32 libpython3.15.a` | 只有源码构建的 arm32 产出 `.a`；先跑 `build_cpython.sh arm32`（不要用 `reuse` 只拿包） |
| `9009` / `Setuptools` 报错 | 宿主缺 `setuptools`/`wheel`；`build_all.sh` 会自动 pip 安装 |
| `aapt2 ... does not override` | 新增资源时缺 `--auto-add-overlay`；脚本已处理，手改命令时注意 |
| 启动动画卡半途 / `AttributeError: 'App' object has no attribute 'spring'` | `<frozen Vapor.ui.app>` 是旧冻结产物，应用代码调用了新框架方法。跑 `VAPOR_REBUILD_CPYTHON=1 ./scripts/build_cpython.sh all` 重新冻结后完整出包；装前清除应用数据 |
| APK 装上但黑屏/闪退 | 先看 logcat 首条异常。若为 `Canvas.__new__() takes N positional arguments but M were given`，说明 assets 里的 Python 包与 `_core.so` 版本错配（旧扩展被复用）：删 `build/pyext` 后重跑 `./scripts/build_android_pyext.sh`，再完整 `build_all.sh`；安装前卸载旧版或清除应用数据（设备侧 `files/` 解压缓存也会保留旧 `.so`） |
