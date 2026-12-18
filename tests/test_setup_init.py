"""bouncer init on fake hardware probes."""
import contextlib
import io
import os
import shutil
import tempfile
import tomllib
import unittest
from unittest import mock

from bouncer.setup import init

GIB = 1024 ** 3


def hw(ram=64, cpus=16, gpus=(), os_name="linux", commit=None, host="Alice-Desktop.local", disks=None):
    return init.detect({
        "hostname": lambda: host, "cpus": lambda: cpus, "ram_bytes": lambda: int(ram * GIB) if ram else None,
        "commit_bytes": lambda: int(commit * GIB) if commit else None, "gpus": lambda: list(gpus),
        "disks": lambda: disks if disks is not None else {"/": {"total_gb": 500.0, "free_gb": 300.0}}}) | {"os": os_name}


class TestPlan(unittest.TestCase):
    def test_reserve_is_15_percent_capped_4_to_16(self):
        self.assertEqual(init.plan(hw(ram=64))["reserve"], 10)
        self.assertEqual(init.plan(hw(ram=16))["reserve"], 4)           # 2.4 -> floor of 4
        self.assertEqual(init.plan(hw(ram=256))["reserve"], 16)         # 38 -> cap of 16
        self.assertEqual(init.plan(hw(ram=8))["reserve"], 3)            # never most of a tiny machine
        self.assertEqual(init.plan(hw(ram=None))["basis"], 16.0)        # undetected: assume 16 GB

    def test_windows_uses_the_commit_limit(self):
        p = init.plan(hw(ram=32, commit=48, os_name="windows"))
        self.assertEqual((p["basis"], p["reserve"]), (48.0, 7))
        p = init.plan(hw(ram=32, commit=None, os_name="windows"))
        self.assertEqual(p["basis"], 32.0)
        p = init.plan(hw(ram=32, commit=48, os_name="linux"))           # only Windows counts commit
        self.assertEqual(p["basis"], 32.0)

    def test_cpu_is_75_percent_and_slots_follow_the_core_count(self):
        self.assertEqual(init.plan(hw(cpus=16))["cpu"], 12)
        self.assertEqual(init.plan(hw(cpus=1))["cpu"], 1)
        self.assertEqual(init.plan(hw(cpus=4))["slots_heavy"], 1)
        self.assertEqual(init.plan(hw(cpus=8))["slots_heavy"], 2)

    def test_disk_gate_scales_down_on_small_disks(self):
        self.assertEqual(init.plan(hw(disks={"/": {"total_gb": 500.0, "free_gb": 9}}))["disks"], {"/": 20})
        self.assertEqual(init.plan(hw(disks={"/": {"total_gb": 60.0, "free_gb": 9}}))["disks"], {"/": 6})
        self.assertEqual(init.plan(hw(disks={}, os_name="windows"))["disks"], {"C:": 20})

    def test_names_are_sanitised(self):
        for raw, want in (("Alice-Desktop.local", "alice-desktop"), ("My Box", "my-box"), ("", "workstation"), ("auto", "workstation"),
                          ("GPU_Box 2", "gpu_box-2"), ("--x--", "x"), ("ünï", "n"), ("日本", "workstation")):
            self.assertEqual(init.sanitize_name(raw), want, raw)
        self.assertEqual(init.plan(hw(), name="Render Farm")["name"], "render-farm")


class TestRender(unittest.TestCase):
    def check(self, h, name=None):
        text = init.render_config(h, name)
        raw = tomllib.loads(text)
        from bouncer import config
        cfg = config.normalize(raw)                  # the real validator accepts what init writes
        return text, raw, cfg

    def test_linux_box_with_a_gpu(self):
        text, raw, cfg = self.check(hw(gpus=[{"name": "NVIDIA RTX 4070", "vram_mb": 12282}]))
        m = raw["machines"]["alice-desktop"]
        self.assertEqual((m["type"], m["mem_reserve_gb"], m["cpu"], m["gpus"]), ("local", 10, 12, "auto"))
        self.assertEqual(raw["machines"]["alice-desktop"]["disk_gates"], {"/": 20})
        self.assertEqual(raw["machines"]["alice-desktop"]["slots"], {"heavy": 2})
        self.assertIn("render-gpu", raw["kinds"])
        self.assertEqual(raw["kinds"]["render-gpu"]["vram_gb"], 4)
        self.assertEqual(raw["integrations"]["t3"]["notify"], True)
        self.assertIn("heavy", raw["hook"])
        self.assertIn("gpu0: NVIDIA RTX 4070, 12 GB", text)
        self.assertEqual(cfg["local_machine"], "alice-desktop")

    def test_a_small_gpu_caps_the_vram_of_the_gpu_kinds(self):
        _, raw, _ = self.check(hw(gpus=[{"name": "Old", "vram_mb": 2048}]))
        self.assertEqual(raw["kinds"]["render-gpu"]["vram_gb"], 2)
        self.assertEqual(raw["kinds"]["ml-gpu"]["vram_gb"], 2)

    def test_without_a_gpu_the_gpu_kinds_are_commented_out(self):
        text, raw, _ = self.check(hw())
        self.assertNotIn("render-gpu", raw["kinds"])
        self.assertIn("# [kinds.render-gpu]", text)
        self.assertNotIn("gpus", raw["machines"]["alice-desktop"])

    def test_kinds_fit_a_small_machine(self):
        _, raw, cfg = self.check(hw(ram=8, cpus=2))
        cap = 8 - 3
        for name, k in raw["kinds"].items():
            self.assertLessEqual(k["mem_gb"], cap, name)
        self.assertEqual(raw["machines"]["alice-desktop"]["cpu"], 1)

    def test_windows_box(self):
        text, raw, _ = self.check(hw(ram=32, commit=44, os_name="windows", host="WIN-BOX", disks={"C:": {"total_gb": 953.0, "free_gb": 400.0}}))
        m = raw["machines"]["win-box"]
        self.assertEqual(m["mem_reserve_gb"], 7)
        self.assertEqual(m["disk_gates"], {"C:": 20})
        self.assertIn("commit limit 44 GB", text)

    def test_name_override(self):
        _, raw, cfg = self.check(hw(), name="workstation")
        self.assertIn("workstation", raw["machines"])
        self.assertEqual(cfg["local_machine"], "workstation")

    def test_the_hook_section_is_the_hook_default(self):
        from bouncer import hook
        _, raw, _ = self.check(hw())
        self.assertEqual(raw["hook"]["heavy"], hook.DEFAULT_HEAVY)
        self.assertEqual(raw["hook"]["remote_heavy"], hook.DEFAULT_REMOTE_HEAVY)
        self.assertEqual(raw["hook"]["suggest_kind"], hook.DEFAULT_SUGGEST_KIND)

    def test_no_private_names_leak_into_the_text(self):
        text = init.render_config(hw(host="x"))
        self.assertNotIn(os.path.expanduser("~"), text)


class TestMain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = os.path.join(self.tmp, "sub", "bouncer.toml")
        p = mock.patch.dict(os.environ, {"BOUNCER_HOME": self.tmp, "BOUNCER_CONFIG": self.cfg})
        p.start()
        self.addCleanup(p.stop)
        q = mock.patch.dict(init.PROBES, {"hostname": lambda: "test-host", "cpus": lambda: 8, "ram_bytes": lambda: 32 * GIB,
                                          "commit_bytes": lambda: None, "gpus": lambda: [],
                                          "disks": lambda: {"/": {"total_gb": 500.0, "free_gb": 100.0}}})
        q.start()
        self.addCleanup(q.stop)

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = init.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_writes_the_file_and_never_overwrites_without_force(self):
        rc, out, _ = self.run_main()
        self.assertEqual(rc, 0)
        self.assertIn("test-host", out)
        with open(self.cfg, encoding="utf-8") as f:
            first = f.read()
        self.assertIn("[machines.test-host]", first)
        with open(self.cfg, "a", encoding="utf-8") as f:
            f.write("# my edit\n")
        rc, _, err = self.run_main()
        self.assertEqual(rc, 1)
        self.assertIn("--force", err)
        with open(self.cfg, encoding="utf-8") as f:
            self.assertIn("# my edit", f.read())

    def test_force_backs_up_the_old_file(self):
        self.run_main()
        with open(self.cfg, "a", encoding="utf-8") as f:
            f.write("# my edit\n")
        rc, out, _ = self.run_main("--force", "--name", "Renamed")
        self.assertEqual(rc, 0)
        baks = [n for n in os.listdir(os.path.dirname(self.cfg)) if ".bak-" in n]
        self.assertEqual(len(baks), 1)
        with open(os.path.join(os.path.dirname(self.cfg), baks[0]), encoding="utf-8") as f:
            self.assertIn("# my edit", f.read())
        with open(self.cfg, encoding="utf-8") as f:
            self.assertIn("[machines.renamed]", f.read())

    def test_print_writes_nothing(self):
        rc, out, _ = self.run_main("--print")
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("# Bouncer configuration"))
        self.assertFalse(os.path.exists(self.cfg))
        self.run_main()
        rc, out, _ = self.run_main("--print")                       # fine even when a config exists
        self.assertEqual(rc, 0)

    def test_path_option_and_target_resolution(self):
        other = os.path.join(self.tmp, "other.toml")
        self.assertEqual(self.run_main("--path", other)[0], 0)
        self.assertTrue(os.path.exists(other))
        self.assertEqual(init.target_path(), self.cfg)
        with mock.patch.dict(os.environ):
            os.environ.pop("BOUNCER_CONFIG")
            self.assertEqual(init.target_path(), os.path.join(self.tmp, "bouncer.toml"))

    def test_an_invalid_generated_config_is_refused(self):
        with mock.patch.object(init, "render_config", return_value="[machines.x]\ntype = 'nope'\n"):
            rc, _, err = self.run_main()
        self.assertEqual(rc, 1)
        self.assertIn("invalid", err)
        self.assertFalse(os.path.exists(self.cfg))

    def test_the_written_config_loads_with_the_core_loader(self):
        from bouncer import config
        self.run_main()
        cfg = config.load(self.cfg)
        self.assertEqual(cfg["local_machine"], "test-host")

    def test_two_force_runs_in_the_same_second_keep_distinct_backups(self):
        self.run_main("--name", "first")
        with open(self.cfg, "a", encoding="utf-8") as f:
            f.write("# v1\n")
        self.assertEqual(self.run_main("--force", "--name", "second")[0], 0)
        with open(self.cfg, "a", encoding="utf-8") as f:
            f.write("# v2\n")
        # Even if timestamps collide identically, collision suffix keeps both backups
        with mock.patch("datetime.datetime") as fake_dt:
            fake_dt.now.return_value.strftime.return_value = "20260101-120000000000"
            self.assertEqual(self.run_main("--force", "--name", "third")[0], 0)
            with open(self.cfg, "a", encoding="utf-8") as f:
                f.write("# v3\n")
            self.assertEqual(self.run_main("--force", "--name", "fourth")[0], 0)
        baks = sorted(n for n in os.listdir(os.path.dirname(self.cfg)) if ".bak-" in n)
        self.assertEqual(len(baks), 3, baks)
        bodies = []
        for b in baks:
            with open(os.path.join(os.path.dirname(self.cfg), b), encoding="utf-8") as f:
                bodies.append(f.read())
        self.assertTrue(any("# v1" in x for x in bodies))
        self.assertTrue(any("# v2" in x for x in bodies))
        self.assertTrue(any("# v3" in x for x in bodies))

    def test_refuses_to_overwrite_symlink_even_with_force(self):
        if os.name == "nt":
            self.skipTest("symlinks may require privilege on Windows")
        os.makedirs(os.path.dirname(self.cfg), exist_ok=True)
        real_target = os.path.join(self.tmp, "real.toml")
        with open(real_target, "w", encoding="utf-8") as f:
            f.write("# original target\n")
        os.symlink(real_target, self.cfg)
        rc, _, err = self.run_main("--force")
        self.assertEqual(rc, 1)
        self.assertIn("symlink", err)
        self.assertTrue(os.path.islink(self.cfg))
        with open(real_target, encoding="utf-8") as f:
            self.assertEqual(f.read(), "# original target\n")
        # Also refuse dangling symlink
        dangling = os.path.join(self.tmp, "dangling.toml")
        os.symlink(os.path.join(self.tmp, "nonexistent.toml"), dangling)
        rc, _, err = self.run_main("--path", dangling, "--force")
        self.assertEqual(rc, 1)
        self.assertIn("symlink", err)
        self.assertTrue(os.path.islink(dangling))


class TestRealProbes(unittest.TestCase):
    def test_probes_return_sane_types_on_this_machine(self):
        h = init.detect()
        self.assertGreaterEqual(h["cpus"], 1)
        self.assertIn(h["os"], ("linux", "macos", "windows"))
        self.assertTrue(h["ram_gb"] is None or h["ram_gb"] > 0.25)
        self.assertIsInstance(h["gpus"], list)
        init.render_config(h)                                        # never raises on whatever this machine reports


if __name__ == "__main__":
    unittest.main()
