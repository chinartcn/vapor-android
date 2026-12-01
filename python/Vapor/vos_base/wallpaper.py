"""系统壁纸状态：后台加载 + 主线程写回 + 切换通知。

壁纸是跨页面的系统级状态，集中在此模块，避免散落到某个应用页。
``image`` 的值是 ``(rgba_bytes, width, height)`` 或 ``None``。
"""

from __future__ import annotations

from .. import core
from ..sdk import MediaBridge

__all__ = ["get_state", "load_system", "set_custom", "reset", "blit_cover"]

_state = None


def get_state():
    """返回单例状态 ``{image, source, loading}``（均为 ref）。"""
    global _state
    if _state is None:
        _state = {
            "image": core.ref(None),
            "source": core.ref(None),
            "loading": core.ref(False),
        }
    return _state


def load_system():
    """读系统壁纸，后台解码，主线程写回。返回状态字典便于链式读取。"""
    st = get_state()
    st["loading"].value = True

    def _then(data):
        parsed = MediaBridge.split_image(data) if data else None
        if parsed is not None:
            w, h, px = parsed
            st["image"].value = (px, w, h)
            st["source"].value = "system"
        st["loading"].value = False

    core.task(MediaBridge.decode_wallpaper, 512, then=_then)
    return st


def set_custom(rgba, sw, sh):
    """设置自选壁纸（来自拍照/选图），主线程直接写。"""
    st = get_state()
    st["image"].value = (bytes(rgba), int(sw), int(sh))
    st["source"].value = "custom"
    st["loading"].value = False


def reset():
    """清空壁纸，回退到主题渐变（主要供测试与降级使用）。"""
    st = get_state()
    st["image"].value = None
    st["source"].value = None
    st["loading"].value = False


def blit_cover(canvas, box, image=None):
    """把壁纸按 cover 铺满 ``box`` 并叠半透明遮罩；无图/失败返回 False。

    桌面与锁屏共用，避免两处各写一份裁剪逻辑。
    """
    if image is None:
        image = get_state()["image"].value
    if not image or box.w <= 0 or box.h <= 0 or not hasattr(canvas, "blit"):
        return False
    try:
        rgba, sw, sh = image
        if sw <= 0 or sh <= 0:
            return False
        scale = max(box.w / sw, box.h / sh)
        dw, dh = int(sw * scale), int(sh * scale)
        dx = int(box.x - (dw - box.w) / 2)
        dy = int(box.y - (dh - box.h) / 2)
        try:
            canvas.blit(rgba, sw, sh, dx, dy, dw, dh)
        except TypeError:  # 旧回退 Canvas 无缩放参数
            canvas.blit(rgba, sw, sh, int(box.x), int(box.y))
        # 叠半透明 surface 保证图标/文字可读（alpha 混合走 put）。
        canvas.fill_rect(box.x, box.y, box.w, box.h, 0x33000000)
        return True
    except Exception:
        return False
