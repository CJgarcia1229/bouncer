"""In-memory node runtime and a subprocess-shaped JSON-lines transport."""
import copy
import json
import queue
import threading
import time


class FakeNode:
    def __init__(self, root=None, backend=None, now_fn=time.time, os_name="linux"):
        self.now = now_fn
        self.os = os_name
        self.epoch = None
        self.acked = 0
        self.boot = self.now() - 100
        self.jobs = {}
        self.logs = {}
        self.commands = []
        self.callbacks = []
        self.holds = {"manual": False, "reason": None}
        self.occupancy = {}
        self.gpus = []
        self.pause_trigger = {}
        self.errors = []
        self.stop_fails = False
        self.alive = True

    def start(self):
        pass

    def close(self):
        pass

    def on_change(self, callback):
        self.callbacks.append(callback)

    def push(self):
        for callback in self.callbacks:
            callback()

    def state(self):
        return copy.deepcopy({
            "t": "state", "v": 2, "node_version": "test", "node_alive": self.alive, "os": self.os,
            "broker_epoch": self.epoch, "now": self.now(), "boot_time": self.boot, "acked_seq": self.acked,
            "mem": {"basis": "ram", "known": True, "used_gb": 5, "total_gb": 48, "limit_gb": 48, "free_gb": 43},
            "cpu": {"count": 8, "load": [1, 1, 1], "util_pct": 12}, "psi": None,
            "disks": {"/": 100, "/scratch": 100, "C:": 100, "D:": 100}, "gpus": self.gpus,
            "jobs": list(self.jobs.values()), "pause_trigger": self.pause_trigger, "occupancy": self.occupancy,
            "broker_holds": self.holds, "unmanaged_top": [], "meas": {}, "errors": self.errors,
        })

    def exchange(self, request):
        assert request["t"] == "sync" and request["v"] == 2
        if self.epoch != request["broker_epoch"]:
            self.epoch = request["broker_epoch"]
            self.acked = 0
        self.holds = dict(request["holds"])
        for cmd in request["commands"]:
            if cmd["seq"] <= self.acked:
                continue
            self.acked = cmd["seq"]
            self.commands.append(cmd)
            lid, op = cmd["id"], cmd["op"]
            if op == "launch":
                lease = cmd["lease"]
                self.jobs[lid] = dict(id=lid, name=lease["name"], state="running", attempt=lease["attempt"],
                                      started=self.now(), measured_gb=1, peak_gb=2, pids=[101], leftover_pids=[])
                self.logs[lid] = ["starting job", "output"]
            elif op == "forget":
                self.jobs.pop(lid, None)
            elif op in ("resume", "relaunch_resume"):
                self.jobs[lid].update(state="running")
            elif op == "suspend":
                self.jobs[lid].update(state="suspended", held_manual=self.holds["manual"])
            elif op == "stop" and lid in self.jobs:
                if self.stop_fails:
                    self.errors = [f"{lid}: stop failed: fixture"]
                else:
                    self.finish(lid, 143, push=False)
        return self.state()

    def finish(self, lid, code=0, *, leftovers=None, push=True):
        self.jobs[lid].update(state="exited", ended=self.now(), exit_code=code, measured_gb=0,
                              pids=[], leftover_pids=leftovers or [])
        if push:
            self.push()

    def log_tail(self, lid, lines):
        return {"lines": self.logs[lid][-lines:] if lid in self.logs else None,
                "path": f"logs/{lid}.log" if lid in self.logs else None}


class FakeStream:
    def __init__(self, node):
        self.node = node
        self.incoming = queue.Queue()
        self.stdin = self.stdout = self
        self._closed = threading.Event()
        self.sent = []
        self.frame({"t": "hello", "v": 2, "node_version": "test", "os": node.os})
        self.node.on_change(lambda: self.frame(self.node.state()))

    def frame(self, data):
        self.incoming.put((json.dumps(data) + "\n").encode())

    def readline(self, _limit=-1):
        return self.incoming.get()

    def write(self, line):
        msg = json.loads(line)
        self.sent.append(msg)
        if msg["t"] == "sync":
            self.frame(self.node.exchange(msg))
        elif msg["t"] == "log_tail":
            self.frame(dict(self.node.log_tail(msg["id"], msg["lines"]), t="log_tail", rid=msg["rid"]))
        elif msg["t"] == "ping":
            self.frame({"t": "pong", "rid": msg["rid"]})
        return len(line)

    def flush(self):
        pass

    def poll(self):
        return 0 if self._closed.is_set() else None

    def wait(self, timeout=None):
        if not self._closed.wait(timeout):
            raise TimeoutError("fixture stream did not close")

    def close(self):
        if not self._closed.is_set():
            self._closed.set()
            self.incoming.put(b"")

    terminate = kill = close
