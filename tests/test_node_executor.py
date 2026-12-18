import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from bouncer.node.executor import NodeRuntime
from bouncer.platform.generic import GenericBackend
from bouncer.platform.windows import WindowsBackend
from tests.test_platform_linux import eventually


class NodeExecutorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"BOUNCER_HOME": tmp.name, "BOUNCER_CONFIG": str(self.root / "config.toml"),
                                      "CODEX_HOME": str(self.root / "codex")})
        env.start()
        self.addCleanup(env.stop)
        self.clock = 1800000000.0
        self.backend = WindowsBackend() if os.name == "nt" else GenericBackend()
        self.runtime = NodeRuntime(self.root, self.backend, lambda: self.clock)
        self.seq = 0
        self.addCleanup(self.cleanup_runtime)

    def cleanup_runtime(self):
        for job in tuple(self.runtime.jobs.values()):
            job.stop(grace_s=0)
        self.runtime.close()

    def sync(self, commands=(), **kwargs):
        request = {"t": "sync", "v": 2, "broker_epoch": "first", "config": {"poll_s": .1},
                   "commands": list(commands), **kwargs}
        return self.runtime.exchange(request)

    def command(self, op, lid="L0042", **fields):
        self.seq += 2
        return {"op": op, "id": lid, "seq": self.seq, **fields}

    def lease(self, script="import time; print('ready', flush=True); time.sleep(80)", **launch):
        return {"name": "test task", "attempt": 1, "launch": {
            "type": "cmd", "argv": [sys.executable, "-c", script], "restartable": True, **launch}}

    def wait_job(self, predicate):
        return eventually(lambda: next((j for j in self.sync()["jobs"] if predicate(j)), None))

    def test_launch_epoch_gaps_stop_and_resume(self):
        changed = threading.Event()
        self.runtime.on_change(changed.set)
        self.runtime.start()
        command = self.command("launch", lease=self.lease())
        state = self.sync([command, command])
        self.assertEqual(state["acked_seq"], 2)
        self.assertEqual(state["jobs"][0]["state"], "running")
        self.assertTrue(changed.wait(2))
        eventually(lambda: self.runtime.log_tail("L0042", 1)["lines"] == ["ready"])
        state = self.sync(broker_epoch="second")
        self.assertEqual(state["acked_seq"], 0)
        self.assertEqual(len(state["jobs"]), 1)
        self.assertEqual((self.root / "broker_epoch").read_text(), "second")
        self.sync([self.command("suspend")], broker_epoch="second", holds={"manual": True})
        self.assertEqual(self.runtime.records["L0042"]["state"], "suspended")
        state = self.sync([self.command("stop", resumable=True)], broker_epoch="second", holds={"manual": True})
        self.assertEqual(state["jobs"][0]["state"], "stopped")
        self.assertTrue(state["jobs"][0]["held_manual"])
        state = self.sync([self.command("relaunch_resume")], broker_epoch="second", holds={"manual": False})
        self.assertEqual(state["jobs"][0]["attempt"], 2)
        self.assertEqual(state["jobs"][0]["state"], "running")
        self.assertFalse(state["jobs"][0]["held_manual"])
        self.assertTrue(Path(state["jobs"][0]["log"] + ".1").exists())

    def test_adoption_and_close_survival(self):
        self.runtime.start()
        self.sync([self.command("launch", lease=self.lease())])
        self.wait_job(lambda job: bool(job["pids"]))
        old = self.runtime
        handle = old.jobs["L0042"]
        old.close()
        self.assertTrue(handle.alive())
        self.runtime = NodeRuntime(self.root, self.backend, lambda: self.clock)
        self.runtime.start()
        result = self.sync()
        self.assertEqual(result["acked_seq"], 2)
        self.assertEqual(result["jobs"][0]["state"], "running")
        self.assertEqual(self.runtime.jobs["L0042"].ref["pid"], handle.ref["pid"])
        self.sync([self.command("stop")])
        eventually(lambda: not handle.alive())
        self.assertEqual(self.sync()["jobs"][0]["exit_code"], -1)

    def test_forget_kills_leftovers(self):
        self.runtime.start()
        script = ("import subprocess, sys\n"
                  "print('before exit', flush=True)\n"
                  "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(80)'])\n")
        self.sync([self.command("launch", lease=self.lease(script))])
        result = self.wait_job(lambda job: job["state"] == "exited" and job["leftover_pids"])
        self.assertEqual(result["exit_code"], 0)
        job = self.runtime.jobs["L0042"]
        state = self.sync([self.command("forget")])
        self.assertEqual(state["jobs"], [])
        if job.ref["kind"] != "winjob":
            eventually(lambda: not job.alive())
        self.assertFalse((self.root / "jobs" / "L0042.json").exists())
        expected_tail = {"lines": ["before exit"], "path": result["log"]}
        self.assertEqual(self.runtime.log_tail("L0042", 1), expected_tail)
        self.runtime.close()
        self.runtime = NodeRuntime(self.root, self.backend, lambda: self.clock)
        self.assertEqual(self.runtime.log_tail("L0042", 1), expected_tail)

    def test_deferral_and_missing_worktree(self):
        with self.runtime.lock:
            self.runtime.codex = {"primary_pct": 99, "primary_resets_at": self.clock + 60}
        lease = {"launch": {"type": "codex", "worktree": str(self.root / "missing"), "prompt": "hello"}}
        self.assertEqual(self.sync([self.command("launch", lease=lease)])["jobs"][0]["state"], "launch_deferred")
        self.clock += 181
        state = self.sync([self.command("launch", lease=lease)])
        self.assertEqual(state["jobs"][0]["state"], "launch_failed")
        self.assertIn("worktree not found", state["jobs"][0]["reason"])
        self.assertFalse((self.root / "missing").exists())

    def test_failed_stop_intent_is_retried_and_preserves_target_state(self):
        self.runtime.start()
        self.sync([self.command("launch", lease=self.lease())])
        self.wait_job(lambda job: bool(job["pids"]))
        job = self.runtime.jobs["L0042"]
        real_stop = job.stop
        attempts = [0]

        def flaky_stop(grace_s=10.0):
            attempts[0] += 1
            if attempts[0] == 1:
                raise RuntimeError("transient stop failure")
            real_stop(grace_s=grace_s)

        job.stop = flaky_stop
        self.sync([self.command("stop", resumable=True)], holds={"manual": True})
        # First stop failed; intent must stay pending and be retried by _work_loop -> _update.
        result = eventually(lambda: next((j for j in self.sync()["jobs"] if j["state"] == "stopped"), None))
        self.assertIsNotNone(result)
        self.assertTrue(result["held_manual"])
        self.assertEqual(result["reason"], "manual hold")
        self.assertGreaterEqual(attempts[0], 2)
        self.assertNotIn("L0042", self.runtime.jobs)
        self.assertNotIn("intent", self.runtime.records["L0042"])

    def test_stop_intent_does_not_fall_through_to_complete_when_process_exits(self):
        # Directly test _update when process is already dead while stop intent is pending.
        self.sync([self.command("launch", lease=self.lease())])
        record = self.runtime.records["L0042"]
        job = self.runtime.jobs["L0042"]
        # Kill the underlying process outside executor so poll() returns exit code while intent is pending.
        job.stop(grace_s=0)
        eventually(lambda: not job.alive())
        record["intent"] = {"op": "stop", "state": "stopped", "reason": "game", "manual": False}
        with self.runtime.lock:
            changed = self.runtime._update(record)
        self.assertTrue(changed)
        self.assertEqual(record["state"], "stopped")
        self.assertEqual(record["reason"], "game")
        self.assertNotIn("intent", record)
        self.assertNotIn("L0042", self.runtime.jobs)

    def test_shared_node_dir_lock_prevents_concurrent_runtimes(self):
        self.runtime.start()
        second = NodeRuntime(self.root, self.backend, lambda: self.clock)
        self.addCleanup(second.close)
        with self.assertRaisesRegex(RuntimeError, "already running"):
            second.start()
        self.runtime.close()
        second.start()
        second.close()

    def test_invalid_launch_env_key_is_rejected(self):
        lease = self.lease(env={"BAD=KEY": "1"})
        state = self.sync([self.command("launch", lease=lease)])
        self.assertEqual(state["jobs"][0]["state"], "launch_failed")
        self.assertIn("invalid environment variable", state["jobs"][0]["reason"])
