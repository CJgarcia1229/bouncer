"""Resident detached job runtime shared by the broker and the node daemon."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time

from bouncer import __version__, paths
from bouncer.platform import get_backend, sysinfo

from . import limits, triggers
from .launch import MODELS, build_spawn, read_tail, rotate_log, safe_name, session_id

_ACTIVE = {"starting", "running", "suspended"}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_JOB_FIELDS = ("id", "name", "state", "attempt", "pids", "measured_gb", "peak_gb", "started", "ended", "exit_code",
               "session_id", "log", "reason", "limit_hit", "held_manual", "leftover_pids", "pause_kind", "leftover_held",
               "launched_at")


def atomic_write(path, text):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _text(path, default):
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return default


@contextmanager
def instance_lock(root):
    root = paths.ensure_private_dir(Path(root))
    lock_path = root / "serve.lock"
    if os.name == "nt":
        lock_file = lock_path.open("a+b")
    else:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        lock_file = os.fdopen(fd, "a+b")
    with lock_file as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0, os.SEEK_END)
            if lock.tell() == 0:
                lock.write(b"\0")
                lock.flush()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("a node daemon is already running") from exc
        else:
            import fcntl
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("a node daemon is already running") from exc
        yield


class NodeRuntime:
    def __init__(self, root: Path, backend=None, now_fn=time.time):
        self.root = paths.ensure_private_dir(Path(root).resolve())
        self.jobs_dir = paths.ensure_private_dir(self.root / "jobs")
        self.backend = backend if backend is not None else get_backend()
        self.now = now_fn
        self.lock = threading.RLock()
        self._lock_cm = None
        self.closed = threading.Event()
        self.wake = threading.Event()
        self.callbacks = []
        self.threads = []
        self.records = {}
        self.jobs = {}
        raw_instance = _text(self.root / "instance_id", "")
        raw_epoch = _text(self.root / "broker_epoch", None)
        raw_seq = _text(self.root / "acked_seq", None)
        ack_valid = raw_seq is not None and raw_seq.isdecimal()
        if raw_epoch and ack_valid:
            self.epoch = raw_epoch
            self.acked = int(raw_seq)
            self.instance_id = raw_instance or secrets.token_hex(16)
        else:
            self.epoch = None
            self.acked = 0
            self.instance_id = secrets.token_hex(16)
        instance_rotated = self.instance_id != raw_instance
        if instance_rotated:
            atomic_write(self.root / "instance_id", self.instance_id)
        raw_state_seq = _text(self.root / "state_seq", "0") if not instance_rotated else "0"
        base_seq = int(raw_state_seq) if raw_state_seq.isdecimal() else 0
        self.state_seq = base_seq
        self._state_seq_hwm = base_seq + 1000
        atomic_write(self.root / "state_seq", str(self._state_seq_hwm))
        self.errors = deque(maxlen=10)
        self.config = {}
        self.config_generation = 0
        self.host_config_generation = 0
        try:
            self.holds = json.loads(_text(self.root / "holds.json", "{}"))
        except ValueError:
            self.holds = {}
        self.holds = {"manual": self.holds.get("manual") is True, "reason": self.holds.get("reason")}
        self.trigger = triggers.PauseTrigger()
        self.snapshot = {"os": "windows" if os.name == "nt" else ("macos" if sys.platform == "darwin" else "linux"),
                         "boot_time": None, "boot_id": None, "mem": sysinfo.memory(None, None,
                         basis="commit" if os.name == "nt" else "ram"), "cpu": {"count": os.cpu_count(), "load": None,
                         "util_pct": None}, "psi": None, "unmanaged_top": []}
        self.disk_state = {}
        self.gpus = []
        self.codex = None
        self.occupancy = {"slots": {}, "worktrees_locked": [], "matched": []}
        self.meas = {"gpu_at": None, "codex_at": None, "occupancy_at": None, "gpu_err": None}
        self._loaded = False
        self.last_tick = time.monotonic()

    def _error(self, message):
        if not self.errors or self.errors[-1] != message:
            self.errors.append(message)

    def on_change(self, callback):
        with self.lock:
            self.callbacks.append(callback)

    def _notify(self):
        for callback in tuple(self.callbacks):
            try:
                callback()
            except Exception:
                pass

    def _save(self, record):
        atomic_write(self.jobs_dir / (record["id"] + ".json"), json.dumps(record, ensure_ascii=False))

    def _load(self):
        if self._loaded:
            return
        for path in sorted(self.jobs_dir.glob("*.json")):
            try:
                if not _ID.fullmatch(path.stem):
                    continue
                record = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(record, dict) or record.get("id") != path.stem:
                    raise ValueError("invalid job record ID")
                self.records[path.stem] = record
                ref = record.get("ref")
                if ref and (record["state"] in _ACTIVE or record.get("leftover_pids") or record.get("intent")):
                    job = self.backend.adopt(ref)
                    if job:
                        self.jobs[path.stem] = job
                        record["ref"] = job.ref
                        if record["state"] == "starting":
                            record["state"] = "running"
                            record["started"] = record.get("started") or record.get("launched_at") or self.now()
                            self._save(record)
                if record.get("intent"):
                    self._apply_intent(record)
                if record["state"] in _ACTIVE and path.stem not in self.jobs and (record.get("intent") or {}).get("op") != "stop":
                    self._complete(record, None)
                elif path.stem not in self.jobs and record.get("leftover_pids"):
                    record.update(leftover_pids=[], leftover_held=False)
                    self._save(record)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
                self._error(f"{path.stem}: adoption failed: {exc}")
        self._loaded = True

    def acquire_lock(self):
        with self.lock:
            if self._lock_cm is not None:
                return
            cm = instance_lock(self.root)
            cm.__enter__()
            self._lock_cm = cm

    def release_lock(self):
        with self.lock:
            cm, self._lock_cm = self._lock_cm, None
        if cm is not None:
            cm.__exit__(None, None, None)

    def start(self):
        with self.lock:
            if self.threads or self.closed.is_set():
                return
            self.acquire_lock()
            try:
                diag_fn = getattr(self.backend, "diagnostics", None)
                if callable(diag_fn):
                    for msg in diag_fn():
                        if msg:
                            self._error(msg)
                self._load()
                for suffix, target in (("jobs", self._work_loop), ("host", self._host_loop), ("gpu", self._gpu_loop),
                                       ("codex", self._codex_loop)):
                    thread = threading.Thread(target=target, name=f"bouncer-node-{suffix}", daemon=True)
                    self.threads.append(thread)
                    thread.start()
            except BaseException:
                self.release_lock()
                raise

    def close(self):
        self.closed.set()
        self.wake.set()
        for thread in tuple(self.threads):
            if thread is not threading.current_thread():
                thread.join(timeout=1)
        self.release_lock()

    def _period(self):
        return max(0.1, min(30, float(self.config.get("poll_s", 5))))

    def _settings(self):
        with self.lock:
            return deepcopy(self.config), self.config_generation

    def _host_loop(self):
        generation = -1
        while not self.closed.is_set():
            config, stamp = self._settings()
            try:
                snapshot = self.backend.snapshot()
                pause = config.get("pause_on") or {}
                rows = sysinfo.processes(paths=bool(pause.get("steam")))
                with self.lock:
                    managed = {pid for record in self.records.values()
                               for pid in (record.get("pids") or []) + (record.get("leftover_pids") or [])}
                snapshot["unmanaged_top"] = sysinfo.top_processes(rows, managed)
                disk_state = sysinfo.disks(config.get("disks", []))
                occupancy = triggers.occupancy(config.get("occupy", []), config.get("worktrees", []), rows, managed)
                what = triggers.game(pause, rows, managed)
                with self.lock:
                    if stamp == self.config_generation:
                        self.snapshot = snapshot
                        self.disk_state = disk_state
                        changed = self.occupancy != occupancy
                        self.occupancy = occupancy
                        self.meas["occupancy_at"] = self.now()
                        changed = self.trigger.update(what, self.now(), pause) or changed or generation != stamp
                        generation = stamp
                        self.host_config_generation = stamp
                    else:
                        changed = False
                if changed:
                    self.wake.set()
                    self._notify()
            except Exception as exc:
                with self.lock:
                    self._error(f"host probe: {exc}")
            end = time.monotonic() + self._period()
            while time.monotonic() < end and stamp == self.config_generation:
                if self.closed.wait(min(0.2, max(0, end - time.monotonic()))):
                    return

    def _gpu_loop(self):
        while not self.closed.is_set():
            try:
                values, error = sysinfo.gpus()
                with self.lock:
                    self.gpus = values
                    self.meas.update(gpu_at=self.now(), gpu_err=error)
            except Exception as exc:
                with self.lock:
                    self._error(f"GPU probe: {exc}")
            self.closed.wait(30)

    def _codex_loop(self):
        while not self.closed.is_set():
            try:
                value = limits.codex_usage(self.now())
                with self.lock:
                    self.codex = value
                    self.meas["codex_at"] = self.now()
            except Exception as exc:
                with self.lock:
                    self._error(f"Codex probe: {exc}")
            self.closed.wait(15)

    def _work_loop(self):
        awake = False
        keep_awake = getattr(self.backend, "keep_awake", None)
        try:
            while not self.closed.is_set():
                self.last_tick = time.monotonic()
                changed = False
                with self.lock:
                    for record in tuple(self.records.values()):
                        if record["id"] not in self.jobs:
                            if (record.get("intent") or {}).get("op") in {"stop", "forget"}:
                                try:
                                    self._apply_intent(record)
                                    changed = True
                                except Exception as exc:
                                    self._error(f'{record["id"]}: upkeep failed: {exc}')
                            continue
                        try:
                            changed = self._update(record) or changed
                        except Exception as exc:
                            self._error(f'{record["id"]}: upkeep failed: {exc}')
                    wanted = bool(self.jobs)
                if keep_awake and wanted != awake:
                    try:
                        keep_awake(wanted)
                        awake = wanted
                    except OSError as exc:
                        with self.lock:
                            self._error(f"keep awake: {exc}")
                if changed:
                    self._notify()
                self.wake.wait(self._period())
                self.wake.clear()
        finally:
            if keep_awake and awake:
                keep_awake(False)

    def _safe_attempt(self, value):
        return value if type(value) is int and value >= 1 else 1

    def _new(self, lid, lease):
        return {"id": lid, "name": str(lease.get("name") or lid), "lease": lease, "state": "starting",
                "attempt": self._safe_attempt(lease.get("attempt")), "pids": [], "measured_gb": 0.0, "peak_gb": 0.0,
                "started": None, "ended": None, "exit_code": None, "session_id": None, "log": None, "reason": None,
                "limit_hit": None, "held_manual": False, "held_game": False, "leftover_pids": [], "pause_kind": None,
                "leftover_held": False, "launched_at": None}

    def _kind(self, record):
        return (record["lease"].get("launch") or {}).get("type", "cmd")

    def _codex_block(self, record, now):
        limit = record.get("limit_hit") or {}
        if limit.get("kind") == "codex":
            blocked = (limit["resets_at"] + 120 if limit.get("resets_at") else limit["detected_at"] + 3600)
            if now < blocked:
                return limit
        usage = self.codex or {}
        for window, default in (("primary", 95), ("secondary", 100)):
            percent = usage.get(window + "_pct")
            reset = usage.get(window + "_resets_at") or usage.get("resets_at")
            if (isinstance(percent, (int, float)) and percent >= self.config.get(f"codex_{window}_block_pct", default)
                    and (reset is None or reset > now)):
                return {"kind": "codex", "resets_text": None, "resets_at": reset, "detected_at": now}
        return None

    def _launch(self, record, *, resume=False, note=None, command=None):
        now = self.now()
        lid = record["id"]
        kind = self._kind(record)
        if kind == "codex" and (block := self._codex_block(record, now)):
            record.update(state="launch_deferred", reason="codex limit", limit_hit=block)
            self._save(record)
            return
        if lid in self.jobs:
            self._kill(record)
        attempt = record["attempt"]
        log_dir = self.config.get("log_dir") or self.root / "logs"
        log_dir = Path(log_dir).expanduser().resolve()
        token = secrets.token_hex(5)
        log = log_dir / f'{lid}-{safe_name(record["name"])}.{"jsonl" if kind in MODELS else "log"}'
        receipt = self.jobs_dir / f"{lid}-{token}.exit"
        record.update(state="starting", reason=None, ended=None, exit_code=None, held_manual=False, held_game=False,
                      pause_kind=None, leftover_pids=[], pids=[], leftover_held=False, log=str(log), ref=None,
                      exit_file=str(receipt), container=f"bouncer-{lid}-{token}", launched_at=now, launch_command=command)
        self._save(record)
        try:
            paths.ensure_private_dir(log_dir)
            spec = build_spawn(self.root, record, self.config, resume=resume, note=note)
            rotate_log(log)
            if kind in MODELS:
                rotate_log(str(log) + ".err")
            def persist_ref(ref):
                record["ref"] = ref
                self._save(record)

            spec.extra["persist_ref"] = persist_ref
            job = self.backend.spawn(spec)
            self.jobs[lid] = job
            record.update(ref=job.ref, attempt=attempt, state="running", started=record.get("started") or now,
                          limit_hit=None)
        except (OSError, KeyError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            record.update(state="launch_failed", reason=str(exc), ended=self.now())
            self._error(f"{lid}: launch failed: {exc}")
        self._save(record)

    def _release_job(self, record):
        job = self.jobs.pop(record["id"], None)
        if job is not None and (close := getattr(job, "close", None)):
            close()

    def _kill(self, record):
        job = self.jobs.get(record["id"])
        if job is not None:
            job.stop(grace_s=0.5)
            if job.alive():
                raise RuntimeError("container still has processes after stop")
            self._release_job(record)
        record.update(pids=[], leftover_pids=[], leftover_held=False, measured_gb=0.0)

    def _set_intent(self, record, op, **fields):
        record["intent"] = {"op": op, **fields}
        self._save(record)
        self._apply_intent(record)

    def _apply_intent(self, record):
        intent = record["intent"]
        op = intent["op"]
        job = self.jobs.get(record["id"])
        if op == "stop":
            self._kill(record)
            if intent["state"] is not None:
                record.update(state=intent["state"], reason=intent["reason"], ended=self.now(), exit_code=-1,
                              held_game=False, held_manual=bool(intent.get("manual") and intent["state"] == "stopped"))
        elif op in {"suspend", "resume"} and job is not None:
            if op == "suspend":
                try:
                    job.suspend()
                except (OSError, RuntimeError, NotImplementedError) as exc:
                    self._error(f'{record["id"]}: suspend failed: {exc}')
                    self._set_intent(record, "stop", state="stopped", reason=intent["reason"],
                                     manual=record["held_manual"])
                    return
            else:
                job.resume()
            if intent.get("leftovers"):
                record["leftover_held"] = op == "suspend"
            else:
                record["state"] = "suspended" if op == "suspend" else "running"
                record["reason"] = intent["reason"] if op == "suspend" else None
        elif op == "forget":
            self._kill(record)
            self._forget(record)
            return
        record.pop("intent", None)
        self._pause_kind(record)
        self._save(record)

    def _pause_kind(self, record):
        record["pause_kind"] = "manual" if record.get("held_manual") else "game" if record.get("held_game") else None

    def _forget(self, record):
        lid = record["id"]
        if log := record.get("log"):
            # The broker can still request a terminal lease's log after dropping its job record.
            atomic_write(self.jobs_dir / f"{lid}.log-path", json.dumps(log))
        (self.jobs_dir / f"{lid}.json").unlink(missing_ok=True)
        self.records.pop(lid, None)
        (self.jobs_dir / f"{lid}.prompt").unlink(missing_ok=True)
        for path in self.jobs_dir.glob(f"{lid}-*.exit"):
            path.unlink(missing_ok=True)
            path.with_name(path.name + ".start").unlink(missing_ok=True)
        for path in self.jobs_dir.glob(f"{lid}-*.exit.start"):
            path.unlink(missing_ok=True)

    def _complete(self, record, code):
        now = self.now()
        if code is None and record.get("exit_file"):
            from bouncer.platform.posix import read_receipt
            code = read_receipt(record["exit_file"])
        kind = self._kind(record)
        log = record.get("log")
        limit = None
        if log and kind in MODELS and record.get("session_attempt") != record["attempt"]:
            if sid := session_id(log, kind):
                record.update(session_id=sid, session_attempt=record["attempt"])
        if log and kind == "claude":
            limit = limits.claude_limit(log, code)
        if log and kind == "codex" and code != 0:
            limit = limits.codex_limit(log)
        if limit:
            limit["detected_at"] = now
        record.update(state="exited" if code is not None else "lost", ended=now, exit_code=code, pids=[],
                      reason=None if code is not None else "process gone without an exit code", limit_hit=limit,
                      held_manual=False, held_game=False, pause_kind=None)
        self._save(record)

    def _update(self, record):
        before = {key: record.get(key) for key in _JOB_FIELDS if key not in ("pids", "measured_gb", "peak_gb")}
        job = self.jobs[record["id"]]
        if intent := record.get("intent"):
            if intent["op"] in {"suspend", "resume", "stop"}:
                self._apply_intent(record)
            elif intent["op"] == "forget" and self.now() - record.get("last_forget_at", 0) >= 60:
                record["last_forget_at"] = self.now()
                self._save(record)
                self._apply_intent(record)
            if record["id"] not in self.jobs:
                return True
        pids = job.pids()
        code = job.poll()
        current, peak = job.memory_gb()
        record["measured_gb"] = round(current, 3)
        record["peak_gb"] = round(max(record["peak_gb"], peak), 3)
        kind = self._kind(record)
        if kind in MODELS and record.get("session_attempt") != record["attempt"] and record.get("log"):
            sid = session_id(record["log"], kind)
            if sid:
                record.update(session_id=sid, session_attempt=record["attempt"])
        if record["state"] in _ACTIVE and (record.get("intent") or {}).get("op") != "stop":
            if code is not None or (not pids and not job.alive()):
                pids = job.pids()
                record["leftover_pids"] = pids
                record["leftover_held"] = record["state"] == "suspended" and bool(pids)
                self._complete(record, code)
            else:
                record["pids"] = pids
        else:
            record["leftover_pids"] = pids
        if pids:
            if not record.get("intent"):
                self._apply_pause(record, job)
        elif record["state"] not in _ACTIVE:
            record["leftover_held"] = False
            self._release_job(record)
        changed = any(record.get(key) != value for key, value in before.items())
        now = self.now()
        if changed or now - record.get("saved_at", float("-inf")) >= 30:
            record["saved_at"] = now
            self._save(record)
        return changed

    def _apply_pause(self, record, job):
        if not self.config_generation or self.host_config_generation != self.config_generation:
            return
        cfg = self.config.get("pause_on") or {}
        active = record["state"] in _ACTIVE
        mode = record["lease"].get("pause") or "suspend"
        now = self.now()
        if self.trigger.active and mode != "never":
            free = self.snapshot["mem"].get("free_gb") if self.snapshot["mem"].get("known") else None
            if mode == "stop" or self.trigger.escalate(now, cfg, free):
                self._set_intent(record, "stop", state="stopped" if active else None, reason="game",
                                 manual=record.get("held_manual", False))
            elif active:
                record["held_game"] = True
                if record["state"] != "suspended":
                    self._set_intent(record, "suspend", reason="game")
                else:
                    self._pause_kind(record)
                    job.suspend()
            elif not record.get("leftover_held"):
                self._set_intent(record, "suspend", reason="game", leftovers=True)
            else:
                job.suspend()
        elif not self.trigger.holds(now, cfg) and not self.holds["manual"]:
            if record.get("leftover_held"):
                self._set_intent(record, "resume", reason=None, leftovers=True)
            elif active and record.get("held_game"):
                record["held_game"] = False
                if not record["held_manual"]:
                    self._set_intent(record, "resume", reason=None)
                else:
                    self._pause_kind(record)

    def _command(self, command):
        lid, op = command.get("id"), command.get("op")
        if not isinstance(lid, str) or not _ID.fullmatch(lid) or lid.lower() in {"con", "prn", "aux", "nul"}:
            raise ValueError("invalid lease id")
        record = self.records.get(lid)
        marker = [self.epoch, command["seq"]]
        if op == "launch":
            if record and record["state"] != "launch_deferred":
                return False
            lease = command.get("lease")
            if not isinstance(lease, dict):
                raise ValueError("launch requires a lease")
            if record is None:
                (self.jobs_dir / f"{lid}.log-path").unlink(missing_ok=True)
                record = self._new(lid, lease)
                self.records[lid] = record
            else:
                record["lease"] = lease
            self._launch(record, command=marker)
            return True
        if record is None:
            return False
        if op == "relaunch_resume":
            if self.holds["manual"] or record.get("launch_command") == marker:
                return False
            if record["state"] in {"starting", "running"}:
                return False
            if record["state"] == "suspended":
                self._resume(record)
            elif self._kind(record) in MODELS or (record["lease"].get("launch") or {}).get("restartable"):
                attempt = command.get("attempt")
                if type(attempt) is int and attempt >= record["attempt"]:
                    record["attempt"] = attempt
                elif record["state"] != "launch_deferred" or not record.get("relaunch_attempt"):
                    record["attempt"] += 1
                record["relaunch_attempt"] = record["attempt"]
                if isinstance(command.get("res"), dict):
                    record["lease"]["res"] = {**(record["lease"].get("res") or {}), **command["res"]}
                    record["cpu"] = record["lease"]["res"].get("cpu")
                self._launch(record, resume=True, note=command.get("note"), command=marker)
            else:
                record.update(state="launch_failed", reason="job is not restartable", ended=self.now())
                self._save(record)
        elif op == "suspend":
            if record["state"] not in {"running", "suspended"}:
                return False
            record["held_manual"] = True
            if record["state"] == "running":
                self._set_intent(record, "suspend", reason="manual hold")
            else:
                self._pause_kind(record)
                self._save(record)
        elif op == "resume":
            self._resume(record)
        elif op == "stop":
            if record["state"] not in _ACTIVE | {"stopped", "launch_deferred"} and lid not in self.jobs:
                return False
            resumable = bool(command.get("resumable"))
            target = ("stopped" if resumable else "exited") if record["state"] in _ACTIVE | {"stopped", "launch_deferred"} else None
            reason = "manual hold" if resumable else command.get("reason") or "stopped by broker"
            pending_intent = record.get("intent")
            if (record.get("last_stop_at") is not None and pending_intent
                    and self.now() - record["last_stop_at"] < 60
                    and not (pending_intent.get("op") == "stop" and not resumable
                             and pending_intent.get("state") == "stopped")):
                return False
            record["last_stop_at"] = self.now()
            self._set_intent(record, "stop", state=target, reason=reason, manual=resumable)
        elif op == "forget":
            record["last_forget_at"] = self.now()
            self._set_intent(record, "forget")
        elif op == "set_cpu":
            cpu = command.get("cpu")
            if cpu is not None and (type(cpu) not in (int, float) or cpu < 0):
                raise ValueError("invalid CPU allocation")
            record["cpu"] = cpu
            if lid in self.jobs:
                self.jobs[lid].set_cpu(cpu)
            self._save(record)
        else:
            return False
        return True

    def _resume(self, record):
        if self.holds["manual"]:
            return
        record["held_manual"] = False
        if not record["held_game"] and record["state"] == "suspended":
            self._set_intent(record, "resume", reason=None)
        else:
            self._pause_kind(record)
            self._save(record)

    def _state(self):
        now = self.now()
        blocks = []
        for record in self.records.values():
            limit = record.get("limit_hit")
            if self._kind(record) == "claude" and limit:
                expiry = limit.get("resets_at") or (limit["detected_at"] + 3600)
                if expiry > now:
                    blocks.append(expiry)
        self.state_seq += 1
        if self.state_seq >= self._state_seq_hwm:
            self._state_seq_hwm = self.state_seq + 1000
            atomic_write(self.root / "state_seq", str(self._state_seq_hwm))
        return deepcopy({"t": "state", "v": 2, "node_version": __version__, "node_alive": not self.closed.is_set(),
                         "node_instance_id": self.instance_id, "state_seq": self.state_seq,
                         "now": now, "broker_epoch": self.epoch, "acked_seq": self.acked, **self.snapshot,
                         "disks": self.disk_state, "gpus": self.gpus, "pause_trigger": self.trigger.view(),
                         "jobs": [{key: record.get(key) for key in _JOB_FIELDS} for record in self.records.values()],
                         "occupancy": self.occupancy, "claude_blocked_until": max(blocks, default=None),
                         "codex": self.codex, "broker_holds": self.holds, "meas": self.meas, "errors": list(self.errors)})

    def exchange(self, request):
        with self.lock:
            if self.closed.is_set():
                return {"t": "state", "v": 2, "node_alive": False}
            self._load()
            if request.get("t", "sync") != "sync" or request.get("v", 2) != 2:
                raise ValueError("expected a v2 sync")
            epoch = request.get("broker_epoch")
            if epoch is not None and (not isinstance(epoch, str) or len(epoch) > 256 or not epoch.strip()
                                      or "\n" in epoch or "\r" in epoch):
                raise ValueError("invalid broker epoch")
            if epoch is not None and epoch != self.epoch:
                atomic_write(self.root / "acked_seq", "0")
                atomic_write(self.root / "broker_epoch", epoch)
                self.acked, self.epoch = 0, epoch
            config = request.get("config")
            if isinstance(config, dict) and (not self.config_generation or config != self.config):
                self.config = deepcopy(config)
                self.config_generation += 1
            holds = request.get("holds")
            changed = False
            if isinstance(holds, dict):
                value = {"manual": holds.get("manual") is True, "reason": holds.get("reason")}
                changed = value != self.holds
                if changed:
                    atomic_write(self.root / "holds.json", json.dumps(value))
                    self.holds = value
            commands = request.get("commands") or []
            for command in sorted((c for c in commands if isinstance(c, dict) and type(c.get("seq")) is int),
                                  key=lambda c: c["seq"]):
                seq = command["seq"]
                if seq <= self.acked:
                    continue
                try:
                    changed = self._command(command) or changed
                except (KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    self._error(f'{command.get("id")}: {command.get("op")} failed: {exc}')
                    changed = True
                atomic_write(self.root / "acked_seq", str(seq))
                self.acked = seq
            state = self._state()
        if changed:
            self.wake.set()
            self._notify()
        return state

    def log_tail(self, lease_id, lines):
        if not isinstance(lease_id, str) or not _ID.fullmatch(lease_id):
            return {"lines": None, "path": None}
        with self.lock:
            record = self.records.get(lease_id)
            if record is not None:
                path = record.get("log")
            else:
                try:
                    path = json.loads(_text(self.jobs_dir / f"{lease_id}.log-path", "null"))
                except ValueError:
                    path = None
        if not isinstance(path, str) or not path:
            return {"lines": None, "path": None}
        count = max(0, min(int(lines), 2000))
        raw, stamp = read_tail(path, 1024 * 1024)
        value = raw.decode("utf-8", errors="replace").splitlines()
        return {"lines": (value[-count:] if count else []) if stamp is not None else None, "path": path}
