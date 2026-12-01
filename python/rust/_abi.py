"""ctypes 绑定：把 include/vapor_abi.h 的稳定 C ABI 映射为 Python 类型。

加载顺序：先尝试环境变量 VAPOR_NATIVE_LIB，再尝试常见路径（同目录、
libvapor.so / libvapor.dll / libvapor.dylib）。找不到时进入“纯 Python 回退
模式”，用一块 bytes 模拟帧缓冲，便于在没有原生库的机器上开发与单元测试。
"""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import (
    POINTER,
    Structure,
    c_char,
    c_char_p,
    c_float,
    c_int32,
    c_int64,
    c_uint8,
    c_uint32,
    c_uint64,
    c_void_p,
    CFUNCTYPE,
)

# ---- 常量（与 vapor_abi.h 一致） ----
VAPOR_ABI_VERSION = 1
VAPOR_OK = 0
VAPOR_ERR = -1
VAPOR_ERR_ARG = -2
VAPOR_ERR_STATE = -3
VAPOR_ERR_NOT_FOUND = -4
VAPOR_ERR_PERMISSION = -5
VAPOR_NO_EVENT = 1
FMT_RGBA8888 = 0

LOG_VERBOSE, LOG_DEBUG, LOG_INFO, LOG_WARN, LOG_ERROR = 2, 3, 4, 5, 6


class VaporConfig(Structure):
    _fields_ = [
        ("app_dir", c_char_p),
        ("private_dir", c_char_p),
        ("external_dir", c_char_p),
        ("width", c_int32),
        ("height", c_int32),
        ("enable_python", c_int32),
    ]


class VaporFramebuffer(Structure):
    _fields_ = [
        ("pixels", POINTER(c_uint8)),
        ("width", c_int32),
        ("height", c_int32),
        ("stride", c_int32),
        ("format", c_int32),
        ("fd", c_int32),
        ("generation", c_uint64),
    ]


class VaporRect(Structure):
    _fields_ = [
        ("x", c_int32),
        ("y", c_int32),
        ("w", c_int32),
        ("h", c_int32),
    ]


class VaporEvent(Structure):
    _fields_ = [
        ("type", c_int32),
        ("x", c_int32),
        ("y", c_int32),
        ("x2", c_int32),
        ("y2", c_int32),
        ("button", c_int32),
        ("action", c_int32),
        ("keycode", c_int32),
        ("timestamp_ms", c_uint64),
    ]


# C 扩展 init 函数签名: int (*)(VaporApi*)
EXT_INIT = CFUNCTYPE(c_int32, c_void_p)


def _unwrap(ref):
    """兼容 ctypes.byref(...) 传入：取回被引用的对象。"""
    return getattr(ref, "_obj", ref)


class _Fallback:
    """无原生库时的内存回退，保持 API 形态一致，便于逻辑开发。"""

    def __init__(self) -> None:
        self._w, self._h = 720, 1280
        self._buf = bytearray(self._w * self._h * 4)
        self._generation = 0
        self._events: list[VaporEvent] = []
        self._paths = ("", "", "")

    def vapor_abi_version(self): return VAPOR_ABI_VERSION
    def vapor_version(self, a, b, c):
        a[0], b[0], c[0] = 1, 0, 0
    def vapor_cpython_version(self): return b"3.15.2"
    def vapor_init(self, cfg):
        cfg = _unwrap(cfg)
        self._paths = (cfg.app_dir or b"", cfg.private_dir or b"", cfg.external_dir or b"")
        return VAPOR_OK
    def vapor_shutdown(self): return VAPOR_OK
    def vapor_fb_resize(self, w, h):
        self._w, self._h = w, h
        self._buf = bytearray(w * h * 4)
        return VAPOR_OK
    def vapor_fb_lock(self, out):
        out = _unwrap(out)
        out.pixels = (c_uint8 * len(self._buf)).from_buffer(self._buf)
        out.width, out.height = self._w, self._h
        out.stride = self._w * 4
        out.format, out.fd, out.generation = FMT_RGBA8888, -1, self._generation
        return VAPOR_OK
    def vapor_fb_unlock(self):
        self._generation += 1
        return VAPOR_OK
    def vapor_fb_present_dirty(self, rects, count):
        # 内存回退没有 GPU 上屏；保持接口一致即可。
        self._generation += 1
        return VAPOR_OK
    def vapor_fb_clear(self, rgba):
        r, g, b, a = (rgba >> 16) & 255, (rgba >> 8) & 255, rgba & 255, (rgba >> 24) & 255
        self._buf[:] = bytes((r, g, b, a)) * (self._w * self._h)
        return VAPOR_OK
    def vapor_poll_event(self, out):
        if not self._events:
            return VAPOR_NO_EVENT
        ev = self._events.pop(0)
        target = _unwrap(out)
        if isinstance(target, Structure):
            for name, *_ in target._fields_:
                setattr(target, name, getattr(ev, name))
        else:
            target[0] = ev
        return VAPOR_OK
    def vapor_event_count(self): return len(self._events)
    def vapor_set_title(self, title): return VAPOR_OK
    def vapor_set_bg_color(self, rgba): return VAPOR_OK
    def vapor_fs_app_dir(self): return self._paths[0]
    def vapor_fs_private_dir(self): return self._paths[1]
    def vapor_fs_external_dir(self): return self._paths[2]
    # v1.2：没有 Activity / 权限系统
    def vapor_activity(self): return 0
    def vapor_permission_poll(self, code): return -1


def _loaded_libvapor_path() -> str | None:
    """从 /proc/self/maps 找出进程里已加载的 libvapor.so 绝对路径。

    Android 上 libvapor.so 由 Java 的 System.loadLibrary 从 /data/app/.../lib/arm/
    加载，并不在 Python 的搜索目录里。用裸 soname 走 dlopen 未必能命中，而直接
    dlopen 这份已加载的绝对路径会返回同一个句柄——保证 Python 与做 EGL 上屏的是
    同一份 STATE，否则 Python 会在另一份（回退）帧缓冲上绘制，永远不上屏（黑屏）。
    """
    try:
        with open("/proc/self/maps", "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if "/libvapor.so" not in line:
                    continue
                # maps 行格式：addr perms offset dev inode  pathname（路径可能含空格）
                parts = line.rstrip("\n").split(None, 5)
                if len(parts) < 6:
                    continue
                path = parts[5].strip()
                if path.startswith("/") and os.path.exists(path):
                    return path
    except OSError:
        pass
    return None


def _candidate_paths() -> list[str]:
    env = os.environ.get("VAPOR_NATIVE_LIB")
    paths = []
    if env:
        paths.append(env)
    # 最优先：进程已加载的那份 libvapor.so（Android 关键）。
    loaded = _loaded_libvapor_path()
    if loaded:
        paths.append(loaded)
    here = os.path.dirname(os.path.abspath(__file__))
    for name in ("libvapor.so", "libvapor.dll", "libvapor.dylib"):
        paths.append(os.path.join(here, name))
        paths.append(os.path.join(here, "..", name))
    # 裸 soname 交给系统动态链接器按名称查找（不能当普通文件路径判断存在性）。
    paths += ["libvapor.so", "/data/local/tmp/libvapor.so"]
    return paths


_LIB = None
USING_FALLBACK = False


def _is_android() -> bool:
    """是否在 APK 内运行（而非桌面/CI）。

    APK 里 libvapor.so 由 Java System.loadLibrary 预加载，Python 侧只是 dlopen
    同一份；一旦这里失败就是真的运行时故障，不能静默回退（否则黑屏且无日志）。
    桌面/CI 无原生库是常态，仍允许内存回退以便纯 Python 测试。
    """
    if os.environ.get("VAPOR_ANDROID") == "1":
        return True
    return os.path.isfile("/system/build.prop") or os.path.isdir("/data/app")


def _report_native_failure(detail: str) -> None:
    """通过 C ABI 把原生库加载失败写进看门狗，让 Java 守护线程弹全屏日志。"""
    try:
        lib = ctypes.CDLL(None)  # 进程主程序（libvapor.so 已由 Java 加载进来）
        fn = getattr(lib, "vapor_report_crash", None)
        if fn is not None:
            fn.argtypes = [ctypes.c_int32, ctypes.c_char_p]
            fn.restype = None
            fn(2, detail.encode("utf-8", "replace"))  # 2 = LOG_ERROR
    except Exception:
        pass
    print("[rust.Vapor] 致命：原生 libvapor.so 不可用，APK 中禁止内存回退: " + detail,
          file=sys.stderr)


def _load():
    global _LIB, USING_FALLBACK
    if _LIB is not None:
        return _LIB
    errors = []
    for p in _candidate_paths():
        # 裸 soname（如 "libvapor.so"）不是文件路径，交给 dlopen 按名称/搜索路径解析；
        # 只有真实路径才用 os.path.exists 预过滤。此前把裸 soname 也过滤掉，导致
        # Android 上永远不会尝试加载已安装的 libvapor.so，静默掉进内存回退（黑屏）。
        is_bare = "/" not in p and "\\" not in p
        if not is_bare and not os.path.exists(p):
            continue
        try:
            lib = ctypes.CDLL(p)
            _bind(lib)
            _LIB = lib
            return lib
        except OSError as exc:  # pragma: no cover
            errors.append(f"{p}: {exc}")
            print(f"[rust.Vapor] 加载 {p} 失败: {exc}", file=sys.stderr)
    if _is_android():
        # APK 中禁止回退：原生库不可用 = 致命错误。上报后抛异常，
        # 由 Java 守护线程弹出全屏日志供复制，而不是黑屏。
        detail = "; ".join(errors) or "未找到原生 libvapor.so"
        _report_native_failure(detail)
        raise RuntimeError("Vapor 原生引擎不可用（APK 已禁用 Python 内存回退）: " + detail)
    USING_FALLBACK = True
    print("[rust.Vapor] 警告：未找到原生 libvapor.so，使用纯 Python 内存回退（不会上屏）",
          file=sys.stderr)
    _LIB = _Fallback()
    return _LIB


def _bind(lib: ctypes.CDLL) -> None:
    """按头文件顺序绑定所有导出函数（设置 argtypes/restype 保证指针宽度正确）。"""

    def bind(name, restype, argtypes):
        fn = getattr(lib, name)
        fn.restype = restype
        fn.argtypes = argtypes
        return fn

    bind("vapor_abi_version", c_int32, [])
    bind("vapor_version", None, [POINTER(c_int32)] * 3)
    bind("vapor_cpython_version", c_char_p, [])
    bind("vapor_init", c_int32, [POINTER(VaporConfig)])
    bind("vapor_shutdown", c_int32, [])
    bind("vapor_fb_lock", c_int32, [POINTER(VaporFramebuffer)])
    bind("vapor_fb_unlock", c_int32, [])
    bind("vapor_fb_resize", c_int32, [c_int32, c_int32])
    bind("vapor_fb_clear", c_int32, [c_uint32])
    # v1.2 追加：老版本库没有该符号时退回全帧路径。
    if hasattr(lib, "vapor_fb_present_dirty"):
        bind("vapor_fb_present_dirty", c_int32, [POINTER(VaporRect), c_int32])
    # 渲染缩放查询（可选）：老版本库缺失时按 1.0 处理。
    if hasattr(lib, "vapor_render_scale"):
        bind("vapor_render_scale", c_float, [])
    bind("vapor_poll_event", c_int32, [POINTER(VaporEvent)])
    bind("vapor_event_count", c_int32, [])
    bind("vapor_set_title", c_int32, [c_char_p])
    bind("vapor_set_bg_color", c_int32, [c_uint32])
    bind("vapor_fs_read", c_int32, [c_char_p, POINTER(POINTER(c_uint8)), POINTER(c_int32)])
    bind("vapor_fs_write", c_int32, [c_char_p, POINTER(c_uint8), c_int32])
    bind("vapor_fs_exists", c_int32, [c_char_p])
    bind("vapor_fs_list", c_int32, [c_char_p, c_char_p, c_int32])
    bind("vapor_fs_free", None, [POINTER(c_uint8)])
    bind("vapor_fs_app_dir", c_char_p, [])
    bind("vapor_fs_private_dir", c_char_p, [])
    bind("vapor_fs_external_dir", c_char_p, [])
    bind("vapor_py_init", c_int32, [c_char_p])
    bind("vapor_py_run_file", c_int32, [c_char_p])
    bind("vapor_py_eval", c_int32, [c_char_p])
    bind("vapor_py_install_requirements", c_int32, [c_char_p])
    bind("vapor_ext_load", c_int32, [c_char_p])
    bind("vapor_ext_load_c", c_int32, [c_char_p, c_char_p])
    bind("vapor_ext_load_py", c_int32, [c_char_p])
    bind("vapor_ext_symbol", c_void_p, [c_char_p])
    bind("vapor_log", None, [c_int32, c_char_p])
    bind("vapor_api", c_void_p, [])
    # JNI 桥接
    bind("vapor_jni_set_vm", c_int32, [c_void_p])
    bind("vapor_jni_get_vm", c_void_p, [])
    bind("vapor_jni_get_env", c_void_p, [])
    bind("vapor_jni_detach", c_int32, [])
    bind("vapor_jni_call", c_int32, [c_char_p, c_char_p, c_int32])
    bind("vapor_jni_release", c_int32, [c_int64])
    # v1.2 追加（可选）：Activity 句柄 + 运行时权限结果。
    # 老版本 libvapor 没有这些符号，用 hasattr 兼容而不是直接崩。
    for _name, _restype, _argtypes in (
        ("vapor_activity", c_int64, []),
        ("vapor_permission_poll", c_int32, [c_int32]),
    ):
        if hasattr(lib, _name):
            bind(_name, _restype, _argtypes)


def lib():
    """返回已绑定的原生库对象（原生不可用时返回内存回退对象）。"""
    return _load()
