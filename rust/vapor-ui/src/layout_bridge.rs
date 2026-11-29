//! 布局桥接：从 Python 的 Node 树读出属性，构建 [`vapor_layout::Tree`]，跑纯 Rust
//! 布局，再把每个节点的 box 回传给 Python（由 Python 侧写入 node.box 并标脏）。
//!
//! 文本度量优先使用已安装的真实字体（`Font.text_width/line_height/wrap_text`），
//! 保证与 Python 布局层完全一致的度量；无字体时回退到 text.rs 的估算。

use pyo3::prelude::*;
use pyo3::types::{PyList, PyTuple};

use std::collections::HashMap;

use vapor_layout::{Num, Tree, TAG_FRAGMENT, TAG_OTHER, TAG_TEXT};
use vapor_layout::{ALIGN_CENTER, ALIGN_END, ALIGN_START, ALIGN_STRETCH};

use vapor_font::font::{Font, FontStack};
use vapor_font::text;

fn truthy(v: &Bound<'_, PyAny>) -> bool {
    v.is_truthy().unwrap_or(false)
}

/// 读取 props 的某个键。props 既可能是普通 dict，也可能是组件节点的
/// `core.Reactive` 等 Mapping 包装对象，因此统一走 `.get(key)`，不强制 `PyDict`。
/// 返回 None 表示键缺失或值为 None。
fn get<'p>(d: &Bound<'p, PyAny>, key: &str) -> Option<Bound<'p, PyAny>> {
    match d.call_method1("get", (key,)) {
        Ok(v) if !v.is_none() => Some(v),
        _ => None,
    }
}

/// 一次性把 props 的 `items()` 抓成 Rust HashMap，把「每节点 N 次跨语言 get」
/// 降为「1 次 items + 本地查表」。非 Mapping 或 items() 失败时返回 None，
/// 调用方回退到逐键 `get()`，语义保持不变。
fn props_snapshot<'p>(d: &Bound<'p, PyAny>) -> Option<HashMap<String, Bound<'p, PyAny>>> {
    let items = d.call_method0("items").ok()?;
    let mut m: HashMap<String, Bound<'p, PyAny>> = HashMap::new();
    for it in items.try_iter().ok()? {
        let it = it.ok()?;
        let k: String = it.get_item(0).ok()?.extract().ok()?;
        let v = it.get_item(1).ok()?;
        m.insert(k, v);
    }
    Some(m)
}

/// 优先从快照查键；快照缺失时回退到 `.get(key)`。
fn prop_get<'p>(
    snap: Option<&HashMap<String, Bound<'p, PyAny>>>,
    d: &Bound<'p, PyAny>,
    key: &str,
) -> Option<Bound<'p, PyAny>> {
    if let Some(m) = snap {
        return m.get(key).cloned();
    }
    get(d, key)
}

/// 复刻 Python `float(v or 0)`。
fn f64_or0(v: &Bound<'_, PyAny>) -> f64 {
    if !truthy(v) {
        return 0.0;
    }
    if let Ok(f) = v.extract::<f64>() {
        return f;
    }
    v.str()
        .ok()
        .and_then(|s| s.to_string().trim().parse::<f64>().ok())
        .unwrap_or(0.0)
}

fn align_of(s: &str) -> u8 {
    match s {
        "center" => ALIGN_CENTER,
        "end" => ALIGN_END,
        "stretch" => ALIGN_STRETCH,
        _ => ALIGN_START,
    }
}

/// 复刻 layout.py 的 `_num`：None/auto/"" -> Auto；数字 -> Px；"50%" -> Pct。
fn to_num(v: Option<Bound<'_, PyAny>>) -> Num {
    let v = match v {
        Some(v) => v,
        None => return Num::Auto,
    };
    if let Ok(f) = v.extract::<f64>() {
        return Num::Px(f);
    }
    if let Ok(s) = v.extract::<String>() {
        let s = s.trim();
        if s.is_empty() || s == "auto" {
            return Num::Auto;
        }
        if let Some(p) = s.strip_suffix('%') {
            return p.trim().parse::<f64>().map(Num::Pct).unwrap_or(Num::Auto);
        }
        return s.parse::<f64>().map(Num::Px).unwrap_or(Num::Auto);
    }
    Num::Auto
}

/// 复刻 layout.py 的 `_padding` / `_margin`（返回 [左, 上, 右, 下]）。
fn box4<'p>(
    snap: Option<&HashMap<String, Bound<'p, PyAny>>>,
    d: &Bound<'p, PyAny>,
    base_key: &str,
    x_key: &str,
    y_key: &str,
) -> PyResult<[f64; 4]> {
    if let Some(v) = prop_get(snap, d, base_key) {
        let is_seq = v.is_instance_of::<PyList>() || v.is_instance_of::<PyTuple>();
        if is_seq {
            let mut vals: Vec<f64> = Vec::new();
            for it in v.try_iter()? {
                let x = it?;
                vals.push(f64_or0(&x));
            }
            if vals.is_empty() {
                return Ok([0.0; 4]);
            }
            let last = *vals.last().unwrap();
            while vals.len() < 4 {
                vals.push(last);
            }
            return Ok([vals[0], vals[1], vals[2], vals[3]]);
        }
        let p = f64_or0(&v);
        let px = match prop_get(snap, d, x_key) {
            Some(x) => f64_or0(&x),
            None => p,
        };
        let py = match prop_get(snap, d, y_key) {
            Some(y) => f64_or0(&y),
            None => p,
        };
        return Ok([px, py, px, py]);
    }
    let px = match prop_get(snap, d, x_key) {
        Some(x) => f64_or0(&x),
        None => 0.0,
    };
    let py = match prop_get(snap, d, y_key) {
        Some(y) => f64_or0(&y),
        None => 0.0,
    };
    Ok([px, py, px, py])
}

fn build_node(t: &mut Tree, node: &Bound<'_, PyAny>) -> PyResult<usize> {
    let tag: String = node.getattr("tag")?.extract()?;
    let props = node.getattr("props")?;
    let pd = &props;
    // 一次 items() 抓全部 props，避免每节点 ~18 次跨语言 get。
    let snap = props_snapshot(pd);

    let dir_row = prop_get(snap.as_ref(), pd, "dir")
        .and_then(|v| v.extract::<String>().ok())
        .map(|s| s == "row")
        .unwrap_or(false);
    let pad = box4(snap.as_ref(), pd, "padding", "padding_x", "padding_y")?;
    let margin = box4(snap.as_ref(), pd, "margin", "margin_x", "margin_y")?;
    let gap = prop_get(snap.as_ref(), pd, "gap").map(|v| f64_or0(&v)).unwrap_or(0.0);
    let grow = prop_get(snap.as_ref(), pd, "grow").map(|v| f64_or0(&v)).unwrap_or(0.0);
    let align = prop_get(snap.as_ref(), pd, "align")
        .and_then(|v| v.extract::<String>().ok())
        .map(|s| align_of(&s));
    let mut justify = prop_get(snap.as_ref(), pd, "justify")
        .and_then(|v| v.extract::<String>().ok())
        .map(|s| align_of(&s))
        .unwrap_or(ALIGN_START);
    if justify == ALIGN_STRETCH {
        justify = ALIGN_START;
    }
    let stretch = prop_get(snap.as_ref(), pd, "stretch").map(|v| truthy(&v)).unwrap_or(false);
    let absolute = prop_get(snap.as_ref(), pd, "absolute").map(|v| truthy(&v)).unwrap_or(false);
    let w = to_num(prop_get(snap.as_ref(), pd, "w"));
    let h = to_num(prop_get(snap.as_ref(), pd, "h"));
    let nx = to_num(prop_get(snap.as_ref(), pd, "x"));
    let ny = to_num(prop_get(snap.as_ref(), pd, "y"));
    let size = match prop_get(snap.as_ref(), pd, "size") {
        Some(v) => f64_or0(&v),
        None => 16.0,
    };
    let wrap = prop_get(snap.as_ref(), pd, "wrap").map(|v| truthy(&v)).unwrap_or(false);

    let text_str: String = node.getattr("text")?.extract().unwrap_or_default();
    let clip: bool = node
        .getattr("clip")
        .ok()
        .and_then(|v| v.extract().ok())
        .unwrap_or(false);
    let scroll_y: f64 = node
        .getattr("scroll_y")
        .ok()
        .and_then(|v| v.extract().ok())
        .unwrap_or(0.0);

    let tag_int = match tag.as_str() {
        "#text" => TAG_TEXT,
        "#fragment" => TAG_FRAGMENT,
        _ => TAG_OTHER,
    };
    let id = node.as_ptr() as i64;

    let idx = t.reserve(id);
    {
        let n = &mut t.nodes[idx];
        n.tag = tag_int;
        n.text = text_str;
        n.size = size;
        n.wrap = wrap;
        n.dir_row = dir_row;
        n.pad = pad;
        n.margin = margin;
        n.gap = gap;
        n.grow = grow;
        n.align = align;
        n.justify = justify;
        n.stretch = stretch;
        n.absolute = absolute;
        n.w = w;
        n.h = h;
        n.x = nx;
        n.y = ny;
        n.clip = clip;
        n.scroll_y = scroll_y;
    }

    let children = node.getattr("children")?;
    let mut cidx: Vec<usize> = Vec::new();
    for item in children.try_iter()? {
        let c = item?;
        cidx.push(build_node(t, &c)?);
    }
    t.nodes[idx].children = cidx;
    Ok(idx)
}

struct PyMeasure<'p> {
    font: Option<Bound<'p, PyAny>>,
}

impl vapor_layout::Measure for PyMeasure<'_> {
    fn text_width(&self, s: &str, size: f64) -> f64 {
        if let Some(f) = &self.font {
            // 优先把 Font / FontStack 直接下转成 Rust 对象，避免跨语言回调。
            if let Ok(font) = f.extract::<PyRef<Font>>() {
                return font.text_width(s, size);
            }
            if let Ok(stack) = f.extract::<PyRef<FontStack>>() {
                return stack.text_width(s, size);
            }
            if let Ok(r) = f.call_method1("text_width", (s, size)) {
                if let Ok(v) = r.extract::<f64>() {
                    return v;
                }
            }
        }
        text::text_width(s, size, 0.0)
    }
    fn line_height(&self, size: f64) -> f64 {
        if let Some(f) = &self.font {
            if let Ok(font) = f.extract::<PyRef<Font>>() {
                return font.line_height(size);
            }
            if let Ok(stack) = f.extract::<PyRef<FontStack>>() {
                return stack.line_height(size);
            }
            if let Ok(r) = f.call_method1("line_height", (size,)) {
                if let Ok(v) = r.extract::<f64>() {
                    return v;
                }
            }
        }
        text::line_height(size)
    }
    fn wrap_lines(&self, s: &str, size: f64, max_w: f64) -> usize {
        if let Some(f) = &self.font {
            if let Ok(font) = f.extract::<PyRef<Font>>() {
                return font.wrap_text(s, size, max_w).len().max(1);
            }
            if let Ok(stack) = f.extract::<PyRef<FontStack>>() {
                return stack.wrap_text(s, size, max_w).len().max(1);
            }
            if let Ok(r) = f.call_method1("wrap_text", (s, size, max_w)) {
                if let Ok(n) = r.len() {
                    return n.max(1);
                }
            }
        }
        text::wrap_text(s, size, max_w, 0.0).len().max(1)
    }
}

/// 入口：对整棵 Python 节点树做布局，返回 [(id(node), x, y, w, h), ...]。
#[pyfunction]
#[pyo3(signature = (root, x, y, w, h, font=None))]
pub fn layout(
    root: Bound<'_, PyAny>,
    x: f64,
    y: f64,
    w: f64,
    h: f64,
    font: Option<Bound<'_, PyAny>>,
) -> PyResult<Vec<(i64, f64, f64, f64, f64)>> {
    let mut t = Tree::new();
    t.root = build_node(&mut t, &root)?;
    let m = PyMeasure { font };
    vapor_layout::layout(&mut t, x, y, w, h, &m);
    Ok(t
        .nodes
        .iter()
        .map(|n| (n.id, n.box_[0], n.box_[1], n.box_[2], n.box_[3]))
        .collect())
}
