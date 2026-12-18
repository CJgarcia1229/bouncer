"""Learning, attribution and background completion notifications."""
import json
import os
import sys
import time
import unittest

from bouncer.sched import reserve_mem
from bouncer.util import workload_sig
from tests.test_broker import BrokerFixture, job
from tests.test_core_helpers import cfg, lease


class Learning(unittest.TestCase):
    def test_workload_signature_ignores_unique_numeric_suffix(self):
        command = {"type": "foreground", "cmd": ["python", "work.py"]}
        self.assertEqual(workload_sig("batch-100001", "script", "owner", command),
                         workload_sig("batch-100002", "script", "owner", command))
        self.assertNotEqual(workload_sig("batch-100001", "script", "owner", command),
                            workload_sig("different-100001", "script", "owner", command))

    def test_exact_memory_ignores_learned_peak_but_honors_live_measurement(self):
        row = lease(1, kind="build", mem=4)
        row["mem_exact"] = 1
        self.assertEqual(reserve_mem(row, {"build": 10}, 3, cfg_sched=cfg()["sched"]), 4)
        self.assertEqual(reserve_mem(row, {"build": 10}, 7, cfg_sched=cfg()["sched"]), 7)


class Notifications(BrokerFixture, unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "executable fixture uses POSIX shebang")
    def test_t3_default_and_background_completion_message(self):
        marker = self.root / "message.json"
        script = self.root / "t3-test"
        script.write_text(f"#!{sys.executable}\nimport json,sys,time\nfrom pathlib import Path\n"
                          f"time.sleep(.25)\nPath({str(marker)!r}).write_text(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
        script.chmod(0o700)
        self.b.cfg["integrations"]["t3"]["cli"] = str(script)
        l = self.b.submit(job("t3-example", t3_thread="test-thread", t3_cli="/nonexistent/client-supplied"))
        self.assertEqual(l["notify"], "t3")
        self.sync()
        self.now += 5
        self.nodes["localbox"].finish(l["id"])
        self.sync()
        self.assertFalse(marker.exists())
        end = time.monotonic() + 4
        while time.monotonic() < end and not self.db.events(lease=l["id"], kind="notify"):
            time.sleep(0.02)
        self.assertTrue(marker.exists())
        thread, send, sep, target, message = json.loads(marker.read_text())
        self.assertEqual([thread, send, sep, target], ["thread", "send", "--", "test-thread"])
        self.assertIn("t3-example", message)
        self.assertIn("exit 0", message)
        self.assertIn("duration 5s", message)
        self.assertIn(f"bouncer show {l['id']} --log 100", message)
        self.assertIn("sent", self.db.events(lease=l["id"], kind="notify")[0]["msg"])
