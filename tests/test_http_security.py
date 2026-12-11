"""HTTP baseline security tests: no wildcard CORS, 405 OPTIONS, JSON POST limits, and security headers."""
import http.client
import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "micropython", "smoke_guard"), os.path.join(ROOT, "server")]

from smoke_guard_engine import SmokeGuardStore
import smoke_guard_server


class _DummyBridge:
    mqtt_status = {"connected": False}

    def send_command(self, dev_id, payload):
        return []


def _req(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


def test_http_security_baseline(tmp_path):
    store = SmokeGuardStore(str(tmp_path / "sec.db"), str(tmp_path / "ev"))
    httpd = smoke_guard_server.create_server("127.0.0.1", 0, store, _DummyBridge())
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        status, headers, _ = _req(port, "GET", "/api/health")
        assert status == 200
        assert "access-control-allow-origin" not in headers
        assert headers.get("x-content-type-options") == "nosniff"
        assert headers.get("x-frame-options") == "DENY"
        assert headers.get("referrer-policy") == "no-referrer"

        status, headers, _ = _req(port, "OPTIONS", "/api/demo/scenario", headers={"Origin": "https://evil.example"})
        assert status == 405
        assert "access-control-allow-origin" not in headers

        status, _, _ = _req(port, "POST", "/api/demo/scenario", body=b"{}", headers={"Content-Type": "text/plain"})
        assert status == 415

        status, _, _ = _req(port, "POST", "/api/demo/scenario", body=b"[]", headers={"Content-Type": "application/json"})
        assert status == 400

        status, _, _ = _req(port, "POST", "/api/demo/scenario", body=b"x" * 70000, headers={"Content-Type": "application/json"})
        assert status == 413
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()
