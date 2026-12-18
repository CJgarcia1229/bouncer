"""bouncer.hook: the ssh-to-a-node rule (remote command scanning, PowerShell and cmd forms, stdin-fed scripts)."""
import base64
import os
import shutil
import tempfile
import unittest
from unittest import mock

from bouncer import hook
from tests.test_hook import ConfigCase

HOSTS = ["gpu-box", "alice@gpu-box", "192.0.2.31", "alice@192.0.2.31", "ssh://alice@gpu-box",
         "-o ConnectTimeout=5 gpu-box", "-p 2222 -i ~/.ssh/k -t alice@gpu-box", "-oBatchMode=yes gpu-box"]
HEAVY = ["blender -b x.blend -a", "hython render.py", "UnrealEditor-Cmd.exe proj.uproject -run=x",
         "UnrealEditor.exe p.uproject", "cargo build --release", "cargo +nightly test", "Unity.exe -batchmode -quit",
         "powershell -Command \"& 'C:\\Program Files\\Blender Foundation\\Blender 4.2\\blender.exe' -b x.blend\"",
         "powershell -NoProfile -Command 'cd D:\\x; blender -b y.blend'", "cmd /c \"cd /d D:\\x && cargo test\"",
         "powershell -File C:\\Users\\alice\\Scripts\\Start-Render.ps1 lane", "Start-Render.ps1 lane",
         "powershell -Command \"Start-Process -FilePath 'C:\\Houdini\\bin\\houdinifx.exe' -ArgumentList x\"",
         "houdinifx.exe scene.hip", "BLENDER.EXE -b x", "ffmpeg -i a.mp4 b.mkv",
         "powershell -Command \"Get-Process; blender -b x\""]
LIGHT = ["tasklist", "Get-Process", "powershell -Command Get-Process blender", "nvidia-smi", "blender --version",
         "'blender --version'", "cargo build --help", "Get-Content D:\\blender\\log.txt", "dir C:\\Unity", "type blender.log",
         "powershell -File C:\\Users\\alice\\Scripts\\sync.ps1", "taskkill /IM blender.exe",
         "powershell -Command \"Get-ChildItem D:\\blender-out\"", "echo 'run blender -b now'", "cargo fmt", "ls"]
CONFIG = ('[machines.workstation]\ntype = "local"\n[machines.gpu-box]\ntype = "ssh"\nhost = "alice@gpu-box"\n'
          '[hook]\nextra_hosts = ["192.0.2.31", "198.51.100.7"]\n'
          'remote_heavy = ["blender", "UnrealEditor*", "Unity", "houdini*", "hython", "cargo build", "cargo test", '
          '"ffmpeg", "Start-Render*"]\n')


def ps_enc(s):
    return base64.b64encode(s.encode("utf-16-le")).decode()


class TestSshRule(ConfigCase):
    config_text = CONFIG

    def test_heavy_over_every_host_form_is_denied(self):
        for h in HOSTS:
            for c in ("blender -b x.blend -a", "hython r.py", "UnrealEditor-Cmd.exe p.uproject", "cargo build"):
                with self.subTest(h=h, c=c):
                    self.assertEqual(hook.is_heavy(f"ssh {h} '{c}'"), "ssh-node")
                    self.assertEqual(hook.is_heavy(f"ssh {h} {c}"), "ssh-node")

    def test_heavy_forms(self):
        for c in HEAVY:
            for q in ("'", '"'):
                cmd = f"ssh gpu-box {q}{c}{q}" if q not in c else f"ssh gpu-box {c}"
                with self.subTest(cmd=cmd):
                    self.assertTrue(hook.is_heavy(cmd), cmd)

    def test_light_commands_stay_allowed(self):
        for c in LIGHT:
            for cmd in (f"ssh gpu-box {c}", f"ssh 192.0.2.31 '{c}'" if "'" not in c else f"ssh 192.0.2.31 {c}"):
                with self.subTest(cmd=cmd):
                    self.assertFalse(hook.is_heavy(cmd), cmd)

    def test_other_hosts_scp_and_interactive_are_allowed(self):
        self.allow("ssh other blender -b x", "ssh github.com cargo build", "ssh pi@192.168.1.5 'blender -b x'",
                   "scp x.blend gpu-box:D:/blender/", "ssh gpu-box", "ssh -t gpu-box",
                   "ssh -N -L 8000:localhost:8000 gpu-box", "ssh -o ControlMaster=auto gpu-box -O check")

    def test_bouncer_ok_and_wrappers(self):
        self.allow("BOUNCER_OK=1 ssh gpu-box blender -b x", "env BOUNCER_OK=1 ssh gpu-box 'blender -b x'")
        self.deny("timeout 60 ssh gpu-box blender -b x", "echo hi && ssh gpu-box 'cargo test'",
                  "bash -c \"ssh gpu-box 'blender -b x'\"")

    def test_the_message_names_the_machine_and_the_fix(self):
        m = hook.message(hook.find_heavy("ssh alice@gpu-box 'blender -b x'"))
        self.assertIn("bouncer submit --machine gpu-box --kind render-gpu", m)
        self.assertIn("bouncer wait", m)
        self.assertIn("BOUNCER_OK=1", m)
        m = hook.message(hook.find_heavy("ssh 198.51.100.7 hython x.py"))     # an extra host has no machine name
        self.assertIn("--machine <machine>", m)

    def test_no_hosts_means_the_ssh_rule_is_off(self):
        self.addCleanup(hook._cfg_cache.clear)
        with open(os.environ["BOUNCER_CONFIG"], "w", encoding="utf-8") as f:
            f.write('[machines.workstation]\ntype = "local"\n')
        hook._cfg_cache.clear()
        self.allow("ssh gpu-box blender -b x")
        self.deny("blender -b x.blend")

    def test_encoded_command_is_decoded_and_scanned(self):
        self.deny("ssh gpu-box powershell -EncodedCommand " + ps_enc("blender -b x.blend"),
                  "ssh gpu-box powershell -enc " + ps_enc("Get-Date; & 'C:\\a b\\blender.exe' -b"))
        self.allow("ssh gpu-box powershell -EncodedCommand " + ps_enc("Get-Process"),
                   "ssh gpu-box powershell -EncodedCommand !!!notbase64!!!",
                   "ssh gpu-box powershell -EncodedCommand " + base64.b64encode(b"\xff\xfe\xfd").decode())

    def test_list_comes_from_the_config_table_and_defaults_when_missing(self):
        with open(os.environ["BOUNCER_CONFIG"], "w", encoding="utf-8") as f:
            f.write('[hook]\nextra_hosts = ["box"]\nremote_heavy = ["myrender", "cargo build"]\n')
        hook._cfg_cache.clear()
        self.assertTrue(hook.is_heavy("ssh box myrender -x"))
        self.assertFalse(hook.is_heavy("ssh gpu-box myrender"))
        self.assertFalse(hook.is_heavy("ssh box blender -b"))
        with open(os.environ["BOUNCER_CONFIG"], "w", encoding="utf-8") as f:
            f.write('[machines.n]\ntype = "ssh"\nhost = "n"\n')
        hook._cfg_cache.clear()
        self.assertTrue(hook.is_heavy("ssh n blender -b x"))


class TestReview(ConfigCase):
    config_text = CONFIG

    def test_ssh_config_aliases_resolve_to_the_node_addresses(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        f = os.path.join(d, "config")
        with open(f, "w") as fh:
            fh.write("Host other\n  HostName 192.0.2.31\n\nHost a b\n  HostName = 198.51.100.7\n  User x\n\n"
                     "Host pi\n  HostName 192.168.1.5\nHost *\n  HostName 1.1.1.1\n")
        with mock.patch.dict(os.environ, {"BOUNCER_SSH_CONFIG": f}):
            hook._cfg_cache.clear()
            self.deny("ssh other blender -b x", "ssh -t b 'cargo test'", "ssh a hython x.py")
            self.allow("ssh pi blender -b x", "ssh unknown blender -b x", "ssh other tasklist")

    def test_a_configured_alias_also_matches_its_hostname(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        f = os.path.join(d, "config")
        with open(f, "w") as fh:
            fh.write("Host gpu-box\n  HostName gpu-box.example.net\n")
        with mock.patch.dict(os.environ, {"BOUNCER_SSH_CONFIG": f}):
            hook._cfg_cache.clear()
            self.deny("ssh gpu-box.example.net blender -b x", "ssh alice@gpu-box.example.net hython x")

    def test_powershell_abbreviated_parameters(self):
        b = "C:\\Users\\alice\\Scripts\\Start-Render.ps1"
        self.deny(f"ssh gpu-box powershell -exec bypass -file '{b}' lane",
                  "ssh gpu-box powershell -NoP -NonI -W Hidden -Exec Bypass -Command blender -b x",
                  f"ssh gpu-box powershell -f '{b}'", "ssh gpu-box powershell -ec " + ps_enc("blender -b x"),
                  "ssh gpu-box powershell -en " + ps_enc("blender -b x"),
                  "ssh gpu-box pwsh -ExecutionPolicy Bypass -c 'cargo test'",
                  "ssh gpu-box powershell -ep Bypass -nop -co 'hython x.py'",
                  "ssh gpu-box powershell -conf Foo -inp text -out xml -File Start-Render.ps1",
                  "ssh gpu-box powershell.exe -NoProfile -ExecutionPolicy:Bypass -File Start-Render.ps1")
        self.allow("ssh gpu-box powershell -exec bypass -file 'C:\\x\\sync.ps1'",
                   "ssh gpu-box powershell -NoP -W Hidden -c Get-Date",
                   "ssh gpu-box powershell -ec " + ps_enc("Get-Date"), "ssh gpu-box powershell -NoProfile")

    def test_version_flag_only_counts_as_the_first_argument(self):
        self.deny("ssh gpu-box 'cargo build -v'", "ssh gpu-box 'hython render.py -v'",
                  "ssh gpu-box 'blender -b x --version'")
        self.allow("ssh gpu-box 'hython -v'", "ssh gpu-box blender --version", "ssh gpu-box 'cargo build --help'")

    def test_stdin_fed_remote_commands_are_scanned(self):
        self.deny("ssh gpu-box powershell -Command - <<'EOF'\nGet-Date\nblender -b x.blend\nEOF",
                  "ssh gpu-box <<'EOF'\ncd D:\\x\nUnrealEditor-Cmd.exe p.uproject\nEOF",
                  "ssh gpu-box powershell <<< 'hython r.py'", "ssh gpu-box cmd <<EOF\ncargo build\nEOF",
                  "ssh -T gpu-box 'powershell -Command -' <<EOF\nblender -b x\nEOF")
        self.allow("ssh gpu-box powershell -Command - <<'EOF'\nGet-Process\nEOF",
                   "ssh other-host powershell -Command - <<'EOF'\nblender -b x\nEOF",
                   "BOUNCER_OK=1 ssh gpu-box powershell -Command - <<'EOF'\nblender -b x\nEOF",
                   "ssh gpu-box blender --version <<EOF\nblender -b x\nEOF")

    def test_powershell_strings_comments_and_keys_are_not_programs(self):
        bodies = ["$p = Get-Process blender -EA 0\nif ($p) { 'blender running' }",
                  "try { Get-Process Unity -EA Stop } catch { 'Unity not running' }",
                  '"cargo build finished"', '"{0} blender jobs" -f $n', "'Start-Render is running'",
                  "switch ($n) { 'blender' {1} }", "$a = @(\n'blender'\n'hython'\n)",
                  "@{ blender = (Get-Process blender).Count }", "<#\nblender -b x.blend\n#>\nGet-Date",
                  "# blender -b x.blend\nGet-Date"]
        for b in bodies:
            with self.subTest(b=b):
                self.allow(f"ssh gpu-box powershell -Command - <<'EOF'\n{b}\nEOF", f"ssh gpu-box <<'EOF'\n{b}\nEOF")
        self.allow("ssh gpu-box \"'blender running'\"", "ssh -fN gpu-box && cat > n.md <<'EOF'\nblender -b x\nEOF",
                   "ssh -n gpu-box Get-Date <<'EOF'\nblender -b x\nEOF")
        self.deny("cat <<'EOF' | ssh gpu-box powershell -Command -\nblender -b x\nEOF")
        self.deny("ssh gpu-box powershell \"blender -b x\"", "ssh gpu-box 'cmd /c \"cd /d D:\\x && cargo test\"'",
                  "ssh gpu-box powershell -Command - <<'EOF'\n& 'C:\\B\\blender.exe' -b x\nEOF",
                  "ssh gpu-box powershell -Command - <<'EOF'\n<# note #> blender -b x\nEOF")

    def test_a_non_utf8_ssh_config_only_skips_alias_resolution(self):
        with tempfile.NamedTemporaryFile("wb", suffix=".cfg", delete=False) as f:
            f.write(b"Host box\n  HostName 192.0.2.31\n  # caf\xe9\n")
        self.addCleanup(os.unlink, f.name)
        with mock.patch.dict(os.environ, {"BOUNCER_SSH_CONFIG": f.name}):
            hook._cfg_cache.clear()
            self.assertEqual(bool(hook.is_heavy("ssh github.com x; cargo build")), bool(hook.is_heavy("cargo build")))
            self.assertTrue(hook.is_heavy("ssh box blender -b x"))

    def test_remote_cargo_uses_the_local_subcommand_list(self):
        self.deny("ssh gpu-box 'cargo build'", "ssh gpu-box 'cargo +nightly b'", "ssh gpu-box 'cargo --locked test'")
        self.allow("ssh gpu-box 'cargo fmt'", "ssh gpu-box 'cargo --version'", "ssh gpu-box 'cargo check'")

    def test_options_and_double_dash_after_the_destination(self):
        self.deny("ssh gpu-box -t blender -b x", "ssh gpu-box -- blender -b x", "ssh -- gpu-box blender -b x",
                  "ssh gpu-box -o BatchMode=yes -p 22 'blender -b x'")
        self.allow("ssh gpu-box -t tasklist", "ssh gpu-box -- tasklist", "ssh gpu-box -t")

    def test_cmd_start_title_and_flags(self):
        self.deny('ssh gpu-box cmd /c start "" blender -b x', 'ssh gpu-box cmd /c start /wait /min \'"t"\' hython r.py',
                  "ssh gpu-box cmd /c start /b blender -b x", "ssh gpu-box 'cmd /c start \"\" blender -b x'")
        self.allow('ssh gpu-box cmd /c start "" notepad', "ssh gpu-box cmd /c start notepad")

    def test_houdini_family_is_a_prefix(self):
        self.deny("ssh gpu-box houdinifx.exe scene.hip", "ssh gpu-box houdinicore", "ssh gpu-box Houdini")

    def test_windows_backslash_quote_escapes(self):
        self.deny("ssh gpu-box 'powershell -Command \"& \\\"C:\\Program Files\\Blender\\blender.exe\\\" -b x\"'",
                  "ssh gpu-box 'powershell -Command \"blender -b x\"'",
                  "ssh gpu-box 'cmd /c \"C:\\Program Files\\Blender\\blender.exe\" -b x'")
        self.allow("ssh gpu-box 'powershell -Command \"Get-Content C:\\blender\\a.txt\"'")


if __name__ == "__main__":
    unittest.main()
