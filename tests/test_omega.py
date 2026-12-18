"""Queue placement and burst/retry behavior."""
import unittest

from bouncer.sched import schedule
from tests.test_broker import BrokerFixture, job
from tests.test_core_helpers import NOW, cfg, inp, lease


class Placement(unittest.TestCase):
    def test_load_aware_cpu_applies_to_remote_machines(self):
        settings = cfg()
        settings["machines"]["remotebox"].update(cpu="75%", cpu_burst=7, cpu_floor=4)
        remote = {"load": [1, 1, 1], "cpu_count": 8}
        out = schedule(inp([lease(1, cpu=7)], remotebox=remote, config=settings))
        self.assertEqual(out["ledger"]["remotebox"]["cpu_base"], 6)
        self.assertEqual(out["ledger"]["remotebox"]["cpu_cap"], 7)
        self.assertEqual(out["grants"], [{"id": "L0001", "op": "launch"}])
        remote["load"] = [12, 12, 12]
        out = schedule(inp([lease(1, cpu=7)], remotebox=remote, config=settings))
        self.assertEqual(out["ledger"]["remotebox"]["cpu_cap"], 4)
        self.assertFalse(out["grants"])

    def test_effective_priority_inherits_from_dag_descendants(self):
        base = lease(1, "prerequisite", prio=10, mem=30)
        other = lease(2, "standalone", prio=70, mem=30)
        leaf = lease(3, "high-priority", after=["prerequisite"], prio=90)
        out = schedule(inp([base, other, leaf]))
        self.assertEqual(out["priority"]["L0001"], 90)
        self.assertEqual(out["grants"][0]["id"], "L0001")
        self.assertGreater(out["eta"]["L0002"], NOW)

    def test_vram_sharing_prefers_packing_on_occupied_gpu(self):
        running = lease(1, state="running", gpu="gpu1", started_ago=1, mem=1)
        running["res"]["vram_share"] = 3
        queued = lease(2, gpu="any", mem=1)
        queued["res"]["vram_share"] = 3
        out = schedule(inp([running, queued]))
        self.assertEqual(out["grants"][0]["gpu"], "gpu1")

    def test_live_vram_blocks_gpu_that_has_external_use(self):
        queued = lease(1, gpu="any", mem=1)
        queued["res"]["vram_gb"] = 6
        stats = {"gpu0": dict(total_gb=8, used_gb=3.2, baseline_used_gb=3.2),
                 "gpu1": dict(total_gb=16, used_gb=0.2, baseline_used_gb=0.2)}
        out = schedule(inp([queued], remotebox={"gpu_stats": stats}))
        self.assertEqual(out["grants"][0]["gpu"], "gpu1")


class Retry(BrokerFixture, unittest.TestCase):
    def test_detached_retry_requeues_and_exhausts(self):
        l = self.b.submit(job("retry-example", retries=1))
        self.sync()
        self.nodes["localbox"].finish(l["id"], 4)
        self.sync()
        current = self.db.get(l["id"])
        self.assertEqual((current["state"], current["retries_left"]), ("queued", 0))
        self.now = current["not_before"] + 1
        self.sync()
        self.sync()
        self.assertEqual(self.db.get(l["id"])["attempt"], 2)
        self.nodes["localbox"].finish(l["id"], 4)
        self.sync()
        self.assertEqual(self.db.get(l["id"])["state"], "failed")

    def test_foreground_retry_preserves_id_and_ignores_duplicate_finish(self):
        l = self.b.submit({"name": "foreground", "retries": 1, "launch": {"type": "foreground", "cmd": ["test-job"]}})
        self.b.started(l["id"])
        queued = self.b.finish(l["id"], 7, attempt=0)
        self.assertEqual((queued["state"], queued["retry_count"]), ("queued", 1))
        self.now = queued["not_before"] + 1
        self.b.tick()
        self.assertEqual(self.db.get(l["id"])["state"], "granted")
        self.b.started(l["id"])
        self.assertEqual(self.b.finish(l["id"], 7, attempt=0)["state"], "running")
        self.assertEqual(self.b.finish(l["id"], 0, attempt=1)["state"], "done")
