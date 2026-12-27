#!/usr/bin/env python3
"""Comprehensive headless E2E test suite for the compiled Switchyard Blood binary.
Cleans up every temporary server/socket on exit."""
import hashlib
import http.client
import http.server
import json
import os
import pathlib
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
import urllib.error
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
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path == "/chunked":
            chunks = [b"chunk-one-", b"chunk-two-" * 20, b"chunk-end!"]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            for ch in chunks:
                self.wfile.write(f"{len(ch):x}\r\n".encode() + ch + b"\r\n")
                self.wfile.flush()
                time.sleep(0.01)
            self.wfile.write(b"0\r\n\r\n")
            return
        if self.path == "/large-512k":
            body = (b"0123456789ABCDEF" * 32768)  # 524,288 bytes
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/large-1m":
            body = (b"SWITCHYARD-1MB--" * 65536)  # 1,048,576 bytes
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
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
        digest = hashlib.sha256(data).hexdigest()[:16]
        body = f"posted:{len(data)}:{digest}".encode()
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
        expect_dig = hashlib.sha256(b"hello-rail").hexdigest()[:16]
        post_req = subprocess.run(
            ["curl", "-sS", "--max-time", "3", "-X", "POST", "-d", "hello-rail", f"http://127.0.0.1:{proxy_port}/orders"],
            capture_output=True, text=True,
        )
        assert post_req.returncode == 0 and post_req.stdout == f"posted:10:{expect_dig}", (post_req.returncode, post_req.stdout)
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

        # 11. Chunked transfer-encoding response stays intact
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=4)
        conn.request("GET", "/chunked")
        resp = conn.getresponse()
        ch_body = resp.read()
        conn.close()
        expected_chunk = b"chunk-one-" + (b"chunk-two-" * 20) + b"chunk-end!"
        assert resp.status == 200 and ch_body == expected_chunk, (resp.status, len(ch_body))
        results.append(("chunked_rx", f"OK {len(ch_body)} B intact"))

        # 12. Large 512 KB and 1 MB responses stay byte-for-byte intact
        for label, path, expect_bytes in [
            ("large_512k", "/large-512k", b"0123456789ABCDEF" * 32768),
            ("large_1m", "/large-1m", b"SWITCHYARD-1MB--" * 65536),
        ]:
            t0 = time.monotonic()
            c_lg = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=6)
            c_lg.request("GET", path)
            r_lg = c_lg.getresponse()
            lg_body = r_lg.read()
            c_lg.close()
            dt_lg = (time.monotonic() - t0) * 1000
            assert r_lg.status == 200 and hashlib.sha256(lg_body).digest() == hashlib.sha256(expect_bytes).digest(), (label, len(lg_body))
            results.append((label, f"OK {len(lg_body)} B sha256 match ({dt_lg:.1f} ms)"))

        # 13. Large 256 KB POST upload intact
        big_post = b"UPLOAD-DATA-BLOCK!" * 14563  # ~262 KB
        big_dig = hashlib.sha256(big_post).hexdigest()[:16]
        c_up = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=6)
        c_up.request("POST", "/upload", body=big_post, headers={"Content-Length": str(len(big_post))})
        r_up = c_up.getresponse()
        up_body = r_up.read().decode()
        c_up.close()
        assert r_up.status == 201 and up_body == f"posted:{len(big_post)}:{big_dig}", (r_up.status, up_body)
        results.append(("post_256k", f"OK {len(big_post)} B sha256 match"))

        # 14. Per-path rule (match_prefix="/api" spares /health while resetting /api/*)
        post_config(ui_port, {"reset_pct": 100, "drop_pct": 0, "latency_ms": 0, "slow_bps": 0, "match_prefix": "/api"})
        st_h, body_h, dt_h = raw_http_get(proxy_port, "/health")
        assert st_h == "OK" and b"upstream:/health:" in body_h, (st_h, body_h[:80])
        st_a, _, _ = raw_http_get(proxy_port, "/api/orders")
        assert st_a == "TCP_RST", f"expected /api/orders to TCP_RST, got {st_a}"
        post_config(ui_port, {"reset_pct": 0, "match_prefix": ""})
        results.append(("route_match", f"OK /health={dt_h:.1f}ms, /api/orders=TCP_RST"))

        # 15. Invalid POST /api/config payloads rejected atomically (400, state untouched)
        before_cfg = get_state(ui_port)["config"]
        for bad_name, bad_payload in [
            ("empty", b""),
            ("partial_bad", b'{"latency_ms":999,"drop_pct":"oops"}'),
            ("array", b"[1,2,3]"),
            ("trailing", b'{"latency_ms":50} junk'),
            ("bad_prefix", b'{"match_prefix":"no-leading-slash"}'),
        ]:
            req = urllib.request.Request(
                f"http://127.0.0.1:{ui_port}/api/config",
                data=bad_payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            got_code = 0
            try:
                urllib.request.urlopen(req, timeout=3)
            except urllib.error.HTTPError as e:
                got_code = e.code
            assert got_code == 400, (bad_name, got_code)
            after_cfg = get_state(ui_port)["config"]
            assert after_cfg == before_cfg, (bad_name, before_cfg, after_cfg)
        results.append(("invalid_cfg", "OK 5/5 rejected (400, atomic)"))

        # 16. SSE mid-stream disconnect (open 4 extra, RST 2 + FIN 1 mid-burst, check exact sse_clients)
        extra_socks = []
        for _ in range(4):
            es = socket.create_connection(("127.0.0.1", ui_port), timeout=3)
            es.sendall(f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:{ui_port}\r\n\r\n".encode())
            extra_socks.append(es)
        time.sleep(0.15)
        assert get_state(ui_port)["sse_clients"] == 5, get_state(ui_port)
        # RST two clients abruptly
        for es in extra_socks[:2]:
            es.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            es.close()
        # Clean FIN close one client
        extra_socks[2].close()
        # Fire requests to trigger SSE broadcasts & dead pruning
        for i in range(4):
            raw_http_get(proxy_port, f"/sse-churn-{i}")
        time.sleep(0.65)
        st_sse = get_state(ui_port)
        assert st_sse["sse_clients"] == 2, f"expected 2 surviving SSE clients, got {st_sse['sse_clients']}"
        extra_socks[3].close()
        time.sleep(0.15)
        results.append(("sse_churn", "OK 5 -> RST2+FIN1 -> 2 exact"))

        # 17. Dead / unreachable upstream returns clean HTTP 502 Bad Gateway
        dead_port = free_port()
        dead_proxy = free_port()
        dead_ui = free_port()
        dproc = subprocess.Popen(
            [str(BIN), "--listen", f"127.0.0.1:{dead_proxy}", "--upstream", f"127.0.0.1:{dead_port}", "--ui-port", str(dead_ui)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            for _ in range(30):
                try:
                    get_state(dead_ui)
                    break
                except Exception:
                    time.sleep(0.05)
            st_502, body_502, dt_502 = raw_http_get(dead_proxy, "/no-upstream")
            assert st_502 == "OK" and b"502 Bad Gateway" in body_502, (st_502, body_502[:120])
            results.append(("dead_up_502", f"OK 502 Bad Gateway ({dt_502:.1f} ms)"))
        finally:
            dproc.terminate()
            try: dproc.wait(timeout=3)
            except Exception: dproc.kill()

        # 18. SSE telemetry stream check
        sse_stop.set()
        sse_thr.join(timeout=2)
        joined = "".join(sse_events)
        for ev_name in ["event: state", "event: route", "event: complete", "event: dropped", "event: reset", "event: config"]:
            assert ev_name in joined, f"missing SSE {ev_name}"
        results.append(("sse_stream", f"OK ({len(joined)} bytes)"))

        # 19. Check stats counters & RSS
        final_state = get_state(ui_port)
        fs = final_state["stats"]
        assert fs["ok"] >= 25 and fs["dropped"] >= 2 and fs["reset"] >= 3, fs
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
