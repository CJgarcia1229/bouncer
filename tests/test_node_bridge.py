import io
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from bouncer import paths
from bouncer.platform import get_backend
from tests.test_platform_linux import eventually
from bouncer.node.bridge import bridge
from bouncer.node.server import NodeServer, connect, encode, read_message


class NodeBridgeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        addr = f"unix:{self.root / 'node.sock'}"
        if os.name == "nt":
            with socket.socket() as free:
                free.bind(("127.0.0.1", 0))
                addr = "tcp:127.0.0.1:" + str(free.getsockname()[1])
        env = patch.dict(os.environ, {"BOUNCER_HOME": tmp.name, "BOUNCER_CONFIG": str(self.root / "config.toml"),
                                      "BOUNCER_NODE_ENDPOINT": addr, "CODEX_HOME": str(self.root / "codex")})
        env.start()
        self.addCleanup(env.stop)
        self.endpoint = paths.node_endpoint()

    def test_down_bridge(self):
        output = io.BytesIO()
        messages = [{"t": "sync", "v": 2}, {"t": "log_tail", "rid": 3, "id": "L0001"}, {"t": "sync", "v": 2}]
        self.assertEqual(bridge(io.BytesIO(b"".join(map(encode, messages))), output, self.endpoint), 0)
        hello, state, tail, second = map(json.loads, output.getvalue().splitlines())
        self.assertEqual((hello["t"], hello["v"]), ("hello", 2))
        self.assertEqual(state, {"t": "state", "v": 2, "node_alive": False})
        self.assertEqual(second, state)
        self.assertEqual(tail, {"t": "log_tail", "rid": 3, "lines": None, "path": None})

    def test_bridge_stdio_and_status_over_real_daemon(self):
        server = NodeServer(endpoint=self.endpoint)
        thread = threading.Thread(target=server.serve, daemon=True)
        thread.start()
        try:
            self.assertTrue(server.ready.wait(5))
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(Path(self.endpoint.path).stat().st_mode), 0o600)
            result = subprocess.run([sys.executable, "-m", "bouncer", "node", "bridge"], input=encode(
                {"t": "sync", "v": 2, "broker_epoch": "live", "commands": []}), capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            hello, state, *_ = map(json.loads, result.stdout.splitlines())
            self.assertEqual(hello["t"], "hello")
            self.assertTrue(state["node_alive"])
            self.assertEqual(state["broker_epoch"], "live")
            result = subprocess.run([sys.executable, "-m", "bouncer", "node", "status", "--json"],
                                    capture_output=True, timeout=10, check=True)
            self.assertEqual(json.loads(result.stdout)["broker_epoch"], "live")
            with connect(self.endpoint) as first, connect(self.endpoint) as second:
                first.settimeout(3)
                second.settimeout(3)
                with first.makefile("rb") as old, second.makefile("rb") as new:
                    first.sendall(encode({"t": "ping", "rid": 1}))
                    self.assertEqual(read_message(old)["rid"], 1)
                    second.sendall(encode({"t": "ping", "rid": 2}))
                    self.assertEqual(read_message(new)["rid"], 2)
                    self.assertIsNone(read_message(old))
        finally:
            server.stop.set()
            thread.join(8)
        self.assertFalse(thread.is_alive())


    def test_restart_adopts_job_and_preserves_manual_hold(self):
        node_state = paths.node_dir()
        launched = []
        saved = node_state / "jobs" / "L0001.json"

        def daemon():
            proc = subprocess.Popen([sys.executable, "-m", "bouncer", "node", "serve"],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            launched.append(proc)
            eventually(lambda: request({"t": "status"}), timeout=12)
            return proc

        def request(message):
            try:
                with connect(self.endpoint) as client:
                    client.settimeout(3)
                    client.sendall(encode(message))
                    with client.makefile("rb") as stream:
                        return read_message(stream)
            except OSError:
                return None

        def sync(seq, op, *, manual=False, **fields):
            response = request({"t": "sync", "v": 2, "broker_epoch": "restart", "config": {"poll_s": .1},
                                "holds": {"manual": manual}, "commands": [
                                    {"seq": seq, "id": "L0001", "op": op, **fields}]})
            self.assertIsNotNone(response)
            self.assertEqual(response["acked_seq"], seq)
            return response["jobs"][0]

        def finish(proc):
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=8)

        try:
            first = daemon()
            script = ("import time\n"
                      "while True:\n"
                      " print('working', flush=True); time.sleep(.04)")
            job = sync(1, "launch", lease={"launch": {"type": "cmd", "argv": [sys.executable, "-c", script]}})
            self.assertEqual(job["state"], "running", job)
            log = Path(job["log"])
            eventually(lambda: log.exists() and log.stat().st_size > 10)
            saved_ref = json.loads(saved.read_text())["ref"]
            self.assertEqual(sync(2, "suspend", manual=True)["state"], "suspended")
            finish(first)
            daemon()
            state = request({"t": "status"})
            self.assertEqual(state["jobs"][0]["state"], "suspended")
            self.assertTrue(state["broker_holds"]["manual"])
            self.assertEqual(saved_ref["pid"], json.loads(saved.read_text())["ref"]["pid"])
            frozen = log.stat().st_size
            self.assertEqual(sync(3, "resume")["state"], "running")
            eventually(lambda: log.stat().st_size > frozen)
            self.assertEqual(sync(4, "stop")["state"], "exited")
        finally:
            for proc in launched:
                finish(proc)
            if saved.exists():
                ref = json.loads(saved.read_text()).get("ref")
                if ref:
                    get_backend().stop_ref(ref, grace_s=0)
