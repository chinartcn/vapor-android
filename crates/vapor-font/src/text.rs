//! 文本度量：字宽估算 + 按行折行（中英混排）。
//!
//! 不做字形光栅化（那由 rust.Vapor 的位图字体负责），只做排版所需的度量，
//! 保证布局层可以在没有字体文件的情况下算出行高与折行点。

use pyo3::prelude::*;
use unicode_width::UnicodeWidthChar;

/// 单个字符的宽度（以字号 size 为 1em 的倍数）。
///
/// 这是**无字体时的估算兜底**；布局层安装了真实字体时应优先使用
/// `Font::text_width`（见 python/Vapor/ui/text.py）。Latin 沿用视觉比例，
/// 非拉丁字符用 unicode-width 判定：CJK/emoji 占 1em，组合符号/ZWJ 为 0。
fn char_em(c: char) -> f64 {
    let cp = c as u32;
    // 组合符号 / ZWJ / 变体选择符不占宽度（emoji 序列不会被拆出额外宽度）。
    if cp >= 0x200B && c.width() == Some(0) {
        return 0.0;
    }
    if cp >= 0x2E80 {
        return match c.width() {
            Some(0) => 0.0,
            _ => 1.0,
        };
    }
    match c {
        ' ' => 0.28,
        'i' | 'l' | 'j' | '!' | '|' | '.' | ',' | '\'' | ';' | ':' => 0.28,
        'f' | 't' | 'r' | '(' | ')' | '[' | ']' | '{' | '}' | '/' | '\\' | '"' => 0.36,
        'm' | 'w' | 'M' | 'W' => 0.86,
        'A'..='Z' => 0.66,
        'a'..='z' => 0.55,
        '0'..='9' => 0.56,
        _ => 0.55,
    }
}

/// 是否把该字符当作可独立折行的块（CJK / emoji 等全角字符）。
fn is_wide(c: char) -> bool {
    c as u32 >= 0x2E80 || c.width() == Some(2)
}

#[pyfunction]
#[pyo3(signature = (text, size, letter_spacing=0.0))]
pub fn text_width(text: &str, size: f64, letter_spacing: f64) -> f64 {
    let mut w = 0.0;
    let mut n = 0usize;
    for c in text.chars() {
        if c == '\n' {
            continue;
        }
        w += char_em(c) * size;
        n += 1;
    }
    w + letter_spacing * (n.saturating_sub(1)) as f64
}

#[pyfunction]
pub fn line_height(size: f64) -> f64 {
    size * 1.3
}

/// 贪心折行：英文按单词折，CJK 可按字符折，保留原有换行。
#[pyfunction]
#[pyo3(signature = (text, size, max_width, letter_spacing=0.0))]
pub fn wrap_text(text: &str, size: f64, max_width: f64, letter_spacing: f64) -> Vec<String> {
    let mut lines: Vec<String> = Vec::new();
    if max_width <= 0.0 {
        lines.push(text.to_string());
        return lines;
    }
    for paragraph in text.split('\n') {
        if paragraph.is_empty() {
            lines.push(String::new());
            continue;
        }
        let mut line = String::new();
        let mut width = 0.0f64;
        // 用字节游标在 &str 上切 token，避免 `Vec<char>` 与逐 token `String`。
        let mut i = 0usize;
        while i < paragraph.len() {
            let c = paragraph[i..].chars().next().unwrap();
            let token_end;
            if is_wide(c) || c == ' ' {
                token_end = i + c.len_utf8();
            } else {
                // 拉丁词：扫描到空格/CJK 或段落末尾。
                let mut j = i;
                for (off, ch) in paragraph[i..].char_indices() {
                    if ch == ' ' || is_wide(ch) {
                        j = i + off;
                        break;
                    }
                    j = i + off + ch.len_utf8();
                }
                token_end = j;
            }
            let token = &paragraph[i..token_end];
            let tw = text_width(token, size, letter_spacing);
            if width > 0.0 && width + tw > max_width {
                lines.push(line.trim_end().to_string());
                line.clear();
                width = 0.0;
                if token == " " {
                    i = token_end;
                    continue;
                }
            }
            line.push_str(token);
            width += tw;
            i = token_end;
        }
        lines.push(line.trim_end().to_string());
    }
    lines
}

#[pyfunction]
pub fn ellipsize(text: &str, size: f64, max_width: f64, suffix: &str) -> String {
    if text_width(text, size, 0.0) <= max_width {
        return text.to_string();
    }
    let suffix_w = text_width(suffix, size, 0.0);
    let mut out = String::new();
    let mut w = 0.0;
    for c in text.chars() {
        let cw = char_em(c) * size;
        if w + cw + suffix_w > max_width {
            break;
        }
        out.push(c);
        w += cw;
    }
    out.push_str(suffix);
    out
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(text_width, m)?)?;
    m.add_function(wrap_pyfunction!(line_height, m)?)?;
    m.add_function(wrap_pyfunction!(wrap_text, m)?)?;
    m.add_function(wrap_pyfunction!(ellipsize, m)?)?;
    Ok(())
}
