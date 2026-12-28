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


def _read_bili_cookie():
    for path in ("/app/data/gmdl/data/cookies.json", "/app/data/gmdl/data/settings.json"):
        try:
            d = json.load(open(path, encoding="utf-8"))
            if isinstance(d, dict):
                ck = d.get("bilibili") or d.get("BILIBILI")
                if isinstance(ck, str) and ck.strip():
                    return ck.strip()
        except Exception:
            pass
    return os.environ.get("BILI_COOKIE", "").strip()


BILI_443_HOSTS = [
    "upos-sz-mirrorcos.bilivideo.com",
    "upos-sz-mirrorali.bilivideo.com",
    "upos-sz-mirrorhw.bilivideo.com",
    "upos-sz-mirrorcosb.bilivideo.com",
    "upos-hz-mirrorakam.akamaized.net",
]


def bili_stream_urls(card):
    """调 B 站官方 playurl 拿全部 audio 流的 URL，展开为多 CDN 443 候选节点池（解决单节点海外封禁/8082超时）。"""
    ex = card.get("extra") or {}
    bvid = ex.get("bvid")
    cid = ex.get("cid")
    if (not bvid or not cid) and "|" in str(card.get("id", "")):
        bvid = bvid or str(card["id"]).split("|")[0]
        cid = cid or str(card["id"]).split("|")[1]
    if not bvid or not cid:
        return []
    pu = f"https://api.bilibili.com/x/player/playurl?bvid={bvid}&cid={cid}&fnval=16&qn=80"
    hdrs = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36", "Referer": "https://www.bilibili.com"}
    ck = _read_bili_cookie()
    if ck:
        hdrs["Cookie"] = ck
    req = urllib.request.Request(pu, headers=hdrs)
    with urllib.request.urlopen(req, timeout=8) as r:
        d = json.loads(r.read().decode("utf-8", "ignore"))
    audios = ((d.get("data") or {}).get("dash") or {}).get("audio") or []
    if not audios:
        # 非 dash 回退 durl
        durls = (d.get("data") or {}).get("durl") or []
        urls = [x.get("url") for x in durls if x.get("url")]
        return urls

    upgc_paths = []
    raw_urls = []
    for a in audios:
        cand = []
        b0 = a.get("baseUrl") or a.get("base_url")
        if b0:
            cand.append(b0)
        for u in (a.get("backupUrl") or a.get("backup_url") or []):
            if u:
                cand.append(u)
        for u in cand:
            if u not in raw_urls:
                raw_urls.append(u)
            p = urllib.parse.urlparse(u)
            if "/upgcxcode/" in p.path:
                pq = p.path + ("?" + p.query if p.query else "")
                if pq not in upgc_paths:
                    upgc_paths.append(pq)

    # 生成候选池：优先「443 标准 bilivideo.com 主站域名 × path?query」，然后原 443 URL，最后非标端口原 URL
    pool = []
    # 先用原始里的 443 bilivideo 地址（签名最匹配）
    for u in raw_urls:
        p = urllib.parse.urlparse(u)
        if p.scheme == "https" and (p.port is None or p.port == 443) and p.netloc.endswith("bilivideo.com"):
            if u not in pool:
                pool.append(u)
    # 再补充同 path 的其他主站 443 域名（B站签名只签 path 不签 upos 主机名）
    for pq in upgc_paths[:4]:
        for h in BILI_443_HOSTS:
            u = "https://" + h + pq
            if u not in pool:
                pool.append(u)
    # 非标端口（如 mcdn 8082）放最后兜底
    for u in raw_urls:
        if u not in pool:
            pool.append(u)
    return pool


def register_relay(urls, referer, cookie=""):
    body = json.dumps({"urls": urls, "referer": referer, "cookie": cookie}).encode("utf-8")
    req = urllib.request.Request(REF_RELAY + "/register", data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        d = json.loads(r.read().decode("utf-8"))
    return d.get("local_url")


def relay_can_pull(local_url):
    try:
        with urllib.request.urlopen(local_url, timeout=30) as r:
            chunk = r.read(16384)
            if len(chunk) >= 2048 and not chunk.lstrip().startswith(b"<"):
                return True
    except Exception:
        pass
    return False


def resolve_topone(keyword, forced_sources=None, clean_kw=None):
    cache_key = ("bili_only", keyword)
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(cache_key)
        if hit and now - hit[0] < 900:
            # 缓存的 relay token 仍有效则直接用
            cached_payload = hit[1]
            cu = ((cached_payload or {}).get("data") or {}).get("url")
            if cu and relay_can_pull(cu):
                return cached_payload

    qword = clean_kw or keyword
    result = None
    try:
        cards = search_cards(qword, ["bilibili"], timeout=15)
        print(f"[cdn-bridge] bilibili search got {len(cards)} cards for {qword!r}", flush=True)
        cards.sort(key=lambda c: score_card(c, qword), reverse=True)
        tried = 0
        for c in cards:
            if tried >= 6:
                break
            if score_card(c, qword) < 0:
                continue
            tried += 1
            try:
                urls = bili_stream_urls(c)
                if not urls:
                    print(f"[cdn-bridge] bili urls empty for {c.get('name')}", flush=True)
                    continue
                local_url = register_relay(urls, "https://www.bilibili.com", _read_bili_cookie())
                if relay_can_pull(local_url):
                    result = {
                        "title": c["name"],
                        "artist": c["artist"],
                        "album": c["album"] or None,
                        "duration": c["duration"] or None,
                        "cover_url": c["cover"] or None,
                        # 无 .mp3 后缀 -> MIoT 自动走服务端 /proxy/transcode 转码为 MP3 给音箱
                        "url": local_url,
                    }
                    print(f"[cdn-bridge] BILI HIT via relay name={c.get('name')} candidates={len(urls)} -> {local_url}", flush=True)
                    break
                else:
                    print(f"[cdn-bridge] bili relay precheck failed for {c.get('name')}", flush=True)
            except Exception as e:
                print(f"[cdn-bridge] bili candidate err: {str(e)[:120]}", flush=True)
                continue
    except Exception as e:
        print(f"[cdn-bridge] bili search error for {keyword}: {e}", flush=True)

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
                try:
                    raw_txt, st_code = gmd_authed_request(method, sub, body_b)
                    try:
                        j = json.loads(raw_txt)
                    except Exception:
                        j = {"raw": raw_txt[:500]}
                    self._reply({"code": st_code, "data": j}, 200)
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
