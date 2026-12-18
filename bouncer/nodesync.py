"""Broker-side node links and reconciliation for protocol v2."""
from __future__ import annotations

import copy
import json
import os
import queue
import re
import shlex
import subprocess
import threading
import time

from . import paths
from .platform import get_backend
from .sched import ACTIVE, CANDIDATE

MAX_LINE = 16 * 1024 * 1024
BACKOFF = (1, 2, 5, 10, 30)


class SyncError(Exception):
    pass


class NodeLink:
    def __init__(self, broker, machine):
        self.broker = broker
        self.db = broker.db
        self.machine = machine
        self.state = {}
        self.last_ok = None
        self.last_error = None
        self.fail_since = None
        self.last_wake = None
        self.gpu_baseline = {}
        self.wake = threading.Event()
        self.closed = threading.Event()
        self.thread = None
        self.detached = True
        self._ack_warning = None
        self._last_state_seq = None

    BOOT_TIME_TOLERANCE_S = 60

    @property
    def cfg(self):
        return self.broker.cfg

    @property
    def settings(self):
        return self.cfg["machines"][self.machine]

    def start(self):
        self.thread = threading.Thread(target=self._loop, name=f"bouncer-node-{self.machine}", daemon=True)
        self.thread.start()

    def close(self):
        self.closed.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=5)

    def interval(self):
        cfg = self.cfg["sync"]
        if self.db.has_pending_cmds(self.machine):
            return cfg["active_interval_s"]
        if any(l["machine"] == self.machine for l in self.db.all(ACTIVE)):
            return cfg["busy_interval_s"]
        return cfg["interval_s"]

    def build_request(self, now, empty=False):
        with self.db.lock:
            settings = self.settings
            hold = next((h for h in self.db.holds() if h["machine"] == self.machine), None)
            trees = set()
            for lease in self.db.active_leases():
                if lease["machine"] not in (self.machine, "auto"):
                    continue
                tree = (lease.get("res") or {}).get("worktree")
                if tree:
                    trees.add(tree)
            usage = self.cfg["usage"]
            config = {k: settings[k] for k in ("occupy", "poll_s")}
            config.update(pause_on=settings.get("pause_on") or {}, worktrees=sorted(trees),
                          disks=list(settings["disk_gates"]), claude_cmd=usage["claude_cmd"],
                          codex_cmd=usage["codex_cmd"], log_dir=settings["log_dir"] or None)
            return {"t": "sync", "v": 2, "broker_epoch": self.broker.epoch, "broker_time": now,
                    "holds": {"manual": hold is not None, "reason": hold["reason"] if hold else None},
                    "config": config, "commands": [] if empty else self.db.cmds_after(self.machine)}

    def _event(self, lease, kind, msg, now):
        self.db.event(lease, kind, msg, now, machine=self.machine, actor="node")

    def fail(self, reason, now):
        with self.db.lock:
            if self.closed.is_set():
                return
            changed = self.last_error != reason or self.fail_since is None
            self.last_error = reason
            if self.fail_since is None:
                self.fail_since = now
                self._event(None, "node", f"{self.machine}: {reason}", now)
        if changed:
            self.broker.notify_state()
        self.maybe_wake(now)

    def maybe_wake(self, now):
        settings = self.cfg["machines"].get(self.machine, {})
        cmd = settings.get("wake_cmd")
        sync = self.cfg["sync"]
        if not cmd or self.fail_since is None or now - self.fail_since < sync["wake_after_s"]:
            return
        if self.last_wake is not None and now - self.last_wake < sync["wake_every_s"]:
            return
        if not any(l["machine"] in (self.machine, "auto") for l in self.db.all(CANDIDATE)):
            return
        self.last_wake = now
        self._event(None, "node", f"{self.machine}: running wake command with work queued", now)

        def wake():
            try:
                subprocess.run(cmd, shell=True, timeout=30, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError) as exc:
                if not self.closed.is_set():
                    self._event(None, "node", f"{self.machine}: wake failed ({type(exc).__name__})", self.broker.now())

        threading.Thread(target=wake, name="bouncer-node-wake", daemon=True).start()

    def ingest_state(self, state, now):
        if not isinstance(state, dict) or state.get("t") != "state" or state.get("v") != 2:
            raise SyncError("expected a v2 node state")
        if state.get("node_alive") is False:
            self.fail("node daemon is down", now)
            return False
        if float(state.get("state_age_s") or 0) > self.cfg["sync"]["node_stale_s"]:
            self.fail("node state is stale", now)
            return False
        state = self.to_broker_time(state, now)
        with self.db.transaction():
            if self.closed.is_set():
                return False
            previous = self.state
            prev_state_seq = self._last_state_seq
            self.state = state
            try:
                if self.detached:
                    jobs = {j["id"]: j for j in state.get("jobs", [])}
                    self._seed_next_id(jobs, now)
                    issued = self.db.max_seq(self.machine)
                    db_acked = self.db.acked(self.machine)
                    ack = state.get("acked_seq")
                    ours = state.get("broker_epoch") == self.broker.epoch
                    inst = state.get("node_instance_id")
                    inst = inst if isinstance(inst, str) and inst else None
                    state_seq = state.get("state_seq")
                    state_seq = state_seq if type(state_seq) is int and state_seq >= 0 else None
                    if not (ours and type(ack) is int and 0 <= ack <= issued):
                        warning = (state.get("broker_epoch"), ack)
                        if warning != self._ack_warning:
                            self._event(None, "node", f"{self.machine}: ignored invalid acknowledgement {ack!r}", now)
                            self._ack_warning = warning
                        self.state = previous
                        return False
                    prev_inst = self.db.kv_get(f"node_instance:{self.machine}")
                    retired = self.db.kv_get(f"node_retired_instances:{self.machine}", [])
                    if inst is not None:
                        if inst != prev_inst:
                            if inst in retired:
                                self.state = previous
                                return False
                            if prev_inst is not None:
                                retired = ([prev_inst] + [x for x in retired if x != prev_inst])[:16]
                                self.db.kv_set(f"node_retired_instances:{self.machine}", retired)
                            if ack < db_acked:
                                self._event(None, "node",
                                            f"{self.machine}: node state reset detected; resyncing from seq {ack} (was {db_acked})",
                                            now)
                                self.db.reset_ack(self.machine, ack)
                            self.db.kv_set(f"node_instance:{self.machine}", inst)
                            self._last_state_seq = state_seq
                            self.apply_state(state, jobs, now, ack)
                            self.db.ack(self.machine, ack)
                            self._ack_warning = None
                        else:
                            if (state_seq is not None and self._last_state_seq is not None
                                    and state_seq <= self._last_state_seq) or ack < db_acked:
                                # A push captured before a newer state or ack arrived out of order.
                                self.state = previous
                                return False
                            if state_seq is not None:
                                self._last_state_seq = state_seq
                            self.apply_state(state, jobs, now, ack)
                            self.db.ack(self.machine, ack)
                            self._ack_warning = None
                    else:
                        if ack < db_acked:
                            # Legacy/fake node without node_instance_id: reject lower ack as stale push.
                            self.state = previous
                            return False
                        self.apply_state(state, jobs, now, ack)
                        self.db.ack(self.machine, ack)
                        self._ack_warning = None
                if self.last_ok is None or self.fail_since is not None:
                    self._event(None, "node", f"{self.machine}: node connected", now)
            except Exception:
                self.state = previous
                self._last_state_seq = prev_state_seq
                raise
            self.last_ok, self.fail_since, self.last_error = now, None, None
        self.broker.node_changed()
        return True

    @staticmethod
    def to_broker_time(state, now):
        if not isinstance(state.get("now"), (int, float)):
            return state
        state = copy.deepcopy(state)
        skew = now - state["now"]
        state["now"] = now

        def shift(d, key):
            if isinstance(d.get(key), (int, float)):
                d[key] += skew

        for section, keys in (("pause_trigger", ("since", "quiet_since")), ("codex", ("resets_at", "read_at")),
                              ("meas", ("gpu_at", "codex_at", "occupancy_at"))):
            for key in keys:
                shift(state.get(section) or {}, key)
        shift(state, "claude_blocked_until")
        for job in state.get("jobs", []):
            for key in ("started", "ended", "launched_at"):
                if key in job:
                    job[f"{key}_node"] = job[key]
                    shift(job, key)
            shift(job.get("limit_hit") or {}, "resets_at")
        return state

    def log_tail(self, lease_id, lines):
        return {"lines": None, "path": None}

    def machine_input(self, now):
        st, settings = self.state, self.settings
        mem = st.get("mem") or {}
        reachable = self.last_ok is not None and self.last_error is None
        note = self.last_error
        if self.last_ok is None and not note:
            note = "no node state yet"
        elif self.last_ok is not None and now - self.last_ok > self.cfg["sync"]["node_stale_s"]:
            reachable, note = False, "node state is stale"
        if reachable and (not mem.get("known") or mem.get("limit_gb") is None):
            reachable, note = False, "node memory measurement is unavailable"
        gpus = {}
        gpu_vram, stats = dict(settings["gpu_vram_gb"]), {}
        measured = sorted((g for g in st.get("gpus") or [] if g.get("index") is not None), key=lambda g: g["index"])
        names = settings["gpus"]
        active = [l for l in self.db.all(ACTIVE) if l["machine"] == self.machine]
        busy = {l.get("gpu_assigned") or (l.get("res") or {}).get("gpu") for l in active}
        by_index = {gpu["index"]: gpu for gpu in measured}
        if names == "auto":
            devices = {f"gpu{index}": gpu for index, gpu in by_index.items()}
        else:
            devices = {}
            for position, name in enumerate(names):
                match = re.fullmatch(r"gpu(\d+)", name)
                index = int(match.group(1)) if match else position
                if index in by_index:
                    devices[name] = by_index[index]
        for name, gpu in devices.items():
            total, used = (gpu.get(key) or 0 for key in ("total_mb", "used_mb"))
            total_gb, used_gb = total / 1024, used / 1024
            if total:
                gpu_vram[name] = total_gb
            if name not in busy:
                self.gpu_baseline[name] = used_gb
            elif name in self.gpu_baseline:
                self.gpu_baseline[name] = min(self.gpu_baseline[name], used_gb)
            stats[name] = dict(total_gb=total_gb, used_gb=used_gb, free_gb=max(0, total_gb - used_gb),
                               baseline_used_gb=self.gpu_baseline.get(name, used_gb))
            gpus[name] = dict(gpu, id=name)
        for name in names if names != "auto" else ():
            gpus.setdefault(name, dict(id=name, name=name, total_mb=round(gpu_vram.get(name, 0) * 1024),
                                       used_mb=None, util=None))
        cpu = st.get("cpu") or {}
        return dict(reachable=reachable, unreach_note=note, detached=self.detached,
                    os=st.get("os"), cap_mem=round(max(0, (mem.get("limit_gb") or 0) - settings["mem_reserve_gb"]), 2),
                    used_gb=mem.get("used_gb") or 0, cpu_count=cpu.get("count"), load=cpu.get("load"),
                    psi=st.get("psi"), disks=st.get("disks") or {}, occupancy=st.get("occupancy") or {},
                    measured={l["id"]: l.get("measured_gb") or 0 for l in active},
                    gpu_vram_gb=gpu_vram, gpu_stats=stats, gpus=list(gpus.values()))

    def pause_hold(self, now):
        g = self.state.get("pause_trigger") or {}
        quiet = (self.settings.get("pause_on") or {}).get("quiet_min", 0) * 60
        if g.get("active"):
            return dict(kind="game", reason=f"pause trigger active ({g.get('what') or 'unknown'})", since=g.get("since"),
                        blocks_resume=True)
        since = g.get("quiet_since")
        if since is not None and now - since < quiet:
            left = int((quiet - (now - since)) // 60) + 1
            return dict(kind="game", reason=f"pause trigger quiet period, {left}m to go", since=since, blocks_resume=True)
        return None

    def apply_state(self, st, jobs, now, acked):
        db = self.db
        boot_id = st.get("boot_id")
        boot_id = boot_id if isinstance(boot_id, str) and boot_id.strip() else None
        boot = st.get("boot_time")
        prev_id = db.kv_get(f"boot_id:{self.machine}")
        prev = db.kv_get(f"boot:{self.machine}")
        if boot_id:
            rebooted = bool(prev_id) and boot_id != prev_id
            db.kv_set(f"boot_id:{self.machine}", boot_id)
            if boot:
                db.kv_set(f"boot:{self.machine}", boot)
        else:
            # Wall-clock boot_time fallback: generous tolerance avoids false reboots on NTP/clock drift.
            rebooted = (bool(prev) and isinstance(boot, (int, float)) and bool(boot)
                        and boot > prev + self.BOOT_TIME_TOLERANCE_S)
            if boot:
                db.kv_set(f"boot:{self.machine}", boot)
        if rebooted:
            why = "boot_id changed" if boot_id else "boot_time changed"
            self._event(None, "node", f"{why}: node rebooted", now)
        self._usage_from_state(st, jobs, now)

        for l in db.all(["granted", "running", "paused_suspended", "stopping"]):
            if l["machine"] != self.machine or (l.get("launch") or {}).get("type") == "foreground":
                continue
            pending = (l.get("ctl_seq") or 0) > acked
            j = jobs.get(l["id"])
            if l["state"] == "stopping":
                self._map_stopping(l, j, pending, st, rebooted, now)
                continue
            if j is None:
                if rebooted:
                    self._lost(l, "node rebooted; the job is gone", now)
                elif not pending:
                    self._lost(l, "node no longer reports the job", now)
                continue
            self._map_job(l, j, pending, now)

        # terminal leases: drop the node's record (forget) once the job is finished there; make sure a
        # cancelled lease's job is really stopped
        for l in db.q("SELECT * FROM leases WHERE machine=? AND forgotten=0 "
                      "AND json_extract(launch, '$.type') != 'foreground' "
                      "AND state IN ('done','failed','cancelled','lost','expired')", self.machine):
            l = db._row(l)
            j = jobs.get(l["id"])
            pending = (l.get("ctl_seq") or 0) > acked
            if j is None:
                db.update(l["id"], forgotten=1)
            elif j.get("state") in ("exited", "launch_failed", "lost", "stopped", "launch_deferred"):
                db.add_cmd(self.machine, l["id"], {"op": "forget", "id": l["id"]}, now)
                db.update(l["id"], forgotten=1)
            elif l["state"] == "cancelled" and not pending:
                seq = db.add_cmd(self.machine, l["id"], {"op": "stop", "id": l["id"], "reason": "lease cancelled"}, now)
                db.update(l["id"], ctl_seq=seq, ctl="stop")

    def _seed_next_id(self, jobs, now):
        """never hand out an id the node still has a job under (it kept jobs across a broker database reset)"""
        top = max((int(m.group(1)) for m in (re.fullmatch(r"L(\d+)", i) for i in jobs) if m), default=0)
        if top and self.db.kv_get("next_id", 1) <= top:
            self.db.kv_set("next_id", top + 1)
            self._event(None, "next-id", f"node reports job L{top:04d}: next lease id is now L{top + 1:04d}", now)

    STOP_RETRY_S = 60

    def _map_stopping(self, l, j, pending, st, rebooted, now):
        """A stop was sent. The lease keeps everything it held until the node says the job is gone."""
        db = self.db
        if pending and not rebooted:
            return                                   # the stop (or an earlier launch) is not acked yet
        if j is None or (j.get("state") in ("exited", "lost", "launch_failed", "stopped", "launch_deferred")
                         and not j.get("leftover_pids")):
            final = l.get("stop_final") or "cancelled"
            f = dict(state=final, ended_at=now, measured_gb=0, stop_error=None, wait_reason=None, ctl=None)
            if final in ("done", "failed") and l.get("exit_code") is not None:
                f["exit_code"] = l["exit_code"]
            elif j and j.get("state") == "exited":
                f["exit_code"] = j.get("exit_code")
            if final == "cancelled":
                f["reason"] = "cancelled (stopped)"
            db.update(l["id"], **f)
            kind = {"failed": "fail", "cancelled": "cancel"}.get(final, final)
            self._event(l["id"], kind, f"{l['name']} {final} (exit {f.get('exit_code')}; container gone)", now)
            return
        err = next((e for e in (st.get("errors") or []) if str(e).startswith(l["id"] + ":")), None)
        since = now - (l.get("stop_first_at") or now)
        tries = l.get("stop_tries") or 1
        f = {"wait_reason": f"stopping for {int(since)}s, {tries} stop attempt(s), job still {j.get('state')}"
                            + (f"; node error: {err}" if err else "")}
        if err != l.get("stop_error"):
            f["stop_error"] = err
        if now - (l.get("stop_at") or 0) >= self.STOP_RETRY_S:
            seq = db.add_cmd(self.machine, l["id"], {"op": "stop", "id": l["id"], "reason": "stop retry"}, now)
            f.update(stop_at=now, stop_tries=tries + 1, ctl_seq=seq, ctl="stop", ctl_at=now)
            self._event(l["id"], "stop-retry", f"{l['name']} still alive after the stop; stop sent again (attempt {tries + 1})"
                     + (f" after error: {err}" if err else ""), now)
        db.update(l["id"], **f)

    def _map_job(self, l, j, pending, now):
        db = self.db
        if j.get("attempt") is not None and j["attempt"] < (l.get("attempt") or 1):
            return
        js = j.get("state")
        f = {}
        if j.get("session_id"):
            f["session_id"] = j["session_id"]
        if j.get("log"):
            f["log"] = j["log"]
        if j.get("measured_gb") is not None:
            f["measured_gb"] = j["measured_gb"]
        if j.get("peak_gb") is not None:
            f["peak_gb"] = max(j["peak_gb"], l.get("peak_gb") or 0)
        if pending:
            db.update(l["id"], **f)
            return
        if js == "launch_deferred":
            self._deferred(l, j, f, now)
            return
        if js == "stopped" and l.get("ctl") in ("launch", "relaunch") and now - (l.get("ctl_at") or 0) < 60 and l["state"] == "granted":
            db.update(l["id"], **f)          # a stale "stopped" right after a relaunch was acked: not reflected yet, wait (60 s)
            return
        if js == "starting":
            if l["state"] != "granted":
                f["state"] = "running"
        elif js == "running":
            if l.get("ctl") in ("resume", "launch", "relaunch", "cpu"):
                f["ctl"] = None
            if l["state"] != "running":
                f.update(state="running", started_at=j.get("started") or l.get("started_at") or now)
                self._event(l["id"], "start", f"{l['name']} running", now)
            f.setdefault("started_at", l.get("started_at") or j.get("started") or now)
        elif js == "suspended":
            if l["state"] != "paused_suspended":
                f.update(state="paused_suspended", paused_at=now, ctl=None)
                self._event(l["id"], "pause", f"{l['name']} suspended ({j.get('reason') or 'paused'})", now)
        elif js == "stopped":
            f.update(state="paused_stopped", paused_at=now, reason=j.get("reason") or "stopped",
                     ctl=None, measured_gb=0)
            self._event(l["id"], "pause", f"{l['name']} stopped ({j.get('reason') or 'paused'}); will relaunch in resume mode", now)
        elif js == "exited" and j.get("leftover_pids"):
            seq = db.add_cmd(self.machine, l["id"], {"op": "stop", "id": l["id"], "reason": "cleanup after exit"}, now)
            final = "done" if j.get("exit_code") == 0 else "failed"
            f.update(state="stopping", exit_code=j.get("exit_code"), stop_final=final, stop_at=now, stop_first_at=now,
                     stop_tries=1, ctl="stop", ctl_seq=seq, ctl_at=now)
        elif js == "exited":
            ec = j.get("exit_code")
            lh = j.get("limit_hit")
            f.update(ended_at=j.get("ended") or now, exit_code=ec)
            if ec == -1 and not lh and l.get("ctl") in ("stop", "stop_resumable"):
                # killed by our own stop: not a failure
                if l.get("ctl") == "stop_resumable":
                    f.update(state="paused_stopped", paused_at=now, reason="manual hold", ctl=None, measured_gb=0)
                    self._event(l["id"], "pause", f"{l['name']} stopped by the manual hold; will relaunch in resume mode", now)
                else:
                    f.update(state="cancelled", reason="stopped by the broker", measured_gb=0)
                    self._event(l["id"], "cancel", f"{l['name']} stopped by the broker (exit -1)", now)
            elif lh and l.get("on_limit") == "resume" and l.get("launch", {}).get("type") in ("claude", "codex"):
                f.update(state="paused_stopped", paused_at=now, reason=f"usage limit ({lh.get('kind')}) hit",
                         measured_gb=0, ctl=None)
                if lh.get("kind") == "codex":            # no claude block applies to a codex lane: hold its own relaunch
                    ra = lh.get("resets_at")
                    f["not_before"] = (ra + self.cfg["usage"]["claude_resume_margin_min"] * 60) if ra else \
                        now + self.cfg["usage"]["unparsed_limit_block_min"] * 60
                self._event(l["id"], "limit", f"{l['name']} hit the {lh.get('kind')} limit; relaunches in resume mode after reset", now)
            elif ec != 0 and not lh and (l.get("retries_left") or 0) > 0:
                left = int(l["retries_left"]) - 1
                rcnt = int(l.get("retry_count") or 0) + 1
                backoff = min(60.0, 5.0 * rcnt)
                f.update(state="queued", retries_left=left, retry_count=rcnt, not_before=now + backoff,
                         granted_at=None, started_at=None, ended_at=None, ctl=None, measured_gb=0,
                         reason=f"retry {rcnt} after exit {ec}")
                db.add_cmd(self.machine, l["id"], {"op": "forget", "id": l["id"]}, now)
                self._event(l["id"], "retry", f"{l['name']} exited {ec}; auto-retrying ({rcnt}, {left} left) in {int(backoff)}s", now)
            else:
                f["state"] = "done" if ec == 0 else "failed"
                f["reason"] = None if ec == 0 else f"exit code {ec}"
                if lh:
                    f["reason"] = f"usage limit hit ({lh.get('kind')}), not resumable"
                started = j.get("started") or l.get("started_at")
                ended = f.get("ended_at")
                dur_s = round(ended - started, 2) if (f["state"] == "done" and started and ended and ended > started) else None
                pk = f.get("peak_gb") or l.get("peak_gb") or 0.0
                if pk > 0 or dur_s:
                    db.add_peak(l["kind"], pk, l["id"], now, machine=self.machine, sig=l.get("sig"), dur_s=dur_s)
                self._event(l["id"], "done" if f["state"] == "done" else "fail", f"{l['name']} {f['state']} (exit {ec}, peak {f.get('peak_gb')} GB)", now)
        elif js == "lost":
            db.update(l["id"], **f)
            self._lost(l, j.get("reason") or "node reports the job lost", now)
            return
        elif js == "launch_failed":
            f.update(state="failed", ended_at=now, reason=f"launch failed: {j.get('reason')}")
            self._event(l["id"], "fail", f"{l['name']} launch failed: {j.get('reason')}", now)
        db.update(l["id"], **f)

    def _deferred(self, l, j, f, now):
        """the node refused a (re)launch at its gate (reason e.g. "codex limit"): a usage block, not a failure.
        The lease goes back to waiting and is retried after the window allows."""
        db = self.db
        why = j.get("reason") or "launch deferred"
        codex = (self.state or {}).get("codex") or {}
        until = codex.get("resets_at") if "codex" in why.lower() else None
        if not isinstance(until, (int, float)) or until <= now:
            until = now + self.cfg["usage"]["unparsed_limit_block_min"] * 60
        else:
            until += self.cfg["usage"]["claude_resume_margin_min"] * 60
        relaunch = l.get("ctl") == "relaunch"
        f.update(state="paused_stopped" if relaunch else "queued", not_before=until, ctl=None, measured_gb=0,
                 granted_at=None if not relaunch else l.get("granted_at"),
                 reason=f"launch deferred: {why}")
        db.update(l["id"], **f)
        if not relaunch:
            db.add_cmd(self.machine, l["id"], {"op": "forget", "id": l["id"]}, now)     # so the next launch isn't a no-op
        self._event(l["id"], "deferred", f"{l['name']} launch deferred by the node ({why}); retry after {int(until - now)}s", now)

    def _lost(self, l, why, now):
        db = self.db
        self._event(l["id"], "lost", f"{l['name']} lost: {why}", now)
        if l.get("on_limit") == "resume" and (l.get("launch") or {}).get("type") in ("claude", "codex"):
            db.update(l["id"], state="paused_stopped", paused_at=now, reason=f"lost ({why}); resuming",
                      measured_gb=0, ctl=None)
            self._event(l["id"], "resume-queued", f"{l['name']} will be relaunched in resume mode", now)
        else:
            db.update(l["id"], state="lost", ended_at=now, reason=why, measured_gb=0)

    # ---- usage blocks ---------------------------------------------------------------------
    @staticmethod
    def _attempt_key(j):
        """a relaunch keeps `started`; the attempt number (or launch time) is what changes"""
        for k in ("attempt", "launched_at_node", "launched_at"):
            if j.get(k) is not None:
                return j[k]
        return j.get("started_node", j.get("started"))

    def _usage_from_state(self, st, jobs, now):
        db = self.db
        sc = self.cfg["usage"]
        blocks = db.kv_get(f"limit_blocks:{self.machine}", {})
        for jid, j in jobs.items():
            lh = j.get("limit_hit")
            if not lh or lh.get("kind") == "codex":
                continue                               # a Codex limit never blocks Claude lanes; codex gating uses the node's rate limits
            if jid in blocks and blocks[jid].get("seen_for") == [self._attempt_key(j), lh.get("kind")]:
                continue
            if lh.get("resets_at"):
                until, note = lh["resets_at"], f"{lh.get('kind')} limit, resets {lh.get('resets_text') or ''}".strip()
            else:
                until = now + sc["unparsed_limit_block_min"] * 60
                note = f"limit message could not be parsed ({lh.get('kind')}), blocked {sc['unparsed_limit_block_min']} min"
            blocks[jid] = {"until": until, "note": note, "seen_for": [self._attempt_key(j), lh.get("kind")]}
            self._event(jid, "limit", note, now)
        blocks = {k: v for k, v in blocks.items() if v["until"] > now - 600}
        db.kv_set(f"limit_blocks:{self.machine}", blocks)
        node_until = st.get("claude_blocked_until")
        db.kv_set(f"claude_until:{self.machine}", node_until)
        db.kv_set(f"codex_usage:{self.machine}", st.get("codex") or {})

    def usage(self, now):
        db = self.db
        until, note = None, ""
        slack = self.cfg["usage"]["claude_resume_margin_min"] * 60
        a = db.kv_get(f"claude_until:{self.machine}")
        if a and a + slack > now:
            until, note = a, "node reports a Claude limit"
        for v in db.kv_get(f"limit_blocks:{self.machine}", {}).values():
            if v["until"] + slack > now and (until is None or v["until"] > until):
                until, note = v["until"], v["note"]
        return {"claude_blocked_until": until, "claude_note": note, "codex": db.kv_get(f"codex_usage:{self.machine}", {})}


class LocalLink(NodeLink):
    def __init__(self, broker, machine, runtime=None, backend=None):
        super().__init__(broker, machine)
        self.backend = backend or get_backend()
        if runtime is None:
            try:
                from .node.executor import NodeRuntime
            except ModuleNotFoundError as exc:
                if exc.name not in ("bouncer.node", "bouncer.node.executor"):
                    raise
            else:
                runtime = NodeRuntime(paths.node_dir(), backend=self.backend, now_fn=broker.now)
        self.runtime = runtime
        self.detached = runtime is not None
        self.pushed = threading.Event()
        if runtime is not None:
            runtime.on_change(self._changed)

    def _changed(self):
        self.pushed.set()
        self.wake.set()

    def start(self):
        if self.runtime is not None:
            self.runtime.start()
        super().start()

    def sync_once(self, now=None, empty=False):
        now = self.broker.now() if now is None else now
        req = self.build_request(now, empty)
        if self.runtime is not None:
            state = self.runtime.exchange(req)
        else:
            state = self.backend.snapshot()
            state.update(t="state", v=2, node_alive=True, now=now, jobs=[])
            try:
                from .platform import sysinfo
            except ImportError:
                pass
            else:
                state["disks"] = sysinfo.disks(req["config"]["disks"])
                state["gpus"], _ = sysinfo.gpus()
        return self.ingest_state(state, self.broker.now())

    def _loop(self):
        while not self.closed.is_set():
            self.wake.clear()
            empty = self.pushed.is_set()
            self.pushed.clear()
            try:
                self.sync_once(empty=empty)
                if empty and self.db.has_pending_cmds(self.machine):
                    self.sync_once()
            except Exception as exc:
                self.fail(str(exc), self.broker.now())
            self.wake.wait(self.interval())

    def log_tail(self, lease_id, lines):
        return self.runtime.log_tail(lease_id, lines) if self.runtime is not None else super().log_tail(lease_id, lines)

    def close(self):
        super().close()
        if self.runtime is not None:
            self.runtime.close()


class SshLink(NodeLink):
    def __init__(self, broker, machine, popen=None):
        super().__init__(broker, machine)
        self.popen = popen or subprocess.Popen
        self.process = None
        self.incoming = queue.Queue()
        self.logs = queue.Queue()
        self._rid = 0
        self._rid_lock = threading.Lock()

    def command(self):
        m = self.settings
        return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15",
                *m["ssh_args"], m["host"], m["bouncer_cmd"], "node", "bridge"]

    @staticmethod
    def _read(stream, messages, wake):
        try:
            while True:
                line = stream.readline(MAX_LINE + 2)
                if not line:
                    raise SyncError("SSH bridge closed")
                if not line.endswith(b"\n") or len(line) > MAX_LINE + 1:
                    raise SyncError("invalid node frame length")
                message = json.loads(line.decode("utf-8"))
                if not isinstance(message, dict):
                    raise SyncError("node frame must be a JSON object")
                messages.put(message)
                wake.set()
        except (ValueError, OSError, SyncError) as exc:
            messages.put(SyncError(str(exc)))
            wake.set()

    def _send(self, message):
        raw = json.dumps(message, allow_nan=False).encode("utf-8")
        if len(raw) > MAX_LINE:
            raise SyncError("node request exceeds 16 MiB")
        self.process.stdin.write(raw + b"\n")
        self.process.stdin.flush()

    def _session(self):
        self.incoming = queue.Queue()
        self.process = proc = self.popen(self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL)
        reader = threading.Thread(target=self._read, args=(proc.stdout, self.incoming, self.wake), daemon=True)
        reader.start()
        pending = {}
        last_state = time.monotonic()
        next_sync = 0.0
        hello = False
        last_sent = None
        try:
            while not self.closed.is_set():
                self.wake.clear()
                while not self.incoming.empty():
                    message = self.incoming.get_nowait()
                    if isinstance(message, Exception):
                        raise message
                    typ = message.get("t")
                    if not hello:
                        if typ != "hello" or message.get("v") != 2:
                            raise SyncError("SSH bridge did not send a v2 hello")
                        hello = True
                    elif typ == "state":
                        self.ingest_state(message, self.broker.now())
                        last_state = time.monotonic()
                    elif typ == "ping":
                        self._send({"t": "pong", "rid": message.get("rid")})
                    elif typ == "log_tail":
                        waiter = pending.pop(message.get("rid"), None)
                        if waiter is not None:
                            waiter[0].put({"lines": message.get("lines"), "path": message.get("path")})
                mono = time.monotonic()
                stale = self.cfg["sync"]["node_stale_s"]
                if mono - last_state > stale:
                    raise SyncError("SSH bridge stopped sending node state")
                if hello:
                    req = self.build_request(self.broker.now())
                    key = (req["holds"], req["config"], req["commands"])
                    if mono >= next_sync or key != last_sent:
                        self._send(req)
                        last_sent = key
                        next_sync = mono + self.interval()
                    while not self.logs.empty():
                        rid, lid, lines, waiter, deadline = self.logs.get_nowait()
                        if deadline > mono:
                            pending[rid] = (waiter, deadline)
                            self._send({"t": "log_tail", "rid": rid, "id": lid, "lines": lines})
                pending = {rid: item for rid, item in pending.items() if item[1] > mono}
                self.wake.wait(max(0.05, min(1.0, next_sync - mono)) if hello else 1.0)
        finally:
            self._terminate(proc)
            reader.join(timeout=2)
            for stream in (proc.stdin, proc.stdout):
                stream.close()
            self.process = None

    @staticmethod
    def _terminate(proc):
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
        except OSError:
            pass

    def _loop(self):
        attempt = 0
        while not self.closed.is_set():
            previous = self.last_ok
            try:
                self._session()
            except (OSError, ValueError, SyncError, subprocess.SubprocessError) as exc:
                if not self.closed.is_set():
                    self.fail(str(exc), self.broker.now())
            except Exception as exc:
                self.broker.note_error(f"{self.machine} sync", exc)
                self.fail(str(exc), self.broker.now())
            if self.last_ok != previous:
                attempt = 0
            if self.closed.wait(BACKOFF[min(attempt, len(BACKOFF) - 1)]):
                break
            attempt += 1

    def log_tail(self, lease_id, lines):
        if self.process is None:
            return super().log_tail(lease_id, lines)
        with self._rid_lock:
            self._rid += 1
            rid = self._rid
        waiter = queue.Queue(maxsize=1)
        self.logs.put((rid, lease_id, lines, waiter, time.monotonic() + 5))
        self.wake.set()
        try:
            return waiter.get(timeout=5)
        except queue.Empty:
            return super().log_tail(lease_id, lines)

    def close(self):
        self.closed.set()
        proc = self.process
        if proc is not None:
            self._terminate(proc)
        super().close()
