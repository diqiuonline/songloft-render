#!/usr/bin/env python3
"""
Songloft 自动初始化与配置守护脚本（幂等、常驻、永不退出）：
- 自动安装并启用 MIoT 与 GoMusicDL 插件；
- 开启菜单 Tab；
- 持久保证 MIoT 使用纯 B 站桥接源（127.0.0.1:18099/topone）、server_host 指向公网地址、外部源超时 60s；
- 自动维护 /proxy 私网白名单允许 127.0.0.1（供内部拉流中继被转码器读取）；
- 米家账号登录后自动开启语音口令与对话监听。
"""
import json
import os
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


def http(path, method="GET", data=None, token=None, raw=None, ctype=None, timeout=60):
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
    if os.path.exists(TOKEN_CACHE_FILE):
        try:
            cached = open(TOKEN_CACHE_FILE).read().strip()
            if cached:
                s, _ = http("/jsplugins", token=cached, timeout=10)
                if s == 200:
                    return cached
        except Exception:
            pass
    s, d = http("/auth/login", "POST", {"username": ADMIN_USER, "password": ADMIN_PASS})
    if s != 200 or not isinstance(d, dict) or "access_token" not in d:
        raise RuntimeError(f"login failed: {s}")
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
    _, d = http("/jsplugins", token=tok)
    plugins = (d or {}).get("plugins", []) if isinstance(d, dict) else []
    by_entry = {p.get("entry_path"): p for p in plugins}
    for fname, entry in [("miot.jsplugin.zip", "miot"), ("go-music-dl.jsplugin.zip", "go-music-dl")]:
        fpath = os.path.join(PLUGIN_DIR, fname)
        if entry not in by_entry and os.path.exists(fpath):
            body, ct = multipart("file", fname, open(fpath, "rb").read())
            http("/jsplugins/upload", "POST", token=tok, raw=body, ctype=ct, timeout=120)
            log(f"uploaded plugin {entry}")
        _, d = http("/jsplugins", token=tok)
        plugins = (d or {}).get("plugins", []) if isinstance(d, dict) else []
        p = next((x for x in plugins if x.get("entry_path") == entry), None)
        if p and p.get("status") != "active":
            http(f"/jsplugins/{p['id']}/enable", "POST", token=tok, data={}, timeout=60)
            log(f"enabled plugin {entry}")
    _, d = http("/jsplugins", token=tok)
    plugins = (d or {}).get("plugins", []) if isinstance(d, dict) else []
    return {p.get("entry_path"): p for p in plugins if p.get("status") == "active"}


def ensure_tabs(tok, active_map):
    _, cur = http("/settings/tab-config", token=tok)
    if not isinstance(cur, dict):
        cur = {}
    tabs = cur.get("plugin_tabs") or []
    seen = {t.get("entry_path") for t in tabs}
    for entry in ("miot", "go-music-dl"):
        p = active_map.get(entry)
        if p and entry not in seen:
            tabs.append({"plugin_id": p["id"], "entry_path": entry, "name": p.get("name", entry)})
            seen.add(entry)
    preferred = ["home", "library", "plugin:miot", "plugin:go-music-dl"]
    order = preferred + [o for o in (cur.get("navigation_order") or []) if o not in preferred]
    http("/settings/tab-config", "PUT", token=tok, data={
        "show_home": cur.get("show_home", True),
        "show_library": True,
        "show_playlists": cur.get("show_playlists", True),
        "plugin_tabs": tabs,
        "navigation_order": order,
    })


def desired_source():
    return [{
        "id": "cdn-bridge",
        "name": "B站音源",
        "url": "http://127.0.0.1:18099/topone",
        "token": "",
        "enabled": True,
    }]


def apply_miot_config(tok, public_url, cdata=None, force_full=False):
    if cdata is None:
        _, cur = http("/jsplugin/miot/config", token=tok)
        cdata = (cur or {}).get("data", {}) if isinstance(cur, dict) else {}

    payload = {}
    if force_full or not any("18099" in str(s.get("url", "")) for s in (cdata.get("external_search_sources") or [])):
        payload["external_search_sources"] = desired_source()
        payload["external_search_enabled"] = True
        payload["external_search_no_import"] = True
        payload["search_priority"] = "external_first"
    if cdata.get("external_search_timeout") != 60:
        payload["external_search_timeout"] = 60
    if public_url and cdata.get("server_host") != public_url:
        payload["server_host"] = public_url
    if force_full:
        payload["force_mp3"] = False
        payload["volume_normalize"] = False
        payload["voice_command_enabled"] = True

    # 检查是否已有米家登录账号
    has_acc = False
    try:
        _, acc = http("/jsplugin/miot/accounts", token=tok, timeout=15)
        acc_list = (acc.get("data") or acc.get("accounts") or []) if isinstance(acc, dict) else (acc if isinstance(acc, list) else [])
        has_acc = bool(acc_list)
    except Exception:
        has_acc = False

    if has_acc and not cdata.get("conversation_monitor_enabled"):
        payload["conversation_monitor_enabled"] = True
    if force_full and not has_acc:
        payload["conversation_monitor_enabled"] = False

    if payload:
        s, _ = http("/jsplugin/miot/config", "POST", token=tok, data=payload)
        log(f"miot config patched ({list(payload.keys())}): {s}")

    # 白名单（私网只允许 127.0.0.1）
    try:
        _, wl = http("/settings/proxy-private-allowlist", token=tok)
        entries = (wl or {}).get("allowlist", []) if isinstance(wl, dict) else []
        if "127.0.0.1" not in entries:
            http("/settings/proxy-private-allowlist", "PUT", token=tok, data={"allowlist": ["127.0.0.1"]})
    except Exception as e:
        log(f"allowlist warn: {e}")


def configure_gmd(tok, public_url):
    try:
        http("/jsplugin/go-music-dl/config", "POST", token=tok, data={
            "baseUrl": "http://127.0.0.1:18080",
            "basePath": "/music",
            "serverHost": public_url or "http://127.0.0.1:58091",
            "sources": ["kuwo", "migu", "kugou", "netease"],
            "defaultQuality": "standard",
        }, timeout=30)
    except Exception as e:
        log(f"gmd cfg warn: {e}")


def main():
    public_url = PUBLIC_URL.rstrip("/") if PUBLIC_URL else ""
    tok = None
    while tok is None:
        try:
            tok = login()
            log("admin login ok")
        except Exception as e:
            log(f"waiting login... ({str(e)[:80]})")
            time.sleep(10)

    while True:
        try:
            active = ensure_plugins(tok)
            ensure_tabs(tok, active)
            apply_miot_config(tok, public_url, force_full=True)
            configure_gmd(tok, public_url)
            log("initial bootstrap completed")
            break
        except Exception as e:
            log(f"init retry due to: {str(e)[:120]}")
            try:
                tok = login()
            except Exception:
                tok = None
            time.sleep(15)

    while True:
        time.sleep(45)
        try:
            if tok is None:
                tok = login()
            http("/jsplugins", token=tok, timeout=10)
            apply_miot_config(tok, public_url, force_full=False)
        except Exception as e:
            log(f"watchdog retry: {str(e)[:100]}")
            tok = None


if __name__ == "__main__":
    main()
