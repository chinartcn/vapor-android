//! Vapor._core —— Vapor 响应式框架的原生内核（组合层）。
//!
//! 两个子系统已拆成独立 crate：
//!   * `vapor-signals` —— alien-signals 风格的细粒度响应式
//!   * `vapor-raster`  —— 直接写 RGBA8888 帧缓冲的高速 2D 光栅化
//!
//! 本 crate 只负责把它们组装成 Python 扩展模块 `Vapor._core`。
//! 这不是 vdom：没有虚拟节点、没有 diff。effect 直接改目标值，
//! 绘制层直接把目标值变成像素。

use pyo3::prelude::*;

#[pymodule]
fn _core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add("ABI_VERSION", 2i32)?;
    vapor_signals::register(m)?;
    vapor_raster::register(m)?;
    Ok(())
}
