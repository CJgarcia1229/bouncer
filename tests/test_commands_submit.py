import unittest
from unittest import mock

from bouncer import commands

LEASE = {"id": "L0001", "name": "x", "state": "queued", "machine": "local"}


class SubmitShellArgsTest(unittest.TestCase):
    def submit(self, *argv):
        with mock.patch.object(commands.client, "post", return_value={"lease": LEASE}) as post, \
                mock.patch("builtins.print"):
            self.assertEqual(commands.cmd_submit(list(argv)), 0)
        return post.call_args[0][1]["launch"]

    def test_single_script_after_dashes(self):
        launch = self.submit("--type", "shell", "--name", "x", "--", "for i in 1 2; do echo $i; done")
        self.assertEqual(launch["script"], "for i in 1 2; do echo $i; done")

    def test_command_line_after_dashes_is_quoted(self):
        launch = self.submit("--type", "shell", "--name", "x", "--", "blender", "-b", "my scene.blend", "-a")
        self.assertEqual(launch["script"], "blender -b 'my scene.blend' -a")


class RenderStatusTest(unittest.TestCase):
    @staticmethod
    def _sample_status(*, load=(3.71924, 2.1, 1.0), codex=None):
        return {
            "now": 1_794_600_000.0,
            "timezone": "UTC",
            "machines": {
                "localbox": {
                    "reachable": True,
                    "note": None,
                    "mem": {"basis": "ram", "free_gb": 20.0, "reserved_gb": 4.0, "unmanaged_gb": 2.0, "cap_gb": 32.0},
                    "cpu": {"cap": 8, "reserved": 2, "load": list(load) if load is not None else None},
                    "holds": [],
                    "gpus": [],
                    "slots": {},
                    "disks": {},
                }
            },
            "lanes": {"claude": {"used": 0, "cap": 1}, "codex": {"used": 0, "cap": 2}},
            "usage": {"codex": codex} if codex is not None else {},
            "running": [],
            "queue": [],
            "recent": [],
        }

    def test_load_is_rounded_to_one_decimal_place(self):
        out = commands.render_status(self._sample_status(load=(3.71924, 2.1, 1.0)))
        self.assertIn("load 3.7", out)
        self.assertNotIn("3.71924", out)

    def test_unknown_codex_usage_never_prints_none_percent(self):
        out_both_none = commands.render_status(self._sample_status(codex={"primary_pct": None, "secondary_pct": None}))
        self.assertNotIn("None%", out_both_none)
        self.assertNotIn("Codex usage", out_both_none)

        out_partial = commands.render_status(self._sample_status(codex={"primary_pct": None, "secondary_pct": 45}))
        self.assertNotIn("None%", out_partial)
        self.assertIn("Codex usage · primary n/a, secondary 45%", out_partial)

        out_zero = commands.render_status(self._sample_status(codex={"primary_pct": 0, "secondary_pct": 100}))
        self.assertIn("Codex usage · primary 0%, secondary 100%", out_zero)


if __name__ == "__main__":
    unittest.main()
