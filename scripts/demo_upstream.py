#!/usr/bin/env python3
"""Tiny zero-dependency local HTTP upstream server for Switchyard live demos & tests."""
import http.server
import json
import socketserver
import sys
import time

class DemoHandler(http.server.BaseHTTPRequestHandler):
    def _reply(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._reply(200, {
            "ok": True,
            "method": "GET",
            "path": self.path,
            "ts": round(time.time(), 3),
            "note": "switchyard demo upstream payload " * 6,
        })

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(min(length, 65536)) if length else b""
        self._reply(201, {
            "ok": True,
            "method": "POST",
            "path": self.path,
            "received_bytes": len(raw),
        })

    def log_message(self, fmt: str, *args) -> None:
        return

class ReusableTCP(socketserver.ThreadingTCPServer):
    allow_reuse_address = True

def main() -> None:
    bind = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1:9000"
    host, port_s = bind.split(":")
    srv = ReusableTCP((host, int(port_s)), DemoHandler)
    print(f"demo_upstream listening on http://{host}:{port_s}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()

if __name__ == "__main__":
    main()
