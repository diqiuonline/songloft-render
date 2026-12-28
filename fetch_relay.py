#!/usr/bin/env python3
"""
容器内部拉流中继（仅绑定 127.0.0.1）：
- 为上游音频请求自动带上对应平台的 Referer 和浏览器 UA（解决 CDN 防盗链 403）；
- 支持多 CDN 备用地址自动故障转移（解决单个节点/端口海外超时）；
- 流式输出给 Songloft 自带的 /proxy/transcode（ffmpeg 实时转 MP3），音箱端只接收 MP3 流。
"""
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("RELAY_PORT", "18098"))
_LOCK = threading.Lock()
_TASKS = {}

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"


def register_task(urls, referer, cookie=""):
    token = uuid.uuid4().hex[:20]
    with _LOCK:
        _TASKS[token] = {"urls": list(urls), "referer": referer, "cookie": cookie, "ts": time.time()}
        # 简单清理超过 2 小时的旧任务
        if len(_TASKS) > 1000:
            cutoff = time.time() - 7200
            for k in [k for k, v in _TASKS.items() if v["ts"] < cutoff]:
                _TASKS.pop(k, None)
    return f"http://127.0.0.1:{PORT}/s/{token}"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/register":
            self._send_json({"error": "not found"}, 404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            d = json.loads(self.rfile.read(length).decode("utf-8"))
            urls = [u for u in (d.get("urls") or []) if u and u.startswith("http")]
            if not urls:
                self._send_json({"error": "empty urls"}, 400)
                return
            local_url = register_task(urls, d.get("referer") or "", d.get("cookie") or "")
            self._send_json({"ok": True, "local_url": local_url})
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def do_GET(self):
        if self.path == "/healthz":
            self._send_json({"ok": True, "tasks": len(_TASKS)})
            return
        if not self.path.startswith("/s/"):
            self._send_json({"error": "not found"}, 404)
            return
        token = self.path[3:].split("?", 1)[0]
        with _LOCK:
            task = _TASKS.get(token)
        if not task:
            self._send_json({"error": "task expired"}, 404)
            return

        headers_base = {"User-Agent": UA}
        if task.get("referer"):
            headers_base["Referer"] = task["referer"]
        if task.get("cookie"):
            headers_base["Cookie"] = task["cookie"]

        last_err = "unknown"
        # 按优先级依次尝试候选 CDN 地址
        for u in task["urls"]:
            try:
                req = urllib.request.Request(u, headers=headers_base)
                resp = urllib.request.urlopen(req, timeout=6)
                # 检查首块是否非 HTML（防盗链拦截页）
                first = resp.read(65536)
                if not first or len(first) < 128 or first.lstrip()[:1] == b"<":
                    last_err = "html_or_empty"
                    resp.close()
                    continue

                ct = resp.headers.get("Content-Type") or "application/octet-stream"
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Cache-Control", "no-store")
                # 流式响应不预设 Content-Length，让 ffmpeg 边下边转（HTTP/1.1 连接关闭结束）
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                try:
                    self.wfile.write(first)
                    self.wfile.flush()
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    # ffmpeg 提前结束/中断属正常情况
                    pass
                finally:
                    resp.close()
                # 可用节点置顶，下次请求优先命中
                with _LOCK:
                    if u in task["urls"]:
                        task["urls"].remove(u)
                        task["urls"].insert(0, u)
                print(f"[relay] served token={token} from {urllib.parse.urlparse(u).netloc}", flush=True)
                return
            except Exception as e:
                last_err = str(e)[:120]
                print(f"[relay] try failed {urllib.parse.urlparse(u).netloc}: {last_err}", flush=True)
                continue

        # 所有候选都失败时返回 502（连接未发送过 200 头才能发 JSON）
        self._send_json({"error": "all upstreams failed", "detail": last_err}, 502)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    print(f"[relay] listening on 127.0.0.1:{PORT}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
