"""Vapor OS 演示的装配入口（执行文档 1）。

``build_app()`` 是其余文档/脚本唯一入口：按「主题 → 中文 → provider → routes →
Shell → mount」的顺序组装出可运行 App。所有对已落地能力的调用均为只读 import，
本文件不修改任何 ``Vapor/*`` 库文件。
"""

from __future__ import annotations

import logging
import os
import threading

__all__ = ["build_app", "install_all"]

_log = logging.getLogger("vapor.os")

_READY = False


def _env_bool(name: str) -> bool:
    value = os.environ.get(name, "").strip().lower()
    return value in ("1", "true", "yes", "on")


def _env_int(name: str, default=None):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _install_cjk() -> bool:
    """安装中文字体；无字体环境下返回 False，属正常。"""
    try:
        from Vapor.vos_base import cjk

        return bool(cjk.install_cjk())
    except Exception:
        return False


def _install_cjk_async() -> None:
    """后台加载中文字体；首帧先用内置点阵字，切换在帧边界由框架应用。"""
    def worker():
        try:
            from Vapor.vos_base import cjk
            cjk.install_cjk(defer=True)
        except Exception:
            pass

    threading.Thread(target=worker, daemon=True, name="vapor-cjk").start()


def install_all() -> None:
    """注册 md3（24）与 vos（15）全部 provider；进程内幂等。"""
    global _READY
    if _READY:
        return
    from Vapor import md3, vos

    # 拆成 md3 / vos 各自独立：一个失败不影响另一个，且记录异常来源；
    # 只有全部成功才置 _READY，失败时保持 False 允许后续重试。
    ok = True
    for name, fn in (("md3", md3.install), ("vos", vos.install)):
        try:
            fn()
        except Exception:
            _log.exception("provider install 失败: %s", name)
            ok = False
    _READY = ok


def _resolve_theme(seed, dark: bool):
    from Vapor.theme import Theme, baseline_dark, baseline_light, seed_to_scheme

    if seed is None:
        # 未显式指定主色时，回退到系统壁纸取色（Android 宿主写入
        # VAPOR_SYSTEM_SEED）；都没有则 system_seed() 返回 M3 基线紫。
        try:
            from Vapor.theme.dynamic_color import system_seed
            seed = system_seed()
        except Exception:
            seed = None
    if seed is not None:
        value = int(seed, 0) if isinstance(seed, str) else int(seed)
        return seed_to_scheme(value, dark=bool(dark))
    return Theme(baseline_dark() if dark else baseline_light())


def _shell_class(routes: dict, initial_route: str):
    """动态子类化 VaporShell，把 routes 作为 props 默认值注入。

    ``App.mount()`` 固定以空 props 实例化根组件，因此 routes 必须走类默认值。
    """
    from Vapor.vos.shell import VaporShell

    props = dict(VaporShell.props)
    props["routes"] = routes
    props["initial_route"] = initial_route
    # 渲染器只认类自身 __dict__ 里的 build/setup（不向上继承），故显式带上。
    return type("OSShell", (VaporShell,), {
        "name": "OSShell",
        "props": props,
        "build": VaporShell.build,
        "setup": VaporShell.setup,
    })


def _default_routes():
    """延迟导入文档 4 的默认数据；未落地时返回空字典（Shell 显示提示，不崩）。"""
    try:
        from . import data  # type: ignore

        routes = getattr(data, "ROUTES", None) or getattr(data, "routes", None)
        return dict(routes or {})
    except Exception:
        return {}


def build_app(width=None, height=None, *, seed=None, dark=None,
              routes=None, use_native=True):
    """装配并返回已 mount 的 App。"""
    if width is None:
        width = _env_int("VAPOR_OS_W")
    if height is None:
        height = _env_int("VAPOR_OS_H")
    if dark is None:
        dark = _env_bool("VAPOR_OS_DARK")
    if seed is None:
        seed = os.environ.get("VAPOR_OS_SEED", "").strip() or None

    # 1. 主题先行：组件 build 时即从 current_theme() 取色。
    from Vapor.theme import set_theme

    set_theme(_resolve_theme(seed, dark))

    # 2. 中文装配（失败可退回点阵字体）。
    # 中文字体后台加载：不阻塞首帧，壳层 _ensure_cjk 会因 _claimed 直接跳过。
    _install_cjk_async()

    # 3. provider 装配。
    install_all()

    # 4. routes 准备（延迟 import 文档 4）。
    if routes is None:
        routes = _default_routes()
    routes = dict(routes or {})
    initial_route = "home" if not routes or "home" in routes else next(iter(routes))

    # 5. 挂载 Shell（routes 走类默认值注入）。
    shell_cls = _shell_class(routes, initial_route)
    from Vapor.ui import create_app

    app = create_app(
        shell_cls, width=width, height=height,
        use_native=use_native, dirty_rects=True,
    )
    app.mount()
    # 首帧已提交：通知 Java 撤掉启动覆盖层，避免 SurfaceView 挖洞后长时间黑屏。
    try:
        from Vapor import sdk
        sdk.bridge_call("notifyFirstFrame", "()V", ret="v")
    except Exception:
        pass
    _play_boot_animation(app)
    _install_launch_route(app)
    if _env_bool("VAPOR_OS_NOTIFY_DEMO"):
        _send_demo_notification()
    return app


def _play_boot_animation(app) -> None:
    """首帧后的入场：splash 色遮罩 + 居中 logo 淡出，露出桌面。

    Java splash 负责初始化期；这里接管"首帧到桌面"，总时长 < 0.4s。
    遮罩用 paint 回调自绘（opacity 不向子节点级联），弹簧 effects 无过冲。
    """
    renderer = getattr(app, "renderer", None)
    root = getattr(app, "root", None)
    if renderer is None or root is None:
        return
    try:
        shell_view = root.children[0]
        from Vapor.ui.dirty import ledger
    except Exception:
        return
    overlay = renderer.element("view", {
        "absolute": True, "x": 0, "y": 0, "w": "100%", "h": "100%",
    })
    # 与 Android splash 背景/品牌圆同色，保证 Java→Python 交接无跳色。
    splash = 0x0B0E13
    logo = 0xD0BCFF
    state = {"alpha": 1.0}

    def paint(canvas, box):
        if box.w <= 0 or box.h <= 0:
            return
        a = max(0.0, min(1.0, state["alpha"]))
        if a <= 0.0:
            return
        alpha = int(round(a * 255))
        canvas.fill_rect(box.x, box.y, box.w, box.h, (splash & 0xFFFFFF) | (alpha << 24))
        side = int(min(box.w, box.h) * 0.22)
        if side >= 2:
            canvas.disc(int(box.x + box.w / 2), int(box.y + box.h / 2),
                        side // 2, (logo & 0xFFFFFF) | (alpha << 24))

    overlay.props["paint"] = paint
    try:
        shell_view.add(overlay)
    except Exception:
        return

    def frame(t):
        state["alpha"] = 1.0 - t
        ledger.mark_full()

    def done():
        state["alpha"] = 0.0
        try:
            overlay.remove()
        except Exception:
            try:
                overlay.dispose()
            except Exception:
                pass
        ledger.mark_full()

    app.spring(0.36, frame, on_done=done, kind="effects")


def _install_launch_route(app) -> None:
    """挂一个低频 tick：把通知点击带来的 route 交给 Shell 导航。"""
    try:
        from Vapor import sdk
    except Exception:
        return
    if not sdk.available():
        return
    state = None
    try:
        # Shell 把 _state 挂在根视图节点上（组件节点的第一个子节点）。
        view = app.root.children[0] if app.root is not None and app.root.children else None
        state = view.props.get("_state") if view is not None else None
    except Exception:
        state = None
    navigate = (state or {}).get("navigate")
    if not callable(navigate):
        return
    last = {"t": 0.0}

    def poll(now):
        if now - last["t"] < 0.5:
            return
        last["t"] = now
        route = sdk.launch_route()
        if route:
            navigate(route)

    app.on_tick(poll)


def _send_demo_notification() -> None:
    """可选演示：发一条点击后直达计算器页的通知（默认不发）。"""
    try:
        from Vapor import sdk
        sdk.Notifications.notify("Vapor OS", "点击打开计算器", 1, route="calculator")
    except Exception:
        pass
