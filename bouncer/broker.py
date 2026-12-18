"""Lease lifecycle, admission and foreground control for the broker."""
from __future__ import annotations

import json
import math
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime

from . import __version__, config, paths, util
from .db import DB
from .nodesync import LocalLink, SshLink
from .platform import get_backend
from .sched import ACTIVE, CANDIDATE, TERMINAL, eff_prio, estimate_eta, learned_dur_min, learned_peak, schedule

LAUNCH_TYPES = ("foreground", "cmd", "shell", "claude", "codex", "powershell")
RESTARTABLE_TYPES = ("cmd", "shell", "powershell")
RESUME_NOTE = "You were paused ({why}). Check the state of your worktree and continue from where you left off."
_REF_IDENTITY_KEYS = ("kind", "name", "unit", "cgroup", "identity", "cgroup_ino", "pid", "pgid", "start", "boot_id")
_T3_THREAD_RE = re.compile(r"^[A-Za-z0-9:_./][A-Za-z0-9:_./-]{0,255}$")


class ApiError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.code = code


def in_window(window, now):
    d = datetime.fromtimestamp(now, util.TZ)
    hm = d.strftime("%H:%M")
    start, end = window["start"], window["end"]
    return start <= hm < end if start <= end else hm >= start or hm < end


def is_foreground(lease):
    return (lease.get("launch") or {}).get("type") == "foreground"


def number(value, label, low=0, high=math.inf, integer=False):
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise ApiError(f"{label} must be a number between {low:g} and {high:g}" if math.isfinite(high)
                       else f"{label} must be a finite number of at least {low:g}")
    if integer and int(value) != value:
        raise ApiError(f"{label} must be an integer")
    return int(value) if integer else value


def string_list(value, label):
    if not isinstance(value, list) or any(not isinstance(x, str) or not x for x in value):
        raise ApiError(f"{label} must be a list of non-empty strings")
    return value


class Broker:
    def __init__(self, cfg, db=None, now_fn=time.time, backend=None, runtimes=None, links=None, config_error=None,
                 mono_fn=time.monotonic):
        self.cfg = cfg
        self.config_error = config_error
        self.db = db if db is not None else DB(paths.db_path())
        self.now = now_fn
        self.mono = mono_fn
        self._last_tick = None
        self.backend = backend or get_backend()
        self.epoch = self.db.kv_get("broker_epoch") or secrets.token_hex(8)
        self.db.kv_set("broker_epoch", self.epoch)
        self.state_cond = threading.Condition(self.db.lock)
        self.state_ver = time.time_ns() // 1000
        self.stop_evt = threading.Event()
        self.schedule_wake = threading.Event()
        self.tick_lock = threading.RLock()
        self.reload_lock = threading.Lock()
        self.last_out = None
        self.last_input = None
        self.tick_error = None
        self._last_prune = None
        self._learned_cache = None
        self._err_logged = {}
        self._notifying = set()
        self._notify_threads = set()
        self._worker = None
        self._started = False
        self.links = links if links is not None else {
            name: self._make_link(name, (runtimes or {}).get(name)) for name in cfg["machines"]
        }
        util.set_timezone(cfg["broker"]["timezone"])

    def _make_link(self, machine, runtime=None):
        if self.cfg["machines"][machine]["type"] == "local":
            return LocalLink(self, machine, runtime, self.backend)
        return SshLink(self, machine)

    def notify_state(self):
        with self.state_cond:
            self.state_ver += 1
            self.state_cond.notify_all()

    def node_changed(self):
        self.notify_state()
        self.schedule_wake.set()
        self._dispatch_notifications()

    def wake_sync(self, machine=None):
        for name, link in self.links.items():
            if machine is None or machine == name:
                link.wake.set()

    def startup(self):
        if self._started:
            return
        self._started = True
        now = self.now()
        with self.db.transaction():
            for lease in self.db.active_leases():
                if is_foreground(lease):
                    self.db.update(lease["id"], heartbeat_at=now)
        for link in self.links.values():
            link.start()
        self.tick()
        self._worker = threading.Thread(target=self._schedule_loop, name="bouncer-scheduler", daemon=True)
        self._worker.start()

    def stop(self):
        self.stop_evt.set()
        self.schedule_wake.set()
        self.notify_state()

    def close(self):
        self.stop()
        for link in self.links.values():
            link.close()
        if self._worker:
            self._worker.join(timeout=12)
        with self.db.lock:
            threads = tuple(self._notify_threads)
        for t in threads:
            t.join(timeout=2)

    def _schedule_loop(self):
        while not self.stop_evt.is_set():
            self.schedule_wake.wait(5)
            self.schedule_wake.clear()
            if not self.stop_evt.is_set():
                self.tick()

    def _require(self, ref):
        if not isinstance(ref, str) or not ref:
            raise ApiError("a lease id or name is required")
        l = self.db.get(ref)
        if not l:
            raise ApiError(f"no lease {ref!r}", 404)
        return l

    def _machine(self, machine, auto=False):
        machine = config.resolve_machine(self.cfg, machine)
        if not isinstance(machine, str) or (machine not in self.cfg["machines"] and not (auto and machine == "auto")):
            raise ApiError(f"unknown machine {machine!r}; known: {', '.join(self.cfg['machines'])}")
        return machine

    def _prep_lease(self, req, now, preview=False):
        if not isinstance(req, dict):
            raise ApiError("lease request must be a JSON object")
        db, cfg = self.db, self.cfg
        for field in ("name", "owner", "actor", "machine", "kind", "idem", "notify", "t3_thread", "t3_cli", "sig"):
            if req.get(field) is not None and not isinstance(req[field], str):
                raise ApiError(f"{field} must be a string")
        idem = req.get("idem") or None
        if idem and not preview:
            prior = db.by_idem(idem)
            if prior:
                return prior, True
        launch = req.get("launch")
        if launch is None and req.get("cmd"):
            launch = {"type": "foreground", "cmd": req["cmd"]}
        if launch is None and preview:
            launch = {}
        if not isinstance(launch, dict) or (launch.get("type") not in LAUNCH_TYPES and not (preview and not launch)):
            raise ApiError(f"launch.type must be one of {', '.join(LAUNCH_TYPES)}")
        launch = dict(launch)
        mode = launch.get("type")
        kind = req.get("kind")
        if not kind and mode == "foreground":
            from .run import infer_kind
            inferred = infer_kind(launch.get("cmd"))
            kind = inferred if inferred in cfg["kinds"] else None
        kd = cfg["kinds"].get(kind) if kind else None
        if kind and kd is None:
            raise ApiError(f"unknown kind {kind!r}; known: {', '.join(sorted(cfg['kinds']))}")
        kd = kd or ({"cpu": 1, "mem_gb": 2} if mode == "foreground" else {})
        machine = self._machine(req.get("machine") or (None if mode == "foreground" else kd.get("machine")) or "local", auto=True)
        if mode == "foreground":
            if machine != cfg["local_machine"]:
                raise ApiError("foreground leases run on the local machine")
            if not string_list(launch.get("cmd"), "launch.cmd"):
                raise ApiError("launch.cmd needs at least one argument")
        elif mode:
            if machine != "auto" and not self.links[machine].detached:
                raise ApiError(f"{machine} has no detached node runtime; use bouncer run for foreground jobs", 409)
            if not any(link.detached for link in self.links.values()):
                raise ApiError("no detached node runtime is available; use bouncer run for foreground jobs", 409)
            self._validate_launch(launch)
            if mode == "powershell" and machine != "auto":
                link = self.links[machine]
                os_name = link.state.get("os") or (paths.os_name() if machine == cfg["local_machine"] else None)
                if os_name and os_name != "windows":
                    raise ApiError(f"{machine} does not support powershell launches")
        req_res = req.get("res")
        if req_res is None:
            req_res = {}
        if not isinstance(req_res, dict):
            raise ApiError("res must be a JSON object")
        res = {"mem_gb": kd.get("mem_gb", 1), "cpu": kd.get("cpu", 0), "cpu_min": kd.get("cpu_min", 0),
               "gpu": kd.get("gpu"), "vram_gb": kd.get("vram_gb", 0), "vram_share": kd.get("vram_share", 0),
               "slots": list(kd.get("slots", [])), "worktree": None, "claude": 0, "codex": 0}
        res.update({key: val for key, val in req_res.items() if key in res and val is not None})
        for key in ("mem_gb", "cpu", "cpu_min", "vram_gb", "vram_share"):
            number(res[key], f"res.{key}")
        for lane in ("claude", "codex"):
            number(res[lane], f"res.{lane}", high=1, integer=True)
            if mode == lane:
                res[lane] = 1
        if res["cpu_min"] > res["cpu"]:
            if "cpu" in req_res and "cpu_min" not in req_res:
                res["cpu_min"] = min(res["cpu_min"], res["cpu"])
            else:
                raise ApiError(f"cpu_min ({res['cpu_min']}) cannot exceed cpu ({res['cpu']})")
        res["slots"] = list(dict.fromkeys(string_list(res["slots"], "res.slots")))
        for field in ("gpu", "worktree"):
            if res[field] is not None and (not isinstance(res[field], str) or not res[field]):
                raise ApiError(f"res.{field} must be a non-empty string")
        if res["vram_share"] or res["vram_gb"]:
            res["gpu"] = res["gpu"] or "any"
        if mode in ("claude", "codex") and res["worktree"] and res["worktree"] != launch["worktree"]:
            raise ApiError("res.worktree must match launch.worktree for model jobs")
        res["worktree"] = res["worktree"] or launch.get("worktree")
        if mode in RESTARTABLE_TYPES and res["worktree"]:
            launch.setdefault("cwd", res["worktree"])
        prio = req.get("prio")
        prio = number(kd.get("prio", 50) if prio is None else prio, "prio", high=100, integer=True)
        est = req.get("est_min")
        if est is not None:
            number(est, "est_min", low=0.000001)
        for key in ("not_before", "give_up_at", "give_up_in_min", "give_up_in"):
            if req.get(key) is not None:
                number(req[key], key)
        after = string_list(req.get("after") or [], "after")
        give_up = req.get("give_up_in_min", req.get("give_up_in"))
        retries = number(req.get("retries", 0), "retries", high=10, integer=True)
        pause = req.get("pause", "suspend")
        if pause not in ("suspend", "stop", "never") or (mode == "foreground" and pause == "stop"):
            raise ApiError("pause must be suspend, never, or stop for detached jobs")
        on_limit = req.get("on_limit", "resume" if mode in ("claude", "codex") else "none")
        if on_limit not in ("resume", "none"):
            raise ApiError("on_limit must be resume or none")
        t3_thread = req.get("t3_thread")
        if t3_thread is not None and not _T3_THREAD_RE.fullmatch(t3_thread):
            raise ApiError("invalid t3_thread")
        notify = req.get("notify")
        if notify is None:
            notify = "t3" if mode and mode != "foreground" and t3_thread and cfg["integrations"]["t3"]["notify"] else "none"
        if notify not in ("none", "t3") or (notify == "t3" and not t3_thread):
            raise ApiError("notify must be none or t3 with a t3_thread")
        lid = "" if preview else db.next_id()
        name = req.get("name") or f"{kind or 'job'}-{lid or 'L0000'}"
        owner = req.get("owner") or ""
        # The signature helper accepts foreground argv under cmd.
        sig_launch = dict(launch, cmd=launch["argv"]) if "argv" in launch else launch
        return dict(id=lid, name=name, owner=owner, machine=machine, kind=kind or "adhoc", prio=prio, state="queued",
                    res=res, est_min=est if est is not None else kd.get("est_min", cfg["sched"]["default_est_min"]),
                    after=after, not_before=req.get("not_before"),
                    give_up_at=now + give_up * 60 if give_up is not None else req.get("give_up_at"),
                    launch=launch, pause=pause, on_limit=on_limit, created_at=now, queued_at=now, heartbeat_at=now,
                    idem=idem, sig=req.get("sig") or util.workload_sig(name, kind or "adhoc", owner, sig_launch),
                    mem_exact=int(bool(req.get("mem_exact"))), mem_soft=int(bool(req.get("mem_soft"))),
                    retries_left=retries, retry_count=0, mem_from_default=int(req_res.get("mem_gb") is None),
                    est_from_default=int(est is None), actor=req.get("actor") or "broker",
                    notify=notify, t3_thread=t3_thread, t3_cli=None), False

    @staticmethod
    def _validate_launch(launch):
        mode = launch["type"]
        for field in ("cwd", "worktree", "prompt", "prompt_file", "model", "effort"):
            if field in launch and not isinstance(launch[field], str):
                raise ApiError(f"launch.{field} must be a string")
        for field in ("args", "extra_args"):
            if field in launch:
                string_list(launch[field], f"launch.{field}")
        if "env" in launch and (not isinstance(launch["env"], dict) or
                                any(not isinstance(val, str) for val in launch["env"].values())):
            raise ApiError("launch.env must map strings to strings")
        if mode == "cmd" and (not string_list(launch.get("argv"), "launch.argv")):
            raise ApiError("launch.argv needs at least one argument")
        if mode in ("shell", "powershell") and (not isinstance(launch.get("script"), str) or not launch["script"]):
            raise ApiError(f"launch type {mode} needs script")
        if mode in ("claude", "codex") and (not launch.get("worktree") or not (launch.get("prompt") or launch.get("prompt_file"))):
            raise ApiError(f"launch type {mode} needs worktree and prompt or prompt_file")
        if "restartable" in launch and type(launch["restartable"]) is not bool:
            raise ApiError("launch.restartable must be a boolean")

    def _submit(self, reqs):
        now = self.now()
        ids = []
        with self.db.transaction():
            for req in reqs:
                lease, prior = self._prep_lease(req, now)
                ids.append(lease["id"])
                if prior:
                    continue
                active = self.db.active_name(lease["name"])
                if active:
                    raise ApiError(f"an active lease named {lease['name']!r} already exists ({active})", 409)
                self.db.insert_lease(lease)
                self.db.event(lease["id"], "submit",
                              f"{lease['name']} ({lease['kind']}, {lease['machine']}) by {lease['owner'] or '?'}: "
                              f"mem {lease['res']['mem_gb']:g} GB, prio {lease['prio']}", now, actor=lease["actor"])
        self.tick()
        return [self.view(self.db.get(lid)) for lid in ids]

    def submit(self, req):
        return self._submit([req])[0]

    def submit_batch(self, reqs):
        if not isinstance(reqs, list) or not reqs:
            raise ApiError("batch requires a non-empty list of leases")
        return self._submit(reqs)

    def wait_for(self, ref=None, until="done", timeout=25, ver=None):
        deadline = time.monotonic() + min(55, max(0, timeout))
        with self.state_cond:
            if ver is not None and ref is None:
                self.state_cond.wait_for(lambda: self.state_ver != ver or self.stop_evt.is_set(), max(0, deadline - time.monotonic()))
                return {"ver": self.state_ver}
            if until not in ("done", "granted"):
                raise ApiError("until must be granted or done")
            lid = self._require(ref)["id"]
            while True:
                l = self._require(lid)
                done = l["state"] in TERMINAL or (until == "granted" and l["state"] in ACTIVE)
                remaining = deadline - time.monotonic()
                if done or remaining <= 0 or self.stop_evt.is_set():
                    return {"lease": self.view(l), "done": done}
                self.state_cond.wait(remaining)

    def cancel(self, ref, stop=False, actor="broker"):
        now = self.now()
        with self.db.transaction():
            l = self._require(ref)
            st, lid = l["state"], l["id"]
            if st in TERMINAL:
                raise ApiError(f"{l['name']} is already {st}", 409)
            if st == "stopping":
                if l.get("stop_final") != "cancelled":
                    self.db.update(lid, stop_requested=1, stop_final="cancelled", silent=0, reason="cancelled (stopping)")
                    self.db.event(lid, "cancel", f"{l['name']} cancelled while stopping", now, actor=actor)
            elif st in CANDIDATE:
                self.db.update(lid, state="cancelled", ended_at=now, reason="cancelled", wait_reason=None, eta=None)
                self.db.event(lid, "cancel", f"{l['name']} cancelled", now, actor=actor)
            else:
                if not stop and (st != "granted" or is_foreground(l)):
                    raise ApiError(f"{l['name']} is {st}; use --stop to stop it", 409)
                self.db.update(lid, state="stopping", stop_requested=1, stop_final="cancelled", stop_first_at=now,
                               stop_at=None, stop_tries=0, stop_error=None, reason="cancelled (stopping)")
                self._control(l, "stop", now, reason="cancelled by bouncer cancel --stop", resumable=False)
                if not is_foreground(l):
                    self.db.update(lid, stop_at=now, stop_tries=1)
                self.db.event(lid, "stop", f"{l['name']} stop requested", now, actor=actor)
        self.tick()
        self.wake_sync()
        return self.view(self.db.get(lid))

    def set_prio(self, ref, prio, actor="broker"):
        prio = number(prio, "prio", high=100, integer=True)
        with self.db.transaction():
            l = self._require(ref)
            self.db.update(l["id"], prio=prio)
            self.db.event(l["id"], "prio", f"{l['name']} prio {l['prio']} -> {prio}", self.now(), actor=actor)
        self.tick()
        return self.view(self.db.get(l["id"]))

    def hold(self, machine, reason, pause=True, actor="broker"):
        with self.db.transaction():
            machine = self._machine(machine)
            if not isinstance(reason, str) or not reason.strip():
                raise ApiError("a hold requires a reason")
            now = self.now()
            self.db.x("INSERT INTO holds(machine,reason,pause,set_at) VALUES(?,?,?,?) ON CONFLICT(machine) "
                      "DO UPDATE SET reason=excluded.reason, pause=excluded.pause, set_at=excluded.set_at",
                      machine, reason, int(bool(pause)), now)
            self.db.event(None, "hold", f"manual hold on {machine}: {reason} (pause={bool(pause)})", now,
                          machine=machine, actor=actor)
        self.tick()
        self.wake_sync(machine)
        return self.db.holds()

    def release(self, machine, actor="broker"):
        with self.db.transaction():
            machine = self._machine(machine)
            if not self.db.x("DELETE FROM holds WHERE machine=?", machine).rowcount:
                raise ApiError(f"no manual hold on {machine}", 404)
            self.db.event(None, "release", f"manual hold on {machine} released", self.now(), machine=machine, actor=actor)
        self.tick()
        self.wake_sync(machine)
        return self.db.holds()

    @staticmethod
    def _check_ref(ref):
        if ref is not None and (not isinstance(ref, dict) or not ref):
            raise ApiError("ref must be a platform container object")

    @staticmethod
    def _ref_identity(ref):
        ident = {k: ref[k] for k in _REF_IDENTITY_KEYS if k in ref}
        return ident if ident else dict(ref)

    def heartbeat(self, lid, measured_gb=None, peak_gb=None, ref=None, wait=0, ctl_seq=None):
        self._check_ref(ref)
        if measured_gb is not None:
            number(measured_gb, "measured_gb")
        if peak_gb is not None:
            number(peak_gb, "peak_gb")
        now = self.now()
        requeued = False
        with self.db.transaction():
            l = self._require(lid)
            if not is_foreground(l):
                raise ApiError("heartbeats are for foreground leases")
            stats = {}
            if l.get("silent") and l["state"] == "cancelled" and l.get("started_at") is None and not self.db.active_name(l["name"]):
                stats.update(state="queued", granted_at=None, ended_at=None, reason=None, silent=0,
                             wait_reason=None, measured_gb=0)
                self.db.event(l["id"], "submit", f"{l['name']} heartbeat returned; requeued", now)
                requeued = True
            if l["state"] not in TERMINAL or requeued:
                stats["heartbeat_at"] = now
                if measured_gb is not None:
                    stats["measured_gb"] = measured_gb
                if peak_gb is not None or measured_gb is not None:
                    stats["peak_gb"] = max(peak_gb or 0, measured_gb or 0, l.get("peak_gb") or 0)
                if ref is not None:
                    if l.get("container_ref"):
                        if self._ref_identity(ref) != self._ref_identity(l["container_ref"]):
                            raise ApiError("foreground container ref has already been recorded", 409)
                    else:
                        stats["container_ref"] = ref
                if ctl_seq is not None and ctl_seq == l["ctl_seq"] and l.get("ctl") not in (None, "stop"):
                    op = l["ctl"]
                    stats["ctl"] = None
                    if op == "suspend" and l["state"] == "running":
                        stats.update(state="paused_suspended", paused_at=now)
                    elif op == "resume" and l["state"] == "paused_suspended":
                        stats.update(state="running")
                self.db.update(l["id"], **stats)
        if requeued or measured_gb is not None or ctl_seq is not None:
            self.schedule_wake.set()
            self.notify_state()
        if requeued:
            self.tick()
        if wait:
            l = self.wait_for(lid, until="granted", timeout=min(wait, 25))["lease"]
            with self.db.lock:
                if l["state"] not in TERMINAL:
                    self.db.update(l["id"], heartbeat_at=self.now())
        l = self._require(lid)
        op = l.get("ctl")
        ctl = None
        if l["state"] in ("cancelled", "expired", "lost", "stopping"):
            ctl = {"op": "stop"}
        elif op in ("suspend", "resume", "cpu"):
            ctl = {"op": op, "seq": l["ctl_seq"]}
            if op == "cpu":
                ctl["cpu"] = l["cpu_alloc"]
        with self.db.lock:
            link = self.links.get(l["machine"])
            gpu = l.get("gpu_assigned")
            gpu_index = None
            if link is not None and gpu:
                gpu_index = next((g.get("index") for g in link.machine_input(self.now())["gpus"] if g["id"] == gpu), None)
        return dict(state=l["state"], ctl=ctl, wait_reason=l.get("wait_reason"),
                    cpu_alloc=l.get("cpu_alloc"), gpu_assigned=gpu, gpu_index=gpu_index)

    def started(self, lid, ref=None, actor="broker"):
        self._check_ref(ref)
        now = self.now()
        with self.db.transaction():
            l = self._require(lid)
            if not is_foreground(l):
                raise ApiError("started is for foreground leases")
            if ref and l.get("container_ref") and self._ref_identity(ref) != self._ref_identity(l["container_ref"]):
                raise ApiError("foreground container ref has already been recorded", 409)
            if l["state"] == "granted":
                self.db.update(l["id"], state="running", started_at=now, heartbeat_at=now,
                               container_ref=ref or l.get("container_ref"))
                self.db.event(l["id"], "start", f"{l['name']} started", now, actor=actor)
            elif l["state"] == "stopping" and ref and not l.get("container_ref"):
                self.db.update(l["id"], container_ref=ref, heartbeat_at=now)
            self.notify_state()
            return self.view(self.db.get(l["id"]))

    def finish(self, lid, exit_code, peak_gb=None, actor="broker", attempt=None):
        exit_code = number(exit_code, "exit_code", low=-2 ** 63, high=2 ** 63 - 1, integer=True)
        if peak_gb is not None:
            number(peak_gb, "peak_gb")
        now = self.now()
        with self.db.transaction():
            l = self._require(lid)
            if not is_foreground(l):
                raise ApiError("finish is for foreground leases")
            if l["state"] in TERMINAL or (attempt is not None and attempt != l["retry_count"]):
                return self.view(l)
            if exit_code and l["state"] == "running" and l["retries_left"] > 0:
                attempt = l["retry_count"] + 1
                delay = min(60, 5 * attempt)
                self.db.update(lid, state="queued", retries_left=l["retries_left"] - 1, retry_count=attempt,
                               not_before=now + delay, reason=f"retry {attempt} after exit {exit_code}",
                               granted_at=None, started_at=None, heartbeat_at=now, container_ref=None,
                               measured_gb=0, wait_reason=None, eta=None, ctl=None)
                self.db.event(lid, "retry", f"{l['name']} exited {exit_code}; retrying in {delay}s", now, actor=actor)
                self.schedule_wake.set()
                self.notify_state()
                return self.view(self.db.get(lid))
            state = (l.get("stop_final") or "cancelled") if l["state"] == "stopping" else ("done" if exit_code == 0 else "failed")
            peak = max(peak_gb or 0, l.get("peak_gb") or 0) or None
            reason = l.get("reason") if l["state"] == "stopping" else (f"exit code {exit_code}" if exit_code else None)
            self.db.update(l["id"], state=state, ended_at=now, exit_code=exit_code, peak_gb=peak,
                           reason=reason, measured_gb=0, wait_reason=None, eta=None, ctl=None)
            dur_s = now - l["started_at"] if state == "done" and l["started_at"] is not None and now > l["started_at"] else None
            if state in ("done", "failed") and (peak or dur_s):
                self.db.add_peak(l["kind"], peak or 0, l["id"], now, machine=l["machine"], sig=l.get("sig"), dur_s=dur_s)
            event = {"failed": "fail", "cancelled": "cancel"}.get(state, state)
            self.db.event(l["id"], event, f"{l['name']} {state} (exit {exit_code}, peak {peak} GB)", now, actor=actor)
        self.tick()
        return self.view(self.db.get(l["id"]))

    def holds_for(self, machine, now):
        holds = [dict(kind="manual", reason=h["reason"], since=h["set_at"], blocks_resume=True, pause=bool(h["pause"]))
                 for h in self.db.holds() if h["machine"] == machine]
        trigger = self.links[machine].pause_hold(now)
        if trigger:
            holds.append(trigger)
        for name, window in self.cfg["windows"].items():
            if window["machine"] == machine and in_window(window, now):
                holds.append(dict(kind="window", reason=f"time window {name} ({window['start']}-{window['end']})",
                                  since=None, blocks_resume=False))
        return holds

    def usage(self, now):
        usage = {m: link.usage(now) for m, link in self.links.items()}
        claude = max(usage.values(), key=lambda u: u.get("claude_blocked_until") or 0)
        codex = {m: value["codex"] for m, value in usage.items()}
        latest = max(codex.values(), key=lambda v: v.get("read_at") or 0)
        return dict(claude, codex=latest, codex_by_machine=codex)

    def peaks(self):
        out = {}
        kinds = set(self.cfg["kinds"]) | set(self.db.peak_kinds())
        for k in kinds:
            p = learned_peak(self.db.peak_samples(k, self.cfg["sched"]["peak_samples"]), self.cfg["sched"])
            if p is not None:
                out[k] = p
        return out

    def learned_stats(self, now):
        """Cached hierarchical time-decayed peaks & durations by (machine, kind, sig) and (machine, kind)."""
        sc = self.cfg["sched"]
        r = self.db.q("SELECT MAX(id) FROM peaks")
        max_id = r[0][0] or 0
        key = (max_id, id(self.cfg), int(now // 300))
        if self._learned_cache and self._learned_cache[0] == key:
            return self._learned_cache[1]
        max_age_d = sc.get("peak_max_age_days") or 0
        since_ts = (now - max_age_d * 86400.0) if max_age_d > 0 else 0.0
        rows = self.db.recent_peak_rows(since_ts=since_ts, limit=10000)
        p_sig, p_mk, p_leg = {}, {}, {}
        d_sig, d_mk = {}, {}
        for row in rows:
            k = row["kind"]
            m = row["machine"]
            sig = row["sig"]
            ts = row["ts"]
            gb = row["peak_gb"]
            dur = row["dur_s"]
            if gb and gb > 0:
                if m:
                    p_mk.setdefault((m, k), []).append((gb, ts))
                    if sig:
                        p_sig.setdefault((m, k, sig), []).append((gb, ts))
                else:
                    p_leg.setdefault(k, []).append((gb, ts))
            if dur and dur > 0 and m:
                d_mk.setdefault((m, k), []).append((dur, ts))
                if sig:
                    d_sig.setdefault((m, k, sig), []).append((dur, ts))
        by_sig = {}
        for k3, vals in p_sig.items():
            v = learned_peak(vals, sc, now=now)
            if v is not None:
                by_sig[k3] = (v, len(vals[-sc["peak_samples"]:]))
        by_mk = {}
        for k2, vals in p_mk.items():
            v = learned_peak(vals, sc, now=now)
            if v is not None:
                by_mk[k2] = (v, len(vals[-sc["peak_samples"]:]))
        by_legacy = {}
        for k1, vals in p_leg.items():
            v = learned_peak(vals, sc, now=now)
            if v is not None:
                by_legacy[k1] = (v, len(vals[-sc["peak_samples"]:]))
        dur_by_sig = {}
        for k3, vals in d_sig.items():
            v = learned_dur_min(vals, sc, now=now)
            if v is not None:
                dur_by_sig[k3] = (v, len(vals[-sc.get("dur_samples", 12):]))
        dur_by_mk = {}
        for k2, vals in d_mk.items():
            v = learned_dur_min(vals, sc, now=now)
            if v is not None:
                dur_by_mk[k2] = (v, len(vals[-sc.get("dur_samples", 12):]))
        res = {"by_sig": by_sig, "by_mk": by_mk, "by_legacy": by_legacy,
               "dur_by_sig": dur_by_sig, "dur_by_mk": dur_by_mk}
        self._learned_cache = (key, res)
        return res

    def peaks_detail(self):
        """JSON-friendly view of hierarchical learned peaks & durations."""
        ld = self.learned_stats(self.now())
        return {
            "by_sig": {f"{m}/{k}/{s}": {"gb": v[0], "n": v[1]} for (m, k, s), v in sorted(ld["by_sig"].items())},
            "by_mk": {f"{m}/{k}": {"gb": v[0], "n": v[1]} for (m, k), v in sorted(ld["by_mk"].items())},
            "dur_by_sig": {f"{m}/{k}/{s}": {"min": v[0], "n": v[1]} for (m, k, s), v in sorted(ld["dur_by_sig"].items())},
            "dur_by_mk": {f"{m}/{k}": {"min": v[0], "n": v[1]} for (m, k), v in sorted(ld["dur_by_mk"].items())},
        }

    def sched_input(self, now):
        leases = self.db.active_leases()
        needed = {name for lease in leases for name in (lease.get("after") or [])}
        found = {l["name"] for l in leases}
        past = self.db.terminal_named(needed - found)
        done = self.db.done_names(needed - found - {l["name"] for l in past})
        for l in leases:
            if is_foreground(l):
                l["pending_cmd"] = bool(l.get("ctl") in ("suspend", "resume"))
            elif l["machine"] in self.links:
                l["pending_cmd"] = ((l.get("ctl_seq") or 0) > self.db.acked(l["machine"])
                                    or (l["state"] == "paused_suspended" and l.get("ctl") == "resume"
                                        and now - (l.get("ctl_at") or 0) < 60))
        return {"now": now, "cfg": self.cfg, "leases": leases + past, "done_names": done,
                "machines": {m: link.machine_input(now) for m, link in self.links.items()},
                "holds": {m: self.holds_for(m, now) for m in self.links}, "usage": self.usage(now),
                "peaks": self.peaks(), "learned": self.learned_stats(now)}

    def eta(self, req):
        with self.db.lock:
            now = self.now()
            lease, _ = self._prep_lease(req, now, preview=True)
            inp = self.sched_input(now)
            names = lease.get("after") or []
            done_names = inp["done_names"] | self.db.done_names(names)
            machine = lease["machine"]

            def dep(ref):
                return self.db.get(ref)

            machines = self.links if machine == "auto" else (machine,)
            candidates = {m: estimate_eta(m, lease, inp, dep, done_names) for m in machines}
            eligible = [(c["total_s"], not c["fits_now"], -c["free_mem"], m)
                        for m, c in candidates.items() if c["eligible"]]
            chosen = min(eligible)[3] if eligible else (machine if machine != "auto" else None)
            best = candidates.get(chosen) or {}
            wait = best.get("wait_s") if best.get("eligible") else None
            return dict(machine=chosen, eta=round(now + wait, 1) if wait is not None else None,
                        fits_now=best.get("fits_now", False), reason=best.get("reason") if chosen else "; ".join(
                            f"{m}: {value['reason']}" for m, value in candidates.items()), candidates=candidates)

    def note_error(self, where, exc):
        msg = f"{where}: {type(exc).__name__}: {exc}"
        now = self.now()
        with self.db.lock:
            self.tick_error = {"msg": msg, "at": now}
            if now - self._err_logged.get(msg, -math.inf) >= 60:
                self.db.event(None, "error", msg, now)
                self._err_logged[msg] = now
        self.notify_state()

    def _control(self, lease, op, now, **payload):
        lid = lease["id"]
        if is_foreground(lease):
            seq = (lease.get("ctl_seq") or 0) + 1
            ctl = "cpu" if op == "set_cpu" else op
        else:
            seq = self.db.add_cmd(lease["machine"], lid, dict(payload, op=op, id=lid), now)
            ctl = "stop_resumable" if payload.get("resumable") else op
        self.db.update(lid, ctl=ctl, ctl_seq=seq, ctl_at=now)
        return seq

    def _grant(self, lease, grant, now):
        db, lid = self.db, lease["id"]
        machine = grant.get("machine") or lease["machine"]
        launch = lease["launch"]
        res = lease["res"]
        requested_gpu = res.get("gpu")
        gpu = grant.get("gpu") or (requested_gpu if requested_gpu != "any" else None)
        cpu = grant.get("cpu", res.get("cpu"))
        waited = round(max(0, now - lease["queued_at"]), 2)
        fields = dict(machine=machine, state="granted", granted_at=now, heartbeat_at=now, wait_reason=None,
                      eta=None, waited_s=waited, gpu_assigned=gpu, cpu_alloc=cpu)
        if not is_foreground(lease):
            attempt = (lease.get("attempt") or 0) + 1
            if grant["op"] == "relaunch_resume":
                note = RESUME_NOTE.format(why=lease.get("reason") or "paused")
                payload = dict(op="relaunch_resume", id=lid, note=note, attempt=attempt,
                               res=self._node_resources(machine, res, cpu, gpu))
                ctl = "relaunch"
            else:
                details = {k: lease[k] for k in ("name", "kind", "pause", "on_limit")}
                details.update(launch=launch, res=self._node_resources(machine, res, cpu, gpu), attempt=attempt,
                               machine=machine)
                payload = dict(op="launch", id=lid, lease=details)
                ctl = "launch"
            seq = db.add_cmd(machine, lid, payload, now)
            fields.update(ctl=ctl, ctl_seq=seq, ctl_at=now, attempt=attempt, forgotten=0)
        db.update(lid, **fields)
        db.event(lid, "grant", f"{lease['name']} granted on {machine} (mem {res['mem_gb']:g}, cpu {cpu:g})", now)

    def _node_resources(self, machine, res, cpu, gpu):
        details = dict(res, cpu=cpu, gpu_assigned=gpu)
        if gpu:
            link = self.links[machine]
            gpus = link.machine_input(self.now())["gpus"]
            index = next((g.get("index") for g in gpus if g["id"] == gpu), None)
            if index is not None:
                details["gpu_index"] = index
        return details

    def _pause(self, now):
        db = self.db
        holds = {h["machine"]: h for h in db.holds() if h["pause"]}
        for l in db.all(("granted", "running")):
            hold = holds.get(l["machine"])
            local = is_foreground(l)
            trigger = self.links[l["machine"]].pause_hold(now) if local else None
            if not (hold or trigger) or l["pause"] == "never" or l.get("ctl") in ("suspend", "stop", "stop_resumable"):
                continue
            if (local and l["state"] != "running") or (not local and (l.get("ctl_seq") or 0) > db.acked(l["machine"])):
                continue
            reason = hold["reason"] if hold else trigger["reason"]
            op = "stop" if l["pause"] == "stop" else "suspend"
            payload = dict(reason="manual hold", resumable=True) if op == "stop" else {}
            self._control(l, op, now, **payload)
            db.event(l["id"], "pause", f"{l['name']} {op} requested ({reason})", now)

    def _detect_resume(self, now):
        monotonic = self.mono()
        last, self._last_tick = self._last_tick, (now, monotonic)
        if last is None:
            return
        wall_gap, monotonic_gap = now - last[0], monotonic - last[1]
        half = self.cfg["sched"]["heartbeat_timeout_s"] / 2
        if max(abs(wall_gap - monotonic_gap), wall_gap, monotonic_gap) <= half:
            return
        count = 0
        for lease in self.db.all(("queued", *ACTIVE)):
            if is_foreground(lease) and lease["state"] != "stopping":
                self.db.update(lease["id"], heartbeat_at=now)
                count += 1
        if count:
            self.db.event(None, "resume", f"clock gap detected: refreshed heartbeats for {count} foreground lease(s)", now)

    def _foreground_stops(self, now):
        db = self.db
        timeout = self.cfg["sched"]["heartbeat_timeout_s"]
        probes = []
        for l in db.all(("queued", *ACTIVE)):
            if not is_foreground(l):
                continue
            lid, state = l["id"], l["state"]
            last = l["heartbeat_at"] if l["heartbeat_at"] is not None else l["created_at"]
            stale = now - last > timeout
            if state == "queued" and stale:
                db.update(lid, state="cancelled", ended_at=now, silent=1, wait_reason=None, eta=None,
                          reason=f"submitter heartbeat missed {timeout:g}s")
                db.event(lid, "cancel", f"{l['name']} queued heartbeat missed {timeout:g}s", now)
                continue
            if state == "stopping":
                if not l.get("container_ref") and not stale:
                    # A foreground grant can cross a cancel as the client spawns.
                    continue
                if l.get("stop_at") is None or now - l["stop_at"] >= 60:
                    probes.append(l)
            elif stale:
                db.update(lid, state="stopping", stop_final="lost", silent=1, stop_first_at=now, stop_at=None,
                          stop_tries=0, ctl="stop", reason=f"heartbeat missed {timeout:g}s")
                db.event(lid, "stop", f"{l['name']} heartbeat missed {timeout:g}s; stopping its container", now)
                probes.append(self.db.get(lid))
        for l in probes:
            db.update(l["id"], stop_at=now, stop_tries=(l.get("stop_tries") or 0) + 1)
        return probes

    def _stop_containers(self, probes, now):
        for l in probes:
            ref, lid = l.get("container_ref"), l["id"]
            try:
                if ref:
                    self.backend.stop_ref(ref, grace_s=2.0)
                gone = not ref or self.backend.adopt(ref) is None
                error = None
            except (OSError, ValueError, RuntimeError, NotImplementedError) as exc:
                gone, error = False, str(exc)
            with self.db.transaction():
                current = self.db.get(lid)
                if not current or current["state"] != "stopping":
                    continue
                if gone:
                    final = current.get("stop_final") or "lost"
                    self.db.update(lid, state=final, ended_at=now, measured_gb=0, wait_reason=None, ctl=None, stop_error=None)
                    self.db.event(lid, "cancel" if final == "cancelled" else final,
                                  f"{l['name']} {final} (container gone)", now)
                else:
                    self.db.update(lid, stop_error=error, wait_reason=error or "waiting for the container to stop")

    def _tick(self, now):
        db = self.db
        for l in db.all(("paused_stopped",)):
            launch = l["launch"] or {}
            if launch.get("type") in RESTARTABLE_TYPES and not launch.get("restartable"):
                reason = "stopped while paused; job is not restartable"
                db.update(l["id"], state="failed", ended_at=now, reason=reason, wait_reason=None, eta=None)
                db.event(l["id"], "fail", f"{l['name']}: {reason}", now)
        self._pause(now)
        inp = self.sched_input(now)
        out = schedule(inp)
        byid = {l["id"]: l for l in inp["leases"]}
        ended = set(out["fail"]) | set(out["expire"])
        for lid, why in out["fail"].items():
            db.update(lid, state="failed", ended_at=now, reason=why, wait_reason=None, eta=None)
            db.event(lid, "fail", f"{byid[lid]['name']}: {why}", now)
        for lid in out["expire"]:
            why = out["expire_why"].get(lid, "not started by give_up_at")
            db.update(lid, state="expired", ended_at=now, reason=why, wait_reason=None, eta=None)
            db.event(lid, "expire", f"{byid[lid]['name']} expired before it could start: {why}", now)
        for grant in out["grants"]:
            self._grant(byid[grant["id"]], grant, now)
        for lid, cpu in out["cpu_rebalance"].items():
            l = byid[lid]
            db.update(lid, cpu_alloc=float(cpu))
            if not is_foreground(l):
                db.add_cmd(l["machine"], lid, {"id": lid, "op": "set_cpu", "cpu": cpu}, now)
            elif l.get("ctl") not in ("suspend", "resume", "stop"):
                self._control(l, "set_cpu", now, cpu=cpu)
            db.event(lid, "cpu", f"{l['name']} elastic cpu -> {cpu:g}", now)
        for lid in out["resumes"]:
            l = self._require(lid)
            self._control(l, "resume", now)
            db.event(lid, "resume", f"{l['name']} resume requested", now)
        granted = {g["id"] for g in out["grants"]}
        for l in inp["leases"]:
            lid = l["id"]
            if lid in ended or lid in granted or l["state"] not in (*CANDIDATE, "paused_suspended"):
                continue
            wait, eta = out["waiting"].get(lid), out["eta"].get(lid)
            if wait != l.get("wait_reason") or eta != l.get("eta"):
                db.update(lid, wait_reason=wait, wait_cause=util.classify_wait(wait), eta=eta)
        self.last_input, self.last_out = inp, out
        self.tick_error = None
        if self._last_prune is None or now - self._last_prune >= 900:
            self._last_prune = now
            rules = self.cfg["broker"]
            db.prune(now, rules["history_days"] * 86400, rules["metrics_days"] * 86400)
        self._record_samples(now)

    def tick(self):
        if self.stop_evt.is_set():
            return
        with self.tick_lock:
            try:
                now = self.now()
                with self.db.transaction():
                    self._detect_resume(now)
                    stops = self._foreground_stops(now)
                self._stop_containers(stops, now)
                with self.db.transaction():
                    self._tick(now)
                self._dispatch_notifications()
            except Exception as exc:
                self.note_error("scheduler tick", exc)
        self.notify_state()
        self.wake_sync_pending()

    def wake_sync_pending(self):
        for name, link in self.links.items():
            if self.db.has_pending_cmds(name):
                # A link's periodic exchange retransmits unacknowledged commands.
                if getattr(link, "last_sent_seq", None) != self.db.max_seq(name):
                    link.last_sent_seq = self.db.max_seq(name)
                    link.wake.set()

    def _dispatch_notifications(self):
        if self.stop_evt.is_set():
            return
        with self.db.lock:
            jobs = self._claim_notifications()
        for lease in jobs:
            t = threading.Thread(target=self._notify_t3, args=(lease,), daemon=True, name="bouncer-t3-notify")
            with self.db.lock:
                self._notify_threads.add(t)
            t.start()

    def _claim_notifications(self):
        rows = self.db.q("SELECT * FROM leases WHERE notify='t3' AND notified=0 AND "
                         "state IN ('done','failed','cancelled','expired','lost')")
        leases = []
        for row in rows:
            l = self.db._row(row)
            if l["id"] not in self._notifying:
                self._notifying.add(l["id"])
                leases.append(l)
        return leases

    def _resolve_t3_cli(self):
        configured = (self.cfg["integrations"]["t3"].get("cli") or "").strip()
        if configured:
            return shutil.which(configured) or configured
        return shutil.which("t3")

    def _notify_t3(self, lease):
        lid = lease["id"]
        succeeded = False
        invalid_thread = False
        try:
            thread = lease.get("t3_thread")
            if not isinstance(thread, str) or not _T3_THREAD_RE.fullmatch(thread):
                invalid_thread = True
                result = "T3 notification skipped (invalid t3_thread)"
            else:
                cli = self._resolve_t3_cli()
                if not cli:
                    raise FileNotFoundError("t3 CLI not found")
                start = lease["started_at"] if lease["started_at"] is not None else lease["created_at"]
                elapsed = util.fmt_dur((lease["ended_at"] or self.now()) - start)
                name = " ".join(lease["name"].split())
                exit_code = lease["exit_code"] if lease["exit_code"] is not None else "unknown"
                message = (f"Bouncer {name} ({lid}) {lease['state']}, exit {exit_code}, "
                           f"duration {elapsed}. Logs: bouncer show {lid} --log 100")
                subprocess.run([cli, "thread", "send", "--", thread, message], timeout=15, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                succeeded = True
                result = "T3 notification sent"
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            result = f"T3 notification failed ({type(exc).__name__})"
        try:
            mark_done = succeeded or invalid_thread or not self.stop_evt.is_set()
            with self.db.transaction():
                if mark_done:
                    self.db.update(lid, notified=1)
                self.db.event(lid, "notify", f"{lease['name']}: {result}", self.now(), machine=lease["machine"])
            self.notify_state()
        except Exception:
            if not self.stop_evt.is_set():
                raise
        finally:
            with self.db.lock:
                self._notifying.discard(lid)
                self._notify_threads.discard(threading.current_thread())

    def view(self, lease):
        if lease is None:
            return None
        fields = ("id", "name", "owner", "actor", "t3_thread", "machine", "kind", "prio", "state", "res", "est_min",
                  "after", "created_at", "queued_at", "granted_at", "started_at", "ended_at", "exit_code", "reason",
                  "wait_reason", "wait_cause", "eta", "peak_gb", "measured_gb", "log", "launch", "session_id",
                  "not_before", "give_up_at", "sig", "retries_left", "retry_count", "gpu_assigned", "cpu_alloc",
                  "waited_s", "notify", "stop_error")
        result = {key: lease.get(key) for key in fields}
        if lease["state"] in CANDIDATE:
            dag = self.last_out["priority"] if self.last_out else {}
            result["eff_prio"] = dag.get(lease["id"], eff_prio(lease, self.now(), self.cfg["sched"]))
        else:
            result["eff_prio"] = lease["prio"]
        result.update(mem_exact=bool(lease["mem_exact"]), mem_soft=bool(lease["mem_soft"]))
        return result

    def show(self, ref, n=30, log=0):
        with self.db.lock:
            lease = self._require(ref)
            view = self.view(lease)
            history = self.db.events(n, lease["id"])
            link = self.links.get(lease["machine"])
        tail = None
        if log and link and not is_foreground(lease):
            result = link.log_tail(lease["id"], log)
            tail = result.get("lines")
            view["log"] = result.get("path") or view["log"]
        return dict(lease=view, history=history, log_tail=tail)

    def _machine_view(self, m, jobs, now):
        led = self.last_out["ledger"].get(m, {})
        mi = self.last_input["machines"].get(m, {})
        link = self.links[m]
        state = link.state
        cfg = self.cfg["machines"][m]
        mem, cpu = state.get("mem") or {}, state.get("cpu") or {}
        gpu_holders, slot_holders = {}, {}
        for job in jobs:
            gpu = job.get("gpu_assigned")
            if gpu and job["state"] in ACTIVE:
                gpu_holders.setdefault(gpu, []).append(job)
            for slot in job["res"].get("slots") or ():
                slot_holders.setdefault(slot, []).append(job["id"])
        gpus = []
        for g in mi.get("gpus", []):
            holders = gpu_holders.get(g["id"], [])
            gpus.append({k: g.get(k) for k in ("id", "name", "total_mb", "used_mb", "util")} |
                        dict(holders=[j["id"] for j in holders], shared=any(j["res"].get("vram_share") for j in holders)))
        slots = {name: dict(cap=cfg["slots"].get(name, 1), used=len(led.get("slots", {}).get(name, [])),
                            holders=slot_holders.get(name, []))
                 for name in dict.fromkeys([*cfg["slots"], *led.get("slots", {})])}
        return dict(type=cfg["type"], os=state.get("os"), reachable=bool(mi.get("reachable")), note=mi.get("unreach_note"),
                    mem=dict(basis=mem.get("basis"), total_gb=mem.get("total_gb"), used_gb=mem.get("used_gb"),
                             cap_gb=led.get("cap_mem"), reserved_gb=led.get("reserved"),
                             unmanaged_gb=led.get("unmanaged"), free_gb=led.get("free")),
                    cpu=dict(count=cpu.get("count"), cap=led.get("cpu_cap"), base=led.get("cpu_base"),
                             reserved=led.get("cpu_reserved"), load=cpu.get("load"), util_pct=cpu.get("util_pct")),
                    gpus=gpus, slots=slots, disks=mi.get("disks", {}), disk_gates=cfg["disk_gates"],
                    psi=state.get("psi"), holds=self.last_input["holds"].get(m, []),
                    pause_trigger=state.get("pause_trigger") or dict(active=False, what=None, since=None, quiet_since=None),
                    holders=[j["id"] for j in jobs if j["state"] in ACTIVE],
                    unmanaged_top=state.get("unmanaged_top") or [],
                    link=dict(mode=cfg["type"], node_version=state.get("node_version"), last_sync_at=link.last_ok,
                              state_age_s=round(now - link.last_ok, 1) if link.last_ok is not None else None,
                              errors=(state.get("errors") or []) + ([link.last_error] if link.last_error else [])))

    def status(self):
        if self.last_out is None:
            self.tick()
        with self.db.lock:
            now = self.now()
            if self.last_out is None:
                return dict(version=__version__, now=now, ver=self.state_ver, timezone=util.timezone_name(),
                            config_error=self.config_error, tick_error=self.tick_error, machines={}, running=[], queue=[],
                            recent=[], lanes={}, usage={}, manual_holds=self.db.holds(), peaks={})
            leases = self.db.active_leases()
            running = [self.view(l) for l in leases if l["state"] in ACTIVE]
            waiting = [self.view(l) for l in leases if l["state"] in CANDIDATE]
            downstream = self.last_out["downstream"]
            waiting.sort(key=lambda l: (-l["eff_prio"], -downstream.get(l["id"], 0), l["queued_at"], util.lease_num(l["id"])))
            return dict(version=__version__, now=now, timezone=self.cfg["broker"]["timezone"], ver=self.state_ver,
                        config_error=self.config_error, tick_error=self.tick_error,
                        machines={m: self._machine_view(m, [l for l in leases if l["machine"] == m and
                                                           l["state"] in (*ACTIVE, "paused_stopped")], now)
                                  for m in self.links},
                        lanes={lane: dict(cap=self.cfg["lanes"][lane], used=sum(bool(l["res"].get(lane)) for l in running))
                               for lane in ("claude", "codex")}, usage=self.last_input["usage"], manual_holds=self.db.holds(),
                        running=running, queue=waiting, recent=[self.view(l) for l in self.db.recent_terminal()],
                        peaks=self.last_input["peaks"])

    def _record_samples(self, now):
        leases = self.db.active_leases()
        for m in self.links:
            jobs = [l for l in leases if l["machine"] == m]
            view = self._machine_view(m, jobs, now)
            cpu, mem = view["cpu"], view["mem"]
            self.db.sample(dict(ts=now, machine=m, mem_used_gb=mem["used_gb"], mem_reserved_gb=mem["reserved_gb"],
                                mem_cap_gb=mem["cap_gb"], cpu_load=cpu["load"][0] if cpu["load"] else None,
                                cpu_reserved=cpu["reserved"], gpu_util=[g["util"] for g in view["gpus"]],
                                vram_used_mb=[g["used_mb"] for g in view["gpus"]],
                                running=sum(l["state"] in ACTIVE for l in jobs),
                                queued=sum(l["state"] in CANDIDATE for l in jobs), reachable=view["reachable"]))

    def denials(self, n=100):
        try:
            with paths.denials_path().open(encoding="utf-8", errors="replace") as f:
                lines = deque(f, maxlen=n)
        except FileNotFoundError:
            return []
        out = []
        for line in lines:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                out.append(item)
        return out

    def reload(self, actor="broker"):
        with self.reload_lock:
            try:
                cfg, raw = config.read()
                if str(paths.broker_endpoint(cfg["broker"]["listen"])) != str(paths.broker_endpoint(self.cfg["broker"]["listen"])):
                    raise config.ConfigError("[broker] listen changes require restarting the daemon")
                with self.tick_lock, self.db.lock:
                    old, new = self.cfg["machines"], cfg["machines"]
                    transport = ("type", "host", "ssh_args", "bouncer_cmd")
                    replace = {m for m in old if m not in new or any(old[m].get(k) != new[m].get(k) for k in transport)}
                    active = {l["machine"] for l in self.db.active_leases() if l["machine"] != "auto"}
                    if replace & active:
                        raise config.ConfigError(f"cannot change the node link for active machines: {', '.join(sorted(replace & active))}")
                    if cfg["local_machine"] != self.cfg["local_machine"]:
                        raise config.ConfigError("changing the local machine name requires restarting the daemon")
                    retired = [self.links[m] for m in replace]
                    kept = {m: link for m, link in self.links.items() if m not in replace}
                    # A running broker always keeps its in-process node through reload.
                    added = {m: SshLink(self, m) for m in new if m not in kept}
                    for link in retired:
                        link.closed.set()
                    self.cfg = cfg
                    self.links = {**kept, **added}
                    self.config_error = None
                    util.set_timezone(cfg["broker"]["timezone"])
                    self._last_prune = None
                for link in retired:
                    link.close()
                if self._started:
                    for link in added.values():
                        link.start()
                config.save_last_good(raw)
                self.db.event(None, "config", "config reloaded", self.now(), actor=actor)
            except (config.ConfigError, OSError, ValueError) as exc:
                self.config_error = str(exc)
                self.db.event(None, "config", f"reload rejected: {exc}", self.now(), actor=actor)
                self.notify_state()
                return {"ok": False, "config_error": self.config_error}
        self.tick()
        self.wake_sync()
        return {"ok": True, "config_error": None}
