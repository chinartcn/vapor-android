"""执行文档 4：音乐播放器核心（iTunes 归一 / 队列循环 / 自动下一首）。"""

from __future__ import annotations

import json
import os
import sys

import pytest

try:
    import Vapor  # noqa: F401
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Vapor.vos import music  # noqa: E402
from Vapor.vos import apps  # noqa: E402

_SAMPLE = {
    "resultCount": 3,
    "results": [
        {
            "trackId": 1,
            "trackName": "真的爱你",
            "artistName": "Beyond",
            "collectionName": "真的爱你",
            "artworkUrl100": "https://example.com/a/100x100bb.jpg",
            "previewUrl": "https://example.com/a.m4a",
            "trackTimeMillis": 210000,
        },
        {
            "trackId": 2,
            "trackName": "晴天",
            "artistName": "周杰伦",
            "collectionName": "叶惠美",
            "artworkUrl100": "https://example.com/b/100x100bb.jpg",
            "previewUrl": "https://example.com/b.m4a",
            "trackTimeMillis": 258000,
        },
        {
            "trackId": 3,
            "trackName": "无试听",
            "artistName": "未知",
            "collectionName": "无",
            "artworkUrl100": "https://example.com/c/100x100bb.jpg",
        },
    ],
}


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    music.reset_state()
    monkeypatch.setattr(music, "load_cover", lambda url: None)
    monkeypatch.setattr(music, "load_lyric", lambda track_id: None)
    yield
    music.reset_state()


def test_parse_itunes_fields_and_filter():
    songs = music.parse_itunes(json.dumps(_SAMPLE))
    assert len(songs) == 2
    first = songs[0]
    assert first["title"] == "真的爱你"
    assert first["artist"] == "Beyond"
    assert first["album"] == "真的爱你"
    assert first["url"] == "https://example.com/a.m4a"
    # trackTimeMillis 是整首时长（210s），试听只有 30 秒，不能混用。
    assert first["duration_ms"] == 30000
    assert songs[1]["duration_ms"] == 30000
    assert first["cover"] == "https://example.com/a/600x600bb.jpg"
    assert all(song["url"] for song in songs)


def test_play_initializes_preview_duration(monkeypatch):
    """切歌首帧进度条分母必须是 30 秒试听，而不是整首时长。"""
    monkeypatch.setattr(music, "_java",
                        lambda method, sig, args=None, ret="v", default=None: None)
    state = music.get_state()
    state["queue"].value = music.parse_itunes(json.dumps(_SAMPLE))

    music.play(0)

    assert state["duration_ms"].value == 30000
    assert music.progress_ratio() == 0.0


def test_reset_state_stops_search_watch(monkeypatch):
    """reset_state 必须停掉旧的 watch，否则每次重置都会累积 effect。"""
    stops = []
    real_watch = music.core.watch

    def tracking_watch(source, cb, **kwargs):
        stop = real_watch(source, cb, **kwargs)

        def tracked():
            stops.append(True)
            stop()
        return tracked

    monkeypatch.setattr(music.core, "watch", tracking_watch)

    music._ensure_search_ref()
    assert music._search_stop is not None

    music.reset_state()

    assert stops == [True]
    assert music._search_stop is None


def test_search_empty_query_skips_request(monkeypatch):
    calls = []
    monkeypatch.setattr(music, "_fetch", lambda q: calls.append(q) or [])
    state = music.get_state()

    assert music.search("   ") is None
    assert state["query"].value == ""
    assert calls == []


def test_parse_itunes_invalid_json_returns_empty():
    assert music.parse_itunes("") == []
    assert music.parse_itunes("not json") == []
    assert music.parse_itunes('{"results": []}') == []
    # 网关错误页等畸形结构：不得抛异常
    assert music.parse_itunes('{"results": "oops"}') == []
    assert music.parse_itunes('{"results": [1, null, "x"]}') == []
    assert music.parse_itunes("[1,2,3]") == []
    assert music.parse_itunes("[]") == []
    assert music.parse_itunes('[{"previewUrl":"http://x"}]') == []


def test_parse_itunes_guards_bad_field_types():
    songs = music.parse_itunes(json.dumps({"results": [
        {"previewUrl": 123, "trackTimeMillis": 30000},
        {"previewUrl": "http://x", "artworkUrl100": 123,
         "trackName": 7, "trackTimeMillis": "abc"},
        {"previewUrl": "http://y", "trackTimeMillis": -5},
    ]}))
    assert len(songs) == 2
    first, second = songs
    assert first["url"] == "http://x"
    assert first["cover"] == ""
    assert first["title"] == ""
    assert first["duration_ms"] == 30000
    assert second["url"] == "http://y"
    assert second["duration_ms"] == 30000


def _queue(n=3):
    return [
        {"id": i, "title": f"曲目{i}", "artist": "歌手", "album": "",
         "cover": "", "url": f"https://example.com/{i}.m4a",
         "duration_ms": 30000}
        for i in range(n)
    ]


def test_next_track_wraps_to_first(monkeypatch):
    played = []
    monkeypatch.setattr(music, "_java",
                        lambda method, sig, args=None, ret="v", default=None:
                        played.append((method, args)) if method == "playAudio" else None)
    state = music.get_state()
    state["queue"].value = _queue(3)
    state["index"].value = 2

    music.next_track()

    assert state["index"].value == 0
    assert state["playing"].value is True
    assert played and played[0][0] == "playAudio"
    assert played[0][1][0]["v"].endswith("/0.m4a")


def test_prev_track_wraps_to_last(monkeypatch):
    monkeypatch.setattr(music, "_java",
                        lambda method, sig, args=None, ret="v", default=None: None)
    state = music.get_state()
    state["queue"].value = _queue(3)
    state["index"].value = 0

    music.prev_track()

    assert state["index"].value == 2


def test_tick_poll_auto_advances_after_preview(monkeypatch):
    calls = {"play": 0}

    def fake_java(method, sig, args=None, ret="v", default=None):
        if method == "audioPosition":
            return 25000
        if method == "audioDuration":
            return 30000
        if method == "audioPlaying":
            return False
        if method == "playAudio":
            calls["play"] += 1
        return None

    monkeypatch.setattr(music, "_java", fake_java)
    state = music.get_state()
    state["queue"].value = _queue(2)
    state["index"].value = 0
    state["playing"].value = True
    state["duration_ms"].value = 30000

    music.tick_poll()

    assert state["index"].value == 1
    assert calls["play"] == 1
    # 切到下一首后进度归零
    assert state["position_ms"].value == 0


def test_tick_poll_throttles_to_100ms(monkeypatch):
    calls = []

    def fake_java(method, sig, args=None, ret="v", default=None):
        calls.append(method)
        if method == "audioPlaying":
            return False
        return 0 if ret in ("i", "l") else None

    monkeypatch.setattr(music, "_java", fake_java)
    state = music.get_state()
    state["queue"].value = _queue(1)

    music.tick_poll(1000.0)
    first = len(calls)
    assert first > 0

    music.tick_poll(1000.05)      # 不足 100ms，不轮询
    assert len(calls) == first

    music.tick_poll(1000.2)       # 超过 100ms，恢复轮询
    assert len(calls) > first


def test_tick_poll_ignores_user_pause(monkeypatch):
    def fake_java(method, sig, args=None, ret="v", default=None):
        if method == "audioPosition":
            return 25000
        if method == "audioDuration":
            return 30000
        if method == "audioPlaying":
            return False
        return None

    monkeypatch.setattr(music, "_java", fake_java)
    state = music.get_state()
    state["queue"].value = _queue(2)
    state["index"].value = 0
    state["playing"].value = False

    music.tick_poll()

    assert state["index"].value == 0


def test_get_state_registers_persistent_tick_once(monkeypatch):
    import Vapor.ui.app as appmod

    registered = []

    class _FakeApp:
        def on_tick(self, fn):
            registered.append(fn)

    monkeypatch.setattr(appmod.App, "current", _FakeApp(), raising=False)
    music.get_state()
    music.get_state()
    assert registered.count(music.tick_poll) == 1


def test_tick_poll_skips_on_playback_error(monkeypatch):
    def fake_java(method, sig, args=None, ret="v", default=None):
        if method == "consumeAudioError":
            return "MediaPlayer error 1/-1004"
        if method == "playAudio":
            return None
        return 0 if ret in ("i",) else None

    monkeypatch.setattr(music, "_java", fake_java)
    state = music.get_state()
    state["queue"].value = _queue(2)
    state["index"].value = 0
    state["playing"].value = True

    music.tick_poll()

    assert state["index"].value == 1
    assert state["error"].value


def test_music_app_registered():
    assert "MdMusicApp" in apps.__all__
    assert apps.MdMusicApp in apps.COMPONENTS
