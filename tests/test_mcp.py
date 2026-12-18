"""bouncer.mcp: JSON-RPC round trips against a fake broker (a tiny HTTP server on a loopback port)."""
import http.server
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

from bouncer import mcp

ROOT = pathlib.Path(__file__).resolve().parent.parent
NOW = 1797000000.0

LEASE_Q = {"id": "L0042", "name": "build-api", "owner": "api@t3:thr-1", "t3_thread": "thr-1", "actor": "mcp", "machine": "workstation",
           "kind": "build", "prio": 50, "eff_prio": 53, "state": "queued",
           "res": {"mem_gb": 8, "cpu": 4, "slots": []}, "est_min": 15, "after": [],
           "wait_reason": "waiting: workstation mem needs 8.0 GB, free after reservations 3.2 GB (L0040 reserves 9.0)",
           "wait_cause": "mem", "eta": NOW + 600, "launch": {"type": "shell", "script": "cargo build", "cwd": "/src/api"}}
LEASE_DONE = dict(LEASE_Q, state="done", exit_code=0, started_at=NOW - 300, ended_at=NOW, wait_reason=None, eta=None, peak_gb=5.2)
LEASE_FAIL = dict(LEASE_DONE, state="failed", exit_code=101)
LEASE_OTHER = dict(LEASE_Q, id="L0007", name="render", owner="other-agent@mcp", t3_thread=None)
STATUS = {"version": "0.1.0", "now": NOW, "ver": 5, "config_error": None, "tick_error": None,
          "machines": {"workstation": {
              "type": "local", "os": "linux", "reachable": True, "note": None,
              "mem": {"basis": "ram", "total_gb": 62.0, "used_gb": 21.3, "cap_gb": 54.0, "reserved_gb": 12.0, "unmanaged_gb": 14.1, "free_gb": 27.9},
              "cpu": {"count": 16, "cap": 12, "reserved": 6, "load": [3.1, 2.8, 2.5]},
              "gpus": [{"id": "gpu0", "name": "RTX", "total_mb": 12288, "used_mb": 2048, "util": 3, "holders": ["L0041"]}],
              "slots": {"heavy": {"cap": 2, "used": 1, "holders": ["L0041"]}},
              "holds": [{"kind": "manual", "reason": "recording a demo", "since": NOW - 100}],
              "pause_trigger": {"active": False}, "link": {"errors": []}}},
          "lanes": {"claude": {"cap": 1, "used": 0}}, "usage": {},
          "running": [dict(LEASE_Q, id="L0041", name="render-intro", state="running", started_at=NOW - 120, measured_gb=6.5,
                           owner="someone@mcp", t3_thread=None)],
          "queue": [LEASE_Q], "recent": [LEASE_DONE]}


class FakeBrokerApi:
    """Answers /v1 routes from a dict of `(method, route) -> callable(query, body) | value`; records every request."""

    def __init__(self, routes=None):
        self.routes, self.requests = dict(routes or {}), []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self, method):
                u = urllib.parse.urlparse(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                route = u.path.removeprefix("/v1/")
                outer.requests.append((method, route, q, body, self.headers.get("Authorization")))
                h = outer.routes.get((method, route))
                code, out = 200, {"error": f"no route {method} {route}"} if h is None else h
                if h is None:
                    code = 404
                elif callable(h):
                    out = h(q, body)
                    if isinstance(out, tuple):
                        code, out = out
                body_bytes = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body_bytes)))
                self.end_headers()
                self.wfile.write(body_bytes)

            def do_GET(self):
                self._do("GET")

            def do_POST(self):
                self._do("POST")

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        self.endpoint = f"tcp:127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()

    def posts(self, route):
        return [r[3] for r in self.requests if r[0] == "POST" and r[1] == route]


class McpCase(unittest.TestCase):
    config_text = None
    env = {}

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        cfg = os.path.join(self.tmp, "bouncer.toml")
        if self.config_text is not None:
            with open(cfg, "w", encoding="utf-8") as f:
                f.write(self.config_text)
        self.api = FakeBrokerApi(self.routes())
        self.addCleanup(self.api.close)
        env = {"BOUNCER_HOME": self.tmp, "BOUNCER_CONFIG": cfg, "BOUNCER_ENDPOINT": self.api.endpoint}
        env.update(self.env)
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        for k in ("T3CODE_THREAD_ID", "T3CODE_CLI_PATH", "BOUNCER_OWNER"):
            if k not in env:
                os.environ.pop(k, None)
        self.srv = mcp.Server()

    def routes(self):
        return {}

    def rpc(self, method, params=None, mid=1):
        msg = {"jsonrpc": "2.0", "method": method}
        if mid is not None:
            msg["id"] = mid
        if params is not None:
            msg["params"] = params
        out = self.srv.handle_line(json.dumps(msg))
        return json.loads(out) if out else None

    def call(self, name, args=None):
        r = self.rpc("tools/call", {"name": name, "arguments": args or {}})
        self.assertNotIn("error", r, r)
        return r["result"]

    def text(self, name, args=None):
        r = self.call(name, args)
        return r["content"][0]["text"], r


class TestProtocol(McpCase):
    def test_initialize_negotiates_the_revision(self):
        for asked, want in (("2025-06-18", "2025-06-18"), ("2025-03-26", "2025-03-26"), ("2024-11-05", "2024-11-05"),
                            ("2031-01-01", "2025-06-18"), (None, "2025-06-18")):
            srv = mcp.Server()
            out = json.loads(srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                                         "params": {"protocolVersion": asked, "capabilities": {},
                                                                    "clientInfo": {"name": "t", "version": "1"}}})))
            self.assertEqual(out["result"]["protocolVersion"], want)
        res = out["result"]
        self.assertEqual(res["serverInfo"]["name"], "bouncer")
        self.assertIn("tools", res["capabilities"])
        self.assertIn("bouncer run", res["instructions"])
        self.assertIn("not an MCP tool", res["instructions"])

    def test_notifications_get_no_reply_and_ping_works(self):
        self.assertIsNone(self.rpc("notifications/initialized", mid=None))
        self.assertIsNone(self.rpc("notifications/cancelled", {"requestId": 3}, mid=None))
        self.assertEqual(self.rpc("ping")["result"], {})

    def test_error_codes(self):
        self.assertEqual(self.rpc("nope")["error"]["code"], -32601)
        self.assertEqual(self.rpc("tools/call", {"name": "nope"})["error"]["code"], -32602)
        self.assertEqual(self.rpc("tools/call", {})["error"]["code"], -32602)
        self.assertEqual(self.rpc("tools/call", {"name": "bouncer_status", "arguments": [1]})["error"]["code"], -32602)
        p = json.loads(self.srv.handle_line("{not json"))
        self.assertEqual((p["error"]["code"], p["id"]), (-32700, None))
        i = json.loads(self.srv.handle_line(json.dumps({"id": 4, "method": 5})))
        self.assertEqual((i["error"]["code"], i["id"]), (-32600, 4))
        self.assertEqual(self.rpc("ping", [1])["error"]["code"], -32602)
        self.assertIsNone(self.srv.handle_line("   "))

    def test_unknown_notification_is_silent_but_non_notifications_require_id(self):
        self.assertIsNone(self.rpc("notifications/something", mid=None))
        for method in ("tools/call", "tools/list", "ping", "initialize", "something/else"):
            with self.subTest(method=method):
                r = self.rpc(method, {"name": "bouncer_status", "arguments": {}} if method == "tools/call" else None, mid=None)
                self.assertIsNotNone(r)
                self.assertEqual((r["error"]["code"], r["id"]), (-32600, None))
        # no-ID tools/call must NOT invoke the tool or contact the broker
        self.assertEqual(self.api.requests, [])

    def test_invalid_ids_and_envelopes_are_rejected_without_dispatch(self):
        for bad_id in (True, False, None, [1], {"a": 1}, 1.5):
            with self.subTest(bad_id=bad_id):
                raw = json.dumps({"jsonrpc": "2.0", "id": bad_id, "method": "tools/call",
                                  "params": {"name": "bouncer_status", "arguments": {}}})
                r = json.loads(self.srv.handle_line(raw))
                self.assertEqual((r["error"]["code"], r["id"]), (-32600, None))
        for raw in ("123", '"hi"', "true", "null", json.dumps({"jsonrpc": "1.0", "id": 1, "method": "ping"}),
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": ""}),
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "notifications/initialized"})):
            with self.subTest(raw=raw):
                r = json.loads(self.srv.handle_line(raw))
                self.assertEqual(r["error"]["code"], -32600)
        self.assertEqual(self.api.requests, [])

    def test_batches_are_gated_by_protocol_version(self):
        batch = json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                            {"jsonrpc": "2.0", "method": "notifications/initialized"},
                            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
        # Default / 2025-06-18 rejects batches per MCP 2025-06-18
        r = json.loads(self.srv.handle_line(batch))
        self.assertEqual((r["error"]["code"], r["id"]), (-32600, None))
        self.assertEqual(json.loads(self.srv.handle_line("[]"))["error"]["code"], -32600)
        # Older negotiated revisions accept batches
        for rev in ("2025-03-26", "2024-11-05"):
            with self.subTest(rev=rev):
                srv = mcp.Server()
                srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                                            "params": {"protocolVersion": rev, "capabilities": {},
                                                       "clientInfo": {"name": "t", "version": "1"}}}))
                out = json.loads(srv.handle_line(batch))
                self.assertEqual([x["id"] for x in out], [1, 2])
                self.assertEqual(json.loads(srv.handle_line("[]"))["error"]["code"], -32600)

    def test_cancel_description_matches_broker_stop_semantics(self):
        tools = {t["name"]: t for t in self.rpc("tools/list")["result"]["tools"]}
        desc = tools["bouncer_cancel"]["description"].lower()
        self.assertIn("stop=true", desc)
        self.assertIn("queued", desc)
        self.assertNotIn("release a running one", desc)

    def test_tools_list_shape(self):
        tools = self.rpc("tools/list")["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(names, ["bouncer_status", "bouncer_submit", "bouncer_wait", "bouncer_show", "bouncer_log",
                                 "bouncer_cancel", "bouncer_prio", "bouncer_eta"])
        for t in tools:
            self.assertEqual(t["inputSchema"]["type"], "object", t["name"])
            self.assertGreater(len(t["description"]), 80, t["name"])
            for req in t["inputSchema"].get("required", []):
                self.assertIn(req, t["inputSchema"]["properties"], t["name"])
        json.dumps(tools)

    def test_the_older_protocol_gets_no_structured_content(self):
        self.srv.dispatch("initialize", {"protocolVersion": "2024-11-05"})
        self.api.routes[("GET", "wait")] = {"lease": LEASE_DONE, "done": True}
        r = self.srv.dispatch("tools/call", {"name": "bouncer_wait", "arguments": {"ref": "L0042"}})
        self.assertNotIn("structuredContent", r)
        self.srv.dispatch("initialize", {"protocolVersion": "2025-06-18"})
        r = self.srv.dispatch("tools/call", {"name": "bouncer_wait", "arguments": {"ref": "L0042"}})
        self.assertEqual(r["structuredContent"]["done"], True)


class TestHoldsGate(McpCase):
    def test_hold_tools_are_off_by_default(self):
        names = [t["name"] for t in self.rpc("tools/list")["result"]["tools"]]
        self.assertNotIn("bouncer_hold", names)
        self.assertEqual(self.rpc("tools/call", {"name": "bouncer_release", "arguments": {"machine": "m"}})["error"]["code"], -32602)
        self.assertEqual(self.api.posts("release"), [])


class TestHoldsEnabled(McpCase):
    config_text = "[mcp]\nallow_holds = true\n"

    def routes(self):
        return {("POST", "hold"): {"holds": [{"machine": "workstation"}]}, ("POST", "release"): {"holds": []}}

    def test_hold_and_release_when_the_config_allows_it(self):
        names = [t["name"] for t in self.rpc("tools/list")["result"]["tools"]]
        self.assertIn("bouncer_hold", names)
        self.assertIn("bouncer_release", names)
        t, r = self.text("bouncer_hold", {"machine": "workstation", "reason": "demo"})
        self.assertFalse(r["isError"])
        self.assertEqual(self.api.posts("hold")[0]["reason"], "demo")
        self.assertEqual(self.api.posts("hold")[0]["actor"], "mcp")
        self.assertIs(self.api.posts("hold")[0]["pause"], True)        # the broker insists on a real boolean
        self.text("bouncer_release", {"machine": "workstation"})
        self.assertEqual(self.api.posts("release")[0]["machine"], "workstation")

    def test_hold_rejects_non_boolean_pause(self):
        for bad in ("false", "true", 0, 1, [], {}):
            with self.subTest(pause=bad):
                r = self.call("bouncer_hold", {"machine": "workstation", "reason": "demo", "pause": bad})
                self.assertTrue(r["isError"])
                self.assertIn("boolean", r["content"][0]["text"])
        self.assertEqual(self.api.posts("hold"), [])
        r = self.call("bouncer_hold", {"machine": "workstation", "reason": "demo", "pause": False})
        self.assertFalse(r["isError"])
        self.assertIs(self.api.posts("hold")[0]["pause"], False)


class TestStatus(McpCase):
    env = {"T3CODE_THREAD_ID": "thr-1"}

    def routes(self):
        return {("GET", "status"): STATUS}

    def test_compact_summary_has_what_an_agent_needs(self):
        t, r = self.text("bouncer_status")
        self.assertFalse(r["isError"])
        self.assertIn("workstation (linux, local): memory 27.9 GB free of 54.0", t)
        self.assertIn("HOLD (manual): recording a demo", t)
        self.assertIn("no new work starts here until the human lifts it", t)
        self.assertIn("slots heavy 1/2", t)
        self.assertIn("gpu0 RTX: 10.0 GB VRAM free", t)
        self.assertIn("L0041 render-intro [build] running on workstation", t)
        self.assertIn("1. L0042 build-api [build] queued on workstation (yours)", t)
        self.assertIn("free after reservations 3.2 GB (L0040 reserves 9.0)", t)
        self.assertIn("expected start in 10m", t)
        self.assertNotIn("Full JSON", t)
        self.assertNotIn("structuredContent", r)

    def test_full_adds_json_and_a_machine_filter_narrows(self):
        t, r = self.text("bouncer_status", {"full": True})
        self.assertIn("Full JSON", t)
        self.assertEqual(r["structuredContent"]["status"]["version"], "0.1.0")
        t, _ = self.text("bouncer_status", {"machine": "elsewhere"})
        self.assertNotIn("workstation (linux", t)

    def test_config_error_is_shown(self):
        self.api.routes[("GET", "status")] = dict(STATUS, config_error="line 3: bad key")
        t, _ = self.text("bouncer_status")
        self.assertIn("CONFIG ERROR", t)
        self.assertIn("line 3: bad key", t)

    def test_full_rejects_non_boolean(self):
        for bad in ("false", "true", 1, 0):
            with self.subTest(full=bad):
                r = self.call("bouncer_status", {"full": bad})
                self.assertTrue(r["isError"])
                self.assertIn("boolean", r["content"][0]["text"])
        self.assertEqual(self.api.requests, [])

    def test_unreachable_machine(self):
        st = json.loads(json.dumps(STATUS))
        st["machines"]["workstation"].update(reachable=False, note="ssh timed out")
        self.api.routes[("GET", "status")] = st
        t, _ = self.text("bouncer_status")
        self.assertIn("UNREACHABLE - ssh timed out", t)


class TestBrokerDown(McpCase):
    def test_a_down_broker_is_an_error_result_that_says_how_to_start_it(self):
        self.api.close()
        for name, args in (("bouncer_status", {}), ("bouncer_wait", {"ref": "L1"}), ("bouncer_submit", {"type": "shell", "script": "x"})):
            r = self.call(name, args)
            self.assertTrue(r["isError"], name)
            self.assertIn("bouncer daemon", r["content"][0]["text"])
            self.assertIn("bouncer service install", r["content"][0]["text"])

    def test_http_errors_are_surfaced_with_the_message(self):
        self.api.routes[("GET", "lease")] = lambda q, b: (404, {"error": "no such lease L9"})
        r = self.call("bouncer_show", {"ref": "L9"})
        self.assertTrue(r["isError"])
        self.assertIn("no such lease L9", r["content"][0]["text"])


class TestSubmit(McpCase):
    env = {"T3CODE_THREAD_ID": "thr-1", "T3CODE_CLI_PATH": "/opt/t3/bin/t3"}

    def routes(self):
        return {("POST", "submit"): lambda q, b: {"lease": dict(LEASE_Q, name=b.get("name"), notify="t3" if b.get("t3_thread") else "none")}}

    def test_t3_attribution_and_wake_on_finish(self):
        t, r = self.text("bouncer_submit", {"type": "shell", "script": "cargo build", "name": "build-api", "kind": "build",
                                            "mem_gb": 8, "cpu": 4, "slots": ["heavy"], "after": ["gen"], "prio": 60,
                                            "est_min": 15, "give_up_in_min": 90, "retries": 1, "gpu": "any", "vram_gb": 4})
        self.assertFalse(r["isError"], t)
        body = self.api.posts("submit")[0]
        self.assertEqual(body["actor"], "mcp")
        self.assertEqual(body["owner"], os.path.basename(os.getcwd()) + "@t3:thr-1")
        self.assertEqual((body["t3_thread"], body["t3_cli"]), ("thr-1", "/opt/t3/bin/t3"))
        self.assertEqual(body["res"], {"mem_gb": 8, "cpu": 4, "gpu": "any", "vram_gb": 4, "slots": ["heavy"]})
        self.assertEqual((body["name"], body["kind"], body["after"], body["prio"], body["est_min"], body["give_up_in_min"], body["retries"]),
                         ("build-api", "build", ["gen"], 60, 15, 90, 1))
        self.assertEqual(body["launch"], {"type": "shell", "script": "cargo build", "cwd": os.getcwd()})
        self.assertIn("woken", t)
        self.assertIn("bouncer_wait", t)
        self.assertEqual(r["structuredContent"]["lease"]["id"], "L0042")

    def test_notify_is_left_to_the_broker_unless_asked(self):
        self.text("bouncer_submit", {"type": "shell", "script": "x"})
        self.assertNotIn("notify", self.api.posts("submit")[0])
        self.text("bouncer_submit", {"type": "shell", "script": "x", "notify": "none"})
        self.assertEqual(self.api.posts("submit")[1]["notify"], "none")

    def test_owner_env_override_and_no_t3(self):
        with mock.patch.dict(os.environ, {"BOUNCER_OWNER": "ci-bot"}):
            self.text("bouncer_submit", {"type": "shell", "script": "x"})
        self.assertEqual(self.api.posts("submit")[0]["owner"], "ci-bot")
        for k in ("T3CODE_THREAD_ID", "T3CODE_CLI_PATH"):
            os.environ.pop(k)
        self.text("bouncer_submit", {"type": "shell", "script": "x"})
        b = self.api.posts("submit")[1]
        self.assertEqual(b["owner"], os.path.basename(os.getcwd()))      # the owner the CLI records
        for k in ("t3_thread", "t3_cli", "notify"):
            self.assertNotIn(k, b)

    def test_launch_types(self):
        self.text("bouncer_submit", {"type": "cmd", "argv": ["ffmpeg", "-i", "a", "b"], "env": {"A": "1"}, "restartable": True,
                                     "machine": "gpu-box", "cwd": "D:/work"})
        self.assertEqual(self.api.posts("submit")[0]["launch"],
                         {"type": "cmd", "argv": ["ffmpeg", "-i", "a", "b"], "cwd": "D:/work", "env": {"A": "1"}, "restartable": True})
        self.assertEqual(self.api.posts("submit")[0]["machine"], "gpu-box")
        self.text("bouncer_submit", {"type": "powershell", "script": "C:/s/run.ps1", "args": ["-x"], "machine": "gpu-box"})
        self.assertEqual(self.api.posts("submit")[1]["launch"], {"type": "powershell", "script": "C:/s/run.ps1", "args": ["-x"]})
        self.text("bouncer_submit", {"type": "claude", "prompt": "fix it", "worktree": "/w/x", "model": "m", "extra_args": ["--a"]})
        self.assertEqual(self.api.posts("submit")[2]["launch"],
                         {"type": "claude", "prompt": "fix it", "model": "m", "extra_args": ["--a"], "worktree": "/w/x"})

    def test_bad_arguments_are_tool_errors_not_protocol_errors(self):
        for args in ({}, {"type": "nope"}, {"type": "cmd"}, {"type": "cmd", "argv": "ls"}, {"type": "shell"},
                     {"type": "codex"}, {"type": "shell", "script": "x", "mem_gb": "lots"}, {"type": "shell", "script": "x", "prio": 500},
                     {"type": "shell", "script": "x", "notify": "email"}, {"type": "shell", "script": "x", "env": {"A": 1}},
                     {"type": "shell", "script": "x", "after": "gen"},
                     {"type": "shell", "script": "x", "restartable": "false"},
                     {"type": "shell", "script": "x", "mem_exact": "false"},
                     {"type": "shell", "script": "x", "mem_soft": 1}):
            r = self.call("bouncer_submit", args)
            self.assertTrue(r["isError"], args)
        self.assertEqual(self.api.posts("submit"), [])


class TestWaitShowLog(McpCase):
    env = {"T3CODE_THREAD_ID": "thr-1"}

    def test_wait_passes_a_bounded_timeout_and_explains_each_outcome(self):
        self.api.routes[("GET", "wait")] = lambda q, b: {"lease": LEASE_Q, "done": False}
        t, r = self.text("bouncer_wait", {"ref": "L0042", "timeout_s": 55})
        q = self.api.requests[-1][2]
        self.assertEqual((q["ref"], q["until"], q["timeout"]), ("L0042", "done", "55"))
        self.assertTrue(t.startswith("NOT YET"))
        self.assertIn("call bouncer_wait again", t.lower().replace("call bouncer_wait", "call bouncer_wait"))
        self.assertFalse(r["structuredContent"]["done"])
        self.assertTrue(self.call("bouncer_wait", {"ref": "x", "timeout_s": 56})["isError"])
        self.assertTrue(self.call("bouncer_wait", {"ref": "x", "until": "never"})["isError"])
        self.assertTrue(self.call("bouncer_wait", {})["isError"])
        self.text("bouncer_wait", {"ref": "L0042"})
        self.assertEqual(self.api.requests[-1][2]["timeout"], "50")

        self.api.routes[("GET", "wait")] = {"lease": LEASE_DONE, "done": True}
        t, _ = self.text("bouncer_wait", {"ref": "L0042"})
        self.assertTrue(t.startswith("DONE"))
        self.assertIn("exit code 0", t)
        self.api.routes[("GET", "wait")] = {"lease": LEASE_FAIL, "done": True}
        t, _ = self.text("bouncer_wait", {"ref": "L0042"})
        self.assertIn("exit code 101", t)
        self.assertIn("bouncer_log", t)
        self.api.routes[("GET", "wait")] = {"lease": dict(LEASE_Q, state="expired", reason="gave up after 90 min"), "done": True}
        t, _ = self.text("bouncer_wait", {"ref": "L0042"})
        self.assertIn("scheduling outcome", t)
        self.api.routes[("GET", "wait")] = {"lease": dict(LEASE_Q, state="running", started_at=NOW - 5), "done": True}
        t, _ = self.text("bouncer_wait", {"ref": "L0042", "until": "granted"})
        self.assertIn("admitted", t)

    def test_wait_until_granted_reports_terminal_states_accurately(self):
        cases = [
            (LEASE_DONE, "exit code 0"),
            (LEASE_FAIL, "exit code 101"),
            (dict(LEASE_Q, state="cancelled", reason="cancelled"), "ended as 'cancelled'"),
            (dict(LEASE_Q, state="expired", reason="timed out"), "ended as 'expired'"),
            (dict(LEASE_Q, state="lost", reason="worker vanished"), "ended as 'lost'"),
        ]
        for lease, expected in cases:
            with self.subTest(state=lease["state"]):
                self.api.routes[("GET", "wait")] = {"lease": lease, "done": True}
                t, _ = self.text("bouncer_wait", {"ref": "L0042", "until": "granted"})
                self.assertIn(expected, t)
                self.assertNotIn("admitted and is running", t)

    def test_show_includes_history_and_the_log_tail(self):
        self.api.routes[("GET", "lease")] = {"lease": LEASE_FAIL, "history": [{"ts": NOW, "kind": "fail", "msg": "L0042 failed (101)"}],
                                             "log_tail": ["compiling x", "error[E0432]: unresolved import"]}
        t, r = self.text("bouncer_show", {"ref": "build-api", "log_lines": 30})
        q = self.api.requests[-1][2]
        self.assertEqual((q["ref"], q["log"]), ("build-api", "30"))
        self.assertIn("L0042 build-api [build] failed on workstation (yours) exit 101", t)
        self.assertIn("fail: L0042 failed (101)", t)
        self.assertIn("error[E0432]", t)
        self.assertIn("launch: shell cargo build", t)
        self.assertEqual(r["structuredContent"]["log_tail"][0], "compiling x")

    def test_log(self):
        self.api.routes[("GET", "lease")] = {"lease": LEASE_FAIL, "history": [], "log_tail": ["a\n", "b\n"]}
        t, _ = self.text("bouncer_log", {"ref": "L0042", "lines": 2})
        self.assertIn("Last 2 lines of L0042", t)
        self.assertTrue(t.endswith("a\nb"))
        self.assertEqual(self.api.requests[-1][2]["log"], "2")
        self.api.routes[("GET", "lease")] = {"lease": LEASE_FAIL, "history": [], "log_tail": None}
        t, _ = self.text("bouncer_log", {"ref": "L0042"})
        self.assertIn("no log", t)
        self.api.routes[("GET", "lease")] = {"lease": LEASE_FAIL, "history": [], "log_tail": []}
        t, _ = self.text("bouncer_log", {"ref": "L0042"})
        self.assertIn("empty", t)


class TestCancelPrio(McpCase):
    env = {"T3CODE_THREAD_ID": "thr-1"}

    def routes(self):
        return {("GET", "lease"): lambda q, b: {"lease": LEASE_OTHER if q["ref"] in ("L0007", "render") else LEASE_Q, "history": []},
                ("POST", "cancel"): lambda q, b: {"lease": dict(LEASE_Q, state="cancelled")},
                ("POST", "prio"): lambda q, b: {"lease": dict(LEASE_Q, prio=b["prio"])}}

    def test_your_own_job_can_be_cancelled(self):
        t, r = self.text("bouncer_cancel", {"ref": "L0042"})
        self.assertFalse(r["isError"], t)
        self.assertEqual(self.api.posts("cancel"), [{"ref": "L0042", "stop": False, "actor": "mcp"}])
        self.assertIn("cancelled", t)

    def test_someone_elses_job_is_refused_without_force(self):
        t, r = self.text("bouncer_cancel", {"ref": "render"})
        self.assertTrue(r["isError"])
        self.assertIn("other-agent@mcp", t)
        self.assertIn("force", t)
        self.assertEqual(self.api.posts("cancel"), [])
        t, r = self.text("bouncer_prio", {"ref": "L0007", "prio": 99})
        self.assertTrue(r["isError"])
        self.assertEqual(self.api.posts("prio"), [])

    def test_force_and_stop(self):
        t, r = self.text("bouncer_cancel", {"ref": "L0007", "force": True, "stop": True})
        self.assertFalse(r["isError"])
        self.assertEqual(self.api.posts("cancel"), [{"ref": "L0007", "stop": True, "actor": "mcp"}])

    def test_a_running_job_is_released_not_stopped_unless_asked(self):
        self.api.routes[("GET", "lease")] = {"lease": dict(LEASE_Q, state="running"), "history": []}
        t, _ = self.text("bouncer_cancel", {"ref": "L0042"})
        self.assertIn("stop=true", t)

    def test_own_by_thread_even_when_the_owner_string_differs(self):
        self.api.routes[("GET", "lease")] = {"lease": dict(LEASE_Q, owner="renamed@t3:thr-1"), "history": []}
        t, r = self.text("bouncer_cancel", {"ref": "L0042"})
        self.assertFalse(r["isError"], t)

    def test_strict_boolean_validation_for_stop_and_force(self):
        for args in ({"ref": "L0042", "stop": "false"}, {"ref": "L0042", "stop": "true"}, {"ref": "L0042", "stop": 1},
                     {"ref": "L0007", "force": "false"}, {"ref": "L0007", "force": 1}):
            with self.subTest(args=args):
                r = self.call("bouncer_cancel", args)
                self.assertTrue(r["isError"], args)
                self.assertIn("boolean", r["content"][0]["text"])
        self.assertEqual(self.api.posts("cancel"), [])
        for bad in ("false", 1, []):
            with self.subTest(force=bad):
                r = self.call("bouncer_prio", {"ref": "L0007", "prio": 90, "force": bad})
                self.assertTrue(r["isError"])
                self.assertIn("boolean", r["content"][0]["text"])
        self.assertEqual(self.api.posts("prio"), [])

    def test_cross_thread_with_same_owner_label_is_refused_without_force(self):
        lease_t1 = dict(LEASE_Q, id="L0050", owner="shared-team", t3_thread="thr-1")
        self.api.routes[("GET", "lease")] = {"lease": lease_t1, "history": []}
        # Another T3 thread with the exact same BOUNCER_OWNER must NOT own thr-1's lease
        with mock.patch.dict(os.environ, {"BOUNCER_OWNER": "shared-team", "T3CODE_THREAD_ID": "thr-2"}):
            t, r = self.text("bouncer_cancel", {"ref": "L0050"})
            self.assertTrue(r["isError"], t)
            self.assertIn("thr-1", t)
            t, r = self.text("bouncer_prio", {"ref": "L0050", "prio": 90})
            self.assertTrue(r["isError"], t)
            self.assertEqual(self.api.posts("cancel"), [])
            self.assertEqual(self.api.posts("prio"), [])
            # force=True still works explicitly
            t, r = self.text("bouncer_cancel", {"ref": "L0050", "force": True})
            self.assertFalse(r["isError"], t)
        # Non-T3 caller with same BOUNCER_OWNER cannot cancel a T3-thread lease without force
        with mock.patch.dict(os.environ, {"BOUNCER_OWNER": "shared-team"}):
            os.environ.pop("T3CODE_THREAD_ID", None)
            r = self.call("bouncer_cancel", {"ref": "L0050"})
            self.assertTrue(r["isError"])
        # T3 thread with same BOUNCER_OWNER cannot hijack an unthreaded lease without force
        unthreaded = dict(LEASE_Q, id="L0051", owner="shared-team", t3_thread=None)
        self.api.routes[("GET", "lease")] = {"lease": unthreaded, "history": []}
        with mock.patch.dict(os.environ, {"BOUNCER_OWNER": "shared-team", "T3CODE_THREAD_ID": "thr-2"}):
            r = self.call("bouncer_cancel", {"ref": "L0051"})
            self.assertTrue(r["isError"])
        # Non-T3 caller matching owner CAN cancel an unthreaded lease
        with mock.patch.dict(os.environ, {"BOUNCER_OWNER": "shared-team"}):
            os.environ.pop("T3CODE_THREAD_ID", None)
            r = self.call("bouncer_cancel", {"ref": "L0051"})
            self.assertFalse(r["isError"])

    def test_prio(self):
        t, r = self.text("bouncer_prio", {"ref": "L0042", "prio": 80})
        self.assertFalse(r["isError"], t)
        self.assertEqual(self.api.posts("prio")[0]["prio"], 80)
        self.assertTrue(self.call("bouncer_prio", {"ref": "L0042", "prio": 101})["isError"])
        self.assertTrue(self.call("bouncer_prio", {"ref": "L0042"})["isError"])


class TestEta(McpCase):
    def routes(self):
        return {("GET", "eta"): {"machine": "gpu-box", "eta": NOW + 1200, "fits_now": False, "reason": "gpu0 busy until L0041 ends",
                                 "candidates": {"gpu-box": {"eta": NOW + 1200}}}}

    def test_eta(self):
        t, _ = self.text("bouncer_eta", {"kind": "render-gpu", "gpu": "any", "vram_gb": 6})
        self.assertIn("gpu-box", t)
        self.assertIn("gpu0 busy", t)
        spec = json.loads(self.api.requests[-1][2]["spec"])
        self.assertEqual(spec, {"kind": "render-gpu", "res": {"gpu": "any", "vram_gb": 6}})
        self.assertTrue(self.call("bouncer_eta", {})["isError"])


class TestAuthHeader(McpCase):
    def routes(self):
        return {("GET", "status"): STATUS}

    def test_the_token_is_sent_when_the_endpoint_has_one(self):
        with open(os.path.join(self.tmp, "token"), "w") as f:
            f.write("sekret")
        self.text("bouncer_status")
        self.assertEqual(self.api.requests[-1][4], "Bearer sekret")


class TestProcess(unittest.TestCase):
    """`python -m bouncer mcp` as a client would run it: only protocol on stdout, clean exit on EOF."""

    def run_server(self, lines, extra_env=None):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        env = dict(os.environ, BOUNCER_HOME=tmp, BOUNCER_CONFIG=os.path.join(tmp, "none.toml"),
                   BOUNCER_ENDPOINT="tcp:127.0.0.1:1", PYTHONPATH=str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", ""),
                   PYTHONIOENCODING="utf-8")
        env.update(extra_env or {})
        return subprocess.run([sys.executable, "-m", "bouncer", "mcp"], input="\n".join(lines) + "\n", env=env,
                              capture_output=True, text=True, cwd=str(ROOT), timeout=60)

    def test_round_trip_over_stdio(self):
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                                              "clientInfo": {"name": "t", "version": "0"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "bouncer_status", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 4, "method": "ping"}]
        r = self.run_server([json.dumps(m) for m in msgs] + ["garbage"])
        self.assertEqual(r.returncode, 0, r.stderr)
        out = [json.loads(l) for l in r.stdout.splitlines()]          # every stdout line is a JSON-RPC message
        self.assertEqual([o.get("id") for o in out], [1, 2, 3, 4, None])
        self.assertEqual(out[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(len(out[1]["result"]["tools"]), 8)
        self.assertTrue(out[2]["result"]["isError"])
        self.assertIn("bouncer daemon", out[2]["result"]["content"][0]["text"])
        self.assertEqual(out[4]["error"]["code"], -32700)
        self.assertNotIn("\r", r.stdout)

    def test_a_print_inside_a_tool_does_not_reach_stdout(self):
        code = ("import sys, json; from bouncer import mcp; mcp.TOOLS['bouncer_status']['fn'] = lambda a: (print('LOUD'), "
                "{'text': 'ok', 'structured': None})[1]; sys.exit(mcp.main([]))")
        msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "bouncer_status"}})
        r = subprocess.run([sys.executable, "-c", code], input=msg + "\n", capture_output=True, text=True, cwd=str(ROOT),
                           env=dict(os.environ, PYTHONPATH=str(ROOT)), timeout=60)
        self.assertEqual(len(r.stdout.splitlines()), 1, r.stdout)
        self.assertNotIn("LOUD", r.stdout)
        self.assertIn("LOUD", r.stderr)

    def test_invalid_utf8_frame_returns_parse_error_and_keeps_session_alive(self):
        import io
        ping = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode("utf-8")
        raw_in = b"\xff\xfe\x80\n" + ping + b"\n"
        out_buf = io.StringIO()
        rc = mcp.serve(io.BytesIO(raw_in), out_buf)
        self.assertEqual(rc, 0)
        lines = [json.loads(ln) for ln in out_buf.getvalue().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual((lines[0]["error"]["code"], lines[0]["id"]), (-32700, None))
        self.assertEqual((lines[1]["id"], lines[1]["result"]), (7, {}))

        # End-to-end subprocess with raw invalid UTF-8 bytes on stdin
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        env = dict(os.environ, BOUNCER_HOME=tmp, BOUNCER_CONFIG=os.path.join(tmp, "none.toml"),
                   BOUNCER_ENDPOINT="tcp:127.0.0.1:1", PYTHONPATH=str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", ""))
        r = subprocess.run([sys.executable, "-m", "bouncer", "mcp"], input=raw_in, env=env,
                           capture_output=True, cwd=str(ROOT), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        sub_lines = [json.loads(ln) for ln in r.stdout.decode("utf-8").splitlines()]
        self.assertEqual(len(sub_lines), 2)
        self.assertEqual((sub_lines[0]["error"]["code"], sub_lines[0]["id"]), (-32700, None))
        self.assertEqual((sub_lines[1]["id"], sub_lines[1]["result"]), (7, {}))


if __name__ == "__main__":
    unittest.main()
