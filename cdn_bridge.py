#!/usr/bin/env python3
"""
精简版 B 站搜索源（供 MIoT 外部搜索源调用）：
- 只做两件事：搜索 B 站 + 把「鼓谱/舞蹈/翻唱/伴奏」等噪音排到后面，挑出原唱向的候选；
- 播放流地址直接调官方 GoMusicDL 插件的 /cast/stream-url 生成（官方 /stream 签名流链接）；
- 音频拉流、防盗链、转 MP3 全部交给官方链路（music-dl 后端 + MIoT /proxy/transcode）。
监听地址默认 127.0.0.1，端口 BRIDGE_PORT（默认 18099）。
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
BIND = os.environ.get("BRIDGE_BIND", "127.0.0.1")
LOCAL_PORT = os.environ.get("LISTEN_PORT", os.environ.get("PORT", "58091"))
SL_API = f"http://127.0.0.1:{LOCAL_PORT}/api/v1"
SL_USER = os.environ.get("ADMIN_USERNAME", "admin")
SL_PASS = os.environ.get("ADMIN_PASSWORD", "admin")

NOISE_WORDS = [
    "鼓谱", "动态鼓", "谱子", "曲谱", "简谱", "五线谱", "扒谱", "扒带",
    "舞蹈", "镜面", "翻跳", "练习室", "教程", "教学",
    "吉他", "钢琴", "古筝", "指弹", "弹唱", "纯音乐", "伴奏", "翻唱", "cover",
    "助眠", "白噪音", "一小时", "合集", "串烧", "reaction",
]

_CACHE = {}
_CACHE_LOCK = threading.Lock()
_TOK = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _norm(s):
    return re.sub(r"[\s\-_/（）()【】\[\]《》〈〉｜|、，,。.!！?？~～·'\"“”‘’]+", "", (s or "").lower())


def _attr(attrs, key):
    m = re.search(r'\bdata-' + key + r'="([^"]*)"', attrs) or re.search(r"\bdata-" + key + r"='([^']*)'", attrs)
    return html.unescape(m.group(1)) if m else ""


def search_bilibili(keyword, timeout=20):
    qs = ["q=" + urllib.parse.quote(keyword), "type=song", "page=1", "sources=bilibili"]
    url = GMD_BASE + "/search?" + "&".join(qs)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    txt = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")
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
        cards.append({
            "id": cid,
            "source": _attr(a, "source") or "bilibili",
            "name": _attr(a, "name"),
            "artist": _attr(a, "artist"),
            "album": _attr(a, "album"),
            "cover": _attr(a, "cover"),
            "duration": int(float(_attr(a, "duration") or 0)),
            "extra": ex,
        })
    return cards


def score_card(card, keyword):
    kw_norm = _norm(keyword)
    parts = [_norm(p) for p in re.split(r"[\s,，\-|丨]+", keyword) if len(_norm(p)) >= 1]
    name_n = _norm(card["name"])
    artist_n = _norm(card["artist"])
    combined = name_n + artist_n

    score = 0
    matched_name = False
    for p in parts:
        if not p:
            continue
        if name_n == p:
            score += 160
            matched_name = True
        elif p in name_n:
            score += 60
            matched_name = True
        if p in combined and p not in name_n:
            score += 20

    if len(parts) >= 2:
        head = parts[0]
        tail_parts = parts[1:]
        if head and head in name_n and any(tp in combined for tp in tail_parts):
            score += 180
        if artist_n and artist_n in kw_norm and artist_n in name_n:
            score += 40

    if not matched_name:
        score -= 40

    low_name = card["name"].lower()
    for w in NOISE_WORDS:
        if w.lower() in low_name and w not in keyword.lower():
            score -= 80

    dur = card.get("duration") or 0
    if dur:
        if dur < 100:
            score -= 60
        elif 140 <= dur <= 600:
            score += 25
    return score


def _get_sl_token(force=False):
    global _TOK
    with _CACHE_LOCK:
        if _TOK and not force:
            return _TOK
    body = json.dumps({"username": SL_USER, "password": SL_PASS}).encode()
    req = urllib.request.Request(SL_API + "/auth/login", data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read().decode("utf-8"))
    tok = d["access_token"]
    with _CACHE_LOCK:
        _TOK = tok
    return tok


def official_stream_url(card):
    """调官方 GoMusicDL 插件 /cast/stream-url 生成官方 /stream 流链接。"""
    item = {
        "id": card["id"],
        "source": card["source"] or "bilibili",
        "name": card["name"],
        "artist": card["artist"],
        "album": card["album"],
        "cover": card["cover"],
        "duration": card["duration"],
        "extra": card["extra"] or {},
    }
    body = json.dumps({"item": item}, ensure_ascii=False).encode("utf-8")
    for attempt in range(2):
        tok = _get_sl_token(force=(attempt == 1))
        req = urllib.request.Request(
            SL_API + "/jsplugin/go-music-dl/cast/stream-url",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + tok},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                d = json.loads(r.read().decode("utf-8", "ignore"))
            return d.get("url")
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                continue
            raise
    return None


def stream_url_resolves(url):
    """确认官方流链接能正常 302 到后端拉流地址（不实际下载音频）。"""
    op = urllib.request.build_opener(_NoRedirect())
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with op.open(req, timeout=8) as r:
            return 200 <= r.status < 400
    except urllib.error.HTTPError as e:
        return e.code in (301, 302, 307, 308) and bool(e.headers.get("Location"))
    except Exception:
        return False


def resolve_topone(keyword):
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(keyword)
        if hit and now - hit[0] < 600:
            return hit[1]

    result = None
    try:
        cards = search_bilibili(keyword, timeout=20)
        print(f"[cdn-bridge] bilibili cards={len(cards)} for {keyword!r}", flush=True)
        ranked = sorted(cards, key=lambda c: score_card(c, keyword), reverse=True)
        tried = 0
        for c in ranked[:10]:
            sc = score_card(c, keyword)
            if sc < 60:
                continue
            if tried >= 5:
                break
            tried += 1
            try:
                u = official_stream_url(c)
            except Exception as e:
                print(f"[cdn-bridge] official stream-url err: {str(e)[:120]}", flush=True)
                continue
            if not u or not u.startswith("http"):
                continue
            if not stream_url_resolves(u):
                print(f"[cdn-bridge] official stream url not resolvable for {c['name']}", flush=True)
                continue
            result = {
                "title": c["name"],
                "artist": c["artist"],
                "album": c["album"] or None,
                "duration": c["duration"] or None,
                "cover_url": c["cover"] or None,
                "url": u,
            }
            print(f"[cdn-bridge] picked(score={sc}) {c['name']} -> official stream url", flush=True)
            break
    except Exception as e:
        print(f"[cdn-bridge] search error: {e}", flush=True)

    payload = {"code": 0, "msg": "ok", "data": result} if result else {"code": 404, "msg": "not found", "data": None}
    with _CACHE_LOCK:
        _CACHE[keyword] = (now, payload)
        if len(_CACHE) > 300:
            for k in list(_CACHE.keys())[:-150]:
                _CACHE.pop(k, None)
    return payload


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _reply(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._reply({"status": "ok"})

    def do_POST(self):
        if self.path not in ("/topone", "/api/search/topone"):
            self._reply({"code": 404, "msg": "not found", "data": None}, 404)
            return
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            try:
                data = json.loads(raw) if raw else {}
            except Exception:
                data = {"keyword": raw}
            kw = (data.get("keyword") or data.get("query") or data.get("q") or "").strip()
            if not kw:
                self._reply({"code": 400, "msg": "missing keyword", "data": None}, 200)
                return
            t0 = time.time()
            res = resolve_topone(kw)
            dt = round(time.time() - t0, 2)
            print(f"[cdn-bridge] kw={kw!r} hit={bool(res.get('data'))} dt={dt}s", flush=True)
            self._reply(res, 200)
        except Exception as e:
            self._reply({"code": 500, "msg": str(e), "data": None}, 200)


if __name__ == "__main__":
    print(f"[cdn-bridge] listening on {BIND}:{PORT}, GMD_BASE={GMD_BASE}, SL_API={SL_API}", flush=True)
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()
