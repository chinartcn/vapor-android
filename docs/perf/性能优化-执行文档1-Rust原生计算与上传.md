# Vapor 性能优化 · 执行文档 1 —— Rust 原生计算与上传

> 面向执行者的并行下发文档。本文独占 **所有 Rust 源文件**，与执行文档 2（Python 编排与响应式）文件所有权零重叠，可同时开工、互不依赖。
>
> **2026-11-29 更新**：适配 `vapor-core` / `vapor-ui` 大拆分（17 个 crate）。本轮拆分**只是物理搬移文件、代码逻辑一行未改**，下述 9 个热点全部原样保留，仅路径与行号已按新结构校正。

## 0. 背景与目标

Vapor 的渲染主链是 `Python 编排 → Rust 布局 → CPU 光栅 → 共享帧缓冲 → 异步上屏`。最近已有一串 perf 提交（空闲跳帧、字体栈收敛、上屏异步化、布局 Rust 化 + 按帧测量缓存）。本轮审查在这些**已做优化之外**，又定位到 10 个尚未处理的真实热点，按语言边界切成两份。

**本文只做 Rust 侧 9 个点**，核心是两件事：
1. **把被架空的脏区上传真正接通**（当前 Android 每帧都在做整帧 memcpy + 全帧纹理上传，脏矩形账本白算了）；
2. **削减布局 / 文本字形 / 绘制热路径的每帧堆分配**。

### 拆分后的 crate 映射（旧 → 新）

| 旧文件 | 新 crate / 文件 |
|---|---|
| `vapor-core/src/renderer.rs` | `crates/vapor-gfx/src/lib.rs` |
| `vapor-core/src/state.rs` | `crates/vapor-state/src/lib.rs` |
| `vapor-core/src/{log,jni,jni_table,fs,python,extension,api}.rs` | `crates/vapor-log` / `vapor-jni`(jni.rs+table.rs) / `vapor-fs` / `vapor-py` / `vapor-ext` / `vapor-api-table`（各自 `src/lib.rs`） |
| `vapor-core/src/lib.rs` | `crates/vapor-core/src/lib.rs`（保留 C ABI，`pub mod ui`） |
| `vapor-ui/src/font.rs` / `text.rs` | `crates/vapor-font/src/font.rs` / `text.rs` |
| `vapor-ui/src/mat.rs` / `path.rs` | `crates/vapor-geom/src/mat.rs` / `path.rs` |
| `vapor-reactive/src/draw.rs` | `crates/vapor-raster/src/lib.rs` |
| `vapor-reactive/src/signals.rs` | `crates/vapor-signals/src/lib.rs` |
| `vapor-layout/src/lib.rs` | 同路径（未拆） |

### 已做过的优化（禁止重复实现）

| 已做 | 新位置 |
|---|---|
| 空闲帧跳过渲染 | `python/Vapor/ui/app.py::run()` |
| 默认字体栈收敛到 1 个 | `python/Vapor/font.py` |
| 上屏异步化 + 事件锁解耦 + 分阶段埋点 | `vapor-gfx/src/lib.rs::presenter` / `app.py` |
| 布局核心 Rust 化 | `crates/vapor-layout/src/lib.rs` + `rust/vapor-ui/src/layout_bridge.rs` |
| 布局测量按帧缓存 | `vapor-layout/src/lib.rs::Ctx::memo` |
| 脏矩形账本 + GL 逐行上传实现 | `ui/dirty.py` + `vapor-gfx/src/lib.rs::draw` |

> 本文的 P0 不是"重新实现脏区"，而是**修复接线 bug 让已有的逐行上传真正生效**。

## 1. 范围边界与文件所有权

### 独占可改文件（本文执行者拥有，其他人不得改）

| 文件 | 涉及优化点 |
|---|---|
| `crates/vapor-gfx/src/lib.rs` | P0、P1（Frame/缓冲池）、P9 关联 |
| `crates/vapor-core/src/lib.rs` | P0（`vapor_fb_present_dirty` 调用）、P9（清屏） |
| `crates/vapor-state/src/lib.rs` | P1（如需加缓冲池字段/复用 Vec） |
| `crates/vapor-layout/src/lib.rs` | P2 |
| `rust/vapor-ui/src/layout_bridge.rs` | P3 |
| `crates/vapor-font/src/font.rs` | P4 |
| `crates/vapor-font/src/text.rs` | P5 |
| `crates/vapor-geom/src/path.rs` | P6 |
| `crates/vapor-raster/src/lib.rs` | P7 |
| `crates/vapor-signals/src/lib.rs` | P8 |

新增模块建议**内联为文件内 `private mod`** 以避免碰各 crate 的 `lib.rs`；若确实要独立文件（如 P6 的 path 缓存），只改对应 crate 的 `lib.rs` 加 `mod`（`vapor-geom/src/lib.rs` 已有 `pub mod path`，可直接在该文件内加缓存）。

### 禁改（属于文档 2 或其他边界）

- **所有 `.py` 文件**（`python/Vapor/**`、`python/rust/**`）——文档 2 独占。
- `include/vapor_abi.h`、`crates/vapor-abi/src/lib.rs`——稳定 ABI，本文不新增/改动 C ABI 符号。
- 根 `Cargo.toml` / `Cargo.lock`——不得改依赖与 workspace 结构（新 crate 已在 workspace members 就位）。

### 与文档 2 的契约（无需对方配合）

- `vapor_fb_lock/fb_unlock/fb_present_dirty` 的 **C ABI 语义保持不变**；Python 侧已经正确把脏矩形数组传给 `vapor_fb_present_dirty`（`python/rust/Vapor.py:135`，本次拆分未改该文件），本文只修 Rust 内部接线，**Python 侧无需改动**。
- 帧缓冲仍是单块 `0xAARRGGBB` 逻辑像素缓冲（`vapor-state/src/lib.rs::State::framebuffer`）；P1 双缓冲池不得改变"Python 通过 C ABI 直接写 framebuffer"的契约。
- PyO3 导出函数签名（`layout`、Canvas 各绘制方法）保持不变。
- 注意 Python 原生访问已收敛到 `_native`（`_native.low_level()`），但 `rust/Vapor.py` 里的 `_lock`/`size`/`present_dirty` 本次拆分**未改**，P2 前置条件成立。

## 2. 优化点规格

按预期收益排序。每个点给出：现象与证据 → 根因 → 方案 → 收益/风险 → 验收。

---

### P0（最高）· 修复脏区上传被架空 + 消除每帧整帧 clone

**现象与证据**
- `vapor-core/src/lib.rs:160-169` `vapor_fb_present_dirty` 正确把 `rects` 转成 `regions` 传给 `renderer::present_regions(regions)`（169 行）。
- `vapor-gfx/src/lib.rs:602` 却把参数写成 `_regions` 并**完全忽略**，仅在 `#[cfg(target_os="android")]` 分支里做 `s.framebuffer.clone()`（606 行，720×1280×4 ≈ 3.7MB 分配 + memcpy）后 `presenter::publish`。
- `vapor-gfx/src/lib.rs:563` presenter 线程调用 `gl.draw(&frame.pixels, w, h, None)`——**永远传 None**。
- 而 `vapor-gfx/src/lib.rs:306-364` 的 `draw()` 其实已完整支持脏区逐行上传（ES2 无 `GL_UNPACK_ROW_LENGTH` 时按 `h=1` 逐行 `glTexSubImage2D`，Y 不翻转，坐标 clamp 都正确）。

**根因**：异步上屏重构时，`present_regions` 的 `regions` 参数被丢弃，`presenter::Frame`（`vapor-gfx/src/lib.rs:515-519`，只有 `pixels/w/h`）也没有携带脏区字段，导致 CPU 侧辛辛苦苦算出的脏矩形从未到达 GL 层。当前每次 present 都是整帧上传——脏区优化在 Android 上等于没做。

**方案**
1. 给 `presenter::Frame`（`vapor-gfx/src/lib.rs:515`）增加字段 `regions: Vec<VaporRect>`（或 `Option<Vec<VaporRect>>`）。
2. `present_regions(regions: Option<&[VaporRect]>)`：把 `regions` 拷贝进一个小 Vec（数量通常 < 几十），随 `publish(pixels, w, h, regions)` 传给渲染线程。
3. presenter 线程 `gl.draw(&frame.pixels, w, h, Some(&frame.regions))`；`regions` 为空/全屏时 `draw()` 内部已有 full 兜底（332-338），保持正确。
4. 保留 `pub fn present()`（`vapor-gfx/src/lib.rs:498`）走 `present_regions(None)` 的全帧路径，供无脏区场景与旧调用兼容。
5. **同步修 P9**：`draw()` 只上传脏区后，整帧 `framebuffer.clone()` 仍需保留（GL 在另一线程异步消费），但可结合 P1 双缓冲池消除重复分配。

**收益**：极高。动态 UI（列表滚动、动画、打字）通常只有 5%~20% 像素变化，纹理上传带宽与 `glTexSubImage2D` 调用量可降一个数量级；同时去掉一次 3.7MB memcpy 的分配抖动。
**风险**：中。需保证 `regions` 坐标语义与 `draw()` 一致（逻辑像素、左上原点、Y 不翻转）——`draw()` 现有实现已是此语义，照抄即可。首帧/resize 必须走全帧（`draw()` 已处理 `tex_w/tex_h` 变化，324 行）。
**验收**：见 §4 的"present 参数探针"——同等内容改动下，上传像素总量应显著下降；像素 parity 测试必须零差异。

---

### P1 · 帧缓冲双缓冲 / 缓冲池，消除每帧 3.7MB 分配

**现象与证据**：`vapor-gfx/src/lib.rs:606` 每次 present 都 `s.framebuffer.clone()`；`presenter::Frame.pixels: Vec<u8>`（515-519）每帧新建、draw 后丢弃。60fps 下每秒约 220MB 分配/释放。

**根因**：帧快照 Vec 没有复用；逻辑线程写帧与渲染线程消费之间没有缓冲池。

**方案**
- 在 `crates/vapor-gfx/src/lib.rs` 内新增缓冲池（可内联 `pub(crate) mod fb_pool`）：固定 2~3 块 `Vec<u8>`，`present` 从池取一块，`copy_from_slice` 拷贝帧缓冲，`publish` 给渲染线程；渲染线程 draw 完成后把 Vec 归还池。
- 用 `Mutex<Vec<Vec<u8>>>` 管理空闲块；池空时按需分配（首帧），之后稳定复用。
- resize 时清空池中尺寸不符的块（帧缓冲尺寸在 `vapor-state/src/lib.rs:144` 的 resize 里变化）。
- 与 P0 联动：池块可只拷贝脏区覆盖的行区间（复杂，可选），先做整块复用即可拿到大部分收益。

**收益**：高。消除稳态下每次 present 的大块堆分配与 TLAB 抖动。
**风险**：低-中。需正确归还（presenter 每条分支都 return），resize/丢弃旧帧时校验尺寸；池块数量固定避免无限增长。

---

### P2 · 布局内核 Ctx 的每帧 Vec / collect / clone 风暴

**现象与证据**（`crates/vapor-layout/src/lib.rs`）
- `158` `n.text.clone()`——节点文本每帧复制。
- `167-171` `self.eff[idx].iter().copied().filter(...).collect()`——`intrinsic` 里分配 `kids` Vec。
- `207`、`251` `self.eff[idx].clone()`——`measure`/`place` 各克隆一次孩子索引 Vec。
- `258-264` `place` 里两次 `filter().collect()` 分流 `flow_kids`/`abs_kids`。
- `288/291/293` `grows`/`extra`/`vec![0.0; n]` 每节点多次 Vec 分配。
- `365/374` `self.nodes[idx].children.clone()`。
- `Ctx::memo`（146-152）只缓存结果，这些临时 Vec 每帧重算。

**根因**：`intrinsic/measure/place` 递归中对孩子集合反复 clone + filter + collect；`memo` 命中的节点虽然跳过递归，但 `place` 阶段仍全量执行。数百~数千节点 × 每节点多次分配，是布局耗时主因之一。

**方案**
- 在 `Ctx` 增加可复用 scratch 字段：`flow_kids: Vec<usize>`、`abs_kids: Vec<usize>`、`sizes: Vec<(f64,f64)>`、`grows: Vec<f64>`、`extra: Vec<f64>`，每次使用前 `clear()`（保留容量）。
- `intrinsic`/`place` 用一次遍历把孩子按 `absolute` 分流进两个 scratch Vec，替代两次 `filter().collect()`。
- `intrinsic` 的 text 改为借用 `&self.nodes[idx].text`（先取 tag/size 等值，再按需要借用 text），去掉 `clone()`；注意与 `&mut self` 方法调用的借用冲突，用局部作用域限定借用期。
- `measure`/`place` 里 `self.eff[idx].clone()` 改为对 `&self.eff[idx]` 的借用迭代（若借用检查器因递归 `&mut self` 受阻，则把 `eff[idx]` swap 到 scratch 再迭代）。
- `place` 已有 `memo` 的节点可跳过 `intrinsic` 子测量，但 `place` 本身必须执行以写 `box_`——保持不变，只优化其内部。

**收益**：高。布局 CPU 分配次数大幅下降，深树 / 抽屉 / App Grid 场景明显。
**风险**：中（Rust 借用检查）。scratch 与 `&mut self` 递归调用可能冲突，必要时用 `std::mem::take` 借出再放回。
**验收**：`cargo test -p vapor-layout`（内置 tests 在 `lib.rs:400+`）；对比优化前后同一树的 `box_`/intrinsic 结果必须完全一致。

---

### P3 · layout_bridge 属性读取的 PyO3 往返

**现象与证据**（`rust/vapor-ui/src/layout_bridge.rs`，本次拆分未改该文件）
- `22-27` `get()` 每次 `d.call_method1("get", (key,))`。
- `build_node`（120-205）每节点约 18 次 `get()` + 多次 `getattr()`（tag/text/props/children/clip/scroll_y）。
- `PyMeasure::text_width/line_height/wrap_lines`（213-242）每次文本度量都 `f.call_method1(...)` 回调 Python 再 extract。

**根因**：Rust 布局在读入树时逐属性跨语言调用；千节点树每帧产生约 2 万次 Python 方法调用；文本度量又逐次回调 Python 字体对象。

**方案**
- 入口处对 `props` 做**一次 `items()` 迭代**，把需要的键收进一个 Rust 结构（保留 `.get(key)` 语义以兼容 `core.Reactive` 等 Mapping：先尝试 `call_method1("items")`，失败再回退逐键 `get()`）。这样普通 dict 的读取从 N 次往返降到 1 次。
- `tag/text/children/clip/scroll_y` 等节点自身属性无法批量，保持 `getattr`，但合并对同一属性的重复读取。
- 文本度量：拆分后字体已独立为 `vapor-font` crate，`active_font()` 若传入 Rust `FontStack` 的 Py 包装，可在 `PyMeasure` 里 downcast 取出 `Arc<Face>` 直接调 `vapor_font::font::measure`（与 P4 联动），避免回调 Python；downcast 失败时保留现有回调兜底。

**收益**：高（初始化/路由切换/列表重建时树重建频繁），稳态布局也受益。
**风险**：中。`items()` 快路径与 `.get()` 回退必须语义一致（缺失键、值为 None、字符串数字等），现有 `f64_or0`/`to_num` 的转换逻辑要原样保留。
**验收**：Python 侧 `test_vapor_ui.py`/`test_vapor_font.py` 全绿；构造含 `Reactive` props 的节点验证回退分支正确。

---

### P4 · 字体 advance 每字符重复查表

**现象与证据**（`crates/vapor-font/src/font.rs`）
- `advance_of`（93-101）每字符 `face.glyph_index(ch)` + `glyph_hor_advance(gid)`，未缓存。
- `has_glyph`（86-91）又一次 `glyph_index`。
- `pick`（350-357）+ `measure`（359-368）逐字符 `pick` → `advance_of`，CJK 文本每帧数千次 ttf-parser 查询。
- 对比：`Face.cache`（44 行）已经缓存了**光栅化字形**（`glyph()` 115-127），但**宽度度量没缓存**。

**根因**：advance 度量走 ttf-parser，比缓存命中慢得多；同一 `(字符, 字号)` 在测量与绘制中重复查询。

**方案**
- 在 `Face` 增加 `advance_cache: Mutex<HashMap<(u32, u64), f32>>`（key = `(ch as u32, size_key(px))`，复用现有 `size_key` 47-50）。
- `advance_of` 先查缓存，未命中再 `glyph_index`+`glyph_hor_advance` 并写入。
- `pick` 可返回 `(face, gid)` 供 `draw_line`（396）复用 `gid`，避免绘制时再查一次。
- 缓存上限保护（如超 N 条清空），避免动态文本撑爆内存。

**收益**：中-高。文本测量是布局热点，CJK 场景尤为明显。
**风险**：低。`Mutex` 锁粒度要小（只在查/写缓存时持锁），不要包住整个测量循环。
**验收**：`test_vapor_font.py` + `test_vapor_ui.py`；同一文本 measure 结果前后一致。

---

### P5 · 折行字符串的逐段堆分配

**现象与证据**（`crates/vapor-font/src/text.rs`）：`66` `wrap_text` 中 `80` `chars().collect()`、`77/85` `String::new()`、`101/111` `trim_end().to_string()`、`122` `String::new()`。每段折行多次分配 token String + char Vec。

**根因**：折行算法把字符收集成 Vec、把 token 拼成 String，均每帧分配。

**方案**：改用 `&str` 字节切片 + `char_indices()` 游标扫描，按字节区间切分，避免 intermediate `String`/`Vec<char>`；确需返回字符串的边界只 `to_string()` 一次。与 P4 的 `advance_of` 缓存叠加收益。
**收益**：中。多行文本 / 长文案场景。
**风险**：低。注意 UTF-8 字符边界（按 `char_indices` 对齐，勿在字节中间切）。
**验收**：`test_vapor_ui.py` 中 wrap 相关断言 + 中文折行用例。

---

### P6 · SVG path 每帧重复解析

**现象与证据**：`crates/vapor-geom/src/path.rs:271` 的 `pub fn parse(d, tol)` 每次把 path 字符串全量解析并 flatten（`157/173/190` 的 flatten 函数）。同一图标 path 每帧重解析。

**根因**：静态图标的 path 数据不变，却没有解析结果缓存。

**方案**：在 `vapor-geom/src/path.rs` 内新增按 `(String, f64) -> Arc<Vec<Polyline>>` 的有界 LRU 缓存（容量常量，如 256 条）。在 `parse()` 入口查缓存，命中直接返回。缓存放该文件内或内联 `mod`，无需改 `vapor-geom/src/lib.rs`（已有 `pub mod path`）。
**收益**：中（图标密集界面）。
**风险**：低。缓存 key 要包含影响 flatten 的所有参数（至少 `d` 与 `tol`）。
**验收**：解析结果前后一致；`test_vapor_sdk.py` 等涉及 path 的测试。

---

### P7 · blit 每帧整图临时拷贝

**现象与证据**：`crates/vapor-raster/src/lib.rs:468` `unsafe { std::slice::from_raw_parts(src_addr as *const u8, need) }.to_vec();`——每次 blit 分配并复制整张源图（`with_pixels` 在 287 行）。

**根因**：`blit` 为"安全"先复制源缓冲，但调用发生在 PyO3 方法内、GIL 持有期，源缓冲地址稳定，复制多余。

**方案**：改为借用 `&[u8]` 直接读，目标缓冲仍通过 `with_pixels` 写。消除 `to_vec()`。若担心源与目标别名，加 `src_addr` 与目标地址重叠检测，重叠时保留拷贝兜底。
**收益**：中。图片/图标每帧 blit 时消除分配抖动。
**风险**：低-中（别名安全）。GIL 期源内存稳定是前提，需在注释里写清。
**验收**：blit 像素 parity（含重叠/半透明 alpha 场景）。

---

### P8 · 响应式调度的每帧小分配

**现象与证据**（`crates/vapor-signals/src/lib.rs`）
- `286` `let mut stack: Vec<Id> = vec![dep];`——每次 signal 写分配传播栈。
- `503` `Py::new(py, EffectHandle{id})`——带自定义 scheduler 的 effect 每次 flush 新建 Py 对象。
- `261-270` `has_dep` 线性扫描——依赖多时趋近 O(n²)。

**根因**：传播栈、EffectHandle 未复用；依赖查找用线性结构。

**方案**
- `Arena` 增加可复用的 `prop_stack: Vec<Id>`，`signal_set` 时 `clear()` 后复用，替代 `vec![dep]`。
- `Node` 缓存 `handle: Option<Py<EffectHandle>>`，首次创建后复用（scheduler 变更时失效）。
- `track`/`has_dep` 在依赖数超过阈值时改用 `HashSet<Id>`（小集合仍用线性）。
- 保持 `flush`（457）的 `queued`/`flushing` 语义与 `MAX_FLUSH_ITERS`（25/485）防环保护不变。

**收益**：中。高频响应式更新（拖拽、滑块、动画绑定）场景。
**风险**：低。需保证 handle 复用不会让 scheduler 拿到过期 effect。
**验收**：`test_vapor_core.py`、`test_fix_core.py` 全绿；watch 只回调一次的语义不变。

---

### P9 · 帧缓冲清屏逐像素写 → u32 向量化

**现象与证据**：`crates/vapor-core/src/lib.rs:179-189` `vapor_fb_clear` 中 `188` `for px in s.framebuffer.chunks_exact_mut(4)` 逐字节写，约 92 万像素/帧做 4 次赋值。

**根因**：按字节循环，未利用 32 位整字写与 `slice::fill`。

**方案**：把 RGBA 打包成一个 `u32`（`0xAARRGGBB` 与本机字节序），用 `bytemuck::cast_slice_mut::<u8,u32>()`（或 `unsafe` 对齐转换）后 `fill(packed)`。**不得新增依赖**——若无 bytemuck 则用 `unsafe { slice::from_raw_parts_mut(ptr as *mut u32, len/4) }.fill(packed)`，并说明对齐安全（u8 Vec 首地址实践上按 4 对齐，或手动检查）。
**收益**：中-低。全帧清屏时才触发（脏区模式下只在 full 帧），收益有限但改动极小。
**风险**：低。字节序要核对（ARM/Android 为小端，`0xAARRGGBB` 内存布局为 `BB GG RR AA`）。
**验收**：清屏后颜色 parity 测试（对比逐字节版本）。

## 3. 实现坑（务必遵守）

- **脏区 Y 轴不翻转**：`draw()`（`vapor-gfx/src/lib.rs:306-364`）现有逐行上传用 `glTexSubImage2D` 的 `y` 直接取逻辑坐标，与全帧路径一致。不要"顺手"改成翻转，否则脏区与全帧像素位置错位。
- **ES2 没有 `GL_UNPACK_ROW_LENGTH`**：脏区行在帧缓冲里不连续，必须按 `h=1` 逐行上传（P0 沿用现有 `draw()` 实现）。
- **首帧 / resize 必须全帧**：`draw()` 用 `tex_w/tex_h` 判定（324 行），P0/P1 不得绕过。
- **`present()` 全帧兼容**：无脏区或旧调用仍走 `present_regions(None)`，`draw()` 的 full 兜底要保证。
- **借用检查器**：P2 scratch 与递归 `&mut self` 冲突时用 `std::mem::take` 借出再放回，别用裸指针硬绕过。
- **C ABI 冻结**：本文不新增/改动任何 `vapor_*` 导出符号，`include/vapor_abi.h` 不动。
- **拆分后依赖方向**：`vapor-gfx` 依赖 `vapor-state`（帧缓冲）与 `vapor-log`；P1 缓冲池放 `vapor-gfx` 内即可，不要反向依赖 `vapor-core`。

## 4. 验收测试

1. **编译**：`cargo check --workspace` 与 `cargo test --workspace` 全绿（本机 target；Android cfg 段靠代码审视 + 后续真机编译）。workspace 已含 17 个 crate（见根 `Cargo.toml`）。
2. **布局一致性**：`cargo test -p vapor-layout`，对比 P2 前后同一输入树的所有 `box_`/intrinsic 结果必须完全一致。
3. **present 参数探针**（P0 核心验收）：在 `vapor-gfx::present_regions` 打点记录 `regions.len()` 与 `draw()` 累加的上传像素量；构造"只改一个按钮文字"的帧，确认上传像素总量远小于全屏（应接近该按钮包围盒），且 `regions` 不再恒为 None。
4. **像素 parity**：同一场景分别用全帧（`present()`）与脏区（`present_dirty()`）渲染，导出帧缓冲逐字节比对必须零差异。
5. **字体/折行**：`python3 -m pytest -q tests/test_vapor_font.py tests/test_vapor_ui.py`（需本机重建 native 扩展后运行，勿接旧 `.so`）。
6. **响应式**：`test_vapor_core.py`、`test_fix_core.py` 全绿，watch 去重/只回调一次语义不变。

> ⚠️ 跑 Python 测试前必须从最新源码重建 native 扩展：本项目此前出现过"接旧 `.so` 导致假失败"的情况。拆分后原生模块由三个 maturin crate 提供（`vapor-reactive`→`_core`、`vapor-ui`→`_ui`、`vapor-sdk`→`_sdk`），重建时注意全部装上。

## 5. 编排层总验收（两份文档合入后由编排层执行）

1. 确认文件所有权：文档 1 只改 `.rs`，文档 2 只改 `.py`，`git diff` 零交叉。
2. `cargo check --workspace` + 从最新源码重建三个 native 扩展（`_core`/`_ui`/`_sdk`）。
3. 全量 Python 测试：`python3 -m pytest -q`（基线：390 passed / 1 skipped）。
4. 端到端无头演示：`VAPOR_DEMO_FRAMES=3 python3 -m examples.vapor_os.main` 与 `run_showcase` 8 场景全部出帧。
5. present 探针 + 像素 parity（见 §4.3/4.4）。
6. 真机（有 NDK 环境）`./gradlew :app:assembleDebug` 编译 + 装机验证脏区上传生效（日志中上传像素量随内容变化）。
