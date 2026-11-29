"""崩溃看护 C ABI 单测：心跳 / 崩溃上报 / 取走。

本机用已构建的 libvapor.so（含看护符号）验证；符号缺失时跳过。
"""

from __future__ import annotations

import ctypes
import os

import pytest

from rust import _abi


def _lib():
    lib = _abi.lib()
    for name in ("vapor_heartbeat_age_ms", "vapor_report_crash",
                 "vapor_take_crash", "vapor_watchdog_ready"):
        if not hasattr(lib, name):
            pytest.skip(f"libvapor.so 缺少看护符号 {name}")
    return lib


def test_heartbeat_before_ready_is_zero():
    lib = _lib()
    lib.vapor_watchdog_ready.argtypes = [ctypes.c_int32]
    lib.vapor_watchdog_ready.restype = None
    lib.vapor_watchdog_ready(0)                    # 标记未就绪
    lib.vapor_heartbeat_age_ms.restype = ctypes.c_int64
    assert lib.vapor_heartbeat_age_ms() == 0       # 未就绪 -> 0（守护线程跳过）


def test_heartbeat_after_ready_is_small():
    lib = _lib()
    lib.vapor_watchdog_ready(1)                    # 就绪并起跳
    lib.vapor_heartbeat_age_ms.restype = ctypes.c_int64
    age = lib.vapor_heartbeat_age_ms()
    assert 0 <= age < 5000                         # 刚起跳，年龄很小


def test_report_and_take_crash():
    lib = _lib()
    lib.vapor_report_crash.argtypes = [ctypes.c_int32, ctypes.c_char_p]
    lib.vapor_report_crash.restype = None
    lib.vapor_take_crash.argtypes = [
        ctypes.POINTER(ctypes.c_int32), ctypes.c_char_p, ctypes.c_int32]
    lib.vapor_take_crash.restype = ctypes.c_int32

    lib.vapor_report_crash(2, b"unit-test crash \xe4\xb8\xad\xe6\x96\x87")  # LOG_ERROR + 中文
    level = ctypes.c_int32(0)
    buf = ctypes.create_string_buffer(256)
    n = lib.vapor_take_crash(ctypes.byref(level), buf, 256)
    assert n > 1
    assert level.value == 2
    assert "unit-test crash" in buf.value.decode("utf-8")

    # 取走后应为空
    n2 = lib.vapor_take_crash(ctypes.byref(level), buf, 256)
    assert n2 == 0


def test_take_crash_query_size_with_null_buf():
    lib = _lib()
    lib.vapor_report_crash.argtypes = [ctypes.c_int32, ctypes.c_char_p]
    lib.vapor_report_crash.restype = None
    lib.vapor_take_crash.argtypes = [
        ctypes.POINTER(ctypes.c_int32), ctypes.c_char_p, ctypes.c_int32]
    lib.vapor_take_crash.restype = ctypes.c_int32

    lib.vapor_report_crash(2, b"need buffer")
    need = lib.vapor_take_crash(None, None, 0)
    assert need > len("need buffer")   # 返回所需缓冲大小
