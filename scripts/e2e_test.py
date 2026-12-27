#!/usr/bin/env python3
"""Comprehensive headless E2E test suite for the compiled Switchyard Blood binary.
Cleans up every temporary server/socket on exit."""
import http.server
import json
import os
import pathlib
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN = ROOT / "switchyard"

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

def rss_kb(pid: int) -> int:
    try:
        for line in pathlib.Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except Exception:
        pass
    return -1

class UpstreamHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = (f"upstream:{self.path}:" + ("X" * 160)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        data = self.rfile.read(n) if n else b""
        body = f"posted:{len(data)}:{data.decode('utf-8', 'replace')}".encode()
        self.send_response(201)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a): pass

class ReusableTCP(socketserver.ThreadingTCPServer):
    allow_reuse_address = True

def post_config(ui_port: int, cfg: dict) -> dict:
    req = urllib.request.Request(
        f"http://127.0.0.1:{ui_port}/api/config",
        data=json.dumps(cfg).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=3) as r:
        return json.loads(r.read().decode())

def get_state(ui_port: int) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{ui_port}/api/state", timeout=3) as r:
        return json.loads(r.read().decode())

def raw_http_get(port: int, path: str, timeout: float = 4.0) -> tuple[str, bytes, float]:
    t0 = time.monotonic()
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
            s.settimeout(timeout)
            req = f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: keep-alive\r\n\r\n".encode()
            s.sendall(req)
            chunks = []
            while True:
                d = s.recv(4096)
                if not d:
                    break
                chunks.append(d)
            data = b"".join(chunks)
            dt = (time.monotonic() - t0) * 1000
            if not data:
                return ("EMPTY_FIN", b"", dt)
            return ("OK", data, dt)
    except ConnectionResetError:
        return ("TCP_RST", b"", (time.monotonic() - t0) * 1000)
    except Exception as e:
        return (f"ERR:{type(e).__name__}:{e}", b"", (time.monotonic() - t0) * 1000)

def main() -> None:
    if not BIN.exists():
        sys.exit(f"missing binary: {BIN}")

    up = ReusableTCP(("127.0.0.1", 0), UpstreamHandler)
    up_port = up.server_address[1]
    t = threading.Thread(target=up.serve_forever, daemon=True)
    t.start()

    proxy_port = free_port()
    ui_port = free_port()
    proc = subprocess.Popen(
        [str(BIN), "--listen", f"127.0.0.1:{proxy_port}", "--upstream", f"127.0.0.1:{up_port}", "--ui-port", str(ui_port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    sse_events: list[str] = []
    sse_stop = threading.Event()

    def read_sse():
        try:
            with socket.create_connection(("127.0.0.1", ui_port), timeout=3) as s:
                s.settimeout(0.5)
                s.sendall(f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:{ui_port}\r\n\r\n".encode())
                while not sse_stop.is_set():
                    try:
                        d = s.recv(4096)
                        if not d:
                            break
                        sse_events.append(d.decode("utf-8", "replace"))
                    except socket.timeout:
                        continue
        except Exception:
            pass

    try:
        # Wait for UI readiness
        for _ in range(40):
            try:
                get_state(ui_port)
                break
            except Exception:
                time.sleep(0.05)
        else:
            raise AssertionError("switchyard UI did not start")

        sse_thr = threading.Thread(target=read_sse, daemon=True)
        sse_thr.start()
        time.sleep(0.15)

        results = []

        # 1. Embedded UI HTML check
        with urllib.request.urlopen(f"http://127.0.0.1:{ui_port}/", timeout=3) as r:
            html = r.read().decode("utf-8")
            assert r.status == 200
            assert "SWITCHYARD" in html and "<canvas" in html
            results.append(("ui_html", f"OK {len(html)} bytes"))

        # 2. Normal HTTP GET with keep-alive rewritten to close
        st, body, dt = raw_http_get(proxy_port, "/normal-check")
        assert st == "OK" and b"200 OK" in body and b"upstream:/normal-check:" in body, (st, body[:120])
        results.append(("normal_get", f"OK {dt:.1f} ms"))

        # 3. Normal curl GET
        cr = subprocess.run(["curl", "-sS", "--max-time", "3", f"http://127.0.0.1:{proxy_port}/via-curl"], capture_output=True, text=True)
        assert cr.returncode == 0 and cr.stdout.startswith("upstream:/via-curl:"), (cr.returncode, cr.stdout, cr.stderr)
        results.append(("curl_normal", "OK"))

        # 4. POST with Content-Length
        post_req = subprocess.run(
            ["curl", "-sS", "--max-time", "3", "-X", "POST", "-d", "hello-rail", f"http://127.0.0.1:{proxy_port}/orders"],
            capture_output=True, text=True,
        )
        assert post_req.returncode == 0 and post_req.stdout == "posted:10:hello-rail", (post_req.returncode, post_req.stdout)
        results.append(("curl_post", "OK"))

        # 5. Live latency 500ms via POST /api/config (verify once per trip, ~500ms not ~1000ms!)
        cfg_res = post_config(ui_port, {"latency_ms": 500, "jitter_ms": 0, "drop_pct": 0, "reset_pct": 0, "slow_bps": 0})
        assert cfg_res["config"]["latency_ms"] == 500
        st, body, dt = raw_http_get(proxy_port, "/lat-test")
        assert st == "OK" and b"upstream:/lat-test:" in body
        assert 460 <= dt <= 850, f"expected ~500ms once-per-trip delay, got {dt:.1f}ms"
        results.append(("latency_500ms", f"OK {dt:.1f} ms (once per trip)"))

        # 6. Slow drip (200 B/s on ~300 B HTTP response -> ~1.0-2.0s)
        post_config(ui_port, {"latency_ms": 0, "slow_bps": 250})
        st, body, dt = raw_http_get(proxy_port, "/slow-test", timeout=5.0)
        assert st == "OK" and b"upstream:/slow-test:" in body
        assert 650 <= dt <= 2500, f"expected ~1.1-1.4s slow drip, got {dt:.1f}ms for {len(body)}B"
        results.append(("slow_250bps", f"OK {dt:.1f} ms for {len(body)}B"))

        # 7. Silent Drop (clean TCP FIN -> empty reply, curl exit 52)
        post_config(ui_port, {"slow_bps": 0, "drop_pct": 100, "reset_pct": 0})
        st, body, dt = raw_http_get(proxy_port, "/drop-test")
        assert st == "EMPTY_FIN", f"expected EMPTY_FIN, got {st} ({dt:.1f}ms)"
        cr_drop = subprocess.run(["curl", "-sS", "--max-time", "3", f"http://127.0.0.1:{proxy_port}/drop-curl"], capture_output=True, text=True)
        assert cr_drop.returncode == 52, (cr_drop.returncode, cr_drop.stderr)
        results.append(("drop_fin", f"OK EMPTY_FIN / curl exit {cr_drop.returncode} ({dt:.1f} ms)"))

        # 8. True TCP RST (SO_LINGER {1,0} -> ConnectionResetError / curl exit 56)
        post_config(ui_port, {"drop_pct": 0, "reset_pct": 100})
        st, body, dt = raw_http_get(proxy_port, "/rst-test")
        assert st == "TCP_RST", f"expected TCP_RST, got {st} ({dt:.1f}ms)"
        cr_rst = subprocess.run(["curl", "-sS", "--max-time", "3", f"http://127.0.0.1:{proxy_port}/rst-curl"], capture_output=True, text=True)
        assert cr_rst.returncode == 56, (cr_rst.returncode, cr_rst.stderr)
        results.append(("reset_tcp_rst", f"OK TCP_RST / curl exit {cr_rst.returncode} ({dt:.1f} ms)"))

        # 9. Pause & Resume releases queued train
        post_config(ui_port, {"reset_pct": 0, "drop_pct": 0, "latency_ms": 0, "paused": True})
        holder = {}
        def waiter():
            holder["res"] = raw_http_get(proxy_port, "/paused-check", timeout=4.0)
        wt = threading.Thread(target=waiter)
        wt.start()
        time.sleep(0.25)
        st_mid = get_state(ui_port)
        assert st_mid["queued"] >= 1, st_mid
        assert wt.is_alive(), "paused request should stay queued"
        post_config(ui_port, {"paused": False})
        wt.join(timeout=3.0)
        assert not wt.is_alive() and holder["res"][0] == "OK", holder
        results.append(("pause_resume", f"OK held then released ({holder['res'][2]:.1f} ms)"))

        # 10. Burst concurrency (12 simultaneous requests)
        burst_ok = []
        burst_lock = threading.Lock()
        def worker(i):
            s, b, _ = raw_http_get(proxy_port, f"/burst-{i}")
            with burst_lock:
                burst_ok.append(s == "OK" and f"/burst-{i}:".encode() in b)
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for th in threads: th.start()
        for th in threads: th.join(timeout=5)
        assert len(burst_ok) == 12 and all(burst_ok), burst_ok
        results.append(("burst_12x", "OK 12/12"))

        # 11. SSE telemetry stream check
        sse_stop.set()
        sse_thr.join(timeout=2)
        joined = "".join(sse_events)
        for ev_name in ["event: state", "event: route", "event: complete", "event: dropped", "event: reset", "event: config"]:
            assert ev_name in joined, f"missing SSE {ev_name}"
        results.append(("sse_stream", f"OK ({len(joined)} bytes)"))

        # 12. Check stats counters & RSS
        final_state = get_state(ui_port)
        fs = final_state["stats"]
        assert fs["ok"] >= 17 and fs["dropped"] >= 2 and fs["reset"] >= 2, fs
        mem_kb = rss_kb(proc.pid)
        results.append(("final_stats", f"total={fs['total']} ok={fs['ok']} delayed={fs['delayed']} slowed={fs['slowed']} drop={fs['dropped']} rst={fs['reset']} err={fs['errors']}"))
        results.append(("rss", f"{mem_kb} kB"))

        print("=== Switchyard E2E Results ===")
        for k, v in results:
            print(f"  [{k:14s}] {v}")
        assert proc.poll() is None, "proxy exited prematurely"
    finally:
        sse_stop.set()
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
        up.shutdown()
        up.server_close()

if __name__ == "__main__":
    main()
