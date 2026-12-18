import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from bouncer.node.triggers import PauseTrigger, game, occupancy
from bouncer.platform.posix import Process


class TriggerTests(unittest.TestCase):
    def test_globs_and_steam_paths(self):
        rows = [Process(41, "Editor.exe"), Process(42, "runner", exe="/library/steamapps/common/Wallpaper/runner"),
                Process(43, "runner", cwd="/library/steamapps/common/Adventure")]
        self.assertEqual(game({"processes": ["edit*"]}, rows), "Editor.exe")
        self.assertIsNone(game({"processes": ["Editor"]}, rows, {41}))
        if os.name != "nt":
            self.assertEqual(game({"steam": True, "steam_exclude_dirs": ["wallpaper"]}, rows), "Steam: adventure")

    def test_quiet_period_and_escalation(self):
        trigger = PauseTrigger()
        config = {"quiet_min": 2, "escalate_min": 4, "escalate_mem_free_gb": 8}
        self.assertTrue(trigger.update("game", 100, config))
        self.assertFalse(trigger.escalate(150, config, None))
        self.assertTrue(trigger.escalate(150, config, 5))
        trigger.update(None, 200, config)
        self.assertTrue(trigger.holds(319, config))
        trigger.update("game", 310, config)
        self.assertEqual(trigger.since, 100)
        self.assertTrue(trigger.escalate(340, config, None))
        trigger.update(None, 350, config)
        self.assertFalse(trigger.holds(470, config))

    def test_occupancy_filters_managed_and_does_not_use_stale_lockfile(self):
        rows = [Process(41, "Editor.exe"), Process(42, "Editor.exe")]
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "engine.lock").touch()
            value = occupancy([{"process": "editor*", "slots": ["heavy"]}, {"lockfile": "engine.lock"}],
                              [tmp], rows, {41})
        self.assertEqual(value, {"slots": {"heavy": 1}, "worktrees_locked": [],
                                 "matched": [{"rule": 0, "pid": 42, "name": "Editor.exe"}]})

    def test_lockfile_owned_by_a_managed_process_does_not_occupy_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp, "engine.lock")
            ready = Path(tmp, "ready")
            lock.touch()
            script = (
                "import os, sys, time\n"
                "from pathlib import Path\n"
                "with open(sys.argv[1], 'r+b') as lock:\n"
                " if os.name != 'nt':\n"
                "  import fcntl\n"
                "  fcntl.flock(lock, fcntl.LOCK_EX)\n"
                " Path(sys.argv[2]).touch()\n"
                " time.sleep(30)\n"
            )
            proc = subprocess.Popen([sys.executable, "-c", script, str(lock), str(ready)])
            try:
                until = time.monotonic() + 8
                while not ready.exists() and proc.poll() is None and time.monotonic() < until:
                    time.sleep(.025)
                self.assertTrue(ready.exists())
                rows = [Process(proc.pid, "python")]
                rules = [{"lockfile": "engine.lock"}]
                self.assertEqual(occupancy(rules, [tmp], rows)["worktrees_locked"], [tmp])
                self.assertEqual(occupancy(rules, [tmp], rows, {proc.pid})["worktrees_locked"], [])
            finally:
                proc.terminate()
                proc.wait(timeout=8)
