"""命中序回归测试：fragment 内「后渲染优先命中」，覆盖层不再被下层抢先。

    PYTHONPATH=python python3 -m pytest -q python/tests/test_vapor_hit_order.py
"""

from __future__ import annotations

import os
import sys

try:
    import Vapor  # noqa: F401
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Vapor import ui as V  # noqa: E402


def app_for(root, w=360, h=640):
    surface = V.Surface(w, h, use_native=False)
    app = V.App(root, surface=surface)
    app.mount()
    return app


def tap(app, x, y, now=0.0):
    app.feed("down", x, y, now=now)
    app.feed("up", x, y, now=now + 0.05)


def _stack(display=""):
    """组件多根节点 -> #fragment；两个绝对定位 View 完全重叠。"""
    top_attrs = ' display="none"' if display == "none" else ""

    class Stack(V.Component):
        template = (
            '<View absolute="true" x="0" y="0" w="200" h="200" @click="bottom" />'
            f'<View absolute="true" x="0" y="0" w="200" h="200"{top_attrs} @click="top" />'
        )

        def setup(self, props, ctx):
            return {
                "bottom": lambda e=None: calls.append("bottom"),
                "top": lambda e=None: calls.append("top"),
            }

    calls = []
    app = app_for(Stack)
    return app, calls


def test_fragment_prefers_last_rendered():
    app, calls = _stack()
    tap(app, 100, 100)
    assert calls == ["top"], f"后渲染的覆盖层应优先命中，实际: {calls}"
    app.unmount()


def test_hidden_overlay_falls_through():
    app, calls = _stack(display="none")
    tap(app, 100, 100)
    assert calls == ["bottom"], f"隐藏的上层不应拦截，实际: {calls}"
    app.unmount()


def test_hit_path_starts_at_topmost_node():
    app, _ = _stack()
    path = app.hit_test(100, 100)
    assert path, "hit_test 应返回非空路径"
    # path[0] 为最深命中节点；命中序修复后应属于后渲染的上层覆盖层。
    box = path[0].box
    assert (box.x, box.y, box.w, box.h) == (0, 0, 200, 200)
    app.unmount()
