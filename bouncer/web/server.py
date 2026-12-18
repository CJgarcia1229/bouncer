"""The web server behind `bouncer web`.

* Serves the single-page app in ``static/`` on 127.0.0.1 only.
* Enforces a per-user local authentication boundary via a random token stored in ``<state>/web-auth-<port>.json``
  (mode 0600 on POSIX) and an ``HttpOnly; SameSite=Strict`` session cookie (or ``Authorization: Bearer`` /
  ``X-Bouncer-Auth`` header).
* Proxies ``/api/<route>`` to the broker's ``/v1/<route>`` through :mod:`bouncer.client`, so the browser never sees
  the unix socket or the broker token.
* Mutations (cancel, prio, hold, release) need authentication, ``[web] actions = true``, the per-process CSRF token
  that this server writes into ``index.html`` only for authenticated sessions, and a loopback ``Host``/``Origin``.

The data comes from a *source* object with ``get(route, query)`` and ``post(route, body)``; the broker is one source
(:class:`BrokerSource`), the synthetic demo in :mod:`bouncer.web.demo` is another.
"""
from __future__ import annotations

import hmac
import http.client
import http.server
import json
import os
import pathlib
import secrets
import socket
import sys
import threading
import urllib.parse

from .. import __version__, client, paths

STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
READ_ROUTES = frozenset({"ping", "status", "lease", "wait", "peaks", "stats", "events", "log", "metrics", "denials",
                         "eta"})
ACTION_ROUTES = frozenset({"cancel", "prio", "hold", "release"})
STATIC_FILES = {
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "favicon.svg": "image/svg+xml",
}
SESSION_COOKIE = "bouncer_session"
MAX_BODY = 64 * 1024
DOWN_HINT = "bouncerd isn't running. Start it with `bouncer service start` or `bouncer daemon`."

_SETTINGS_LOCK = threading.Lock()
_LAST_VALID_SETTINGS: dict[str, dict] = {}


# ---- settings --------------------------------------------------------------------------------------------------
def web_settings() -> dict:
    """[web] from the config file.

    * Missing config file -> defaults (``port = DEFAULT_WEB_PORT``, ``actions = True``).
    * Valid config file -> parsed values, remembered as the last valid settings for this path.
    * Existing but unreadable/corrupt config file -> retains the last valid settings for this path, or fails closed
      with ``actions = False`` if there is no prior valid setting.
    """
    cfg_path = paths.config_path()
    key = str(cfg_path)
    out = {"port": paths.DEFAULT_WEB_PORT, "actions": True}
    try:
        import tomllib
        with open(cfg_path, "rb") as f:
            raw = tomllib.load(f)
    except FileNotFoundError:
        return out
    except Exception:
        with _SETTINGS_LOCK:
            prev = _LAST_VALID_SETTINGS.get(key)
            if prev is not None:
                return dict(prev)
        return {"port": paths.DEFAULT_WEB_PORT, "actions": False}

    w = raw.get("web", {}) if isinstance(raw, dict) else {}
    if isinstance(w, dict):
        port = w.get("port")
        if isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536:
            out["port"] = port
        if isinstance(w.get("actions"), bool):
            out["actions"] = w["actions"]
    with _SETTINGS_LOCK:
        _LAST_VALID_SETTINGS[key] = dict(out)
    return out


# ---- per-user auth token file ----------------------------------------------------------------------------------
def auth_file_path(port: int) -> pathlib.Path:
    return paths.state_dir() / f"web-auth-{port}.json"


def write_auth_file(port: int, token: str, pid: int | None = None) -> pathlib.Path:
    """Write ``web-auth-<port>.json`` with mode 0600 on POSIX so only the owning user can read the login token."""
    path = auth_file_path(port)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"port": int(port), "pid": os.getpid() if pid is None else int(pid), "token": token},
                         separators=(",", ":"))
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if os.name != "nt" and hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if paths.IS_WINDOWS:
        paths._restrict_windows_acl(path)
    return path


def read_auth_file(port: int) -> dict | None:
    """Read ``web-auth-<port>.json`` if present and well-formed, else None."""
    try:
        data = json.loads(auth_file_path(port).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and isinstance(data.get("token"), str) and data["token"]:
        return data
    return None


def remove_auth_file(port: int, expected_token: str | None = None) -> None:
    """Best-effort cleanup of ``web-auth-<port>.json`` on shutdown without clobbering another instance."""
    path = auth_file_path(port)
    try:
        if expected_token is not None:
            cur = read_auth_file(port)
            if cur is None or not hmac.compare_digest(cur["token"].encode(), expected_token.encode()):
                return
        path.unlink(missing_ok=True)
    except OSError:
        pass


# ---- data source -----------------------------------------------------------------------------------------------
class BrokerSource:
    """The real broker, reached with bouncer.client (unix socket, or 127.0.0.1 + token)."""
    demo = False

    def get(self, route, query):
        timeout = 20
        if route == "wait":
            try:
                timeout = min(float(query.get("timeout", 25)), 55.0) + 10
            except ValueError:
                pass
        return client.get(route, query=query, timeout=timeout)

    def post(self, route, body):
        return client.post(route, body, timeout=20)


# ---- request handling ------------------------------------------------------------------------------------------
def _hostname(hostport: str) -> str:
    hostport = hostport.strip().lower()
    if hostport.startswith("["):
        return hostport[1:hostport.find("]")] if "]" in hostport else ""
    if hostport.count(":") > 1:                      # bare IPv6, no port
        return hostport
    return hostport.rsplit(":", 1)[0] if ":" in hostport else hostport


def _const_eq(a: str, b: str) -> bool:
    return bool(a and b) and hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "BouncerWeb"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # quiet by default; `bouncer web --verbose` turns the access log on
    def log_message(self, fmt, *args):
        if getattr(self.server, "verbose", False):
            sys.stderr.write("web: " + (fmt % args) + "\n")

    # -- plumbing
    def _send(self, code, body: bytes, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code, obj, extra=None):
        hdrs = {"Cache-Control": "no-store"}
        if extra:
            hdrs.update(extra)
        self._send(code, json.dumps(obj, separators=(",", ":")).encode(), "application/json; charset=utf-8", hdrs)

    def _error(self, code, msg, **extra):
        self._json(code, {"error": msg, **extra})

    def _cookie(self, name: str) -> str:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, sep, v = part.strip().partition("=")
            if sep and k.strip() == name:
                return v.strip().strip('"')
        return ""

    def _authed(self) -> bool:
        """True when the request carries a valid session cookie or auth token header."""
        if _const_eq(self._cookie(SESSION_COOKIE), self.server.session_secret):
            return True
        auth = (self.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            if _const_eq(auth[7:].strip(), self.server.auth_token):
                return True
        hdr = (self.headers.get("X-Bouncer-Auth") or "").strip()
        if hdr and _const_eq(hdr, self.server.auth_token):
            return True
        return False

    def _session_cookie_value(self) -> str:
        return f"{SESSION_COOKIE}={self.server.session_secret}; HttpOnly; SameSite=Strict; Path=/"

    def _loopback_ok(self) -> bool:
        """Block DNS rebinding (foreign Host) and cross-site requests (foreign Origin)."""
        if _hostname(self.headers.get("Host", "")) not in LOOPBACK_HOSTS:
            self._error(403, "bad Host header: this server only answers on 127.0.0.1")
            return False
        origin = self.headers.get("Origin")
        if origin is not None:
            u = urllib.parse.urlsplit(origin)
            if u.scheme != "http" or (u.hostname or "").lower() not in LOOPBACK_HOSTS or \
                    (u.port or 80) != self.server.server_address[1]:
                self._error(403, "bad Origin header")
                return False
        return True

    def _read_json_body(self) -> dict | None:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY:
            self._error(400, "bad body size")
            return None
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self._error(400, "body must be a JSON object")
            return None
        return body

    # -- verbs
    def do_HEAD(self):
        self.do_GET()

    def do_OPTIONS(self):
        self._error(405, "no CORS: use the app served by this server")

    def do_GET(self):
        if not self._loopback_ok():
            return
        u = urllib.parse.urlsplit(self.path)
        path = u.path
        if path == "/auth":
            return self._auth_get(u.query)
        if path.startswith("/api/"):
            return self._api_get(path[5:], u.query)
        if path in ("/", "/index.html"):
            return self._index()
        if path == "/healthz":
            return self._json(200, {"ok": True, "app": "bouncer-web", "demo": bool(self.server.source.demo),
                                    "version": __version__})
        name = path[len("/static/"):] if path.startswith("/static/") else path.lstrip("/")
        if path == "/favicon.ico":
            name = "favicon.svg"
        if name in STATIC_FILES:
            return self._static(name)
        self._error(404, "not found")

    def do_POST(self):
        if not self._loopback_ok():
            return
        path = urllib.parse.urlsplit(self.path).path
        if path == "/auth":
            return self._auth_post()
        if not path.startswith("/api/"):
            return self._error(404, "not found")
        if not self._authed():
            return self._error(401, "authentication required", auth_required=True)
        route = path[5:]
        if route not in ACTION_ROUTES:
            return self._error(405 if route in READ_ROUTES else 404,
                               f"{route!r} cannot be called from the web UI")
        if not web_settings()["actions"]:
            return self._error(403, "actions are disabled (set [web] actions = true in the config)")
        token = self.headers.get("X-Bouncer-CSRF", "")
        if not _const_eq(token, self.server.csrf):
            return self._error(403, "missing or wrong X-Bouncer-CSRF token: reload the page")
        body = self._read_json_body()
        if body is None:
            return
        try:
            clean = _clean_action(route, body)
        except ValueError as e:
            return self._error(400, str(e))
        self._proxy("post", route, clean)

    # -- auth
    def _auth_get(self, query):
        q = urllib.parse.parse_qs(query, keep_blank_values=False)
        tok = (q.get("token") or [""])[0].strip()
        if not _const_eq(tok, self.server.auth_token):
            return self._error(403, "invalid authentication token")
        self._send(303, b"", "text/plain; charset=utf-8", {
            "Location": "/",
            "Set-Cookie": self._session_cookie_value(),
            "Cache-Control": "no-store",
        })

    def _auth_post(self):
        body = self._read_json_body()
        if body is None:
            return
        tok = body.get("token")
        if not isinstance(tok, str) or not _const_eq(tok.strip(), self.server.auth_token):
            return self._error(403, "invalid authentication token")
        self._json(200, {"ok": True}, {"Set-Cookie": self._session_cookie_value()})

    # -- pieces
    def _api_get(self, route, query):
        if not self._authed():
            return self._error(401, "authentication required", auth_required=True)
        if route not in READ_ROUTES:
            return self._error(404 if route not in ACTION_ROUTES else 405, f"unknown or non-readable route {route!r}")
        q = {k: v[0] for k, v in urllib.parse.parse_qs(query, keep_blank_values=False).items()}
        self._proxy("get", route, q)

    def _proxy(self, how, route, arg):
        try:
            out = self.server.source.get(route, arg) if how == "get" else self.server.source.post(route, arg)
        except client.BrokerDown as e:
            return self._error(503, DOWN_HINT, broker_down=True, detail=str(e))
        except client.ApiFailure as e:
            return self._error(e.code if 400 <= e.code <= 599 else 502, str(e))
        except Exception as e:                       # a bug in a source must not kill the handler thread silently
            return self._error(500, f"{type(e).__name__}: {e}")
        self._json(200, out)

    def _index(self):
        try:
            html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        except OSError:
            return self._error(500, "index.html is missing from the installation")
        authed = self._authed()
        s = web_settings() if authed else {"actions": False}
        for k, v in {
            "{{CSRF}}": self.server.csrf if authed else "",
            "{{AUTH}}": "ok" if authed else "locked",
            "{{ACTIONS}}": "true" if (authed and s["actions"]) else "false",
            "{{MODE}}": "demo" if self.server.source.demo else "live",
            "{{VERSION}}": __version__,
        }.items():
            html = html.replace(k, v)
        self._send(200, html.encode(), "text/html; charset=utf-8", {"Cache-Control": "no-store"})

    def _static(self, name):
        p = STATIC_DIR / name
        try:
            st = p.stat()
            data = p.read_bytes()
        except OSError:
            return self._error(404, "not found")
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send(200, data, STATIC_FILES[name], {"Cache-Control": "no-cache", "ETag": etag})


def _clean_action(route, body) -> dict:
    """Keep only the fields each action takes, validate them strictly, and stamp actor = web."""
    def text(k, required=True, limit=500):
        v = body.get(k)
        if v is not None and not isinstance(v, str):
            raise ValueError(f"{k} must be a string")
        v = (v or "").strip()[:limit]
        if not v:
            if required:
                raise ValueError(f"{k} is required")
            return None
        return v

    def flag(k, default: bool) -> bool:
        if k not in body:
            return default
        v = body[k]
        if not isinstance(v, bool):
            raise ValueError(f"{k} must be a boolean")
        return v

    out = {"actor": "web"}
    if route == "cancel":
        out["ref"] = text("ref", limit=100)
        out["stop"] = flag("stop", False)
    elif route == "prio":
        out["ref"] = text("ref", limit=100)
        raw = body.get("prio")
        if isinstance(raw, bool):
            raise ValueError("prio must be an integer")
        if isinstance(raw, int):
            out["prio"] = raw
        elif isinstance(raw, str) and raw.strip():
            try:
                out["prio"] = int(raw.strip(), 10)
            except ValueError:
                raise ValueError("prio must be an integer") from None
        else:
            raise ValueError("prio must be an integer")
    elif route == "hold":
        out["machine"] = text("machine", limit=100)
        out["reason"] = text("reason")
        out["pause"] = 1 if flag("pause", True) else 0
    elif route == "release":
        out["machine"] = text("machine", limit=100)
    return out


# ---- server ----------------------------------------------------------------------------------------------------
class WebServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"            # on Windows SO_REUSEADDR lets another process steal the port

    def handle_error(self, request, client_address):
        """Browsers abort long-polls and tabs close mid-response: that is not worth a traceback."""
        if isinstance(sys.exc_info()[1], OSError):
            return
        if self.verbose:
            super().handle_error(request, client_address)

    def __init__(self, addr, source, csrf=None, verbose=False, auth_token=None, session_secret=None):
        self.source = source
        self.auth_token = auth_token or secrets.token_urlsafe(24)
        self.session_secret = session_secret or secrets.token_urlsafe(32)
        self.csrf = csrf or secrets.token_urlsafe(24)
        self.verbose = verbose
        self.address_family = socket.AF_INET6 if ":" in addr[0] else socket.AF_INET
        web_settings()                               # snapshot valid settings at startup for fail-closed fallback
        super().__init__(addr, Handler)


def make_server(host="127.0.0.1", port=0, source=None, csrf=None, verbose=False,
                auth_token=None, session_secret=None) -> WebServer:
    """Bind a server on a loopback address. Refuses anything else: Bouncer's GUI never listens on the network."""
    if host not in LOOPBACK_HOSTS:
        raise ValueError(f"refusing to bind {host!r}: the web UI only listens on 127.0.0.1")
    bind = "127.0.0.1" if host == "localhost" else host
    return WebServer((bind, port), source or BrokerSource(), csrf=csrf, verbose=verbose,
                     auth_token=auth_token, session_secret=session_secret)


def probe(port, timeout=0.6) -> dict | None:
    """Is a Bouncer web server answering on this port? Returns its /healthz JSON, else None."""
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            c.request("GET", "/healthz")
            r = c.getresponse()
            d = json.loads(r.read() or b"{}")
        finally:
            c.close()
        return d if isinstance(d, dict) and d.get("app") == "bouncer-web" else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
