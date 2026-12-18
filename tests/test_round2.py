"""Regression cases for durable reconciliation and history retention."""
import unittest

from bouncer.broker import Broker
from bouncer.platform.generic import GenericBackend
from tests.test_broker import BrokerFixture, job


class Reconciliation(BrokerFixture, unittest.TestCase):
    def test_restart_reuses_epoch_and_does_not_relaunch_inflight_job(self):
        l = self.b.submit(job("long-job"))
        self.sync()
        before = self.b.epoch
        self.b.close()
        self.b = Broker(self.b.cfg, self.db, lambda: self.now, backend=GenericBackend())
        self.addCleanup(self.b.close)
        self.b.links["localbox"].runtime = self.nodes["localbox"]
        self.sync()
        self.assertEqual(self.b.epoch, before)
        self.assertEqual(self.db.get(l["id"])["state"], "running")
        self.assertEqual([c["op"] for c in self.nodes["localbox"].commands], ["launch"])

    def test_node_reboot_loses_missing_jobs_only(self):
        l = self.b.submit(job("reboot-example", "remotebox"))
        self.sync()
        node = self.nodes["remotebox"]
        node.jobs.clear()
        node.boot += 100
        self.now += 100
        self.sync()
        self.assertEqual(self.db.get(l["id"])["state"], "lost")
        self.assertIn("rebooted", self.db.get(l["id"])["reason"])

    def test_exited_with_leftovers_keeps_reservation_and_exit_code(self):
        l = self.b.submit(job("leftovers"))
        self.sync()
        self.nodes["localbox"].finish(l["id"], 0, leftovers=[102])
        self.sync()
        self.assertEqual(self.db.get(l["id"])["state"], "stopping")
        self.sync()
        self.assertEqual(self.db.get(l["id"])["state"], "done")
        self.assertEqual(self.db.get(l["id"])["exit_code"], 0)

    def test_pruned_done_target_still_satisfies_dependency(self):
        l = self.b.submit(job("old-target"))
        self.sync()
        self.nodes["localbox"].finish(l["id"])
        self.sync()
        self.sync()
        self.now += 60
        self.assertEqual(self.db.prune(self.now, keep_s=30)["leases"], 1)
        self.assertIsNone(self.db.get(l["id"]))
        self.sync()
        dependent = self.b.submit(job("dependent", after=["old-target"]))
        self.assertEqual(dependent["state"], "granted")

    def test_failed_live_target_blocks_dependents(self):
        l = self.b.submit(job("failure"))
        d = self.b.submit(job("dependent", after=["failure"]))
        self.sync()
        self.nodes["localbox"].finish(l["id"], 2)
        self.sync()
        self.assertEqual(self.db.get(d["id"])["state"], "failed")
        self.assertIn("dependency failed", self.db.get(d["id"])["reason"])

    def test_silent_foreground_container_is_stopped_and_reservation_released(self):
        from unittest.mock import Mock

        self.b.backend = Mock(spec=GenericBackend)
        self.b.backend.adopt.return_value = None
        l = self.b.submit({"name": "foreground", "launch": {"type": "foreground", "cmd": ["test-job"]}})
        ref = {"kind": "test", "name": f"bouncer-{l['id']}"}
        self.b.started(l["id"], ref)
        timeout = self.b.cfg["sched"]["heartbeat_timeout_s"]
        for _ in range(int(timeout // 5) + 1):
            self.now += 5
            self.b.tick()
        self.b.backend.stop_ref.assert_called_once_with(ref, grace_s=2.0)
        self.assertEqual(self.db.get(l["id"])["state"], "lost")

    def test_clock_step_gives_foreground_submitter_time_to_reconnect(self):
        l = self.b.submit({"name": "foreground", "launch": {"type": "foreground", "cmd": ["test-job"]}})
        self.now += 200
        self.b.tick()
        self.assertEqual(self.db.get(l["id"])["state"], "granted")
        self.assertEqual(self.db.get(l["id"])["heartbeat_at"], self.now)
