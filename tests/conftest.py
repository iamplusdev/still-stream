# -*- coding: utf-8 -*-
"""测试共用夹具：一个真的 HTTP 接收端，用来验推送/回调「到底发出去了什么」。"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


class HttpSink:
    """在 127.0.0.1 上收 POST，把所有请求记在 requests 里。"""

    def __init__(self):
        self.requests: list[dict] = []
        self.status = 200
        self.body = b'{"ok":true}'
        sink = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                sink.requests.append({
                    "path": self.path,
                    "ctype": self.headers.get("Content-Type"),
                    "ua": self.headers.get("User-Agent"),
                    "body": raw.decode("utf-8"),
                })
                self.send_response(sink.status)
                self.end_headers()
                self.wfile.write(sink.body)

            def log_message(self, *args):       # 别把 access log 混进测试输出
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/message"
        self._thread = threading.Thread(target=self.httpd.serve_forever,
                                        daemon=True)
        self._thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture()
def sink():
    s = HttpSink()
    yield s
    s.close()
