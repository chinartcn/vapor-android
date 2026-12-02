# 踩坑记录（2026-11-30 ~ 2026-12-02）

按「现象 → 根因 → 修复 → 提交」记录这几天在 Vapor OS 能力集成、出包与真机调试中踩过的问题。构建参数细节见 [SCRIPTS.md](./SCRIPTS.md)，完整流程见 [BUILD.md](./BUILD.md)。

---

## 一、两次启动黑屏：本质都是「版本错配」

### 1.1 首帧就崩：`Canvas.__new__() takes 4 positional arguments but 7 were given`

| 项 | 内容 |
|---|---|
| 现象 | 冷启动全黑，`app.mount()` 首帧抛异常；日志 `[vapor] main.py FAILED` |
| 根因 | `26e74e2` 把 Canvas 构造从 4 参改为 7 参（物理像素帧缓冲），Python `canvas.py` 已更新；但 `build/pyext/<abi>/Vapor/_core.so` 是 21:39 构建，改动在 21:44，出包时 `VAPOR_SKIP_PYEXT=1` 复用了旧扩展 → 新 Python + 旧原生 |
| 修复 | 重建 `./scripts/build_android_pyext.sh` 后完整出包；给 `build_all.sh` 加源码新鲜度检查：`rust/`、`crates/`、`Cargo*` 比 `_core.so` 新时忽略 `VAPOR_SKIP_PYEXT` 强制重建 |
| 提交 | `1c9b412` |

### 1.2 启动动画画一半冻结：`AttributeError: 'App' object has no attribute 'spring'`

| 项 | 内容 |
|---|---|
| 现象 | splash 后卡在半成品帧（紫色圆点 + 灰方块），框架以 `<frozen Vapor.ui.app>` 运行 |
| 根因 | `build_cpython.sh` 只要 `.frozen-vapor` 标记存在且 lib-dynload 非空就复用旧 arm32 libpython；旧冻结产物里的 `Vapor.ui.app` 没有新加的 `spring` 方法，而应用代码 `python/examples/vapor_os/app.py` 每次都更新 |
| 修复 | `frozen_stale()`：`python/Vapor` 有文件比标记新则强制重冻；开启冻结时不再复用 `lib/` 里的预置 libpython（其冻结内容不可信）；`VAPOR_REBUILD_CPYTHON=1` 可手动强制 |
| 提交 | `243394b` |

> **教训**：构建产物有三层——Python 包、原生扩展、冻结解释器。任何一层的复用都必须带「源码新鲜度」判定，否则就是下一个黑屏。

### 1.3 启动期黑屏空窗（SurfaceView 挖洞）

| 项 | 内容 |
|---|---|
| 现象 | 进 App 闪一下 splash → 黑屏约 4 秒 → 桌面 |
| 根因 | `setContentView(SurfaceView)` 会在窗口上挖透明洞；`nativeInit` 在子线程跑，CPython 初始化到首帧提交约 4 秒，洞里没有任何帧 |
| 修复 | `FrameLayout` = `SurfaceView` + splash 覆盖层，首帧后淡出；`mark_ready(true)` 在 `py_init` 后就置位（早于 mount），不能用它判断，改为 Python `app.mount()` 后 `sdk.bridge_call("notifyFirstFrame")` 主动通知；另加 10s 兜底撤层 |
| 提交 | `571bfd0` |

---

## 二、构建链踩坑

### 2.1 `cargo-ndk` 找不到 / Android target 缺失

- 沙箱重置后 `cargo-ndk` 不在默认 PATH：它在自定义 `CARGO_HOME`（`/workspace/.cargo-home/bin`），需显式加入 `PATH`。
- `rustup target add` 走阿里云镜像时 404（镜像日期与 toolchain 不匹配）。用官方源解决：
  ```bash
  RUSTUP_DIST_SERVER=https://static.rust-lang.org rustup target add \
      aarch64-linux-android armv7-linux-androideabi
  ```

### 2.2 上游 GPU 提交编译不过（`d68afb2`）

| 问题 | 修复 |
|---|---|
| `gles_shapes.rs` 放在 `src/`，但 `#[path]` 在 `mod gles` 内解析为 `src/gles/gles_shapes.rs` | 文件移入 `crates/vapor-gfx/src/gles/` |
| 模块内调用 `gles::draw_shapes_gpu(...)` 自引用 | 改为 `self::draw_shapes_gpu(...)` |

提交 `86b912d`。**教训**：pull 到别人的提交后先完整构建一遍再继续开发。

### 2.3 Java 引用 `R` 编译失败（`package R does not exist`）

- `AndroidManifest.xml` 的 `package="com.vapor.shell"`，而 `RendererActivity` 在 `com.vapor` 包；aapt2 生成的 `R.java` 在 `com.vapor.shell`。
- 首次在 Java 里引用资源（splash 覆盖层）才暴露。用全限定名 `com.vapor.shell.R.drawable.splash`。

### 2.4 手动 javac 工具链没有 androidx（FileProvider）

- 拍照原图方案最初用 `androidx.core.content.FileProvider`，手动 `javac`（只有 `android.jar`）无法解析，且打包器改包名会导致 authority 失配。
- 改为 **MediaStore 输出 Uri**（API 29+，结束后自动删除临时条目），去掉 androidx 依赖、provider 声明与 `file_paths.xml`。
- 提交 `6827fc2`。

### 2.5 `WallpaperManager.getColor()` 是隐藏 API

- 编译期报 `cannot find symbol`：`getColor` 标了 `@SystemApi`，公开 SDK 不导出。
- 改反射调用，保留主题渐变兜底。提交 `6827fc2`。

### 2.6 arm32 CPython 重建时 `unable to find library -luuid`

- `make` 会尝试构建 `_uuid`，NDK sysroot 没有 libuuid；属于**可容忍的部分模块失败**。
- 判定标准不是 `make` 退出码，而是构建后的 `lib-dynload_arm32` 非空且模块数正确（60 个）。CPython 核心、zlib、sqlite3、ctypes 均正常。

### 2.7 静态模式：`VAPOR_STATIC_PYTHON=1` 不是全架构

- 只有 **arm32** 有 `.a` 可静态链入；arm64 官方只提供 `.so`，仍保留 `libpython3.15.so`。
- 静态模式下必须用 `patchelf` 把 arm32 扩展的 `DT_NEEDED` 从 `libpython3.15.so` 改为 `libvapor.so`，并硬校验无残留。
- 体积：渲染器 41 MB → 33 MB（arm32 省掉约 25 MB 的独立 libpython，压缩后净降约 8 MB）。
- `reuse` 模式只解压官方包，不产出 arm32 `.a`；静态构建前需真正源码构建过 arm32。

### 2.8 构建缓存目录里的 Cargo.lock 漂移

- 构建会改写 `rust/vapor-reactive/Cargo.lock`，导致 `git pull --rebase` 被拒。
- 处理：确认只是构建产生的变更后 `git checkout --` 再 pull。

---

## 三、运行期踩坑

### 3.1 `解压=false` 会继续用旧资产

- Java 侧用 APK 修改时间做版本戳，只在安装/升级后解压一次。
- 调试期反复覆盖安装同版本时，`files/` 里的旧 `_core.so`、旧 frozen 库会继续生效。
- **规则**：改了 Python 或原生扩展，装包前先卸载或清除 `com.vapor.shell` 数据。

### 3.2 吓人但无害的日志

| 日志 | 说明 |
|---|---|
| `读取壁纸位图失败 … READ_EXTERNAL_STORAGE denied` | 被 try-catch 兜住，回退渐变壁纸，不致命 |
| `InterceptorFactory NameNotFoundException`（MIUI） | 系统噪音 |
| `ion ioctl failed` / `avc: denied overcommit_memory` | 系统噪音 |
| `NetworkSecurityConfig: No Network Security Config` | 默认配置，正常；iTunes/CDN 均为 HTTPS |

> 排查启动问题先看 `[vapor] main.py FAILED` 与首条 Java 异常，不要被这些红字带偏。

### 3.3 空查询仍请求 iTunes

- `search("")` 会拼出 `term=`，返回热榜，语义不对。
- 修复：`strip()` 后为空直接返回。提交 `efe3fb6`。

---

## 四、音乐播放器（文档4）审查修复

| 问题 | 根因 | 修复 | 提交 |
|---|---|---|---|
| 切页回桌面后不再自动下一首 | `tick_poll` 注册在页面 cleanup 里被注销 | 改为 App 级常驻 tick | `34d08ca` |
| 进度条首帧跳变 / 总时长错误 | 把 `trackTimeMillis`（整首）当 30 秒试听时长 | 试听时长固定 30s，以 `audioDuration()` 为准；测试样例改用真实 `trackTimeMillis` | `280ae43` |
| 快速切歌偶发旧音频污染 | `prepareAsync` 回调持有旧 player | prepared 回调做身份校验 + 释放前清 listener | `280ae43` |
| `search` watch 泄漏 | `core.watch` 的 stop 函数被丢弃，`reset_state` 不停止 | 保存 `_search_stop`，reset 时调用 | `efe3fb6` |
| 期间每次 `reset_state` 累积 effect | 同上 | 同上；并补回归测试 | `efe3fb6` |
| 封面大图 OOM | `decodeStream` 全尺寸解码后再缩放 | 先算 `inSampleSize` 再解码 | `efe3fb6` |
| iTunes 畸形 JSON 崩溃 | 未捕获解析异常 | 返回空列表并显示失败提示 | `2ba6d56` |
| 锁屏壁纸不跟随桌面 | `system.py` 的 `paint_wallpaper` 没接 wallpaper 状态 | 与桌面同构，优先 blit 真图 | `7dfb8d6` |
| 每帧 3 次 JNI 轮询 | 60fps 下约 180 次/秒跨语言调用 | 100ms 节流（`core.throttle`） | `7dfb8d6` |

> **测试教训**：样例 JSON 把 `trackTimeMillis` 写成 `30000`，恰好等于试听时长，完全掩盖了时长语义错误。fixture 要用真实值。

---

## 五、分发与协作踩坑

### 5.1 storage.to 禁止分享 `.apk`

- API 上传 `.apk` 返回 422（`.apk files can't be shared`）。
- 解决：先 zip 再上传，共享 zip 集合链接。

### 5.2 沙箱重置会清掉 CLI 与网络工具

- `storageto` 二进制、`cargo-ndk`、Rust Android target 都可能在环境重置后消失，需要重装/重装 target。
- Go 的 `GOBIN` 可能指向 mise 的 go 安装目录，`go install` 后要到该目录找二进制。

### 5.3 下载链接在沙箱里 403

- storage.to 前面有 Cloudflare JS 挑战，`curl` 拿到 403 挑战页是正常现象；浏览器打开可正常下载。

### 5.4 Git 提交号会因 rebase 变化

- 本地哈希（如 `25076a4`）rebase 后会被新哈希取代；对外引用提交时以 `git log` 当前结果为准。

---

## 六、一句话总结

这几天所有严重问题都指向同一个主题：**复用构建产物时的「新鲜度」判定**。Python 包、PyO3 扩展、冻结解释器、设备侧解压缓存，四层任何一层落后于源码，都会以「黑屏 / AttributeError / 首帧崩溃」的形式出现；对应的解法是源码 mtime 门禁 + 卸载重装。其次是手动工具链的边界（androidx、隐藏 API、R 包名），以及不要被 MIUI/系统的无害红字带偏。
