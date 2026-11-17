#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mock LM Studio server for verifying ASR client (test only)."""
import json
import re
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            self._send(200, {"object": "list", "data": [
                {"id": "qwen3-asr-1.7b", "object": "model",
                 "created": 1, "owned_by": "lmstudio", "engine": "gpu"},
            ]})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path.rstrip("/").endswith("/audio/transcriptions"):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            # 解析 multipart, 确认文件字段存在
            m = re.search(rb'name="file"; filename="([^"]+)"', body)
            fname = m.group(1).decode() if m else "?"
            got_lang = re.search(rb'name="language"\r\n\r\n([^\r\n]+)', body)
            lang = got_lang.group(1).decode() if got_lang else None
            got_fmt = re.search(rb'name="response_format"\r\n\r\n([^\r\n]+)', body)
            fmt = got_fmt.group(1).decode() if got_fmt else None
            got_model = re.search(rb'name="model"\r\n\r\n([^\r\n]+)', body)
            model = got_model.group(1).decode() if got_model else None
            self._send(200, {
                "text": "你好，世界",
                "language": lang or "zh",
                "_debug": {"file": fname, "model": model,
                           "response_format": fmt, "language": lang},
            })
        else:
            self._send(404, {"error": "not found"})


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 1234), Handler).serve_forever()
