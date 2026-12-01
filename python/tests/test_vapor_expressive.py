"""新增表现力图元测试：squircle / blur_rect / 字体伪粗体。

默认走纯 Python 回退 Canvas（use_native=False）；有原生字体后端与系统字体时
才做真实字形断言，否则自动跳过。
"""

from __future__ import annotations

import os
import sys

try:
    import Vapor  # noqa: F401
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from Vapor import font  # noqa: E402
from Vapor import ui as V  # noqa: E402
from Vapor.theme.tokens import type_for  # noqa: E402
from Vapor.ui import text as _text  # noqa: E402


def _canvas(w, h):
    return V.Surface(w, h, use_native=False).canvas()


def _pixel(buf, w, x, y):
    i = (y * w + x) * 4
    return buf[i], buf[i + 1], buf[i + 2], buf[i + 3]


def test_squircle_n2_matches_round_rect():
    a = _canvas(24, 24)
    b = _canvas(24, 24)
    a.round_rect(2, 2, 20, 20, 10, V.rgb(255, 0, 0))
    b.squircle(2, 2, 20, 20, 10, V.rgb(255, 0, 0), n=2)
    assert bytes(a.buffer) == bytes(b.buffer)


def test_squircle_superellipse_differs_and_stays_in_bounds():
    a = _canvas(40, 40)
    b = _canvas(40, 40)
    a.squircle(5, 5, 30, 30, 15, V.rgb(255, 255, 255), n=2)
    b.squircle(5, 5, 30, 30, 15, V.rgb(255, 255, 255), n=4.5)
    assert bytes(a.buffer) != bytes(b.buffer), "n=4.5 应与 n=2 形状不同"
    buf = b.buffer
    for y in range(40):
        for x in range(40):
            if any(_pixel(buf, 40, x, y)[:3]):
                assert 5 <= x < 35 and 5 <= y < 35, (x, y)


def test_blur_rect_keeps_outside_and_blurs_inside():
    w = h = 40
    canvas = _canvas(w, h)
    canvas.fill_rect(0, 0, w, h, V.rgb(10, 20, 30))
    canvas.fill_rect(10, 10, 10, 20, V.rgb(255, 255, 255))
    canvas.fill_rect(20, 10, 10, 20, V.rgb(0, 0, 0))
    before = bytes(canvas.buffer)
    canvas.blur_rect(10, 10, 20, 20, 4)
    after = bytes(canvas.buffer)

    # 矩形外像素必须逐字节不变。
    for y in range(h):
        for x in range(w):
            if not (10 <= x < 30 and 10 <= y < 30):
                i = (y * w + x) * 4
                assert after[i:i + 4] == before[i:i + 4], (x, y)

    assert after != before, "矩形内应被模糊"
    # 硬边（0/255）之间应出现中间灰度。
    vals = {_pixel(after, w, x, 15)[0] for x in range(12, 28)}
    assert any(0 < v < 255 for v in vals), vals


def test_font_weight_pseudo_bold():
    if not font.available():
        pytest.skip("原生字体模块不可用")
    fonts = font.system_fonts()
    if not fonts:
        pytest.skip("系统无可用字体")
    face = fonts[0] if len(fonts) == 1 else font.FontStack(fonts)
    normal = _canvas(120, 60)
    bold = _canvas(120, 60)
    if not getattr(normal, "address", 0):
        pytest.skip("画布没有原生帧缓冲地址")
    normal.fill_rect(0, 0, 120, 60, V.rgb(0, 0, 0))
    bold.fill_rect(0, 0, 120, 60, V.rgb(0, 0, 0))
    face.draw(normal, "Ag", 8, 8, V.rgb(255, 255, 255), 36, weight=400)
    face.draw(bold, "Ag", 8, 8, V.rgb(255, 255, 255), 36, weight=900)
    assert bytes(normal.buffer) != bytes(bold.buffer), "weight=900 应比 400 更粗"


def test_emphasized_weight_reaches_pseudo_bold_threshold():
    for role in ("displayLarge", "headlineLarge", "bodyLarge"):
        spec = type_for(role, emphasized=True)
        assert spec["fontWeight"] >= 600, (role, spec["fontWeight"])
        assert spec["fontVariation"]["wght"] == spec["fontWeight"]


def test_draw_text_forwards_weight_to_renderer():
    seen = []

    def renderer(canvas, s, x, y, c, size, weight):
        seen.append(weight)

    old = _text._TEXT_RENDERER
    _text.set_text_renderer(renderer)
    try:
        canvas = _canvas(40, 20)
        canvas.text("Hi", 0, 0, V.rgb(255, 255, 255), 16, weight=900)
    finally:
        _text.set_text_renderer(old)
    assert seen == [900]


def test_draw_text_tolerates_legacy_six_arg_renderer():
    seen = []

    def legacy(canvas, s, x, y, c, size):
        seen.append(size)

    old = _text._TEXT_RENDERER
    _text.set_text_renderer(legacy)
    try:
        canvas = _canvas(40, 20)
        canvas.text("Hi", 0, 0, V.rgb(255, 255, 255), 16, weight=900)
    finally:
        _text.set_text_renderer(old)
    assert seen == [16]
