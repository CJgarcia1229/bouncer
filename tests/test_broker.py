"""Core HTTP routes and lease lifecycle with synthetic nodes and time."""
import http.client
import json
import os
import pathlib
import tempfile
import threading
import unittest
from unittest.mock import patch

from bouncer import paths
from bouncer.api import make_server, route
from bouncer.broker import ApiError, Broker
from bouncer.db import DB
from bouncer.platform.generic import GenericBackend
from tests.fake_node import FakeNode
from tests.test_core_helpers import NOW, cfg


def job(name, machine="local", **kwargs):
    return dict(name=name, machine=machine, actor="cli", launch={"type": "cmd", "argv": ["test-job"]}, **kwargs)


class BrokerFixture:
    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"BOUNCER_HOME": str(self.root), "BOUNCER_CONFIG": str(self.root / "broker.toml")}))
        self.now = NOW
        self.db = DB(self.root / "test.db")
        self.addCleanup(self.db.close)
        self.b = Broker(cfg(), self.db, lambda: self.now, backend=GenericBackend())
        self.addCleanup(self.b.close)
        self.nodes = {name: FakeNode(now_fn=lambda: self.now, os_name="windows" if name == "remotebox" else "linux")
                      for name in self.b.links}
        self.b.links["localbox"].runtime = self.nodes["localbox"]
        self.sync()

    def sync(self, machine=None):
        for name in [machine] if machine else self.nodes:
            node, link = self.nodes[name], self.b.links[name]
            state = node.exchange(link.build_request(self.now))
            self.assertTrue(link.ingest_state(state, self.now))
        self.b.tick()
        self.assertIsNone(self.b.tick_error)

    def api(self, path, method="GET", query=None, body=None):
        return route(self.b, method, "/v1/" + path, query or {}, body or {})


class BrokerTest(BrokerFixture, unittest.TestCase):
    def test_detached_dependency_and_tail_after_forget(self):
        build, check = self.b.submit_batch([job("build"), job("check", "remotebox", after=["build"])])
        self.assertEqual((build["state"], check["state"]), ("granted", "queued"))
        self.sync()
        self.assertEqual(self.b.show(build["id"])["lease"]["state"], "running")
        self.now += 2
        self.nodes["localbox"].finish(build["id"])
        self.sync()
        self.assertEqual(self.b.show(check["id"])["lease"]["state"], "granted")
        self.sync()
        shelved = self.b.show(build["id"], log=1)
        self.assertEqual(shelved["log_tail"], ["output"])
        self.assertEqual(shelved["lease"]["exit_code"], 0)
        self.assertEqual(self.b.show(check["id"])["lease"]["state"], "running")

    def test_commands_are_independent_per_machine(self):
        a, b = self.b.submit_batch([job("alpha"), job("beta", "remotebox")])
        self.assertEqual([c["seq"] for c in self.db.cmds_after("localbox")], [1])
        self.assertEqual([c["seq"] for c in self.db.cmds_after("remotebox")], [1])
        self.sync("remotebox")
        self.assertEqual((self.db.acked("localbox"), self.db.acked("remotebox")), (0, 1))
        self.assertEqual(self.db.get(a["id"])["state"], "granted")
        self.assertEqual(self.db.get(b["id"])["state"], "running")

    def test_third_machine_and_auto_placement(self):
        self.b.cfg["machines"]["thirdbox"] = dict(self.b.cfg["machines"]["remotebox"], host="third.example.invalid", gpus="auto")
        self.b.links["thirdbox"] = self.b._make_link("thirdbox")
        self.nodes["thirdbox"] = FakeNode(now_fn=lambda: self.now, os_name="macos")
        self.nodes["thirdbox"].gpus = [{"index": 3, "name": "Test GPU", "used_mb": 0, "total_mb": 24576, "util": 0}]
        self.sync("thirdbox")
        l = self.b.submit(job("large-vram", "auto", res={"gpu": "any", "vram_gb": 20}))
        self.assertEqual((l["machine"], l["gpu_assigned"]), ("thirdbox", "gpu3"))
        self.assertEqual(self.db.cmds_after("thirdbox")[0]["lease"]["res"]["gpu_index"], 3)

    def test_batch_rolls_back_and_idempotent_submit_returns_same_lease(self):
        with self.assertRaisesRegex(ApiError, "unknown machine"):
            self.b.submit_batch([job("valid"), job("invalid", "missing")])
        self.assertFalse(self.db.events(kind="submit"))
        first = self.b.submit(job("test-job", idem="key"))
        second = self.b.submit(job("different-name", idem="key"))
        self.assertEqual(first["id"], "L0001")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(self.db.events(kind="submit")), 1)

    def test_cancel_holds_reservations_until_node_confirms_exit(self):
        l = self.b.submit(job("stubborn"))
        self.sync()
        self.nodes["localbox"].stop_fails = True
        self.assertEqual(self.b.cancel(l["id"], stop=True, actor="operator")["state"], "stopping")
        self.sync()
        self.assertEqual(self.db.get(l["id"])["stop_tries"], 1)
        self.now += 59
        self.sync()
        self.assertEqual(self.db.get(l["id"])["stop_tries"], 1)
        self.nodes["localbox"].stop_fails = False
        self.now += 1
        self.sync()
        self.sync()
        self.assertEqual(self.db.get(l["id"])["state"], "cancelled")
        self.assertEqual(self.db.events(kind="stop")[0]["actor"], "operator")

    def test_manual_hold_suspends_and_release_resumes(self):
        l = self.b.submit(job("pause-example"))
        self.sync()
        self.b.hold("local", "desktop in use", actor="operator")
        self.sync()
        self.assertEqual(self.db.get(l["id"])["state"], "paused_suspended")
        other = self.b.submit(job("queued"))
        self.assertEqual(other["state"], "queued")
        self.b.release("local", "operator")
        self.sync()
        self.sync()
        self.assertEqual(self.db.get(l["id"])["state"], "running")
        self.assertEqual(self.db.get(other["id"])["state"], "running")

    def test_event_filters_and_cursor(self):
        l = self.b.submit(job("log-target"))
        self.b.set_prio(l["id"], 20, actor="operator")
        self.b.set_prio(l["id"], 30, actor="operator")
        query = {"actor": "operator", "lease": "log-target", "machine": "localbox", "kind": "prio", "q": "PRIO", "n": "1"}
        page = self.api("events", query=query)
        self.assertEqual(len(page["events"]), 1)
        self.assertIn("30", page["events"][0]["msg"])
        page2 = self.api("events", query=dict(query, before=str(page["next_before"])))
        self.assertIn("20", page2["events"][0]["msg"])
        self.assertIsNone(page2["next_before"])
        self.assertEqual(self.api("log", query=query)["events"], page["events"])

    def test_metrics_buckets_machine_filter_and_prune(self):
        self.b.tick()
        self.now += 1
        self.b.tick()
        self.assertEqual(len(self.api("metrics")["samples"]), 2)
        self.now += 14
        self.b.tick()
        self.assertEqual(len(self.api("metrics")["samples"]), 4)
        self.assertEqual(len(self.api("metrics", query={"machine": "remotebox"})["samples"]), 2)
        self.assertEqual(self.db.prune(self.now, metrics_s=1)["samples"], 2)

    def test_denials_skip_bad_rows_and_return_recent(self):
        paths.denials_path().write_text('{"cmd":"one"}\ninvalid\n{"cmd":"two"}\n', encoding="utf-8")
        self.assertEqual(self.api("denials", query={"n": "2"}), {"denials": [{"cmd": "two"}]})

    def test_status_version_wait_wakes_when_state_changes(self):
        ver = self.b.status()["ver"]
        result = []
        worker = threading.Thread(target=lambda: result.append(self.b.wait_for(ver=ver, timeout=3)))
        worker.start()
        self.b.hold("remotebox", "maintenance")
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertGreater(result[0]["ver"], ver)

    def test_tcp_requires_bearer_token(self):
        endpoint = paths.Endpoint("tcp", host="127.0.0.1", port=0, token_path=self.root / "token")
        server = make_server(self.b, endpoint)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection(*server.server_address, timeout=2)
            try:
                conn.request("GET", "/v1/ping")
                response = conn.getresponse()
                self.assertEqual(response.status, 401)
                response.read()
                conn.request("GET", "/v1/status", headers={"Authorization": f"Bearer {endpoint.token()}"})
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(set(json.load(response)["machines"]), {"localbox", "remotebox"})
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_foreground_heartbeat_ignores_transient_ref_fields_and_rejects_identity_change(self):
        l = self.b.submit({"name": "fg-win", "launch": {"type": "foreground", "cmd": ["work"]}})
        base_ref = {"kind": "winjob", "name": "Local\\bouncer-" + l["id"], "pid": 4242, "start": 99999}
        self.b.started(l["id"], ref=base_ref)
        # Transient bookkeeping fields added to ref must not cause a 409.
        self.b.heartbeat(l["id"], ref=dict(base_ref, suspended={"4242": 99999}, extra_note="ok"))
        # Changing immutable identity fields must still be rejected with 409.
        with self.assertRaises(ApiError) as cm:
            self.b.heartbeat(l["id"], ref=dict(base_ref, pid=4243))
        self.assertEqual(cm.exception.code, 409)
        with self.assertRaises(ApiError) as cm2:
            self.b.started(l["id"], ref=dict(base_ref, name="Local\\bouncer-other"))
        self.assertEqual(cm2.exception.code, 409)

    def test_t3_validates_thread_and_ignores_client_supplied_cli(self):
        for bad in ("", "-h", "--base-dir=/tmp", "thr;rm -rf", "thr space", "a" * 257):
            with self.subTest(t3_thread=bad):
                with self.assertRaisesRegex(ApiError, "invalid t3_thread"):
                    self.b.submit(job("bad-thread", t3_thread=bad))

        calls = []

        def fake_run(argv, **_kw):
            calls.append(list(argv))

        self.b.cfg["integrations"]["t3"]["cli"] = "/opt/trusted/t3"
        l = self.b.submit(job("safe-t3", t3_thread="proj:thr_1/a-b", t3_cli="/tmp/evil-client-cli"))
        self.assertIsNone(self.db.get(l["id"])["t3_cli"])
        self.sync()
        with patch("bouncer.broker.subprocess.run", side_effect=fake_run), \
                patch("bouncer.broker.shutil.which", side_effect=lambda x: x):
            self.nodes["localbox"].finish(l["id"])
            self.sync()
            deadline = __import__("time").monotonic() + 3
            while __import__("time").monotonic() < deadline and self.db.get(l["id"])["notified"] == 0:
                __import__("time").sleep(0.01)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:4], ["/opt/trusted/t3", "thread", "send", "--"])
        self.assertEqual(calls[0][4], "proj:thr_1/a-b")
        self.assertIn("safe-t3", calls[0][5])
        self.assertEqual(self.db.get(l["id"])["notified"], 1)

    def test_t3_notifies_on_cancel_and_survives_daemon_restart_without_double_send(self):
        import time

        calls = []

        def fake_run(argv, **_kw):
            calls.append(list(argv))

        self.b.cfg["integrations"]["t3"]["cli"] = "/opt/trusted/t3"
        with patch("bouncer.broker.subprocess.run", side_effect=fake_run), \
                patch("bouncer.broker.shutil.which", side_effect=lambda x: x):
            # 1) Cancel a running detached job -> prompt notification on node_changed without manual tick.
            l1 = self.b.submit(job("cancel-running", t3_thread="thr-cancel"))
            self.sync()
            self.b.cancel(l1["id"], stop=True, actor="operator")
            node = self.nodes["localbox"]
            link = self.b.links["localbox"]
            state = node.exchange(link.build_request(self.now))
            self.assertTrue(link.ingest_state(state, self.now))
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and self.db.get(l1["id"])["notified"] == 0:
                time.sleep(0.01)
            self.assertEqual(self.db.get(l1["id"])["state"], "cancelled")
            self.assertEqual(self.db.get(l1["id"])["notified"], 1)
            self.assertEqual(len(calls), 1)
            self.assertIn("cancelled", calls[0][5])

            # 2) Simulate a terminal lease left with notified=0 across daemon restart.
            l2 = self.b.submit(job("restart-pending", t3_thread="thr-restart"))
            self.db.update(l2["id"], state="failed", ended_at=self.now, exit_code=2, notified=0)
            self.b.close()
            b2 = Broker(self.b.cfg, self.db, lambda: self.now, backend=GenericBackend())
            self.addCleanup(b2.close)
            b2.links["localbox"].runtime = self.nodes["localbox"]
            b2.tick()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and self.db.get(l2["id"])["notified"] == 0:
                time.sleep(0.01)
            self.assertEqual(self.db.get(l2["id"])["notified"], 1)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][4], "thr-restart")
            # Subsequent ticks and another restart must NOT double-send.
            b2.tick()
            b2.close()
            b3 = Broker(self.b.cfg, self.db, lambda: self.now, backend=GenericBackend())
            self.addCleanup(b3.close)
            b3.links["localbox"].runtime = self.nodes["localbox"]
            b3.tick()
            time.sleep(0.05)
            self.assertEqual(len(calls), 2)
