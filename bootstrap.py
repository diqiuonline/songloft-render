#!/usr/bin/env python3
"""
Songloft 启动后自动初始化脚本（幂等，可重复运行）：
1. 等待本地 Songloft 就绪并登录；
2. 安装并启用内置的 MIoT 与 GoMusicDL 插件（缺失才上传，非 active 则 enable）；
3. 开启侧边/底部 Tab 菜单；
4. 配置 GoMusicDL 指向同容器 music-dl 后端；
5. 配置 MIoT：公网 server_host、外部源指向 cdn_bridge.py、免入库直推、线上优先、语音口令与对话监听开启。
仅依赖 Python 3 标准库。
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

API_BASE = os.environ.get("SONGLOFT_API", "http://127.0.0.1:" + os.environ.get("LISTEN_PORT", "58091") + "/api/v1").rstrip("/")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
ADMIN_USER = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASS = os.environ.get("ADMIN_PASSWORD", "admin")
PLUGIN_DIR = os.environ.get("PLUGIN_DIR", "/opt/plugins")
TOKEN_CACHE_FILE = "/app/data/.admin_token"


def log(msg):
    print(f"[bootstrap] {msg}", flush=True)


def http(path, method="GET", data=None, token=None, raw=None, ctype=None, timeout=90):
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = raw
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if ctype:
        headers["Content-Type"] = ctype
    req = urllib.request.Request(API_BASE + path, data=body, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        txt = r.read().decode("utf-8", "ignore")
        try:
            return r.status, json.loads(txt)
        except Exception:
            return r.status, txt


def login():
    # 优先尝试缓存 token 是否仍有效
    if os.path.exists(TOKEN_CACHE_FILE):
        try:
            cached = open(TOKEN_CACHE_FILE).read().strip()
            if cached:
                s, _ = http("/jsplugins", token=cached, timeout=10)
                if s == 200:
                    log("using cached admin token")
                    return cached
        except Exception:
            pass
    s, d = http("/auth/login", "POST", {"username": ADMIN_USER, "password": ADMIN_PASS})
    if s != 200 or not isinstance(d, dict) or "access_token" not in d:
        raise RuntimeError(f"login failed: {s} {str(d)[:200]}")
    tok = d["access_token"]
    try:
        open(TOKEN_CACHE_FILE, "w").write(tok)
    except Exception:
        pass
    return tok


def multipart(field, filename, content):
    b = uuid.uuid4().hex
    body = (
        f'--{b}\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        "Content-Type: application/zip\r\n\r\n"
    ).encode() + content + f"\r\n--{b}--\r\n".encode()
    return body, f"multipart/form-data; boundary={b}"


def ensure_plugins(tok):
    s, d = http("/jsplugins", token=tok)
    plugins = (d or {}).get("plugins", []) if isinstance(d, dict) else []
    by_entry = {p.get("entry_path"): p for p in plugins}

    wanted = [("miot.jsplugin.zip", "miot"), ("go-music-dl.jsplugin.zip", "go-music-dl")]
    for fname, entry in wanted:
        fpath = os.path.join(PLUGIN_DIR, fname)
        if entry not in by_entry and os.path.exists(fpath):
            body, ct = multipart("file", fname, open(fpath, "rb").read())
            s, d = http("/jsplugins/upload", "POST", token=tok, raw=body, ctype=ct, timeout=180)
            log(f"uploaded {entry}: status={s} {str(d)[:200]}")
        # re-list to get latest id & status
        _, d = http("/jsplugins", token=tok)
        plugins = (d or {}).get("plugins", []) if isinstance(d, dict) else []
        by_entry = {p.get("entry_path"): p for p in plugins}
        p = by_entry.get(entry)
        if p and p.get("status") != "active":
            s, d = http(f"/jsplugins/{p['id']}/enable", "POST", token=tok, data={}, timeout=90)
            log(f"enabled {entry} (id={p['id']}): {s}")

    # 再拉一次最新列表用于配置 tab
    _, d = http("/jsplugins", token=tok)
    plugins = (d or {}).get("plugins", []) if isinstance(d, dict) else []
    return {p.get("entry_path"): p for p in plugins if p.get("status") == "active"}


def ensure_tabs(tok, active_map):
    s, cur = http("/settings/tab-config", token=tok)
    if not isinstance(cur, dict):
        cur = {}
    tabs = cur.get("plugin_tabs") or []
    seen = {t.get("entry_path") for t in tabs}
    for entry in ("miot", "go-music-dl"):
        p = active_map.get(entry)
        if p and entry not in seen:
            tabs.append({"plugin_id": p["id"], "entry_path": entry, "name": p.get("name", entry)})
            seen.add(entry)
    order = cur.get("navigation_order") or []
    for item in ["home", "library", "plugin:miot", "plugin:go-music-dl"]:
        if item not in order:
            order.append(item)
    # 保证 miot 和 go-music-dl 排在前排
    preferred = ["home", "library", "plugin:miot", "plugin:go-music-dl"]
    order = preferred + [o for o in order if o not in preferred]
    payload = {
        "show_home": cur.get("show_home", True),
        "show_library": True,
        "show_playlists": cur.get("show_playlists", True),
        "plugin_tabs": tabs,
        "navigation_order": order,
    }
    s, d = http("/settings/tab-config", "PUT", token=tok, data=payload)
    log(f"tab-config updated: {s}")


def configure_plugins(tok, public_url):
    try:/n        s_wl, _ = http("/settings/proxy-private-allowlist", "PUT", token=tok, data={"allowlist": ["127.0.0.1", "localhost"]})
        log(f"proxy-private-allowlist set: {s_wl}")
    except Exception as e:/n        log(f"proxy-private-allowlist err: {e}")
    # 1. GoMusicDL 插件（网页端在线曲库浏览用）
    s, d = http("/jsplugin/go-music-dl/config", "POST", token=tok, data={
        "baseUrl": "http://127.0.0.1:18080",
        "basePath": "/music",
        "serverHost": public_url or "http://127.0.0.1:58091",
        "sources": ["kuwo", "migu", "kugou", "netease", "qq", "qianqian"],
        "defaultQuality": "standard",
    })
    log(f"gmd config: {s}")

    # 2. MIoT 智能音箱插件
    src = [{
        "id": "cdn-bridge",
        "name": "在线直链",
        "url": "http://127.0.0.1:18099/topone",
        "token": "",
        "enabled": True,
    }]
    # 读现有配置避免覆盖用户手动加的其他源
    try:
        _, cur = http("/jsplugin/miot/config", token=tok)
        cdata = (cur or {}).get("data", {}) if isinstance(cur, dict) else {}
        existing = [s0 for s0 in (cdata.get("external_search_sources") or []) if s0.get("id") != "cdn-bridge"]
        sources = src + existing
    except Exception:
        sources = src

    miot_payload = {
        "external_search_enabled": True,
        "external_search_sources": sources,
        "external_search_timeout": 25,
        "external_search_no_import": True,
        "search_priority": "external_first",
        "voice_command_enabled": True,
        "conversation_monitor_enabled": True,
        "force_mp3": False,
        "volume_normalize": False,
    }
    if public_url:
        miot_payload["server_host"] = public_url

    # 只有已登录米家账号时才自动开启对话监听（未登录开监听会空转报错日志）
    try:
        s, acc = http("/jsplugin/miot/accounts", token=tok)
        acc_list = []
        if isinstance(acc, dict):
            acc_list = acc.get("data") or acc.get("accounts") or []
        elif isinstance(acc, list):
            acc_list = acc
        if not acc_list:
            log("no xiaomi account logged in yet -> keep conversation_monitor disabled until login")
            miot_payload["conversation_monitor_enabled"] = False
            miot_payload["voice_command_enabled"] = True
    except Exception:
        pass

    s, d = http("/jsplugin/miot/config", "POST", token=tok, data=miot_payload)
    log(f"miot config: {s} {str(d)[:200]}")


def main():
    # 守护循环：首次初始化完成后，之后每 60 秒巡检一次 server_host 是否仍正确（用户扫码登录米家后自动开启对话监听）
    public_url = PUBLIC_URL or f"https://{os.environ.get('SPACE_ID', '').lower()}.hf.space"
    if public_url == "https://.hf.space":
        public_url = ""
    if public_url:
        log(f"public_url = {public_url}")

    tok = None
    inited = False
    attempt = 0
    while True:
        attempt += 1
        if tok is None:
            try:
                tok = login()
                log("admin login succeeded")
            except Exception as e:
                if attempt % 5 == 1:
                    log(f"waiting for songloft login... ({str(e)[:120]})")
                time.sleep(10)
                continue
        if not inited:
            try:
                active = ensure_plugins(tok)
                ensure_tabs(tok, active)
                configure_plugins(tok, public_url)
                inited = True
                log("initial bootstrap completed")
            except Exception as e:
                log(f"bootstrap init error (will retry): {e}")
                tok = None
                time.sleep(15)
                continue
        break

    # 后台轻量巡检：检测到账号已登录但对话监听未开时自动开启
    while True:
        time.sleep(60)
        try:
            try:
                _, d = http("/jsplugins", token=tok, timeout=10)
            except Exception:
                tok = login()
                continue
            try:
                _, acc = http("/jsplugin/miot/accounts", token=tok, timeout=15)
                acc_list = (acc.get("data") or acc.get("accounts") or []) if isinstance(acc, dict) else (acc if isinstance(acc, list) else [])
            except Exception:
                acc_list = []
            if acc_list:
                _, cur = http("/jsplugin/miot/config", token=tok, timeout=15)
                cdata = (cur or {}).get("data", {}) if isinstance(cur, dict) else {}
                try:/n                    http("/settings/proxy-private-allowlist", "PUT", token=tok, data={"allowlist": ["127.0.0.1", "localhost"]}, timeout=10)
                except Exception:/n                    pass
                patch = {}
                if not cdata.get("conversation_monitor_enabled"):
                    patch["conversation_monitor_enabled"] = True
                if public_url and cdata.get("server_host") != public_url:
                    patch["server_host"] = public_url
                if patch:
                    s, _ = http("/jsplugin/miot/config", "POST", token=tok, data=patch)
                    log(f"watchdog patch {list(patch.keys())}: {s}")
        except Exception as e:
            log(f"watchdog err: {e}")


if __name__ == "__main__":
    main()
