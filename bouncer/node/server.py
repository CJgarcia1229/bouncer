"""Local socket server for a resident node process."""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
import hmac
import json
import os
from pathlib import Path
import socket
import stat
import threading
import time

from bouncer import __version__, paths

from .executor import NodeRuntime, instance_lock

MAX_LINE = 16 * 1024 * 1024


def read_message(stream):
    line = stream.readline(MAX_LINE + 1)
    if not line:
        return None
    if len(line) > MAX_LINE or not line.endswith(b"\n"):
        raise ValueError("invalid JSON line framing")
    value = json.loads(line.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return value


def encode(message):
    raw = json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8") + b"\n"
    if len(raw) > MAX_LINE:
        raise ValueError("JSON line exceeds protocol limit")
    return raw


def hello():
    import sys
    machine = "windows" if os.name == "nt" else ("macos" if sys.platform == "darwin" else "linux")
    return {"t": "hello", "v": 2, "node_version": __version__, "os": machine,
            "hostname_hash": hashlib.sha256(socket.gethostname().encode()).hexdigest()}


def _address(endpoint):
    if endpoint.kind == "unix":
        return socket.AF_UNIX, endpoint.path
    family = socket.AF_INET6 if ":" in endpoint.host else socket.AF_INET
    return family, (endpoint.host, endpoint.port)


def connect(endpoint):
    family, address = _address(endpoint)
    if endpoint.kind == "unix":
        paths.verify_unix_socket(address)
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.settimeout(3)
        sock.connect(address)
        if endpoint.kind == "tcp":
            token = endpoint.token()
            if not token:
                raise OSError("node token is unavailable")
            sock.sendall(encode({"t": "auth", "token": token}))
        sock.settimeout(None)
        return sock
    except BaseException:
        sock.close()
        raise


def shutdown(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


class NodeServer:
    def __init__(self, root=None, endpoint=None, runtime=None):
        self.root = Path(root) if root is not None else paths.node_dir()
        self.endpoint = endpoint if endpoint is not None else paths.node_endpoint()
        self.runtime = runtime if runtime is not None else NodeRuntime(self.root)
        self.stop = threading.Event()
        self.changed = threading.Event()
        self.ready = threading.Event()
        self.lock = threading.Lock()
        self.dispatch = threading.Lock()
        self.client = None
        self.clients = set()
        self.last_accept = time.monotonic()
        self.handling_since = None
        self.runtime.on_change(self.changed.set)

    def _activate(self, client):
        with self.lock:
            prior = self.client
            self.client = client
        if prior is not None and prior is not client:
            shutdown(prior)

    def _client_loop(self, client, token):
        try:
            with client.makefile("rb") as stream:
                client.settimeout(5)
                request = read_message(stream)
                if token is not None:
                    if request is None or request.get("t") != "auth":
                        return
                    supplied = request.get("token")
                    if not isinstance(supplied, str) or not hmac.compare_digest(supplied.encode(), token.encode()):
                        return
                    request = read_message(stream)
                if request is None:
                    return
                if request.get("t") == "status":
                    client.sendall(encode(self.runtime.exchange({"t": "sync"})))
                    return
                if request.get("t") not in {"attach", "sync", "ping", "log_tail"}:
                    return
                client.settimeout(None)
                if request.get("t") == "attach":
                    self._activate(client)
                    request = read_message(stream)
                else:
                    with self.dispatch:
                        self._activate(client)
                        self.handling_since = time.monotonic()
                        try:
                            response = self._response(request)
                            if response is not None:
                                client.sendall(encode(response))
                        finally:
                            self.handling_since = None
                    request = read_message(stream)
                while request is not None and not self.stop.is_set():
                    with self.dispatch:
                        with self.lock:
                            if client is not self.client:
                                break
                        self.handling_since = time.monotonic()
                        try:
                            response = self._response(request)
                            if response is not None:
                                client.sendall(encode(response))
                        finally:
                            self.handling_since = None
                    request = read_message(stream)
        except (OSError, ValueError, TypeError, RuntimeError):
            pass
        finally:
            with self.lock:
                if self.client is client:
                    self.client = None
                self.clients.discard(client)
            shutdown(client)

    def _response(self, request):
        kind = request.get("t")
        if kind == "sync":
            return self.runtime.exchange(request)
        if kind == "log_tail":
            return {"t": "log_tail", "rid": request.get("rid"),
                    **self.runtime.log_tail(request.get("id"), request.get("lines", 200))}
        if kind == "ping":
            return {"t": "pong", "rid": request.get("rid")}
        return None

    def _push(self):
        while not self.stop.is_set():
            if not self.changed.wait(.5):
                continue
            self.changed.clear()
            with self.dispatch:
                with self.lock:
                    client = self.client
                if client is None:
                    continue
                self.handling_since = time.monotonic()
                try:
                    client.sendall(encode(self.runtime.exchange({"t": "sync"})))
                except (OSError, ValueError):
                    shutdown(client)
                finally:
                    self.handling_since = None

    def _watchdog(self):
        while not self.stop.wait(2):
            now = time.monotonic()
            stalled = now - min(self.last_accept, self.runtime.last_tick, self.handling_since or now)
            if stalled > 60:
                # The service manager starts a new daemon. The job containers have their own lifetime.
                os._exit(1)

    def serve(self):
        family, address = _address(self.endpoint)
        extra_lock = nullcontext() if self.runtime.root == self.root.resolve() else instance_lock(self.root)
        with extra_lock:
            self.runtime.acquire_lock()
            unix = self.endpoint.kind == "unix"
            path = Path(address) if unix else None
            bound = False
            try:
                with socket.socket(family, socket.SOCK_STREAM) as listener:
                    token = paths.ensure_token(self.endpoint.token_path) if self.endpoint.kind == "tcp" else None
                    if unix:
                        if os.path.lexists(address):
                            st = os.lstat(address)
                            if not stat.S_ISSOCK(st.st_mode) or (os.name != "nt" and st.st_uid != os.getuid()):
                                raise OSError(f"node socket path is not a user-owned socket: {path}")
                            try:
                                with connect(self.endpoint):
                                    raise RuntimeError("node socket already has a listener")
                            except ConnectionRefusedError:
                                path.unlink()
                    listener.bind(address)
                    bound = True
                    if unix:
                        path.chmod(0o600)
                    listener.listen(8)
                    listener.settimeout(.25)
                    self.runtime.start()
                    self.last_accept = time.monotonic()
                    threading.Thread(target=self._push, daemon=True, name="bouncer-node-push").start()
                    threading.Thread(target=self._watchdog, daemon=True, name="bouncer-node-watchdog").start()
                    self.ready.set()
                    while not self.stop.is_set():
                        self.last_accept = time.monotonic()
                        try:
                            client, _ = listener.accept()
                        except socket.timeout:
                            continue
                        with self.lock:
                            self.clients.add(client)
                        threading.Thread(target=self._client_loop, args=(client, token),
                                         daemon=True, name="bouncer-node-client").start()
            finally:
                self.stop.set()
                self.changed.set()
                with self.lock:
                    clients = tuple(self.clients)
                for client in clients:
                    shutdown(client)
                self.runtime.close()
                if unix and bound:
                    path.unlink(missing_ok=True)
