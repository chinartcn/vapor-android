# Vapor 性能优化 · 执行文档 2 —— Python 编排与响应式

> 面向执行者的并行下发文档。本文独占 **所有 Python 源文件**，与执行文档 1（Rust 原生计算与上传）文件所有权零重叠，可同时开工、互不依赖。
>
> **2026-11-29 更新**：适配 `vapor-core` / `vapor-ui` 大拆分。本轮拆分中，本文涉及的 9 个热点函数（`template.py`/`paint.py`/`core.py`/`dirty.py`/`svg.py`/`component.py`）行号全部未变；仅 `ui/canvas.py` 的原生访问方式由 `import rust.Vapor` 收敛为 `_native.low_level()`（见 P2）。`python/rust/Vapor.py` 本次未改，P2 前置条件成立。

## 0. 背景与目标

Vapor 的 Python 层承担帧编排、事件分发、响应式 watch 队列、模板求值与组件实例化。本轮审查在这些**已做优化之外**，定位到 9 个尚未处理的真实热点，本文负责其中全部 Python 侧的点。

**本文只做 Python 侧 9 个点**，核心是两件事：
1. **削减帧准备阶段的重复工作**（每帧重复 AST 校验、双重 fb_lock、巨型 ctypes 类型创建、白算字宽、脏区重复合并）；
2. **修掉响应式与数据结构的 O(n)/重复分配**（watch 队列线性操作、深度 watch 双深拷贝、布局回写全树索引、组件元数据重复计算、颜色字符串重解析）。

### 已做过的优化（禁止重复实现）

| 已做 | 位置 |
|---|---|
| 空闲帧跳过渲染 | `ui/app.py::run()` |
| 默认字体栈收敛到 1 个 | `font.py` |
| 布局 Rust 化 + 测量结果按帧缓存 | `ui/layout.py` + `crates/vapor-layout` |
| 脏矩形账本 | `ui/dirty.py` |
| 上屏异步化 + 分阶段埋点 | `ui/app.py` + `crates/vapor-gfx::presenter`（拆分后从 renderer.rs 移入） |
| 原生访问收敛到 `_native` | `Vapor/_native.py`（新增 `low_level()`/`poll_touch()`/`bitmap_font()` 等适配） |

## 1. 范围边界与文件所有权

### 独占可改文件（本文执行者拥有）

| 文件 | 涉及优化点 |
|---|---|
| `python/Vapor/template.py` | P1 |
| `python/rust/Vapor.py` | P2 |
| `python/Vapor/ui/canvas.py` | P2 |
| `python/Vapor/ui/paint.py` | P3 |
| `python/Vapor/ui/layout.py` | P4 |
| `python/Vapor/ui/dirty.py` | P5 |
| `python/Vapor/core.py` | P6、P7 |
| `python/Vapor/svg.py` | P8 |
| `python/Vapor/ui/colors.py` | P8 |
| `python/Vapor/component.py` | P9 |

### 禁改（属于文档 1 或其他边界）

- **所有 `.rs` 文件**（`crates/**`、`rust/**`）——文档 1 独占。
- `include/vapor_abi.h`、`crates/vapor-abi/src/lib.rs`——本文不得新增/改动 C ABI 符号。
- `python/Vapor/ui/app.py`——帧循环主结构已定型，本文不改（P5 的脏区合并缓存放在 `dirty.py` 内部，不动调用方）。

### 与文档 1 的契约（无需对方配合）

- `size()` / `framebuffer()` / `present()` / `present_dirty()` 的**对外签名与语义不变**。P2 只减少内部 fb_lock 调用次数与类型创建，文档 1 不依赖调用次数。
- `dirty.py::ledger.rects()` 的**返回值语义不变**（仍返回合并裁剪后的矩形列表，full 返回 `[]`）。P5 只在内部缓存本帧结果，文档 1 的上传链路照常消费。
- 本文不碰 `present` 链路：脏区上传接线 bug 由文档 1 在 Rust 侧修复，Python 侧无需改动。

## 2. 优化点规格

按预期收益排序。

---

### P1（最高）· 模板表达式每帧重复 AST 校验

**现象与证据**（`python/Vapor/template.py`）
- `386-390` `_compile_expr` 只做 `_validate_expr` 后返回**源码串**。
- `393-398` `_eval` 内 `if isinstance(code, str): _validate_expr(...)` 又校验一次并 `_compile_cached`。
- `435-442` `_invoke_eval` 再 `if isinstance(code, str): _validate_expr(...)` 校验第三次，然后调 `_eval`。
- `737-739` 绑定属性时 `host.bind_attr(node, key, lambda code=code: _eval(code, scope))`——每个插值每帧求值都重复 `ast.parse` + `ast.walk`。

**根因**：同一个表达式字符串在"编译期"和"每次求值"被反复做 AST 沙箱校验，而校验结果是确定的。

**方案**
- 让 `_compile_expr` 直接返回 `_compile_cached(src, "eval")` 的**已编译代码对象**（`_compile_cached` 内部应包含一次校验）。
- `_eval` 保留 `isinstance(code, str)` 兜底分支（供外部直接传源码串），但走正常路径时收到的是 code object，跳过校验。
- 删除 `_invoke_eval` 里重复的 `_validate_expr`。
- 确认所有调用点（`bind_attr`、插值、事件 handler）传入的都是 `_compile_expr` 的产物。

**收益**：高。模板渲染密集场景，每帧省去每个表达式 2~3 次 AST 解析遍历。
**风险**：低-中。必须保证**没有绕过 `_compile_expr` 的源码串**直接进入 `_eval`——否则沙箱校验被跳过，破坏模板安全（这是本项目历史审查的重点红线）。str 兜底分支必须保留校验。
**验收**：`test_fix_template.py`、`test_vapor_showcase.py` 全绿；补一个"恶意表达式（如 `__import__`）必须被拒"的安全用例。

---

### P2 · 每帧双重 fb_lock + 巨型 ctypes 类型创建

**现象与证据**
- `python/rust/Vapor.py:92-95` `size()` 调用 `_lock()`；`124-127` `framebuffer()` 又调 `_lock()`（该文件拆分中**未改**）。
- `python/Vapor/ui/canvas.py:171-172` `Surface.canvas()` 先 `self._rv.framebuffer()` 再 `self._rv.size()`——**每帧两次 fb_lock**。注意拆分后 `self._rv` 在 `__init__:144` 由 `_native.low_level()` 取得（原来直接 `import rust.Vapor`），但 `canvas()` 里的双重锁调用不变。
- `Vapor.py:109-121` `_lock()` 内 `PtrArray = ctypes.c_uint8 * n`（n≈3,686,400）**每次新建 ctypes 数组类型**，再 `cast` + `memoryview`。

**根因**：`size()` 重复加锁（其实 `_lock()` 已把 fb 存到全局 `_fb`，可直接读）；巨型 ctypes 类型对象重复构造（Python 每次 `c_uint8 * n` 都要建类型）。拆分只换了 native 模块的获取入口，未触及这两个热点。

**方案**
- `size()` 改为读缓存：若 `_fb` 已锁定则直接返回 `(_fb.width, _fb.height)`，否则才 `_lock()`。
- 按 n 缓存 `PtrArray` 类型：`_ptr_array_cache: dict[int, type]`，`_lock()` 里 `PtrArray = _ptr_array_cache.setdefault(n, ctypes.c_uint8 * n)`。
- `Surface.canvas()` 可优化为一次调用拿到 buffer + size（如 `framebuffer()` 返回 view 后从全局读 size），但**对外签名不变**。

**收益**：高。每帧少一次 ABI 往返加锁与一次巨型类型构造，帧准备阶段更轻。
**风险**：低。`_fb` 缓存必须在 resize / lock 失效时正确刷新（`resize()` 已清 `_fb`，保持）；size 读缓存不能读到过期尺寸。
**验收**：`test_vapor_ui.py`、`test_dirty_parity.py` 全绿；resize 后立即取 size 必须得到新尺寸。

---

### P3 · 左对齐文本白算字宽

**现象与证据**：`python/Vapor/ui/paint.py:94-101` 每个文本行都执行 `lw = text_width(line, size)`（101 行前的 96 行），但 `lw` **只有** `align == "center"` / `"end"`（97-100）时才用到；默认 `align == "start"` 时这次原生文本测量完全浪费。

**根因**：字宽测量无条件执行，未按需。

**方案**：把 `lw = text_width(line, size)` 移入 `if align == "center"` 与 `elif align == "end"` 两个分支内（`start`/其他对齐不测）。
**收益**：中-高。文本节点多的界面（列表、通知）每帧省去大量无效原生测量调用。
**风险**：零。`lw` 的作用域与语义不变。
**验收**：`test_vapor_ui.py` 文本对齐用例 + 左/中/右三种对齐像素 parity。

---

### P4 · 布局回写全树索引 + 每节点双 Rect 分配

**现象与证据**（`python/Vapor/ui/layout.py`）
- `228-241` `_apply_boxes` 每帧栈遍历整棵树构建 `index = {id(n): n}` 临时字典。
- `240` `n.box = Rect(bx, by, bw, bh)` 新建 Rect；`35-43` `_mark_box_change` 又 `node.prev_box = Rect(...)` 再建一个 Rect——**每节点 2 次 Rect 分配**。

**根因**：Rust 布局返回 `[(id, x, y, w, h)]`，Python 每帧重建 id→node 映射并新建 Rect 对象。

**方案**
- **原地改写**：若 `n.box` 与 `n.prev_box` 是普通可变对象，直接更新其 `x/y/w/h` 字段，避免新建 Rect（先确认 `Rect` 可变；若不可变则至少复用 `prev_box` 对象）。
- 全树 `index` 字典：改为在节点树挂载/结构变化时维护一个持久 `id→node` 映射，每帧只查不建；或让 Rust 布局回传时带上节点的稳定序号（后者需文档 1 配合，**禁止**——保持纯 Python 侧改动，用持久映射方案）。若担心结构变化失效，可在 `instantiate`/`dispose` 处维护，而这些不在本文文件内——**降级方案**：保留每帧建索引，但只优化 Rect 分配（零风险，仍有收益）。
- `_mark_box_change` 的比较用元组 `(old.x,...) != (new.x,...)` 已有，保持。

**收益**：中-高。大节点树每帧省去 N 次 Rect 分配与一次全树 dict 构建。
**风险**：低-中。持久 id 映射的正确性依赖结构变化通知；不确定时用降级方案只做 Rect 原地改写。
**验收**：`test_vapor_ui.py`、`test_dirty.py`（脏区标记依赖 prev_box 对比）全绿；布局后 box 值前后一致。

---

### P5 · 脏矩形每帧重复 O(n²) 合并

**现象与证据**（`python/Vapor/ui/dirty.py`）
- `60-68` `rects()` 每次调用都执行 `merged = _merge(self._rects, self.w, self.h)`。
- `75-97` `_merge` 是两两相交检测的 `while changed` 循环，最坏 O(n²)。
- 调用点 `app.py:103` 与 `paint.py:60` 在同一局部帧内会各调一次 `rects()`——**同一份脏区合并两遍**。

**根因**：`rects()` 无缓存，多次调用重复合并。

**方案**
- `DirtyLedger` 增加本帧缓存 `_rects_cache` 与脏标记：`rects()` 若缓存有效直接返回；`mark_rect`/`mark_full`/`set_canvas`/`begin_frame` 置无效，`end_frame` 清缓存。
- 注意 `rects()` 返回的是列表，调用方不得修改；可返回同一引用或元组（确认调用方只读）。
- **不动 `app.py`/`paint.py` 调用点**（文件所有权约束），缓存放在 `dirty.py` 内部即可自然去重两次调用。

**收益**：中。局部帧内省一次合并；脏区多时更明显。
**风险**：低。失效时机必须覆盖所有会改变 `_rects` 的入口，否则返回过期脏区导致漏绘。
**验收**：`test_dirty.py`、`test_dirty_parity.py`、`test_dirty_reactive.py` 全绿；像素 parity 零差异。

---

### P6 · 深度 watch 双重深拷贝

**现象与证据**：`python/Vapor/core.py:548-563` 深度 watch 的 `job()` 里，`snapshot = _snapshot(v, deep)`（558）与 `cb(to_raw(v), ...)`（563）各自递归构造一遍全量 dict/list。

**根因**：同一响应式对象的原始视图被构造两次。

**方案**：先算一次 `raw = to_raw(v)`，snapshot 基于 raw 构造（或直接复用），回调也用同一个 raw，避免第二次递归拷贝。注意 `_snapshot(deep=True)` 的语义（可能含额外处理），确保只消除重复部分。
**收益**：中。深度侦听大对象（如列表、主题字典）时每次变更省一次全量递归拷贝。
**风险**：低。`to_raw` 与 `_snapshot` 语义差异要核对，别把"快照隔离"优化掉导致引用污染。
**验收**：`test_fix_core.py`、`test_vapor_core.py` 中 watch 相关用例；deep watch 的回调新旧值语义不变。

---

### P7 · watch 队列的 O(n) 去重与头删

**现象与证据**：`python/Vapor/core.py:503-519`
- `_jobs: list`，`_queue_job`（506-508）用 `if job not in _jobs` 线性去重。
- `flush_jobs`（514-516）`job = _jobs.pop(0)` 列表头部删除，O(n) 搬移。
- `_ticks` 同样 `pop(0)`（517-519）。

**根因**：队列用 list 实现，去重与头删都是线性。

**方案**
- `_jobs` 改用 `collections.OrderedDict`（job → None）：`_queue_job` 用 `dict.setdefault`，`flush_jobs` 用 `popitem(last=False)`。
- 去重语义从 `==` 变为按 key 哈希/身份——闭包通常按身份哈希，行为等价；**注意**：若历史上依赖 `job.__eq__` 去重两个不同闭包，语义会变，需评估（一般 watch 闭包不会定义 `__eq__`）。
- `_ticks` 同理改 deque 或 OrderedDict。

**收益**：中。同一 tick 内大量 watch 回调/next_tick 时，队列操作从 O(n²) 降为 O(n)。
**风险**：低-中（去重语义变化）。见上。
**验收**：`test_vapor_core.py` 的 watch 去重/next_tick 用例；"同一 tick 多次写只回调一次"语义不变。

---

### P8 · 颜色字符串每帧重解析

**现象与证据**：`python/Vapor/svg.py:49-74` `color_value` 每次走正则 / `int(s, 16)`；`python/Vapor/ui/colors.py:28-33` `color()` 对字符串走 `svg_mod.color_value`。静态图标填充色、节点 bg/color 每帧重解析相同字符串。

**根因**：字符串到颜色的解析结果未缓存。

**方案**：给 `svg.py::color_value` 加 `functools.lru_cache(maxsize=512)`（入参需可哈希：str/int）；或在 `parse_svg` 时预解析为 int。前者最小改动。
**收益**：中-低。SVG 图标密集场景。
**风险**：低。`lru_cache` 要求入参不可变可哈希；确认 `color_value` 入参类型。
**验收**：`test_vapor_sdk.py`/SVG 相关用例；颜色解析结果前后一致。

---

### P9 · 组件实例化重复元数据计算

**现象与证据**（`python/Vapor/component.py`）
- `537-594` `_normalize_props` 每次实例化重建 schema。
- `488`、`670-677`、`728-745` setup 的 MRO 扫描、`_call_hook` 的 `inspect.signature` 每次调用重算。

**根因**：类级别的元数据（schema、方法绑定、签名）未缓存，每次实例化/调用重算。

**方案**：按类缓存 schema（`@lru_cache` 或类属性 `_schema_cache`）、绑定方法与签名。列表/v-if 频繁重建组件时收益明显。
**收益**：中-低（列表重建场景明显）。
**风险**：中。动态修改 props 定义/schema 时缓存需失效——若项目支持运行时改 schema，必须提供失效钩子；否则容易引入陈旧元数据 bug。
**验收**：`test_vapor_component.py`、`test_fix_component.py` 全绿；动态 props 场景（若有）验证缓存失效。

## 3. 实现坑（务必遵守）

- **模板沙箱是红线**：P1 绝不能让未校验源码绕过 `_validate_expr` 直接进 `eval`。str 兜底分支必须保留校验，并补安全用例。
- **fb_lock 缓存时效性**：P2 的 `_fb` 缓存必须在 resize / lock 失效时刷新，避免读到过期尺寸/悬垂指针。
- **脏区失效全覆盖**：P5 缓存必须在新矩形标记、full、set_canvas、begin_frame 时全部置无效，漏一个就会漏绘。
- **Rect 可变性**：P4 原地改写前先确认 `Rect` 是否可变；不可变时用降级方案（只保留 `prev_box` 对象复用），别强行改导致脏区对比错乱。
- **watch 去重语义**：P7 从 `==` 变身份哈希，确认没有依赖 `__eq__` 去重的用例。
- **C ABI 冻结**：本文不碰 `present` 链路、不新增符号，脏区上传的 Rust 修复属文档 1。

## 4. 验收测试

1. **全量回归**：`python3 -m pytest -q`（基线：390 passed / 1 skipped）。必须从最新源码重建 native 扩展后再跑（本项目出现过接旧 `.so` 导致假失败）。
2. **分模块**：`test_fix_template.py`/`test_vapor_showcase.py`（P1 安全）、`test_vapor_ui.py`/`test_dirty_parity.py`（P2-P4）、`test_dirty*.py`（P5）、`test_fix_core.py`/`test_vapor_core.py`（P6-P7）、`test_vapor_component.py`（P9）。
3. **像素 parity**：P2-P5 改动前后，同一场景导出帧缓冲逐字节比对必须零差异。
4. **模板安全用例**：`{{ __import__('os').system('echo pwn') }}` 之类必须被 AST 校验拒绝。
5. **脏区有效性**：局部改动时 `ledger.rects()` 缓存返回的矩形必须与实际变化区域一致（配合文档 1 的 present 探针验证上传量下降）。

## 5. 编排层总验收（两份文档合入后由编排层执行）

1. 文件所有权：文档 1 只改 `.rs`，文档 2 只改 `.py`，`git diff` 零交叉。
2. `cargo check --workspace` + 从最新源码重建三个 native 扩展（拆分后由 `vapor-reactive`→`Vapor._core`、`vapor-ui`→`Vapor._ui`、`vapor-sdk`→`Vapor._sdk` 提供，勿接旧 `.so`）。
3. 全量 Python 测试 + 模板安全用例 + 像素 parity。
4. 端到端无头演示：`VAPOR_DEMO_FRAMES=3 python3 -m examples.vapor_os.main` 与 `run_showcase` 8 场景全部出帧。
5. 若做真机验证：确认日志中上传像素量随内容变化（脏区修复生效），且点击响应延迟未回退（帧准备优化生效）。
