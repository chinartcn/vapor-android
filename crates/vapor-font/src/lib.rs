//! Vapor 字体内核。
//!
//! * [`font`] —— TTF/OTF/TTC 字形光栅化，直接写 RGBA8888 帧缓冲
//! * [`text`] —— 文本度量与折行（中英混排）

pub mod font;
pub mod text;
