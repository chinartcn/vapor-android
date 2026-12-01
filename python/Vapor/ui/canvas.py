"""帧缓冲绘制封装：Canvas / Surface。"""

from __future__ import annotations

from .. import _native
from . import text as _text
from .dirty import ledger

_core = _native.core

__all__ = ["Canvas", "Surface"]


def _buffer_address(buffer):
    """取可写 C 连续缓冲的 (地址, 长度)：原生 Canvas 直接按地址写内存。

    这样 Rust 侧不需要依赖缓冲协议绑定（PyO3 0.30 在 abi3 下不提供），
    Python 侧用 ctypes 拿地址，帧缓冲本身仍然由 Python 对象持有。
    """
    import ctypes

    view = memoryview(buffer)
    if view.readonly:
        raise TypeError("帧缓冲必须是可写缓冲区")
    if not view.c_contiguous:
        raise TypeError("帧缓冲必须是 C 连续缓冲区")
    return ctypes.addressof(ctypes.c_char.from_buffer(view)), view.nbytes


def _surface_scale(rv):
    """读取原生渲染缩放（逻辑 -> 物理）；缺失或非法时退回 1.0。"""
    fn = getattr(rv, "render_scale", None) if rv is not None else None
    if fn is None:
        return 1.0
    try:
        s = float(fn())
    except Exception:
        return 1.0
    return s if s > 0 else 1.0


class Canvas:
    """帧缓冲绘制封装：坐标统一取整，原生可用时走 Rust 光栅化。

    坐标一律是**逻辑像素**（Python 布局坐标系）；原生 Canvas 内部按
    ``scale`` 把它换算成物理像素。``width/height`` 保持逻辑尺寸，
    ``physical_size`` 才是真实帧缓冲尺寸。
    """

    __slots__ = ("_c", "width", "height", "buffer", "address", "length", "scale", "_pw", "_ph")

    def __init__(self, buffer, width, height, scale=1.0, physical=None):
        self.width, self.height = int(width), int(height)
        self.scale = float(scale) if scale else 1.0
        self.buffer = buffer
        if physical:
            pw, ph = int(physical[0]), int(physical[1])
        else:
            pw = max(1, int(round(self.width * self.scale)))
            ph = max(1, int(round(self.height * self.scale)))
        self._pw, self._ph = pw, ph
        if getattr(_core, "FALLBACK", False):
            self.address, self.length = 0, 0
            self._c = _core.Canvas(buffer, self.width, self.height, self.scale)
        else:
            self.address, self.length = _buffer_address(buffer)
            self._c = _core.Canvas(self.address, self.length, self.width, self.height,
                                   self.scale, pw, ph)

    @property
    def physical_size(self):
        return (self._pw, self._ph)

    # -- 脏区 --
    def _mark(self, x, y, w, h):
        ledger.mark_rect(x, y, w, h)

    # -- 图元 --
    def clear(self, c):
        self._c.clear(int(c))
        ledger.mark_full()          # clear 是全局脏

    def fill_rect(self, x, y, w, h, c):
        x, y, w, h = int(x), int(y), int(w), int(h)
        self._c.fill_rect(x, y, w, h, int(c))
        self._mark(x, y, w, h)

    rect = fill_rect

    def pixel(self, x, y, c):
        x, y = int(x), int(y)
        self._c.pixel(x, y, int(c))
        self._mark(x, y, 1, 1)

    def line(self, x0, y0, x1, y1, c, width=1):
        x0, y0, x1, y1, width = int(x0), int(y0), int(x1), int(y1), int(width)
        self._c.line(x0, y0, x1, y1, int(c), width)
        bw = max(1, width)
        self._mark(min(x0, x1) - bw, min(y0, y1) - bw,
                   abs(x1 - x0) + 2 * bw, abs(y1 - y0) + 2 * bw)

    def hline(self, x, y, w, c):
        x, y, w = int(x), int(y), int(w)
        self._c.hline(x, y, w, int(c))
        self._mark(x, y, w, 1)

    def vline(self, x, y, h, c):
        x, y, h = int(x), int(y), int(h)
        self._c.vline(x, y, h, int(c))
        self._mark(x, y, 1, h)

    def disc(self, cx, cy, r, c):
        cx, cy, r = int(cx), int(cy), int(r)
        self._c.disc(cx, cy, r, int(c))
        self._mark(cx - r, cy - r, 2 * r, 2 * r)

    def ring(self, cx, cy, r, c, width=1):
        cx, cy, r, width = int(cx), int(cy), int(r), int(width)
        self._c.ring(cx, cy, r, int(c), width)
        pad = max(1, width)
        self._mark(cx - r - pad, cy - r - pad, 2 * (r + pad), 2 * (r + pad))

    def circle(self, cx, cy, r, c, width=1):
        cx, cy, r, width = int(cx), int(cy), int(r), int(width)
        self._c.circle(cx, cy, r, int(c), width)
        pad = max(1, width)
        self._mark(cx - r - pad, cy - r - pad, 2 * (r + pad), 2 * (r + pad))

    def polygon(self, points, c, fill_rule="nonzero"):
        pts = [(int(x), int(y)) for x, y in points]
        self._c.polygon(pts, int(c), fill_rule)
        _mark_points(self, pts, 0)

    def polyline(self, points, c, width=1, closed=False):
        pts = [(int(x), int(y)) for x, y in points]
        width = int(width)
        self._c.polyline(pts, int(c), width, bool(closed))
        _mark_points(self, pts, max(1, width))

    def round_rect(self, x, y, w, h, radius, c):
        x, y, w, h, radius = int(x), int(y), int(w), int(h), int(radius)
        self._c.round_rect(x, y, w, h, radius, int(c))
        self._mark(x, y, w, h)

    def blur_rect(self, x, y, w, h, radius):
        x, y, w, h, radius = int(x), int(y), int(w), int(h), int(radius)
        self._c.blur_rect(x, y, w, h, radius)
        self._mark(x, y, w, h)

    def squircle(self, x, y, w, h, radius, c, n=4.5):
        x, y, w, h, radius = int(x), int(y), int(w), int(h), int(radius)
        self._c.squircle(x, y, w, h, radius, int(c), float(n))
        self._mark(x, y, w, h)

    def gradient(self, x, y, w, h, c1, c2, vertical=False):
        x, y, w, h = int(x), int(y), int(w), int(h)
        self._c.gradient(x, y, w, h, int(c1), int(c2), bool(vertical))
        self._mark(x, y, w, h)

    def blit(self, pixels, sw, sh, x, y, w=None, h=None, alpha=255):
        """把 RGBA8888 缓冲最近邻缩放后绘制到画布（逻辑坐标）。

        pixels: 长度 >= sw*sh*4 的 bytes/bytearray，顺序 R,G,B,A。
        w/h 缺省时按源尺寸绘制；alpha 为全局透明度系数 0-255。
        原生与 fallback 两条路径语义一致（src-over 混合）。
        """
        sw, sh = int(sw), int(sh)
        if sw <= 0 or sh <= 0:
            return
        w = int(w if w is not None else sw)
        h = int(h if h is not None else sh)
        if w <= 0 or h <= 0:
            return
        x, y, alpha = int(x), int(y), int(alpha)
        px = int(round(x * self.scale))
        py = int(round(y * self.scale))
        pw = max(1, int(round(w * self.scale)))
        ph = max(1, int(round(h * self.scale)))
        native = getattr(self._c, "blit_rgba", None)
        if native is not None:
            try:
                native(bytes(pixels), sw, sh, px, py, pw, ph, alpha)
            except (AttributeError, TypeError):
                self._blit_fallback(pixels, sw, sh, x, y, w, h, alpha)
        else:
            self._blit_fallback(pixels, sw, sh, x, y, w, h, alpha)
        self._mark(x, y, w, h)

    def _blit_fallback(self, pixels, sw, sh, x, y, w, h, alpha):
        """纯 Python 逐像素实现：最近邻缩放 + src-over，与原生逐字节对齐。"""
        buf = self.buffer
        stride = self._pw * 4
        ox0 = int(round(x * self.scale))
        oy0 = int(round(y * self.scale))
        pw = max(1, int(round(w * self.scale)))
        ph = max(1, int(round(h * self.scale)))
        for oy in range(ph):
            py = oy0 + oy
            if py < 0 or py >= self._ph:
                continue
            sy = min(sh - 1, oy * sh // ph)
            for ox in range(pw):
                px = ox0 + ox
                if px < 0 or px >= self._pw:
                    continue
                sx = min(sw - 1, ox * sw // pw)
                si = (sy * sw + sx) * 4
                a = pixels[si + 3] * alpha // 255
                if not a:
                    continue
                di = py * stride + px * 4
                ia = 255 - a
                buf[di] = (pixels[si] * a + buf[di] * ia) // 255
                buf[di + 1] = (pixels[si + 1] * a + buf[di + 1] * ia) // 255
                buf[di + 2] = (pixels[si + 2] * a + buf[di + 2] * ia) // 255
                buf[di + 3] = 255

    def text(self, s, x, y, c, size=16, scale=None, weight=400):
        _text.draw_text(self, s, x, y, c, size=size, scale=scale, weight=weight)


def _mark_points(canvas, points, pad):
    if not points:
        return
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    x0, x1 = min(xs) - pad, max(xs) + pad
    y0, y1 = min(ys) - pad, max(ys) + pad
    canvas._mark(x0, y0, x1 - x0, y1 - y0)


class Surface:
    """帧缓冲来源。原生可用时用 rust.Vapor 的共享内存，否则用内存缓冲。

    ``width/height`` 是逻辑尺寸（供布局使用）；``scale`` 是逻辑 -> 物理的
    渲染缩放（默认 1.0，Android 上等于 density）。
    """

    def __init__(self, width=None, height=None, use_native=True):
        self._native = False
        self._rv = None
        self.scale = 1.0
        self.phys_width = self.phys_height = 0
        buf = None
        w = h = 0
        if use_native:
            rv = _native.low_level()
            if rv is not None:
                try:
                    self.scale = _surface_scale(rv)
                    if width and height:
                        # 显式尺寸是逻辑像素；原生帧缓冲按物理像素分配。
                        pw = max(1, int(round(int(width) * self.scale)))
                        ph = max(1, int(round(int(height) * self.scale)))
                        try:
                            rv.resize(pw, ph)
                        except Exception:
                            rv.init(width=int(width), height=int(height))
                    buf = rv.framebuffer()
                    w, h = rv.size()
                    self._rv = rv
                    self._native = True
                except Exception:
                    buf = None
        if buf is None:
            w = int(width or 360)
            h = int(height or 640)
            buf = bytearray(w * h * 4)
            self.phys_width, self.phys_height = w, h
        else:
            # 原生帧缓冲是物理像素；布局仍用逻辑像素。
            self.phys_width, self.phys_height = int(w), int(h)
            self.scale = _surface_scale(self._rv)
            w = max(1, int(round(w / self.scale)))
            h = max(1, int(round(h / self.scale)))
        self.width, self.height = int(w), int(h)
        self.buffer = buf

    def canvas(self) -> Canvas:
        # 每帧重新加锁：Rust 在 lock→unlock 期间拒绝 resize，避免帧缓冲被
        # 重新分配后 Canvas 仍持有旧指针；同时刷新 buffer/size，防止 resize 后
        # 继续使用已释放的旧 memoryview（UAF）。
        if self._native and self._rv is not None:
            try:
                self.buffer = self._rv.framebuffer()
                pw, ph = self._rv.size()
                self.phys_width, self.phys_height = int(pw), int(ph)
                self.scale = _surface_scale(self._rv)
                self.width = max(1, int(round(pw / self.scale)))
                self.height = max(1, int(round(ph / self.scale)))
            except Exception:
                pass
        return Canvas(self.buffer, self.width, self.height, self.scale,
                      (self.phys_width, self.phys_height))

    def present(self, rects=None):
        if self._native and self._rv is not None:
            try:
                dirty = getattr(self._rv, "present_dirty", None) if rects else None
                if dirty is not None:
                    dirty(rects)
                else:
                    # 空/None 或旧版绑定 → 全帧（安全兜底）。
                    self._rv.present()
            except Exception:
                pass

    @property
    def native(self) -> bool:
        return self._native
