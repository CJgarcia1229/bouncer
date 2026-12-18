"""sqlite ledger (WAL). One connection guarded by an RLock; JSON columns for structured fields."""
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager



JSON_COLS = {"res", "after", "launch", "container_ref"}
ID_ORDER_ASC = "CAST(SUBSTR(id, 2) AS INTEGER) ASC, id ASC"
ID_ORDER_DESC = "CAST(SUBSTR(id, 2) AS INTEGER) DESC, id DESC"

SCHEMA = """
CREATE TABLE IF NOT EXISTS leases (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, owner TEXT, machine TEXT NOT NULL, kind TEXT, prio INTEGER NOT NULL,
  state TEXT NOT NULL, res TEXT, est_min REAL, after TEXT, not_before REAL, give_up_at REAL, launch TEXT,
  pause TEXT DEFAULT 'suspend', on_limit TEXT DEFAULT 'resume',
  created_at REAL, queued_at REAL, granted_at REAL, started_at REAL, ended_at REAL, paused_at REAL,
  exit_code INTEGER, reason TEXT, wait_reason TEXT, peak_gb REAL, measured_gb REAL, heartbeat_at REAL,
  log TEXT, session_id TEXT, ctl TEXT, ctl_seq INTEGER DEFAULT 0, op TEXT, note TEXT, forgotten INTEGER DEFAULT 0,
  stop_requested INTEGER DEFAULT 0, stop_at REAL, stop_first_at REAL, stop_final TEXT, stop_error TEXT, stop_tries INTEGER DEFAULT 0,
  silent INTEGER DEFAULT 0, ctl_at REAL, peak_cache_gb REAL, idem TEXT,
  sig TEXT, mem_exact INTEGER DEFAULT 0, waited_s REAL, wait_cause TEXT, gpu_assigned TEXT, cpu_alloc REAL,
  mem_from_default INTEGER DEFAULT 0, est_from_default INTEGER DEFAULT 0,
  mem_soft INTEGER DEFAULT 0, retries_left INTEGER DEFAULT 0, retry_count INTEGER DEFAULT 0,
  actor TEXT, t3_thread TEXT, t3_cli TEXT, notify TEXT DEFAULT 'none', notified INTEGER DEFAULT 0,
  eta REAL, container_ref TEXT, attempt INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS leases_state ON leases(state);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, lease TEXT, machine TEXT, kind TEXT, actor TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS holds (machine TEXT PRIMARY KEY, reason TEXT, pause INTEGER, set_at REAL);
CREATE TABLE IF NOT EXISTS peaks (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, peak_gb REAL, lease TEXT, ts REAL,
  machine TEXT, sig TEXT, dur_s REAL);
CREATE TABLE IF NOT EXISTS cmds (seq INTEGER, machine TEXT, lease TEXT, payload TEXT, ts REAL, PRIMARY KEY (machine, seq));
CREATE INDEX IF NOT EXISTS events_lease_id ON events(lease, id);
CREATE INDEX IF NOT EXISTS peaks_kind_id ON peaks(kind, id);
CREATE INDEX IF NOT EXISTS peaks_mks_id ON peaks(machine, kind, sig, id);
CREATE INDEX IF NOT EXISTS cmds_machine_seq ON cmds(machine, seq);
CREATE TABLE IF NOT EXISTS node_seqs (machine TEXT PRIMARY KEY, issued INTEGER NOT NULL, acked INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS samples (ts INTEGER, machine TEXT, payload TEXT NOT NULL, PRIMARY KEY (ts, machine));
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""


class DB:
    def __init__(self, path):
        self.lock = threading.RLock()
        self._path = str(path)
        self._is_file = self._path != ":memory:" and not self._path.startswith("file:")
        if self._is_file and os.name != "nt":
            parent = os.path.dirname(os.path.abspath(self._path))
            if parent:
                os.makedirs(parent, mode=0o700, exist_ok=True)
            if not os.path.exists(self._path):
                fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
                os.close(fd)
            self._chmod_files()
        self.c = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.execute("PRAGMA synchronous=NORMAL")
        self.c.executescript(SCHEMA)
        self._chmod_files()

    def _chmod_files(self):
        if not self._is_file or os.name == "nt":
            return
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(self._path + suffix, 0o600)
            except OSError:
                pass
    @contextmanager
    def transaction(self):
        with self.lock:
            if self.c.in_transaction:
                yield
                return
            self.c.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.c.execute("COMMIT")
            except BaseException:
                if self.c.in_transaction:
                    self.c.execute("ROLLBACK")
                raise

    # ---- helpers
    @staticmethod
    def _row(r):
        if r is None:
            return None
        d = dict(r)
        for k in JSON_COLS:
            if d.get(k) is not None:
                d[k] = json.loads(d[k])
        return d

    def q(self, sql, *a):
        with self.lock:
            return self.c.execute(sql, a).fetchall()

    def x(self, sql, *a):
        with self.lock:
            return self.c.execute(sql, a)

    # ---- kv
    def kv_get(self, k, default=None):
        r = self.q("SELECT v FROM kv WHERE k=?", k)
        return json.loads(r[0][0]) if r else default

    def kv_set(self, k, v):
        self.x("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", k, json.dumps(v))

    # ---- events
    def event(self, lease, kind, msg, now=None, *, machine=None, actor="broker"):
        if machine is None and lease:
            rows = self.q("SELECT machine FROM leases WHERE id=?", lease)
            machine = rows[0][0] if rows else None
        self.x("INSERT INTO events(ts,lease,machine,kind,actor,msg) VALUES(?,?,?,?,?,?)",
               time.time() if now is None else now, lease, machine, kind, actor, msg)

    def events(self, n=50, lease=None, *, before=None, machine=None, kind=None, actor=None, q=None):
        clauses, args = [], []
        for column, value in (("lease", lease), ("machine", machine), ("kind", kind), ("actor", actor)):
            if value is not None:
                clauses.append(f"{column}=?")
                args.append(value)
        if before is not None:
            clauses.append("id < ?")
            args.append(before)
        if q is not None:
            clauses.append("instr(lower(msg), lower(?)) > 0")
            args.append(q)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self.q(f"SELECT * FROM events{where} ORDER BY id DESC LIMIT ?", *args, n)
        return [dict(r) for r in reversed(rows)]

    def sample(self, sample):
        self.x("INSERT OR IGNORE INTO samples(ts,machine,payload) VALUES(?,?,?)",
               int(sample["ts"] // 15) * 15, sample["machine"], json.dumps(sample))

    def samples(self, since, machine=None):
        if machine is None:
            rows = self.q("SELECT payload FROM samples WHERE ts>=? ORDER BY ts,machine", since)
        else:
            rows = self.q("SELECT payload FROM samples WHERE ts>=? AND machine=? ORDER BY ts", since, machine)
        return [json.loads(r[0]) for r in rows]

    def close(self):
        with self.lock:
            self.c.close()

    # ---- leases
    def next_id(self):
        with self.lock:
            n = self.kv_get("next_id", 1)
            self.kv_set("next_id", n + 1)
            return f"L{n:04d}"

    def insert_lease(self, d):
        d = dict(d)
        for k in JSON_COLS:
            if k in d and d[k] is not None:
                d[k] = json.dumps(d[k])
        cols = ",".join(d)
        self.x(f"INSERT INTO leases({cols}) VALUES({','.join('?' * len(d))})", *d.values())

    def update(self, lid, **f):
        if not f:
            return
        f = {k: (json.dumps(v) if k in JSON_COLS and v is not None else v) for k, v in f.items()}
        self.x(f"UPDATE leases SET {','.join(k + '=?' for k in f)} WHERE id=?", *f.values(), lid)

    def get(self, ref):
        """by id, else the active lease of that name, else the newest lease of that name"""
        r = self.q("SELECT * FROM leases WHERE id=?", ref)
        if not r:
            r = self.q(f"SELECT * FROM leases WHERE name=? ORDER BY (state IN ('done','failed','cancelled','expired','lost')), {ID_ORDER_DESC}", ref)
        return self._row(r[0]) if r else None

    def all(self, states=None):
        if states:
            rows = self.q(f"SELECT * FROM leases WHERE state IN ({','.join('?' * len(states))}) ORDER BY {ID_ORDER_ASC}", *states)
        else:
            rows = self.q(f"SELECT * FROM leases ORDER BY {ID_ORDER_ASC}")
        return [self._row(r) for r in rows]

    TERMINAL = ("done", "failed", "cancelled", "expired", "lost")

    def active_leases(self):
        rows = self.q(f"SELECT * FROM leases WHERE state NOT IN ({','.join('?' * len(self.TERMINAL))}) ORDER BY {ID_ORDER_ASC}", *self.TERMINAL)
        return [self._row(r) for r in rows]

    def terminal_named(self, names):
        names = list(names)
        if not names:
            return []
        rows = self.q(f"SELECT * FROM leases WHERE name IN ({','.join('?' * len(names))}) "
                      f"AND state IN ({','.join('?' * len(self.TERMINAL))}) ORDER BY {ID_ORDER_ASC}", *names, *self.TERMINAL)
        return [self._row(r) for r in rows]

    def recent_terminal(self, n=8):
        rows = self.q(f"SELECT * FROM leases WHERE state IN ({','.join('?' * len(self.TERMINAL))}) ORDER BY {ID_ORDER_DESC} LIMIT ?",
                      *self.TERMINAL, n)
        return [self._row(r) for r in reversed(rows)]

    DONE_EVENT_KEEP_S = 365 * 86400      # `done` events outlive their leases: they are how a pruned `after` target counts as done

    def done_names(self, names):
        """which of these lease names have a `done` event (finished with exit 0) in the event log"""
        out = set()
        for name in names:
            prefix = f"{name} done ("
            if self.q("SELECT 1 FROM events WHERE kind='done' AND substr(msg, 1, ?) = ? LIMIT 1", len(prefix), prefix):
                out.add(name)
        return out

    def prune(self, now, keep_s=30 * 86400, metrics_s=7 * 86400):
        """Prune history and metrics while preserving active dependencies."""
        cut = now - keep_s
        n = {}
        with self.lock:
            ph = ",".join("?" * len(self.TERMINAL))
            needed = sorted({a for l in self.active_leases() for a in (l.get("after") or [])})
            keep = f" AND name NOT IN ({','.join('?' * len(needed))})" if needed else ""
            n["leases"] = self.x(f"DELETE FROM leases WHERE state IN ({ph}) AND COALESCE(ended_at, created_at, 0) < ? "
                                 f"AND (json_extract(launch, '$.type') = 'foreground' OR machine='auto' OR forgotten=1){keep}", *self.TERMINAL, cut, *needed).rowcount
            n["events"] = self.x("DELETE FROM events WHERE ts < ? AND NOT (kind='done' AND ts >= ?)",
                                 cut, now - self.DONE_EVENT_KEEP_S).rowcount
            n["samples"] = self.x("DELETE FROM samples WHERE ts < ?", now - metrics_s).rowcount
        return n

    def by_idem(self, key):
        r = self.q(f"SELECT * FROM leases WHERE idem=? ORDER BY {ID_ORDER_DESC} LIMIT 1", key)
        return self._row(r[0]) if r else None

    def active_name(self, name):
        r = self.q("SELECT id FROM leases WHERE name=? AND state NOT IN ('done','failed','cancelled','expired','lost')", name)
        return r[0][0] if r else None

    # ---- peaks & durations
    def add_peak(self, kind, gb, lease, now=None, machine=None, sig=None, dur_s=None):
        self.x("INSERT INTO peaks(kind,peak_gb,lease,ts,machine,sig,dur_s) VALUES(?,?,?,?,?,?,?)",
               kind, gb, lease, time.time() if now is None else now, machine, sig, dur_s)

    def peak_samples(self, kind=None, n=10):
        if kind:
            return [r[0] for r in reversed(self.q("SELECT peak_gb FROM peaks WHERE kind=? ORDER BY id DESC LIMIT ?", kind, n))]
        return {}

    def peak_kinds(self):
        return [r[0] for r in self.q("SELECT DISTINCT kind FROM peaks")]

    def recent_peak_rows(self, since_ts=0.0, limit=5000):
        """Recent peak+duration rows oldest-first for fast in-memory aggregation."""
        rows = self.q("SELECT kind, peak_gb, ts, machine, sig, dur_s FROM peaks WHERE ts IS NULL OR ts >= ? ORDER BY id DESC LIMIT ?",
                      since_ts, limit)
        return [dict(r) for r in reversed(rows)]

    def stats_summary(self, since_ts):
        """Aggregate throughput, wait causes, launch latency, and reservation accuracy since `since_ts`."""
        rows = self.q(
            "SELECT machine, kind, state, res, peak_gb, est_min, queued_at, granted_at, started_at, ended_at, waited_s, wait_cause "
            "FROM leases WHERE created_at >= ?", since_ts)
        by_m = {}
        causes = {}
        for r in rows:
            m = r["machine"]
            s = by_m.setdefault(m, {"total": 0, "done": 0, "failed": 0, "cancelled": 0, "lost": 0,
                                    "waits": [], "launches": [], "runs": [], "res_ratios": []})
            s["total"] += 1
            if r["state"] in s:
                s[r["state"]] += 1
            w = r["waited_s"]
            if w is None and r["granted_at"] and r["queued_at"] and r["granted_at"] >= r["queued_at"]:
                w = r["granted_at"] - r["queued_at"]
            if w is not None and w >= 0:
                s["waits"].append(w)
            if r["started_at"] and r["granted_at"] and r["started_at"] >= r["granted_at"]:
                s["launches"].append(r["started_at"] - r["granted_at"])
            if r["ended_at"] and r["started_at"] and r["ended_at"] > r["started_at"]:
                s["runs"].append(r["ended_at"] - r["started_at"])
            if r["peak_gb"] and r["peak_gb"] > 0 and r["res"]:
                try:
                    decl = float(json.loads(r["res"]).get("mem_gb") or 0)
                    if decl > 0:
                        s["res_ratios"].append(decl / r["peak_gb"])
                except ValueError:
                    pass
            if r["wait_cause"]:
                causes[r["wait_cause"]] = causes.get(r["wait_cause"], 0) + 1

        def pct(vals, p):
            if not vals:
                return None
            sv = sorted(vals)
            return round(sv[min(len(sv) - 1, max(0, int(len(sv) * p)))], 2)

        out_m = {}
        for m, s in by_m.items():
            out_m[m] = {
                "total": s["total"], "done": s["done"], "failed": s["failed"],
                "cancelled": s["cancelled"], "lost": s["lost"],
                "wait_p50_s": pct(s["waits"], 0.5), "wait_p90_s": pct(s["waits"], 0.9),
                "wait_total_min": round(sum(s["waits"]) / 60.0, 1),
                "launch_p50_s": pct(s["launches"], 0.5), "launch_p90_s": pct(s["launches"], 0.9),
                "run_p50_s": pct(s["runs"], 0.5), "run_total_min": round(sum(s["runs"]) / 60.0, 1),
                "decl_to_peak_p50": pct(s["res_ratios"], 0.5),
            }
        return {"machines": out_m, "wait_causes": dict(sorted(causes.items(), key=lambda kv: -kv[1]))}

    # ---- node commands
    def add_cmd(self, machine, lease, payload, now=None):
        with self.transaction():
            seq = self.max_seq(machine) + 1
            self.x("INSERT INTO node_seqs(machine,issued,acked) VALUES(?,?,0) "
                   "ON CONFLICT(machine) DO UPDATE SET issued=excluded.issued", machine, seq)
            self.x("INSERT INTO cmds(machine,seq,lease,payload,ts) VALUES(?,?,?,?,?)",
                   machine, seq, lease, json.dumps(dict(payload, seq=seq)), time.time() if now is None else now)
            return seq

    def cmds_after(self, machine, acked=None):
        if acked is None:
            acked = self.acked(machine)
        return [json.loads(r["payload"]) for r in self.q(
            "SELECT payload FROM cmds WHERE machine=? AND seq>? ORDER BY seq", machine, acked)]

    def acked(self, machine):
        rows = self.q("SELECT acked FROM node_seqs WHERE machine=?", machine)
        return rows[0][0] if rows else 0

    def ack(self, machine, seq):
        with self.transaction():
            if not self.acked(machine) < seq <= self.max_seq(machine):
                return
            self.x("UPDATE node_seqs SET acked=? WHERE machine=?", seq, machine)
            self.x("DELETE FROM cmds WHERE machine=? AND seq<=?", machine, seq)

    def reset_ack(self, machine, seq):
        with self.transaction():
            prev_acked = self.acked(machine)
            issued = self.max_seq(machine)
            seq = max(0, min(int(seq), issued))
            if issued > 0:
                self.x("UPDATE node_seqs SET acked=? WHERE machine=?", seq, machine)
            if prev_acked > seq:
                self.x("UPDATE leases SET ctl_seq=? WHERE machine=? AND ctl_seq<=?", seq, machine, prev_acked)
            self.x("DELETE FROM cmds WHERE machine=? AND seq<=?", machine, seq)

    def has_pending_cmds(self, machine):
        return bool(self.q("SELECT 1 FROM cmds WHERE machine=? AND seq>? LIMIT 1", machine, self.acked(machine)))

    def max_seq(self, machine):
        rows = self.q("SELECT issued FROM node_seqs WHERE machine=?", machine)
        return rows[0][0] if rows else 0

    # ---- holds
    def holds(self):
        return [dict(r) for r in self.q("SELECT * FROM holds")]
