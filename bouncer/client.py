"""Tiny HTTP client for the broker API (unix socket or 127.0.0.1 + token). Standard library only, cheap to import."""
from __future__ import annotations

import http.client
import json
import socket
import urllib.parse

from . import paths


class BrokerDown(Exception):
    def __init__(self, msg, refused=False):
        super().__init__(msg)
        self.refused = refused          # nobody is listening (no socket / ECONNREFUSED), as opposed to slow or broken


class ApiFailure(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


class _UnixConn(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        paths.verify_unix_socket(self._path)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def _conn(ep: paths.Endpoint, timeout):
    if ep.kind == "unix":
        return _UnixConn(ep.path, timeout)
    return http.client.HTTPConnection(ep.host, ep.port, timeout=timeout)


def call(method, path, body=None, timeout=30, endpoint: paths.Endpoint | None = None, query=None):
    ep = endpoint or paths.broker_endpoint()
    if not path.startswith("/"):
        path = "/v1/" + path
    if query:
        path += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
    headers = {}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    tok = ep.token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    c = _conn(ep, timeout)
    try:
        c.request(method, path, body=data, headers=headers)
        r = c.getresponse()
        raw = r.read()
        try:
            out = json.loads(raw or b"{}")
        except ValueError:
            out = {"error": raw[:200].decode("utf-8", "replace")}
    except (OSError, http.client.HTTPException) as e:
        refused = isinstance(e, (ConnectionRefusedError, FileNotFoundError)) and not isinstance(e, TimeoutError)
        raise BrokerDown(f"cannot reach bouncerd at {ep}: {e}", refused=refused) from None
    finally:
        c.close()
    if r.status >= 400:
        raise ApiFailure(r.status, out.get("error", f"HTTP {r.status}") if isinstance(out, dict) else f"HTTP {r.status}")
    return out


def get(path, query=None, **kw):
    return call("GET", path, query=query, **kw)


def post(path, body=None, **kw):
    return call("POST", path, body or {}, **kw)


def broker_up(timeout=1.0) -> bool:
    try:
        get("ping", timeout=timeout)
        return True
    except (BrokerDown, ApiFailure):
        return False
