import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from bouncer.platform import windows
from bouncer.platform.base import SpawnSpec
from bouncer.platform.windows import WindowsBackend
from tests.test_platform_linux import eventually, exercise_backend


@unittest.skipUnless(os.name == "nt", "Windows only")
class WindowsTests(unittest.TestCase):
    def test_lifecycle(self):
        exercise_backend(self, WindowsBackend(), WindowsBackend())

    def test_retry_suspend_recovers_without_stacking_and_resume_drains_counts(self):
        backend = WindowsBackend()
        with tempfile.TemporaryDirectory() as tmp:
            script = "from pathlib import Path; import time; Path('ready').touch(); time.sleep(30)"
            receipt = Path(tmp, "receipt.exit")
            spec = SpawnSpec([sys.executable, "-c", script], cwd=tmp, name=uuid.uuid4().hex, detached=True,
                             extra={"exit_file": str(receipt)})
            job = backend.spawn(spec)
            saved = dict(job.ref)
            pids = {job.pid}
            try:
                eventually(lambda: Path(tmp, "ready").exists())
                job.suspend()
                self.assertEqual(windows._suspend_counts(pids), {job.pid: 1})
                self.assertGreaterEqual(windows.nt_suspend(job.process), 0)
                job.close()
                job = backend.adopt(saved)
                self.assertIsNotNone(job)
                job.suspend()
                self.assertEqual(windows._suspend_counts(pids), {job.pid: 2})
                job.resume()
                self.assertEqual(windows._suspend_counts(pids), {job.pid: 0})
                job.stop(grace_s=0)
                self.assertEqual(receipt.read_text(encoding="ascii"), "1")
            finally:
                backend.stop_ref(saved, grace_s=0)
                if job:
                    job.close()

    def test_adopt_recovers_a_recorded_launch_before_its_initial_resume(self):
        backend = WindowsBackend()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seen = root / "ran"
            saved = {}
            spec = SpawnSpec([sys.executable, "-c", "from pathlib import Path; Path('ran').touch()"],
                             cwd=tmp, name=uuid.uuid4().hex, detached=True,
                             extra={"persist_ref": saved.update})
            with patch("bouncer.platform.windows.resume_thread", return_value=1):
                launched = backend.spawn(spec)
            try:
                self.assertFalse(seen.exists())
                launched.close()
                recovered = backend.adopt(saved)
                self.assertIsNotNone(recovered)
                try:
                    self.assertEqual(recovered.wait(timeout=8), 0)
                    self.assertTrue(seen.exists())
                finally:
                    recovered.stop(grace_s=0)
                    recovered.close()
            finally:
                backend.stop_ref(saved, grace_s=0)


class WindowsUnitTests(unittest.TestCase):
    def test_suspend_and_resume_do_not_mutate_ref(self):
        import ctypes as C

        ref = {"kind": "winjob", "name": "Local\\bouncer-L0001", "pid": 4242, "start": 123456789, "detached": False}
        original = dict(ref)
        job = windows.WindowsJob(handle=100, process=200, ref=ref)
        suspended = {4242: 0}

        def fake_is_in_job(_proc, _job, out_ptr):
            C.cast(out_ptr, C.POINTER(windows.BOOL))[0] = 1
            return 1

        def fake_suspend(_h):
            suspended[4242] += 1
            return 0

        def fake_resume(_h):
            suspended[4242] = max(0, suspended[4242] - 1)
            return 0

        with patch.object(windows, "_job_pids", return_value=[4242]), \
                patch.object(windows, "_suspend_counts", side_effect=lambda _pids: dict(suspended)), \
                patch.object(windows, "open_process", return_value=300, create=True), \
                patch.object(windows, "close_handle", return_value=1, create=True), \
                patch.object(windows, "wait_handle", return_value=windows.WAIT_TIMEOUT, create=True), \
                patch.object(windows, "is_in_job", side_effect=fake_is_in_job, create=True), \
                patch.object(windows, "_start", return_value=123456789), \
                patch.object(windows, "nt_suspend", side_effect=fake_suspend, create=True), \
                patch.object(windows, "nt_resume", side_effect=fake_resume, create=True):
            job.suspend()
            self.assertEqual(suspended[4242], 1)
            self.assertEqual(job.ref, original)
            self.assertNotIn("suspended", job.ref)
            job.resume()
            self.assertEqual(suspended[4242], 0)
            self.assertEqual(job.ref, original)
            self.assertNotIn("suspended", job.ref)
            # Clear handles before __del__ runs on non-Windows hosts.
            job.handle = job.process = job.holder = None

    def test_parent_job_risk_detects_kill_on_close_without_breakaway(self):
        import ctypes as C

        def make_in_job(value):
            def fn(_proc, _job, out_ptr):
                C.cast(out_ptr, C.POINTER(windows.BOOL))[0] = value
                return 1
            return fn

        def make_query(flags, ok=1):
            def fn(_job, _cls, buf, _size, _ret):
                if not ok:
                    return 0
                limits = C.cast(buf, C.POINTER(windows.ExtendedLimits)).contents
                limits.basic.flags = flags
                return 1
            return fn

        with patch.object(windows, "current_process", return_value=1, create=True):
            with patch.object(windows, "is_in_job", side_effect=make_in_job(0), create=True):
                self.assertIsNone(windows.parent_job_risk())
            with patch.object(windows, "is_in_job", side_effect=make_in_job(1), create=True), \
                    patch.object(windows, "query_job", side_effect=make_query(windows.JOB_LIMIT_KILL_ON_JOB_CLOSE), create=True):
                risk = windows.parent_job_risk()
                self.assertIsNotNone(risk)
                self.assertIn("KILL_ON_JOB_CLOSE", risk)
            with patch.object(windows, "is_in_job", side_effect=make_in_job(1), create=True), \
                    patch.object(windows, "query_job", side_effect=make_query(
                        windows.JOB_LIMIT_KILL_ON_JOB_CLOSE | windows.JOB_LIMIT_BREAKAWAY_OK), create=True):
                self.assertIsNone(windows.parent_job_risk())
            with patch.object(windows, "is_in_job", side_effect=make_in_job(1), create=True), \
                    patch.object(windows, "query_job", side_effect=make_query(
                        windows.JOB_LIMIT_KILL_ON_JOB_CLOSE | windows.JOB_LIMIT_SILENT_BREAKAWAY_OK), create=True):
                self.assertIsNone(windows.parent_job_risk())
            with patch.object(windows, "is_in_job", side_effect=make_in_job(1), create=True), \
                    patch.object(windows, "query_job", side_effect=make_query(0, ok=0), create=True):
                self.assertIsNotNone(windows.parent_job_risk())

    def test_create_detached_refuses_fallback_when_trapped_in_kill_on_close_job(self):
        seen_flags = []

        def fake_create_process(_app, _cmd, _pa, _ta, _inh, flags, _env, _cwd, _si, _pi):
            seen_flags.append(flags)
            if flags & windows.BREAKAWAY:
                return 0
            return 1

        with patch.object(windows, "create_process", side_effect=fake_create_process, create=True), \
                patch.object(windows, "_last_error", return_value=windows.ERROR_ACCESS_DENIED), \
                patch.object(windows, "parent_job_risk", return_value="trapped in KILL_ON_JOB_CLOSE"):
            with self.assertRaisesRegex(PermissionError, "KILL_ON_JOB_CLOSE"):
                windows._create(["cmd.exe"], None, None, 0, require_breakaway=True)
            # Must not fall back to non-breakaway spawn for detached jobs.
            self.assertEqual(seen_flags, [windows.BREAKAWAY])

            seen_flags.clear()
            windows._create(["cmd.exe"], None, None, 0, require_breakaway=False)
            self.assertEqual(seen_flags, [windows.BREAKAWAY, 0])
