"""文本度量、字体切换与点阵回退绘制。"""

from __future__ import annotations

from .. import _native
from .dirty import ledger

_geom = _native.ui

__all__ = [
    "set_text_renderer", "set_active_font", "active_font",
    "defer_font", "apply_pending_font",
    "text_width", "line_height", "wrap_text",
]

_TEXT_RENDERER = None
_ACTIVE_FONT = None   # 真实字体（Vapor._ui.Font / FontStack），由 Vapor.font.install() 设置

_BITMAP_FONT = _native.bitmap_font()


def set_text_renderer(fn):
    """替换文本绘制实现（扩展可接入真实字体 / 中文点阵）。

    fn(canvas, text, x, y, color, size) 每帧被调用。
    """
    global _TEXT_RENDERER
    _TEXT_RENDERER = fn


def set_active_font(font):
    """设置全局字体（测量 + 绘制）；传 None 恢复内置点阵。"""
    global _ACTIVE_FONT
    _ACTIVE_FONT = font


def active_font():
    return _ACTIVE_FONT


_PENDING_FONT = None  # (font, renderer)：等待渲染循环在帧边界应用


def defer_font(font, renderer):
    """暂存字体切换；由帧循环在帧边界调用 apply_pending_font 统一应用。

    后台线程加载系统字体后调用，避免渲染中途替换全局渲染器导致半切换状态。
    """
    global _PENDING_FONT
    _PENDING_FONT = (font, renderer)


def apply_pending_font():
    """在帧边界应用挂起的字体切换；返回是否发生了切换。"""
    global _PENDING_FONT
    pending = _PENDING_FONT
    if pending is None:
        return False
    _PENDING_FONT = None
    font, renderer = pending
    set_active_font(font)
    set_text_renderer(renderer)
    return True


def text_width(text, size=16.0) -> float:
    if _ACTIVE_FONT is not None:
        return _ACTIVE_FONT.text_width(str(text), float(size))
    return _geom.text_width(str(text), float(size))


def line_height(size=16.0) -> float:
    if _ACTIVE_FONT is not None:
        return _ACTIVE_FONT.line_height(float(size))
    return _geom.line_height(float(size))


def wrap_text(text, size, max_width) -> list:
    if _ACTIVE_FONT is not None:
        return _ACTIVE_FONT.wrap_text(str(text), float(size), float(max_width))
    return _geom.wrap_text(str(text), float(size), float(max_width))


def draw_text(canvas, s, x, y, c, size=16, scale=None, weight=400):
    """供 Canvas.text 调用：优先自定义渲染器，否则用内置 5x7 点阵。"""
    if _TEXT_RENDERER is not None:
        # 脏区必须在渲染前登记（先标记再绘制），且不能依赖渲染器返回值：
        # 真实渲染器（font.render -> font.draw -> native raw.draw）返回 float，
        # 旧实现对它调用 len() 会抛 TypeError，导致首帧 mount 崩溃。
        # 估算框：优先用真实字体度量；度量不可用时（如纯 Python 回退返回 0）
        # 退回字符数粗估，确保任何情况下都登记到有效脏区。
        w = int(text_width(str(s), float(size)))
        h = int(line_height(float(size)))
        if w <= 0:
            w = len(str(s)) * max(1, int(float(size))) + 1
        if h <= 0:
            h = max(1, int(float(size))) + 1
        ledger.mark_rect(int(x), int(y), w, h)
        try:
            _TEXT_RENDERER(canvas, s, x, y, c, size, weight)
        except TypeError:
            # 兼容尚未升级的旧渲染器（仍是 6 参数），避免崩溃。
            _TEXT_RENDERER(canvas, s, x, y, c, size)
        return
    disp = float(getattr(canvas, "scale", 1.0) or 1.0)
    if scale:
        sc = int(scale)
    else:
        # 目标物理格子 = size/7 * 渲染缩放；再换算回逻辑格子，
        # 由 Canvas 内部统一乘回物理，避免与画布缩放重复叠加。
        cell = max(1, int(round(float(size) / 7.0 * disp)))
        sc = max(1, int(round(cell / disp))) if disp > 0 else cell
    cx = int(x)
    # 文本整体外接框（5x7 点阵，字距 6*sc）；先标记再绘制。
    ledger.mark_rect(cx, int(y), max(0, len(str(s)) * 6 * sc), 7 * sc)
    for ch in str(s):
        rows = _BITMAP_FONT.get(ch.upper())
        if rows is None:
            cx += 6 * sc
            continue
        for ry, row in enumerate(rows):
            for bit in range(5):
                if (row >> (4 - bit)) & 1:
                    canvas._c.fill_rect(cx + bit * sc, int(y) + ry * sc, sc, sc, int(c))
        cx += 6 * sc
