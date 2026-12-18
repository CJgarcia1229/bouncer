"""HTTP/JSON transport for the broker."""
from __future__ import annotations

import hmac
import http.server
import json
import math
import os
import socket
import socketserver
import stat
import urllib.parse

from . import __version__, paths
from .broker import ApiError

MAX_BODY = 16 * 1024 * 1024


def _int(query, key, default, low=0, high=None):
    value = int(query.get(key, default))
    return min(high, max(low, value)) if high is not None else max(low, value)


def _float(query, key, default, low=0, high=None):
    value = float(query.get(key, default))
    if not math.isfinite(value):
        raise ApiError(f"{key} must be finite")
    return min(high, max(low, value)) if high is not None else max(low, value)


def _actor(body):
    actor = body.get("actor", "broker")
    if not isinstance(actor, str) or not actor.strip():
        raise ApiError("actor must be a non-empty string")
    return actor


def _bool(body, key, default):
    value = body.get(key, default)
    if type(value) is int and value in (0, 1):      # JSON clients that send flags as 1/0
        return bool(value)
    if type(value) is not bool:
        raise ApiError(f"{key} must be a boolean")
    return value


MAX_POINTS = 720        # per machine per metrics response: enough for any chart width


def _downsample(samples, hours):
    """-> (interval_s, samples). Long ranges are averaged into buckets so a response stays ~MAX_POINTS per machine."""
    per_machine = {}
    for smp in samples:
        per_machine[smp.get("machine")] = per_machine.get(smp.get("machine"), 0) + 1
    bucket = max(15.0, hours * 3600.0 / MAX_POINTS)
    if bucket <= 15.0 or max(per_machine.values(), default=0) <= MAX_POINTS:
        return 15, samples
    groups = {}
    for smp in samples:
        key = (smp.get("machine"), int((smp.get("ts") or 0) // bucket))
        groups.setdefault(key, []).append(smp)
    out = []
    for (machine, idx), items in groups.items():
        merged = dict(items[-1])
        merged["ts"] = idx * bucket
        for field, value in items[-1].items():
            if field in ("ts", "machine"):
                continue
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                vals = [i[field] for i in items if isinstance(i.get(field), (int, float)) and not isinstance(i.get(field), bool)]
                merged[field] = round(sum(vals) / len(vals), 3) if vals else value
            elif isinstance(value, list) and value and all(isinstance(v, (int, float)) for v in value):
                cols = [i[field] for i in items if isinstance(i.get(field), list) and len(i[field]) == len(value)]
                merged[field] = [round(sum(c[k] for c in cols) / len(cols), 3) for k in range(len(value))]
            elif isinstance(value, bool):
                merged[field] = all(bool(i.get(field)) for i in items)
        out.append(merged)
    out.sort(key=lambda x: (x["ts"], x.get("machine") or ""))
    return int(bucket), out


def route(broker, method, path, q, body):
    if not path.startswith("/v1/"):
        raise ApiError(f"no route {method} {path}", 404)
    endpoint = path[4:]
    b = broker
    if method == "GET":
        if endpoint == "ping":
            return {"ok": True, "version": __version__}
        if endpoint == "status":
            return b.status()
        if endpoint == "lease":
            return b.show(q["ref"], _int(q, "n", 30, 0, 1000), _int(q, "log", 0, 0, 1000))
        if endpoint == "wait":
            return b.wait_for(q.get("ref"), q.get("until", "done"), _float(q, "timeout", 25, 0, 55),
                              ver=int(q["ver"]) if "ver" in q else None)
        if endpoint == "peaks":
            return dict(peaks=b.peaks(), samples={k: b.db.peak_samples(k, 10) for k in b.db.peak_kinds()},
                        learned=b.peaks_detail())
        if endpoint == "stats":
            hours = _float(q, "hours", 24, 1, 2160)
            return dict(b.db.stats_summary(b.now() - hours * 3600), hours=hours)
        if endpoint in ("events", "log"):
            n = _int(q, "n", 100, 1, 1000)
            lease = q.get("lease")
            if lease:
                l = b.db.get(lease)
                if l:
                    lease = l["id"]
            filters = {key: q.get(key) for key in ("machine", "kind", "actor", "q")}
            events = b.db.events(n + 1, lease, before=int(q["before"]) if "before" in q else None, **filters)
            if endpoint == "log":
                return {"events": events[-n:]}
            return {"events": events[-n:], "next_before": events[1]["id"] if len(events) > n else None}
        if endpoint == "metrics":
            hours = _float(q, "hours", 6, 0, 168)
            interval, samples = _downsample(b.db.samples(b.now() - hours * 3600, q.get("machine")), hours)
            return {"interval_s": interval, "samples": samples}
        if endpoint == "denials":
            return {"denials": b.denials(_int(q, "n", 100, 0, 1000))}
        if endpoint == "heartbeat":
            return b.heartbeat(q["id"], measured_gb=float(q["m"]) if "m" in q else None,
                               wait=_float(q, "wait", 0, 0, 25))
        if endpoint == "eta":
            return b.eta(json.loads(q.get("spec", "{}")))
    elif method == "POST":
        actor = _actor(body)
        if endpoint == "submit":
            return {"lease": b.submit(body)}
        if endpoint == "batch":
            leases = body.get("leases")
            if isinstance(leases, list):
                leases = [dict(item, actor=item.get("actor", actor)) if isinstance(item, dict) else item for item in leases]
            return {"leases": b.submit_batch(leases)}
        if endpoint == "cancel":
            return {"lease": b.cancel(body["ref"], _bool(body, "stop", False), actor)}
        if endpoint == "prio":
            return {"lease": b.set_prio(body["ref"], body["prio"], actor)}
        if endpoint == "hold":
            return {"holds": b.hold(body["machine"], body.get("reason"), _bool(body, "pause", True), actor)}
        if endpoint == "release":
            return {"holds": b.release(body["machine"], actor)}
        if endpoint == "heartbeat":
            return b.heartbeat(body["id"], body.get("measured_gb"), body.get("peak_gb"), body.get("ref"),
                               ctl_seq=body.get("ctl_seq"))
        if endpoint == "started":
            return {"lease": b.started(body["id"], body.get("ref"), actor)}
        if endpoint == "finish":
            return {"lease": b.finish(body["id"], body["exit_code"], body.get("peak_gb"), actor, body.get("attempt"))}
        if endpoint == "reload":
            return b.reload(actor)
    raise ApiError(f"no route {method} {path}", 404)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        self.request.settimeout(60)
        super().setup()

    def log_message(self, _format, *_args):
        pass

    def _run(self):
        try:
            token = self.server.token
            auth = self.headers.get("Authorization", "").encode("utf-8")
            if token is not None and not hmac.compare_digest(auth, b"Bearer " + token):
                self.close_connection = True
                raise ApiError("invalid or missing bearer token", 401)
            url = urllib.parse.urlsplit(self.path)
            query = dict(urllib.parse.parse_qsl(url.query, keep_blank_values=True, max_num_fields=64))
            body = {}
            if self.command == "POST":
                length = int(self.headers.get("Content-Length", 0))
                if length < 0 or length > MAX_BODY or self.headers.get("Transfer-Encoding"):
                    self.close_connection = True
                    raise ApiError("invalid request body length")
                body = json.loads(self.rfile.read(length)) if length else {}
                if not isinstance(body, dict):
                    raise ApiError("request body must be a JSON object")
            result = route(self.server.broker, self.command, url.path, query, body)
            status = 200
            raw = json.dumps(result, allow_nan=False, ensure_ascii=False).encode("utf-8")
        except ApiError as exc:
            status, raw = exc.code, json.dumps({"error": str(exc)}).encode()
        except KeyError as exc:
            status, raw = 400, json.dumps({"error": f"missing field {exc.args[0]!r}"}).encode()
        except (TypeError, ValueError, OverflowError) as exc:
            status, raw = 400, json.dumps({"error": str(exc)}).encode()
        except (ConnectionError, TimeoutError):
            return
        except Exception as exc:
            self.server.broker.note_error("API request", exc)
            status, raw = 500, b'{"error":"internal broker error"}'
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)
        except (ConnectionError, TimeoutError):
            pass

    do_GET = _run
    do_POST = _run


class TcpServer(http.server.ThreadingHTTPServer):
    token = None
    daemon_threads = True


if not paths.IS_WINDOWS and hasattr(socketserver, "UnixStreamServer"):
    class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        token = None
        server_name = "localhost"
        server_port = 0
        inode = None

        def server_close(self):
            super().server_close()
            if self.inode is not None:
                try:
                    st = os.lstat(self.server_address)
                    if (st.st_dev, st.st_ino) == self.inode:
                        os.unlink(self.server_address)
                except FileNotFoundError:
                    pass
else:
    UnixServer = None


def make_server(broker, endpoint=None):
    ep = endpoint or paths.broker_endpoint(broker.cfg["broker"]["listen"])
    if ep.kind == "tcp":
        if ep.host != "127.0.0.1":
            raise ValueError("broker TCP endpoints must use 127.0.0.1")
        server = TcpServer((ep.host, ep.port), Handler)
        try:
            server.token = paths.ensure_token(ep.token_path).encode()
        except BaseException:
            server.server_close()
            raise
    elif UnixServer is not None:
        if os.path.lexists(ep.path):
            st = os.lstat(ep.path)
            if not stat.S_ISSOCK(st.st_mode):
                raise OSError(f"broker endpoint already exists and is not a socket: {ep.path}")
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(ep.path)
                except ConnectionRefusedError:
                    current = os.lstat(ep.path)
                    if (st.st_dev, st.st_ino) != (current.st_dev, current.st_ino):
                        raise OSError(f"broker endpoint changed: {ep.path}") from None
                    os.unlink(ep.path)
                else:
                    raise OSError(f"broker is already running at {ep.path}")
        server = UnixServer(ep.path, Handler)
        try:
            st = os.lstat(ep.path)
            server.inode = (st.st_dev, st.st_ino)
            os.chmod(ep.path, 0o600)
        except BaseException:
            server.server_close()
            raise
    else:
        raise ValueError("Unix sockets are unavailable on this OS")
    server.broker = broker
    return server
