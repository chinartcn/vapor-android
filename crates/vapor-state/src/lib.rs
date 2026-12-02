//! 全局运行时状态。使用 `OnceLock<Mutex<State>>` 保证跨 ABI 调用与 Python GIL
//! 释放期间的状态安全。

use std::collections::VecDeque;
use std::ffi::CString;
use std::sync::{Mutex, OnceLock};
use vapor_abi::{VaporEvent, VaporFramebuffer, VaporShapeCmd, VAPOR_ERR_STATE, VAPOR_OK};

/// 待由 GPU 执行的形状命令队列。Python 渲染线程 push，presenter 线程 consume。
static SHAPE_CMDS: Mutex<Vec<VaporShapeCmd>> = Mutex::new(Vec::new());

/// 追加一条 GPU 形状命令（绘图原语调用时）。
pub fn push_shape(cmd: VaporShapeCmd) {
    if let Ok(mut q) = SHAPE_CMDS.lock() {
        q.push(cmd);
    }
}

/// 取走当前帧的全部形状命令并清空（present 时调用）。
pub fn take_shapes() -> Vec<VaporShapeCmd> {
    SHAPE_CMDS
        .lock()
        .map(|mut q| std::mem::take(&mut *q))
        .unwrap_or_default()
}

pub const DEFAULT_W: i32 = 720;
pub const DEFAULT_H: i32 = 1280;

pub struct State {
    pub initialized: bool,
    pub width: i32,
    pub height: i32,
    /// RGBA8888 像素缓冲，Python 通过 C ABI 直接写这里。
    pub framebuffer: Vec<u8>,
    pub generation: u64,
    pub bg_color: u32,
    pub title: String,
    pub app_dir: String,
    pub private_dir: String,
    pub external_dir: String,
    pub python_ready: bool,
    /// `vapor_fb_lock` 与 `vapor_fb_unlock` 之间的互斥标记。
    /// 加锁期间禁止 resize（会重新分配 Vec 并让已交出的指针悬垂）。
    pub fb_locked: bool,
    /// 设备像素密度（dp -> px 的倍数）。帧缓冲用逻辑尺寸，GL 视口用物理尺寸。
    pub density: f32,
}

impl Default for State {
    fn default() -> Self {
        Self {
            initialized: false,
            width: DEFAULT_W,
            height: DEFAULT_H,
            framebuffer: vec![0; (DEFAULT_W * DEFAULT_H * 4) as usize],
            generation: 0,
            bg_color: 0xFF101418, // 0xAARRGGBB：深灰蓝
            title: "Vapor".into(),
            app_dir: String::new(),
            private_dir: String::new(),
            external_dir: String::new(),
            python_ready: false,
            fb_locked: false,
            density: 1.0,
        }
    }
}

static STATE: OnceLock<Mutex<State>> = OnceLock::new();

pub fn state() -> &'static Mutex<State> {
    STATE.get_or_init(|| Mutex::new(State::default()))
}

/// 缓存的 CString 路径，避免每次 ABI 调用重复分配。
static PATHS: OnceLock<Mutex<[CString; 3]>> = OnceLock::new();
/// 旧路径字符串：`set_paths` 替换后仍保留，避免此前通过 `vapor_fs_*_dir()`
/// 返回给 C/Python 的指针悬垂。路径只在初始化/重建时设置，数量极少。
static RETIRED_PATHS: OnceLock<Mutex<Vec<CString>>> = OnceLock::new();

fn retired_paths() -> &'static Mutex<Vec<CString>> {
    RETIRED_PATHS.get_or_init(|| Mutex::new(Vec::new()))
}

fn empty_cstring() -> CString {
    CString::new("").unwrap()
}

pub fn set_paths(app: &str, private: &str, external: &str) {
    let mut s = state().lock().unwrap();
    s.app_dir = app.into();
    s.private_dir = private.into();
    s.external_dir = external.into();
    let arr = [
        CString::new(app).unwrap_or_else(|_| empty_cstring()),
        CString::new(private).unwrap_or_else(|_| empty_cstring()),
        CString::new(external).unwrap_or_else(|_| empty_cstring()),
    ];
    let slot = PATHS.get_or_init(|| Mutex::new([empty_cstring(), empty_cstring(), empty_cstring()]));
    let mut paths = slot.lock().unwrap();
    let old = std::mem::replace(&mut *paths, arr);
    drop(paths);
    // 保留旧 CString 直到进程结束：此前返回过的指针继续有效，不再悬垂。
    if old.iter().any(|p| !p.as_bytes().is_empty()) {
        if let Ok(mut retired) = retired_paths().lock() {
            retired.extend(old);
        }
    }
}

fn path_ptr(idx: usize) -> *const std::os::raw::c_char {
    PATHS
        .get_or_init(|| Mutex::new([empty_cstring(), empty_cstring(), empty_cstring()]))
        .lock()
        .unwrap()[idx]
        .as_ptr()
}

pub fn app_dir_ptr() -> *const std::os::raw::c_char {
    path_ptr(0)
}
pub fn private_dir_ptr() -> *const std::os::raw::c_char {
    path_ptr(1)
}
pub fn external_dir_ptr() -> *const std::os::raw::c_char {
    path_ptr(2)
}

/// 设置设备像素密度（Android DisplayMetrics.density）；限制在合理区间避免异常输入。
pub fn set_density(d: f32) {
    let d = if d.is_finite() { d.clamp(0.5, 4.0) } else { 1.0 };
    state().lock().unwrap().density = d;
}

pub fn density() -> f32 {
    state().lock().unwrap().density
}

/// 物理像素 -> 逻辑像素（帧缓冲尺寸 / 触摸坐标）。
pub fn to_logical(v: f32) -> f32 {
    let d = density();
    if d > 0.0 { v / d } else { v }
}

/// 渲染缩放：逻辑坐标 -> 物理像素的倍数。
///
/// 环境变量 `VAPOR_RENDER_SCALE` 可覆盖：未设置 / 0 => 跟随 density；
/// >0 => 使用固定值（限制在 0.5..4）。Python 布局始终是逻辑像素，
/// 本缩放只在原生绘制与上屏（脏区换算）时应用。
pub fn render_scale() -> f32 {
    if let Ok(raw) = std::env::var("VAPOR_RENDER_SCALE") {
        if let Ok(v) = raw.trim().parse::<f32>() {
            if v > 0.0 {
                return v.clamp(0.5, 4.0);
            }
        }
    }
    density().clamp(0.5, 4.0)
}

/// 按当前 density 把物理尺寸换算为帧缓冲逻辑尺寸并 resize。
pub fn resize_fb_physical(w: i32, h: i32) -> i32 {
    let d = density();
    let lw = ((w as f32 / d).round() as i32).max(1);
    let lh = ((h as f32 / d).round() as i32).max(1);
    resize_fb(lw, lh)
}

/// 按物理像素精确 resize 帧缓冲（不做 density 换算）。
pub fn resize_fb_physical_exact(w: i32, h: i32) -> i32 {
    resize_fb(w, h)
}

/// 当前帧缓冲尺寸（物理像素）。
pub fn framebuffer_size() -> (i32, i32) {
    let s = state().lock().unwrap();
    (s.width, s.height)
}

pub fn resize_fb(w: i32, h: i32) -> i32 {    if w <= 0 || h <= 0 || (w as i64) * (h as i64) > 16_777_216 {
        return vapor_abi::VAPOR_ERR_ARG;
    }
    let mut s = state().lock().unwrap();
    if s.fb_locked {
        // 帧缓冲已借出裸指针，此时 resize 会让调用方持有的指针悬垂。
        return vapor_abi::VAPOR_ERR_STATE;
    }
    s.framebuffer.resize((w * h * 4) as usize, 0);
    s.width = w;
    s.height = h;
    VAPOR_OK
}

pub fn unlock_framebuffer() -> i32 {
    let mut s = match state().lock() {
        Ok(g) => g,
        Err(_) => return VAPOR_ERR_STATE,
    };
    if !s.initialized {
        return VAPOR_ERR_STATE;
    }
    s.fb_locked = false;
    s.generation = s.generation.wrapping_add(1);
    VAPOR_OK
}

// ---------------------------------------------------------------------------
// 输入事件队列（与 State 主锁解耦）
// ---------------------------------------------------------------------------
// 之前事件队列放在 State 里，push_event / poll_event 都要抢同一把大锁；
// 而 present 上传纹理 + eglSwapBuffers 全程持锁，导致 UI 线程的 nativeTouch
// 被一帧的上屏阻塞（点击延迟 ~1s 的直接来源）。这里用独立小锁，输入投递
// 与渲染/布局互不阻塞。
static EVENTS: OnceLock<Mutex<VecDeque<VaporEvent>>> = OnceLock::new();

fn events() -> &'static Mutex<VecDeque<VaporEvent>> {
    EVENTS.get_or_init(|| Mutex::new(VecDeque::with_capacity(128)))
}

/// 投递一条输入事件（UI 线程调用，极短临界区）。
pub fn push_event(e: VaporEvent) {
    if let Ok(mut q) = events().lock() {
        if q.len() < 256 {
            q.push_back(e);
        }
    }
}

/// 取一条输入事件（逻辑线程调用）。
pub fn pop_event() -> Option<VaporEvent> {
    events().lock().ok().and_then(|mut q| q.pop_front())
}

/// 当前排队事件数量。
pub fn event_len() -> i32 {
    events().lock().map(|q| q.len() as i32).unwrap_or(0)
}

pub fn lock_framebuffer(out: *mut VaporFramebuffer) -> i32 {
    if out.is_null() {
        return vapor_abi::VAPOR_ERR_ARG;
    }
    let mut s = match state().lock() {
        Ok(g) => g,
        Err(_) => return VAPOR_ERR_STATE,
    };
    if !s.initialized {
        return VAPOR_ERR_STATE;
    }
    // 幂等：允许调用方重复加锁（例如重复取 framebuffer()），返回同一块内存。
    s.fb_locked = true;
    let stride = s.width * 4;
    unsafe {
        // 锁存续期间禁止 resize，因此这里交出的指针在 unlock 前保持有效。
        (*out).pixels = s.framebuffer.as_mut_ptr();
        (*out).width = s.width;
        (*out).height = s.height;
        (*out).stride = stride;
        (*out).format = vapor_abi::FMT_RGBA8888;
        (*out).fd = -1; // 同进程共享；跨进程扩展可替换为 ashmem
        (*out).generation = s.generation;
    }
    VAPOR_OK
}

// ---------------------------------------------------------------------------
// 看门狗 / 崩溃上报
//
// 目的：Rust/Python 崩掉之后，Java 层仍能用「不阻塞的守护线程」读到崩溃事实，
// 弹出一个纯 Java 的全屏日志页（含 logcat + 崩溃栈），用户可直接复制。
//
// 设计要点：
//   - 心跳计数器由渲染线程每完成一帧自增；Java 侧低频轮询，超时即判崩溃。
//   - 崩溃信息（Python 加载失败 / 主动上报）写入一个固定缓冲，Java 读走。
//   - 全部是原子/锁操作，不做 JNI 回调——避免 native 线程 attach JNIEnv 的复杂度，
//     也保证 Rust 崩了之后 Java 侧 still alive、still readable。
// ---------------------------------------------------------------------------
pub mod watchdog {
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::sync::Mutex;
    use std::time::{SystemTime, UNIX_EPOCH};

    pub fn now_ms() -> u64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as u64)
            .unwrap_or(0)
    }

    // 最近一次成功上屏的时间戳（ms）。渲染线程每帧更新。
    static LAST_FRAME_MS: AtomicU64 = AtomicU64::new(0);
    // 引擎是否已完成初始化（未初始化不算「崩溃」，守护线程应跳过）。
    static ENGINE_READY: AtomicU64 = AtomicU64::new(0);
    // 崩溃信息：Some(级别, 文本)。Java 侧读到后弹日志。
    static CRASH: Mutex<Option<(i32, String)>> = Mutex::new(None);

    pub fn beat() {
        LAST_FRAME_MS.store(now_ms(), Ordering::Release);
    }

    pub fn mark_ready(v: bool) {
        ENGINE_READY.store(if v { 1 } else { 0 }, Ordering::Release);
    }

    pub fn is_ready() -> bool {
        ENGINE_READY.load(Ordering::Acquire) != 0
    }

    pub fn last_frame_ms() -> u64 {
        LAST_FRAME_MS.load(Ordering::Acquire)
    }

    pub fn report(level: i32, msg: &str) {
        let mut g = match CRASH.lock() {
            Ok(g) => g,
            Err(_) => return,
        };
        if g.is_none() {
            *g = Some((level, msg.to_string()));
        }
    }

    pub fn take_crash() -> Option<(i32, String)> {
        CRASH.lock().ok().and_then(|mut g| g.take())
    }

    pub fn clear() {
        *CRASH.lock().unwrap_or_else(|e| e.into_inner()) = None;
        LAST_FRAME_MS.store(now_ms(), Ordering::Release);
        ENGINE_READY.store(0, Ordering::Release);
    }
}
