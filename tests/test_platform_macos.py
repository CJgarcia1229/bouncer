import sys
import unittest

from bouncer.platform.macos import MacBackend
from tests.test_platform_linux import exercise_backend


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class MacTests(unittest.TestCase):
    def test_lifecycle(self):
        exercise_backend(self, MacBackend(), MacBackend())
