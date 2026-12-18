import unittest

from bouncer.api import _downsample, _bool, ApiError


class DownsampleTest(unittest.TestCase):
    def test_short_range_untouched(self):
        s = [{"ts": i * 15.0, "machine": "a", "cpu_load": 1.0} for i in range(10)]
        self.assertEqual(_downsample(s, 1), (15, s))

    def test_week_is_bucketed_per_machine(self):
        s = [{"ts": i * 15.0, "machine": m, "cpu_load": float(i % 2), "gpu_util": [10, 20], "reachable": True}
             for i in range(40320) for m in ("a", "b")]
        interval, out = _downsample(s, 168)
        self.assertEqual(interval, 840)
        self.assertLessEqual(len([x for x in out if x["machine"] == "a"]), 721)
        self.assertAlmostEqual(out[0]["cpu_load"], 0.5)
        self.assertEqual(out[0]["gpu_util"], [10, 20])
        self.assertTrue(out[0]["reachable"])


class BoolTest(unittest.TestCase):
    def test_accepts_bool_and_01(self):
        self.assertTrue(_bool({"p": 1}, "p", False))
        self.assertFalse(_bool({"p": 0}, "p", True))
        self.assertTrue(_bool({}, "p", True))
        with self.assertRaises(ApiError):
            _bool({"p": "yes"}, "p", True)


if __name__ == "__main__":
    unittest.main()
