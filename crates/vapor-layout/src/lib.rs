//! Vapor 纯 Rust 布局内核：把一个（已建好的）节点树计算成各节点 box。
//!
//! 语义与 python/Vapor/ui/layout.py 一一对应（padding/margin/gap/grow/align/
//! justify/stretch/absolute/fragment 展开/scroll 平移），但用 flat arena + 每帧
//! 测量缓存，避免此前 Python 侧「每层反复递归测量整棵子树」的指数级开销。
//!
//! 本 crate 不依赖 pyo3：文本度量通过 [`Measure`] trait 注入，便于本机单测。

/// 布局数值：auto / 固定像素 / 百分比（相对容器可用尺寸）。
#[derive(Clone, Copy, Debug)]
pub enum Num {
    Auto,
    Px(f64),
    Pct(f64),
}

impl Num {
    fn resolve(self, total: f64, default: Option<f64>) -> Option<f64> {
        match self {
            Num::Auto => default,
            Num::Px(v) => Some(v),
            Num::Pct(p) => Some(total * p / 100.0),
        }
    }
}

pub const TAG_OTHER: u8 = 0;
pub const TAG_TEXT: u8 = 1;
pub const TAG_FRAGMENT: u8 = 2;

pub const ALIGN_START: u8 = 0;
pub const ALIGN_CENTER: u8 = 1;
pub const ALIGN_END: u8 = 2;
pub const ALIGN_STRETCH: u8 = 3;

/// flat arena 里的一个节点。
pub struct Node {
    pub tag: u8,
    pub text: String,
    pub size: f64,
    pub wrap: bool,
    pub dir_row: bool,
    /// 内边距 [左, 上, 右, 下]
    pub pad: [f64; 4],
    /// 外边距 [左, 上, 右, 下]
    pub margin: [f64; 4],
    pub gap: f64,
    pub grow: f64,
    /// 节点自身的 align 属性（None 表示未设置，用于子节点回退）。
    pub align: Option<u8>,
    pub justify: u8,
    pub stretch: bool,
    pub absolute: bool,
    pub w: Num,
    pub h: Num,
    pub x: Num,
    pub y: Num,
    pub clip: bool,
    pub scroll_y: f64,
    /// 原始子节点索引（含 fragment）。
    pub children: Vec<usize>,
    /// 回传 Python 用的节点标识（id(node)）。
    pub id: i64,
    /// 布局结果 (x, y, w, h)。
    pub box_: [f64; 4],
}

impl Node {
    pub fn new(id: i64) -> Self {
        Node {
            tag: TAG_OTHER,
            text: String::new(),
            size: 16.0,
            wrap: false,
            dir_row: false,
            pad: [0.0; 4],
            margin: [0.0; 4],
            gap: 0.0,
            grow: 0.0,
            align: None,
            justify: ALIGN_START,
            stretch: false,
            absolute: false,
            w: Num::Auto,
            h: Num::Auto,
            x: Num::Auto,
            y: Num::Auto,
            clip: false,
            scroll_y: 0.0,
            children: Vec::new(),
            id,
            box_: [0.0; 4],
        }
    }
}

pub struct Tree {
    pub nodes: Vec<Node>,
    pub root: usize,
}

impl Tree {
    pub fn new() -> Self {
        Tree { nodes: Vec::new(), root: 0 }
    }
    /// 预留一个节点槽位，返回其索引（用于先占位再填孩子）。
    pub fn reserve(&mut self, id: i64) -> usize {
        self.nodes.push(Node::new(id));
        self.nodes.len() - 1
    }
}

impl Default for Tree {
    fn default() -> Self {
        Self::new()
    }
}

/// 文本度量注入点。
pub trait Measure {
    fn text_width(&self, text: &str, size: f64) -> f64;
    fn line_height(&self, size: f64) -> f64;
    /// 折行后的行数（至少 1）。
    fn wrap_lines(&self, text: &str, size: f64, max_w: f64) -> usize;
}

/// 展开 fragment：得到真正参与布局的子节点（递归内联 fragment 的孩子）。
fn flow_children(nodes: &[Node], idx: usize, out: &mut Vec<usize>) {
    for &c in &nodes[idx].children {
        if nodes[c].tag == TAG_FRAGMENT {
            flow_children(nodes, c, out);
        } else {
            out.push(c);
        }
    }
}

fn align_offset(align: u8, free: f64) -> f64 {
    match align {
        ALIGN_CENTER => free / 2.0,
        ALIGN_END => free,
        _ => 0.0,
    }
}

struct Ctx<'a> {
    nodes: &'a mut Vec<Node>,
    eff: Vec<Vec<usize>>,
    m: &'a dyn Measure,
    // (节点, avail_w bits, avail_h bits) -> (w, h)
    memo: std::collections::HashMap<(usize, u64, u64), (f64, f64)>,
}

impl<'a> Ctx<'a> {
    fn intrinsic(&mut self, idx: usize, aw: f64, ah: f64) -> (f64, f64) {
        let (tag, size, wrap, dir_row, pad, gap) = {
            let n = &self.nodes[idx];
            (n.tag, n.size, n.wrap, n.dir_row, n.pad, n.gap)
        };
        if tag == TAG_TEXT {
            // 直接借用节点文本，避免每帧 clone。
            let n = &self.nodes[idx];
            if wrap && aw > 0.0 {
                let lines = self.m.wrap_lines(&n.text, size, aw).max(1);
                return (aw, lines as f64 * self.m.line_height(size));
            }
            return (self.m.text_width(&n.text, size), self.m.line_height(size));
        }
        // 借出孩子索引 Vec 以便递归调用 `measure(&mut self)`；用完原样放回。
        let kids = std::mem::take(&mut self.eff[idx]);
        let mut n_flow = 0usize;
        for &k in &kids {
            if !self.nodes[k].absolute {
                n_flow += 1;
            }
        }
        let mut res = (pad[0] + pad[2], pad[1] + pad[3]);
        if n_flow > 0 {
            let gapn = gap * (n_flow as f64 - 1.0);
            if dir_row {
                let mut w = 0.0;
                let mut h = 0.0f64;
                for &k in &kids {
                    if self.nodes[k].absolute {
                        continue;
                    }
                    let (kw, kh) = self.measure(k, aw, ah);
                    w += kw;
                    if kh > h {
                        h = kh;
                    }
                }
                res = (w + gapn + pad[0] + pad[2], h + pad[1] + pad[3]);
            } else {
                let mut w = 0.0f64;
                let mut h = 0.0;
                for &k in &kids {
                    if self.nodes[k].absolute {
                        continue;
                    }
                    let (kw, kh) = self.measure(k, aw, ah);
                    if kw > w {
                        w = kw;
                    }
                    h += kh;
                }
                res = (w + pad[0] + pad[2], h + gapn + pad[1] + pad[3]);
            }
        }
        self.eff[idx] = kids;
        res
    }

    fn measure(&mut self, idx: usize, aw: f64, ah: f64) -> (f64, f64) {
        let key = (idx, aw.to_bits(), ah.to_bits());
        if let Some(v) = self.memo.get(&key) {
            return *v;
        }
        let res = if self.nodes[idx].tag == TAG_FRAGMENT {
            let kids = std::mem::take(&mut self.eff[idx]);
            let mut res = (0.0, 0.0);
            if !kids.is_empty() {
                let mut mw = 0.0f64;
                let mut mh = 0.0;
                for &k in &kids {
                    let (w, h) = self.measure(k, 0.0, 0.0);
                    if w > mw {
                        mw = w;
                    }
                    mh += h;
                }
                res = (mw, mh);
            }
            self.eff[idx] = kids;
            res
        } else {
            let (auto_w, auto_h) = self.intrinsic(idx, aw, ah);
            let total_w = if aw != 0.0 { aw } else { auto_w };
            let total_h = if ah != 0.0 { ah } else { auto_h };
            let (wn, hn) = (self.nodes[idx].w, self.nodes[idx].h);
            let w = wn.resolve(total_w, None).unwrap_or(auto_w);
            let h = hn.resolve(total_h, None).unwrap_or(auto_h);
            (w, h)
        };
        self.memo.insert(key, res);
        res
    }

    fn place(&mut self, idx: usize, x: f64, y: f64, w: f64, h: f64) {
        self.nodes[idx].box_ = [x, y, w, h];
        let (tag, dir_row, gap, justify, self_align, pad, clip, scroll_y) = {
            let n = &self.nodes[idx];
            (
                n.tag, n.dir_row, n.gap, n.justify, n.align, n.pad, n.clip, n.scroll_y,
            )
        };
        if tag == TAG_TEXT {
            return;
        }
        let inner_x = x + pad[0];
        let inner_y = y + pad[1];
        let inner_w = (w - pad[0] - pad[2]).max(0.0);
        let inner_h = (h - pad[1] - pad[3]).max(0.0);

        // 借出孩子索引，避免 clone；递归期间该槽为空，结束前原样放回。
        let kids = std::mem::take(&mut self.eff[idx]);
        if kids.is_empty() {
            self.eff[idx] = kids;
            return;
        }
        let main_total = if dir_row { inner_w } else { inner_h };
        let container_align = self_align.unwrap_or(ALIGN_START);

        // 一次遍历：跳过绝对定位、测量流式子节点、累计 grow，替代原先多个
        // filter().collect() 产生的临时 Vec。
        let mut items: Vec<([f64; 4], (f64, f64))> = Vec::with_capacity(kids.len());
        let mut grow_total = 0.0;
        for &k in &kids {
            if self.nodes[k].absolute {
                continue;
            }
            let m = self.nodes[k].margin;
            let (mw, mh) = self.measure(k, inner_w, inner_h);
            items.push((m, (mw + m[0] + m[2], mh + m[1] + m[3])));
            grow_total += self.nodes[k].grow;
        }
        let used: f64 = items
            .iter()
            .map(|(_, s)| if dir_row { s.0 } else { s.1 })
            .sum::<f64>()
            + if items.is_empty() {
                0.0
            } else {
                gap * (items.len() as f64 - 1.0)
            };
        let free = main_total - used;
        let can_grow = free > 0.0 && grow_total > 0.0;
        let offset = if grow_total <= 0.0 && free > 0.0 {
            align_offset(justify, free)
        } else {
            0.0
        };

        let mut cursor = (if dir_row { inner_x } else { inner_y }) + offset;
        let mut fi = 0usize;
        for &kid in &kids {
            if self.nodes[kid].absolute {
                continue;
            }
            let (m, (sw, sh)) = items[fi];
            let extra = if can_grow {
                free * self.nodes[kid].grow / grow_total
            } else {
                0.0
            };
            let mut kw = sw - m[0] - m[2];
            let mut kh = sh - m[1] - m[3];
            if dir_row {
                kw += extra;
            } else {
                kh += extra;
            }
            let kid_align = self.nodes[kid].align.unwrap_or(container_align);
            let kid_stretch = self.nodes[kid].stretch || kid_align == ALIGN_STRETCH;
            if kid_stretch {
                if dir_row {
                    kh = inner_h - m[1] - m[3];
                } else {
                    kw = inner_w - m[0] - m[2];
                }
            }
            if dir_row {
                let kx = cursor + m[0];
                let free_cross = inner_h - sh;
                let ky = inner_y + align_offset(kid_align, free_cross) + m[1];
                self.place(kid, kx, ky, kw, kh);
                cursor += sw + extra + gap;
            } else {
                let free_cross = inner_w - sw;
                let kx = inner_x + align_offset(kid_align, free_cross) + m[0];
                let ky = cursor + m[1];
                self.place(kid, kx, ky, kw, kh);
                cursor += sh + extra + gap;
            }
            fi += 1;
        }

        for &kid in &kids {
            if !self.nodes[kid].absolute {
                continue;
            }
            let m = self.nodes[kid].margin;
            let (wn, hn, xn, yn) = {
                let n = &self.nodes[kid];
                (n.w, n.h, n.x, n.y)
            };
            let mut aw = wn.resolve(inner_w, None);
            let mut ah = hn.resolve(inner_h, None);
            let ax = xn.resolve(inner_w, Some(0.0)).unwrap_or(0.0);
            let ay = yn.resolve(inner_h, Some(0.0)).unwrap_or(0.0);
            if aw.is_none() || ah.is_none() {
                let (mw, mh) = self.measure(kid, inner_w, inner_h);
                if aw.is_none() {
                    aw = Some(mw);
                }
                if ah.is_none() {
                    ah = Some(mh);
                }
            }
            self.place(
                kid,
                inner_x + ax + m[0],
                inner_y + ay + m[1],
                aw.unwrap_or(0.0),
                ah.unwrap_or(0.0),
            );
        }

        self.eff[idx] = kids;

        if clip && scroll_y != 0.0 {
            // 借出 children 避免 clone，递归平移后再放回。
            let children = std::mem::take(&mut self.nodes[idx].children);
            for &c in &children {
                self.shift(c, -scroll_y);
            }
            self.nodes[idx].children = children;
        }
    }

    fn shift(&mut self, idx: usize, dy: f64) {
        self.nodes[idx].box_[1] += dy;
        let children = std::mem::take(&mut self.nodes[idx].children);
        for &c in &children {
            self.shift(c, dy);
        }
        self.nodes[idx].children = children;
    }
}

/// 计算整棵树的 box。根节点尺寸由调用方给定（w/h 必为有限值）。
pub fn layout(tree: &mut Tree, x: f64, y: f64, w: f64, h: f64, m: &dyn Measure) {
    let n = tree.nodes.len();
    let mut eff: Vec<Vec<usize>> = Vec::with_capacity(n);
    for i in 0..n {
        let mut v = Vec::new();
        flow_children(&tree.nodes, i, &mut v);
        eff.push(v);
    }
    let root = tree.root;
    let mut ctx = Ctx {
        nodes: &mut tree.nodes,
        eff,
        m,
        memo: std::collections::HashMap::new(),
    };
    ctx.place(root, x, y, w, h);
}

#[cfg(test)]
mod tests {
    use super::*;

    struct Fixed;
    impl Measure for Fixed {
        fn text_width(&self, text: &str, size: f64) -> f64 {
            // 每个字符宽度 = 0.5 * size
            text.chars().count() as f64 * 0.5 * size
        }
        fn line_height(&self, size: f64) -> f64 {
            size * 1.3
        }
        fn wrap_lines(&self, _text: &str, _size: f64, _max_w: f64) -> usize {
            1
        }
    }

    fn text_node(t: &mut Tree, id: i64, s: &str, size: f64) -> usize {
        let i = t.reserve(id);
        t.nodes[i].tag = TAG_TEXT;
        t.nodes[i].text = s.into();
        t.nodes[i].size = size;
        i
    }

    #[test]
    fn column_stacks_children() {
        let mut t = Tree::new();
        let root = t.reserve(0);
        t.nodes[root].dir_row = false;
        t.nodes[root].pad = [10.0, 20.0, 10.0, 20.0];
        t.nodes[root].gap = 5.0;
        let a = text_node(&mut t, 1, "aa", 10.0); // w=10, h=13
        let b = text_node(&mut t, 2, "bbbb", 10.0); // w=20, h=13
        t.nodes[root].children = vec![a, b];
        t.root = root;

        layout(&mut t, 0.0, 0.0, 100.0, 200.0, &Fixed);
        assert_eq!(t.nodes[root].box_, [0.0, 0.0, 100.0, 200.0]);
        // 内边距左上 10,20
        assert_eq!(t.nodes[a].box_, [10.0, 20.0, 10.0, 13.0]);
        // 第二个：y = 20 + 13 + gap5
        assert_eq!(t.nodes[b].box_, [10.0, 38.0, 20.0, 13.0]);
    }

    #[test]
    fn row_with_grow_and_stretch() {
        let mut t = Tree::new();
        let root = t.reserve(0);
        t.nodes[root].dir_row = true;
        t.nodes[root].pad = [0.0; 4];
        let a = t.reserve(1);
        t.nodes[a].tag = TAG_OTHER;
        t.nodes[a].grow = 1.0;
        t.nodes[a].stretch = true; // 交叉轴拉伸到容器高
        t.nodes[root].children = vec![a];
        t.root = root;

        layout(&mut t, 0.0, 0.0, 300.0, 100.0, &Fixed);
        // 单子带 grow：宽度吃满 300，stretch 高度 100
        assert_eq!(t.nodes[a].box_, [0.0, 0.0, 300.0, 100.0]);
    }

    #[test]
    fn fragment_is_transparent() {
        let mut t = Tree::new();
        let root = t.reserve(0);
        let frag = t.reserve(1);
        t.nodes[frag].tag = TAG_FRAGMENT;
        let a = text_node(&mut t, 2, "x", 10.0);
        t.nodes[frag].children = vec![a];
        t.nodes[root].children = vec![frag];
        t.root = root;
        layout(&mut t, 0.0, 0.0, 100.0, 100.0, &Fixed);
        // fragment 被展开，a 作为 root 的直接子节点布局在 (0,0)
        assert_eq!(t.nodes[a].box_, [0.0, 0.0, 5.0, 13.0]);
    }

    #[test]
    fn percent_width() {
        let mut t = Tree::new();
        let root = t.reserve(0);
        let a = t.reserve(1);
        t.nodes[a].w = Num::Pct(50.0);
        t.nodes[a].h = Num::Px(10.0);
        t.nodes[root].children = vec![a];
        t.root = root;
        layout(&mut t, 0.0, 0.0, 200.0, 100.0, &Fixed);
        assert_eq!(t.nodes[a].box_[2], 100.0); // 50% of 200
        assert_eq!(t.nodes[a].box_[3], 10.0);
    }
}
