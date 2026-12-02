"""Vapor 音乐核心：iTunes 搜索、播放队列、进度状态。全在 Python 应用层。

播放本身由宿主 Java 的 ``MediaPlayer`` 完成（``RendererActivity.playAudio``），
其余状态、封面解码与 UI 都在 Python；音频在切页后继续，因为模块级 ``_state``
不随页面销毁。
"""

from __future__ import annotations

import json
import time
from urllib.parse import quote

from .. import core
from ..sdk import AUDIO_ERROR_SLOT, MediaBridge, arg_str

_ITUNES = ("https://itunes.apple.com/search?term={q}"
           "&media=music&entity=song&limit={n}&country=cn")
# iTunes 只提供 30 秒试听，trackTimeMillis 是整首时长，不能当播放时长用。
_PREVIEW_MS = 30000
_POLL_MIN_S = 0.1      # 进度轮询降频：每 100ms 一次，而不是每帧 3 次 JNI

_search_ref = None
_search_stop = None     # core.watch 的停止函数，reset_state 时必须调用
_cover_gen = 0
_poll_clock = [0.0]     # 可注入时钟，供 tick_poll(now) 的测试使用
_poll_allow = core.throttle(lambda: True, _POLL_MIN_S, now=lambda: _poll_clock[0])


def _reset_extras():
    """shared_state.reset() 的应用侧清理：停 watch、清搜索/封面/节流游标。"""
    global _search_ref, _search_stop, _cover_gen
    if _search_stop is not None:
        _search_stop()
        _search_stop = None
    _search_ref = None
    _cover_gen = 0
    _poll_clock[0] = 0.0
    _poll_allow.reset()


_state = core.shared_state(
    lambda: {
        "query": core.ref(""),
        "queue": core.ref([]),
        "index": core.ref(0),
        "playing": core.ref(False),
        "position_ms": core.ref(0),
        "duration_ms": core.ref(0),
        "cover": core.ref(None),      # (rgba, sw, sh)
        "lyric": core.ref([]),
        "error": core.ref(""),        # 最近一次播放失败信息（成功后清空）
    },
    reset_hook=_reset_extras,
)


def get_state():
    st = _state.get()
    _ensure_tick()
    return st


def reset_state():
    """清空模块状态（测试隔离 / 诊断用）。"""
    _state.reset()


def _ensure_tick():
    """兼容薄壳：转调框架级 persistent_tick，不随音乐页销毁而注销。"""
    from ..ui.app import persistent_tick
    persistent_tick("music.poll", tick_poll)


# ---------------------------------------------------------------------------
# iTunes 数据归一
# ---------------------------------------------------------------------------

def _as_text(value):
    return value if isinstance(value, str) else ""


def parse_itunes(json_text):
    """把 iTunes Search JSON 归一成播放队列条目；无有效 previewUrl 的项丢弃。

    对网关错误页等畸形 JSON（顶层数组、results 非列表、元素为 null、字段类型
    错误）做防御：一律忽略而不抛异常，避免搜索失败冒泡成崩溃。
    """
    try:
        data = json.loads(json_text or "{}")
    except (TypeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    items = data.get("results")
    if not isinstance(items, list):
        return []
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get("previewUrl")
        if not isinstance(url, str) or not url:
            continue
        cover = _as_text(item.get("artworkUrl100"))
        out.append({
            "id": item.get("trackId"),
            "title": _as_text(item.get("trackName")),
            "artist": _as_text(item.get("artistName")),
            "album": _as_text(item.get("collectionName")),
            "cover": cover.replace("100x100bb", "600x600bb"),
            "url": url,
            # 试听时长固定 30 秒；真实值以 Java audioDuration() 轮询结果为准。
            "duration_ms": _PREVIEW_MS,
        })
    return out


# ---------------------------------------------------------------------------
# Java MediaPlayer 桥
# ---------------------------------------------------------------------------

def _java(method, sig, args=None, ret="v", default=None):
    """兼容薄壳：把旧 method 调用映射到 MediaBridge 的正式方法。

    保留此函数是为了不破坏按 method 名 patch 的既有测试；
    它本身不再直接调 find_class/call_static，JNI 签名契约集中在 sdk.py。
    """
    _map = {
        "playAudio": lambda: MediaBridge.play_audio(_arg_text(args)),
        "pauseAudio": MediaBridge.pause_audio,
        "resumeAudio": MediaBridge.resume_audio,
        "consumeAudioError": AUDIO_ERROR_SLOT.get,
        "audioPosition": MediaBridge.audio_position,
        "audioDuration": MediaBridge.audio_duration,
        "audioPlaying": MediaBridge.audio_playing,
    }
    fn = _map.get(method)
    if fn is None:
        return default
    try:
        return fn()
    except Exception:
        return default


def _arg_text(args):
    """从旧的 JNI args 形态里取出第一个字符串参数。"""
    try:
        return str((args or [0])[0].get("v", ""))
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# 搜索（core.async_ref 后台加载 + 代次防竞态）
# ---------------------------------------------------------------------------

def _fetch(query):
    url = _ITUNES.format(q=quote(str(query or "")), n=20)
    return parse_itunes(MediaBridge.http_get(url))


def _on_results(new_value, _old):
    st = get_state()
    songs = list(new_value or [])
    st["queue"].value = songs
    st["index"].value = 0
    st["position_ms"].value = 0
    st["cover"].value = None
    if songs:
        st["duration_ms"].value = songs[0].get("duration_ms", 30000)
        play(0)
    else:
        st["playing"].value = False
        st["duration_ms"].value = 0
        st["lyric"].value = []


def _ensure_search_ref():
    global _search_ref, _search_stop
    if _search_ref is None:
        _search_ref = core.async_ref(_fetch, default=[])
        _search_stop = core.watch(lambda: _search_ref.value, _on_results)
    return _search_ref


def search(query: str):
    """按关键词搜索；快速连续搜索只认最后一次结果。"""
    q = str(query or "").strip()
    st = get_state()
    st["query"].value = q
    if not q:                       # 空关键词不请求 iTunes（否则会返回默认热榜）
        return None
    ref = _ensure_search_ref()
    ref.reload(q)
    return ref


def search_loading() -> bool:
    return bool(_search_ref is not None and _search_ref.loading)


def search_error() -> str:
    return _search_ref.error if _search_ref is not None else ""


def status_text() -> str:
    if search_loading():
        return "正在搜索…"
    if search_error():
        return "搜索失败，请检查网络"
    st = get_state()
    if not st["queue"].value:
        if st["query"].value:
            return "没有找到可试听的歌曲"
        return "搜索歌曲，在线试听 30 秒"
    if st["error"].value and not st["playing"].value:
        return "播放失败，已尝试跳过"
    return "正在播放 · 30 秒试听" if st["playing"].value else "已暂停 · 30 秒试听"


# ---------------------------------------------------------------------------
# 播放控制
# ---------------------------------------------------------------------------

def play(index=None):
    st = get_state()
    queue = st["queue"].value or []
    if not queue:
        return
    if index is not None:
        st["index"].value = int(index) % len(queue)
    i = st["index"].value
    track = queue[i]
    _java("playAudio", "(Ljava/lang/String;)V", [arg_str(track.get("url", ""))])
    st["playing"].value = True
    st["duration_ms"].value = int(track.get("duration_ms") or 30000)
    st["position_ms"].value = 0
    load_cover(track.get("cover"))
    load_lyric(track.get("id"))


def play_track(track):
    """按条目（或 trackId）在队列里定位并播放。"""
    queue = get_state()["queue"].value or []
    track_id = (track or {}).get("id")
    for i, item in enumerate(queue):
        if item is track or (track_id is not None and item.get("id") == track_id):
            play(i)
            return


def is_current(track_id):
    st = get_state()
    queue = st["queue"].value or []
    if not queue:
        return False
    i = min(st["index"].value, len(queue) - 1)
    return queue[i].get("id") == track_id


def next_track():
    st = get_state()
    queue = st["queue"].value or []
    if queue:
        play((st["index"].value + 1) % len(queue))


def prev_track():
    st = get_state()
    queue = st["queue"].value or []
    if queue:
        play((st["index"].value - 1) % len(queue))


def toggle():
    st = get_state()
    if st["playing"].value:
        _java("pauseAudio", "()V")
        st["playing"].value = False
    else:
        _java("resumeAudio", "()V")
        st["playing"].value = True


def tick_poll(_now=None):
    """轮询进度（100ms 一次）；试听结束自动下一首。"""
    st = get_state()
    if not st["queue"].value:
        return
    _poll_clock[0] = time.monotonic() if _now is None else float(_now)
    if not _poll_allow():          # core.throttle：100ms 内最多轮询一次
        return
    # 播放失败：Java 侧记录错误 → 本帧停表并跳到下一首，避免 UI 永远"正在播放"。
    err = _java("consumeAudioError", "()Ljava/lang/String;", ret="l", default="") or ""
    if err:
        st["error"].value = str(err)
        st["playing"].value = False
        next_track()
        return
    pos = int(_java("audioPosition", "()I", ret="i", default=0) or 0)
    dur = int(_java("audioDuration", "()I", ret="i", default=0) or 0)
    st["position_ms"].value = pos
    if dur > 0:
        st["duration_ms"].value = dur
    playing = bool(_java("audioPlaying", "()Z", ret="b", default=False))
    if playing and st["error"].value:
        st["error"].value = ""      # 真正出声后清掉上一次失败提示
    if st["playing"].value and not playing and dur > 0 and pos > dur * 0.6:
        next_track()


# ---------------------------------------------------------------------------
# 封面 / 歌词
# ---------------------------------------------------------------------------

def load_cover(url):
    """后台下载并解码封面（8 字节头 + RGBA），主线程写回 state。"""
    global _cover_gen
    if not url:
        get_state()["cover"].value = None
        return
    _cover_gen += 1
    gen = _cover_gen

    def loader():
        return MediaBridge.split_image(MediaBridge.decode_url(url, 512))

    def _then(image):
        if gen != _cover_gen:
            return  # 已切歌，丢弃过期封面
        get_state()["cover"].value = image

    core.task(loader, then=_then)


def load_lyric(track_id):
    """iTunes 不返回歌词；首版留空，界面显示暂无歌词。"""
    get_state()["lyric"].value = []


# ---------------------------------------------------------------------------
# UI 取值辅助
# ---------------------------------------------------------------------------

def current_field(key):
    st = get_state()
    queue = st["queue"].value or []
    if not queue:
        return "未在播放" if key == "title" else ""
    track = queue[min(st["index"].value, len(queue) - 1)]
    return str(track.get(key, "") or "")


def progress_ratio():
    st = get_state()
    duration = max(1, int(st["duration_ms"].value or 0))
    return max(0.0, min(1.0, float(st["position_ms"].value or 0) / duration))


def format_ms(ms):
    total = max(0, int(ms or 0)) // 1000
    return f"{total // 60}:{total % 60:02d}"
