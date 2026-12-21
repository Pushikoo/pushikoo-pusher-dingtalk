"""Tiny HTTP mocks for the conformance-only compose network."""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

OBJECTS: dict[str, bytes] = {}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        return

    def do_PUT(self):
        length = int(self.headers.get("content-length", "0"))
        OBJECTS[urlsplit(self.path).path] = self.rfile.read(length)
        self.send_response(200)
        self.send_header("ETag", '"mock"')
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("content-length", "0"))
        data = self.rfile.read(length)
        if os.environ["MOCK_ROLE"] == "shorturl":
            try:
                json.loads(data)
            except ValueError:
                self.send_error(400)
                return
            self._json({"short_url": "mock-short"})
            return
        if self.path.split("?", 1)[0] != "/robot/send":
            self.send_error(404)
            return
        try:
            payload = json.loads(data)
        except ValueError:
            self.send_error(400)
            return
        if payload.get("msgtype") != "markdown" or not payload.get("markdown", {}).get(
            "text"
        ):
            self._json({"errcode": 40035, "errmsg": "invalid markdown"})
            return
        self._json({"errcode": int(os.getenv("MOCK_ERRCODE", "0")), "errmsg": "mock"})

    def _json(self, payload):
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
