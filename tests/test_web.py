"""bouncer web: loopback-only server, same-origin proxy, CSRF and Host/Origin checks, demo data, gui launcher."""
import http.client
import http.server
import json
import os
import pathlib
import re
import socket
import tempfile
import threading
import unittest
from unittest import mock

from bouncer import paths
from bouncer import web
from bouncer.web import demo, server

ROOT = pathlib.Path(__file__).resolve().parent.parent
LEASE_VIEW = {"id": "L0042", "name": "build-api", "state": "queued", "machine": "workstation"}


class FakeBroker:
    """A tiny broker on 127.0.0.1: records every request and answers a few routes."""

    def __init__(self):
        self.seen = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                outer.seen.append((self.command, self.path, body))
                route = self.path.split("?")[0]
                code, out = 200, {}
                if route == "/v1/status":
                    out = {"version": "9.9.9", "ver": 5, "machines": {}, "running": [], "queue": [], "recent": []}
                elif route == "/v1/events":
                    out = {"events": [], "next_before": None}
                elif route == "/v1/lease":
                    if "missing" in self.path:
                        code, out = 404, {"error": "no such lease 'missing'"}
                    else:
                        out = {"lease": LEASE_VIEW, "history": [], "log_tail": None}
                elif route in ("/v1/cancel", "/v1/prio", "/v1/hold", "/v1/release", "/v1/submit"):
                    out = {"lease": LEASE_VIEW}
                raw = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _do

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class WebBase(unittest.TestCase):
    config_text = None            # contents of bouncer.toml, or None for "no config file"
    use_broker = True
    source = None                 # e.g. demo.DemoSource(); None means the real broker via bouncer.client

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = dict(os.environ)
        os.environ["BOUNCER_HOME"] = self.tmp.name
        cfg = pathlib.Path(self.tmp.name) / "bouncer.toml"
        os.environ["BOUNCER_CONFIG"] = str(cfg)
        if self.config_text is not None:
            cfg.write_text(self.config_text, encoding="utf-8")
        self.broker = FakeBroker() if self.use_broker else None
        os.environ["BOUNCER_ENDPOINT"] = f"tcp:127.0.0.1:{self.broker.port if self.broker else free_port()}"
        self.srv = server.make_server("127.0.0.1", 0, source=self.source)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        if self.broker:
            self.broker.stop()
        os.environ.clear()
        os.environ.update(self.env)
        self.tmp.cleanup()

    def req(self, method, path, body=None, headers=None, host=None, auth=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            h = dict(headers or {})
            if auth and not any(k.lower() in ("cookie", "authorization", "x-bouncer-auth") for k in h):
                h["Cookie"] = f"{server.SESSION_COOKIE}={self.srv.session_secret}"
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                h.setdefault("Content-Type", "application/json")
            c.putrequest(method, path, skip_host=True)
            c.putheader("Host", host or f"127.0.0.1:{self.port}")
            for k, v in h.items():
                c.putheader(k, v)
            if data is not None:
                c.putheader("Content-Length", str(len(data)))
            c.endheaders(data)
            r = c.getresponse()
            raw = r.read()
            return r.status, dict(r.getheaders()), raw
        finally:
            c.close()

    def jreq(self, *a, **kw):
        st, hd, raw = self.req(*a, **kw)
        return st, json.loads(raw or b"{}")

    def post(self, route, body, csrf=True, **kw):
        h = dict(kw.pop("headers", {}))
        if csrf:
            h["X-Bouncer-CSRF"] = self.srv.csrf
        return self.jreq("POST", "/api/" + route, body, headers=h, **kw)


class BindTest(unittest.TestCase):
    def test_refuses_non_loopback(self):
        for host in ("0.0.0.0", "192.168.1.20", "::", "example.com", ""):
            with self.assertRaises(ValueError, msg=host):
                server.make_server(host, 0)

    def test_binds_loopback_only(self):
        s = server.make_server("127.0.0.1", 0, source=demo.DemoSource())
        try:
            self.assertEqual(s.server_address[0], "127.0.0.1")
        finally:
            s.server_close()

    def test_main_rejects_other_hosts(self):
        with mock.patch("sys.stderr"):
            self.assertEqual(web.main(["--host", "0.0.0.0", "--port", "0"]), 2)


class StaticTest(WebBase):
    def test_index_has_csrf_and_is_not_cached(self):
        st, hd, raw = self.req("GET", "/")
        self.assertEqual(st, 200)
        self.assertTrue(hd["Content-Type"].startswith("text/html"))
        self.assertIn("no-store", hd["Cache-Control"])
        html = raw.decode()
        self.assertIn(f'name="bouncer-csrf" content="{self.srv.csrf}"', html)
        self.assertIn('name="bouncer-actions" content="true"', html)
        self.assertNotIn("{{", html)
        self.assertIn("default-src 'self'", hd["Content-Security-Policy"])

    def test_assets_and_content_types(self):
        for path, ctype in (("/app.js", "text/javascript"), ("/app.css", "text/css"), ("/favicon.svg", "image/svg+xml"),
                            ("/static/app.js", "text/javascript"), ("/favicon.ico", "image/svg+xml")):
            st, hd, raw = self.req("GET", path)
            self.assertEqual(st, 200, path)
            self.assertTrue(hd["Content-Type"].startswith(ctype), (path, hd["Content-Type"]))
            self.assertEqual(hd["Cache-Control"], "no-cache")
            self.assertEqual(hd["X-Content-Type-Options"], "nosniff")
            self.assertTrue(raw)

    def test_etag_revalidation(self):
        _, hd, _ = self.req("GET", "/app.css")
        st, _, raw = self.req("GET", "/app.css", headers={"If-None-Match": hd["ETag"]})
        self.assertEqual(st, 304)
        self.assertEqual(raw, b"")

    def test_unknown_and_traversal(self):
        for p in ("/nope", "/static/../server.py", "/..%2fserver.py", "/static/", "/app.js/../server.py"):
            st, _, _ = self.req("GET", p)
            self.assertEqual(st, 404, p)

    def test_app_has_no_external_urls(self):
        for name in ("index.html", "app.js", "app.css"):
            text = (server.STATIC_DIR / name).read_text(encoding="utf-8")
            self.assertFalse(re.search(r"(src|href)=[\"']https?://", text), name)
            self.assertNotIn("@import", text)
            self.assertFalse(re.search(r"url\(\s*[\"']?https?://", text), name)

    def test_healthz(self):
        st, j = self.jreq("GET", "/healthz", auth=False)
        self.assertEqual((st, j["app"], j["demo"]), (200, "bouncer-web", False))
        self.assertEqual(set(j), {"ok", "app", "demo", "version"})
        self.assertEqual(server.probe(self.port)["app"], "bouncer-web")


class AuthTest(WebBase):
    def test_unauthenticated_api_reads_and_writes_rejected(self):
        for route in ("status", "ping", "events", "metrics", "stats", "peaks", "denials"):
            st, j = self.jreq("GET", f"/api/{route}", auth=False)
            self.assertEqual(st, 401, route)
            self.assertTrue(j.get("auth_required"))
        st, j = self.post("cancel", {"ref": "L0042"}, auth=False)
        self.assertEqual(st, 401)
        self.assertTrue(j.get("auth_required"))
        self.assertEqual(self.broker.seen, [])

    def test_unauthenticated_index_never_leaks_csrf(self):
        st, hd, raw = self.req("GET", "/", auth=False)
        self.assertEqual(st, 200)
        self.assertIn("no-store", hd["Cache-Control"])
        html = raw.decode()
        self.assertNotIn(self.srv.csrf, html)
        self.assertIn('name="bouncer-csrf" content=""', html)
        self.assertIn('name="bouncer-auth" content="locked"', html)
        self.assertIn('name="bouncer-actions" content="false"', html)
        self.assertNotIn("{{", html)

    def test_static_assets_available_when_locked(self):
        for path in ("/app.css", "/app.js", "/favicon.svg"):
            st, _, raw = self.req("GET", path, auth=False)
            self.assertEqual(st, 200, path)
            self.assertTrue(raw)

    def test_auth_get_sets_httponly_samesite_strict_cookie_and_redirects(self):
        st, hd, _ = self.req("GET", f"/auth?token={self.srv.auth_token}", auth=False)
        self.assertEqual(st, 303)
        self.assertEqual(hd.get("Location"), "/")
        self.assertIn("no-store", hd.get("Cache-Control", ""))
        sc = hd.get("Set-Cookie", "")
        self.assertIn(f"{server.SESSION_COOKIE}={self.srv.session_secret}", sc)
        self.assertIn("HttpOnly", sc)
        self.assertIn("SameSite=Strict", sc)
        self.assertIn("Path=/", sc)
        cookie = sc.split(";", 1)[0]
        st2, _, raw2 = self.req("GET", "/", headers={"Cookie": cookie}, auth=False)
        self.assertEqual(st2, 200)
        html = raw2.decode()
        self.assertIn(f'name="bouncer-csrf" content="{self.srv.csrf}"', html)
        self.assertIn('name="bouncer-auth" content="ok"', html)
        st3, j3 = self.jreq("GET", "/api/status", headers={"Cookie": cookie}, auth=False)
        self.assertEqual((st3, j3["version"]), (200, "9.9.9"))

    def test_auth_get_rejects_bad_tokens_and_bad_host(self):
        for path in ("/auth", "/auth?token=wrong", "/auth?token="):
            st, hd, _ = self.req("GET", path, auth=False)
            self.assertEqual(st, 403, path)
            self.assertNotIn("Set-Cookie", hd)
        st, hd, _ = self.req("GET", f"/auth?token={self.srv.auth_token}", host="evil.example", auth=False)
        self.assertEqual(st, 403)
        self.assertNotIn("Set-Cookie", hd)

    def test_auth_post_flow(self):
        st, hd, raw = self.req("POST", "/auth", {"token": "nope"}, auth=False)
        self.assertEqual(st, 403)
        self.assertNotIn("Set-Cookie", hd)
        st, hd, raw = self.req("POST", "/auth", {"token": 123}, auth=False)
        self.assertEqual(st, 403)
        st, hd, raw = self.req("POST", "/auth", {"token": self.srv.auth_token}, auth=False)
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["ok"])
        sc = hd.get("Set-Cookie", "")
        self.assertIn("HttpOnly", sc)
        self.assertIn("SameSite=Strict", sc)

    def test_bearer_and_header_auth(self):
        for hdr in ({"Authorization": f"Bearer {self.srv.auth_token}"},
                    {"X-Bouncer-Auth": self.srv.auth_token}):
            st, j = self.jreq("GET", "/api/status", headers=hdr, auth=False)
            self.assertEqual((st, j["version"]), (200, "9.9.9"))
            st, _ = self.post("cancel", {"ref": "L0042"}, headers=hdr, auth=False)
            self.assertEqual(st, 200)
        st, _ = self.jreq("GET", "/api/status", headers={"Authorization": "Bearer wrong"}, auth=False)
        self.assertEqual(st, 401)

    def test_auth_file_permissions_and_cleanup(self):
        p = server.write_auth_file(self.port, self.srv.auth_token, pid=4242)
        try:
            self.assertTrue(p.is_file())
            if os.name != "nt":
                self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
            info = server.read_auth_file(self.port)
            self.assertEqual(info, {"port": self.port, "pid": 4242, "token": self.srv.auth_token})
            server.remove_auth_file(self.port, expected_token="other-token")
            self.assertTrue(p.is_file())
            server.remove_auth_file(self.port, expected_token=self.srv.auth_token)
            self.assertFalse(p.exists())
        finally:
            p.unlink(missing_ok=True)


class ProxyTest(WebBase):
    def test_get_status_is_proxied(self):
        st, j = self.jreq("GET", "/api/status")
        self.assertEqual(st, 200)
        self.assertEqual(j["version"], "9.9.9")
        self.assertEqual(self.broker.seen[-1][:2], ("GET", "/v1/status"))

    def test_query_passthrough(self):
        self.jreq("GET", "/api/events?n=5&machine=workstation&q=cargo+build&before=77")
        _, path, _ = self.broker.seen[-1]
        self.assertTrue(path.startswith("/v1/events?"))
        for frag in ("n=5", "machine=workstation", "before=77", "q=cargo+build"):
            self.assertIn(frag, path)

    def test_broker_errors_keep_their_code(self):
        st, j = self.jreq("GET", "/api/lease?ref=missing")
        self.assertEqual(st, 404)
        self.assertIn("no such lease", j["error"])

    def test_only_read_routes_over_get(self):
        for route in ("submit", "cancel", "heartbeat", "finish", "started", "reload", "batch", "nonsense"):
            st, _ = self.jreq("GET", f"/api/{route}")
            self.assertIn(st, (404, 405), route)
        self.assertEqual([s for s in self.broker.seen if s[0] != "GET"], [])
        self.assertEqual(self.broker.seen, [])

    def test_options_not_allowed(self):
        st, hd, _ = self.req("OPTIONS", "/api/status", headers={"Origin": "http://evil.example"})
        self.assertEqual(st, 405)
        self.assertNotIn("Access-Control-Allow-Origin", hd)


class ActionsTest(WebBase):
    def test_post_needs_csrf(self):
        st, j = self.post("cancel", {"ref": "L0042"}, csrf=False)
        self.assertEqual(st, 403)
        self.assertIn("CSRF", j["error"])
        st, j = self.post("cancel", {"ref": "L0042"}, csrf=False, headers={"X-Bouncer-CSRF": "wrong"})
        self.assertEqual(st, 403)
        self.assertEqual(self.broker.seen, [])

    def test_cancel_with_csrf_stamps_actor_and_filters_fields(self):
        st, j = self.post("cancel", {"ref": "L0042", "stop": True, "actor": "someone-else", "extra": 1})
        self.assertEqual(st, 200)
        self.assertEqual(j["lease"]["id"], "L0042")
        method, path, body = self.broker.seen[-1]
        self.assertEqual((method, path), ("POST", "/v1/cancel"))
        self.assertEqual(body, {"actor": "web", "ref": "L0042", "stop": True})

    def test_prio_hold_release(self):
        self.post("prio", {"ref": "L0042", "prio": "70"})
        self.assertEqual(self.broker.seen[-1][2], {"actor": "web", "ref": "L0042", "prio": 70})
        self.post("hold", {"machine": "workstation", "reason": " demo recording ", "pause": False})
        self.assertEqual(self.broker.seen[-1][2], {"actor": "web", "machine": "workstation", "reason": "demo recording", "pause": 0})
        self.post("release", {"machine": "workstation"})
        self.assertEqual(self.broker.seen[-1][2], {"actor": "web", "machine": "workstation"})

    def test_validation(self):
        self.assertEqual(self.post("hold", {"machine": "workstation", "reason": "  "})[0], 400)
        self.assertEqual(self.post("hold", {"machine": "workstation"})[0], 400)
        self.assertEqual(self.post("prio", {"ref": "L1", "prio": "high"})[0], 400)
        self.assertEqual(self.post("prio", {"ref": "L1", "prio": True})[0], 400)
        self.assertEqual(self.post("prio", {"ref": "L1", "prio": False})[0], 400)
        self.assertEqual(self.post("prio", {"ref": "L1", "prio": 1.5})[0], 400)
        self.assertEqual(self.post("cancel", {})[0], 400)
        for bad_bool in ("false", "true", 1, 0, None, []):
            self.assertEqual(self.post("cancel", {"ref": "L1", "stop": bad_bool})[0], 400, bad_bool)
            self.assertEqual(self.post("hold", {"machine": "workstation", "reason": "ok", "pause": bad_bool})[0], 400, bad_bool)
        self.assertEqual(self.broker.seen, [])

    def test_other_routes_cannot_be_posted(self):
        for route in ("submit", "batch", "finish", "reload", "heartbeat", "status"):
            st, _ = self.post(route, {})
            self.assertIn(st, (404, 405), route)
        self.assertEqual(self.broker.seen, [])

    def test_bad_host_header_blocked(self):
        for host in ("evil.example", "evil.example:%d", "127.0.0.1.evil.example", "192.168.0.5"):
            h = host % self.port if "%d" in host else host
            st, _, _ = self.req("GET", "/api/status", host=h)
            self.assertEqual(st, 403, h)
            st, _, _ = self.req("GET", "/", host=h)
            self.assertEqual(st, 403, h)
            st, _, _ = self.req("POST", "/api/cancel", {"ref": "L1"}, headers={"X-Bouncer-CSRF": self.srv.csrf}, host=h)
            self.assertEqual(st, 403, h)
        self.assertEqual(self.broker.seen, [])

    def test_loopback_host_names_allowed(self):
        for host in (f"localhost:{self.port}", f"127.0.0.1:{self.port}", f"[::1]:{self.port}"):
            st, _, _ = self.req("GET", "/healthz", host=host)
            self.assertEqual(st, 200, host)

    def test_bad_origin_blocked(self):
        h = {"X-Bouncer-CSRF": self.srv.csrf}
        for origin in ("http://evil.example", "https://127.0.0.1:%d" % self.port, "http://127.0.0.1:1", "null"):
            st, _, _ = self.req("POST", "/api/cancel", {"ref": "L1"}, headers=dict(h, Origin=origin))
            self.assertEqual(st, 403, origin)
            st, _, _ = self.req("GET", "/api/status", headers={"Origin": origin})
            self.assertEqual(st, 403, origin)
        self.assertEqual(self.broker.seen, [])
        ok = f"http://127.0.0.1:{self.port}"
        st, _, _ = self.req("POST", "/api/cancel", {"ref": "L1"}, headers=dict(h, Origin=ok))
        self.assertEqual(st, 200)

    def test_oversized_body(self):
        st, _, _ = self.req("POST", "/api/cancel", None, headers={"X-Bouncer-CSRF": self.srv.csrf, "Content-Length": "99999999"})
        self.assertEqual(st, 400)


class ActionsDisabledTest(WebBase):
    config_text = "[web]\nactions = false\n"

    def test_post_refused_even_with_csrf(self):
        st, j = self.post("cancel", {"ref": "L0042"})
        self.assertEqual(st, 403)
        self.assertIn("actions", j["error"])
        self.assertEqual(self.broker.seen, [])

    def test_reads_still_work_and_index_says_so(self):
        self.assertEqual(self.jreq("GET", "/api/status")[0], 200)
        _, _, raw = self.req("GET", "/")
        self.assertIn('name="bouncer-actions" content="false"', raw.decode())


class SettingsTest(WebBase):
    config_text = "[web]\nport = 4999\nactions = true\n"
    use_broker = False

    def test_web_settings_read_from_config(self):
        self.assertEqual(server.web_settings(), {"port": 4999, "actions": True})

    def test_defaults_without_config(self):
        os.environ["BOUNCER_CONFIG"] = str(pathlib.Path(self.tmp.name) / "missing.toml")
        self.assertEqual(server.web_settings(), {"port": paths.DEFAULT_WEB_PORT, "actions": True})

    def test_broken_config_retains_last_valid_actions_true(self):
        self.assertEqual(server.web_settings(), {"port": 4999, "actions": True})
        (pathlib.Path(self.tmp.name) / "bouncer.toml").write_text("this is [not toml", encoding="utf-8")
        self.assertEqual(server.web_settings(), {"port": 4999, "actions": True})

    def test_broken_config_never_reenables_disabled_actions(self):
        cfg = pathlib.Path(self.tmp.name) / "disabled.toml"
        cfg.write_text("[web]\nport = 4888\nactions = false\n", encoding="utf-8")
        os.environ["BOUNCER_CONFIG"] = str(cfg)
        self.assertEqual(server.web_settings(), {"port": 4888, "actions": False})
        cfg.write_text("this is [not toml", encoding="utf-8")
        self.assertEqual(server.web_settings(), {"port": 4888, "actions": False})

    def test_broken_config_without_prior_valid_fails_closed(self):
        cfg = pathlib.Path(self.tmp.name) / "broken_only.toml"
        cfg.write_text("this is [not toml", encoding="utf-8")
        os.environ["BOUNCER_CONFIG"] = str(cfg)
        self.assertFalse(server.web_settings()["actions"])


class BrokerDownTest(WebBase):
    use_broker = False

    def test_503_with_hint(self):
        st, j = self.jreq("GET", "/api/status")
        self.assertEqual(st, 503)
        self.assertTrue(j["broker_down"])
        self.assertIn("bouncer service start", j["error"])
        self.assertIn("bouncer daemon", j["error"])

    def test_actions_also_503(self):
        st, j = self.post("cancel", {"ref": "L1"})
        self.assertEqual(st, 503)

    def test_static_still_served(self):
        self.assertEqual(self.req("GET", "/")[0], 200)

    def test_recovers_when_broker_returns(self):
        self.assertEqual(self.jreq("GET", "/api/status")[0], 503)
        b = FakeBroker()
        try:
            os.environ["BOUNCER_ENDPOINT"] = f"tcp:127.0.0.1:{b.port}"
            self.assertEqual(self.jreq("GET", "/api/status")[0], 200)
        finally:
            b.stop()


@unittest.skipIf(os.name == "nt", "unix sockets")
class UnixSocketTest(WebBase):
    use_broker = False

    def test_proxy_over_unix_socket(self):
        from bouncer import client
        sock_path = os.path.join(self.tmp.name, "b.sock")

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                raw = b'{"ok": true, "version": "unix"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        class UnixServer(http.server.HTTPServer):
            address_family = socket.AF_UNIX

            def server_bind(self):
                self.socket.bind(self.server_address)
                self.server_name, self.server_port = "unix", 0

            def get_request(self):
                r, _ = self.socket.accept()
                return r, ("unix", 0)

        us = UnixServer(sock_path, H)
        threading.Thread(target=us.serve_forever, daemon=True).start()
        try:
            os.environ["BOUNCER_ENDPOINT"] = "unix:" + sock_path
            st, j = self.jreq("GET", "/api/ping")
            self.assertEqual((st, j["version"]), (200, "unix"))
            self.assertTrue(client.broker_up())
        finally:
            us.shutdown()
            us.server_close()


# ---- demo -------------------------------------------------------------------------------------------------------
def doc_lease_keys():
    text = (ROOT / "docs" / "api.md").read_text(encoding="utf-8")
    block = re.search(r"### Lease view\s+```json\n(.*?)```", text, re.S).group(1)
    return set(json.loads(block))


STATUS_KEYS = {"version", "now", "timezone", "ver", "config_error", "tick_error", "machines", "lanes", "usage",
               "manual_holds", "running", "queue", "recent", "peaks"}
MACHINE_KEYS = {"type", "os", "reachable", "note", "mem", "cpu", "gpus", "slots", "disks", "disk_gates", "psi", "holds",
                "pause_trigger", "holders", "unmanaged_top", "link"}
MEM_KEYS = {"basis", "total_gb", "used_gb", "cap_gb", "reserved_gb", "unmanaged_gb", "free_gb"}
SAMPLE_KEYS = {"ts", "machine", "mem_used_gb", "mem_reserved_gb", "mem_cap_gb", "cpu_load", "cpu_reserved", "gpu_util",
               "vram_used_mb", "running", "queued", "reachable"}
EVENT_KEYS = {"id", "ts", "lease", "machine", "kind", "actor", "msg"}


class DemoDataTest(unittest.TestCase):
    def setUp(self):
        self.d = demo.DemoSource()

    def test_status_shape(self):
        st = self.d.get("status", {})
        self.assertEqual(set(st), STATUS_KEYS)
        self.assertGreaterEqual(len(st["machines"]), 2)
        self.assertLessEqual(len(st["machines"]), 3)
        oses = {m["os"] for m in st["machines"].values()}
        self.assertIn("windows", oses)
        for name, m in st["machines"].items():
            self.assertEqual(set(m), MACHINE_KEYS, name)
            self.assertEqual(set(m["mem"]), MEM_KEYS)
            self.assertEqual(set(m["cpu"]), {"count", "cap", "base", "reserved", "load"})
            for g in m["gpus"]:
                self.assertEqual(set(g), {"id", "name", "total_mb", "used_mb", "util", "holders", "shared"})
            for s in m["slots"].values():
                self.assertEqual(set(s), {"cap", "used", "holders"})
            self.assertEqual(set(m["pause_trigger"]), {"active", "what", "since", "quiet_since"})
            self.assertEqual(set(m["link"]), {"mode", "node_version", "last_sync_at", "state_age_s", "errors"})
            self.assertLessEqual(m["mem"]["reserved_gb"] + m["mem"]["unmanaged_gb"], m["mem"]["total_gb"])
        win = [m for m in st["machines"].values() if m["os"] == "windows"][0]
        self.assertTrue(win["gpus"])
        self.assertTrue(win["pause_trigger"]["active"])
        self.assertEqual(win["mem"]["basis"], "commit")
        self.assertIsNone(win["cpu"]["load"])

    def test_lease_views_match_the_documented_shape(self):
        st = self.d.get("status", {})
        keys = doc_lease_keys()
        views = st["running"] + st["queue"] + st["recent"]
        self.assertTrue(views)
        for v in views:
            self.assertEqual(set(v), keys, v["id"])
            self.assertEqual(set(v["res"]), {"mem_gb", "cpu", "cpu_min", "gpu", "vram_gb", "vram_share", "slots", "worktree",
                                             "claude", "codex"})

    def test_running_queue_and_recent_are_realistic(self):
        st = self.d.get("status", {})
        self.assertGreaterEqual(len(st["running"]), 3)
        self.assertTrue(any(v["t3_thread"] for v in st["running"] + st["queue"]))
        self.assertTrue(all(v["measured_gb"] is not None for v in st["running"]))
        causes = {v["wait_cause"] for v in st["queue"]}
        self.assertGreaterEqual(len(causes), 6)
        for v in st["queue"]:
            self.assertTrue(v["wait_reason"])
        self.assertEqual([v["eff_prio"] for v in st["queue"]], sorted((v["eff_prio"] for v in st["queue"]), reverse=True))
        self.assertTrue(st["manual_holds"])
        self.assertTrue(any(v["state"].startswith("paused") for v in st["running"]))

    def test_measured_memory_moves(self):
        t = [1000.0]
        d = demo.DemoSource(clock=lambda: t[0])
        a = {v["id"]: v["measured_gb"] for v in d.get("status", {})["running"]}
        t[0] += 17
        b = {v["id"]: v["measured_gb"] for v in d.get("status", {})["running"]}
        self.assertNotEqual(a, b)

    def test_lease_route(self):
        j = self.d.get("lease", {"ref": "L0118", "n": "50", "log": "20"})
        self.assertEqual(set(j), {"lease", "history", "log_tail"})
        self.assertTrue(j["history"])
        self.assertTrue(0 < len(j["log_tail"]) <= 20)
        self.assertIsNone(self.d.get("lease", {"ref": "L0118"})["log_tail"])
        with self.assertRaises(Exception):
            self.d.get("lease", {"ref": "L9999"})

    def test_events_filter_and_pagination(self):
        j = self.d.get("events", {"n": "20"})
        self.assertEqual(len(j["events"]), 20)
        for e in j["events"]:
            self.assertEqual(set(e), EVENT_KEYS)
        ids = [e["id"] for e in j["events"]]
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertEqual(j["next_before"], ids[-1])
        older = self.d.get("events", {"n": "20", "before": str(j["next_before"])})
        self.assertTrue(all(e["id"] < j["next_before"] for e in older["events"]))
        seen = set()
        before = None
        while True:
            q = {"n": "100"}
            if before:
                q["before"] = str(before)
            page = self.d.get("events", q)
            for e in page["events"]:
                self.assertNotIn(e["id"], seen)
                seen.add(e["id"])
            before = page["next_before"]
            if not before:
                break
        self.assertGreater(len(seen), 150)
        by_lease = self.d.get("events", {"lease": "L0118"})["events"]
        self.assertTrue(by_lease and all(e["lease"] == "L0118" for e in by_lease))
        self.assertTrue(all(e["machine"] == "gpu-box" for e in self.d.get("events", {"machine": "gpu-box"})["events"]))
        self.assertTrue(all(e["kind"] == "fail" for e in self.d.get("events", {"kind": "fail"})["events"]))
        self.assertTrue(all("cargo" in e["msg"].lower() for e in self.d.get("events", {"q": "CARGO"})["events"]))

    def test_metrics_stats_peaks_denials(self):
        m = self.d.get("metrics", {"hours": "1"})
        self.assertIn("interval_s", m)
        self.assertEqual({s["machine"] for s in m["samples"]}, set(self.d.get("status", {})["machines"]))
        for s in m["samples"][:50]:
            self.assertEqual(set(s), SAMPLE_KEYS)
        win_samples = [s for s in m["samples"] if s["machine"] == "win-box"]
        self.assertTrue(win_samples and all(s["cpu_load"] is None for s in win_samples))
        one = self.d.get("metrics", {"hours": "6", "machine": "gpu-box"})
        self.assertEqual({s["machine"] for s in one["samples"]}, {"gpu-box"})
        week = self.d.get("metrics", {"hours": "168"})
        self.assertLess(len(week["samples"]), 4000)
        st = self.d.get("stats", {"hours": "24"})
        self.assertEqual(set(st), {"hours", "machines", "wait_causes"})
        for s in st["machines"].values():
            self.assertTrue({"total", "done", "failed", "cancelled", "lost", "wait_p50_s", "wait_p90_s", "wait_total_min",
                             "launch_p50_s", "launch_p90_s", "run_p50_s", "run_total_min", "decl_to_peak_p50"} <= set(s))
        pk = self.d.get("peaks", {})
        self.assertEqual(set(pk), {"peaks", "samples", "learned"})
        self.assertEqual(set(pk["learned"]), {"by_sig", "by_mk", "dur_by_sig", "dur_by_mk"})
        for v in pk["learned"]["by_mk"].values():
            self.assertEqual(set(v), {"gb", "n"})
        dn = self.d.get("denials", {})["denials"]
        self.assertTrue(dn)
        self.assertEqual(set(dn[0]), {"ts", "cmd", "rule", "cwd", "session"})

    def test_wait_returns_on_version_change_and_times_out(self):
        t = [5000.0]
        d = demo.DemoSource(clock=lambda: t[0])
        ver = d.get("status", {})["ver"]
        self.assertNotEqual(d.get("wait", {"ver": str(ver - 1)})["ver"], ver - 1)
        t[0] += 10                                   # time passes: the version moved on
        self.assertGreater(d.get("wait", {"ver": str(ver), "timeout": "1"})["ver"], ver)

    def test_actions_change_state(self):
        d = self.d
        r = d.post("cancel", {"ref": "L0130", "actor": "web"})
        self.assertEqual(r["lease"]["state"], "cancelled")
        st = d.get("status", {})
        self.assertNotIn("L0130", [v["id"] for v in st["queue"]])
        self.assertIn("L0130", [v["id"] for v in st["recent"]])
        with self.assertRaises(Exception):
            d.post("cancel", {"ref": "L0118"})                       # running: needs stop
        self.assertEqual(d.post("cancel", {"ref": "L0118", "stop": True})["lease"]["state"], "cancelled")
        d.post("prio", {"ref": "L0122", "prio": 80})
        self.assertEqual([v for v in d.get("status", {})["queue"] if v["id"] == "L0122"][0]["prio"], 80)
        d.post("hold", {"machine": "workstation", "reason": "testing", "pause": 1})
        st = d.get("status", {})
        self.assertIn("workstation", [h["machine"] for h in st["manual_holds"]])
        self.assertTrue(st["machines"]["workstation"]["holds"])
        d.post("release", {"machine": "workstation"})
        self.assertNotIn("workstation", [h["machine"] for h in d.get("status", {})["manual_holds"]])
        kinds = [e["kind"] for e in d.get("events", {"actor": "web", "n": "10"})["events"]]
        self.assertTrue({"cancel", "stop", "prio", "hold", "release"} <= set(kinds))


class DemoServerTest(WebBase):
    use_broker = False
    source = demo.DemoSource()

    def test_demo_served_without_a_broker(self):
        st, j = self.jreq("GET", "/api/status")
        self.assertEqual(st, 200)
        self.assertIn("machines", j)
        _, _, raw = self.req("GET", "/")
        self.assertIn('name="bouncer-mode" content="demo"', raw.decode())
        self.assertTrue(self.jreq("GET", "/healthz")[1]["demo"])

    def test_demo_actions_need_csrf_too(self):
        self.assertEqual(self.post("hold", {"machine": "workstation", "reason": "x"}, csrf=False)[0], 403)
        st, j = self.post("hold", {"machine": "workstation", "reason": "x"})
        self.assertEqual(st, 200)
        self.post("release", {"machine": "workstation"})

    def test_demo_not_found_maps_to_404(self):
        self.assertEqual(self.jreq("GET", "/api/lease?ref=L9999")[0], 404)


# ---- launching ---------------------------------------------------------------------------------------------------
class LauncherTest(unittest.TestCase):
    def test_linux_app_window_commands(self):
        which = {"chromium": "/usr/bin/chromium", "brave": "/usr/bin/brave"}
        with mock.patch("os.name", "posix"), mock.patch("sys.platform", "linux"), \
                mock.patch("shutil.which", lambda n: which.get(n)):
            cmds = web.app_window_commands("http://127.0.0.1:1/")
        self.assertEqual(cmds[0], ["/usr/bin/chromium", "--app=http://127.0.0.1:1/"])
        self.assertEqual(cmds[1][0], "/usr/bin/brave")

    def test_macos_uses_open_na(self):
        with mock.patch("os.name", "posix"), mock.patch("sys.platform", "darwin"), \
                mock.patch("os.path.isdir", lambda p: p == "/Applications/Google Chrome.app"):
            cmds = web.app_window_commands("http://127.0.0.1:1/")
        self.assertEqual(cmds, [["open", "-na", "Google Chrome", "--args", "--app=http://127.0.0.1:1/"]])

    def test_falls_back_to_default_browser(self):
        with mock.patch.object(web, "app_window_commands", return_value=[]), \
                mock.patch("webbrowser.open", return_value=True) as wo:
            self.assertEqual(web.open_app_window("http://127.0.0.1:1/"), "browser")
        wo.assert_called_once_with("http://127.0.0.1:1/")

    def test_spawns_the_first_command_that_works(self):
        with mock.patch.object(web, "app_window_commands", return_value=[["nope", "--app=x"], ["/bin/ok", "--app=x"]]), \
                mock.patch("subprocess.Popen", side_effect=[OSError("missing"), mock.Mock()]) as po:
            self.assertEqual(web.open_app_window("x"), "app:ok")
        self.assertEqual(po.call_count, 2)

    def test_gui_reuses_a_running_server_and_opens_a_window(self):
        tmp = tempfile.TemporaryDirectory()
        env = dict(os.environ)
        os.environ["BOUNCER_HOME"] = tmp.name
        os.environ["BOUNCER_CONFIG"] = os.path.join(tmp.name, "none.toml")
        srv = server.make_server("127.0.0.1", 0, source=demo.DemoSource())
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        port = srv.server_address[1]
        server.write_auth_file(port, srv.auth_token)
        try:
            with mock.patch.object(web, "open_app_window", return_value="app:chromium") as ow, \
                    mock.patch.object(web, "_spawn_web") as sp, mock.patch("builtins.print"), mock.patch("sys.stderr"):
                self.assertEqual(web.gui_main(["--port", str(port), "--demo"]), 0)
            ow.assert_called_once_with(f"http://127.0.0.1:{port}/auth?token={srv.auth_token}")
            sp.assert_not_called()
        finally:
            server.remove_auth_file(port, expected_token=srv.auth_token)
            srv.shutdown()
            srv.server_close()
            os.environ.clear()
            os.environ.update(env)
            tmp.cleanup()

    def test_gui_starts_web_when_nothing_listens(self):
        tmp = tempfile.TemporaryDirectory()
        env = dict(os.environ)
        os.environ["BOUNCER_HOME"] = tmp.name
        os.environ["BOUNCER_CONFIG"] = os.path.join(tmp.name, "none.toml")
        port = free_port()
        proc = mock.Mock()
        proc.poll.return_value = 1                   # the child "exited": gui must report it, not hang
        try:
            with mock.patch.object(web, "_spawn_web", return_value=(proc, "web.log")) as sp, \
                    mock.patch.object(web, "open_app_window") as ow, mock.patch("sys.stderr"):
                self.assertEqual(web.gui_main(["--port", str(port)]), 1)
            sp.assert_called_once_with(port, False)
            ow.assert_not_called()
        finally:
            os.environ.clear()
            os.environ.update(env)
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
