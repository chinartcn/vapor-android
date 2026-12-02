"""App：挂载、帧循环、事件分发与动画。"""

from __future__ import annotations

import time

from .. import _native, core
from .base import _FRAGMENT
from .canvas import Surface
from .colors import color
from .dirty import ledger
from .input import Event, PointerRouter
from .layout import layout
from .navigation import Navigator, _resolve_navigator, close_app_navigators
from .paint import _paint_node
from .renderer import Renderer, _warn, flush_dirty, has_pending_dirty
from .text import apply_pending_font

__all__ = ["App", "on_tick", "off_tick", "persistent_tick",
           "cancel_persistent_tick", "create_app", "mount"]


class App:
    """应用外壳：挂载、布局、绘制、事件、动画、帧循环。"""

    def __init__(self, root, width=None, height=None, background="#0B0E13",
                 surface=None, fps=60, registry=None, use_native=True,
                 dirty_rects=True):
        self.root_component = root
        self.width = width
        self.height = height
        self.background = background
        # 脏区总开关：默认开启，静止界面不重绘、只上传变化区域。
        # 个别全屏动画页可显式传 dirty_rects=False 回退旧的全帧路径。
        self.dirty_rects = bool(dirty_rects)
        self.fps = fps
        self.surface = surface
        # 内建预设组件（Card / Fab / Chip / Dialog ...）在创建 App 时注册。
        # 放到这里而不是 ui/__init__，避免 ui 包本体静态依赖 presets。
        try:
            from .. import presets as _presets  # noqa: F401
        except Exception as _exc:  # 预设出问题不应该拖垮整个 UI 框架
            _warn(f"预设组件加载失败: {_exc}")
        self.renderer = Renderer(registry)
        self.root = None
        self.pointer = PointerRouter(self)
        self._last_now = time.monotonic()
        self._last_ts = None
        self._running = False
        self._handlers = {}
        self._animations = []
        self._tick_hooks = []
        self._dirty = True
        # Predictive Back 边缘拖拽状态（见 feed / _handle_back_gesture）。
        self._back_gesture = None
        self.back_edge = 24.0        # 左边缘触发区宽度（逻辑像素）
        self.back_commit = 0.35      # 越过该比例松手即返回

    # ---- 生命周期 ----

    def mount(self):
        _t0 = time.monotonic()
        if self.surface is None:
            self.surface = Surface(self.width, self.height)
        self.width, self.height = self.surface.width, self.surface.height
        # 账本是进程级单例：新 App 挂载时清掉上一个 App 的残留状态，
        # 并强制首帧全帧绘制（尺寸相同不会再触发 set_canvas 的 full）。
        ledger.set_canvas(self.width, self.height)
        ledger.begin_frame()
        ledger.mark_full()
        self.registry_component(self.root_component)
        self.renderer.app = self
        self.root = self.root_component.instantiate(self.renderer, {}, {})
        self.root.key = "root"
        core.flush_jobs()
        self.tick()
        print(f"[vapor] mount 首帧用时 {(time.monotonic() - _t0)*1000:.0f}ms", flush=True)
        return self

    def registry_component(self, comp):
        name = getattr(comp, "name", "") or comp.__name__
        self.renderer.registry[name] = comp
        return name

    def unmount(self):
        self._running = False
        if self.root is not None:
            self.root.dispose()
            self.root = None
        close_app_navigators(self)  # current 回退到上一层栈

    # ---- 帧 ----

    def tick(self, now=None):
        now = time.monotonic() if now is None else now
        if self.dirty_rects and self.width and self.height:
            ledger.set_canvas(self.width, self.height)
            ledger.begin_frame()
        try:
            core.flush_jobs()
        except Exception as exc:
            _warn(f"flush_jobs 失败: {exc}")
        # 先落地后台结果（主线程执行 then，可安全写 ref），再 flush 让写入的
        # ref 在本帧触发 watch/effect 与重绘，避免延迟一帧才显示。
        core.drain_main_queue()
        try:
            core.flush_jobs()
        except Exception as exc:
            _warn(f"flush_jobs 失败: {exc}")
        self.pointer.update(now)
        self._run_animations(now)
        for hook in list(self._tick_hooks):
            try:
                hook(now)
            except Exception as exc:
                _warn(f"on_tick 回调失败: {exc}")
        try:
            if self.root is not None:
                # effect 可能在帧外同步执行，先落账再布局（begin_frame 已清空过）。
                flush_dirty()
                _tl = time.monotonic()
                layout(self.root, 0, 0, self.width, self.height)
                self._t_layout = time.monotonic() - _tl
                canvas = self.surface.canvas()
                bg = color(self.background)
                rects = ledger.rects() if self.dirty_rects else None
                _tp = time.monotonic()
                if self.dirty_rects and not ledger.is_full and not rects:
                    # 本帧没有任何变化：不重绘、不上传（present([]) 会被当作全帧）。
                    pass
                else:
                    if rects is None or ledger.is_full:
                        # 全帧：清屏后整树重绘（首帧 / resize / clear 请求）。
                        canvas.clear(bg)
                    else:
                        # 局部：只把脏矩形重填背景擦除旧内容，随后整树重绘恢复
                        # 其中未变化的像素；最后仅上传这些脏矩形。
                        for x, y, w, h in rects:
                            canvas.fill_rect(x, y, w, h, bg)
                    _paint_node(canvas, self.root)
                    self._t_paint = time.monotonic() - _tp
                    _tq = time.monotonic()
                    self.surface.present(rects)
                    self._t_present = time.monotonic() - _tq
        finally:
            if self.dirty_rects:
                ledger.end_frame()
        self._dirty = False
        return self

    def run(self):
        self._running = True
        frame = 1.0 / max(1, self.fps)
        # 帧耗时统计：每 ~2s 打一行，便于在真机日志里确认是否还在满帧重绘。
        stat_t0 = time.monotonic()
        stat_frames = 0
        stat_renders = 0
        stat_ms = 0.0
        stat_layout = stat_paint = stat_present = 0.0
        try:
            while self._running:
                start = time.monotonic()
                # 帧边界应用后台加载完成的字体切换，并触发一次重绘。
                if apply_pending_font():
                    self._dirty = True
                self._poll_events()
                # 空闲跳过：本帧只有确实存在变化（输入 / 动画 / 惯性 / 响应式任务 /
                # 主动请求重绘）时才全树 layout + 重绘 + 上传。否则只跑一次空的任务
                # 队列。低端机上这一步能把空闲 CPU 从「每帧全屏重绘」降到接近 0，
                # 输入线程不再被渲染线程饿死，点击响应随之上来。
                needs = (
                    self._dirty
                    or bool(self._animations)
                    or self.pointer.state is not None
                    or self.pointer.fling is not None
                    or core.has_pending_jobs()
                    or core.has_pending_async()
                    or has_pending_dirty()
                )
                if needs:
                    t_render = time.monotonic()
                    try:
                        self.tick(start)
                    except Exception as exc:
                        # 顶层兜底：单帧异常不能让渲染循环退出（画面冻结）。
                        _warn(f"帧渲染异常: {exc}")
                    stat_ms += (time.monotonic() - t_render) * 1000.0
                    stat_layout += getattr(self, "_t_layout", 0.0) * 1000.0
                    stat_paint += getattr(self, "_t_paint", 0.0) * 1000.0
                    stat_present += getattr(self, "_t_present", 0.0) * 1000.0
                    stat_renders += 1
                else:
                    try:
                        core.drain_main_queue()
                        core.flush_jobs()
                    except Exception as exc:
                        _warn(f"flush_jobs 失败: {exc}")
                stat_frames += 1
                now = time.monotonic()
                if now - stat_t0 >= 2.0:
                    n = stat_renders or 1
                    print(f"[vapor] frames={stat_frames} rendered={stat_renders} "
                          f"avgRender={stat_ms / n:.1f}ms layout={stat_layout / n:.1f}ms "
                          f"paint={stat_paint / n:.1f}ms present={stat_present / n:.1f}ms",
                          flush=True)
                    stat_t0, stat_frames, stat_renders, stat_ms = now, 0, 0, 0.0
                    stat_layout = stat_paint = stat_present = 0.0
                elapsed = time.monotonic() - start
                # 只在明显快于目标帧间隔时才 sleep；渲染线程已与 vsync 对齐，
                # 避免 Python 侧固定 sleep 与 eglSwapInterval 双重等待引入抖动。
                if elapsed < frame * 0.8:
                    time.sleep(frame - elapsed)
        finally:
            self._running = False
        return self

    def stop(self):
        self._running = False

    def _poll_events(self):
        """把 rust.Vapor 的事件队列翻译成手势层事件（用 poll_touch 拿归一化数据）。

        返回本帧处理的事件数；有事件就标记需要重绘（帧循环据此唤醒渲染）。
        """
        count = 0
        try:
            while True:
                ev = _native.poll_touch()
                if ev is None:
                    break
                count += 1
                self._dirty = True
                now = self._event_time(ev.timestamp_ms)
                if ev.kind == "key":
                    if ev.action == 0:
                        self.feed_key(ev.keycode)
                    continue
                if ev.kind == "wheel":
                    self.feed_wheel(ev.x, ev.y, now=now)
                    continue
                multi = ev.pointer_count > 1
                self.feed(
                    ev.kind, ev.x, ev.y,
                    pointer=ev.pointer_id,
                    count=ev.pointer_count,
                    now=now,
                    x2=ev.x2 if multi else None,
                    y2=ev.y2 if multi else None,
                )
        except Exception:
            pass
        return count

    # ---- 手势 / 按键入口（原生事件、测试、桌面模拟都走这里） ----

    def _event_time(self, ts):
        """把事件时间戳（wall clock ms）换算到单调时间轴。

        事件自带时间戳用于保留同一帧内多个事件的真实间隔（速度 / 双击判定依赖它），
        因此不能扔掉；但它必须与帧循环的 time.monotonic() 同步流逝 —— 否则长按判定
        `now - t0` 会把「空闲时长」误算成「按压时长」，导致点击被误判成长按而吞掉。
        """
        if not ts:
            return time.monotonic()
        if self._last_ts is not None:
            delta = (ts - self._last_ts) / 1000.0
            if delta < 0.0 or delta > 30.0:
                # 时钟回跳(NTP 校正) 或设备休眠唤醒：wall clock 与 monotonic
                # 相位已漂移，重新对齐到帧轴，避免两轴脱节。
                self._last_now = time.monotonic()
            else:
                # 正常流逝（哪怕空闲几分钟）必须如实累加，绝不截断上限。
                self._last_now = self._last_now + delta
        else:
            self._last_now = time.monotonic()
        self._last_ts = ts
        return self._last_now

    def feed(self, kind, x, y, pointer=0, now=None, x2=None, y2=None, count=1):
        """手工投递一个指针事件：kind = down / pointerdown / move / up / pointerup / cancel。"""
        if self._handle_back_gesture(kind, x, y, pointer, count):
            return
        self.pointer.handle(kind, x, y, pointer=pointer, count=count, now=now, x2=x2, y2=y2)

    # ---- Predictive Back 边缘手势 ----

    def _haptic(self, ms=12):
        """临界点轻震一次；无 JNI / 桌面环境静默跳过。"""
        try:
            from ..sdk import Vibrator
            Vibrator.vibrate(ms)
        except Exception:
            pass

    def _handle_back_gesture(self, kind, x, y, pointer, count):
        """左边缘横拖预览上一屏：过临界返回，未过簧回。

        返回 True 表示本事件已被手势吃掉，不再下发给指针状态机。
        """
        g = self._back_gesture
        if count > 1:
            # 多指介入：放弃预览并回弹。
            if g is not None:
                g["nav"].cancel_back()
                self._back_gesture = None
            return False
        if kind == "down":
            if g is not None or x > self.back_edge:
                return False
            nav = _resolve_navigator(self)
            if nav is None or nav.depth <= 1:
                return False
            self._back_gesture = {
                "nav": nav, "sx": x, "sy": y, "progress": 0.0,
                "active": False, "vibrated": False,
            }
            return True
        if g is None:
            return False
        if kind == "move":
            dx = x - g["sx"]
            if not g["active"]:
                # 横向位移超过阈值且主导方向为水平才进入预览，避免吃掉纵向滚动。
                if abs(dx) > 8 and abs(dx) > abs(y - g["sy"]):
                    g["active"] = True
                else:
                    return False
            if g["active"]:
                width = float(self.width or 360)
                progress = max(0.0, dx) / max(1.0, width)
                g["progress"] = min(1.0, progress)
                g["nav"].begin_back_preview(g["progress"])
                if not g["vibrated"] and g["progress"] >= self.back_commit:
                    g["vibrated"] = True          # 越过临界点触发一次触觉
                    self._haptic()
                return True
            return False
        if kind in ("up", "cancel"):
            active = g["active"]
            nav = g["nav"]
            progress = g["progress"]
            self._back_gesture = None
            if not active:
                return False
            if kind == "cancel" or progress < self.back_commit:
                nav.cancel_back()
            else:
                if not g["vibrated"]:
                    self._haptic()
                nav.commit_back()
            return True
        return False

    def feed_wheel(self, dx, dy, now=None):
        """手工投递滚轮事件（Android 的 ACTION_SCROLL / 桌面鼠标滚轮）。"""
        return self.pointer.handle_wheel(dx, dy, now=now)

    def feed_key(self, keycode):
        """投递按键：4 = 返回（Android BACK），27 = ESC（桌面）。"""
        if keycode in (4, 27):
            self.handle_back()

    def handle_back(self):
        """返回键：先让页面栈出栈，再交给 app.on("back") 的处理器。"""
        nav = _resolve_navigator(self)
        if nav is not None and nav.depth > 1:
            nav.pop()  # 与 go_back 同一路径：触发 on_hide / on_show / on_result
            return True
        for fn in list(self._handlers.get("back", [])):
            try:
                if fn() is not False:
                    return True
            except Exception as exc:
                _warn(f"back 处理器失败: {exc}")
        # Android 上 Java 会吞掉 BACK 交给 Python；没有页面可弹 / 没有处理器时
        # 由这里结束 Activity，避免返回键失效。
        _finish_activity()
        return False

    # ---- 事件分发 ----

    def hit_test(self, x, y):
        path = []

        def walk(node):
            if (not node.visible
                    or node.props.get("visible") is False
                    or node.props.get("display") == "none"):
                return False
            box = node.box
            if node.clip and not box.contains(x, y):
                return False
            if node.tag == _FRAGMENT:
                # 与普通节点一致：后渲染（视觉在上层）的子树优先命中，
                # 否则覆盖层（Dialog/Snackbar）会被下层内容抢先命中而穿透。
                for child in reversed(node.children):
                    if walk(child):
                        path.append(node)
                        return True
                return False
            if not box.contains(x, y):
                return False
            for child in reversed(node.children):
                if walk(child):
                    path.append(node)
                    return True
            path.append(node)
            return True

        if self.root is not None:
            walk(self.root)
        return path

    def dispatch(self, event_type, x, y, raw=None, dx=0.0, dy=0.0, pointer=0, path=None,
                 scale=1.0, axis=None):
        if path is None:
            path = self.hit_test(x, y)
        if not path:
            return None
        ev = Event(event_type, x, y, raw, dx, dy, pointer, scale, axis)
        for node in path:
            handlers = node.events.get(event_type)
            if not handlers:
                continue
            ev.target = node
            for provider, modifiers in list(handlers):
                try:
                    handler = provider()
                except Exception as exc:
                    _warn(f"事件处理器构建失败: {exc}")
                    continue
                if not callable(handler):
                    continue
                try:
                    handler(ev)
                except Exception as exc:
                    _warn(f"事件处理器异常: {exc}")
                if "once" in modifiers:
                    try:
                        handlers.remove((provider, modifiers))
                    except ValueError:
                        pass
                if ev.stopped or "stop" in modifiers:
                    return ev
        return ev

    # ---- 动画 ----

    def animate(self, duration, on_frame, easing=None, on_done=None):
        """注册一个时长动画；on_frame(t) 的 t 从 0 到 1。"""
        if easing is None:
            def easing(t):
                return 1 - (1 - t) * (1 - t) ** 2 if t < 1 else 1.0

        anim = {
            "start": time.monotonic(),
            "duration": max(0.001, float(duration)),
            "on_frame": on_frame,
            "easing": easing,
            "on_done": on_done,
        }
        self._animations.append(anim)
        try:
            on_frame(easing(0.0))
        except Exception as exc:
            _warn(f"动画首帧失败: {exc}")
        return anim

    def spring(self, duration, on_frame, on_done=None, kind="spatial"):
        """弹簧动效便捷入口：复用 motion.spring 的 Expressive 令牌。

        kind="spatial" 用于位置/尺寸/形状（可轻微回弹）；"effects" 用于颜色/
        透明度（阻尼 1.0 不过冲，避免闪烁）。任何异常退回默认 ease。
        """
        easing = None
        try:
            from . import motion as _motion
            easing = _motion.spring("expressive", "default", kind)
        except Exception as exc:
            _warn(f"spring easing 生成失败: {exc}")
        return self.animate(duration, on_frame, easing=easing, on_done=on_done)

    def _run_animations(self, now):
        if not self._animations:
            return
        alive = []
        for anim in self._animations:
            t = (now - anim["start"]) / anim["duration"]
            t = max(0.0, min(1.0, t))
            try:
                anim["on_frame"](anim["easing"](t))
            except Exception as exc:
                _warn(f"动画帧失败: {exc}")
            if t >= 1.0:
                if anim["on_done"]:
                    try:
                        anim["on_done"]()
                    except Exception as exc:
                        _warn(f"动画结束回调失败: {exc}")
            else:
                alive.append(anim)
        if self.dirty_rects and alive and not ledger.is_full and not ledger.rects():
            # 安全网：动画帧未登记任何脏区时退回全帧，避免动画期间画面不更新。
            ledger.mark_full()
        self._animations = alive

    def on_tick(self, fn):
        self._tick_hooks.append(fn)
        return fn

    def off_tick(self, fn):
        """注销逐帧回调；不存在时静默忽略（重复清理安全）。"""
        try:
            self._tick_hooks.remove(fn)
        except ValueError:
            pass

    def on(self, event, fn):
        self._handlers.setdefault(event, []).append(fn)
        return fn


def on_tick(fn):
    """模块级快捷方式：等价于 app.on_tick，需要先在当前 App 上注册。"""
    app = App.current
    if app is None:
        raise RuntimeError("on_tick 只能在 App 挂载后使用")
    return app.on_tick(fn)


def off_tick(fn):
    """模块级快捷方式：等价于 app.off_tick。"""
    app = App.current
    if app is None:
        return
    app.off_tick(fn)


_persistent_ticks = {}  # name -> (app, fn)


def persistent_tick(name: str, fn):
    """注册常驻到 App 的 tick，不随任何页面组件销毁而注销。

    后台状态是模块级的，轮询就不该绑在页面生命周期上（切页后仍要跑）。
    同名重复注册对同一 (app, fn) 幂等；App 重建时自动把旧 hook 迁到新 App。
    """
    app = App.current
    if app is None:
        return None
    old = _persistent_ticks.get(name)
    if old is not None:
        old_app, old_fn = old
        if old_app is app and old_fn is fn:
            return fn
        try:
            old_app.off_tick(old_fn)
        except Exception:
            pass
    app.on_tick(fn)
    _persistent_ticks[name] = (app, fn)
    return fn


def cancel_persistent_tick(name: str):
    """显式注销常驻 tick（一般只在 reset/卸载时用）。"""
    old = _persistent_ticks.pop(name, None)
    if old is not None:
        try:
            old[0].off_tick(old[1])
        except Exception:
            pass


def _finish_activity():
    """Android 宿主：结束当前 Activity（桌面/无原生环境静默忽略）。"""
    try:
        act = _native.activity()
        if not act:
            return
        jni = _native.jni()
        if jni is None:
            return
        jni.call(int(act), "finish", "()V", [])
    except Exception:
        pass


App.current = None


def create_app(root, width=None, height=None, **kwargs) -> App:
    app = App(root, width=width, height=height, **kwargs)
    App.current = app
    return app


def mount(root, width=None, height=None, **kwargs) -> App:
    return create_app(root, width=width, height=height, **kwargs).mount()


def _later(fn):
    """兼容别名：与 core.next_tick 相同。"""
    return core.next_tick(fn)
