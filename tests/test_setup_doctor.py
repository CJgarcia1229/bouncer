"""bouncer doctor: each check's ✓/!/✗ and fix line, with the broker, ssh, systemd and the agent configs faked."""
import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from bouncer import __version__
from bouncer.setup import doctor, init, integrate, service
from tests.test_mcp import STATUS, FakeBrokerApi

GIB = 1024 ** 3
HW = init.detect({"hostname": lambda: "box", "cpus": lambda: 8, "ram_bytes": lambda: 32 * GIB, "commit_bytes": lambda: None,
                  "gpus": lambda: [], "disks": lambda: {"/": {"total_gb": 500.0, "free_gb": 100.0}}})


class DoctorCase(unittest.TestCase):
    config = None                      # None: write the config `bouncer init` would write

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = os.path.join(self.tmp, "bouncer.toml")
        text = self.config if self.config is not None else init.render_config(HW, "box")
        if text:
            with open(self.cfg, "w", encoding="utf-8") as f:
                f.write(text)
        self.api = FakeBrokerApi({("GET", "ping"): {"ok": True, "version": __version__}, ("GET", "status"): STATUS})
        self.addCleanup(self.api.close)
        env = {"BOUNCER_HOME": self.tmp, "BOUNCER_CONFIG": self.cfg, "BOUNCER_ENDPOINT": self.api.endpoint}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        self.answers = []                                   # (substring of the command, (rc, out))
        self.ran = []

        def fake_run(argv, timeout=15):
            self.ran.append(list(argv))
            for sub, ans in self.answers:
                if sub in " ".join(argv):
                    return ans
            return 127, f"{argv[0]}: not found"
        q = mock.patch("bouncer.setup.integrate.shutil.which", lambda n: None)
        q.start()
        self.addCleanup(q.stop)
        for target, val in (("_run", fake_run), ("_which", lambda n: None)):
            q = mock.patch.object(doctor, target, val)
            q.start()
            self.addCleanup(q.stop)
        sv = {"supported": True, "installed": True, "running": True, "detail": "systemd: active", "where": "/u/bouncer.service", "endpoint": "x"}
        self.service = dict(sv)
        q = mock.patch.object(service, "status_info", lambda role="broker": self.service)
        q.start()
        self.addCleanup(q.stop)

    def by_name(self, checks):
        return {c.name: c for c in checks}


class TestChecks(DoctorCase):
    def test_python(self):
        c = doctor.check_python()
        self.assertEqual(c.status, doctor.OK)
        with mock.patch.object(doctor.sys, "version_info", (3, 9, 1, "final", 0)):
            self.assertEqual(doctor.check_python().status, doctor.FAIL)

    def test_config_found_missing_and_broken(self):
        c, cfg = doctor.check_config()
        self.assertEqual(c.status, doctor.OK)
        self.assertEqual(cfg["local_machine"], "box")
        os.unlink(self.cfg)
        c, cfg = doctor.check_config()
        self.assertEqual((c.status, c.fix, cfg), (doctor.FAIL, "bouncer init", None))
        with open(self.cfg, "w") as f:
            f.write("[machines.a]\ntype = 'ssh'\n")
        c, cfg = doctor.check_config()
        self.assertEqual(c.status, doctor.FAIL)
        self.assertIn("host", c.detail)
        self.assertIn("bouncer reload", c.fix)

    def test_broker_up_down_and_old_version(self):
        c, ping = doctor.check_broker()
        self.assertEqual(c.status, doctor.OK)
        self.assertIn(__version__, c.detail)
        self.api.routes[("GET", "ping")] = {"ok": True, "version": "0.0.1"}
        c, _ = doctor.check_broker()
        self.assertEqual(c.status, doctor.WARN)
        self.assertIn("restart", c.fix)
        self.api.routes[("GET", "ping")] = {"ok": True, "version": __version__}
        self.api.routes[("GET", "status")] = dict(STATUS, config_error="bad")
        self.assertEqual(doctor.check_broker()[0].status, doctor.WARN)
        self.api.close()
        c, ping = doctor.check_broker()
        self.assertEqual((c.status, ping), (doctor.FAIL, None))
        self.assertIn("bouncer service start", c.fix)

    def test_broker_that_cannot_reach_a_machine_is_a_warning(self):
        st = json.loads(json.dumps(STATUS))
        st["machines"]["workstation"]["reachable"] = False
        self.api.routes[("GET", "status")] = st
        c, _ = doctor.check_broker()
        self.assertEqual(c.status, doctor.WARN)
        self.assertIn("workstation", c.detail)

    def test_service_states(self):
        self.assertEqual(doctor.check_service(True).status, doctor.OK)
        self.service.update(running=False, detail="systemd: inactive")
        c = doctor.check_service(False)
        self.assertEqual(c.status, doctor.FAIL)
        self.assertIn("service start", c.fix)
        self.service.update(installed=False)
        self.assertEqual(doctor.check_service(False).status, doctor.FAIL)
        c = doctor.check_service(True)
        self.assertEqual(c.status, doctor.WARN)                    # runs by hand: works, but not after a reboot
        self.assertIn("service install", c.fix)
        self.service.update(supported=False, detail="no systemd")
        self.assertEqual(doctor.check_service(True).status, doctor.WARN)
        self.assertEqual(doctor.check_service(False).status, doctor.FAIL)


NODE_CFG = ('[machines.box]\ntype = "local"\n[machines.gpu-box]\ntype = "ssh"\nhost = "alice@gpu-box"\n'
            'bouncer_cmd = "py -m bouncer"\nssh_args = ["-p", "2222"]\n')


class TestNodes(DoctorCase):
    config = NODE_CFG

    def node(self, ans):
        self.answers.append(("ssh", ans))
        _, cfg = doctor.check_config()
        return doctor.check_node("gpu-box", cfg["machines"]["gpu-box"])

    def test_a_reachable_node(self):
        c = self.node((0, f"bouncer {__version__}"))
        self.assertEqual(c.status, doctor.OK)
        argv = self.ran[-1]
        self.assertEqual(argv[:5], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"])
        self.assertEqual(argv[5:], ["-p", "2222", "alice@gpu-box", "py", "-m", "bouncer", "--version"])

    def test_version_skew_is_a_warning(self):
        c = self.node((0, "bouncer 0.0.9"))
        self.assertEqual(c.status, doctor.WARN)
        self.assertIn("upgrade", c.fix)

    def test_failures_get_the_matching_fix(self):
        cases = [((255, "alice@gpu-box: Permission denied (publickey)."), "ssh-copy-id"),
                 ((127, "bash: bouncer: command not found"), "bouncer_cmd"),
                 ((1, "'py' is not recognized as an internal or external command"), "bouncer_cmd"),
                 ((255, "ssh: connect to host gpu-box port 22: Connection refused"), "wake_cmd"),
                 ((124, "timed out"), "wake_cmd"),
                 ((255, "Host key verification failed."), "accept the host key"),
                 ((3, "weird"), "by hand")]
        for ans, want in cases:
            with self.subTest(ans=ans):
                self.answers.clear()
                c = self.node(ans)
                self.assertEqual(c.status, doctor.FAIL)
                self.assertIn(want, c.fix)

    def test_no_ssh_client(self):
        self.answers.clear()
        _, cfg = doctor.check_config()
        c = doctor.check_node("gpu-box", cfg["machines"]["gpu-box"])        # fake_run answers 127 for everything unknown
        self.assertEqual(c.status, doctor.FAIL)
        self.assertIn("OpenSSH", c.fix)

    def test_run_checks_includes_every_ssh_node_and_no_nodes_skips_them(self):
        self.answers.append(("ssh", (0, f"bouncer {__version__}")))
        with mock.patch.object(doctor, "integration_checks", lambda ctx=None: []):
            names = [c.name for c in doctor.run_checks()]
            self.assertIn("node gpu-box", names)
            self.assertNotIn("node gpu-box", [c.name for c in doctor.run_checks(nodes=False)])


class TestPlatformChecks(DoctorCase):
    def test_nvidia(self):
        self.assertEqual(doctor.check_nvidia(None).status, doctor.NA)
        with mock.patch.object(doctor, "_which", lambda n: "/usr/bin/nvidia-smi"):
            self.answers.append(("nvidia-smi", (0, "NVIDIA RTX 4070, 12282 MiB\nNVIDIA RTX 4070, 12282 MiB")))
            c = doctor.check_nvidia(None)
            self.assertEqual(c.status, doctor.OK)
            self.assertIn("2 GPU(s)", c.detail)
            self.answers.insert(0, ("nvidia-smi", (9, "Failed to initialize NVML")))
            c = doctor.check_nvidia(None)
            self.assertEqual(c.status, doctor.FAIL)
            self.assertIn("driver", c.fix)
        cfg = {"machines": {"box": {"type": "local", "gpus": ["gpu0"]}}}
        self.assertEqual(doctor.check_nvidia(cfg).status, doctor.FAIL)          # asked for GPUs, none visible
        self.assertEqual(doctor.check_nvidia({"machines": {"box": {"type": "local", "gpus": "auto"}}}).status, doctor.NA)

    def test_systemd_user_manager(self):
        with mock.patch("bouncer.paths.IS_LINUX", True), mock.patch.object(doctor, "_which", lambda n: "/usr/bin/" + n):
            self.answers.append(("is-system-running", (0, "running")))
            self.assertEqual(doctor.check_systemd_user().status, doctor.OK)
            self.answers.insert(0, ("is-system-running", (1, "degraded")))
            self.assertEqual(doctor.check_systemd_user().status, doctor.OK)
            self.answers.insert(0, ("is-system-running", (1, "Failed to connect to bus: No medium found")))
            c = doctor.check_systemd_user()
            self.assertEqual(c.status, doctor.FAIL)
            self.assertIn("linger", c.fix)
        with mock.patch("bouncer.paths.IS_LINUX", True), mock.patch.object(doctor, "_which", lambda n: None):
            self.assertEqual(doctor.check_systemd_user().status, doctor.WARN)
        with mock.patch("bouncer.paths.IS_LINUX", False):
            self.assertEqual(doctor.check_systemd_user().status, doctor.NA)
            self.assertEqual(doctor.check_cgroup().status, doctor.NA)

    def test_cgroup(self):
        real = os.path.exists
        with mock.patch("bouncer.paths.IS_LINUX", True), mock.patch("os.path.exists", lambda p: False if p == "/sys/fs/cgroup/cgroup.controllers" else real(p)):
            c = doctor.check_cgroup()
            self.assertEqual(c.status, doctor.WARN)
            self.assertIn("unified_cgroup", c.fix)


class TestIntegrationChecks(DoctorCase):
    def ctx(self):
        return integrate.Ctx({"HOME": self.tmp, "USERPROFILE": self.tmp})

    def test_nothing_installed_anywhere_is_neutral(self):
        c = self.by_name(doctor.integration_checks(self.ctx()))
        self.assertEqual({k: v.status for k, v in c.items()}, {"Claude Code": "na", "Codex": "na", "T3 Code": "na"})

    def test_installed_missing_and_stale(self):
        for d in (".claude", ".codex", ".t3"):
            os.makedirs(os.path.join(self.tmp, d))
        st = {"claude_hook": "ok", "claude_mcp": "stale", "codex_mcp": None, "t3_mcp": "ok",
              "claude_skills": (["bouncer", "bouncer-ops", "bouncer-setup"], []), "codex_skills": ([], ["bouncer", "bouncer-setup"])}
        with mock.patch.object(integrate, "status", lambda ctx=None: st):
            c = self.by_name(doctor.integration_checks(self.ctx()))
        self.assertEqual(c["hook (Claude Code)"].status, doctor.OK)
        self.assertEqual(c["MCP server (Claude Code)"].status, doctor.FAIL)
        self.assertIn("no longer at that path", c["MCP server (Claude Code)"].detail)
        self.assertEqual(c["MCP server (Codex)"].fix, "bouncer integrate codex")
        self.assertEqual(c["MCP server (T3 Code)"].status, doctor.OK)
        self.assertEqual(c["skills (Claude Code)"].status, doctor.OK)
        self.assertEqual(c["skills (Codex)"].status, doctor.FAIL)
        st["codex_skills"] = (["bouncer"], ["bouncer-setup"])
        with mock.patch.object(integrate, "status", lambda ctx=None: st):
            self.assertEqual(self.by_name(doctor.integration_checks(self.ctx()))["skills (Codex)"].status, doctor.WARN)

    def test_invalid_json_and_toml_shapes_return_failed_checks_without_crashing(self):
        ctx = self.ctx()
        ctx.claude_settings.parent.mkdir(parents=True, exist_ok=True)
        ctx.codex_config.parent.mkdir(parents=True, exist_ok=True)
        ctx.t3_settings.parent.mkdir(parents=True, exist_ok=True)

        # Non-object root JSON and nested malformed shapes in Claude settings.json
        for bad in ("[]", '"hello"', '{"hooks": []}', '{"hooks": {"PreToolUse": "bad"}}',
                    '{"hooks": {"PreToolUse": [{"hooks": 123}]}}', "{not json"):
            with self.subTest(claude_settings=bad):
                ctx.claude_settings.write_text(bad, encoding="utf-8")
                c = self.by_name(doctor.integration_checks(ctx))
                hk = c["hook (Claude Code)"]
                self.assertEqual(hk.status, doctor.FAIL)
                self.assertIn(str(ctx.claude_settings), hk.detail)

        # Malformed .claude.json
        for bad in ("[]", '{"mcpServers": []}', '{"mcpServers": {"bouncer": {"args": 123}}}'):
            with self.subTest(claude_json=bad):
                ctx.claude_json.write_text(bad, encoding="utf-8")
                c = self.by_name(doctor.integration_checks(ctx))
                cm = c["MCP server (Claude Code)"]
                self.assertEqual(cm.status, doctor.FAIL)
                self.assertIn(str(ctx.claude_json), cm.detail)

        # Malformed codex config.toml
        for bad in ('mcp_servers = "bad"\n', "[broken toml"):
            with self.subTest(codex_config=bad):
                ctx.codex_config.write_text(bad, encoding="utf-8")
                c = self.by_name(doctor.integration_checks(ctx))
                cx = c["MCP server (Codex)"]
                self.assertEqual(cx.status, doctor.FAIL)
                self.assertIn(str(ctx.codex_config), cx.detail)

        # Malformed T3 settings.json
        for bad in ("[]", '"hello"', '{"mcpServers": []}', '{"mcpServers": {"bouncer": {"transport": []}}}',
                    '{"mcpServers": {"bouncer": {"transport": {"args": 42}}}}'):
            with self.subTest(t3_settings=bad):
                ctx.t3_settings.write_text(bad, encoding="utf-8")
                c = self.by_name(doctor.integration_checks(ctx))
                t3 = c["MCP server (T3 Code)"]
                self.assertEqual(t3.status, doctor.FAIL)
                self.assertIn(str(ctx.t3_settings), t3.detail)


class TestMain(DoctorCase):
    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(doctor, "integration_checks", lambda ctx=None: []):
            rc = doctor.main(list(argv))
        return rc, out.getvalue()

    def test_exit_code_is_1_only_with_a_fail(self):
        self.service.update(installed=False)
        rc, out = self.run_main()
        self.assertEqual(rc, 0, out)                                # a running broker without a service is only a warning
        self.assertIn("! service", out)
        self.assertIn("fix: bouncer service install", out)
        self.assertIn("warning(s)", out)
        self.api.close()
        rc, out = self.run_main()
        self.assertEqual(rc, 1)
        self.assertIn("✗ broker", out)
        self.assertIn("problem(s)", out)

    def test_all_good(self):
        rc, out = self.run_main()
        self.assertEqual(rc, 0)
        self.assertTrue(out.rstrip().endswith("all good") or "warning" in out, out)
        self.assertIn("✓ config", out)

    def test_json_output(self):
        rc, out = self.run_main("--json")
        rows = json.loads(out)
        self.assertEqual(rows[0]["name"], "python")
        self.assertTrue(all(set(r) == {"status", "name", "detail", "fix"} for r in rows))


if __name__ == "__main__":
    unittest.main()
