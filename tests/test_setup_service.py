"""bouncer service: unit / plist / task XML generation per OS, and the install/start/stop flows with the platform tools mocked."""
import contextlib
import io
import os
import plistlib
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from bouncer import paths
from bouncer.setup import service

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


class TestRender(unittest.TestCase):
    def test_systemd_unit_for_the_broker(self):
        u = service.render_systemd_unit("broker", python="/opt/venv/bin/python", env={"PATH": "/usr/bin"})
        self.assertIn("ExecStart=/opt/venv/bin/python -m bouncer daemon\n", u)
        self.assertIn("Restart=on-failure", u)
        self.assertIn("KillMode=process", u)
        self.assertIn("WantedBy=default.target", u)
        self.assertIn("Environment=PATH=/usr/bin", u)
        self.assertIn("Environment=PYTHONUNBUFFERED=1", u)

    def test_systemd_unit_for_a_node_and_quoting(self):
        u = service.render_systemd_unit("node", python="/home/a b/venv/bin/python",
                                        env={"BOUNCER_HOME": "/data/b 100%", "BOUNCER_CONFIG": "/tmp/Price$ Report"})
        self.assertTrue(service.is_managed_systemd_unit(u))
        self.assertIn('ExecStart="/home/a b/venv/bin/python" -m bouncer node serve\n', u)
        self.assertIn('Environment="BOUNCER_HOME=/data/b 100%%"', u)
        self.assertIn('Environment="BOUNCER_CONFIG=/tmp/Price$ Report"', u)
        self.assertNotIn("Price$$ Report", u)
        # ExecStart still escapes literal $ as $$
        u2 = service.render_systemd_unit("broker", python="/opt/$venv/bin/python", env={"PATH": "/opt/$bin"})
        self.assertIn("ExecStart=/opt/$$venv/bin/python -m bouncer daemon\n", u2)
        self.assertIn("Environment=PATH=/opt/$bin\n", u2)
        self.assertEqual(service._sd_quote("a$b"), "a$$b")
        self.assertEqual(service._sd_env_quote("a$b"), "a$b")
        self.assertEqual(service._sd_quote('say "hi"'), '"say \\"hi\\""')

    def test_unit_names_and_paths(self):
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/cfg"}):
            self.assertEqual(service.unit_path("broker"), os.path.join("/cfg", "systemd", "user", "bouncer.service"))
            self.assertEqual(service.unit_path("node"), os.path.join("/cfg", "systemd", "user", "bouncer-node.service"))

    def test_launchd_plist(self):
        raw = service.render_launchd_plist("node", python="/opt/py", env={"PATH": "/bin"}, log="/state/n.log")
        self.assertTrue(service.is_managed_launchd_plist(raw))
        d = plistlib.loads(raw.encode())
        self.assertEqual(d["Label"], "dev.bouncer.node")
        self.assertEqual(d["ProgramArguments"], ["/opt/py", "-m", "bouncer", "node", "serve"])
        self.assertTrue(d["KeepAlive"] and d["RunAtLoad"] and d["AbandonProcessGroup"])
        self.assertEqual((d["StandardOutPath"], d["StandardErrorPath"]), ("/state/n.log",) * 2)
        self.assertEqual(d["EnvironmentVariables"]["PATH"], "/bin")
        b = plistlib.loads(service.render_launchd_plist("broker", python="/opt/py", env={}, log="/l").encode())
        self.assertEqual(b["Label"], "dev.bouncer.broker")
        self.assertEqual(b["ProgramArguments"][-1], "daemon")

    def test_windows_task_xml(self):
        xml = service.render_task_xml("broker", python="C:\\Py & Co\\pythonw.exe", user="BOX\\alice",
                                      log="C:\\Users\\alice\\log.txt", env={})
        self.assertTrue(service.is_managed_task_xml(xml))
        root = ET.fromstring(xml.split("?>", 1)[1])
        self.assertEqual(root.find("t:Principals/t:Principal/t:LogonType", NS).text, "InteractiveToken")
        self.assertEqual(root.find("t:Principals/t:Principal/t:RunLevel", NS).text, "LeastPrivilege")
        self.assertEqual(root.find("t:Principals/t:Principal/t:UserId", NS).text, "BOX\\alice")
        self.assertIsNotNone(root.find("t:Triggers/t:LogonTrigger", NS))
        self.assertEqual(root.find("t:Triggers/t:TimeTrigger/t:Repetition/t:Interval", NS).text, "PT1M")
        self.assertEqual(root.find("t:Settings/t:MultipleInstancesPolicy", NS).text, "IgnoreNew")
        self.assertEqual(root.find("t:Settings/t:ExecutionTimeLimit", NS).text, "PT0S")
        self.assertEqual(root.find("t:Settings/t:DisallowStartIfOnBatteries", NS).text, "false")
        self.assertEqual(root.find("t:Actions/t:Exec/t:Command", NS).text, "C:\\Py & Co\\pythonw.exe")
        self.assertEqual(root.find("t:Actions/t:Exec/t:Arguments", NS).text,
                         "-m bouncer.setup.service _run broker C:\\Users\\alice\\log.txt")

    def test_windows_task_xml_carries_path_and_bouncer_env_overrides(self):
        env = {"BOUNCER_HOME": "C:\\Data\\Bouncer Home", "BOUNCER_ENDPOINT": "tcp:127.0.0.1:47810",
               "PATH": "C:\\Program Files\\Python;C:\\Users\\alice\\.cargo\\bin"}
        xml = service.render_task_xml("broker", python="C:\\Py\\pythonw.exe", user="BOX\\alice",
                                      log="C:\\Users\\alice\\bouncerd.log", env=env)
        root = ET.fromstring(xml.split("?>", 1)[1])
        args_text = root.find("t:Actions/t:Exec/t:Arguments", NS).text
        self.assertIn('--env "BOUNCER_HOME=C:\\Data\\Bouncer Home"', args_text)
        self.assertIn("--env BOUNCER_ENDPOINT=tcp:127.0.0.1:47810", args_text)
        self.assertIn('--env "PATH=C:\\Program Files\\Python;C:\\Users\\alice\\.cargo\\bin"', args_text)

    def test_stable_path_drops_missing_duplicate_and_temporary_dirs(self):
        keep = tempfile.mkdtemp(dir=os.path.expanduser("~")) if os.access(os.path.expanduser("~"), os.W_OK) else None
        if keep is None:
            self.skipTest("no writable home")
        self.addCleanup(shutil.rmtree, keep, True)
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir, True)
        p = os.pathsep.join([keep, keep, "/definitely/not/here", tmpdir, ""])
        self.assertEqual(service._stable_path(p), keep)

    def test_service_env_passes_bouncer_overrides_only(self):
        env = service.service_env({"BOUNCER_HOME": "/h", "BOUNCER_CONFIG": "/c", "SECRET_TOKEN": "x", "PATH": os.path.dirname(sys.executable)})
        self.assertEqual(env["BOUNCER_HOME"], "/h")
        self.assertEqual(env["BOUNCER_CONFIG"], "/c")
        self.assertNotIn("SECRET_TOKEN", env)

    def test_command_uses_the_absolute_interpreter(self):
        argv = service.command_argv("broker")
        self.assertTrue(os.path.isabs(argv[0]))
        self.assertEqual(argv[1:], ["-m", "bouncer", "daemon"])


class Flow(unittest.TestCase):
    """install/uninstall/start/stop with `_run` mocked; HOME and friends point at a temp dir."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = {"HOME": self.tmp, "USERPROFILE": self.tmp, "XDG_CONFIG_HOME": os.path.join(self.tmp, ".config"),
               "BOUNCER_HOME": os.path.join(self.tmp, "state"), "LOCALAPPDATA": self.tmp, "APPDATA": self.tmp}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        self.calls = []
        self.answers = {}

        def fake_run(argv, timeout=30):
            self.calls.append(list(argv))
            for prefix, ans in self.answers.items():
                if " ".join(argv).startswith(prefix):
                    return ans
            return 0, ""
        for target, val in (("_run", fake_run), ):
            q = mock.patch.object(service, target, val)
            q.start()
            self.addCleanup(q.stop)

    def os_(self, name):
        for attr, v in (("IS_WINDOWS", name == "windows"), ("IS_MACOS", name == "macos"), ("IS_LINUX", name == "linux")):
            q = mock.patch.object(paths, attr, v)
            q.start()
            self.addCleanup(q.stop)
        if name == "linux":
            q = mock.patch("shutil.which", lambda x: "/usr/bin/" + x)
            q.start()
            self.addCleanup(q.stop)

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = service.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def has(self, *prefix):
        return any(c[:len(prefix)] == list(prefix) for c in self.calls)


class TestLinuxFlow(Flow):
    def setUp(self):
        super().setUp()
        self.os_("linux")
        self.answers["loginctl"] = (0, "Linger=no")

    def test_install_writes_the_unit_enables_it_and_hints_about_linger(self):
        rc, out, _ = self.main("install")
        self.assertEqual(rc, 0)
        unit = os.path.join(self.tmp, ".config", "systemd", "user", "bouncer.service")
        with open(unit, encoding="utf-8") as f:
            self.assertIn("-m bouncer daemon", f.read())
        self.assertTrue(self.has("systemctl", "--user", "daemon-reload"))
        self.assertTrue(self.has("systemctl", "--user", "enable", "--now", "bouncer.service"))
        self.assertIn("enable-linger", out)

    def test_node_install_uses_the_node_unit(self):
        rc, _, _ = self.main("install", "--node")
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, ".config", "systemd", "user", "bouncer-node.service")))
        self.assertTrue(self.has("systemctl", "--user", "enable", "--now", "bouncer-node.service"))

    def test_dry_run_changes_nothing(self):
        rc, out, _ = self.main("install", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("[Service]", out)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, ".config", "systemd")))
        self.assertEqual(self.calls, [])

    def test_a_failing_enable_is_reported(self):
        self.answers["systemctl --user enable"] = (1, "Failed to connect to bus")
        rc, _, err = self.main("install")
        self.assertEqual(rc, 1)
        self.assertIn("Failed to connect", err)

    def test_uninstall_removes_the_unit(self):
        self.main("install")
        rc, out, _ = self.main("uninstall")
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, ".config", "systemd", "user", "bouncer.service")))
        self.assertTrue(self.has("systemctl", "--user", "disable", "--now", "bouncer.service"))
        rc, out, _ = self.main("uninstall")
        self.assertIn("nothing to remove", out)

    def test_start_stop_restart_need_an_installed_unit(self):
        rc, _, err = self.main("start")
        self.assertEqual(rc, 1)
        self.assertIn("service install", err)
        self.main("install")
        for verb in ("start", "stop", "restart"):
            self.assertEqual(self.main(verb)[0], 0)
            self.assertTrue(self.has("systemctl", "--user", verb, "bouncer.service"))

    def test_status_reports_installed_running_and_the_endpoint(self):
        self.main("install")
        self.answers["systemctl --user is-active"] = (0, "active")
        with mock.patch("bouncer.client.broker_up", return_value=True):
            rc, out, _ = self.main("status")
        self.assertEqual(rc, 0)
        self.assertIn("installed, running", out)
        self.assertIn("endpoint:", out)
        self.assertIn("broker answers: yes", out)
        self.answers["systemctl --user is-active"] = (3, "inactive")
        with mock.patch("bouncer.client.broker_up", return_value=False):
            rc, out, _ = self.main("status")
        self.assertEqual(rc, 1)
        self.assertIn("not running", out)

    def test_status_info_without_systemd(self):
        self.answers["systemctl"] = (127, "systemctl: not found")
        i = service.status_info("broker")
        self.assertFalse(i["supported"])
        self.answers["systemctl"] = (1, "Failed to connect to bus: No medium found")
        self.assertFalse(service.status_info("broker")["supported"])

    def test_logs_use_journalctl(self):
        with mock.patch("subprocess.call", return_value=0) as c:
            self.assertEqual(self.main("logs", "-n", "5", "--node")[0], 0)
        argv = c.call_args[0][0]
        self.assertEqual(argv[:4], ["journalctl", "--user", "-u", "bouncer-node.service"])
        self.assertIn("5", argv)

    def test_unmanaged_unit_is_refused_without_force_and_backed_up_with_force(self):
        unit = service.unit_path("broker")
        os.makedirs(os.path.dirname(unit), exist_ok=True)
        custom = "[Unit]\nDescription=My custom service\n[Service]\nExecStart=/opt/custom\n"
        with open(unit, "w", encoding="utf-8") as f:
            f.write(custom)
        rc, _, err = self.main("install")
        self.assertEqual(rc, 1)
        self.assertIn("--force", err)
        self.assertEqual(self.calls, [])
        with open(unit, encoding="utf-8") as f:
            self.assertEqual(f.read(), custom)
        rc, _, err = self.main("uninstall")
        self.assertEqual(rc, 1)
        self.assertIn("--force", err)
        self.assertEqual(self.calls, [])
        self.assertTrue(os.path.exists(unit))
        # --force creates a unique backup and installs
        rc, out, _ = self.main("install", "--force")
        self.assertEqual(rc, 0, out)
        baks = [n for n in os.listdir(os.path.dirname(unit)) if n.startswith("bouncer.service.bak-")]
        self.assertEqual(len(baks), 1)
        with open(os.path.join(os.path.dirname(unit), baks[0]), encoding="utf-8") as f:
            self.assertEqual(f.read(), custom)
        with open(unit, encoding="utf-8") as f:
            self.assertTrue(service.is_managed_systemd_unit(f.read()))
        # Now write unmanaged again and uninstall --force -> backs up and removes
        with open(unit, "w", encoding="utf-8") as f:
            f.write(custom + "# v2\n")
        rc, _, _ = self.main("uninstall", "--force")
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(unit))
        baks = [n for n in os.listdir(os.path.dirname(unit)) if n.startswith("bouncer.service.bak-")]
        self.assertEqual(len(baks), 2)

    def test_symlink_unit_is_refused_even_with_force(self):
        if os.name == "nt":
            self.skipTest("POSIX symlinks")
        unit = service.unit_path("broker")
        os.makedirs(os.path.dirname(unit), exist_ok=True)
        target = os.path.join(self.tmp, "real.service")
        with open(target, "w", encoding="utf-8") as f:
            f.write("# real\n")
        os.symlink(target, unit)
        self.assertEqual(self.main("install", "--force")[0], 1)
        self.assertEqual(self.main("uninstall", "--force")[0], 1)
        self.assertTrue(os.path.islink(unit))


class TestMacFlow(Flow):
    def setUp(self):
        super().setUp()
        self.os_("macos")
        q = mock.patch.object(service, "_uid", lambda: 501)
        q.start()
        self.addCleanup(q.stop)

    def test_install_writes_the_plist_and_bootstraps_it(self):
        rc, _, _ = self.main("install")
        self.assertEqual(rc, 0)
        p = os.path.join(self.tmp, "Library", "LaunchAgents", "dev.bouncer.broker.plist")
        with open(p, "rb") as f:
            self.assertEqual(plistlib.load(f)["Label"], "dev.bouncer.broker")
        self.assertTrue(self.has("launchctl", "bootstrap", "gui/501", p))
        self.assertTrue(self.has("launchctl", "kickstart", "-k", "gui/501/dev.bouncer.broker"))

    def test_stop_boots_the_agent_out_so_keepalive_does_not_restart_it(self):
        self.main("install")
        self.calls.clear()
        self.assertEqual(self.main("stop")[0], 0)
        self.assertTrue(self.has("launchctl", "bootout", "gui/501/dev.bouncer.broker"))
        self.main("start")
        self.assertTrue(self.has("launchctl", "bootstrap"))

    def test_status_parses_launchctl_print(self):
        self.main("install")
        self.answers["launchctl print"] = (0, "gui/501/dev.bouncer.broker = {\n\tstate = running\n\tpid = 4242\n}")
        i = service.status_info("broker")
        self.assertTrue(i["installed"] and i["running"])
        self.assertIn("4242", i["detail"])

    def test_uninstall(self):
        self.main("install")
        self.assertEqual(self.main("uninstall")[0], 0)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "Library", "LaunchAgents", "dev.bouncer.broker.plist")))

    def test_unmanaged_plist_is_refused_without_force_and_backed_up_with_force(self):
        p = service.plist_path("broker")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        custom = plistlib.dumps({"Label": "dev.bouncer.broker", "ProgramArguments": ["/custom/bin"]}).decode("utf-8")
        with open(p, "w", encoding="utf-8") as f:
            f.write(custom)
        rc, _, err = self.main("install")
        self.assertEqual(rc, 1)
        self.assertIn("--force", err)
        self.assertEqual(self.calls, [])
        rc, _, err = self.main("uninstall")
        self.assertEqual(rc, 1)
        self.assertEqual(self.calls, [])
        rc, _, _ = self.main("install", "--force")
        self.assertEqual(rc, 0)
        baks = [n for n in os.listdir(os.path.dirname(p)) if n.startswith("dev.bouncer.broker.plist.bak-")]
        self.assertEqual(len(baks), 1)
        with open(os.path.join(os.path.dirname(p), baks[0]), encoding="utf-8") as f:
            self.assertEqual(f.read(), custom)
        # Re-write unmanaged and uninstall --force
        with open(p, "w", encoding="utf-8") as f:
            f.write(custom)
        self.assertEqual(self.main("uninstall", "--force")[0], 0)
        self.assertFalse(os.path.exists(p))
        baks = [n for n in os.listdir(os.path.dirname(p)) if n.startswith("dev.bouncer.broker.plist.bak-")]
        self.assertEqual(len(baks), 2)


class TestWindowsFlow(Flow):
    def setUp(self):
        super().setUp()
        self.os_("windows")
        self.xml = None
        self.tasks = {}
        orig = service._run

        def capture(argv, timeout=30):
            if argv[:2] == ["schtasks", "/Create"]:
                with open(argv[argv.index("/XML") + 1], "rb") as f:
                    self.xml = f.read()
                tn = argv[argv.index("/TN") + 1]
                self.tasks[tn] = self.xml.decode("utf-16")
                return orig(argv, timeout)
            if argv[:2] == ["schtasks", "/Query"] and "/XML" in argv:
                self.calls.append(list(argv))
                tn = argv[argv.index("/TN") + 1]
                if tn in self.tasks:
                    return 0, self.tasks[tn]
                return 1, "ERROR: The system cannot find the file specified."
            if argv[:2] == ["schtasks", "/Delete"]:
                tn = argv[argv.index("/TN") + 1]
                self.tasks.pop(tn, None)
                return orig(argv, timeout)
            return orig(argv, timeout)
        q = mock.patch.object(service, "_run", capture)
        q.start()
        self.addCleanup(q.stop)

    def test_install_registers_the_xml_task_and_runs_it(self):
        rc, out, _ = self.main("install")
        self.assertEqual(rc, 0)
        self.assertTrue(self.xml.startswith(b"\xff\xfe"), "schtasks wants UTF-16 with a BOM")
        text = self.xml.decode("utf-16")
        self.assertIn("InteractiveToken", text)
        self.assertTrue(self.has("schtasks", "/Create", "/TN", "Bouncer\\Broker"))
        # Fresh install does NOT blindly pass /F
        create_call = next(c for c in self.calls if c[:2] == ["schtasks", "/Create"])
        self.assertNotIn("/F", create_call)
        self.assertTrue(self.has("schtasks", "/Run", "/TN", "Bouncer\\Broker"))
        self.assertIn("scheduled task", out)
        # Re-installing over a Bouncer-managed task succeeds with /F
        self.calls.clear()
        rc, _, _ = self.main("install")
        self.assertEqual(rc, 0)
        create_call = next(c for c in self.calls if c[:2] == ["schtasks", "/Create"])
        self.assertIn("/F", create_call)

    def test_node_task_name(self):
        self.main("install", "--node")
        self.assertTrue(self.has("schtasks", "/Create", "/TN", "Bouncer\\Node"))

    def test_stop_disables_the_task_first(self):
        self.answers["schtasks /Query"] = (0, "Status: Running")
        self.assertEqual(self.main("stop")[0], 0)
        kinds = [c[1] for c in self.calls if c[0] == "schtasks" and c[1] != "/Query"]
        self.assertEqual(kinds[:2], ["/Change", "/End"])
        self.assertIn("/DISABLE", self.calls[-2] + self.calls[-1] + self.calls[-3])
        self.calls.clear()
        self.main("start")
        self.assertTrue(self.has("schtasks", "/Change", "/TN", "Bouncer\\Broker", "/ENABLE"))
        self.assertTrue(self.has("schtasks", "/Run"))

    def test_status_parses_schtasks_output(self):
        self.answers["schtasks /Query"] = (0, "TaskName: \\Bouncer\\Broker\nStatus: Running\nScheduled Task State: Enabled")
        i = service.status_info("broker")
        self.assertTrue(i["installed"] and i["running"])
        self.answers["schtasks /Query"] = (1, "ERROR: The system cannot find the file specified.")
        i = service.status_info("broker")
        self.assertFalse(i["installed"])

    def test_uninstall(self):
        self.main("install")
        self.calls.clear()
        self.assertEqual(self.main("uninstall")[0], 0)
        self.assertTrue(self.has("schtasks", "/Delete", "/TN", "Bouncer\\Broker", "/F"))
        self.calls.clear()
        rc, out, _ = self.main("uninstall")
        self.assertEqual(rc, 0)
        self.assertIn("nothing to remove", out)
        self.assertFalse(self.has("schtasks", "/Delete"))

    def test_unmanaged_windows_task_is_refused_without_force_and_backed_up_with_force(self):
        custom_xml = "<Task version=\"1.2\"><Actions><Exec><Command>C:\\custom.exe</Command></Exec></Actions></Task>"
        self.tasks["Bouncer\\Broker"] = custom_xml
        rc, _, err = self.main("install")
        self.assertEqual(rc, 1)
        self.assertIn("--force", err)
        self.assertFalse(self.has("schtasks", "/Create"))
        rc, _, err = self.main("uninstall")
        self.assertEqual(rc, 1)
        self.assertIn("--force", err)
        self.assertFalse(self.has("schtasks", "/Delete"))
        # --force backs up existing XML to state dir and replaces
        rc, out, _ = self.main("install", "--force")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.has("schtasks", "/Create", "/TN", "Bouncer\\Broker"))
        state_dir = os.path.join(self.tmp, "state")
        baks = [n for n in os.listdir(state_dir) if n.startswith("bouncer-task.xml.bak-")]
        self.assertEqual(len(baks), 1)
        with open(os.path.join(state_dir, baks[0]), encoding="utf-8") as f:
            self.assertEqual(f.read(), custom_xml)
        # Put unmanaged back and test uninstall --force
        self.tasks["Bouncer\\Broker"] = custom_xml + "<!-- v2 -->"
        rc, _, _ = self.main("uninstall", "--force")
        self.assertEqual(rc, 0)
        self.assertTrue(self.has("schtasks", "/Delete", "/TN", "Bouncer\\Broker", "/F"))
        baks = [n for n in os.listdir(state_dir) if n.startswith("bouncer-task.xml.bak-")]
        self.assertEqual(len(baks), 2)

    def test_logs_read_the_log_file(self):
        rc, _, err = self.main("logs")
        self.assertEqual(rc, 1)
        log = service.log_path("broker")
        with open(log, "w", encoding="utf-8") as f:
            f.write("one\ntwo\nthree\n")
        rc, out, _ = self.main("logs", "-n", "2")
        self.assertEqual((rc, out.split()), (0, ["two", "three"]))


class TestRunLogged(unittest.TestCase):
    def test_redirects_output_to_the_log_and_runs_the_role(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        log = os.path.join(tmp, "d.log")
        with open(log, "w") as f:
            f.write("x" * (service.LOG_MAX + 1))
        seen = {}
        out, err = sys.stdout, sys.stderr

        def fake_main(argv):
            print("daemon says hi")
            seen["argv"] = argv
            seen["home"] = os.environ.get("BOUNCER_HOME")
            seen["path"] = os.environ.get("PATH")
            seen["unbuf"] = os.environ.get("PYTHONUNBUFFERED")
            return 7
        try:
            with mock.patch.dict(os.environ, {}, clear=False), mock.patch("bouncer.cli.main", fake_main):
                rc = service.main(["_run", "node", log, "--env", "BOUNCER_HOME=/custom/bouncer",
                                   "--env", "PATH=/custom/tools:/usr/bin"])
            sys.stdout.flush()
        finally:
            f = sys.stdout
            sys.stdout, sys.stderr = out, err
            f.close()
        self.assertEqual((rc, seen["argv"]), (7, ["node", "serve"]))
        self.assertEqual(seen["home"], "/custom/bouncer")
        self.assertEqual(seen["path"], "/custom/tools:/usr/bin")
        self.assertEqual(seen["unbuf"], "1")
        with open(log, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "daemon says hi\n")
        self.assertTrue(os.path.exists(log + ".1"))


if __name__ == "__main__":
    unittest.main()
