//! 形状绘制 shader：在 GPU 上计算圆角、渐变、圆、线，替代 CPU 逐像素光栅化。
//!
//! 本文件由 `lib.rs` 的 `mod gles` 通过 `#[path]` 挂载，是 `gles` 的子模块，
//! 因此可直接使用父模块的 GL extern 声明、常量与 `compile()`。
//! 仅在 Android 目标编译。

use super::*;
use std::sync::atomic::{AtomicI32, AtomicU32, Ordering};
use vapor_abi::VaporShapeCmd;

const VS: &str = r#"#version 100
attribute vec2 aPos;
varying vec2 vUV;
void main(){
    vUV = (aPos + 1.0) * 0.5;
    gl_Position = vec4(aPos, 0.0, 1.0);
}"#;

const FS: &str = r#"#version 100
precision mediump float;
varying vec2 vUV;
uniform vec2 uResolution;
uniform vec4 uRect;
uniform vec4 uColor;
uniform vec4 uParams;
uniform vec4 uColor2;
uniform int  uOp;

float sdRoundRect(vec2 p, vec2 halfSize, float r){
    vec2 q = abs(p) - halfSize + r;
    return length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - r;
}

void main(){
    vec2 px = vUV * uResolution;
    // 帧缓冲左上原点：把 vUV 的 y 翻到上原点坐标，与命令坐标一致。
    px.y = uResolution.y - px.y;
    vec2 local = px - uRect.xy;
    vec4 c = vec4(0.0);
    bool hit = false;

    if (uOp == 0) {                       // clear
        c = uColor; hit = true;
    } else if (uOp == 1) {                // fill_rect
        hit = local.x >= 0.0 && local.y >= 0.0 && local.x < uRect.z && local.y < uRect.w;
        c = uColor;
    } else if (uOp == 2) {                // round_rect / squircle
        vec2 half = uRect.zw * 0.5;
        vec2 p = local - half;
        if (uParams.y > 2.0) {            // superellipse
            vec2 ap = abs(p);
            vec2 b = half - vec2(uParams.x);
            float n = uParams.y;
            if (ap.x <= max(b.x, 0.0) || ap.y <= max(b.y, 0.0)) {
                hit = ap.x <= half.x && ap.y <= half.y;
            } else {
                float dx = (ap.x - b.x) / max(uParams.x, 0.001);
                float dy = (ap.y - b.y) / max(uParams.x, 0.001);
                hit = pow(dx, n) + pow(dy, n) <= 1.0;
            }
        } else {
            hit = sdRoundRect(p, half, uParams.x) <= 0.0;
        }
        c = uColor;
    } else if (uOp == 3 || uOp == 8) {    // gradient（8 = vertical）
        hit = local.x >= 0.0 && local.y >= 0.0 && local.x < uRect.z && local.y < uRect.w;
        float t = uOp == 8 ? (local.y / max(uRect.w, 1.0)) : (local.x / max(uRect.z, 1.0));
        c = mix(uColor, uColor2, clamp(t, 0.0, 1.0));
    } else if (uOp == 4) {                // disc
        vec2 center = uRect.zw * 0.5;
        hit = length(local - center) <= uParams.x;
        c = uColor;
    } else if (uOp == 5) {                // ring
        vec2 center = uRect.zw * 0.5;
        float d = length(local - center);
        hit = d <= uParams.x && d >= (uParams.x - uParams.y);
        c = uColor;
    } else if (uOp == 6) {                // line：uRect.xy / .zw 为两端点，p0 线宽
        vec2 a = uRect.xy;
        vec2 b2 = uRect.zw;
        vec2 pa = px - a;
        vec2 ba = b2 - a;
        float hh = clamp(dot(pa, ba) / max(dot(ba, ba), 0.0001), 0.0, 1.0);
        hit = length(pa - ba * hh) <= max(uParams.x * 0.5, 0.5);
        c = uColor;
    }
    if (!hit) discard;
    gl_FragColor = vec4(c.rgb * c.a, c.a);
}"#;

static PROGRAM: AtomicU32 = AtomicU32::new(0);
static FAILED: AtomicU32 = AtomicU32::new(0);
static LOC_RES: AtomicI32 = AtomicI32::new(-1);
static LOC_RECT: AtomicI32 = AtomicI32::new(-1);
static LOC_COLOR: AtomicI32 = AtomicI32::new(-1);
static LOC_PARAMS: AtomicI32 = AtomicI32::new(-1);
static LOC_COLOR2: AtomicI32 = AtomicI32::new(-1);
static LOC_OP: AtomicI32 = AtomicI32::new(-1);

fn loc(name: &[u8], prog: u32) -> i32 {
    unsafe { glGetUniformLocation(prog, name.as_ptr() as *const i8) }
}

fn ensure_program() -> u32 {
    let p = PROGRAM.load(Ordering::Relaxed);
    if p != 0 {
        return if p == u32::MAX { 0 } else { p };
    }
    unsafe {
        let vs = match compile(GL_VERTEX_SHADER, VS) {
            Ok(v) => v,
            Err(e) => {
                log_msg(LOG_INFO, &format!("形状 VS 编译失败: {e}"));
                FAILED.store(1, Ordering::Relaxed);
                PROGRAM.store(u32::MAX, Ordering::Relaxed);
                return 0;
            }
        };
        let fs = match compile(GL_FRAGMENT_SHADER, FS) {
            Ok(v) => v,
            Err(e) => {
                log_msg(LOG_INFO, &format!("形状 FS 编译失败: {e}"));
                glDeleteShader(vs);
                FAILED.store(1, Ordering::Relaxed);
                PROGRAM.store(u32::MAX, Ordering::Relaxed);
                return 0;
            }
        };
        let prog = glCreateProgram();
        glAttachShader(prog, vs);
        glAttachShader(prog, fs);
        glBindAttribLocation(prog, 0, b"aPos\0".as_ptr() as *const i8);
        glLinkProgram(prog);
        let mut linked = 0i32;
        glGetProgramiv(prog, GL_LINK_STATUS, &mut linked);
        glDeleteShader(vs);
        glDeleteShader(fs);
        if linked == 0 {
            log_msg(LOG_INFO, "形状 program 链接失败");
            glDeleteProgram(prog);
            FAILED.store(1, Ordering::Relaxed);
            PROGRAM.store(u32::MAX, Ordering::Relaxed);
            return 0;
        }
        LOC_RES.store(loc(b"uResolution\0", prog), Ordering::Relaxed);
        LOC_RECT.store(loc(b"uRect\0", prog), Ordering::Relaxed);
        LOC_COLOR.store(loc(b"uColor\0", prog), Ordering::Relaxed);
        LOC_PARAMS.store(loc(b"uParams\0", prog), Ordering::Relaxed);
        LOC_COLOR2.store(loc(b"uColor2\0", prog), Ordering::Relaxed);
        LOC_OP.store(loc(b"uOp\0", prog), Ordering::Relaxed);
        PROGRAM.store(prog, Ordering::Relaxed);
        prog
    }
}

/// 上下文重建后作废旧 program。
pub(super) fn reset_program() {
    PROGRAM.store(0, Ordering::Relaxed);
    FAILED.store(0, Ordering::Relaxed);
}

/// 命令的屏幕包围盒（左上原点，单位物理像素）。
fn bounds(c: &VaporShapeCmd) -> (f32, f32, f32, f32) {
    if c.op == 6 {
        let pad = c.p0.max(1.0) * 0.5 + 1.0;
        let x0 = c.x.min(c.w) - pad;
        let y0 = c.y.min(c.h) - pad;
        let x1 = c.x.max(c.w) + pad;
        let y1 = c.y.max(c.h) + pad;
        (x0, y0, x1 - x0, y1 - y0)
    } else {
        (c.x, c.y, c.w, c.h)
    }
}

/// 按命令顺序在 GPU 上绘制形状层。
pub(super) fn draw_shapes(cmds: &[VaporShapeCmd], phys_w: i32, phys_h: i32, vbo: u32) {
    if cmds.is_empty() || phys_w <= 0 || phys_h <= 0 {
        return;
    }
    let prog = ensure_program();
    if prog == 0 {
        return;
    }
    unsafe {
        glUseProgram(prog);
        glBindBuffer(GL_ARRAY_BUFFER, vbo);
        glEnableVertexAttribArray(0);
        glVertexAttribPointer(0, 2, GL_FLOAT, 0, 16, std::ptr::null());
        glUniform2f(LOC_RES.load(Ordering::Relaxed), phys_w as f32, phys_h as f32);
        glEnable(GL_BLEND);
        glBlendFunc(GL_ONE, GL_ONE_MINUS_SRC_ALPHA);
        glEnable(GL_SCISSOR_TEST);

        for c in cmds {
            let (bx, by, bw, bh) = bounds(c);
            let x0 = bx.max(0.0).floor() as i32;
            let y0 = by.max(0.0).floor() as i32;
            let x1 = (bx + bw).min(phys_w as f32).ceil() as i32;
            let y1 = (by + bh).min(phys_h as f32).ceil() as i32;
            let sw = x1 - x0;
            let sh = y1 - y0;
            if sw <= 0 || sh <= 0 {
                continue;
            }
            // gl_FragCoord 原点在左下：翻转 scissor 的 y。
            glScissor(x0, phys_h - y1, sw, sh);
            glUniform4f(LOC_RECT.load(Ordering::Relaxed), c.x, c.y, c.w, c.h);
            glUniform4f(LOC_COLOR.load(Ordering::Relaxed), c.r, c.g, c.b, c.a);
            glUniform4f(LOC_PARAMS.load(Ordering::Relaxed), c.p0, c.p1, c.p2, c.p3);
            glUniform4f(LOC_COLOR2.load(Ordering::Relaxed), c.p0, c.p1, c.p2, c.p3);
            glUniform1i(LOC_OP.load(Ordering::Relaxed), c.op as i32);
            glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
        }

        glDisable(GL_SCISSOR_TEST);
        glDisable(GL_BLEND);
    }
}
