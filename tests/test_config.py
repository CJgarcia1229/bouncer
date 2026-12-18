import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bouncer import config, paths


class Configuration(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "example.toml"
        self.enterContext(patch.dict(os.environ, {"BOUNCER_HOME": str(self.root), "BOUNCER_CONFIG": str(self.path)}))

    def write(self, text):
        self.path.write_text(text, encoding="utf-8")

    def test_annotated_reference_loads(self):
        cfg = config.load(Path(__file__).resolve().parents[1] / "examples" / "bouncer.toml")
        self.assertEqual(cfg["local_machine"], "workstation")
        self.assertTrue(cfg["integrations"]["t3"]["notify"])

    def test_local_alias_percent_cpu_and_defaults(self):
        self.write('[machines.desktop]\ntype="local"\ncpu="75%"\n[kinds.custom]\nmachine="local"\n')
        cfg = config.load(self.path)
        self.assertEqual(config.resolve_machine(cfg, cfg["kinds"]["custom"]["machine"]), "desktop")
        self.assertEqual(config.cpu_cap(cfg["machines"]["desktop"]["cpu"], 12), 9)
        self.assertEqual(config.cpu_cap("75%", None), 0)
        self.assertEqual(cfg["machines"]["desktop"]["gpus"], "auto")
        self.assertEqual(cfg["sync"]["node_stale_s"], 60)

    def test_config_rejections_name_exact_fields(self):
        cases = [
            ('[machines.a]\ntype="local"\n[machines.b]\ntype="local"\n', "exactly one machine"),
            ('[machines.a]\ntype="ssh"\n', r"\[machines.a\] host"),
            ('[machines.a]\ntype="local"\ncpu="101%"\n', r"\[machines.a\] cpu"),
            ('[kinds.custom]\ncpu=1\ncpu_min=2\n', r"\[kinds.custom\] cpu_min"),
            ('[kinds.custom]\nmachine="missing"\n', "unknown machine 'missing'"),
            ('[windows.test]\nstart="25:00"\nend="06:00"\n', r"\[windows.test\] start must be HH:MM"),
            ('[broker]\nlisten="tcp:0.0.0.0:4000"\n', "refusing non-loopback endpoint"),
        ]
        for text, message in cases:
            with self.subTest(text=text):
                self.write(text)
                with self.assertRaisesRegex(config.ConfigError, message):
                    config.load()

    def test_invalid_file_uses_last_good_without_overwriting_it(self):
        self.write('[machines.desktop]\ntype="local"\n')
        good, error = config.load_startup()
        self.assertIsNone(error)
        self.write('[invalid')
        with self.assertRaises(config.ConfigError):
            config.load()
        recovered, error = config.load_startup()
        self.assertEqual(recovered, good)
        self.assertIn(str(self.path), error)
        self.assertTrue(config.last_good_path().read_text().startswith("[machines.desktop]"))

    def test_invalid_first_start_fails_with_current_file_error(self):
        self.write('[invalid')
        with self.assertRaisesRegex(config.ConfigError, "example.toml"):
            config.load_startup()

    def test_clients_keep_last_accepted_endpoint_after_bad_edit(self):
        self.enterContext(patch.dict(os.environ, {"BOUNCER_ENDPOINT": ""}))
        self.write('[broker]\nlisten="tcp:127.0.0.1:50001"\n')
        config.load_startup()
        self.write('[broker]\nlisten="tcp:127.0.0.1:50002"\n')
        self.assertEqual(paths.broker_endpoint().port, 50001)
        self.assertEqual(paths.broker_endpoint(config.load()["broker"]["listen"]).port, 50002)
        self.write('[invalid')
        self.assertEqual(paths.broker_endpoint().port, 50001)
