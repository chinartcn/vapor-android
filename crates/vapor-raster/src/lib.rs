//! 高速 2D 光栅化：直接写 RGBA8888 帧缓冲。
//!
//! 颜色打包格式：0xAARRGGBB（与 CSS / Android `Color.argb()` 一致），
//! 写入帧缓冲时再展开为 RGBA8888 字节序（R 在前）。
//!
//! 所有图元都是直接内存写入，无临时分配、无 Python 对象创建（除返回值）。

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use vapor_abi::VaporShapeCmd;

/// 0xAARRGGBB → 归一化 (r,g,b,a)，供 GPU 形状命令使用。
#[inline]
fn rgba(color: u32) -> (f32, f32, f32, f32) {
    (
        ((color >> 16) & 0xFF) as f32 / 255.0,
        ((color >> 8) & 0xFF) as f32 / 255.0,
        (color & 0xFF) as f32 / 255.0,
        ((color >> 24) & 0xFF) as f32 / 255.0,
    )
}

/// 追加一条 GPU 形状命令（几何原语的生产渲染路径）。
///
/// 铁律：几何原语禁止再逐像素写帧缓冲；`*_impl` 仅保留给单元测试与非 Android 降级。
#[allow(clippy::too_many_arguments)]
#[inline]
fn push_shape(op: u32, x: f32, y: f32, w: f32, h: f32, color: u32,
              p0: f32, p1: f32, p2: f32, p3: f32) {
    let (r, g, b, a) = rgba(color);
    vapor_state::push_shape(VaporShapeCmd {
        op, x, y, w, h, r, g, b, a, p0, p1, p2, p3,
    });
}

#[inline]
fn idx(x: i32, y: i32, w: i32) -> usize {
    ((y as usize) * (w as usize) + (x as usize)) * 4
}

#[inline]
fn put(data: &mut [u8], w: i32, x: i32, y: i32, color: u32) {
    let i = idx(x, y, w);
    let r = ((color >> 16) & 0xFF) as u8;
    let g = ((color >> 8) & 0xFF) as u8;
    let b = (color & 0xFF) as u8;
    let a = ((color >> 24) & 0xFF) as u8;
    if a == 255 {
        data[i] = r;
        data[i + 1] = g;
        data[i + 2] = b;
        data[i + 3] = 255;
    } else if a != 0 {
        let ia = 255 - a as u16;
        let a16 = a as u16;
        data[i] = ((r as u16 * a16 + data[i] as u16 * ia) / 255) as u8;
        data[i + 1] = ((g as u16 * a16 + data[i + 1] as u16 * ia) / 255) as u8;
        data[i + 2] = ((b as u16 * a16 + data[i + 2] as u16 * ia) / 255) as u8;
        data[i + 3] = 255;
    }
}

#[inline]
fn blend_px(data: &mut [u8], w: i32, x: i32, y: i32, r: u8, g: u8, b: u8, a: u8) {
    let color = ((a as u32) << 24) | ((r as u32) << 16) | ((g as u32) << 8) | (b as u32);
    put(data, w, x, y, color);
}

/// 把一段 RGBA8888 像素缓冲（src 为 [R,G,B,A,...]）最近邻缩放后 blit 到 framebuffer。
///
/// `dw_out`/`dh_out` 是目标物理像素尺寸（>0）；`cw`/`ch` 是 framebuffer 物理宽高。
/// `dx`/`dy` 已是物理像素坐标（Python 侧换算），本函数不再做逻辑缩放。
/// 只写目标矩形内像素，天然支持脏区；混合语义与 `put()` 的 src-over 完全一致。
pub fn blit_rgba_impl(
    dst: &mut [u8], cw: i32, ch: i32,
    src: &[u8], sw: i32, sh: i32,
    dx: i32, dy: i32, dw_out: i32, dh_out: i32, alpha: u8,
) {
    if sw <= 0 || sh <= 0 || dw_out <= 0 || dh_out <= 0 || cw <= 0 || ch <= 0 {
        return;
    }
    for oy in 0..dh_out {
        let py = dy + oy;
        if py < 0 || py >= ch {
            continue;
        }
        let sy = (oy * sh / dh_out).clamp(0, sh - 1);
        for ox in 0..dw_out {
            let px = dx + ox;
            if px < 0 || px >= cw {
                continue;
            }
            let sx = (ox * sw / dw_out).clamp(0, sw - 1);
            let si = ((sy * sw + sx) as usize) * 4;
            if si + 3 >= src.len() {
                continue;
            }
            let a = (src[si + 3] as u32 * alpha as u32) / 255;
            if a == 0 {
                continue;
            }
            let color = (a << 24)
                | ((src[si] as u32) << 16)
                | ((src[si + 1] as u32) << 8)
                | (src[si + 2] as u32);
            put(dst, cw, px, py, color);
        }
    }
}

pub fn fill_rect_impl(data: &mut [u8], w: i32, h: i32, x: i32, y: i32, rw: i32, rh: i32, color: u32) {
    if rw <= 0 || rh <= 0 || w <= 0 || h <= 0 {
        return;
    }
    let x0 = x.max(0);
    let y0 = y.max(0);
    let x1 = (x + rw).min(w);
    let y1 = (y + rh).min(h);
    if x0 >= x1 || y0 >= y1 {
        return;
    }
    let a = ((color >> 24) & 0xFF) as u8;
    let r = ((color >> 16) & 0xFF) as u8;
    let g = ((color >> 8) & 0xFF) as u8;
    let b = (color & 0xFF) as u8;
    // 完整 4 字节写入的快速路径
    if a == 255 {
        let px = [r, g, b, 255u8];
        for yy in y0..y1 {
            let start = idx(x0, yy, w);
            let end = idx(x1, yy, w);
            for chunk in data[start..end].chunks_exact_mut(4) {
                chunk.copy_from_slice(&px);
            }
        }
    } else if a != 0 {
        for yy in y0..y1 {
            for xx in x0..x1 {
                put(data, w, xx, yy, color);
            }
        }
    }
}

pub fn line_impl(data: &mut [u8], w: i32, h: i32, x0: i32, y0: i32, x1: i32, y1: i32, color: u32, width: i32) {
    let thickness = width.max(1);
    let mut x = x0;
    let mut y = y0;
    let dx = (x1 - x0).abs();
    let dy = -(y1 - y0).abs();
    let sx = if x0 < x1 { 1 } else { -1 };
    let sy = if y0 < y1 { 1 } else { -1 };
    let mut err = dx + dy;
    let half = thickness / 2;
    loop {
        fill_rect_impl(data, w, h, x - half, y - half, thickness, thickness, color);
        if x == x1 && y == y1 {
            break;
        }
        let e2 = 2 * err;
        if e2 >= dy {
            err += dy;
            x += sx;
        }
        if e2 <= dx {
            err += dx;
            y += sy;
        }
    }
}

pub fn disc_impl(data: &mut [u8], w: i32, h: i32, cx: i32, cy: i32, r: i32, color: u32) {
    if r <= 0 {
        return;
    }
    let rr = r as f64 * r as f64;
    for dy in -r..=r {
        let yy = cy + dy;
        if yy < 0 || yy >= h {
            continue;
        }
        let inside = rr - (dy as f64) * (dy as f64);
        if inside < 0.0 {
            continue;
        }
        let dx = inside.sqrt() as i32;
        fill_rect_impl(data, w, h, cx - dx, yy, dx * 2 + 1, 1, color);
    }
}

pub fn ring_impl(data: &mut [u8], w: i32, h: i32, cx: i32, cy: i32, r: i32, width: i32, color: u32) {
    // 环宽不小于半径时退化为实心圆，避免中心列（cx）永久漏画出现裂缝。
    if width.max(1) >= r.max(1) {
        return disc_impl(data, w, h, cx, cy, r, color);
    }
    let inner = (r - width.max(1)).max(0);
    let ri = inner as f64 * inner as f64;
    let ro = r as f64 * r as f64;
    for dy in -r..=r {
        let yy = cy + dy;
        if yy < 0 || yy >= h {
            continue;
        }
        let d2 = (dy as f64) * (dy as f64);
        let outer = ro - d2;
        if outer < 0.0 {
            continue;
        }
        let ox = outer.sqrt() as i32;
        let ix = if ri - d2 > 0.0 { (ri - d2).sqrt() as i32 } else { 0 };
        // 左半环
        fill_rect_impl(data, w, h, cx - ox, yy, ox - ix, 1, color);
        // 右半环
        fill_rect_impl(data, w, h, cx + ix + 1, yy, ox - ix, 1, color);
    }
}

pub fn polygon_impl(data: &mut [u8], w: i32, h: i32, pts: &[(i32, i32)], color: u32, nonzero: bool) {
    if w <= 0 || h <= 0 || pts.len() < 3 {
        return;
    }
    let mut min_y = i32::MAX;
    let mut max_y = i32::MIN;
    for p in pts {
        min_y = min_y.min(p.1);
        max_y = max_y.max(p.1);
    }
    let y_start = min_y.max(0);
    let y_end = max_y.min(h - 1);
    let n = pts.len();
    let mut xs: Vec<(f64, i32)> = Vec::with_capacity(16);
    for yy in y_start..=y_end {
        let scan = yy as f64 + 0.5;
        xs.clear();
        for i in 0..n {
            let (x1, y1) = pts[i];
            let (x2, y2) = pts[(i + 1) % n];
            let (y1f, y2f) = (y1 as f64, y2 as f64);
            if (y1f <= scan && y2f > scan) || (y2f <= scan && y1f > scan) {
                let t = (scan - y1f) / (y2f - y1f);
                let dir = if y2f > y1f { 1 } else { -1 };
                xs.push((x1 as f64 + t * (x2 - x1) as f64, dir));
            }
        }
        if xs.len() < 2 {
            continue;
        }
        xs.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
        // nonzero：累计环绕数；even-odd：只看奇偶。默认 nonzero，与 SVG / 字体轮廓一致。
        let mut winding = 0i32;
        let mut span_start: Option<i32> = None;
        for (xf, dir) in xs.iter() {
            let inside_before = if nonzero { winding != 0 } else { winding % 2 != 0 };
            winding += if nonzero { *dir } else { 1 };
            let inside_after = if nonzero { winding != 0 } else { winding % 2 != 0 };
            let x = xf.round() as i32;
            if !inside_before && inside_after {
                span_start = Some(x);
            } else if inside_before && !inside_after {
                if let Some(a) = span_start.take() {
                    fill_rect_impl(data, w, h, a, yy, x - a, 1, color);
                }
            }
        }
    }
}

pub fn round_rect_impl(data: &mut [u8], w: i32, h: i32, x: i32, y: i32, rw: i32, rh: i32, radius: i32, color: u32) {
    if rw <= 0 || rh <= 0 {
        return;
    }
    let r = radius.min(rw / 2).min(rh / 2).max(0);
    if r == 0 {
        fill_rect_impl(data, w, h, x, y, rw, rh, color);
        return;
    }
    for row in 0..rh {
        let yy = y + row;
        let inset = if row < r {
            let dy = r - row;
            r - ((r * r - dy * dy).max(0) as f64).sqrt() as i32
        } else if row >= rh - r {
            let dy = row - (rh - r - 1);
            r - ((r * r - dy * dy).max(0) as f64).sqrt() as i32
        } else {
            0
        };
        fill_rect_impl(data, w, h, x + inset, yy, rw - inset * 2, 1, color);
    }
}

/// 水平盒式模糊（单通道平面）：采样越界钳到行首/行尾，避免黑边。
fn box_blur_h(src: &[u8], dst: &mut [u8], cw: usize, ch: usize, r: usize, prefix: &mut [u64]) {
    let win = (2 * r + 1) as u64;
    for y in 0..ch {
        let row = &src[y * cw..y * cw + cw];
        prefix[0] = 0;
        for i in 0..cw {
            prefix[i + 1] = prefix[i] + row[i] as u64;
        }
        let first = row[0] as u64;
        let last = row[cw - 1] as u64;
        for x in 0..cw {
            let lo = x.saturating_sub(r);
            let hi = (x + r).min(cw - 1);
            let mut sum = prefix[hi + 1] - prefix[lo];
            // 越界样本重复边缘像素（clamp），而非丢弃，保证窗口权重恒为 2r+1。
            sum += (r.saturating_sub(x) as u64) * first;
            sum += ((x + r + 1).saturating_sub(cw) as u64) * last;
            dst[y * cw + x] = ((sum + win / 2) / win) as u8;
        }
    }
}

/// 垂直盒式模糊（单通道平面）：语义同 `box_blur_h`。
fn box_blur_v(src: &[u8], dst: &mut [u8], cw: usize, ch: usize, r: usize, prefix: &mut [u64]) {
    let win = (2 * r + 1) as u64;
    for x in 0..cw {
        prefix[0] = 0;
        for yy in 0..ch {
            prefix[yy + 1] = prefix[yy] + src[yy * cw + x] as u64;
        }
        let first = src[x] as u64;
        let last = src[(ch - 1) * cw + x] as u64;
        for yy in 0..ch {
            let lo = yy.saturating_sub(r);
            let hi = (yy + r).min(ch - 1);
            let mut sum = prefix[hi + 1] - prefix[lo];
            sum += (r.saturating_sub(yy) as u64) * first;
            sum += ((yy + r + 1).saturating_sub(ch) as u64) * last;
            dst[yy * cw + x] = ((sum + win / 2) / win) as u8;
        }
    }
}

/// 矩形区域模糊：3 次可分离盒式模糊近似高斯。
///
/// 只改写矩形内部像素；采样越界时钳到矩形边缘，因此不会把外部像素吸进来，
/// 也不会在边缘压暗。alpha 通道与颜色通道一起模糊（不做混合）。
/// TODO: 性能敏感场景可换成 GPU FBO 双 pass 高斯，本实现保持 CPU 兜底。
pub fn blur_rect_impl(
    data: &mut [u8],
    w: i32,
    h: i32,
    x: i32,
    y: i32,
    rw: i32,
    rh: i32,
    radius: i32,
) {
    if radius <= 0 || rw <= 0 || rh <= 0 || w <= 0 || h <= 0 {
        return;
    }
    let x0 = x.max(0);
    let y0 = y.max(0);
    let x1 = (x + rw).min(w);
    let y1 = (y + rh).min(h);
    if x0 >= x1 || y0 >= y1 {
        return;
    }
    let cw = (x1 - x0) as usize;
    let ch = (y1 - y0) as usize;
    let n = cw * ch;
    let r = (radius as usize).min(cw.max(ch) - 1).max(1);
    let mut plane = vec![0u8; n];
    let mut tmp = vec![0u8; n];
    let mut prefix = vec![0u64; cw.max(ch) + 1];
    for c in 0..4usize {
        for yy in 0..ch {
            for xx in 0..cw {
                plane[yy * cw + xx] = data[idx(x0 + xx as i32, y0 + yy as i32, w) + c];
            }
        }
        for _ in 0..3 {
            box_blur_h(&plane, &mut tmp, cw, ch, r, &mut prefix);
            box_blur_v(&tmp, &mut plane, cw, ch, r, &mut prefix);
        }
        for yy in 0..ch {
            for xx in 0..cw {
                data[idx(x0 + xx as i32, y0 + yy as i32, w) + c] = plane[yy * cw + xx];
            }
        }
    }
}

/// 超椭圆（squircle）填充：|dx/r|^n + |dy/r|^n = 1，r = min(rw, rh)/2。
/// n <= 2 时退化为圆角矩形，保证与 `round_rect_impl` 像素一致。
pub fn squircle_impl(
    data: &mut [u8],
    w: i32,
    h: i32,
    x: i32,
    y: i32,
    rw: i32,
    rh: i32,
    n: f64,
    color: u32,
) {
    if rw <= 0 || rh <= 0 {
        return;
    }
    let r = rw.min(rh) as f64 / 2.0;
    if !n.is_finite() || n <= 2.0 {
        round_rect_impl(data, w, h, x, y, rw, rh, r as i32, color);
        return;
    }
    if r <= 0.0 {
        return;
    }
    let cx = x as f64 + rw as f64 / 2.0;
    let cy = y as f64 + rh as f64 / 2.0;
    for row in 0..rh {
        let dy = (y + row) as f64 + 0.5 - cy;
        let t = (dy.abs() / r).powf(n);
        if t >= 1.0 {
            continue;
        }
        let half = r * (1.0 - t).powf(1.0 / n);
        let left = (cx - half).round() as i32;
        let right = (cx + half).round() as i32;
        if right > left {
            fill_rect_impl(data, w, h, left, y + row, right - left, 1, color);
        }
    }
}

pub fn gradient_impl(
    data: &mut [u8],
    w: i32,
    h: i32,
    x: i32,
    y: i32,
    rw: i32,
    rh: i32,
    c1: u32,
    c2: u32,
    vertical: bool,
) {
    if rw <= 0 || rh <= 0 {
        return;
    }
    let steps = if vertical { rh } else { rw };
    if steps <= 0 {
        return;
    }
    let r1 = ((c1 >> 16) & 0xFF) as i32;
    let g1 = ((c1 >> 8) & 0xFF) as i32;
    let b1 = (c1 & 0xFF) as i32;
    let a1 = ((c1 >> 24) & 0xFF) as i32;
    let r2 = ((c2 >> 16) & 0xFF) as i32;
    let g2 = ((c2 >> 8) & 0xFF) as i32;
    let b2 = (c2 & 0xFF) as i32;
    let a2 = ((c2 >> 24) & 0xFF) as i32;
    for i in 0..steps {
        let t = if steps <= 1 { 0.0 } else { i as f64 / (steps - 1) as f64 };
        let r = (r1 as f64 + (r2 - r1) as f64 * t) as u8;
        let g = (g1 as f64 + (g2 - g1) as f64 * t) as u8;
        let b = (b1 as f64 + (b2 - b1) as f64 * t) as u8;
        let a = (a1 as f64 + (a2 - a1) as f64 * t) as u8;
        let color = ((a as u32) << 24) | ((r as u32) << 16) | ((g as u32) << 8) | (b as u32);
        if vertical {
            fill_rect_impl(data, w, h, x, y + i, rw, 1, color);
        } else {
            fill_rect_impl(data, w, h, x + i, y, 1, rh, color);
        }
    }
}

pub fn stroke_polyline_impl(
    data: &mut [u8],
    w: i32,
    h: i32,
    pts: &[(i32, i32)],
    color: u32,
    width: i32,
    closed: bool,
) {
    if pts.len() < 2 {
        return;
    }
    for i in 0..pts.len() - 1 {
        line_impl(data, w, h, pts[i].0, pts[i].1, pts[i + 1].0, pts[i + 1].1, color, width);
    }
    if closed {
        let last = pts[pts.len() - 1];
        let first = pts[0];
        line_impl(data, w, h, last.0, last.1, first.0, first.1, color, width);
    }
}

/// 直接用 (地址, 长度) 写内存：Python 侧用 ctypes 取到帧缓冲地址后传进来。
/// 这样不依赖 pyo3 的 buffer 模块（0.30 在 abi3 下不再提供缓冲协议绑定）。
fn with_pixels<R>(addr: u64, len: usize, f: impl FnOnce(&mut [u8]) -> R) -> PyResult<R> {
    if addr == 0 || len == 0 {
        return Err(PyRuntimeError::new_err("帧缓冲地址/长度无效"));
    }
    if len > isize::MAX as usize {
        return Err(PyRuntimeError::new_err("帧缓冲长度非法"));
    }
    // SAFETY: addr/len 由调用方保证指向一块可写内存（画布构造时已校验容量）。
    let data = unsafe { std::slice::from_raw_parts_mut(addr as *mut u8, len) };
    Ok(f(data))
}

// ---------------------------------------------------------------------------
// Canvas：Python 侧每帧创建一次，复用同一帧缓冲
// ---------------------------------------------------------------------------

#[pyclass(module = "Vapor._core", name = "Canvas")]
pub struct Canvas {
    addr: u64,
    len: usize,
    /// 逻辑尺寸：Python 布局 / 脏区坐标系。
    width: i32,
    height: i32,
    /// 逻辑 -> 物理的缩放倍数（默认 1.0）。
    scale: f32,
    /// 物理尺寸：实际帧缓冲宽高，绘制时用于裁剪与步长。
    pw: i32,
    ph: i32,
}

impl Canvas {
    #[inline]
    fn scale_pt(&self, v: i32) -> i32 {
        (v as f32 * self.scale).round() as i32
    }

    /// 逻辑矩形 -> 物理矩形；按端点缩放，保证相邻矩形无缝隙/重叠。
    #[inline]
    fn scale_rect(&self, x: i32, y: i32, w: i32, h: i32) -> (i32, i32, i32, i32) {
        if self.scale == 1.0 {
            return (x, y, w, h);
        }
        let x0 = self.scale_pt(x);
        let y0 = self.scale_pt(y);
        let x1 = self.scale_pt(x + w);
        let y1 = self.scale_pt(y + h);
        let (mut sw, mut sh) = (x1 - x0, y1 - y0);
        // 极低缩放下 1 逻辑像素可能被 round 成 0：保底 1px，避免线条消失。
        if w > 0 && sw <= 0 {
            sw = 1;
        }
        if h > 0 && sh <= 0 {
            sh = 1;
        }
        (x0, y0, sw, sh)
    }

    #[inline]
    fn scale_pts(&self, points: &[(i32, i32)]) -> Vec<(i32, i32)> {
        if self.scale == 1.0 {
            return points.to_vec();
        }
        points
            .iter()
            .map(|&(x, y)| (self.scale_pt(x), self.scale_pt(y)))
            .collect()
    }
}

#[pymethods]
impl Canvas {
    #[new]
    #[pyo3(signature = (addr, len, width, height, scale=1.0, physical_width=0, physical_height=0))]
    fn new(
        addr: u64,
        len: usize,
        width: i32,
        height: i32,
        scale: f32,
        physical_width: i32,
        physical_height: i32,
    ) -> PyResult<Self> {
        if width <= 0 || height <= 0 {
            return Err(PyValueError::new_err("Canvas 宽高必须为正"));
        }
        if addr == 0 {
            return Err(PyValueError::new_err("Canvas 帧缓冲地址无效"));
        }
        let scale = if scale.is_finite() && scale > 0.0 { scale } else { 1.0 };
        // 物理尺寸：优先用调用方给出的精确值（避免 round(逻辑*缩放) 与真实帧缓冲差 1px）；
        // 否则由逻辑尺寸 * 缩放推导。
        let pw = if physical_width > 0 {
            physical_width
        } else {
            ((width as f32 * scale).round() as i32).max(1)
        };
        let ph = if physical_height > 0 {
            physical_height
        } else {
            ((height as f32 * scale).round() as i32).max(1)
        };
        let need = (pw as usize)
            .checked_mul(ph as usize)
            .and_then(|n| n.checked_mul(4))
            .ok_or_else(|| PyValueError::new_err("Canvas 尺寸溢出"))?;
        if len < need {
            return Err(PyValueError::new_err(format!(
                "帧缓冲太小：需要 {need} 字节，实际 {len} 字节"
            )));
        }
        // 只暴露画布实际需要的字节数，避免图元以外区域被误写。
        Ok(Canvas { addr, len: need, width, height, scale, pw, ph })
    }

    #[getter]
    fn width(&self) -> i32 {
        self.width
    }

    #[getter]
    fn height(&self) -> i32 {
        self.height
    }

    #[getter]
    fn scale(&self) -> f32 {
        self.scale
    }

    /// 物理尺寸 (宽, 高)。
    fn physical_size(&self) -> (i32, i32) {
        (self.pw, self.ph)
    }

    /// 逻辑尺寸 (宽, 高)。
    fn size(&self) -> (i32, i32) {
        (self.width, self.height)
    }

    fn clear(&self, color: u32) -> PyResult<()> {
        let (w, h) = (self.pw, self.ph);
        with_pixels(self.addr, self.len, |data| {
            fill_rect_impl(data, w, h, 0, 0, w, h, color)
        })
    }

    #[pyo3(signature = (x, y, w, h, color))]
    fn fill_rect(&self, x: i32, y: i32, w: i32, h: i32, color: u32) -> PyResult<()> {
        let (x, y, w, h) = self.scale_rect(x, y, w, h);
        push_shape(1, x as f32, y as f32, w as f32, h as f32, color, 0.0, 0.0, 0.0, 0.0);
        Ok(())
    }

    fn rect(&self, x: i32, y: i32, w: i32, h: i32, color: u32) -> PyResult<()> {
        self.fill_rect(x, y, w, h, color)
    }

    fn pixel(&self, x: i32, y: i32, color: u32) -> PyResult<()> {
        let (w, h) = (self.pw, self.ph);
        let x = self.scale_pt(x);
        let y = self.scale_pt(y);
        if x < 0 || y < 0 || x >= w || y >= h {
            return Ok(());
        }
        with_pixels(self.addr, self.len, |data| put(data, w, x, y, color))
    }

    fn get_pixel(&self, x: i32, y: i32) -> PyResult<u32> {
        let (w, h) = (self.pw, self.ph);
        let x = self.scale_pt(x);
        let y = self.scale_pt(y);
        if x < 0 || y < 0 || x >= w || y >= h {
            return Ok(0);
        }
        with_pixels(self.addr, self.len, |data| {
            let i = idx(x, y, w);
            let a = data[i + 3] as u32;
            (a << 24) | ((data[i] as u32) << 16) | ((data[i + 1] as u32) << 8) | (data[i + 2] as u32)
        })
    }

    #[pyo3(signature = (x0, y0, x1, y1, color, width=1))]
    fn line(&self, x0: i32, y0: i32, x1: i32, y1: i32, color: u32, width: i32) -> PyResult<()> {
        let x0 = self.scale_pt(x0);
        let y0 = self.scale_pt(y0);
        let x1 = self.scale_pt(x1);
        let y1 = self.scale_pt(y1);
        let width = if self.scale == 1.0 {
            width
        } else {
            ((width.max(1) as f32 * self.scale).round() as i32).max(1)
        };
        // op=6：uRect 承载线段两端点，p0 为线宽。
        push_shape(6, x0 as f32, y0 as f32, x1 as f32, y1 as f32, color,
                   width.max(1) as f32, 0.0, 0.0, 0.0);
        Ok(())
    }

    fn hline(&self, x: i32, y: i32, w: i32, color: u32) -> PyResult<()> {
        self.fill_rect(x, y, w, 1, color)
    }

    fn vline(&self, x: i32, y: i32, h: i32, color: u32) -> PyResult<()> {
        self.fill_rect(x, y, 1, h, color)
    }

    fn disc(&self, cx: i32, cy: i32, r: i32, color: u32) -> PyResult<()> {
        let cx = self.scale_pt(cx);
        let cy = self.scale_pt(cy);
        let r = self.scale_pt(r).max(0);
        push_shape(4, (cx - r) as f32, (cy - r) as f32,
                   (2 * r) as f32, (2 * r) as f32, color, r as f32, 0.0, 0.0, 0.0);
        Ok(())
    }

    #[pyo3(signature = (cx, cy, r, color, width=1))]
    fn ring(&self, cx: i32, cy: i32, r: i32, color: u32, width: i32) -> PyResult<()> {
        let cx = self.scale_pt(cx);
        let cy = self.scale_pt(cy);
        let r = self.scale_pt(r).max(0);
        let width = if self.scale == 1.0 {
            width
        } else {
            ((width.max(1) as f32 * self.scale).round() as i32).max(1)
        };
        push_shape(5, (cx - r) as f32, (cy - r) as f32,
                   (2 * r) as f32, (2 * r) as f32, color,
                   r as f32, width.max(1) as f32, 0.0, 0.0);
        Ok(())
    }

    #[pyo3(signature = (cx, cy, r, color, width=1))]
    fn circle(&self, cx: i32, cy: i32, r: i32, color: u32, width: i32) -> PyResult<()> {
        self.ring(cx, cy, r, color, width)
    }

    #[pyo3(signature = (points, color, fill_rule="nonzero"))]
    fn polygon(&self, points: Vec<(i32, i32)>, color: u32, fill_rule: &str) -> PyResult<()> {
        let (w, h) = (self.pw, self.ph);
        let pts = self.scale_pts(&points);
        let nonzero = !matches!(fill_rule, "evenodd" | "even-odd");
        with_pixels(self.addr, self.len, |data| {
            polygon_impl(data, w, h, &pts, color, nonzero)
        })
    }

    #[pyo3(signature = (points, color, width=1, closed=false))]
    fn polyline(&self, points: Vec<(i32, i32)>, color: u32, width: i32, closed: bool) -> PyResult<()> {
        let (w, h) = (self.pw, self.ph);
        let pts = self.scale_pts(&points);
        let width = if self.scale == 1.0 {
            width
        } else {
            ((width.max(1) as f32 * self.scale).round() as i32).max(1)
        };
        with_pixels(self.addr, self.len, |data| {
            stroke_polyline_impl(data, w, h, &pts, color, width, closed)
        })
    }

    #[pyo3(signature = (x, y, w, h, radius, color))]
    fn round_rect(&self, x: i32, y: i32, w: i32, h: i32, radius: i32, color: u32) -> PyResult<()> {
        let (x, y, w, h) = self.scale_rect(x, y, w, h);
        let radius = self.scale_pt(radius);
        push_shape(2, x as f32, y as f32, w as f32, h as f32, color,
                   radius as f32, 0.0, 0.0, 0.0);
        Ok(())
    }

    #[pyo3(signature = (x, y, w, h, radius))]
    fn blur_rect(&self, x: i32, y: i32, w: i32, h: i32, radius: i32) -> PyResult<()> {
        if radius <= 0 {
            return Ok(());
        }
        let (cw, ch) = (self.pw, self.ph);
        let (x, y, w, h) = self.scale_rect(x, y, w, h);
        let radius = if self.scale == 1.0 {
            radius
        } else {
            ((radius as f32 * self.scale).round() as i32).max(1)
        };
        with_pixels(self.addr, self.len, |data| {
            blur_rect_impl(data, cw, ch, x, y, w, h, radius)
        })
    }

    #[pyo3(signature = (x, y, w, h, radius, color, n=4.5))]
    fn squircle(&self, x: i32, y: i32, w: i32, h: i32, radius: i32, color: u32, n: f64) -> PyResult<()> {
        let (x, y, w, h) = self.scale_rect(x, y, w, h);
        let radius = self.scale_pt(radius);
        // op=2 + p1=n：shader 在 n>2 时走超椭圆，否则退化为普通圆角。
        let n = if n > 2.0 { n as f32 } else { 0.0 };
        push_shape(2, x as f32, y as f32, w as f32, h as f32, color,
                   radius as f32, n, 0.0, 0.0);
        Ok(())
    }

    #[pyo3(signature = (x, y, w, h, c1, c2, vertical=false))]
    fn gradient(&self, x: i32, y: i32, w: i32, h: i32, c1: u32, c2: u32, vertical: bool) -> PyResult<()> {
        let (x, y, w, h) = self.scale_rect(x, y, w, h);
        let (r2, g2, b2, a2) = rgba(c2);
        push_shape(if vertical { 8 } else { 3 },
                   x as f32, y as f32, w as f32, h as f32, c1,
                   r2, g2, b2, a2);
        Ok(())
    }

    /// 从 Python 传入的 RGBA8888 缓冲 blit 到画布（物理像素坐标，Python 侧已换算）。
    #[pyo3(signature = (src, sw, sh, dx, dy, dw, dh, alpha=255))]
    fn blit_rgba(
        &self,
        src: &[u8],
        sw: i32,
        sh: i32,
        dx: i32,
        dy: i32,
        dw: i32,
        dh: i32,
        alpha: u8,
    ) -> PyResult<()> {
        let (cw, ch) = (self.pw, self.ph);
        with_pixels(self.addr, self.len, |data| {
            blit_rgba_impl(data, cw, ch, src, sw, sh, dx, dy, dw, dh, alpha)
        })
    }

    #[pyo3(signature = (src_addr, src_len, sw, sh, dx, dy, alpha=255))]
    #[allow(clippy::too_many_arguments)]
    fn blit(
        &self,
        src_addr: u64,
        src_len: usize,
        sw: i32,
        sh: i32,
        dx: i32,
        dy: i32,
        alpha: u8,
    ) -> PyResult<()> {
        let need = (sw as usize)
            .checked_mul(sh as usize)
            .and_then(|n| n.checked_mul(4))
            .ok_or_else(|| PyValueError::new_err("源缓冲尺寸溢出"))?;
        if src_addr == 0 || src_len < need {
            return Err(PyValueError::new_err("源缓冲为空或太小"));
        }
        let (w, h) = (self.pw, self.ph);
        // 目标位置随缩放换算；源图仍按物理像素 1:1 拷贝。
        let dx = self.scale_pt(dx);
        let dy = self.scale_pt(dy);
        let (addr, len) = (self.addr, self.len);
        let src_end = src_addr.saturating_add(need as u64);
        // 源与目标帧缓冲重叠时才复制兜底；否则直接借用源内存（GIL 持有期地址稳定）。
        let overlaps = src_addr < addr.saturating_add(len as u64) && addr < src_end;
        let blit = |data: &mut [u8], src: &[u8]| {
            for y in 0..sh {
                let ty = dy + y;
                if ty < 0 || ty >= h {
                    continue;
                }
                for x in 0..sw {
                    let tx = dx + x;
                    if tx < 0 || tx >= w {
                        continue;
                    }
                    let si = ((y as usize) * (sw as usize) + (x as usize)) * 4;
                    let a = ((src[si + 3] as u32 * alpha as u32) / 255) as u8;
                    if a == 0 {
                        continue;
                    }
                    blend_px(data, w, tx, ty, src[si], src[si + 1], src[si + 2], a);
                }
            }
        };
        if overlaps {
            let copy: Vec<u8> =
                unsafe { std::slice::from_raw_parts(src_addr as *const u8, need) }.to_vec();
            with_pixels(addr, len, |data| blit(data, &copy))
        } else {
            let src: &[u8] = unsafe { std::slice::from_raw_parts(src_addr as *const u8, need) };
            with_pixels(addr, len, |data| blit(data, src))
        }
    }
}

// ---------------------------------------------------------------------------
// 独立函数版本（无 Canvas 对象，直接传缓冲）
// ---------------------------------------------------------------------------

#[pyfunction]
fn rgb(r: u8, g: u8, b: u8, a: u8) -> u32 {
    ((a as u32) << 24) | ((r as u32) << 16) | ((g as u32) << 8) | (b as u32)
}

#[pyfunction]
fn parse_color(value: &str) -> PyResult<u32> {
    // 支持 "#rgb" / "#rrggbb" / "#aarrggbb"
    let s = value.trim().trim_start_matches('#');
    let parse = |s: &str| -> PyResult<u32> {
        u32::from_str_radix(s, 16).map_err(|_| PyValueError::new_err(format!("非法颜色: {value}")))
    };
    match s.len() {
        3 => {
            let v = parse(s)?;
            let r = ((v >> 8) & 0xF) as u32;
            let g = ((v >> 4) & 0xF) as u32;
            let b = (v & 0xF) as u32;
            let (r, g, b) = (r * 17, g * 17, b * 17);
            Ok((255 << 24) | (r << 16) | (g << 8) | b)
        }
        6 => {
            let v = parse(s)?;
            Ok((255 << 24) | v)
        }
        8 => {
            // #AARRGGBB（CSS 风格）与内部表示完全一致
            Ok(parse(s)?)
        }
        _ => Err(PyValueError::new_err(format!("非法颜色: {value}"))),
    }
}

#[pyfunction]
fn blend(c1: u32, c2: u32, t: f64) -> u32 {
    let t = t.clamp(0.0, 1.0);
    let mix = |a: u32, b: u32| -> u32 {
        let av = (a & 0xFF) as f64;
        let bv = (b & 0xFF) as f64;
        (av + (bv - av) * t) as u32
    };
    (mix(c1 >> 24 & 0xFF, c2 >> 24 & 0xFF) << 24)
        | (mix(c1 >> 16 & 0xFF, c2 >> 16 & 0xFF) << 16)
        | (mix(c1 >> 8 & 0xFF, c2 >> 8 & 0xFF) << 8)
        | mix(c1 & 0xFF, c2 & 0xFF)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Canvas>()?;
    m.add_function(wrap_pyfunction!(rgb, m)?)?;
    m.add_function(wrap_pyfunction!(parse_color, m)?)?;
    m.add_function(wrap_pyfunction!(blend, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn polygon_zero_height_does_not_underflow() {
        let mut buf = [0u8; 64];
        // h == 0 时 h-1 会下溢为 i32::MAX，修复前会 panic / 越界。
        polygon_impl(&mut buf, 2, 0, &[(0, 0), (1, 0), (0, 1)], 0xFFFF_FFFF, true);
        polygon_impl(&mut buf, 0, 0, &[(0, 0), (1, 0), (0, 1)], 0xFFFF_FFFF, true);
    }

    #[test]
    fn polygon_nonzero_fills_self_intersection() {
        // 两个同向重叠矩形（nonzero 下应全部填充，even-odd 会挖空重叠区）。
        let mut buf = [0u8; 16 * 16 * 4];
        let pts = [(2, 2), (12, 2), (12, 12), (2, 12), (6, 6), (14, 6), (14, 14), (6, 14)];
        polygon_impl(&mut buf, 16, 16, &pts, 0xFFFF_FFFF, true);
        // (10,10) 位于两个矩形重叠区，nonzero 下应被填充。
        let i = (10 * 16 + 10) * 4;
        assert_eq!(buf[i], 255, "nonzero 重叠区应填充");
    }

    #[test]
    fn blit_writes_only_target_rect() {
        // 8x8 画布初始为黑，把 1x1 红像素放大到 (2,2) 起 3x3 区域。
        let mut buf = [0u8; 8 * 8 * 4];
        let src = [255u8, 0, 0, 255]; // 单个不透明红像素
        blit_rgba_impl(&mut buf, 8, 8, &src, 1, 1, 2, 2, 3, 3, 255);
        for y in 0..8 {
            for x in 0..8 {
                let i = (y * 8 + x) * 4;
                let inside = (2..5).contains(&x) && (2..5).contains(&y);
                if inside {
                    assert_eq!((buf[i], buf[i + 1], buf[i + 2]), (255, 0, 0), "矩形内应为红 ({x},{y})");
                } else {
                    assert_eq!((buf[i], buf[i + 1], buf[i + 2]), (0, 0, 0), "矩形外应保持黑 ({x},{y})");
                }
            }
        }
    }

    #[test]
    fn blit_alpha_blends_with_destination() {
        // 目标已有白色，半透明红叠加后应偏向红但保留一定亮度。
        let mut buf = [255u8; 4];
        let src = [255u8, 0, 0, 255]; // 红，全局 alpha 128
        blit_rgba_impl(&mut buf, 1, 1, &src, 1, 1, 0, 0, 1, 1, 128);
        assert_eq!(buf[0], 255);
        assert!(buf[1] > 100 && buf[1] < 140, "绿色应被部分压暗: {}", buf[1]);
        assert!(buf[2] > 100 && buf[2] < 140, "蓝色应被部分压暗: {}", buf[2]);
    }
}