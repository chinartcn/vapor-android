"""Vapor OS 内置应用：设置 / 时钟 / 相册 / 计算器。

四个应用都是复杂 UI SDK 验证场景：数据由 props 注入、交互走回调，
颜色全部来自 ``current_theme()``，中文排版走 ``vos_base.type_style``。
"""

from __future__ import annotations

import json

from .. import core
from ..ui import Component
from ..ui.renderer import queue_dirty
from ..ui.states import attach_ripple
from ..theme import current_theme
from ..theme.tokens import get_spacing, shape_for, type_for
from ..md3._common import paint_ripple, paint_state_layer, pressable, theme_color
from ..vos_base.cjk import type_style
from ..vos_base.shape_morph import MorphSpec, ShapeMorph

__all__ = [
    "MdSettingsApp",
    "MdClockApp",
    "MdGalleryApp",
    "MdCalculatorApp",
    "MdNotesApp",
    "MdMessagesApp",
    "MdMessageDetailApp",
    "MdHealthApp",
    "MdCalendarApp",
    "MdMusicApp",
    "COMPONENTS",
    "manifest",
    "register",
]

_SETTINGS_KEY = "vapor.vos.apps.settings"
_CLOCK_KEY = "vapor.vos.apps.clock"
_GALLERY_KEY = "vapor.vos.apps.gallery"
_CALC_KEY = "vapor.vos.apps.calculator"
_NOTES_KEY = "vapor.vos.apps.notes"
_HEALTH_KEY = "vapor.vos.apps.health"
_CALENDAR_KEY = "vapor.vos.apps.calendar"

_NOTES_PREF = "vapor_notes"


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

def _label(r, getter, style="bodyMedium", role="onSurface"):
    node = r.text("")
    r.bind_text(node, getter)
    spec = type_style(style, lang="zh")
    node.props["size"] = spec["fontSize"]
    r.bind_attr(node, "color", lambda: theme_color(role))
    return node


def _section(r, title):
    node = _label(r, lambda: title, "titleSmall", "primary")
    node.props["pad"] = [16, 12, 16, 4]
    return node


def _app_root(r, **props):
    root = r.element("view", {"dir": "column", "w": "100%", "h": "100%", **props})
    r.bind_attr(root, "bg", lambda: theme_color("surface"))
    return root


def _top_bar(r, title, variant="small"):
    return r.component_node("MdTopAppBar", {"title": title, "variant": variant}, {})


def _scroll(r, content, props=None):
    merged = {"w": "100%", "h": "100%"}
    merged.update(props or {})
    return r.component_node("Scroll", merged, {"default": _NodeSlot(content)})


class _NodeSlot:
    """把已构建的 Node 包成 Renderer.slot 需要的 build(frag) 协议。"""

    def __init__(self, node):
        self.node = node

    def build(self, frag):
        frag.add(self.node)


def _state_or(key):
    return core.inject(key, None) or {}


# ---------------------------------------------------------------------------
# 设置
# ---------------------------------------------------------------------------

class MdSettingsApp(Component):
    """设置：分组列表 + 开关/滑杆，主题色实时联动。"""

    name = "MdSettingsApp"
    props = {"on_open": None}

    @staticmethod
    def setup(props, ctx):
        state = {
            "wifi": core.ref(True),
            "bluetooth": core.ref(False),
            "notifications": core.ref(True),
            "brightness": core.ref(0.6),
        }
        core.provide(_SETTINGS_KEY, state)
        return {}

    @staticmethod
    def build(r, props, slots):
        state = _state_or(_SETTINGS_KEY)
        root = _app_root(r)
        root.add(_top_bar(r, "设置", "large"))

        content = r.element("view", {"dir": "column", "w": "100%", "gap": 2})
        content.add(_section(r, "网络与连接"))

        def switch_row(label, key):
            row = r.element("view", {
                "dir": "row", "align": "center", "justify": "space-between",
                "w": "100%", "h": 56, "pad": [16, 0],
            })
            row.add(_label(r, lambda: label, "bodyLarge"))
            node = r.component_node("MdSwitch", {
                "checked": state[key].value,
                "label": "",
                "on_change": lambda value, k=key: _set_ref(state[k], value),
            }, {})
            r.bind_attr(node, "checked", lambda k=key: state[k].value)
            row.add(node)
            return row

        content.add(switch_row("Wi-Fi", "wifi"))
        content.add(switch_row("蓝牙", "bluetooth"))
        content.add(switch_row("通知", "notifications"))

        content.add(_section(r, "显示"))
        bright_row = r.element("view", {"dir": "column", "w": "100%", "pad": [16, 8]})
        bright_row.add(_label(r, lambda: "亮度", "bodyLarge"))
        slider = r.component_node("MdSlider", {
            "value": state["brightness"].value,
            "min": 0.0, "max": 1.0, "step": 0.1,
            "label": "亮度",
            "on_change": lambda value: _set_ref(state["brightness"], value),
        }, {})
        r.bind_attr(slider, "value", lambda: state["brightness"].value)
        bright_row.add(slider)
        content.add(bright_row)

        accent = r.element("view", {"w": 64, "h": 8, "radius": 4, "margin": [16, 8]})
        r.bind_attr(accent, "bg", lambda: theme_color("primary"))
        content.add(accent)
        root.props["_accent"] = accent

        # ---- 个性化：壁纸入口 ----
        content.add(_section(r, "个性化"))
        wall_row = r.element("view", {
            "dir": "row", "align": "center", "justify": "space-between",
            "w": "100%", "h": 56, "pad": [16, 0],
        })
        wall_row.add(_label(r, lambda: "壁纸", "bodyLarge"))
        wall_row.add(_label(r, lambda: "›", "titleMedium", "onSurfaceVariant"))
        r.on(wall_row, "click",
             lambda ev: (props.get("on_open") or (lambda x: None))("wallpaper"))
        content.add(wall_row)

        root.add(_scroll(r, content))
        return [root]


def _set_ref(ref, value):
    ref.value = value


def _cell_side(cell):
    box = getattr(cell, "box", None)
    if box is not None and box.w > 0 and box.h > 0:
        return min(box.w, box.h)
    return 96.0


# ---------------------------------------------------------------------------
# 时钟
# ---------------------------------------------------------------------------

class MdClockApp(Component):
    """时钟：标签页切换，世界时钟用中文强调字阶大字。"""

    name = "MdClockApp"
    props = {"on_open": None}

    @staticmethod
    def setup(props, ctx):
        state = {"tab": core.ref(0), "alarm": core.ref(True)}
        core.provide(_CLOCK_KEY, state)
        return {}

    @staticmethod
    def build(r, props, slots):
        state = _state_or(_CLOCK_KEY)
        root = _app_root(r)
        root.add(_top_bar(r, "时钟", "small"))

        tabs = r.component_node("MdTabs", {
            "tabs": [
                {"label": "世界时钟", "value": 0},
                {"label": "闹钟", "value": 1},
                {"label": "计时器", "value": 2},
            ],
            "active": state["tab"].value,
            "on_change": lambda value: _set_ref(state["tab"], value),
        }, {})
        r.bind_attr(tabs, "active", lambda: state["tab"].value)
        root.add(tabs)

        style = type_style("displaySmall", emphasized=True, lang="zh")

        world = r.element("view", {"dir": "column", "align": "center", "gap": 8,
                                   "pad": [16, 32]})
        clock = _label(r, lambda: "10:24", "displaySmall", "primary")
        clock.props["size"] = style["fontSize"]
        clock.props["weight"] = style["fontWeight"]
        world.add(clock)
        world.add(_label(r, lambda: "北京 · 周四", "bodyMedium", "onSurfaceVariant"))
        root.props["_clock_style"] = dict(style)

        alarms = r.element("view", {"dir": "column", "w": "100%", "gap": 12,
                                    "pad": 16})
        alarms.add(_label(r, lambda: "07:30", "headlineMedium", "onSurface"))
        alarm_row = r.element("view", {
            "dir": "row", "align": "center", "justify": "space-between",
            "w": "100%", "h": 56,
        })
        alarm_row.add(_label(r, lambda: "工作日闹钟", "bodyLarge"))
        alarm_switch = r.component_node("MdSwitch", {
            "checked": state["alarm"].value,
            "label": "",
            "on_change": lambda value: _set_ref(state["alarm"], value),
        }, {})
        r.bind_attr(alarm_switch, "checked", lambda: state["alarm"].value)
        alarm_row.add(alarm_switch)
        alarms.add(alarm_row)

        timer = r.element("view", {"dir": "column", "align": "center", "gap": 16,
                                   "pad": 24})
        timer.add(_label(r, lambda: "00:09:41", "displayMedium", "onSurface"))
        progress = r.component_node("MdProgressIndicator", {
            "kind": "circular", "determinate": True, "value": 0.42, "size": 96,
        }, {})
        timer.add(progress)

        for index, page in ((0, world), (1, alarms), (2, timer)):
            r.bind_show(page, lambda i=index: state["tab"].value == i)
            root.add(page)

        return [root]


# ---------------------------------------------------------------------------
# 相册
# ---------------------------------------------------------------------------

class MdGalleryApp(Component):
    """相册：3 列网格 + ShapeMorph 选中反馈，局部脏区刷新。"""

    name = "MdGalleryApp"
    props = {"on_open": None}

    @staticmethod
    def setup(props, ctx):
        state = {"selected": core.ref(None), "photo": core.ref(None)}
        core.provide(_GALLERY_KEY, state)

        def _poll_photo(now):
            try:
                from ..sdk import MediaBridge
                data = MediaBridge.consume_photo()
            except Exception:
                return
            parsed = MediaBridge.split_image(data) if data else None
            if parsed is not None:
                w, h, px = parsed
                state["photo"].value = (px, w, h)

        try:
            from ..ui.app import on_tick, off_tick
            on_tick(_poll_photo)
            ctx.on_cleanup(lambda: off_tick(_poll_photo))
        except Exception:
            pass
        return {}

    @staticmethod
    def build(r, props, slots):
        state = _state_or(_GALLERY_KEY)
        root = _app_root(r)
        root.add(_top_bar(r, "相册", "small"))

        grid = r.element("view", {"dir": "column", "w": "100%", "pad": 8, "gap": 8})
        cells = []

        # ---- 拍照入口：拍到的照片直接铺在这一格 ----
        cam = r.element("view", {
            "w": "100%", "h": 96, "radius": 8,
            "bg": theme_color("surfaceContainerHigh"),
            "dir": "row", "align": "center", "justify": "center",
        })
        cam_label = _label(r, lambda: "拍照", "titleMedium", "onSurfaceVariant")
        cam.add(cam_label)

        def paint_cam(canvas, box):
            img = state["photo"].value
            if not img or not hasattr(canvas, "blit") or box.w <= 0 or box.h <= 0:
                return
            try:
                rgba, sw, sh = img
                if sw <= 0 or sh <= 0:
                    return
                scale = max(box.w / sw, box.h / sh)
                dw, dh = int(sw * scale), int(sh * scale)
                try:
                    canvas.blit(rgba, sw, sh,
                                int(box.x - (dw - box.w) / 2),
                                int(box.y - (dh - box.h) / 2), dw, dh)
                except TypeError:
                    canvas.blit(rgba, sw, sh, int(box.x), int(box.y))
            except Exception:
                pass

        cam.props["paint"] = paint_cam
        r.bind_show(cam_label, lambda: state["photo"].value is None)

        def _take(ev=None):
            try:
                from ..sdk import MediaBridge
                MediaBridge.take_photo()
            except Exception:
                pass

        r.on(cam, "click", _take)
        grid.add(cam)

        def select(index):
            previous = state["selected"].value
            state["selected"].value = index
            for position, cell in enumerate(cells):
                morph = cell.extra.get("shape_morph")
                if morph is None:
                    continue
                if position == index:
                    morph.press()
                elif position == previous:
                    morph.release()
                if position not in (index, previous):
                    continue
                box = cell.box
                if box.w > 0 and box.h > 0:
                    queue_dirty(box.x, box.y, box.w, box.h)

        for row_index in range(3):
            row = r.element("view", {"dir": "row", "w": "100%", "gap": 8})
            for column in range(3):
                index = row_index * 3 + column
                cell = r.element("view", {
                    "grow": 1, "h": 96, "radius": 8,
                    "bg": theme_color("surfaceContainerHigh"),
                })
                r.bind_attr(cell, "bg", lambda i=index: theme_color(
                    "primaryContainer" if state["selected"].value == i
                    else "surfaceContainerHigh"))
                morph = ShapeMorph(MorphSpec("small", "largeIncreased", "fast"))
                cell.extra["shape_morph"] = morph
                r.bind_attr(cell, "radius", lambda c=cell: c.extra["shape_morph"].radius(
                    _cell_side(c)))

                def on_click(ev, i=index):
                    select(i)

                r.on(cell, "click", lambda handler=on_click: handler)
                cells.append(cell)
                row.add(cell)
            grid.add(row)

        root.add(grid)
        root.props["_cells"] = cells
        root.props["_grid"] = grid
        return [root]


# ---------------------------------------------------------------------------
# 计算器
# ---------------------------------------------------------------------------

_KEYS = [
    ["C", "±", "%", "÷"],
    ["7", "8", "9", "×"],
    ["4", "5", "6", "−"],
    ["1", "2", "3", "+"],
    ["0", ".", "="],
]
_OPERATORS = {"÷": "/", "×": "*", "−": "-", "+": "+"}
_KEY_FUNCS = frozenset(("C", "±", "%"))
# 键高由字阶行高 + 上下内边距推导，不写死像素。
_KEY_HEIGHT = float(type_for("headlineSmall")["lineHeight"] + get_spacing("xl"))


def _key_roles(key):
    """返回键位的 (容器角色, 内容角色)。"""
    if key == "=":
        return "tertiary", "onTertiary"
    if key in _OPERATORS:
        return "primaryContainer", "onPrimaryContainer"
    if key in _KEY_FUNCS:
        return "surfaceContainerHighest", "onSurfaceVariant"
    return "secondaryContainer", "onSecondaryContainer"


def _key_type(key):
    if key == "=" or key in _OPERATORS:
        return "headlineSmall"
    if key in _KEY_FUNCS:
        return "titleMedium"
    return "titleLarge"


def _key_radius(key, side):
    """数字/功能键正圆；运算符小圆角；等号 hero 大圆角。"""
    if key in _OPERATORS:
        return min(float(shape_for("card", "pressed", side)), side / 2.0)
    if key == "=":
        return min(float(shape_for("dialog", "rest", side)), side / 2.0)
    return side / 2.0


def _key_morph_spec(key):
    """方角键（运算符/等号）的按压形变规格；数字键保持正圆不形变。"""
    if key in _OPERATORS:
        return MorphSpec("largeIncreased", "extraExtraLarge", "fast")
    if key == "=":
        return MorphSpec("extraLarge", "extraExtraLarge", "fast")
    return None


def _vibrate_tap(ms=8):
    try:
        from ..sdk import Vibrator
        Vibrator.vibrate(ms)
    except Exception:
        pass


def _queue_node(node):
    box = getattr(node, "box", None)
    if box is not None and box.w > 0 and box.h > 0:
        queue_dirty(box.x, box.y, box.w, box.h)


class MdCalculatorApp(Component):
    """计算器：密集键盘 + 显示区，点击反馈与数字排版。"""

    name = "MdCalculatorApp"
    props = {"on_open": None, "on_change": None}

    @staticmethod
    def setup(props, ctx):
        state = {
            "display": core.ref("0"),
            "acc": 0.0,
            "op": core.ref(None),
            "fresh": True,
        }
        core.provide(_CALC_KEY, state)
        return {}

    @staticmethod
    def build(r, props, slots):
        state = _state_or(_CALC_KEY)
        root = _app_root(r)
        root.add(_top_bar(r, "计算器", "small"))

        display = _label(r, lambda: state["display"].value, "displayMedium", "onSurface")
        display.props["pad"] = 24
        root.props["_display"] = display
        root.add(display)

        keypad = r.element("view", {
            "dir": "column", "w": "100%",
            "gap": get_spacing("s"), "pad": get_spacing("m"),
        })
        buttons = {}
        key_state = {"disabled": False}

        def build_key(key):
            bg_role, fg_role = _key_roles(key)
            node = r.element("view", {
                "dir": "row", "align": "center", "justify": "center",
                "grow": 2 if key == "0" else 1, "h": _KEY_HEIGHT,
            })
            spec = _key_morph_spec(key)
            morph = ShapeMorph(spec) if spec is not None else None
            if morph is not None:
                node.extra["shape_morph"] = morph

            def paint(canvas, box):
                if box.w <= 0 or box.h <= 0:
                    return
                side = min(box.w, box.h)
                use_squircle = (key in _OPERATORS or key == "=")
                if morph is not None:
                    # 运算符/等号：按压时半径连续变大（非瞬变）。
                    try:
                        radius = min(float(morph.radius(side)), side / 2.0)
                    except Exception:
                        radius = _key_radius(key, side)
                else:
                    radius = _key_radius(key, side)
                if use_squircle and hasattr(canvas, "squircle"):
                    try:
                        canvas.squircle(box.x, box.y, box.w, box.h, radius,
                                        theme_color(bg_role), n=4.5)
                    except Exception:
                        canvas.round_rect(box.x, box.y, box.w, box.h, radius,
                                          theme_color(bg_role))
                else:
                    canvas.round_rect(box.x, box.y, box.w, box.h, radius,
                                      theme_color(bg_role))
                paint_state_layer(canvas, node, key_state, box, radius,
                                  theme_color(fg_role))
                paint_ripple(canvas, node, box)
                if morph is not None and morph.active:
                    queue_dirty(box.x, box.y, box.w, box.h)

            node.props["paint"] = paint

            label = r.text(key)
            key_spec = type_for(_key_type(key), emphasized=(key in _OPERATORS or key == "="))
            label.props["size"] = key_spec["fontSize"]
            label.props["weight"] = key_spec.get("fontWeight", 400)
            label.props["align"] = "center"
            r.bind_attr(label, "color", lambda: theme_color(fg_role))
            node.add(label)

            def on_click(_ev):
                if key == "=" and state["op"].value is None:
                    return
                _calc_press(state, props, key)

            def on_press(_ev):
                _vibrate_tap()
                if morph is not None:
                    morph.press()
                    _queue_node(node)

            def on_release(_ev):
                if morph is not None:
                    morph.release()
                    _queue_node(node)

            attach_ripple(node, theme_color(fg_role), 0.10)
            r.on(node, "press", lambda: on_press)
            r.on(node, "release", lambda: on_release)
            r.on(node, "cancel", lambda: on_release)
            pressable(r, node, {"on_click": on_click, "disabled": False})
            return node

        for row_keys in _KEYS:
            row = r.element("view", {
                "dir": "row", "w": "100%", "gap": get_spacing("s"),
            })
            for key in row_keys:
                button = build_key(key)
                buttons[key] = button
                row.add(button)
            keypad.add(row)
        root.add(keypad)
        root.props["_buttons"] = buttons
        return [root]


def _calc_press(state, props, key):
    display = state["display"]
    text = display.value

    if key == "C":
        state["acc"] = 0.0
        state["op"].value = None
        state["fresh"] = True
        display.value = "0"
    elif key == "±":
        display.value = text[1:] if text.startswith("-") else "-" + text
    elif key == "%":
        try:
            display.value = _format(float(text) / 100.0)
        except ValueError:
            pass
    elif key in _OPERATORS:
        try:
            state["acc"] = float(text)
        except ValueError:
            state["acc"] = 0.0
        state["op"].value = _OPERATORS[key]
        state["fresh"] = True
    elif key == "=":
        op = state["op"].value
        if op is not None:
            try:
                value = float(text)
                result = _apply(state["acc"], op, value)
                display.value = _format(result)
            except (ValueError, ZeroDivisionError):
                display.value = "错误"
            state["op"].value = None
            state["fresh"] = True
    elif key == ".":
        if "." not in text:
            display.value = text + "."
        state["fresh"] = False
    else:
        if state["fresh"] or text == "0":
            display.value = key
        else:
            display.value = text + key
        state["fresh"] = False

    callback = props.get("on_change")
    if callable(callback):
        callback(display.value)


def _apply(left: float, op: str, right: float) -> float:
    if op == "+":
        return left + right
    if op == "-":
        return left - right
    if op == "*":
        return left * right
    if op == "/":
        if right == 0:
            raise ZeroDivisionError
        return left / right
    return right


def _format(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.6f}".rstrip("0").rstrip(".")


# ---------------------------------------------------------------------------
# 通用：返回上一页 / 可点击卡片行
# ---------------------------------------------------------------------------

def _go_back(_ev=None):
    """应用内返回：优先复用框架 Navigator.pop（与系统返回键同一路径）。"""
    from ..ui.navigation import _resolve_navigator
    nav = _resolve_navigator()
    if nav is not None and nav.depth > 1:
        nav.pop()
        return True
    return False


def _header(r, title, back=False):
    if back:
        return r.component_node("MdTopAppBar", {
            "title": title, "variant": "small", "show_back": True,
            "on_back": lambda _ev=None: _go_back(),
        }, {})
    return _top_bar(r, title, "small")


def _clickable(r, bg_role="surfaceContainerHigh", radius=None, h=None, pad=None):
    """构建一个带 ripple 的可点击卡片容器。"""
    if radius is None:
        radius = float(shape_for("card", "rest"))
    props = {"dir": "row", "align": "center", "w": "100%", "radius": radius,
             "gap": 12}
    if h is not None:
        props["h"] = h
    props["pad"] = pad if pad is not None else 14
    node = r.element("view", props)
    r.bind_attr(node, "bg", lambda: theme_color(bg_role))
    attach_ripple(node, theme_color("onSurface"), 0.08)
    return node


# ---------------------------------------------------------------------------
# 记事本（真实持久化：Prefs 存 JSON）
# ---------------------------------------------------------------------------

def _notes_prefs():
    from ..sdk import Prefs
    return Prefs()


def _load_notes() -> list[dict]:
    try:
        raw = _notes_prefs().get_string(_NOTES_PREF, "[]")
        data = json.loads(raw) if raw else []
        if isinstance(data, list):
            return [n for n in data if isinstance(n, dict)]
    except Exception:
        pass
    return []


def _save_notes(notes) -> None:
    try:
        _notes_prefs().put_string(_NOTES_PREF, json.dumps(notes, ensure_ascii=False))
    except Exception:
        pass


class MdNotesApp(Component):
    """记事本：新建/删除笔记，写入 Prefs，重开后仍在。"""

    name = "MdNotesApp"
    props = {"on_open": None}

    @staticmethod
    def setup(props, ctx):
        state = {"notes": core.ref(_load_notes())}
        core.provide(_NOTES_KEY, state)
        return {}

    @staticmethod
    def build(r, props, slots):
        state = _state_or(_NOTES_KEY)
        root = _app_root(r)
        root.add(_header(r, "记事本"))

        content = r.element("view", {
            "dir": "column", "w": "100%", "gap": get_spacing("s"), "pad": 16,
        })
        content.add(r.component_node("MdButton", {
            "label": "新建笔记", "variant": "tonal",
            "on_click": lambda _ev=None: _add_note(state),
        }, {}))

        list_frag = r.fragment()

        def build_list():
            box = r.element("view", {"dir": "column", "w": "100%",
                                     "gap": get_spacing("s")})
            notes = state["notes"].value or []
            if not notes:
                box.add(_label(r, lambda: "还没有笔记，点上方新建", "bodyMedium",
                               "onSurfaceVariant"))
            for index, note in enumerate(notes):
                row = _clickable(r)
                text_col = r.element("view", {"dir": "column", "grow": 1, "gap": 2})
                text_col.add(_label(r, lambda n=note: str(n.get("title", "笔记")),
                                    "titleMedium", "onSurface"))
                text_col.add(_label(r, lambda n=note: str(n.get("body", "")),
                                    "bodySmall", "onSurfaceVariant"))
                row.add(text_col)
                delete = _label(r, lambda: "删除", "labelMedium", "error")
                r.on(delete, "click",
                     lambda _ev=None, i=index: _remove_note(state, i))
                row.add(delete)
                box.add(row)
            return [box]

        r.bind_if(list_frag, [(lambda: True, build_list)])
        content.add(list_frag)
        root.add(_scroll(r, content))
        return [root]


def _add_note(state):
    notes = list(state["notes"].value or [])
    notes.insert(0, {
        "title": f"笔记 {len(notes) + 1}",
        "body": "新建的笔记会保存在本地。",
    })
    state["notes"].value = notes
    _save_notes(notes)


def _remove_note(state, index):
    notes = list(state["notes"].value or [])
    if 0 <= index < len(notes):
        notes.pop(index)
        state["notes"].value = notes
        _save_notes(notes)


# ---------------------------------------------------------------------------
# 信息（列表 → 独立路由详情，验证返回栈）
# ---------------------------------------------------------------------------

_MESSAGES = [
    {"id": "m1", "name": "小林", "preview": "晚上的演示准备好了吗？", "unread": 2},
    {"id": "m2", "name": "产品组", "preview": "10:30 产品评审 · 会议室 A", "unread": 1},
    {"id": "m3", "name": "Vapor", "preview": "Vapor OS 1.0 已可安装", "unread": 0},
    {"id": "m4", "name": "妈妈", "preview": "周末回家吃饭吗？", "unread": 3},
]

_MESSAGE_BODIES = {
    "m1": ["晚上的演示准备好了吗？", "图表我放到第三页了。", "收到，那就这样定。"],
    "m2": ["10:30 产品评审 · 会议室 A", "记得带上最新的原型。"],
    "m3": ["Vapor OS 1.0 已可安装", "本次更新优化了动效与存储。"],
    "m4": ["周末回家吃饭吗？", "给你做你最爱吃的。"],
}


class MdMessagesApp(Component):
    """信息：会话列表，点进详情走全局路由（返回键逐层退回）。"""

    name = "MdMessagesApp"
    props = {"on_open": None}

    @staticmethod
    def build(r, props, slots):
        root = _app_root(r)
        root.add(_header(r, "信息"))

        content = r.element("view", {
            "dir": "column", "w": "100%", "gap": get_spacing("s"), "pad": 16,
        })

        def open_detail(msg_id):
            callback = props.get("on_open")
            if callable(callback):
                callback("message_detail", {"id": msg_id})

        for msg in _MESSAGES:
            row = _clickable(r)
            row.add(r.element("view", {"w": 40, "h": 40, "radius": 20,
                                       "bg": theme_color("primaryContainer")}))
            col = r.element("view", {"dir": "column", "grow": 1, "gap": 2})
            col.add(_label(r, lambda m=msg: str(m["name"]), "titleMedium", "onSurface"))
            col.add(_label(r, lambda m=msg: str(m["preview"]), "bodySmall",
                           "onSurfaceVariant"))
            row.add(col)
            unread = int(msg.get("unread", 0))
            if unread:
                badge = r.element("view", {"w": 20, "h": 20, "radius": 10,
                                           "align": "center", "justify": "center",
                                           "bg": theme_color("primary")})
                badge.add(_label(r, lambda: str(unread), "labelSmall", "onPrimary"))
                row.add(badge)
            r.on(row, "click", lambda _ev=None, mid=msg["id"]: open_detail(mid))
            content.add(row)

        root.add(_scroll(r, content))
        return [root]


class MdMessageDetailApp(Component):
    """信息详情：气泡会话，顶部返回按钮走 Navigator.pop。"""

    name = "MdMessageDetailApp"
    props = {"id": None, "on_open": None}

    @staticmethod
    def build(r, props, slots):
        msg_id = str(props.get("id") or "m1")
        name = next((m["name"] for m in _MESSAGES if m["id"] == msg_id), "会话")
        root = _app_root(r)
        root.add(_header(r, name, back=True))

        content = r.element("view", {
            "dir": "column", "w": "100%", "gap": get_spacing("s"), "pad": 16,
        })
        for line in _MESSAGE_BODIES.get(msg_id, ["你好"]):
            bubble = r.element("view", {
                "dir": "row", "w": "100%", "align": "start",
            })
            card = r.element("view", {
                "radius": float(shape_for("large", "rest")),
                "pad": 12, "bg": theme_color("surfaceContainerHigh"),
            })
            card.add(_label(r, lambda t=line: str(t), "bodyLarge", "onSurface"))
            bubble.add(card)
            content.add(bubble)

        root.add(_scroll(r, content))
        return [root]


# ---------------------------------------------------------------------------
# 健康检查（真实数据模型 + 切换反馈）
# ---------------------------------------------------------------------------

_HEALTH_DAY = {"steps": "6,240", "heart": "72", "sleep": "7.5 h"}
_HEALTH_WEEK = {"steps": "43,800", "heart": "71", "sleep": "7.2 h"}


class MdHealthApp(Component):
    """健康：日/周切换的步数、心率、睡眠数据卡 + 进度可视化。"""

    name = "MdHealthApp"
    props = {"on_open": None}

    @staticmethod
    def setup(props, ctx):
        state = {"range": core.ref("day")}
        core.provide(_HEALTH_KEY, state)
        return {}

    @staticmethod
    def build(r, props, slots):
        state = _state_or(_HEALTH_KEY)
        data = lambda: _HEALTH_DAY if state["range"].value == "day" else _HEALTH_WEEK
        root = _app_root(r)
        root.add(_header(r, "健康"))

        content = r.element("view", {"dir": "column", "w": "100%",
                                     "gap": get_spacing("m"), "pad": 16})

        toggle = r.element("view", {"dir": "row", "w": "100%", "gap": 8})
        for key, text in (("day", "今天"), ("week", "本周")):
            btn = r.component_node("MdButton", {
                "label": text, "variant": "tonal",
                "on_click": lambda _ev=None, k=key: _set_ref(state["range"], k),
            }, {})
            toggle.add(btn)
        content.add(toggle)

        hero = r.element("view", {"dir": "column", "w": "100%", "gap": 6,
                                  "pad": 16, "radius": float(shape_for("card", "rest"))})
        r.bind_attr(hero, "bg", lambda: theme_color("primaryContainer"))
        hero.add(_label(r, lambda: "步数", "labelLarge", "onPrimaryContainer"))
        hero.add(_label(r, lambda: str(data()["steps"]), "displaySmall",
                        "onPrimaryContainer"))
        bar = r.component_node("MdProgressIndicator", {
            "kind": "linear", "determinate": True, "value": 0.62,
        }, {})
        hero.add(bar)
        content.add(hero)

        for title, key, role in (("心率", "heart", "tertiaryContainer"),
                                 ("睡眠", "sleep", "secondaryContainer")):
            row = r.element("view", {"dir": "column", "w": "100%", "gap": 4,
                                     "pad": 16,
                                     "radius": float(shape_for("card", "rest"))})
            r.bind_attr(row, "bg", lambda rr=role: theme_color(rr))
            row.add(_label(r, lambda t=title: t, "labelLarge",
                           "onSurfaceVariant"))
            row.add(_label(r, lambda k=key: str(data()[k]), "headlineMedium",
                           "onSurface"))
            content.add(row)

        root.add(_scroll(r, content))
        return [root]


# ---------------------------------------------------------------------------
# 日历（月视图网格 + 选中态）
# ---------------------------------------------------------------------------

_CAL_MONTH = "2026 年 12 月"
_CAL_FIRST_WEEKDAY = 1   # 周二为一号前的空位数（0=周一）
_CAL_DAYS = 31


class MdCalendarApp(Component):
    """日历：月视图网格，点选日期高亮。"""

    name = "MdCalendarApp"
    props = {"on_open": None}

    @staticmethod
    def setup(props, ctx):
        state = {"selected": core.ref(1)}
        core.provide(_CALENDAR_KEY, state)
        return {}

    @staticmethod
    def build(r, props, slots):
        state = _state_or(_CALENDAR_KEY)
        root = _app_root(r)
        root.add(_header(r, "日历"))

        content = r.element("view", {"dir": "column", "w": "100%",
                                     "gap": get_spacing("s"), "pad": 16})
        content.add(_label(r, lambda: _CAL_MONTH, "titleLarge", "onSurface"))

        week = r.element("view", {"dir": "row", "w": "100%"})
        for name in ("一", "二", "三", "四", "五", "六", "日"):
            cell = r.element("view", {"grow": 1, "align": "center", "h": 28})
            cell.add(_label(r, lambda n=name: n, "labelSmall", "onSurfaceVariant"))
            week.add(cell)
        content.add(week)

        # 6 行 × 7 列，首周用空位对齐。
        day = 1
        for _row in range(6):
            row = r.element("view", {"dir": "row", "w": "100%"})
            for col in range(7):
                if (_row == 0 and col < _CAL_FIRST_WEEKDAY) or day > _CAL_DAYS:
                    cell = r.element("view", {"grow": 1, "h": 44})
                else:
                    number = day
                    day += 1
                    cell = _day_cell(r, state, number)
                row.add(cell)
            content.add(row)

        root.add(_scroll(r, content))
        return [root]


def _day_cell(r, state, number):
    cell = r.element("view", {"grow": 1, "h": 44, "radius": 22,
                              "align": "center", "justify": "center"})
    r.bind_attr(cell, "bg", lambda n=number: (
        theme_color("primary") if state["selected"].value == n
        else theme_color("surface")))
    label = r.text(str(number))
    spec = type_style("bodyMedium", lang="zh")
    label.props["size"] = spec["fontSize"]
    r.bind_attr(label, "color", lambda n=number: theme_color(
        "onPrimary" if state["selected"].value == n else "onSurface"))
    cell.add(label)
    r.on(cell, "click", lambda _ev=None, n=number: _set_ref(state["selected"], n))
    return cell


class MdWallpaperApp(Component):
    """壁纸选择：系统壁纸 / 拍照自选 + 实时预览。

    不属于默认应用清单（不进 COMPONENTS），由设置页 ``on_open("wallpaper")`` 进入。
    """

    name = "MdWallpaperApp"
    props = {"on_open": None}

    @staticmethod
    def setup(props, ctx):
        def _poll_photo(now):
            try:
                from ..sdk import MediaBridge
                from ..vos_base import wallpaper
                data = MediaBridge.consume_photo()
            except Exception:
                return
            parsed = MediaBridge.split_image(data) if data else None
            if parsed is not None:
                w, h, px = parsed
                wallpaper.set_custom(px, w, h)

        try:
            from ..ui.app import on_tick, off_tick
            on_tick(_poll_photo)
            ctx.on_cleanup(lambda: off_tick(_poll_photo))
        except Exception:
            pass
        return {}

    @staticmethod
    def build(r, props, slots):
        from ..vos_base import wallpaper
        st = wallpaper.get_state()
        root = _app_root(r)
        back = lambda ev=None: (props.get("on_open") or (lambda x: None))("home")
        root.add(r.component_node("MdTopAppBar", {
            "title": "壁纸", "variant": "small",
            "show_back": True, "on_back": back,
        }, {}))

        content = r.element("view", {"dir": "column", "w": "100%",
                                     "pad": 16, "gap": 12})

        preview = r.element("view", {"w": "100%", "h": 240, "radius": 28})
        r.bind_attr(preview, "bg", lambda: theme_color("surfaceContainerHigh"))

        def paint_preview(canvas, box):
            img = st["image"].value
            if not img or not hasattr(canvas, "blit") or box.w <= 0 or box.h <= 0:
                return
            try:
                rgba, sw, sh = img
                if sw <= 0 or sh <= 0:
                    return
                scale = max(box.w / sw, box.h / sh)
                dw, dh = int(sw * scale), int(sh * scale)
                try:
                    canvas.blit(rgba, sw, sh,
                                int(box.x - (dw - box.w) / 2),
                                int(box.y - (dh - box.h) / 2), dw, dh)
                except TypeError:
                    canvas.blit(rgba, sw, sh, int(box.x), int(box.y))
            except Exception:
                pass

        preview.props["paint"] = paint_preview
        content.add(preview)

        content.add(r.text(""))
        sys_btn = r.component_node("MdButton", {
            "label": "使用系统壁纸", "variant": "tonal", "w": "100%",
            "on_click": lambda ev=None: wallpaper.load_system(),
        }, {})
        content.add(sys_btn)

        def _take(ev=None):
            try:
                from ..sdk import MediaBridge
                MediaBridge.take_photo()
            except Exception:
                pass

        content.add(r.component_node("MdButton", {
            "label": "拍照自选", "variant": "outlined", "w": "100%",
            "on_click": _take,
        }, {}))

        content.add(_label(r, lambda: "拍照返回后自动设为壁纸", "bodySmall",
                           "onSurfaceVariant"))
        root.add(_scroll(r, content))
        return [root]


# ---------------------------------------------------------------------------
# 音乐（iTunes 搜索 + 30 秒试听 + 封面/进度/控制）
# ---------------------------------------------------------------------------

_MUSIC_SEEDS = ("周杰伦", "真的爱你", "Taylor Swift")


def _register_tick(fn):
    """注册逐帧回调；无 App（纯组件测试）时返回 None。"""
    try:
        from ..ui.app import on_tick
        return on_tick(fn)
    except Exception:
        return None


def _unregister_tick(handle):
    try:
        from ..ui.app import off_tick
        off_tick(handle)
    except Exception:
        pass


def _music_icon_button(r, icon_name, on_click):
    return r.component_node("MdIconButton", {
        "icon": icon_name,
        "on_click": lambda _ev=None: on_click(),
    }, {})


class MdMusicApp(Component):
    """音乐：iTunes 搜索 + 播放队列 + 封面/进度 + 播放控制。"""

    name = "MdMusicApp"
    props = {"on_open": None}

    @staticmethod
    def setup(props, ctx):
        from . import music
        music.get_state()
        handle = _register_tick(music.tick_poll)
        if handle is not None:
            ctx.on_cleanup(lambda: _unregister_tick(handle))
        return {}

    @staticmethod
    def build(r, props, slots):
        from . import music
        st = music.get_state()
        root = _app_root(r)
        root.add(_top_bar(r, "音乐", "large"))

        content = r.element("view", {
            "dir": "column", "w": "100%", "pad": 16, "gap": 12,
        })

        content.add(_label(r, lambda: "搜索（iTunes · 30 秒试听）",
                           "labelLarge", "onSurfaceVariant"))
        seeds = r.element("view", {"dir": "row", "w": "100%", "gap": 8})
        for text in _MUSIC_SEEDS:
            seeds.add(r.component_node("MdButton", {
                "label": text, "variant": "tonal",
                "on_click": lambda _ev=None, q=text: music.search(q),
            }, {}))
        content.add(seeds)

        content.add(_label(r, music.status_text, "bodySmall", "onSurfaceVariant"))

        cover_box = r.element("view", {"w": "100%", "h": 220, "radius": 28})

        def paint_cover(canvas, box):
            if box.w <= 0 or box.h <= 0:
                return
            canvas.round_rect(box.x, box.y, box.w, box.h, min(28, box.w / 2),
                              theme_color("surfaceContainerHigh"))
            image = st["cover"].value
            if image and hasattr(canvas, "blit"):
                try:
                    canvas.blit(image[0], image[1], image[2],
                                int(box.x), int(box.y), int(box.w), int(box.h))
                except Exception:
                    pass

        cover_box.props["paint"] = paint_cover
        # 封面变化时让 bind_attr 标记该节点脏区，下一帧重画。
        r.bind_attr(cover_box, "_cover", lambda: st["cover"].value)
        content.add(cover_box)

        title = _label(r, lambda: music.current_field("title"), "headlineSmall",
                       "onSurface")
        title.props["size"] = 26
        content.add(title)
        content.add(_label(r, lambda: music.current_field("artist"), "bodyMedium",
                           "onSurfaceVariant"))

        progress = r.component_node("MdSlider", {
            "value": 0.0, "min": 0.0, "max": 1.0, "step": 0.01,
            "label": "播放进度", "on_change": lambda _value: None,
        }, {})
        r.bind_attr(progress, "value", music.progress_ratio)
        content.add(progress)

        times = r.element("view", {
            "dir": "row", "w": "100%", "justify": "space-between",
        })
        times.add(_label(r, lambda: music.format_ms(
            st["position_ms"].value), "labelSmall", "onSurfaceVariant"))
        times.add(_label(r, lambda: music.format_ms(
            st["duration_ms"].value), "labelSmall", "onSurfaceVariant"))
        content.add(times)

        controls = r.element("view", {
            "dir": "row", "w": "100%", "justify": "space-evenly",
            "align": "center", "pad": [0, 4],
        })
        controls.add(_music_icon_button(r, "skip_previous", music.prev_track))
        play_frag = r.fragment()
        r.bind_if(play_frag, [
            (lambda: not st["playing"].value,
             lambda: [_music_icon_button(r, "play_arrow", music.toggle)]),
            (lambda: bool(st["playing"].value),
             lambda: [_music_icon_button(r, "pause", music.toggle)]),
        ])
        controls.add(play_frag)
        controls.add(_music_icon_button(r, "skip_next", music.next_track))
        content.add(controls)

        content.add(_label(r, lambda: "搜索结果", "titleSmall", "primary"))

        empty_frag = r.fragment()
        r.bind_if(empty_frag, [(lambda: not (st["queue"].value or []),
                                lambda: [_label(r, lambda: "暂无搜索结果",
                                                "bodyMedium", "onSurfaceVariant")])])
        content.add(empty_frag)

        rows = r.element("view", {"dir": "column", "w": "100%", "gap": 4})
        list_frag = r.fragment()

        def build_row(track, _index):
            row = r.element("view", {
                "dir": "row", "align": "center", "w": "100%", "h": 48,
                "pad": [12, 0], "radius": 12,
            })
            r.bind_attr(row, "bg", lambda t=track: theme_color(
                "secondaryContainer" if music.is_current(t.get("id"))
                else "surface"))
            col = r.element("view", {"dir": "column", "grow": 1, "gap": 2})
            col.add(_label(r, lambda t=track: str(t.get("title", "")),
                           "bodyLarge", "onSurface"))
            col.add(_label(r, lambda t=track: str(t.get("artist", "")),
                           "bodySmall", "onSurfaceVariant"))
            row.add(col)
            r.on(row, "click", lambda _ev=None, t=track: music.play_track(t))
            return [row]

        r.bind_for(list_frag, lambda: list(st["queue"].value or []),
                   build_row, lambda track, i: track.get("id") or i)
        rows.add(list_frag)
        content.add(rows)

        root.add(_scroll(r, content))
        return [root]


COMPONENTS = [
    MdSettingsApp, MdClockApp, MdGalleryApp, MdCalculatorApp,
    MdNotesApp, MdMessagesApp, MdMessageDetailApp, MdHealthApp, MdCalendarApp,
    MdMusicApp,
]


def manifest():
    return {
        "abi": 1,
        "name": "vapor.vos.apps",
        "version": "1.0.0",
        "components": [
            {
                "name": c.name,
                "props": dict(c.props),
                "description": (c.__doc__ or "").strip().splitlines()[0],
            }
            for c in COMPONENTS
        ],
    }


def register(host):
    for cls in COMPONENTS:
        host.register(cls)
