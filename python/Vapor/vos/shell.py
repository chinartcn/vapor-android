"""Vapor OS 根容器：状态栏 + 内容区 + 手势导航骨架。"""

from __future__ import annotations

import logging

from .. import core
from ..ui import Component
from ..theme import current_theme
from ..ui.navigation import Navigator

_log = logging.getLogger("vapor.vos.shell")

try:  # 文档 2（系统 Chrome）
    from .chrome import MdStatusBar as _MdStatusBar
except Exception as exc:  # pragma: no cover - 文档 2 未合入时使用本地骨架
    _log.warning("MdStatusBar 导入失败，降级为骨架: %r", exc)
    _MdStatusBar = None

try:  # 文档 3（桌面/手势导航）
    from .launcher import MdGestureNav as _MdGestureNav
except Exception as exc:  # pragma: no cover
    _log.warning("MdGestureNav 导入失败，降级为骨架: %r", exc)
    _MdGestureNav = None

try:  # 文档 1（中文装配）
    from ..vos_base.cjk import install_cjk
except Exception:  # pragma: no cover
    def install_cjk(prefer_latin: bool = False) -> bool:  # type: ignore
        return False

__all__ = ["VaporShell"]

_STATE_KEY = "vapor.vos.shell.state"
_cjk_ready = False


def _ensure_cjk() -> None:
    global _cjk_ready
    if _cjk_ready:
        return
    _cjk_ready = True
    # 字体已安装或已由后台线程认领时直接跳过，避免在挂载时同步解析字体阻塞首帧。
    try:
        from ..vos_base import cjk as _cjk
        if getattr(_cjk, "_installed", False) or getattr(_cjk, "_claimed", False):
            return
    except Exception:
        pass
    try:
        install_cjk()
    except Exception:
        pass


class VaporShell(Component):
    """OS 外壳：Column[状态栏, 路由内容, 手势条]。"""

    name = "VaporShell"
    props = {
        "status_bar": True,
        "gesture_nav": True,
        "initial_route": "home",
        "routes": {},
        "on_route_change": None,
    }

    @staticmethod
    def setup(props, ctx):
        state = {"route": core.ref(str(props.get("initial_route") or "home")),
                 "navigate": None, "back": None, "navigator": None,
                 "opened": []}
        core.provide(_STATE_KEY, state)
        ctx.on_mounted(lambda: _ensure_cjk())

        def _close_navigator():
            # 页面栈在 build 中创建；卸载时整体关闭，释放全部页面并让
            # Navigator.current 回退，避免导航器残留在全局注册表里。
            nav = state.get("navigator")
            if nav is not None:
                try:
                    nav.close()
                except Exception:
                    _log.debug("关闭导航栈失败", exc_info=True)

        ctx.on_cleanup(_close_navigator)
        return {}

    @staticmethod
    def build(r, props, slots):
        state = core.inject(_STATE_KEY, None) or {
            "route": core.ref(str(props.get("initial_route") or "home")),
            "navigate": None, "back": None, "navigator": None, "opened": [],
        }
        routes = props.get("routes") or {}
        initial = str(props.get("initial_route") or "home")
        if initial not in routes and routes:
            initial = next(iter(routes))

        root = r.element("view", {
            "dir": "column", "w": "100%", "h": "100%",
            "bg": current_theme().role("surface"),
        })
        r.bind_attr(root, "bg", lambda: current_theme().role("surface"))

        if props.get("status_bar", True):
            root.add(_status_bar(r))

        content = r.element("view", {"grow": 1, "w": "100%", "dir": "column",
                                     "clip": True})
        root.add(content)

        # 页面栈：直接复用框架 Navigator（自带转场 + on_show/on_hide/on_result）。
        navigator = Navigator(r, getattr(r, "app", None), content)
        state["navigator"] = navigator

        def _page_cls_for(route):
            entry = routes.get(route)
            return None if entry is None else _resolve_page_cls(entry)

        def open_route(route, page_props=None):
            route = str(route)
            page_cls = _page_cls_for(route)
            if page_cls is None:
                _log.warning("未注册路由: %s", route)
                return None
            page_props = dict(page_props or {})
            page_props.setdefault("on_open", open_route)
            # 最近任务类页面：声明了 on_select 的组件默认把选中项导航过去。
            schema = getattr(page_cls, "props", None) or {}
            if "on_select" in schema:
                page_props.setdefault("on_select", lambda tid: open_route(str(tid)))
            # 锁屏等可解锁页面：解锁后回到初始页（桌面）。
            if "on_unlock" in schema:
                page_props.setdefault("on_unlock", lambda ev=None: go_home())
            state["route"].value = route
            if route not in state["opened"]:
                state["opened"].append(route)
            node = navigator.push(page_cls, page_props, animate=True)
            callback = props.get("on_route_change")
            if callable(callback):
                callback(route)
            return node

        def back():
            if navigator.depth > 1:
                navigator.pop(animate=True)
                return True
            return False

        def go_home():
            # 回到初始页：逐层出栈（保留初始页），一路可见地退回桌面。
            while navigator.depth > 1:
                navigator.pop(animate=False)

        state["navigate"] = open_route
        state["back"] = back
        state["home"] = go_home

        if props.get("gesture_nav", True):
            root.add(_gesture_nav(r, back, go_home, lambda: open_route("recents")))

        # 初始页：无动画入栈；未注册时给出提示而不是空白。
        if _page_cls_for(initial) is not None:
            navigator.push(_page_cls_for(initial),
                           {"on_open": open_route}, animate=False)
            state["route"].value = initial
            state["opened"].append(initial)
        elif routes:
            hint = r.text(f"未注册路由: {initial}")
            r.bind_attr(hint, "color", lambda: current_theme().role("onSurfaceVariant"))
            content.add(hint)

        root.props["_state"] = state
        root.props["_content"] = content
        return [root]


def _resolve_page_cls(entry):
    """把路由条目归一成 Component 类：类直接返回，旧格式包一层一次性组件。"""
    if isinstance(entry, type) and issubclass(entry, Component):
        return entry

    class _LegacyRoute(Component):
        name = "LegacyRoute"
        props = {"on_open": None}

        @staticmethod
        def build(r, props, slots):
            node = _instantiate_route(r, entry, props.get("on_open"))
            return [node] if node is not None else []

    return _LegacyRoute


def _instantiate_route(r, entry, on_open):
    if isinstance(entry, type):
        return entry.instantiate(r, {"on_open": on_open}, {})
    if callable(entry):
        try:
            value = entry({"on_open": on_open})
        except TypeError:
            value = entry()
        if isinstance(value, type):
            return value.instantiate(r, {"on_open": on_open}, {})
        if value is not None:
            return value
    return None


def _status_bar(r):
    if _MdStatusBar is not None:
        try:
            return _MdStatusBar.instantiate(r, {}, {})
        except Exception:
            _log.exception("MdStatusBar 实例化失败，降级为假状态栏")
    bar = r.element("view", {
        "dir": "row", "align": "center", "justify": "space-between",
        "w": "100%", "h": 28, "pad": 12,
    })
    r.bind_attr(bar, "bg", lambda: current_theme().role("surfaceContainer"))
    left = r.text("Vapor OS")
    r.bind_attr(left, "size", lambda: 11)
    r.bind_attr(left, "color", lambda: current_theme().role("onSurfaceVariant"))
    right = r.text("100%")
    r.bind_attr(right, "size", lambda: 11)
    r.bind_attr(right, "color", lambda: current_theme().role("onSurfaceVariant"))
    bar.add(left)
    bar.add(right)
    return bar


def _gesture_nav(r, on_back=None, on_home=None, on_recents=None):
    if _MdGestureNav is not None:
        try:
            return _MdGestureNav.instantiate(r, {
                "on_back": on_back, "on_home": on_home, "on_recents": on_recents,
            }, {})
        except Exception:
            _log.exception("MdGestureNav 实例化失败，降级为假手势条")
    bar = r.element("view", {
        "dir": "row", "align": "center", "justify": "center",
        "w": "100%", "h": 24,
    })
    r.bind_attr(bar, "bg", lambda: current_theme().role("surface"))
    handle = r.element("view", {"w": 108, "h": 4, "radius": 2})
    r.bind_attr(handle, "bg", lambda: current_theme().role("outlineVariant"))
    bar.add(handle)
    return bar
