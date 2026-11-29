//! Vapor 几何内核。
//!
//! * [`mat`] —— 2D 仿射矩阵
//! * [`path`] —— SVG path 解析与扁平化
//!
//! 光栅化在 Vapor._core 的 Canvas 中完成，本 crate 只做纯几何。

pub mod mat;
pub mod path;
