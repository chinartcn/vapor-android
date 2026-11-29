"""原生扩展加载：优先 maturin 打包的 Rust 模块，缺失时回退纯 Python。

三个原生模块分别由三个 maturin crate 提供：
    vapor-reactive -> Vapor._core   响应式内核 + 光栅化
    vapor-ui       -> Vapor._ui      SVG path / 矩阵 / 文本度量
    vapor-sdk      -> Vapor._sdk     dlopen 稳定 C ABI，JNI 桥接

设置环境变量 VAPOR_STRICT_NATIVE=1 可禁用回退（生产环境推荐）。
"""

from __future__ import annotations

import importlib
import os

STRICT = os.environ.get("VAPOR_STRICT_NATIVE", "").strip() not in ("", "0", "false", "False")


def _load(name: str, fallback: str | None):
    try:
        mod = importlib.import_module(f".{name}", __package__)
        mod.FALLBACK = False
        return mod
    except ImportError as exc:
        if STRICT or fallback is None:
            raise
        # 打印回退原因：否则真机上扩展 dlopen 失败会被后续的纯 Python 报错掩盖。
        import sys
        print(f"[vapor] 原生扩展 {name} 加载失败，回退 {fallback}: {exc}", file=sys.stderr)
        mod = importlib.import_module(f".{fallback}", __package__)
        mod.FALLBACK = True
        mod.IMPORT_ERROR = exc
        return mod


core = _load("_core", "_fallback")
ui = _load("_ui", "_fallback_ui")

try:
    sdk = importlib.import_module("._sdk", __package__)
    sdk.FALLBACK = False
except ImportError:
    sdk = None


def status() -> dict:
    return {
        "core": "rust" if not getattr(core, "FALLBACK", False) else "python-fallback",
        "ui": "rust" if not getattr(ui, "FALLBACK", False) else "python-fallback",
        "sdk": ("rust" if sdk is not None else "missing"),
        "strict": STRICT,
    }


def require_native() -> None:
    """确保三个原生模块都可用（Android 部署时调用）。"""
    problems = []
    if getattr(core, "FALLBACK", False):
        problems.append("Vapor._core")
    if getattr(ui, "FALLBACK", False):
        problems.append("Vapor._ui")
    if sdk is None:
        problems.append("Vapor._sdk")
    if problems:
        raise RuntimeError(
            "缺少原生扩展: " + ", ".join(problems) + "；请用 maturin 构建并安装（见 docs/REACTIVE.md）"
        )


# ---------------------------------------------------------------------------
# 底层 rust.Vapor（ctypes → libvapor.so）适配
#
# 框架其他模块不得直接 `import rust.Vapor`；统一经由这里。无原生库时返回
# None / 空实现，调用方无需各自 try/except ImportError。
# ---------------------------------------------------------------------------
_LOW = None
_LOW_READY = False


def low_level():
    """返回底层 `rust.Vapor` 模块；无原生库时 None（进程内缓存）。"""
    global _LOW, _LOW_READY
    if not _LOW_READY:
        try:
            from rust import Vapor as mod
        except Exception:
            mod = None
        _LOW = mod
        _LOW_READY = True
    return _LOW


def jni():
    """返回 `rust.jni` 模块；无原生库时 None。"""
    if low_level() is None:
        return None
    try:
        from rust import jni as mod
    except Exception:
        return None
    return mod


def poll_touch():
    """取一条触摸/按键事件；无原生库或无事件时 None。"""
    low = low_level()
    fn = getattr(low, "poll_touch", None) if low is not None else None
    return fn() if fn is not None else None


def activity() -> int:
    """当前 Android Activity 句柄；无原生库时 0。"""
    low = low_level()
    fn = getattr(low, "activity", None) if low is not None else None
    return int(fn()) if fn is not None else 0


def bitmap_font():
    """底层内置点阵字体表；不可用时空字典。"""
    low = low_level()
    return getattr(low, "_FONT", {}) if low is not None else {}


def request_permission(permission: str, timeout: float) -> bool:
    """经原生桥申请危险权限（阻塞直到结果或超时）。"""
    low = low_level()
    fn = getattr(low, "request_permission", None) if low is not None else None
    if fn is None:
        raise RuntimeError("request_permission 需要原生 rust.Vapor")
    return bool(fn(permission, timeout))
