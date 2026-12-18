import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from bouncer.platform.base import SpawnSpec
from bouncer.platform.linux import LinuxBackend


def eventually(predicate, timeout=6):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = predicate()
        if result:
            return result
        time.sleep(.04)
    raise AssertionError("condition did not become true")


def exercise_backend(test, backend, adopted_backend):
    with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"BOUNCER_HOME": root,
                                                                       "BOUNCER_CONFIG": root + "/config.toml"}):
        output = Path(root) / "ticks"
        child = ("import time; buf = bytearray(8 * 1024**2)\n"
                 "while True:\n print('ready', flush=True); time.sleep(.04)")
        spec = SpawnSpec([sys.executable, "-c", child], name="bouncer-test-" + secrets.token_hex(5),
                         stdout_path=str(output), stderr_path="stdout", detached=True,
                         extra={"exit_file": str(Path(root) / "job.exit")})
        job = backend.spawn(spec)
        try:
            eventually(lambda: output.exists() and output.stat().st_size >= 12)
            test.assertTrue(job.alive())
            current, peak = job.memory_gb()
            test.assertGreater(current, 0)
            test.assertGreaterEqual(peak, current)
            other = adopted_backend.adopt(job.ref)
            test.assertIsNotNone(other)
            invalid = {**job.ref, "start": "different"}
            if job.ref["kind"] != "scope":
                test.assertIsNone(adopted_backend.adopt(invalid))
            try:
                other.suspend()
                time.sleep(.12)
                frozen = output.stat().st_size
                time.sleep(.15)
                test.assertEqual(output.stat().st_size, frozen)
                other.resume()
                eventually(lambda: output.stat().st_size > frozen)
                other.stop(grace_s=.2)
                eventually(lambda: not job.alive())
                test.assertIsNotNone(job.wait(2))
            finally:
                if close := getattr(other, "close", None):
                    close()
        finally:
            job.stop(grace_s=0)
            if close := getattr(job, "close", None):
                close()
        snapshot = backend.snapshot()
        test.assertTrue(snapshot["mem"]["known"])
        test.assertGreater(snapshot["boot_time"], 0)


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
class LinuxTests(unittest.TestCase):
    def test_process_group_lifecycle(self):
        with patch.object(LinuxBackend, "_manager", return_value=False):
            exercise_backend(self, LinuxBackend(), LinuxBackend())

    def test_systemd_lifecycle(self):
        backend = LinuxBackend()
        if not backend._manager():
            self.skipTest("user systemd manager or cgroup v2 unavailable")
        exercise_backend(self, backend, LinuxBackend())

    def test_systemd_detached_env_never_leaks_secrets_to_argv_and_honors_grace_s(self):
        from unittest.mock import MagicMock
        from bouncer.platform import linux as linux_mod

        backend = LinuxBackend()
        backend._version = 255
        with tempfile.TemporaryDirectory() as tmp:
            fake_cg = Path(tmp) / "bouncer-secret.service"
            fake_cg.mkdir()
            captured = {}

            def fake_popen(spec, argv, **kwargs):
                captured["argv"] = list(argv)
                captured["env"] = kwargs.get("env")
                proc = MagicMock()
                proc.pid = os.getpid()
                proc.poll.return_value = None
                return proc

            unit_info_calls = iter([
                {},
                {"ControlGroup": "/bouncer-secret.service", "MainPID": str(os.getpid())},
            ])

            env = {
                "API_SECRET": "super-secret-value-xyz",
                "VALID_VAR": "ok",
                "BAD=NAME": "ignored",
                "BASH_FUNC_test%%": "() { echo hi; }",
            }
            spec = SpawnSpec([sys.executable, "-c", "pass"], cwd=tmp, env=env, name="secret",
                             detached=True, extra={"grace_s": 25})
            with patch.object(backend, "_manager", return_value=True), \
                    patch.object(linux_mod, "CGROUPS", Path(tmp)), \
                    patch.object(linux_mod, "_unit_info", side_effect=lambda _u: next(unit_info_calls)), \
                    patch.object(linux_mod, "popen", side_effect=fake_popen):
                backend.spawn(spec)

            argv = captured["argv"]
            for arg in argv:
                self.assertNotIn("super-secret-value-xyz", arg)
                if arg.startswith("--setenv="):
                    self.assertNotIn("=", arg[len("--setenv="):])
            self.assertIn("--setenv=API_SECRET", argv)
            self.assertIn("--setenv=VALID_VAR", argv)
            self.assertNotIn("--setenv=BAD=NAME", argv)
            self.assertNotIn("--setenv=BASH_FUNC_test%%", argv)
            self.assertIn("--property=TimeoutStopSec=25s", argv)
            self.assertEqual(captured["env"]["API_SECRET"], "super-secret-value-xyz")
            self.assertEqual(captured["env"]["VALID_VAR"], "ok")
            self.assertNotIn("BAD=NAME", captured["env"])

    def test_systemd_detached_env_reaches_child_live(self):
        backend = LinuxBackend()
        if not backend._manager():
            self.skipTest("user systemd manager or cgroup v2 unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.txt"
            env = dict(os.environ, BOUNCER_SECRET_TEST="val=with spaces")
            spec = SpawnSpec([sys.executable, "-c", "import os; print(os.environ['BOUNCER_SECRET_TEST'])"],
                             cwd=tmp, env=env, name="bouncer-env-" + secrets.token_hex(4),
                             stdout_path=str(out), stderr_path="stdout", detached=True,
                             extra={"exit_file": str(Path(tmp) / "job.exit")})
            job = backend.spawn(spec)
            try:
                self.assertEqual(job.wait(timeout=8), 0)
                eventually(lambda: out.exists() and "val=with spaces" in out.read_text(encoding="utf-8"))
            finally:
                job.stop(grace_s=0)

    def test_posix_groups_foreground_leftovers_stopped_after_root_exits(self):
        from bouncer.platform.posix import PosixGroups

        job = PosixGroups().spawn(SpawnSpec(["sh", "-c", "sleep 25 & exit 0"], detached=False, name="fg-leftover"))
        try:
            self.assertEqual(job.wait(timeout=5), 0)
            leftovers = eventually(lambda: job.pids())
            self.assertTrue(leftovers)
            self.assertNotIn(os.getpid(), leftovers)
            self.assertTrue(job.alive())
            job.stop(grace_s=0.5)
            eventually(lambda: not job.alive())
            self.assertEqual(job.pids(), [])
            for pid in leftovers:
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
            with patch("bouncer.platform.posix.os.killpg") as killpg:
                job.stop(grace_s=0)
                killpg.assert_not_called()
        finally:
            job.stop(grace_s=0)

    def test_macos_group_job_tracks_and_stops_leftovers_after_root_exits(self):
        from unittest.mock import MagicMock
        from bouncer.platform import posix

        proc = MagicMock()
        proc.poll.return_value = 0
        proc.wait.return_value = 0
        ref = {"kind": "pgid", "pid": 5000, "pgid": 5000, "name": "mac-fg", "start": "Thu Dec 18 12:00:00 2026",
               "boot_id": None}
        job = posix.GroupJob(ref, proc=proc)
        child = posix.Process(pid=5001, name="sleep", rss=4096, pgid=5000, start="Thu Dec 18 12:00:01 2026",
                              state="S", exe="/bin/sleep", sid=0)
        unrelated = posix.Process(pid=6000, name="other", rss=4096, pgid=6000, start="Thu Dec 18 12:00:01 2026",
                                  state="S", exe="/bin/other", sid=0)
        killed = []

        def fake_killpg(pgid, sig):
            killed.append((pgid, sig))

        calls = [0]

        def fake_processes():
            calls[0] += 1
            # Still alive until SIGTERM is sent, then gone.
            if any(sig == 15 for _, sig in killed):
                return [unrelated]
            return [child, unrelated]

        with patch.object(posix.sys, "platform", "darwin"), \
                patch.object(posix, "processes", side_effect=fake_processes), \
                patch.object(posix.os, "killpg", side_effect=fake_killpg):
            self.assertEqual(job.pids(), [5001])
            self.assertTrue(job.alive())
            job.stop(grace_s=0.5)
            self.assertFalse(job.alive())
            self.assertTrue(any(pgid == 5000 and sig == 15 for pgid, sig in killed))
            killed.clear()
            # Latched _gone prevents signaling recycled pgid later.
            self.assertEqual(job.pids(), [])
            job.stop(grace_s=0)
            self.assertEqual(killed, [])
