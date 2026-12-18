import time
import unittest
from unittest.mock import Mock, patch

from tests.fake_node import FakeStream
from tests.test_broker import BrokerFixture, job


class NodeProtocol(BrokerFixture, unittest.TestCase):
    def test_persistent_stream_push_and_log_tail_by_rid(self):
        link = self.b.links["remotebox"]
        node = self.nodes["remotebox"]
        stream = FakeStream(node)
        with patch.object(link, "popen", Mock(return_value=stream)) as launch:
            link.start()
            try:
                l = self.b.submit(job("remote-through-stream", "remotebox"))
                self.assertTrue(self.eventually(lambda: self.db.get(l["id"])["state"] == "running"))
                expected = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15",
                            "node.example.invalid", "bouncer", "node", "bridge"]
                self.assertEqual(launch.call_args.args[0], expected)
                node.finish(l["id"])
                self.assertTrue(self.eventually(lambda: self.db.get(l["id"])["state"] == "done"))
                tail = self.b.show(l["id"], log=1)
                self.assertEqual(tail["log_tail"], ["output"])
                self.assertEqual(len([msg for msg in stream.sent if msg["t"] == "log_tail"]), 1)
                self.assertEqual(launch.call_count, 1)
            finally:
                link.close()

    @staticmethod
    def eventually(check):
        end = time.monotonic() + 2
        while time.monotonic() < end:
            if check():
                return True
            time.sleep(0.01)
        return False

    def test_wrong_epoch_and_stale_ack_cannot_reconcile_jobs(self):
        link = self.b.links["remotebox"]
        node = self.nodes["remotebox"]
        l = self.b.submit(job("epoch-example", "remotebox"))
        self.sync("remotebox")
        state = node.state()
        state["jobs"] = []
        self.assertFalse(link.ingest_state(dict(state, broker_epoch="previous"), self.now))
        self.assertFalse(link.ingest_state(dict(state, acked_seq=0), self.now))
        self.assertEqual(self.db.get(l["id"])["state"], "running")

    def test_clock_skew_is_removed_from_job_times(self):
        link = self.b.links["remotebox"]
        node = self.nodes["remotebox"]
        node.now = lambda: self.now + 500
        l = self.b.submit(job("clock-example", "remotebox"))
        self.sync("remotebox")
        self.assertEqual(self.db.get(l["id"])["started_at"], self.now)
        self.now += 10
        node.finish(l["id"])
        self.sync("remotebox")
        self.assertEqual(self.db.get(l["id"])["ended_at"], self.now)

    def test_wiped_node_state_recovers_automatically(self):
        import shutil
        import sys
        from bouncer.node.executor import NodeRuntime
        from bouncer.platform.generic import GenericBackend

        node_root = self.root / "real-node"
        rt = NodeRuntime(node_root, backend=GenericBackend(), now_fn=lambda: self.now)
        self.addCleanup(lambda: [j.stop(grace_s=0) for j in tuple(rt.jobs.values())] and rt.close())
        self.b.links["localbox"].runtime = rt
        self.nodes["localbox"] = rt

        # First sync with fresh node runtime establishes instance_id and epoch.
        rt.snapshot = self.nodes["remotebox"].state()
        rt.snapshot = {k: rt.snapshot[k] for k in ("os", "boot_time", "mem", "cpu", "psi", "unmanaged_top")}
        rt.disk_state = {"/": 100, "/scratch": 100}
        self.sync("localbox")
        first_inst = rt.instance_id

        sleep_cmd = [sys.executable, "-c", "import time; time.sleep(60)"]
        l1 = self.b.submit({**job("before-wipe", "localbox"), "launch": {"type": "cmd", "argv": sleep_cmd}})
        self.sync("localbox")
        self.assertEqual(self.db.get(l1["id"])["state"], "running")
        self.assertEqual(self.db.acked("localbox"), 1)

        # Simulate node reinstall / wiped state dir.
        for j in tuple(rt.jobs.values()):
            j.stop(grace_s=0)
        rt.close()
        shutil.rmtree(node_root)

        rt2 = NodeRuntime(node_root, backend=GenericBackend(), now_fn=lambda: self.now)
        self.addCleanup(lambda: [j.stop(grace_s=0) for j in tuple(rt2.jobs.values())] and rt2.close())
        rt2.snapshot = rt.snapshot
        rt2.disk_state = rt.disk_state
        self.assertNotEqual(rt2.instance_id, first_inst)
        self.b.links["localbox"].runtime = rt2
        self.nodes["localbox"] = rt2

        # Next sync adopts broker_epoch with acked_seq=0 and new instance_id: must NOT lock out!
        self.sync("localbox")
        self.assertEqual(self.db.acked("localbox"), 0)
        self.assertEqual(self.db.get(l1["id"])["state"], "lost")
        self.assertTrue(any("node state reset" in e["msg"] for e in self.db.events(machine="localbox", kind="node")))

        # Late push from retired old instance must be ignored.
        old_state = rt._state()
        old_state["node_alive"] = True
        old_state["broker_epoch"] = self.b.epoch
        old_state["acked_seq"] = 0
        self.assertFalse(self.b.links["localbox"].ingest_state(old_state, self.now))

        # New jobs submitted after recovery launch and acknowledge cleanly.
        l2 = self.b.submit({**job("after-wipe", "localbox"), "launch": {"type": "cmd", "argv": sleep_cmd}})
        self.sync("localbox")
        self.assertEqual(self.db.get(l2["id"])["state"], "running")
        self.assertEqual(self.db.acked("localbox"), 2)

        # Out-of-order push from the SAME instance with lower state_seq must be rejected.
        stale = rt2._state()
        newer = rt2._state()
        self.assertTrue(self.b.links["localbox"].ingest_state(newer, self.now))
        stale["jobs"] = []
        self.assertFalse(self.b.links["localbox"].ingest_state(stale, self.now))
        self.assertEqual(self.db.get(l2["id"])["state"], "running")

    def test_corrupted_acked_seq_rotates_instance_and_recovers(self):
        import sys
        from bouncer.node.executor import NodeRuntime
        from bouncer.platform.generic import GenericBackend

        node_root = self.root / "corrupt-node"
        rt = NodeRuntime(node_root, backend=GenericBackend(), now_fn=lambda: self.now)
        self.addCleanup(lambda: [j.stop(grace_s=0) for j in tuple(rt.jobs.values())] and rt.close())
        rt.snapshot = {k: self.nodes["remotebox"].state()[k]
                       for k in ("os", "boot_time", "mem", "cpu", "psi", "unmanaged_top")}
        rt.disk_state = {"/": 100, "/scratch": 100}
        self.b.links["localbox"].runtime = rt
        self.nodes["localbox"] = rt
        self.sync("localbox")

        l1 = self.b.submit({**job("before-corrupt", "localbox"),
                            "launch": {"type": "cmd", "argv": [sys.executable, "-c", "import time; time.sleep(60)"]}})
        self.sync("localbox")
        self.assertEqual(self.db.acked("localbox"), 1)
        old_inst = rt.instance_id

        for j in tuple(rt.jobs.values()):
            j.stop(grace_s=0)
        rt.close()
        (node_root / "acked_seq").write_text("not-a-number", encoding="utf-8")

        rt2 = NodeRuntime(node_root, backend=GenericBackend(), now_fn=lambda: self.now)
        self.addCleanup(rt2.close)
        rt2.snapshot = rt.snapshot
        rt2.disk_state = rt.disk_state
        self.assertNotEqual(rt2.instance_id, old_inst)
        self.b.links["localbox"].runtime = rt2
        self.nodes["localbox"] = rt2
        self.sync("localbox")
        self.assertEqual(self.db.acked("localbox"), 0)

    def test_boot_id_preferred_over_boot_time_and_ntp_drift_tolerated(self):
        link = self.b.links["remotebox"]
        node = self.nodes["remotebox"]
        l = self.b.submit(job("boot-check", "remotebox"))
        self.sync("remotebox")

        # Without boot_id: 30s NTP step must NOT trigger a false reboot.
        node.boot += 30
        self.now += 30
        self.sync("remotebox")
        self.assertEqual(self.db.get(l["id"])["state"], "running")
        self.assertFalse(any("rebooted" in e["msg"] for e in self.db.events(machine="remotebox")))

        # With boot_id present: huge wall-clock boot_time jump with SAME boot_id must NOT trigger reboot.
        st = node.state()
        st["boot_id"] = "boot-uuid-1"
        self.assertTrue(link.ingest_state(st, self.now))
        st2 = node.state()
        st2["boot_id"] = "boot-uuid-1"
        st2["boot_time"] = st["boot_time"] + 1000
        self.assertTrue(link.ingest_state(st2, self.now))
        self.assertEqual(self.db.get(l["id"])["state"], "running")
        self.assertFalse(any("rebooted" in e["msg"] for e in self.db.events(machine="remotebox")))

        # Changing boot_id DOES trigger reboot even if boot_time did not advance.
        node.jobs.clear()
        st3 = node.state()
        st3["boot_id"] = "boot-uuid-2"
        st3["boot_time"] = st["boot_time"]
        self.assertTrue(link.ingest_state(st3, self.now))
        self.assertEqual(self.db.get(l["id"])["state"], "lost")
        self.assertIn("rebooted", self.db.get(l["id"])["reason"])
        self.assertTrue(any("boot_id changed" in e["msg"] for e in self.db.events(machine="remotebox")))
