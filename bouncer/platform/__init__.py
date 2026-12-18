"""Platform backends. `get_backend()` picks the best one for this OS; BOUNCER_BACKEND=generic forces the fallback."""
from __future__ import annotations

import os

from .base import Backend, Job, SpawnSpec  # noqa: F401

_cached = None


def get_backend() -> Backend:
    global _cached
    if _cached is not None:
        return _cached
    forced = os.environ.get("BOUNCER_BACKEND")
    if forced == "generic":
        from .generic import GenericBackend
        _cached = GenericBackend()
        return _cached
    b = None
    try:
        if os.name == "nt":
            from .windows import WindowsBackend
            b = WindowsBackend()
        else:
            import sys
            if sys.platform == "darwin":
                from .macos import MacBackend
                b = MacBackend()
            else:
                from .linux import LinuxBackend
                b = LinuxBackend()
    except ImportError:
        b = None
    if b is None:
        from .generic import GenericBackend
        b = GenericBackend()
    _cached = b
    return b
