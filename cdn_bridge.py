#!/usr/bin/env python3
"""
CDN 直链搜索桥：供 Songloft MIoT 插件的 external_search_sources (topone 契约) 调用。
原理：
1. 调本机 music-dl 后端搜索（HTML 卡片解析）；
2. 按「歌名/歌手匹配度 + 源优先级」排序候选；
3. 调 music-dl /inspect 解析出真实 CDN 直链（带服务端可用性预检）；
4. 再做一次「无任何自定义头」的裸拉自检（排除试听片段 preview_only / HTML 防盗链页）；
5. 把真实 CDN 直链直接返回给 MIoT，由小爱音箱在国内直连 CDN 播放（不经过 HF 中转音频）。
仅依赖 Python 3 标准库。
"""
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GMD_BASE = os.environ.get("GMD_BASE", "http://127.0.0.1:18080/music").rstrip("/")
PORT = int(os.environ.get("BRIDGE_PORT", "18099"))
# kuwo / migu 原唱命中率与直链质量实测最好，kugou / netease / qianqian / qq 依次备选
SEARCH_SOURCES = ["kuwo", "migu", "kugou", "netease", "qianqian"]
SRC_ORDER = {"kuwo": 0, "migu": 1, "kugou": 2, "qianqian": 3, "netease": 4}

_CACHE = {}
_CACHE_LOCK = threading.Lock()
CACHE_TTL = 1800  # 30 min


def _attr(attrs, key):
    m = re.search(r'\bdata-' + key + r'="([^"]*)"', attrs) or re.search(
        r"\bdata-" + key + r"='([^']*)'", attrs
    )
    return html.unescape(m.group(1)) if m else ""


def search_cards(keyword, timeout=20):
    qs = ["q=" + urllib.parse.quote(keyword), "type=song", "page=1", "page_size=50"]
    qs += ["sources=" + urllib.parse.quote(s) for s in SEARCH_SOURCES]
    url = f"{GMD_BASE}/search?" + "&".join(qs)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        txt = r.read().decode("utf-8", "ignore")
    cards = []
    for m in re.finditer(r'<li\s+class="song-card"([^>]*)>', txt):
        a = m.group(1)
        cid = _attr(a, "id")
        if not cid:
            continue
        ex = {}
        raw = _attr(a, "extra")
        if raw:
            try:
                ex = json.loads(raw)
            except Exception:
                ex = {}
        try:
            dur = int(float(_attr(a, "duration") or 0))
        except Exception:
            dur = 0
        cards.append({
            "id": cid,
            "source": _attr(a, "source"),
            "name": _attr(a, "name"),
            "artist": _attr(a, "artist"),
            "album": _attr(a, "album"),
            "cover": _attr(a, "cover"),
            "duration": dur,
            "extra": ex,
        })
    return cards


def _norm(s):
    return re.sub(r"[\s\-_（）()【】\[\]《》<>·,，.。!！?？:：'\"“”‘’~～]", "", (s or "").lower())


def score_card(card, keyword):
    kw_norm = _norm(keyword)
    parts = [_norm(p) for p in re.split(r"[\s,，\-]+", keyword) if len(_norm(p)) >= 1]
    name_n = _norm(card["name"])
    artist_n = _norm(card["artist"])

    score = 0
    # 歌手匹配是区分「原唱」和「翻唱」的核心信号
    if artist_n and artist_n in kw_norm:
        score += 100
    # 歌名匹配
    matched_name_part = False
    for p in parts:
        if not p:
            continue
        if name_n == p:
            score = max(score, 100) + 80
            matched_name_part = True
        elif len(p) >= 2 and p in name_n:
            score = max(score, 50) + 60
            matched_name_part = True
    if not matched_name_part:
        # 搜索词里的某个片段出现在歌名里（例如用户说"周杰伦晴天"粘连）
        if len(kw_norm) >= 2 and kw_norm in name_n:
            score += 50
            matched_name_part = True
        else:
            score -= 40

    # 源优先级微调
    score += (10 - SRC_ORDER.get(card["source"], 9))

    # 软性降权非标准录音室版本
    low_name = card["name"].lower()
    for bad in ("live", "伴奏", "翻唱", "dj版", "加速", "降调", "铃声"):
        if bad in low_name:
            score -= 20
    if card["duration"] and card["duration"] < 50:
        score -= 50
    return score


def inspect_url(song, timeout=10):
    ex = urllib.parse.quote(json.dumps(song["extra"], ensure_ascii=False))
    u = (
        f"{GMD_BASE}/inspect?id={urllib.parse.quote(str(song['id']))}"
        f"&source={urllib.parse.quote(song['source'])}"
        f"&duration={song['duration']}&extra={ex}"
    )
    req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def bare_pull_ok(url, timeout=5):
    """模拟音箱裸拉：不带 Referer、不带自定义 UA，只取前 16KB 验证是音频流。"""
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            chunk = r.read(16384)
            if len(chunk) < 1024:
                return False
            head = chunk.lstrip()[:32].lower()
            if head.startswith(b"<") or b"<html" in head or b"<!doctype" in head:
                return False
            return True
    except Exception:
        return False


def resolve_topone(keyword):
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(keyword)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]

    result = None
    try:
        cards = search_cards(keyword, timeout=18)
        cards = [c for c in cards if c["source"] in SRC_ORDER]
        cards.sort(key=lambda c: score_card(c, keyword), reverse=True)
        tried = 0
        for c in cards:
            if tried >= 6:
                break
            # 歌名完全跑偏的不浪费请求
            if score_card(c, keyword) < 10:
                continue
            tried += 1
            try:
                ins = inspect_url(c, timeout=8)
            except Exception:
                continue
            if not ins.get("valid") or ins.get("preview_only"):
                continue
            u = ins.get("url")
            if not u or not u.startswith(("http://", "https://")):
                continue
            if bare_pull_ok(u, timeout=5):
                result = {
                    "title": c["name"],
                    "artist": c["artist"],
                    "album": c["album"] or None,
                    "duration": c["duration"] or None,
                    "cover_url": c["cover"] or None,
                    "url": u,
                }
                break
    except Exception as e:
        print(f"[cdn-bridge] search error for {keyword}: {e}", flush=True)

    payload = {"code": 0, "msg": "ok", "data": result} if result else {"code": 404, "msg": "not found", "data": None}
    with _CACHE_LOCK:
        _CACHE[keyword] = (now, payload)
        if len(_CACHE) > 500:
            for k in list(_CACHE.keys())[:-200]:
                _CACHE.pop(k, None)
    return payload


class Handler(BaseHTTPRequestHandler):
    def _reply(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/healthz", "/"):
            self._reply({"ok": True})
        else:
            self._reply({"error": "not found"}, 404)

    def do_POST(self):
        if self.path not in ("/topone", "/api/search/topone"):
            self._reply({"error": "not found"}, 404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8"))
            kw = (data.get("keyword") or "").strip()
            if not kw:
                self._reply({"code": 400, "msg": "missing keyword", "data": None}, 400)
                return
            t0 = time.time()
            res = resolve_topone(kw)
            dt = round(time.time() - t0, 2)
            print(f"[cdn-bridge] kw={kw!r} hit={bool(res.get('data'))} dt={dt}s", flush=True)
            self._reply(res, 200)
        except Exception as e:
            self._reply({"code": 500, "msg": str(e), "data": None}, 500)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    bind = os.environ.get("BRIDGE_BIND", "127.0.0.1")
    print(f"[cdn-bridge] listening on {bind}:{PORT}, GMD_BASE={GMD_BASE}", flush=True)
    ThreadingHTTPServer((bind, PORT), Handler).serve_forever()
