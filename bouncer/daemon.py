"""Run the broker until interrupted by the service manager or the terminal."""
from __future__ import annotations

import argparse
import signal
import sys
import threading

from . import config, paths
from .api import make_server
from .broker import Broker


def main(argv=None):
    parser = argparse.ArgumentParser(prog="bouncer daemon", description="Run the Bouncer broker in the foreground.")
    parser.parse_args(argv)
    broker = None
    server = None
    worker = None
    old_handlers = {}
    flags = {"reload": False}
    changed = threading.Event()
    try:
        cfg, error, raw = config.startup_read()
        # Bind first so a competing service instance never starts a local node.
        endpoint = paths.broker_endpoint(cfg["broker"]["listen"])
        broker = Broker(cfg, config_error=error)
        server = make_server(broker, endpoint)

        def shutdown(_signum, _frame):
            broker.stop()
            changed.set()

        def reload_config(_signum, _frame):
            flags["reload"] = True
            changed.set()

        for name in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP"):
            signum = getattr(signal, name, None)
            if signum is not None:
                old_handlers[signum] = signal.signal(signum, reload_config if name == "SIGHUP" else shutdown)
        broker.startup()
        if raw is not None:
            config.save_last_good(raw)
        worker = threading.Thread(target=server.serve_forever, daemon=True, name="bouncer-http")
        worker.start()
        print(f"bouncerd listening at {endpoint}", file=sys.stderr, flush=True)
        if error:
            print(f"bouncerd using last-good config ({error})", file=sys.stderr, flush=True)
        while not broker.stop_evt.is_set() and worker.is_alive():
            changed.wait(1)
            changed.clear()
            if flags["reload"] and not broker.stop_evt.is_set():
                flags["reload"] = False
                result = broker.reload()
                if not result["ok"]:
                    print(result["config_error"], file=sys.stderr, flush=True)
        return 0
    except (config.ConfigError, OSError, ValueError) as exc:
        print(f"bouncerd: {exc}", file=sys.stderr)
        return 1
    finally:
        if broker is not None:
            broker.stop()
        if server is not None:
            if worker is not None:
                server.shutdown()
                worker.join()
            server.server_close()
        if broker is not None:
            broker.close()
            broker.db.close()
        for signum, old in old_handlers.items():
            signal.signal(signum, old)
