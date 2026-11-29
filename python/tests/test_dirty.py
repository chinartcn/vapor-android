"""脏区账本单元测试（纯 Python，无原生依赖）。

运行：PYTHONPATH=python python3 -m pytest python/tests/test_dirty.py
"""

from __future__ import annotations

import os
import sys

try:
    import Vapor  # noqa: F401
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Vapor.ui.dirty import DirtyLedger, MAX_REGIONS, ledger  # noqa: E402


def test_mark_and_clip():
    d = DirtyLedger()
    d.set_canvas(100, 100)
    d.begin_frame()
    d.end_frame()                    # 复位 full
    d.begin_frame()
    d.mark_rect(5, 5, 10, 10)
    assert d.rects() == [(5, 5, 10, 10)]

    d.begin_frame()
    d.mark_rect(-5, -5, 10, 10)      # 越界裁剪
    assert d.rects() == [(0, 0, 5, 5)]

    d.begin_frame()
    d.mark_rect(90, 90, 50, 50)
    assert d.rects() == [(90, 90, 10, 10)]


def test_merge_adjacent():
    d = DirtyLedger()
    d.set_canvas(100, 100)
    d.end_frame()
    d.begin_frame()
    d.mark_rect(0, 0, 10, 10)
    d.mark_rect(11, 0, 10, 10)       # 相距 1px，应合并
    assert d.rects() == [(0, 0, 21, 10)]


def test_full_coverage_degrades_to_full():
    d = DirtyLedger()
    d.set_canvas(100, 100)
    d.end_frame()
    d.begin_frame()
    d.mark_rect(0, 0, 100, 100)
    assert d.is_full
    assert d.rects() == []


def test_set_canvas_resets_full():
    d = DirtyLedger()
    d.set_canvas(100, 100)
    d.end_frame()
    assert not d.is_full
    d.set_canvas(120, 100)
    assert d.is_full


def test_too_many_regions_degrades():
    d = DirtyLedger()
    d.set_canvas(2000, 1000)
    d.end_frame()
    d.begin_frame()
    for i in range(MAX_REGIONS * 4 + 1):
        d.mark_rect(i * 10, 0, 5, 5)
    assert d.is_full


def test_frame_sequence_resets():
    d = DirtyLedger()
    d.set_canvas(50, 50)
    d.begin_frame()
    d.mark_rect(1, 2, 3, 4)          # 首帧 full，标记无意义
    assert d.is_full
    d.end_frame()
    assert not d.is_full
    d.begin_frame()
    d.mark_rect(1, 2, 3, 4)
    assert d.rects() == [(1, 2, 3, 4)]
    d.end_frame()
    assert not d.is_full
    assert d.rects() == []


def test_singleton_contract():
    # 模块级单例必须暴露文档约定的接口。
    ledger.set_canvas(8, 8)
    ledger.begin_frame()
    ledger.mark_rect(0, 0, 1, 1)
    ledger.end_frame()
    assert isinstance(ledger.is_full, bool)
    assert ledger.rects() == []


def test_new_app_forces_full_first_frame():
    """新 App 同尺寸挂载时也必须全帧重绘，避免复用上个 App 的脏区状态。"""
    from Vapor.ui import Component
    from Vapor.ui.app import App

    class _Root(Component):
        name = "DirtyRoot"

        @staticmethod
        def build(r, props, slots):
            return [r.element("view", {"w": 16, "h": 16, "bg": 0xFF112233})]

    # 模拟上一个 App 跑完一帧后的状态：full 已复位。
    ledger.set_canvas(32, 32)
    ledger.begin_frame()
    ledger.mark_full()
    ledger.end_frame()
    assert ledger.is_full is False

    app = App(_Root, width=32, height=32, dirty_rects=True)
    app.tick = lambda now=None: app       # 隔离首帧 tick，只看 mount 的账本复位
    app.mount()

    assert ledger.is_full is True
    assert (ledger.w, ledger.h) == (32, 32)


def test_custom_text_renderer_returning_float_does_not_crash():
    """真实字体渲染器返回 float（native draw 结果），不能被当成外接框 len()。
    回归：文档1 曾对返回值调用 len()，导致真机首帧 mount 崩溃。"""
    from Vapor.ui import text as text_mod

    class _Canvas:
        address = 0
        length = 0
        width = 64
        height = 64

    original = text_mod._TEXT_RENDERER
    try:
        # 模拟 font.render -> font.draw -> native raw.draw，返回 float。
        text_mod.set_text_renderer(lambda *a, **k: 42.0)
        ledger.set_canvas(64, 64)
        ledger.end_frame()   # 复位初始 full，进入可登记局部脏区的状态
        ledger.begin_frame()
        # 不应抛 TypeError；即使渲染器返回 float，也应走估算框登记脏区。
        text_mod.draw_text(_Canvas(), "中文", 4, 6, 0xFFFFFFFF, 16)
        rects = ledger.rects()
        assert rects, "应登记局部脏区"
        assert not ledger.is_full, "不应 mark_full"
        x, y, w, h = rects[0]
        assert (x, y) == (4, 6) and w > 0 and h > 0
    finally:
        text_mod.set_text_renderer(original)
