"""Vapor 音乐核心：iTunes 搜索、播放队列、进度状态。全在 Python 应用层。

播放本身由宿主 Java 的 ``MediaPlayer`` 完成（``RendererActivity.playAudio``），
其余状态、封面解码与 UI 都在 Python；音频在切页后继续，因为模块级 ``_state``
不随页面销毁。
"""

from __future__ import annotations

import json
from urllib.parse import quote

from .. import core
from ..sdk import MediaBridge, arg_str, call_static, find_class

_ITUNES = ("https://itunes.apple.com/search?term={q}"
           "&media=music&entity=song&limit={n}&country=cn")
_HOST = "com/vapor/RendererActivity"

_state = None
_search_ref = None
_cover_gen = 0


def get_state():
    global _state
    if _state is None:
        _state = {
            "query": core.ref(""),
            "queue": core.ref([]),
            "index": core.ref(0),
            "playing": core.ref(False),
            "position_ms": core.ref(0),
            "duration_ms": core.ref(0),
            "cover": core.ref(None),      # (rgba, sw, sh)
            "lyric": core.ref([]),
        }
    return _state


def reset_state():
    """清空模块状态（测试隔离 / 诊断用）。"""
    global _state, _search_ref, _cover_gen
    _state = None
    _search_ref = None
    _cover_gen = 0


# ---------------------------------------------------------------------------
# iTunes 数据归一
# ---------------------------------------------------------------------------

def parse_itunes(json_text):
    """把 iTunes Search JSON 归一成播放队列条目；无 previewUrl 的项丢弃。"""
    try:
        data = json.loads(json_text or "{}")
    except (TypeError, ValueError):
        return []
    out = []
    for item in data.get("results", []) or []:
        url = item.get("previewUrl")
        if not url:
            continue
        out.append({
            "id": item.get("trackId"),
            "title": item.get("trackName", ""),
            "artist": item.get("artistName", ""),
            "album": item.get("collectionName", ""),
            "cover": (item.get("artworkUrl100") or "").replace("100x100bb", "600x600bb"),
            "url": url,
            "duration_ms": item.get("trackTimeMillis", 30000),
        })
    return out


# ---------------------------------------------------------------------------
# Java MediaPlayer 桥
# ---------------------------------------------------------------------------

def _java(method, sig, args=None, ret="v", default=None):
    """调用宿主静态方法；无 SDK / 调用失败时返回默认值，绝不拖垮 UI。"""
    try:
        cls = find_class(_HOST)
        res = call_static(cls, method, sig, list(args or []), ret=ret)
        return res.get("v", default)
    except Exception:
        return default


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
    global _search_ref
    if _search_ref is None:
        _search_ref = core.async_ref(_fetch, default=[])
        core.watch(lambda: _search_ref.value, _on_results)
    return _search_ref


def search(query: str):
    """按关键词搜索；快速连续搜索只认最后一次结果。"""
    st = get_state()
    st["query"].value = str(query or "")
    ref = _ensure_search_ref()
    ref.reload(st["query"].value)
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
    """每帧轮询进度；30 秒试听结束（isPlaying 变 False 且进度 >60%）自动下一首。"""
    st = get_state()
    if not st["queue"].value:
        return
    pos = int(_java("audioPosition", "()I", ret="i", default=0) or 0)
    dur = int(_java("audioDuration", "()I", ret="i", default=0) or 0)
    st["position_ms"].value = pos
    if dur > 0:
        st["duration_ms"].value = dur
    playing = bool(_java("audioPlaying", "()Z", ret="b", default=False))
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
