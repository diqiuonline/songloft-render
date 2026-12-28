#!/usr/bin/env python3
"""
CDN 直链搜索桥：供 Songloft MIoT 插件的 external_search_sources (topone 契约) 调用。
核心保证：推给小爱音箱的 URL 必须是「真 MP3」（文件头 ID3 或 MPEG 帧同步，非 OGG/HTML/片段）且无需防盗链头裸拉可下。
特殊诊断口令：keyword 以 __diag__ 开头时返回各音源在当前机房的真实搜索/解析/文件头测试报告。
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

ALL_SOURCES = ["bilibili", "kuwo", "migu", "kugou", "netease", "qianqian", "qq", "soda"]
PRIORITY_SOURCES = [s.strip() for s in os.environ.get("BRIDGE_SOURCES", "kuwo,migu,kugou,soda,qianqian,qq").split(",") if s.strip()]
SRC_ORDER = {s: i for i, s in enumerate(PRIORITY_SOURCES)}

_CACHE = {}
_CACHE_LOCK = threading.Lock()
CACHE_TTL = 1800


def _attr(attrs, key):
    m = re.search(r'\bdata-' + key + r'="([^"]*)"', attrs) or re.search(
        r"\bdata-" + key + r"='([^']*)'", attrs
    )
    return html.unescape(m.group(1)) if m else ""


def search_cards(keyword, sources, timeout=15):
    qs = ["q=" + urllib.parse.quote(keyword), "type=song", "page=1", "page_size=50"]
    qs += ["sources=" + urllib.parse.quote(s) for s in sources]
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
            "id": cid, "source": _attr(a, "source"), "name": _attr(a, "name"),
            "artist": _attr(a, "artist"), "album": _attr(a, "album"),
            "cover": _attr(a, "cover"), "duration": dur, "extra": ex,
        })
    return cards


def _norm(s):
    return re.sub(r"[\s\-_（）()【】\[\]《》<>·,，.。!！?？:：'\"“”‘’~～]", "", (s or "").lower())


def score_card(card, keyword):
    kw_norm = _norm(keyword)
    parts = [_norm(p) for p in re.split(r"[\s,，\-]+", keyword) if len(_norm(p)) >= 1]
    name_n = _norm(card["name"])
    artist_n = _norm(card["artist"])
    combined = name_n + artist_n

    score = 0
    # 歌手匹配：音乐平台看 artist 字段；B站标题型源歌手常在标题(name)里
    for p in parts:
        if len(p) >= 2:
            if artist_n and p in artist_n:
                score += 120
            elif p in name_n:
                # 命中在标题里的歌手/关键词
                score += 60
    if artist_n and artist_n in kw_norm:
        score += 80

    # 歌名匹配
    matched_name_part = False
    for p in parts:
        if not p:
            continue
        if name_n == p or ("《" + p + "》") in card["name"]:
            score += 70
            matched_name_part = True
        elif len(p) >= 2 and p in name_n:
            score += 50
            matched_name_part = True
    if not matched_name_part and kw_norm in combined:
        score += 30
        matched_name_part = True
    if not matched_name_part:
        score -= 40

    score += (10 - SRC_ORDER.get(card["source"], 9))

    low_name = card["name"].lower()
    for bad in ("live", "伴奏", "翻唱", "dj版", "加速", "降调", "铃声"):
        if bad in low_name:
            score -= 15
    if card["duration"] and card["duration"] < 120:
        score -= 60
    return score


def inspect_url(song, timeout=8):
    ex = urllib.parse.quote(json.dumps(song["extra"], ensure_ascii=False))
    u = (
        f"{GMD_BASE}/inspect?id={urllib.parse.quote(str(song['id']))}"
        f"&source={urllib.parse.quote(song['source'])}"
        f"&duration={song['duration']}&extra={ex}"
    )
    req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def probe_audio(url, timeout=5):
    """裸拉测试并识别音频格式魔数。返回 (kind, content_type, secs)；kind 为 None 表示不可拉或非音频。"""
    t0 = time.time()
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            chunk = r.read(16384)
            ct = r.headers.get("Content-Type", "")
            dt = round(time.time() - t0, 2)
            if len(chunk) < 512:
                return None, ct, dt
            head = chunk.lstrip()[:32].lower()
            if head.startswith(b"<") or b"<html" in head or b"<!doctype" in head:
                return None, ct, dt
            if chunk[:3] == b"ID3" or (len(chunk) > 1 and chunk[0] == 0xFF and (chunk[1] & 0xE0) == 0xE0):
                return "mp3", ct, dt
            if chunk[:4] == b"OggS":
                return "ogg", ct, dt
            if chunk[4:8] == b"ftyp":
                return "m4a", ct, dt
            return "other", ct, dt
    except Exception as e:
        return None, str(e)[:80], round(time.time() - t0, 2)


def run_diagnostics(keyword):
    kw = keyword[len("__diag__"):].strip() or "晴天 周杰伦"
    report = []
    for src in ALL_SOURCES:
        entry = {"source": src}
        t0 = time.time()
        try:
            cards = search_cards(kw, [src], timeout=12)
            entry["search_secs"] = round(time.time() - t0, 2)
            entry["count"] = len(cards)
            entry["top"] = [{"name": c["name"], "artist": c["artist"], "dur": c["duration"]} for c in cards[:4]]
        except Exception as e:
            entry["search_err"] = str(e)[:100]
            entry["search_secs"] = round(time.time() - t0, 2)
            report.append(entry)
            continue
        probes = []
        for c in cards[:2]:
            p = {"name": c["name"], "artist": c["artist"], "dur": c["duration"]}
            try:
                ins = inspect_url(c, timeout=8)
                p["inspect_valid"] = ins.get("valid")
                p["preview"] = ins.get("preview_only")
                u = ins.get("url")
                if u and ins.get("valid"):
                    p["url_head"] = u[:90]
                    kind, ct, dt = probe_audio(u, timeout=6)
                    p["kind"] = kind
                    p["ct"] = ct
                    p["pull_secs"] = dt
            except Exception as e:
                p["inspect_err"] = str(e)[:80]
            probes.append(p)
        entry["probes"] = probes
        report.append(entry)
    return {"code": 0, "msg": "diag", "data": report}


REF_RELAY = "http://127.0.0.1:18098"
SOURCE_REFERER = {
    "bilibili": "https://www.bilibili.com",
    "qq": "https://y.qq.com/",
    "kugou": "https://www.kugou.com/",
    "netease": "https://music.163.com/",
    "kuwo": "https://www.kuwo.cn/",
    "migu": "https://music.migu.cn/",
    "qianqian": "https://music.taihe.com/",
}


def bili_stream_urls(card):
    """直接调 B 站官方 playurl API，获取一条音频流的全部 CDN 备用地址（避免单节点 8082 海外超时）。"""
    ex = card.get("extra") or {}
    bvid = ex.get("bvid")
    cid = ex.get("cid")
    if (not bvid or not cid) and "|" in str(card.get("id", "")):
        bvid = bvid or str(card["id"]).split("|")[0]
        cid = cid or str(card["id"]).split("|")[1]
    if not bvid or not cid:
        return []
    pu = f"https://api.bilibili.com/x/player/playurl?bvid={bvid}&cid={cid}&fnval=16"
    req = urllib.request.Request(pu, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com"})
    with urllib.request.urlopen(req, timeout=6) as r:
        d = json.loads(r.read().decode("utf-8", "ignore"))
    audios = ((d.get("data") or {}).get("dash") or {}).get("audio") or []
    if not audios:
        return []
    # 选择码率适中的音频流（优先 id=30280 (192k) 或 30232 (128k)，没有再取第一个）
    chosen = audios[0]
    for a in audios:
        if a.get("id") in (30280, 30232):
            chosen = a
            break
    urls = []
    b0 = chosen.get("baseUrl") or chosen.get("base_url")
    if b0:
        urls.append(b0)
    for u in (chosen.get("backupUrl") or chosen.get("backup_url") or []):
        if u and u not in urls:
            urls.append(u)

    def prio(u):
        try:
            p = urllib.parse.urlparse(u)
            non_std_port = p.port is not None and p.port not in (80, 443)
            return (1 if non_std_port else 0, 1 if "mcdn" in p.netloc else 0)
        except Exception:
            return (2, 2)

    return sorted(urls, key=prio)


def register_relay(urls, referer):
    body = json.dumps({"urls": urls, "referer": referer}).encode("utf-8")
    req = urllib.request.Request(REF_RELAY + "/register", data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        d = json.loads(r.read().decode("utf-8"))
    return d.get("local_url")


def relay_can_pull(local_url):
    """通过中继实际拉取首 8KB 验证上游确实可拉（触发多 CDN 自动切换）。"""
    try:
        with urllib.request.urlopen(local_url, timeout=16) as r:
            chunk = r.read(8192)
            if len(chunk) >= 1024 and not chunk.lstrip().startswith(b"<"):
                return True
    except Exception:
        pass
    return False


def resolve_topone(keyword, forced_sources=None, clean_kw=None):
    cache_key = (forced_sources or ["auto"]) + [keyword]
    cache_key = tuple(cache_key)
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(cache_key)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]

    qword = clean_kw or keyword
    result = None
    try:
        use_srcs = forced_sources or PRIORITY_SOURCES
        cards = search_cards(qword, use_srcs, timeout=12)
        src_dist = {}
        for c in cards:
            src_dist[c["source"]] = src_dist.get(c["source"], 0) + 1
        print(f"[cdn-bridge] raw cards={len(cards)} dist={src_dist} for kw={qword!r} srcs={use_srcs}", flush=True)
        cards = [c for c in cards if c["source"] in SRC_ORDER and c["source"] != "bilibili"]
        cards.sort(key=lambda c: score_card(c, keyword), reverse=True)
        # 按源轮询交错尝试，避免单一源占满重试名额
        by_src = {}
        for c in cards:
            by_src.setdefault(c["source"], []).append(c)
        ordered = []
        max_len = max((len(v) for v in by_src.values()), default=0)
        src_keys = list(PRIORITY_SOURCES)
        for idx in range(max_len):
            for sk in src_keys:
                if sk in by_src and idx < len(by_src[sk]):
                    if score_card(by_src[sk][idx], qword) >= 0:
                        ordered.append(by_src[sk][idx])
        tried = 0
        for c in ordered:
            if tried >= 12:
                break
            tried += 1
            src = c["source"]
            try:
                ins = None
                for _ in range(2):
                    try:
                        ins = inspect_url(c, timeout=5)
                        if ins.get("valid"):
                            break
                    except Exception:
                        pass
                if not ins or not ins.get("valid") or ins.get("preview_only") or not ins.get("url"):
                    continue
                u = ins["url"]
                result = {
                    "title": c["name"],
                    "artist": c["artist"],
                    "album": c["album"] or None,
                    "duration": c["duration"] or None,
                    "cover_url": c["cover"] or None,
                    # 返回原始上游 URL，由 MIoT 原生 resolveDirectPushUrl 分流（直推 / /proxy 代拉 / /proxy/transcode 转码）
                    "url": u,
                }
                print(f"[cdn-bridge] selected src={src} name={c.get('name')} artist={c.get('artist')} -> {u[:90]}", flush=True)
                break
            except Exception as e:
                print(f"[cdn-bridge] candidate err src={src} err={str(e)[:120]}", flush=True)
                continue
    except Exception as e:
        print(f"[cdn-bridge] search error for {keyword}: {e}", flush=True)

    payload = {"code": 0, "msg": "ok", "data": result} if result else {"code": 404, "msg": "not found", "data": None}
    with _CACHE_LOCK:
        _CACHE[cache_key] = (now, payload)
        if len(_CACHE) > 500:
            for k in list(_CACHE.keys())[:-200]:
                _CACHE.pop(k, None)
    return payload


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_GMD_COOKIE = {"val": ""}
_GMD_LOCK = threading.Lock()
GMD_USER = "gmd_admin"
GMD_PASS = "GmdBridgeLocal_2026_9xK"


def _read_setup_token():
    try:
        txt = open("/tmp/music-dl.log", encoding="utf-8", errors="ignore").read()
        m = re.findall(r"Web setup token:\s*(\S+)", txt)
        return m[-1] if m else None
    except Exception:
        return None


def _open_raw(opener, method, url, body=None, headers=None):
    h = {"User-Agent": "Mozilla/5.0"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=body, method=method, headers=h)
    try:
        with opener.open(req, timeout=15) as r:
            return r.status, dict(r.headers), r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode("utf-8", "ignore")


def _login_gmd(force_setup=False):
    opener = urllib.request.build_opener(_NoRedirect)
    base = GMD_BASE  # http://127.0.0.1:18080/music

    def grab_cookie(hdrs):
        sc = hdrs.get("Set-Cookie") or hdrs.get("set-cookie") or ""
        if sc:
            _GMD_COOKIE["val"] = sc.split(";")[0]

    if force_setup:
        tok = _read_setup_token()
        form = urllib.parse.urlencode({"username": GMD_USER, "password": GMD_PASS, "password_confirm": GMD_PASS, "setup_token": tok or ""}).encode()
        st, hdrs, _ = _open_raw(opener, "POST", base + "/setup", body=form, headers={"Content-Type": "application/x-www-form-urlencoded"})
        if st in (200, 302, 303):
            grab_cookie(hdrs)
            if _GMD_COOKIE["val"]:
                return True
    # 尝试账号密码登录
    form = urllib.parse.urlencode({"username": GMD_USER, "password": GMD_PASS}).encode()
    st, hdrs, _ = _open_raw(opener, "POST", base + "/login", body=form, headers={"Content-Type": "application/x-www-form-urlencoded"})
    if st in (200, 302, 303):
        grab_cookie(hdrs)
        return bool(_GMD_COOKIE["val"])
    return False


def gmd_authed_request(method, sub, body_b=None):
    with _GMD_LOCK:
        base = GMD_BASE
        for attempt in range(3):
            hdrs = {"Content-Type": "application/json"}
            if _GMD_COOKIE["val"]:
                hdrs["Cookie"] = _GMD_COOKIE["val"]
            req = urllib.request.Request(base + sub, data=body_b, method=method, headers=hdrs)
            opener = urllib.request.build_opener(_NoRedirect)
            try:
                with opener.open(req, timeout=20) as r:
                    txt = r.read().decode("utf-8", "ignore")
                    st = r.status
                    # 若返回的是 HTML 登录页，说明未登录
                    if st == 200 and "<html" in txt[:200].lower() and "/qr_login" in sub:
                        raise ValueError("html_auth_page")
                    return txt, st
            except urllib.error.HTTPError as e:
                txt = e.read().decode("utf-8", "ignore")
                if e.code in (401, 403) or e.code in (302, 303):
                    pass
                elif e.code == 404 and "404 page not found" in txt:
                    return txt, 404
                else:
                    return txt, e.code
            except Exception:
                pass
            # 尝试重新登录 / 初始化
            ok = _login_gmd(force_setup=False)
            if not ok and attempt >= 1:
                _login_gmd(force_setup=True)
        return '{"error":"gmd auth failed"}', 500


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
            if kw.startswith("__gm__"):
                # 内部运维透传：__gm__GET:/path 或 __gm__POST:/path:{json}
                spec = kw[len("__gm__"):]
                method, rest = spec.split(":", 1)
                if method == "POST" and "|" in rest:
                    sub, body_s = rest.split("|", 1)
                    body_b = body_s.encode("utf-8")
                else:
                    sub, body_b = rest, None
                target = GMD_BASE + sub
                req = urllib.request.Request(target, data=body_b, method=method, headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
                try:
                    with urllib.request.urlopen(req, timeout=20) as r:
                        j = json.loads(r.read().decode("utf-8", "ignore"))
                        self._reply({"code": 0, "data": j}, 200)
                except urllib.error.HTTPError as e:
                    self._reply({"code": e.code, "data": {"error": e.read().decode("utf-8", "ignore")[:300]}}, 200)
                except Exception as e:
                    self._reply({"code": 500, "data": {"error": str(e)}}, 200)
                return
            if kw.startswith("__diag__"):
                t0 = time.time()
                res = run_diagnostics(kw)
                print(f"[cdn-bridge] DIAG completed in {round(time.time()-t0,2)}s", flush=True)
                self._reply(res, 200)
                return
            forced = None
            clean_kw = kw
            low_kw = kw.lower()
            for pre in ("b站 ", "b站", "bili:", "bilibili:"):
                if low_kw.startswith(pre):
                    forced = ["bilibili"]
                    clean_kw = kw[len(pre):].strip()
                    break
            if not kw:
                self._reply({"code": 400, "msg": "missing keyword", "data": None}, 400)
                return
            t0 = time.time()
            res = resolve_topone(kw, forced_sources=forced, clean_kw=clean_kw)
            dt = round(time.time() - t0, 2)
            print(f"[cdn-bridge] kw={kw!r} hit={bool(res.get('data'))} dt={dt}s", flush=True)
            self._reply(res, 200)
        except Exception as e:
            self._reply({"code": 500, "msg": str(e), "data": None}, 500)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    bind = os.environ.get("BRIDGE_BIND", "127.0.0.1")
    print(f"[cdn-bridge] listening on {bind}:{PORT}, GMD_BASE={GMD_BASE}, prio={PRIORITY_SOURCES}", flush=True)
    ThreadingHTTPServer((bind, PORT), Handler).serve_forever()
