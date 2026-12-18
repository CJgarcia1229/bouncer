from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest

from bouncer.node.limits import claude_limit, codex_limit, codex_usage, parse_claude_limit


class LimitTests(unittest.TestCase):
    def log(self, path, entries, stamp):
        path.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")
        os.utime(path, (stamp, stamp))

    def test_claude_final_result_only_and_named_zone(self):
        stamp = datetime(2026, 11, 15, 23, tzinfo=timezone.utc).timestamp()
        expected = datetime(2026, 11, 16, 4, tzinfo=timezone.utc).timestamp()
        message = "You've hit your 5-hour limit · resets 8pm (Pacific)"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lane.jsonl"
            self.log(path, [{"type": "result", "result": "ok", "is_error": False},
                            {"type": "tool_result", "result": message}], stamp)
            self.assertIsNone(claude_limit(path, 1))
            self.log(path, [{"type": "result", "result": message, "is_error": True}], stamp)
            self.assertEqual(claude_limit(path, None)["resets_at"], expected)

    def test_unknown_or_missing_reset(self):
        self.assertIsNone(parse_claude_limit("hit your limit resets 8pm", 1)["resets_at"])
        self.assertIsNone(parse_claude_limit("hit your weekly limit resets 8pm (Unrecognized)", 1)["resets_at"])
        self.assertEqual(parse_claude_limit("hit your limit", 1)["kind"], "unknown")
        self.assertIsNone(parse_claude_limit("ordinary failure", 1))

    def test_codex_terminal_errors(self):
        stamp = 1800000000
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lane.jsonl"
            error = {"type": "turn.failed", "error": {"message": "Usage limit reached. Try again in 3 days 4 hours 12 minutes."}}
            self.log(path, [error, {"type": "error", "message": "Reconnecting..."}], stamp)
            self.assertEqual(codex_limit(path)["resets_at"], stamp + 3 * 86400 + 4 * 3600 + 12 * 60)
            self.log(path, [error, {"type": "error", "message": "invalid argument"}], stamp)
            self.assertIsNone(codex_limit(path))
            self.log(path, [{"type": "error", "message": 'usage_limit reached: {"resets_at":1800000600}'}], stamp)
            self.assertEqual(codex_limit(path)["resets_at"], 1800000600)

    def test_rollouts_use_latest_observed_rates_and_clear_stale_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            sessions = Path(tmp)
            self.log(sessions / "rollout-b.jsonl", [{"type": "event_msg"}], 1000)
            self.log(sessions / "rollout-a.jsonl", [{"payload": {"rate_limits": {
                "primary": {"used_percent": 100, "resets_at": 1000},
                "secondary": {"used_percent": 99, "resets_at": 2000},
            }}}], 900)
            usage = codex_usage(1200, sessions)
            self.assertEqual(usage["primary_pct"], 0)
            self.assertEqual(usage["secondary_pct"], 99)
            self.assertEqual(usage["resets_at"], 2000)
