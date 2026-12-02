"""框架层固化 API 的回归测试：bridge_call / BridgeSlot / throttle /
shared_state / persistent_tick。"""

import pytest

from Vapor import core, sdk


# ---------------------------------------------------------------- bridge_call

def test_bridge_call_returns_default_when_unavailable(monkeypatch):
    monkeypatch.setattr(sdk, "available", lambda: False)
    assert sdk.bridge_call("x", "()V", default="d") == "d"


def test_bridge_call_swallows_jni_exception(monkeypatch):
    monkeypatch.setattr(sdk, "available", lambda: True)
    monkeypatch.setattr(sdk, "find_class", lambda host: 1)

    def boom(*a, **kw):
        raise RuntimeError("jni")

    monkeypatch.setattr(sdk, "call_static", boom)
    assert sdk.bridge_call("x", "()V", default=7) == 7


def test_bridge_call_passes_through_value(monkeypatch):
    calls = {}
    monkeypatch.setattr(sdk, "available", lambda: True)
    monkeypatch.setattr(sdk, "find_class", lambda host: 9)

    def fake_static(cls, method, sig, args, ret="v"):
        calls.update(cls=cls, method=method, sig=sig, args=args, ret=ret)
        return {"v": "ok"}

    monkeypatch.setattr(sdk, "call_static", fake_static)
    assert sdk.bridge_call("m", "(I)V", [1], ret="l") == "ok"
    assert calls == {"cls": 9, "method": "m", "sig": "(I)V", "args": [1], "ret": "l"}


# ------------------------------------------------------------- MediaBridge

def test_media_bridge_methods_use_expected_signatures(monkeypatch):
    seen = []

    def fake(method, sig, args=None, ret="v", default=None, host=None):
        seen.append((method, sig))
        return default

    monkeypatch.setattr(sdk, "bridge_call", fake)
    sdk.MediaBridge.decode_wallpaper(256)
    sdk.MediaBridge.decode_url("http://x", 128)
    sdk.MediaBridge.take_photo()
    sdk.MediaBridge.consume_photo()
    sdk.MediaBridge.http_get("http://y")
    sdk.MediaBridge.play_audio("http://a")
    sdk.MediaBridge.pause_audio()
    sdk.MediaBridge.resume_audio()
    sdk.MediaBridge.consume_audio_error()
    sdk.MediaBridge.audio_position()
    sdk.MediaBridge.audio_duration()
    sdk.MediaBridge.audio_playing()

    assert seen == [
        ("decodeWallpaper", "(I)Ljava/lang/String;"),
        ("decodeUrlToRgba", "(Ljava/lang/String;I)Ljava/lang/String;"),
        ("takePhoto", "()V"),
        ("consumePhoto", "()Ljava/lang/String;"),
        ("httpGet", "(Ljava/lang/String;)Ljava/lang/String;"),
        ("playAudio", "(Ljava/lang/String;)V"),
        ("pauseAudio", "()V"),
        ("resumeAudio", "()V"),
        ("consumeAudioError", "()Ljava/lang/String;"),
        ("audioPosition", "()I"),
        ("audioDuration", "()I"),
        ("audioPlaying", "()Z"),
    ]


def test_launch_route_uses_route_slot(monkeypatch):
    calls = []

    def fake(method, sig, args=None, ret="v", default=None, host=None):
        calls.append((method, ret))
        return "/music"

    monkeypatch.setattr(sdk, "bridge_call", fake)
    assert sdk.launch_route() == "/music"
    assert calls == [("consumePendingRoute", "l")]


def test_launch_route_empty_when_no_slot_value(monkeypatch):
    monkeypatch.setattr(sdk, "bridge_call",
                        lambda *a, **kw: kw.get("default"))
    assert sdk.launch_route() == ""


def test_photo_slot_is_wired_in_apps():
    """防止 PHOTO_SLOT 再次退化为死代码：相册/壁纸拍照必须走槽。"""
    import pathlib
    src = pathlib.Path(sdk.__file__).with_name("vos").joinpath("apps.py").read_text("utf-8")
    assert "PHOTO_SLOT.get()" in src
    assert src.count("PHOTO_SLOT.get()") == 2
    assert sdk.PHOTO_SLOT.transform is not None


# --------------------------------------------------------------- BridgeSlot

def test_bridge_slot_get_and_transform(monkeypatch):
    values = ["payload", ""]

    monkeypatch.setattr(sdk, "bridge_call", lambda *a, **kw: values.pop(0))
    plain = sdk.BridgeSlot("t", "consumeX")
    assert plain.get() == "payload"
    assert plain.get(default="none") == "none"

    monkeypatch.setattr(sdk, "bridge_call", lambda *a, **kw: "4")
    slot = sdk.BridgeSlot("t", "consumeY", transform=int)
    assert slot.get() == 4


# ----------------------------------------------------------------- throttle

def test_throttle_limits_calls_and_resets():
    clock = [0.0]
    calls = []
    wrapped = core.throttle(lambda x: calls.append(x), 0.1, now=lambda: clock[0])

    wrapped(1)
    wrapped(2)          # 同一时刻第二次被节流
    assert calls == [1]

    clock[0] = 0.05
    wrapped(3)
    assert calls == [1]

    clock[0] = 0.2
    wrapped(4)
    assert calls == [1, 4]

    wrapped.reset()
    wrapped(5)
    assert calls == [1, 4, 5]


# ------------------------------------------------------------- shared_state

def test_shared_state_lazy_get_and_reset_hook():
    built = []
    hooked = []

    state = core.shared_state(lambda: built.append(1) or {"n": core.ref(0)},
                              reset_hook=lambda: hooked.append(1))
    a = state.get()
    assert state.get() is a
    assert built == [1]

    state.reset()
    assert hooked == [1]
    b = state.get()
    assert b is not a
    assert built == [1, 1]


# ---------------------------------------------------------- persistent_tick

class _FakeApp:
    def __init__(self):
        self.hooks = []

    def on_tick(self, fn):
        self.hooks.append(fn)
        return fn

    def off_tick(self, fn):
        if fn in self.hooks:
            self.hooks.remove(fn)


def test_persistent_tick_idempotent_and_migrates(monkeypatch):
    from Vapor.ui import app as appmod

    appmod._persistent_ticks.clear()
    app1, app2 = _FakeApp(), _FakeApp()
    monkeypatch.setattr(appmod.App, "current", app1)

    def poll(now):
        return None

    assert appmod.persistent_tick("music", poll) is poll
    appmod.persistent_tick("music", poll)
    assert app1.hooks == [poll]

    monkeypatch.setattr(appmod.App, "current", app2)
    appmod.persistent_tick("music", poll)
    assert app1.hooks == []
    assert app2.hooks == [poll]

    appmod.cancel_persistent_tick("music")
    assert app2.hooks == []
