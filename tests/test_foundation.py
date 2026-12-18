import os
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

from bouncer import client, cli, paths
from bouncer.db import DB
from bouncer.platform import SpawnSpec
from bouncer.platform.generic import GenericBackend, GenericJob


class PathsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = dict(os.environ)
        os.environ["BOUNCER_HOME"] = self.tmp.name
        os.environ.pop("BOUNCER_ENDPOINT", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)
        self.tmp.cleanup()

    def test_state_under_home(self):
        self.assertEqual(str(paths.state_dir()), self.tmp.name)
        ep = paths.broker_endpoint()
        if os.name == "nt":
            self.assertEqual(ep.kind, "tcp")
        else:
            self.assertEqual(ep.kind, "unix")
            self.assertTrue(ep.path.startswith(self.tmp.name))

    @unittest.skipIf(os.name == "nt", "unix sockets")
    def test_long_home_gets_short_socket(self):
        deep = os.path.join(self.tmp.name, "x" * 120)
        os.environ["BOUNCER_HOME"] = deep
        ep = paths.broker_endpoint()
        self.assertLessEqual(len(ep.path.encode()), paths.SUN_PATH_MAX)
        self.assertEqual(ep.path, paths.broker_endpoint().path)
        self.assertLessEqual(len(paths.node_endpoint().path.encode()), paths.SUN_PATH_MAX)

    @unittest.skipIf(os.name == "nt", "POSIX permissions and unix sockets")
    def test_tmp_socket_fallback_uses_private_per_uid_dir_and_verifies_owner(self):
        deep = os.path.join(self.tmp.name, "x" * 120)
        os.environ["BOUNCER_HOME"] = deep
        os.environ.pop("XDG_RUNTIME_DIR", None)
        ep = paths.broker_endpoint()
        sock_dir = os.path.dirname(ep.path)
        self.assertEqual(os.path.basename(sock_dir), f"bouncer-uid-{os.getuid()}")
        st = os.lstat(sock_dir)
        self.assertEqual(st.st_uid, os.getuid())
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o700)
        self.assertLessEqual(len(ep.path.encode()), paths.SUN_PATH_MAX)

        fake_st = os.stat_result((stat.S_IFDIR | 0o700, 1, 1, 1, os.getuid() + 1, 0, 0, 0, 0, 0))
        with patch("bouncer.paths.os.lstat", return_value=fake_st), \
                patch("bouncer.paths.os.mkdir", side_effect=FileExistsError):
            with self.assertRaises(PermissionError):
                paths._verified_uid_dir(self.tmp.name)

    @unittest.skipIf(os.name == "nt", "POSIX unix sockets")
    def test_client_verifies_unix_socket_ownership_before_connect(self):
        sock_path = os.path.join(self.tmp.name, "foreign.sock")
        foreign_sock = os.stat_result((stat.S_IFSOCK | 0o600, 1, 1, 1, os.getuid() + 1, 0, 0, 0, 0, 0))
        with patch("bouncer.paths.os.lstat", return_value=foreign_sock):
            with self.assertRaises(PermissionError):
                paths.verify_unix_socket(sock_path)
            with patch("socket.socket") as sock_cls:
                with self.assertRaises(client.BrokerDown) as cm:
                    client.get("ping", endpoint=paths.Endpoint("unix", path=sock_path))
                self.assertFalse(cm.exception.refused)
                sock_cls.assert_not_called()

        # Non-socket (e.g. symlink or regular file) is rejected.
        reg = os.path.join(self.tmp.name, "not-a-sock")
        with open(reg, "w", encoding="utf-8") as f:
            f.write("x")
        with self.assertRaises(OSError):
            paths.verify_unix_socket(reg)

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_private_state_db_and_log_permissions(self):
        old_umask = os.umask(0o022)
        try:
            home = os.path.join(self.tmp.name, "fresh-state")
            os.environ["BOUNCER_HOME"] = home
            sd = paths.state_dir()
            nd = paths.node_dir()
            self.assertEqual(stat.S_IMODE(os.stat(sd).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(nd).st_mode), 0o700)

            dbp = paths.db_path()
            db = DB(dbp)
            try:
                db.kv_set("k", "v")
                self.assertEqual(stat.S_IMODE(os.stat(dbp).st_mode), 0o600)
                for suffix in ("-wal", "-shm"):
                    side = str(dbp) + suffix
                    if os.path.exists(side):
                        self.assertEqual(stat.S_IMODE(os.stat(side).st_mode), 0o600)
            finally:
                db.close()

            log_path = os.path.join(home, "logs", "job.log")
            j = GenericBackend().spawn(SpawnSpec(
                argv=[sys.executable, "-c", "print('hello')"], nice=0, stdout_path=log_path, stderr_path="stdout"))
            self.assertEqual(j.wait(10), 0)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(log_path)).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(log_path).st_mode), 0o600)
        finally:
            os.umask(old_umask)

    def test_refuses_network_endpoint(self):
        with self.assertRaises(ValueError):
            paths.parse_endpoint("tcp:0.0.0.0:1234", "t")

    def test_token(self):
        t = paths.ensure_token(os.path.join(self.tmp.name, "token"))
        self.assertEqual(t, paths.ensure_token(os.path.join(self.tmp.name, "token")))


class CliTest(unittest.TestCase):
    def test_version(self):
        self.assertEqual(cli.main(["--version"]), 0)


class GenericBackendTest(unittest.TestCase):
    def test_spawn_and_exit(self):
        b = GenericBackend()
        j = b.spawn(SpawnSpec(argv=[sys.executable, "-c", "import sys; sys.exit(3)"], nice=0, detached=True))
        self.assertEqual(j.wait(30), 3)

    @unittest.skipIf(os.name == "nt", "POSIX pgid safety")
    def test_foreground_generic_job_never_signals_reused_or_unverified_pgid(self):
        from unittest.mock import MagicMock
        from bouncer.platform import posix

        b = GenericBackend()
        j = b.spawn(SpawnSpec(argv=[sys.executable, "-c", "pass"], nice=0, detached=False))
        self.assertEqual(j.wait(10), 0)
        # Once empty after root exited, _gone latches and reused pgid is never touched.
        self.assertEqual(j.pids(), [])
        recycled = posix.Process(pid=j.pid, name="unrelated", rss=1024, pgid=j.pid, start=999999999, state="S", sid=j.pid)
        with patch.object(posix, "processes", return_value=[recycled]), \
                patch("bouncer.platform.generic.os.killpg") as killpg:
            self.assertEqual(j.pids(), [])
            j.stop(grace_s=0)
            killpg.assert_not_called()

        # Root PID reused with a different start time before _gone latched.
        proc = MagicMock()
        proc.poll.return_value = 0
        proc.wait.return_value = 0
        j2 = GenericJob(proc, pid=7777, pgid=7777, name="reused", start=100, boot_id=posix.identity_epoch())
        unrelated_root = posix.Process(pid=7777, name="other", rss=1024, pgid=7777, start=200, state="S", sid=7777)
        with patch.object(posix, "processes", return_value=[unrelated_root]), \
                patch("bouncer.platform.generic.os.killpg") as killpg:
            self.assertEqual(j2.pids(), [])
            j2.stop(grace_s=0)
            killpg.assert_not_called()

        # Unverified pgid (no recorded start time, or different sid after root reaped).
        j3 = GenericJob(proc, pid=8888, pgid=8888, name="nostart", start=None, boot_id=posix.identity_epoch())
        other_sid = posix.Process(pid=8889, name="child", rss=1024, pgid=8888, start=150, state="S", sid=9999)
        with patch.object(posix, "processes", return_value=[other_sid]), \
                patch("bouncer.platform.generic.os.killpg") as killpg:
            self.assertEqual(j3.pids(), [])
            j3.stop(grace_s=0)
            killpg.assert_not_called()

        j4 = GenericJob(proc, pid=8888, pgid=8888, name="diffsid", start=100, boot_id=posix.identity_epoch())
        with patch.object(posix, "processes", return_value=[other_sid]), \
                patch("bouncer.platform.generic.os.killpg") as killpg:
            self.assertEqual(j4.pids(), [])
            j4.stop(grace_s=0)
            killpg.assert_not_called()


if __name__ == "__main__":
    unittest.main()
