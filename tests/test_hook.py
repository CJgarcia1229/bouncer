"""bouncer.hook: a table of command lines, the configurable rules, and the real hook process against a fake broker."""
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from bouncer import hook

ROOT = pathlib.Path(__file__).resolve().parent.parent
IS_WINDOWS = os.name == "nt"

DENY = [
    "cargo build",
    "cargo build --release -p mylib",
    "timeout 600 cargo build",
    "bash -c 'cargo build'",
    'sh -c "cd x && cargo test"',
    "cargo --locked build",
    "cargo +nightly build",
    "~/.cargo/bin/cargo test",
    "cargo b",
    "cargo t",
    "cargo c",
    "cargo r",
    "cd proj && cargo check",
    "FOO=1 BAR=2 cargo clippy --all-targets",
    "nice -n 10 cargo nextest run",
    "env RUSTFLAGS=-Cdebuginfo=0 cargo bench",
    "time cargo xtask ci",
    "cargo build 2>&1 | tail -5",
    "ninja -C build",
    "make -j8",
    "make -C engine -j",
    "make --jobs=4",
    "cmake --build build --parallel",
    "blender -b scene.blend -a",
    "blender scene.blend --background -a",
    "if true; then cargo build; fi",
    "nohup cargo test > /tmp/log 2>&1 &",
    "sudo -u bob cargo build",
    "bash -lc 'timeout 60 cargo test'",
    "cargo --color always --locked test",
    "echo start; \\\ncargo build",
    "ls\ncargo test",
    "git status && bouncer run --kind build -- cargo build && cargo test",
    "(cd x && cargo build)",
    "echo $(cargo test)",
    "timeout -s KILL 30 make -j4",
    # BOUNCER_OK=1 covers its own segment only
    "BOUNCER_OK=1 echo hi && cargo build",
    "BOUNCER_OK=1 true; cargo test",
    "BOUNCER_OK=1; cargo build",
    "echo x | BOUNCER_OK=1 cat && make -j8",
    # more wrappers
    "xargs cargo build < /dev/null",
    "xargs -n1 -P4 cargo test",
    "echo a | xargs -I{} cargo build",
    "echo a | xargs -I {} cargo build",
    "watch -n5 cargo test",
    "watch -n 5 cargo test",
    "watch -d -n 2 ninja -C build",
    "watch 'cargo test'",
    "taskset 0x3 cargo build",
    "taskset -c 0-3 cargo build",
    "taskset --cpu-list 0,2 ninja -C build",
    "taskset 0xff nice -n5 cargo check",
    "chrt -i 0 cargo build",
    "chrt -f 10 cargo build",
    "chrt --rr 5 cargo test",
    "chrt -b -R 0 make -j4",
    # a script fed to a shell on stdin is executed
    "cat <<EOF | sh\ncargo build\nEOF",
    "sh <<EOF\ncargo build\nEOF",
    "bash <<'EOF'\ncd x\ncargo test\nEOF",
    "bash <<< 'cargo build'",
    "cat <<< 'ninja -C build' | bash",
    "sudo bash <<< \"make -j8\"",
    "bash -s <<EOF\nninja\nEOF",
    # the other defaults
    "go build ./...",
    "go test ./pkg/...",
    "gradle build",
    "./gradlew test",
    "gradlew.bat assemble",
    "ffmpeg -i in.mp4 out.mkv",
    "ffmpeg -v quiet -i in.mp4 out.mkv",
    "bazel build //app:all",
    "bazel test //...",
    "dotnet build",
    "dotnet test --no-build",
    "MSBuild.exe app.sln",
    "python -m bouncer status && cargo build",
]
ALLOW = [
    "bouncer run --kind build -- cargo build",
    "bouncer run --kind build -- bash -c 'cargo build'",
    "bouncer submit --machine gpu-box --kind script --type powershell --script x.ps1",
    "bouncer batch pipeline.json",
    "python -m bouncer run -- cargo build",
    "py -m bouncer submit --type shell",
    "~/.local/bin/bouncer run --kind test -- cargo test",
    "BOUNCER_OK=1 cargo build",
    "export BOUNCER_OK=1; cargo build",
    "env BOUNCER_OK=1 cargo test",
    'git commit -m "fix; cargo test passes"',
    "git commit -m 'make -j8 faster; ninja too'",
    "git commit -F - <<'EOF'\nfix the build\n\ncargo build was slow; cargo test passes now\nninja -C build\nEOF",
    "cat <<EOF > notes.md\nrun cargo test then make -j8\nEOF\nls",
    "echo cargo build",
    "grep -rn 'cargo build' docs/",
    "git log --oneline | grep cargo",
    "cargo fmt",
    "cargo --version",
    "cargo build --help",
    "cargo",
    "make",
    "make install",
    "cmake -S . -B build",
    "blender --version",
    "ffmpeg -version",
    "ffmpeg -h",
    "gradle --version",
    "go fmt ./...",
    "go version",
    "ssh server ls",
    "bash script.sh",
    "bash -c 'echo cargo build'",
    "ls -la",
    "echo 'unbalanced cargo build",
    "python3 -c \"print('cargo build')\"",
    "LC_ALL=C sort file | uniq",
    # BOUNCER_OK=1 and exports, wrappers, stdin scripts
    "BOUNCER_OK=1 xargs cargo build",
    "echo a | BOUNCER_OK=1 xargs cargo build",
    "export BOUNCER_OK=1 && cargo build",
    "BOUNCER_OK=1 bash <<EOF\ncargo build\nEOF",
    "cat <<EOF | sh\necho hi\nEOF",
    "cat <<EOF | git commit -F -\nfix\n\ncargo build was slow\nEOF",
    "git commit -F - <<EOF\ncargo build\nEOF",
    "bash <<< 'echo cargo build'",
    "cat <<EOF > run.sh\ncargo build\nEOF",
    "cat <<EOF | tee build.sh\ncargo build\nEOF",
    "taskset -p 0x3 1234",
    "chrt -p 1234",
    "watch -n5 ls",
    "xargs echo",
    "xargs -n1 rm",
    "taskset -c 0-3 ls",
]


class ConfigCase(unittest.TestCase):
    """Runs with a throwaway BOUNCER_HOME/BOUNCER_CONFIG and an empty ssh config; subclasses may add a config file."""
    config_text = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        cfg = os.path.join(self.tmp, "bouncer.toml")
        if self.config_text is not None:
            with open(cfg, "w", encoding="utf-8") as f:
                f.write(self.config_text)
        env = {"BOUNCER_HOME": self.tmp, "BOUNCER_CONFIG": cfg, "BOUNCER_SSH_CONFIG": os.path.join(self.tmp, "no-ssh")}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("BOUNCER_ENDPOINT", None)
        hook._cfg_cache.clear()
        self.addCleanup(hook._cfg_cache.clear)

    def deny(self, *cmds):
        for c in cmds:
            with self.subTest(cmd=c):
                self.assertTrue(hook.is_heavy(c), c)

    def allow(self, *cmds):
        for c in cmds:
            with self.subTest(cmd=c):
                self.assertFalse(hook.is_heavy(c), c)


class TestHookTable(ConfigCase):
    def test_table_has_enough_cases(self):
        self.assertGreaterEqual(len(DENY) + len(ALLOW), 25)

    def test_denied_commands(self):
        self.deny(*DENY)

    def test_allowed_commands(self):
        self.allow(*ALLOW)

    def test_rule_names_the_matched_entry(self):
        self.assertEqual(hook.is_heavy("cd x && cargo +nightly b --release"), "cargo build")
        self.assertEqual(hook.is_heavy("make -j8"), "make -j*")
        self.assertEqual(hook.is_heavy("ffmpeg -i a b"), "ffmpeg")

    def test_huge_commands_are_allowed_outright(self):
        self.allow("cargo build " + "x" * 120_000)
        self.deny("cargo build " + "x" * 5000)


class TestCommentsAndSubstitutions(ConfigCase):
    def test_shell_comments_are_respected_without_hiding_real_commands(self):
        self.allow(
            "printf ok # note; cargo build",
            "# cargo build",
            "echo ok;# cargo build",
            "echo ok # note && make -j8",
            'echo "$(printf ok # note; cargo build)"',
            "echo 'a # b' # cargo test",
        )
        self.deny(
            "printf ok # note\ncargo build",
            "# comment\ncargo test",
            "echo foo#bar; cargo build",
            "echo ${#arr}; cargo build",
            "echo $#; cargo build",
            "echo hi # <<EOF\ncargo build",
            "echo ok # note \\\ncargo build",
        )

    def test_double_quoted_and_nested_command_substitutions_are_caught(self):
        self.deny(
            'echo "$(cargo build)"',
            'echo "prefix $(cd x && cargo test) suffix"',
            'echo "nested $(echo "$(cargo build)")"',
            'echo "$(echo "a)b"; cargo build)"',
            'echo "$(echo \'a)b\' && cargo build)"',
            'echo "`cargo build`"',
            'echo "`echo \\"hi\\" && cargo test`"',
            "echo `cargo build`",
            'OUT="$(cargo build)"',
            "OUT=$(cargo build)",
            'echo "$((1 + $(cargo build)))"',
            "echo $((cd x && cargo build); echo hi)",
            "bash -c 'echo \"$(cargo build)\"'",
            'BOUNCER_OK=1 true; echo "$(cargo build)"',
        )

    def test_single_quoted_escaped_and_inert_substitutions_stay_allowed(self):
        self.allow(
            "echo '$(cargo build)'",
            "echo '`cargo build`'",
            'echo "\\$(cargo build)"',
            'echo "\\`cargo build\\`"',
            'echo "$(echo \'cargo build\')"',
            'echo "$(cargo --version)"',
            'echo "$((1 + 2))"',
            'BOUNCER_OK=1 echo "$(cargo build)"',
            'export BOUNCER_OK=1; echo "$(cargo build)"',
            'echo "unbalanced $(cargo build"',
            "echo 'unbalanced \"$(cargo build)'",
            'echo "$("',
            "echo `unbalanced cargo build",
        )


class TestMessages(ConfigCase):
    def msg(self, cmd):
        return hook.message(hook.find_heavy(cmd))

    def test_message_names_the_exact_fix(self):
        m = self.msg("cd x && timeout 5 cargo build --release")
        self.assertIn("`bouncer run --kind build -- cargo build --release`", m)
        self.assertIn("BOUNCER_OK=1", m)
        self.assertIn("bouncer status", m)
        self.assertIn("--kind ffmpeg -- ffmpeg -i", self.msg("ffmpeg -i 'in file.mp4' o.mkv"))
        self.assertIn("'in file.mp4'", self.msg("ffmpeg -i 'in file.mp4' o.mkv"))
        self.assertIn("--kind render-gpu -- blender -b x.blend", self.msg("blender -b x.blend -a"))
        self.assertIn("--kind script -- gradle build", self.msg("gradle build"))

    def test_long_commands_are_shortened(self):
        m = self.msg("cargo build " + "-p crate " * 60)
        self.assertLess(len(m), 400)
        self.assertIn("…", m)


class TestHookConfig(ConfigCase):
    config_text = ('[hook]\nheavy = ["myjob", "slow*", "tool run", "tool -x*"]\nremote_heavy = ["x"]\n'
                   'suggest_kind = { myjob = "batch-kind" }\n')

    def test_the_list_comes_from_the_config_and_replaces_the_defaults(self):
        self.deny("myjob a b", "slowbuild", "tool run now", "tool -xyz", "nice slow-thing", "bash -c 'myjob'")
        self.allow("cargo build", "make -j8", "tool other", "tool", "echo myjob", "myjob --version")
        self.assertIn("--kind batch-kind -- myjob a", hook.message(hook.find_heavy("myjob a b")))


class TestHookDisabledAndBadConfig(unittest.TestCase):
    def check(self, text, expect):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        f = os.path.join(d, "c.toml")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(text)
        with mock.patch.dict(os.environ, {"BOUNCER_HOME": d, "BOUNCER_CONFIG": f}):
            hook._cfg_cache.clear()
            self.assertEqual(bool(hook.is_heavy("cargo build")), expect)
        hook._cfg_cache.clear()

    def test_enabled_false_turns_the_hook_off(self):
        self.check("[hook]\nenabled = false\n", False)

    def test_other_sections_leave_the_defaults(self):
        self.check("[sched]\naging_minutes = 5\n", True)

    def test_a_broken_config_falls_back_to_the_defaults(self):
        self.check("this is [not toml", True)

    def test_wrong_types_fall_back_to_the_defaults(self):
        self.check('[hook]\nheavy = "cargo"\nextra_hosts = 3\nsuggest_kind = 4\n', True)

    def test_defaults_match_the_shipped_example(self):
        import tomllib
        with open(ROOT / "examples" / "bouncer.toml", "rb") as f:
            h = tomllib.load(f)["hook"]
        self.assertEqual(h["heavy"], hook.DEFAULT_HEAVY)
        self.assertEqual(h["remote_heavy"], hook.DEFAULT_REMOTE_HEAVY)
        self.assertEqual(h["suggest_kind"], hook.DEFAULT_SUGGEST_KIND)


# ---- the real process ---------------------------------------------------------------------------------------------
class FakeBroker:
    """Something that accepts connections on the endpoint the hook will probe: a unix socket, or TCP on Windows."""

    def __init__(self, tmp):
        if IS_WINDOWS:
            self.srv = socket.socket()
            self.srv.bind(("127.0.0.1", 0))
            self.endpoint = f"tcp:127.0.0.1:{self.srv.getsockname()[1]}"
        else:
            self.path = os.path.join(tmp, "b.sock")
            self.srv = socket.socket(socket.AF_UNIX)
            self.srv.bind(self.path)
            self.endpoint = f"unix:{self.path}"
        self.srv.listen(8)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
                c.close()
            except OSError:
                return

    def close(self):
        self.srv.close()


def run_hook(payload, env, args=()):
    e = dict(os.environ)
    e.pop("BOUNCER_ENDPOINT", None)
    e.update(env)
    e["PYTHONPATH"] = str(ROOT) + os.pathsep + e.get("PYTHONPATH", "")
    if isinstance(payload, dict):
        payload = json.dumps(payload)
    return subprocess.run([sys.executable, "-m", "bouncer.hook", *args], input=payload, env=e, capture_output=True,
                          text=True, cwd=str(ROOT))


class ProcBase(unittest.TestCase):
    """A fake broker for the class and helpers to run the hook as a real process against it. Has no tests itself."""
    config_text = ""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.broker = FakeBroker(cls.tmp)
        cls.cfg = os.path.join(cls.tmp, "bouncer.toml")
        with open(cls.cfg, "w", encoding="utf-8") as f:
            f.write(cls.config_text)

    @classmethod
    def tearDownClass(cls):
        cls.broker.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def env(self, **extra):
        return dict({"BOUNCER_HOME": self.tmp, "BOUNCER_CONFIG": self.cfg, "BOUNCER_ENDPOINT": self.broker.endpoint,
                     "BOUNCER_SSH_CONFIG": os.path.join(self.tmp, "no-ssh")}, **extra)

    def decide(self, cmd, env=None, **extra):
        r = run_hook({"tool_name": "Bash", "tool_input": {"command": cmd}, **extra}, env or self.env())
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout.strip() else "allow"


class TestHookProcess(ProcBase):
    def test_deny_and_allow_with_the_broker_up(self):
        self.assertEqual(self.decide("timeout 5 cargo build"), "deny")
        self.assertEqual(self.decide('git commit -m "x; cargo test"'), "allow")
        self.assertEqual(self.decide("bouncer run --kind build -- cargo build"), "allow")
        self.assertEqual(self.decide("BOUNCER_OK=1 cargo build"), "allow")

    def test_the_deny_output_is_what_claude_code_expects(self):
        r = run_hook({"tool_name": "Bash", "tool_input": {"command": "cargo test"}}, self.env())
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PreToolUse")
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("bouncer run --kind build -- cargo test", out["permissionDecisionReason"])
        self.assertNotIn("\n", out["permissionDecisionReason"])

    def test_broker_down_allows(self):
        gone = (f"tcp:127.0.0.1:{_free_port()}" if IS_WINDOWS else f"unix:{self.tmp}/nowhere.sock")
        self.assertEqual(self.decide("cargo build", self.env(BOUNCER_ENDPOINT=gone)), "allow")

    def test_a_stale_socket_file_counts_as_down(self):
        if IS_WINDOWS:
            self.skipTest("unix sockets only")
        p = os.path.join(self.tmp, "stale.sock")
        s = socket.socket(socket.AF_UNIX)
        s.bind(p)
        s.close()                                     # the file stays, nobody listens
        self.assertEqual(self.decide("cargo build", self.env(BOUNCER_ENDPOINT=f"unix:{p}")), "allow")

    def test_other_tools_are_ignored(self):
        r = run_hook({"tool_name": "Edit", "tool_input": {"command": "cargo build"}}, self.env())
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_garbage_input_allows(self):
        for junk in ("not json", "", "[1,2]", '{"tool_input": 5}', '{"tool_input": {"command": 7}}'):
            r = run_hook(junk, self.env())
            self.assertEqual((r.returncode, r.stdout.strip()), (0, ""), junk)

    def test_check_flag_explains_without_stdin(self):
        r = run_hook("", self.env(), args=["--check", "cargo", "build"])
        self.assertEqual(r.returncode, 1)
        self.assertTrue(r.stdout.startswith("deny (cargo build)"), r.stdout)
        r = run_hook("", self.env(), args=["--check", "ls"])
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "allow"))

    @unittest.skipUnless(sys.platform.startswith("linux"), "timing is only meaningful on an idle Linux box")
    def test_median_wall_time_stays_well_under_100ms(self):
        import statistics
        import time
        cmds = ["ls -la", "cd x && timeout 60 cargo build 2>&1 | tail -3", "cat <<EOF | sh\ncargo build\nEOF",
                "taskset 0x3 xargs -n1 chrt -i 0 cargo build"]
        times = []
        for c in cmds:
            for _ in range(8):
                t0 = time.perf_counter()
                self.decide(c)
                times.append((time.perf_counter() - t0) * 1000)
        self.assertLess(statistics.median(times), 100, f"median {statistics.median(times):.1f} ms")

    def test_the_hook_imports_nothing_heavy(self):
        code = ("import sys; import bouncer.hook; bad = sorted(m for m in sys.modules if m.startswith('bouncer.') and "
                "m not in ('bouncer.hook', 'bouncer.paths', 'bouncer.cli')); print(','.join(bad))")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=str(ROOT),
                           env=dict(os.environ, PYTHONPATH=str(ROOT)))
        self.assertEqual(r.stdout.strip(), "", r.stderr)

    def test_a_parser_exception_allows(self):
        code = ("import sys, json; from bouncer import hook; hook.find_heavy = lambda c: 1 / 0; sys.exit(hook.main([]))")
        r = subprocess.run([sys.executable, "-c", code], input=json.dumps({"tool_input": {"command": "cargo build"}}),
                           capture_output=True, text=True, cwd=str(ROOT), env=dict(self.env(), PYTHONPATH=str(ROOT)))
        self.assertEqual((r.returncode, r.stdout), (0, ""))


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class TestDenialLog(ProcBase):
    """Same fake broker; each test gets its own state dir so the log is its own."""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.log = os.path.join(self.home, "hook-denials.jsonl")

    def deny(self, cmd, **extra):
        r = run_hook({"tool_name": "Bash", "tool_input": {"command": cmd}, **extra}, self.env(BOUNCER_HOME=self.home))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout.strip() else None

    def lines(self, p=None):
        with open(p or self.log, encoding="utf-8") as f:
            return [json.loads(x) for x in f]

    def test_denial_is_logged_with_fields_and_allow_is_not(self):
        self.assertIsNone(self.deny("ls"))
        self.assertFalse(os.path.exists(self.log))
        out = self.deny("cargo build -p x", cwd="/work/proj", session_id="s1")
        self.assertEqual(out["permissionDecision"], "deny")
        self.deny("make -j4", cwd="/a/b")
        a, b = self.lines()
        self.assertEqual((a["rule"], a["cwd"], a["session_id"]), ("cargo build", "/work/proj", "s1"))
        self.assertEqual(a["session"], "s1")
        self.assertEqual(b["rule"], "make -j*")
        self.assertTrue(a["iso"] and a["ts"] > 1e9)
        self.assertEqual(a["cmd"], "cargo build -p x")

    def test_command_is_cut_at_500_chars(self):
        self.deny("cargo build " + "x" * 900)
        self.assertEqual(len(self.lines()[0]["cmd"]), 500)

    def test_rotates_past_one_mb_keeping_one_old_file(self):
        with open(self.log, "w") as f:
            f.write("x" * 1_100_000 + "\n")
        self.deny("cargo build")
        self.assertEqual(len(self.lines()), 1)
        self.assertTrue(os.path.getsize(self.log + ".1") > 1_000_000)
        with open(self.log, "w") as f:
            f.write("y" * 1_100_000 + "\n")
        self.deny("cargo test")
        with open(self.log + ".1") as f:
            self.assertTrue(f.read(5).startswith("y"))

    def test_an_unwritable_log_never_changes_the_decision(self):
        os.makedirs(self.log)                        # a directory where the file should be
        self.assertEqual(self.deny("cargo build")["permissionDecision"], "deny")

    def test_log_denial_swallows_everything(self):
        with mock.patch.dict(os.environ, {"BOUNCER_HOME": self.home}):
            os.makedirs(self.log)
            hook.log_denial({}, "cargo build", "cargo build")
            hook.log_denial(None, "cargo build", "cargo build")

    def test_log_is_created_private(self):
        if IS_WINDOWS:
            self.skipTest("POSIX modes")
        self.deny("cargo build")
        self.assertEqual(os.stat(self.log).st_mode & 0o777, 0o600)

    def test_the_path_agrees_with_paths(self):
        from bouncer import paths
        with mock.patch.dict(os.environ, {"BOUNCER_HOME": self.home}):
            self.assertEqual(str(paths.denials_path()), self.log)


if __name__ == "__main__":
    unittest.main()
