"""bouncer integrate: merges and exact uninstalls on temporary HOME copies. Never touches the real ~/.claude, ~/.codex or ~/.t3."""
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

from bouncer import paths
from bouncer.setup import integrate

OTHER_HOOK = {"matcher": "Bash", "hooks": [{"type": "command", "command": "/opt/tools/other-hook", "timeout": 5}]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = self.tmp / "state"
        self.env = {"HOME": str(self.home), "USERPROFILE": str(self.home), "BOUNCER_HOME": str(self.state)}
        for k in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "T3CODE_HOME"):
            self.env.pop(k, None)
        self.ctx = integrate.Ctx(self.env)
        # a skills source of our own, so these tests do not depend on the shipped text
        src = self.tmp / "skills-src"
        for name in ("alpha", "beta"):
            (src / name).mkdir(parents=True)
            (src / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test {name}\n---\nbody {name}\n", encoding="utf-8")
        (src / "alpha" / "extra.txt").write_text("x\n", encoding="utf-8")
        self.cli = self.tmp / "bin"
        self.cli.mkdir()
        for n in ("bouncer", "bouncer-hook"):
            (self.cli / n).write_text("#!/bin/sh\n", encoding="utf-8")
        patches = [mock.patch.dict(os.environ, {"BOUNCER_HOME": str(self.state)}),
                   mock.patch.object(paths, "skills_source_dir", lambda: src),
                   mock.patch.object(integrate, "script_dir", lambda: str(self.cli)),
                   mock.patch.object(integrate, "_script", lambda n: str(self.cli / n) if (self.cli / n).exists() else None),
                   mock.patch("bouncer.setup.integrate.shutil.which", lambda n: self.which.get(n))]
        self.which = {}
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.runs = []
        self.run_rc = 0

        def fake_run(argv, **kw):
            self.runs.append(list(argv))
            return mock.Mock(returncode=self.run_rc, stdout="", stderr="boom" if self.run_rc else "")
        q = mock.patch("bouncer.setup.integrate.subprocess.run", fake_run)
        q.start()
        self.addCleanup(q.stop)

    def go(self, *argv):
        out = io.StringIO()
        rc = integrate.main(list(argv), ctx=self.ctx, out=out)
        return rc, out.getvalue()

    def tree(self):
        return sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*") if p.is_file())

    def read(self, p):
        return pathlib.Path(p).read_text(encoding="utf-8")

    def backups(self, p):
        return [x for x in os.listdir(pathlib.Path(p).parent) if x.startswith(pathlib.Path(p).name + ".bak-")]


class TestClaude(Base):
    def test_install_on_a_clean_home(self):
        rc, out = self.go("claude")
        self.assertEqual(rc, 0, out)
        s = json.loads(self.read(self.ctx.claude_settings))
        (grp,) = s["hooks"]["PreToolUse"]
        self.assertEqual(grp["matcher"], "Bash")
        h = grp["hooks"][0]
        self.assertEqual((h["type"], h["timeout"]), ("command", 5))
        self.assertEqual(h["command"], integrate.hook_command())
        self.assertEqual(self.backups(self.ctx.claude_settings), [])           # nothing existed to back up
        for n in ("alpha", "beta"):
            self.assertTrue((self.ctx.claude_dir / "skills" / n / "SKILL.md").exists())
            self.assertTrue((self.ctx.claude_dir / "skills" / n / integrate.MARKER).exists())
        self.assertTrue((self.ctx.claude_dir / "skills" / "alpha" / "extra.txt").exists())
        self.assertIn("restart Claude Code", out)

    def test_it_is_idempotent_and_leaves_no_new_backup(self):
        self.go("claude")
        before = self.tree(), self.read(self.ctx.claude_settings)
        rc, out = self.go("claude")
        self.assertEqual(rc, 0)
        self.assertEqual((self.tree(), self.read(self.ctx.claude_settings)), before)
        self.assertIn("already", out)

    def test_other_hooks_survive_and_uninstall_restores_the_file_byte_for_byte(self):
        orig = {"model": "x", "env": {"A": "1"}, "hooks": {"PreToolUse": [OTHER_HOOK], "Stop": [{"hooks": [{"type": "command", "command": "echo"}]}]},
                "theme": "dark"}
        text = json.dumps(orig, indent=2) + "\n"
        self.ctx.claude_settings.parent.mkdir(parents=True)
        self.ctx.claude_settings.write_text(text, encoding="utf-8")
        self.go("claude")
        s = json.loads(self.read(self.ctx.claude_settings))
        self.assertEqual(s["hooks"]["PreToolUse"][0], OTHER_HOOK)
        self.assertEqual(len(s["hooks"]["PreToolUse"]), 2)
        self.assertEqual(s["hooks"]["Stop"], orig["hooks"]["Stop"])
        self.assertEqual((s["model"], s["theme"]), ("x", "dark"))
        self.assertEqual(len(self.backups(self.ctx.claude_settings)), 1)
        with open(self.ctx.claude_settings.parent / self.backups(self.ctx.claude_settings)[0], encoding="utf-8") as f:
            self.assertEqual(f.read(), text)
        self.go("claude", "--uninstall")
        self.assertEqual(self.read(self.ctx.claude_settings), text)

    def test_four_space_indent_and_a_missing_final_newline_are_kept(self):
        self.ctx.claude_settings.parent.mkdir(parents=True)
        self.ctx.claude_settings.write_text(json.dumps({"a": 1}, indent=4), encoding="utf-8")
        self.go("claude")
        t = self.read(self.ctx.claude_settings)
        self.assertIn('\n    "a": 1', t)
        self.assertFalse(t.endswith("\n"))
        self.go("claude", "--uninstall")
        self.assertEqual(self.read(self.ctx.claude_settings), json.dumps({"a": 1}, indent=4))

    def test_a_stale_hook_command_is_updated_not_duplicated(self):
        self.ctx.claude_settings.parent.mkdir(parents=True)
        old = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "/old/venv/bin/bouncer-hook", "timeout": 5}]}]}}
        self.ctx.claude_settings.write_text(json.dumps(old), encoding="utf-8")
        self.go("claude")
        s = json.loads(self.read(self.ctx.claude_settings))
        self.assertEqual(len(s["hooks"]["PreToolUse"]), 1)
        self.assertEqual(s["hooks"]["PreToolUse"][0]["hooks"][0]["command"], integrate.hook_command())

    def test_without_the_script_the_hook_runs_through_python(self):
        (self.cli / "bouncer-hook").unlink()
        self.go("claude")
        c = json.loads(self.read(self.ctx.claude_settings))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertTrue(c.endswith("-m bouncer hook"), c)
        self.assertIn("python", c.lower())

    def test_invalid_json_is_never_touched(self):
        self.ctx.claude_settings.parent.mkdir(parents=True)
        self.ctx.claude_settings.write_text("{ // comment\n}", encoding="utf-8")
        rc, out = self.go("claude")
        self.assertEqual(rc, 1)
        self.assertIn("not valid JSON", out)
        self.assertEqual(self.read(self.ctx.claude_settings), "{ // comment\n}")
        self.assertEqual(self.backups(self.ctx.claude_settings), [])

    def test_dry_run_prints_a_diff_and_writes_nothing(self):
        rc, out = self.go("claude", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertEqual(self.tree(), [])
        self.assertFalse(self.ctx.manifest_path.exists())
        self.assertIn("would create", out)
        self.assertIn('+', out)
        self.assertIn("bouncer-hook", out)
        self.assertIn("nothing was changed", out)

    def test_dry_run_diff_against_an_existing_file(self):
        self.ctx.claude_settings.parent.mkdir(parents=True)
        self.ctx.claude_settings.write_text(json.dumps({"hooks": {"PreToolUse": [OTHER_HOOK]}}, indent=2) + "\n", encoding="utf-8")
        _, out = self.go("claude", "--dry-run")
        self.assertIn("would update", out)
        self.assertEqual(self.backups(self.ctx.claude_settings), [])

    def test_mcp_is_registered_through_the_cli_when_it_exists(self):
        self.which["claude"] = "/usr/bin/claude"
        self.go("claude")
        self.assertIn(["/usr/bin/claude", "mcp", "add", "--scope", "user", "bouncer", "--", str(self.cli / "bouncer"), "mcp"], self.runs)
        self.assertFalse(self.ctx.claude_json.exists())

    def test_a_stale_registration_is_replaced_and_a_current_one_left_alone(self):
        self.which["claude"] = "/usr/bin/claude"
        self.ctx.claude_json.write_text(json.dumps({"mcpServers": {"bouncer": {"type": "stdio", "command": "/gone/bouncer", "args": ["mcp"]}}}), encoding="utf-8")
        self.go("claude")
        self.assertIn(["/usr/bin/claude", "mcp", "remove", "--scope", "user", "bouncer"], self.runs)
        self.assertTrue(any(r[:3] == ["/usr/bin/claude", "mcp", "add"] for r in self.runs))
        self.runs.clear()
        self.ctx.claude_json.write_text(json.dumps({"mcpServers": {"bouncer": integrate._claude_mcp_entry(str(self.cli / "bouncer"), ["mcp"])}}), encoding="utf-8")
        self.go("claude")
        self.assertFalse([r for r in self.runs if "mcp" in r])

    def test_a_failing_cli_leaves_the_manual_command_in_the_notes(self):
        self.which["claude"] = "/usr/bin/claude"
        self.run_rc = 1
        rc, out = self.go("claude")
        self.assertEqual(rc, 0)
        self.assertIn("claude mcp add --scope user bouncer --", out)

    def test_without_the_cli_the_user_config_is_edited_and_other_servers_survive(self):
        self.ctx.claude_json.write_text(json.dumps({"numStartups": 3, "mcpServers": {"other": {"type": "http", "url": "http://x"}}}, indent=2), encoding="utf-8")
        _, out = self.go("claude")
        d = json.loads(self.read(self.ctx.claude_json))
        self.assertEqual(d["numStartups"], 3)
        self.assertEqual(d["mcpServers"]["other"], {"type": "http", "url": "http://x"})
        self.assertEqual(d["mcpServers"]["bouncer"]["command"], str(self.cli / "bouncer"))
        self.assertEqual(d["mcpServers"]["bouncer"]["args"], ["mcp"])
        self.assertIn("claude mcp list", out)
        self.go("claude", "--uninstall")
        d = json.loads(self.read(self.ctx.claude_json))
        self.assertEqual(d, {"numStartups": 3, "mcpServers": {"other": {"type": "http", "url": "http://x"}}})

    def test_uninstall_removes_the_registration_through_the_cli(self):
        self.which["claude"] = "/usr/bin/claude"
        self.ctx.claude_json.write_text(json.dumps({"mcpServers": {"bouncer": integrate._claude_mcp_entry(str(self.cli / "bouncer"), ["mcp"])}}), encoding="utf-8")
        self.go("claude", "--uninstall")
        self.assertIn(["/usr/bin/claude", "mcp", "remove", "--scope", "user", "bouncer"], self.runs)

    def test_claude_config_dir_moves_everything(self):
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(self.tmp / "cc"))
        self.ctx = integrate.Ctx(env)
        self.go("claude")
        self.assertTrue((self.tmp / "cc" / "settings.json").exists())
        self.assertTrue((self.tmp / "cc" / ".claude.json").exists())
        self.assertEqual(self.tree(), [])

    def test_skills_are_updated_removed_and_never_steal_a_users_skill(self):
        mine = self.ctx.claude_dir / "skills" / "beta"
        mine.mkdir(parents=True)
        (mine / "SKILL.md").write_text("mine\n", encoding="utf-8")
        _, out = self.go("claude")
        self.assertEqual((mine / "SKILL.md").read_text(encoding="utf-8"), "mine\n")
        self.assertIn("not Bouncer's", out)
        self.assertTrue((self.ctx.claude_dir / "skills" / "alpha" / integrate.MARKER).exists())
        # a changed source updates the managed copy and removes files that went away
        src = paths.skills_source_dir()
        (src / "alpha" / "SKILL.md").write_text("---\nname: alpha\ndescription: v2\n---\n", encoding="utf-8")
        (src / "alpha" / "extra.txt").unlink()
        self.go("claude")
        self.assertIn("v2", (self.ctx.claude_dir / "skills" / "alpha" / "SKILL.md").read_text(encoding="utf-8"))
        self.assertFalse((self.ctx.claude_dir / "skills" / "alpha" / "extra.txt").exists())
        self.go("claude", "--uninstall")
        self.assertFalse((self.ctx.claude_dir / "skills" / "alpha").exists())
        self.assertEqual((mine / "SKILL.md").read_text(encoding="utf-8"), "mine\n")

    def test_no_skills_flag(self):
        self.go("claude", "--no-skills")
        self.assertFalse((self.ctx.claude_dir / "skills").exists())

    def test_unrelated_hook_with_bouncer_hook_substring_survives_install_and_uninstall(self):
        audit_hook = {"matcher": "Bash", "hooks": [{"type": "command", "command": "/opt/team-bouncer-hook-audit", "timeout": 5}]}
        self.ctx.claude_settings.parent.mkdir(parents=True)
        self.ctx.claude_settings.write_text(json.dumps({"hooks": {"PreToolUse": [audit_hook]}}, indent=2) + "\n", encoding="utf-8")
        rc, out = self.go("claude")
        self.assertEqual(rc, 0, out)
        s = json.loads(self.read(self.ctx.claude_settings))
        self.assertEqual(len(s["hooks"]["PreToolUse"]), 2)
        self.assertEqual(s["hooks"]["PreToolUse"][0], audit_hook)
        rc, out = self.go("claude", "--uninstall")
        self.assertEqual(rc, 0, out)
        s = json.loads(self.read(self.ctx.claude_settings))
        self.assertEqual(s["hooks"]["PreToolUse"], [audit_hook])

    def test_user_owned_claude_mcp_is_never_overwritten_or_deleted_without_force(self):
        custom = {"mcpServers": {"bouncer": {"type": "stdio", "command": "/opt/custom/my-bouncer", "args": ["--serve"], "env": {"X": "1"}}}}
        orig = json.dumps(custom, indent=2) + "\n"
        self.ctx.claude_json.write_text(orig, encoding="utf-8")
        # Install without --force: conflict, file untouched
        rc, out = self.go("claude")
        self.assertEqual(rc, 1)
        self.assertIn("--force", out)
        self.assertEqual(self.read(self.ctx.claude_json), orig)
        self.assertEqual(self.backups(self.ctx.claude_json), [])
        # Uninstall without --force: preserved!
        rc, out = self.go("claude", "--uninstall")
        self.assertEqual(rc, 1)
        self.assertIn("--force", out)
        self.assertEqual(self.read(self.ctx.claude_json), orig)
        # Same check with `claude` CLI on PATH: never calls `claude mcp remove` without --force
        self.which["claude"] = "/usr/bin/claude"
        rc, out = self.go("claude")
        self.assertEqual(rc, 1)
        self.assertEqual(self.runs, [])
        rc, out = self.go("claude", "--uninstall")
        self.assertEqual(rc, 1)
        self.assertEqual(self.runs, [])
        # With `claude` CLI + --force: creates a unique backup BEFORE running `claude mcp remove/add`
        rc, out = self.go("claude", "--force")
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.backups(self.ctx.claude_json)), 1)
        self.assertIn(["/usr/bin/claude", "mcp", "remove", "--scope", "user", "bouncer"], self.runs)
        self.assertIn(["/usr/bin/claude", "mcp", "add", "--scope", "user", "bouncer", "--", str(self.cli / "bouncer"), "mcp"], self.runs)
        # Install WITH --force without CLI: backs up uniquely and replaces
        self.which.clear()
        self.ctx.claude_json.write_text(orig, encoding="utf-8")
        rc, out = self.go("claude", "--force")
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.backups(self.ctx.claude_json)), 2)
        d = json.loads(self.read(self.ctx.claude_json))
        self.assertEqual(d["mcpServers"]["bouncer"]["command"], str(self.cli / "bouncer"))
        # User edits Bouncer's installed entry -> uninstall refuses without --force
        d["mcpServers"]["bouncer"]["env"] = {"CUSTOM": "1"}
        self.ctx.claude_json.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
        rc, out = self.go("claude", "--uninstall")
        self.assertEqual(rc, 1)
        self.assertIn("bouncer", json.loads(self.read(self.ctx.claude_json))["mcpServers"])
        # Uninstall WITH --force backs up and removes
        rc, out = self.go("claude", "--uninstall", "--force")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("bouncer", json.loads(self.read(self.ctx.claude_json))["mcpServers"])
        self.assertEqual(len(self.backups(self.ctx.claude_json)), 3)

    def test_manifest_tracks_moved_bouncer_hook_and_skill_symlink_is_refused(self):
        self.assertEqual(self.go("claude")[0], 0)
        self.assertTrue(self.ctx.manifest_path.exists())
        # Simulate Bouncer moving to a new bin directory; manifest lets update & uninstall still recognize the old hook
        new_cli = self.tmp / "bin2"
        new_cli.mkdir()
        for n in ("bouncer", "bouncer-hook"):
            (new_cli / n).write_text("#!/bin/sh\n", encoding="utf-8")
        with mock.patch.object(integrate, "_script", lambda n: str(new_cli / n) if (new_cli / n).exists() else None):
            rc, out = self.go("claude")
            self.assertEqual(rc, 0, out)
            s = json.loads(self.read(self.ctx.claude_settings))
            command = s["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
            (executable,) = integrate._parse_hook_argv(command)
            self.assertEqual(pathlib.Path(executable), new_cli / "bouncer-hook")
            rc, out = self.go("claude", "--uninstall")
            self.assertEqual(rc, 0, out)
            self.assertNotIn("hooks", json.loads(self.read(self.ctx.claude_settings)))
        if os.name != "nt":
            skills_root = self.ctx.claude_dir / "skills"
            skills_root.mkdir(parents=True, exist_ok=True)
            target_dir = self.tmp / "external-skill"
            target_dir.mkdir()
            (target_dir / "SKILL.md").write_text("ext\n", encoding="utf-8")
            os.symlink(target_dir, skills_root / "alpha")
            rc, out = self.go("claude")
            self.assertEqual(rc, 1)
            self.assertIn("symlink", out)
            self.assertTrue(os.path.islink(skills_root / "alpha"))
            self.assertEqual((target_dir / "SKILL.md").read_text(encoding="utf-8"), "ext\n")

    def test_user_files_in_skill_dir_survive_update_and_uninstall(self):
        self.assertEqual(self.go("claude")[0], 0)
        skill_dir = self.ctx.claude_dir / "skills" / "alpha"
        note = skill_dir / "my-notes.md"
        nested_note = skill_dir / "custom" / "local.txt"
        note.write_text("personal note\n", encoding="utf-8")
        nested_note.parent.mkdir(parents=True)
        nested_note.write_text("nested note\n", encoding="utf-8")
        # Update bundled skill (removing extra.txt and changing SKILL.md)
        src = paths.skills_source_dir()
        (src / "alpha" / "SKILL.md").write_text("---\nname: alpha\ndescription: v3\n---\n", encoding="utf-8")
        (src / "alpha" / "extra.txt").unlink()
        self.assertEqual(self.go("claude")[0], 0)
        self.assertIn("v3", (skill_dir / "SKILL.md").read_text(encoding="utf-8"))
        self.assertFalse((skill_dir / "extra.txt").exists())
        self.assertEqual(note.read_text(encoding="utf-8"), "personal note\n")
        self.assertEqual(nested_note.read_text(encoding="utf-8"), "nested note\n")
        # Uninstall removes Bouncer files + marker, keeps user files!
        self.assertEqual(self.go("claude", "--uninstall")[0], 0)
        self.assertFalse((skill_dir / "SKILL.md").exists())
        self.assertFalse((skill_dir / integrate.MARKER).exists())
        self.assertEqual(note.read_text(encoding="utf-8"), "personal note\n")
        self.assertEqual(nested_note.read_text(encoding="utf-8"), "nested note\n")

    def test_same_second_backups_never_overwrite_each_other(self):
        self.ctx.claude_settings.parent.mkdir(parents=True)
        self.ctx.claude_settings.write_text('{"a": 1}\n', encoding="utf-8")
        with mock.patch("bouncer.setup.integrate.datetime") as fake_dt:
            fake_dt.now.return_value.strftime.return_value = "20260101-120000000000"
            self.assertEqual(self.go("claude")[0], 0)
            self.assertEqual(self.go("claude", "--uninstall")[0], 0)
        baks = sorted(self.backups(self.ctx.claude_settings))
        self.assertEqual(len(baks), 2, baks)
        self.assertNotEqual(baks[0], baks[1])
        first_bak = (self.ctx.claude_settings.parent / baks[0]).read_text(encoding="utf-8")
        second_bak = (self.ctx.claude_settings.parent / baks[1]).read_text(encoding="utf-8")
        self.assertEqual(first_bak, '{"a": 1}\n')
        self.assertIn("bouncer-hook", second_bak)

    def test_symlink_config_is_refused_without_replacing_it(self):
        if os.name == "nt":
            self.skipTest("POSIX symlinks")
        self.ctx.claude_settings.parent.mkdir(parents=True)
        real_target = self.tmp / "real-settings.json"
        real_target.write_text('{"keep": true}\n', encoding="utf-8")
        os.symlink(real_target, self.ctx.claude_settings)
        rc, out = self.go("claude")
        self.assertEqual(rc, 1)
        self.assertIn("symlink", out)
        self.assertTrue(os.path.islink(self.ctx.claude_settings))
        self.assertEqual(real_target.read_text(encoding="utf-8"), '{"keep": true}\n')
        # Dangling symlink is also refused
        dangling = self.ctx.claude_json
        os.symlink(self.tmp / "does-not-exist.json", dangling)
        self.ctx.claude_settings.unlink()
        rc, out = self.go("claude")
        self.assertEqual(rc, 1)
        self.assertIn("symlink", out)
        self.assertTrue(os.path.islink(dangling))


class TestCodex(Base):
    def test_clean_home(self):
        rc, out = self.go("codex")
        self.assertEqual(rc, 0, out)
        cfg = tomllib.loads(self.read(self.ctx.codex_config))
        self.assertEqual(cfg["mcp_servers"]["bouncer"], {"command": str(self.cli / "bouncer"), "args": ["mcp"]})
        agents = self.read(self.ctx.codex_agents)
        self.assertTrue(agents.startswith("<!-- bouncer -->\n"))
        self.assertTrue(agents.rstrip().endswith("<!-- /bouncer -->"))
        self.assertIn("bouncer release", agents)
        self.assertTrue((self.ctx.codex_dir / "skills" / "alpha" / "SKILL.md").exists())
        self.assertIn("restart Codex", out)

    def test_existing_config_is_kept_and_uninstall_restores_it_exactly(self):
        for orig in ('model = "x"\n\n[projects."/a/b"]\ntrust_level = "trusted"\n', 'model = "x"', 'a = 1\n\n', ""):
            with self.subTest(orig=orig):
                shutil.rmtree(self.ctx.codex_dir, ignore_errors=True)
                self.ctx.codex_dir.mkdir()
                if orig:
                    self.ctx.codex_config.write_text(orig, encoding="utf-8")
                    self.ctx.codex_agents.write_text("# my rules\n" + orig, encoding="utf-8")
                self.go("codex")
                new = tomllib.loads(self.read(self.ctx.codex_config))
                self.assertIn("bouncer", new["mcp_servers"])
                self.assertEqual({k: v for k, v in new.items() if k != "mcp_servers"}, tomllib.loads(orig))
                self.go("codex")                                                  # idempotent
                self.assertEqual(self.read(self.ctx.codex_config).count("bouncer:begin"), 1)
                self.go("codex", "--uninstall")
                if orig:                                  # a missing final newline comes back as a newline, nothing else differs
                    self.assertEqual(self.read(self.ctx.codex_config).rstrip("\n"), orig.rstrip("\n"))
                    self.assertEqual(self.read(self.ctx.codex_agents).rstrip("\n"), ("# my rules\n" + orig).rstrip("\n"))
                    if orig.endswith("\n"):
                        self.assertEqual(self.read(self.ctx.codex_config), orig)
                else:
                    self.assertFalse(self.ctx.codex_config.exists())             # we created it, so it goes away again
                    self.assertFalse(self.ctx.codex_agents.exists())

    def test_a_server_the_user_wrote_is_left_alone(self):
        self.ctx.codex_dir.mkdir()
        t = '[mcp_servers.bouncer]\ncommand = "/mine/bouncer"\nargs = ["mcp"]\n'
        self.ctx.codex_config.write_text(t, encoding="utf-8")
        _, out = self.go("codex")
        self.assertEqual(self.read(self.ctx.codex_config), t)
        self.assertIn("yours", out)
        self.go("codex", "--uninstall")
        self.assertEqual(self.read(self.ctx.codex_config), t)

    def test_a_stale_block_is_rewritten_in_place(self):
        self.ctx.codex_dir.mkdir()
        self.ctx.codex_config.write_text('a = 1\n\n' + integrate.codex_block("/old/bouncer", ["mcp"]) + '\n[x]\ny = 2\n', encoding="utf-8")
        self.go("codex")
        t = self.read(self.ctx.codex_config)
        self.assertEqual(tomllib.loads(t)["mcp_servers"]["bouncer"]["command"], str(self.cli / "bouncer"))
        self.assertEqual(tomllib.loads(t)["x"], {"y": 2})
        self.assertEqual(t.count("bouncer:begin"), 1)

    def test_windows_paths_are_escaped(self):
        block = integrate.codex_block("C:\\Users\\a b\\bouncer.exe", ["mcp"])
        self.assertEqual(tomllib.loads(block)["mcp_servers"]["bouncer"]["command"], "C:\\Users\\a b\\bouncer.exe")

    def test_codex_home_is_honoured(self):
        self.ctx = integrate.Ctx(dict(self.env, CODEX_HOME=str(self.tmp / "cx")))
        self.go("codex")
        self.assertTrue((self.tmp / "cx" / "config.toml").exists())
        self.assertEqual(self.tree(), [])

    def test_dry_run_codex(self):
        rc, out = self.go("codex", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("[mcp_servers.bouncer]", out)
        self.assertEqual(self.tree(), [])

    def test_a_windows_style_file_stays_windows_style(self):
        self.ctx.codex_dir.mkdir()
        orig = 'model = "x"\r\n\r\n[projects."/a"]\r\ntrust_level = "trusted"\r\n'
        self.ctx.codex_config.write_bytes(orig.encode())
        self.go("codex")
        raw = self.ctx.codex_config.read_bytes().decode()
        self.assertEqual(raw.count("\n"), raw.count("\r\n"), "no bare LF was introduced")
        self.assertIn("mcp_servers", tomllib.loads(raw))
        self.go("codex", "--uninstall")
        self.assertEqual(self.ctx.codex_config.read_bytes().decode(), orig)

    def test_a_broken_marker_is_an_error_not_a_guess(self):
        self.ctx.codex_dir.mkdir()
        self.ctx.codex_config.write_text(integrate.TOML_BEGIN + "\n[mcp_servers.bouncer]\n", encoding="utf-8")
        rc, out = self.go("codex")
        self.assertEqual(rc, 1)

    def test_markers_inside_toml_multiline_strings_are_never_corrupted(self):
        self.ctx.codex_dir.mkdir()
        fake_block = f"{integrate.TOML_BEGIN}\n[mcp_servers.bouncer]\ncommand = \"decoy\"\n{integrate.TOML_END}\n"
        orig = f'model = "o3"\nnotes_basic = """\n{fake_block}"""\nnotes_lit = \'\'\'\n{fake_block}\'\'\'\n'
        self.ctx.codex_config.write_text(orig, encoding="utf-8")
        # Before install, multiline string markers do NOT count as a managed block
        self.assertIsNone(integrate.codex_mcp_state(self.ctx))
        rc, out = self.go("codex")
        self.assertEqual(rc, 0, out)
        after_install = self.read(self.ctx.codex_config)
        parsed = tomllib.loads(after_install)
        self.assertEqual(parsed["notes_basic"], f"{fake_block}")
        self.assertEqual(parsed["notes_lit"], f"{fake_block}")
        self.assertEqual(parsed["mcp_servers"]["bouncer"]["command"], str(self.cli / "bouncer"))
        # Uninstall removes ONLY the real top-level block, preserving both multiline strings verbatim!
        rc, out = self.go("codex", "--uninstall")
        self.assertEqual(rc, 0, out)
        after_uninstall = self.read(self.ctx.codex_config)
        self.assertEqual(after_uninstall, orig)
        parsed2 = tomllib.loads(after_uninstall)
        self.assertEqual(parsed2["notes_basic"], f"{fake_block}")
        self.assertEqual(parsed2["notes_lit"], f"{fake_block}")
        self.assertNotIn("mcp_servers", parsed2)

    def test_edited_codex_managed_block_is_preserved_without_force(self):
        self.assertEqual(self.go("codex")[0], 0)
        edited = self.read(self.ctx.codex_config).replace('args = ["mcp"]', 'args = ["mcp", "--custom"]')
        self.ctx.codex_config.write_text(edited, encoding="utf-8")
        rc, out = self.go("codex", "--uninstall")
        self.assertEqual(rc, 1)
        self.assertIn("--force", out)
        self.assertEqual(self.read(self.ctx.codex_config), edited)
        rc, out = self.go("codex", "--uninstall", "--force")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.ctx.codex_config.exists())


class TestT3(Base):
    def settings(self):
        return json.loads(self.read(self.ctx.t3_settings))

    def test_registers_the_server_and_installs_skills_for_both_agents(self):
        self.ctx.t3_settings.parent.mkdir(parents=True)
        orig = {"favorites": [], "mcpServers": {"other": {"enabled": True, "transport": {"type": "http", "url": "http://x", "headers": []}}}}
        self.ctx.t3_settings.write_text(json.dumps(orig, indent=2) + "\n", encoding="utf-8")
        rc, out = self.go("t3")
        self.assertEqual(rc, 0, out)
        s = self.settings()
        self.assertEqual(s["mcpServers"]["other"], orig["mcpServers"]["other"])
        self.assertEqual(s["mcpServers"]["bouncer"], {"enabled": True, "transport": {"type": "stdio", "command": str(self.cli / "bouncer"),
                                                                                      "args": ["mcp"], "env": []}})
        self.assertTrue((self.ctx.claude_dir / "skills" / "alpha" / "SKILL.md").exists())
        self.assertTrue((self.ctx.codex_dir / "skills" / "alpha" / "SKILL.md").exists())
        self.assertIn("restart", out.lower())
        self.assertIn("t3_mcp_server_update", out)
        self.assertIn("woken", out)
        self.assertIn("<project>@t3:<thread id>", out)
        self.assertEqual(len(self.backups(self.ctx.t3_settings)), 1)

    def test_uninstall_restores_the_file(self):
        self.ctx.t3_settings.parent.mkdir(parents=True)
        text = json.dumps({"favorites": [1]}, indent=2) + "\n"
        self.ctx.t3_settings.write_text(text, encoding="utf-8")
        self.go("t3")
        self.go("t3")                                                 # idempotent
        self.go("t3", "--uninstall")
        self.assertEqual(self.read(self.ctx.t3_settings), text)
        self.assertFalse((self.ctx.claude_dir / "skills" / "alpha").exists())

    def test_t3code_home_and_a_missing_file(self):
        self.ctx = integrate.Ctx(dict(self.env, T3CODE_HOME=str(self.tmp / "t3h")))
        self.go("t3")
        self.assertEqual(self.ctx.t3_settings, self.tmp / "t3h" / "userdata" / "settings.json")
        self.assertIn("bouncer", json.loads(self.read(self.ctx.t3_settings))["mcpServers"])

    def test_a_server_the_user_switched_off_stays_off(self):
        self.go("t3")
        s = self.settings()
        s["mcpServers"]["bouncer"]["enabled"] = False
        self.ctx.t3_settings.write_text(json.dumps(s, indent=2), encoding="utf-8")
        self.go("t3")
        self.assertFalse(self.settings()["mcpServers"]["bouncer"]["enabled"])

    def test_the_file_is_written_atomically_with_no_temp_left_behind(self):
        self.go("t3")
        self.assertFalse([p for p in self.tree() if p.endswith(".bouncer-tmp")])

    def test_invalid_settings_are_refused(self):
        self.ctx.t3_settings.parent.mkdir(parents=True)
        self.ctx.t3_settings.write_text("[1]", encoding="utf-8")
        rc, out = self.go("t3")
        self.assertEqual(rc, 1)
        self.assertEqual(self.read(self.ctx.t3_settings), "[1]")

    def test_disabled_custom_t3_registration_is_never_overwritten_or_enabled_without_force(self):
        self.ctx.t3_settings.parent.mkdir(parents=True)
        custom = {"mcpServers": {"bouncer": {"enabled": False,
                                             "transport": {"type": "stdio", "command": "/opt/custom/bouncer-mcp", "args": [], "env": []}}}}
        orig = json.dumps(custom, indent=2) + "\n"
        self.ctx.t3_settings.write_text(orig, encoding="utf-8")
        rc, out = self.go("t3")
        self.assertEqual(rc, 1)
        self.assertIn("--force", out)
        self.assertEqual(self.read(self.ctx.t3_settings), orig)
        # Uninstall without --force also preserves the custom entry
        rc, out = self.go("t3", "--uninstall")
        self.assertEqual(rc, 1)
        self.assertEqual(self.read(self.ctx.t3_settings), orig)
        # --force creates a backup and replaces
        rc, out = self.go("t3", "--force")
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.backups(self.ctx.t3_settings)), 1)
        self.assertEqual(self.settings()["mcpServers"]["bouncer"]["enabled"], True)
        self.assertEqual(self.settings()["mcpServers"]["bouncer"]["transport"]["command"], str(self.cli / "bouncer"))

    def test_manual_enabled_t3_registration_is_preserved_on_uninstall_without_force(self):
        self.ctx.t3_settings.parent.mkdir(parents=True)
        custom = {"mcpServers": {"bouncer": {"enabled": True, "transport": {"type": "http", "url": "http://127.0.0.1:9999", "headers": []}}}}
        orig = json.dumps(custom, indent=2) + "\n"
        self.ctx.t3_settings.write_text(orig, encoding="utf-8")
        rc, out = self.go("t3", "--uninstall")
        self.assertEqual(rc, 1)
        self.assertIn("--force", out)
        self.assertEqual(self.read(self.ctx.t3_settings), orig)
        rc, out = self.go("t3", "--uninstall", "--force")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("mcpServers", self.settings())
        self.assertEqual(len(self.backups(self.ctx.t3_settings)), 1)


class TestAllAndStatus(Base):
    def test_all_skips_apps_that_are_not_installed(self):
        (self.home / ".codex").mkdir()
        rc, out = self.go("all")
        self.assertEqual(rc, 0)
        self.assertIn("claude: not found", out)
        self.assertIn("t3: not found", out)
        self.assertTrue(self.ctx.codex_config.exists())
        self.assertFalse(self.ctx.claude_settings.exists())

    def test_all_then_status_then_uninstall_all(self):
        for d in (".claude", ".codex", ".t3"):
            (self.home / d).mkdir()
        self.assertEqual(self.go("all")[0], 0)
        st = integrate.status(self.ctx)
        self.assertEqual((st["claude_hook"], st["claude_mcp"], st["codex_mcp"], st["t3_mcp"]), ("ok",) * 4)
        self.assertEqual(st["claude_skills"][1], [])
        self.assertEqual(self.go("all", "--uninstall")[0], 0)
        st = integrate.status(self.ctx)
        self.assertEqual((st["claude_hook"], st["claude_mcp"], st["codex_mcp"], st["t3_mcp"]), (None,) * 4)
        self.assertEqual(st["claude_skills"][0], [])

    def test_is_our_hook(self):
        for c in ("/x/bin/bouncer-hook", "'/a b/python' -m bouncer hook", "C:/Py/Scripts/bouncer-hook.exe", "bouncer hook"):
            self.assertTrue(integrate.is_our_hook(c), c)
        for c in ("/opt/tools/other-hook", "/opt/team-bouncer-hook-audit", "/opt/my-bouncer-hook",
                  "/opt/bouncer-hook-extra", "/usr/bin/bouncer-hook --custom", "lease-hook", "echo bouncer", "", None):
            self.assertFalse(integrate.is_our_hook(c), c)


if __name__ == "__main__":
    unittest.main()
