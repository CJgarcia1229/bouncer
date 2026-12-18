"""Synthetic data for `bouncer web --demo`: a fake broker with the exact shapes of docs/api.md.

Used for developing the GUI, for README screenshots and for trying Bouncer without a daemon. The scenario is three
machines (a Linux workstation, a Linux GPU box with a manual hold, a Windows box whose game-pause trigger is active),
a handful of running jobs whose measured memory moves, a queue with one of each wait cause, and a day of history.

:class:`DemoSource` has the same two methods as the real data source in ``server.py``:
``get(route, query) -> dict`` and ``post(route, body) -> dict``, raising ``client.ApiFailure`` like the broker does.
Actions (cancel, prio, hold, release) change the in-memory state so the UI can be exercised end to end.
"""
from __future__ import annotations

import math
import random
import threading
import time
import zlib

from .. import __version__
from ..client import ApiFailure

TZ = "Europe/Berlin"
HOUR = 3600.0

# ---- scenario -------------------------------------------------------------------------------------------------
MACHINES = {
    "workstation": dict(type="local", os="linux", basis="ram", total=62.0, cap=54.0, unmanaged=20.0, cpus=16, cpu_cap=12,
                        gpus=[("gpu0", "NVIDIA GeForce RTX 4070", 12282, 8200)],
                        slots={"heavy": 2}, disks={"/": 120.5, "/data": 412.0}, gates={"/": 20, "/data": 50},
                        top=[("firefox", 3.9), ("code", 2.8), ("gnome-shell", 1.6), ("slack", 1.2)],
                        link=dict(mode="local", state_age_s=0.4)),
    "gpu-box": dict(type="ssh", os="linux", basis="ram", total=128.0, cap=118.0, unmanaged=6.5, cpus=32, cpu_cap=28,
                    gpus=[("gpu0", "NVIDIA GeForce RTX 4090", 24564, 0), ("gpu1", "NVIDIA GeForce RTX 4090", 24564, 0)],
                    slots={"train": 1}, disks={"/": 88.0, "/scratch": 1260.0}, gates={"/": 20, "/scratch": 200},
                    top=[("Xorg", 0.4), ("tailscaled", 0.1)], link=dict(mode="ssh", state_age_s=2.1)),
    "win-box": dict(type="ssh", os="windows", basis="commit", total=80.0, cap=70.0, unmanaged=19.0, cpus=24, cpu_cap=20,
                    gpus=[("gpu0", "NVIDIA GeForce RTX 4080", 16376, 5200)],
                    slots={"heavy": 2}, disks={"C:": 214.0, "D:": 642.0}, gates={"C:": 30, "D:": 60},
                    top=[("eldenring.exe", 5.1), ("chrome.exe", 4.2), ("Discord.exe", 1.1), ("steamwebhelper.exe", 0.9)],
                    link=dict(mode="ssh", state_age_s=3.0)),
}

# base lease views. `ago` = seconds before the demo started; `est` minutes; `base` = typical measured GB
_RUNNING = [
    dict(id="L0118", name="cargo build --release", owner="api@t3:00000001-0000-4000-8000-000000000001", t3=True, actor="mcp",
         machine="workstation", kind="build", prio=50, mem=14.0, cpu=6, cpu_min=3, est=9, ago=252, base=11.2, slots=["heavy"],
         launch=dict(type="cmd", cmd=["cargo", "build", "--release"], cwd="/home/alice/src/api"), sig="cargo:build", gpu=None),
    dict(id="L0121", name="test-suite", owner="web@claude", actor="cli", machine="workstation", kind="test", prio=50,
         mem=9.0, cpu=4, cpu_min=2, est=6, ago=131, base=6.8, slots=["heavy"],
         launch=dict(type="foreground", cmd=["cargo", "nextest", "run"], cwd="/home/alice/src/web"), sig="cargo:test", gpu=None),
    dict(id="L0119", name="refactor-auth", owner="auth@t3:00000002-0000-4000-8000-000000000002", t3=True, actor="mcp",
         machine="workstation", kind="agent", prio=60, mem=4.0, cpu=2, cpu_min=1, est=40, ago=1020, base=2.7, codex=1,
         launch=dict(type="codex", worktree="/home/alice/src/auth-wt", model="gpt-5-codex", effort="high"), sig="agent:codex", gpu=None),
    dict(id="L0120", name="render-intro", owner="film@claude", actor="cli", machine="gpu-box", kind="render-gpu", prio=55,
         mem=24.0, cpu=8, cpu_min=4, est=20, ago=664, base=19.6, gpu="gpu0", vram=18.0,
         launch=dict(type="shell", script="blender -b intro.blend -a", cwd="/srv/scenes", restartable=True), sig="blender:render"),
    dict(id="L0116", name="train-lora", owner="ml@t3:00000003-0000-4000-8000-000000000003", t3=True, actor="cli",
         machine="gpu-box", kind="ml-gpu", prio=40, mem=32.0, cpu=12, cpu_min=6, est=180, ago=6420, base=30.1, gpu="gpu1",
         vram=21.0, slots=["train"],
         launch=dict(type="cmd", cmd=["python", "train.py", "--config", "lora.yaml"], cwd="/srv/ml"), sig="python:train"),
    dict(id="L0112", name="shader-bake", owner="game@claude", actor="cli", machine="win-box", kind="build", prio=45,
         mem=14.0, cpu=8, cpu_min=4, est=45, ago=2280, base=12.8, state="paused_suspended", gpu="gpu0", vram=4.0,
         slots=["heavy"],
         launch=dict(type="powershell", script="C:\\tools\\bake-shaders.ps1", args=["-Quality", "high"]), sig="powershell:bake"),
    dict(id="L0115", name="migrate-db", owner="svc@t3:00000004-0000-4000-8000-000000000004", t3=True, actor="mcp",
         machine="win-box", kind="agent", prio=50, mem=3.0, cpu=2, cpu_min=1, est=30, ago=1500, base=2.2, claude=1,
         state="paused_suspended", launch=dict(type="claude", worktree="D:\\work\\svc-wt", model="claude-opus-5-5"),
         sig="agent:claude", gpu=None),
]

_QUEUE = [
    dict(id="L0122", name="build-api", owner="api@t3:00000001-0000-4000-8000-000000000001", t3=True, actor="mcp",
         machine="workstation", kind="build", prio=50, eff=53, mem=8.0, cpu=4, cpu_min=2, est=15, waiting=312, cause="mem",
         why="waiting: workstation mem needs 8.0 GB, free after reservations 7.0 GB (L0118 reserves 14.0)", eta_in=420,
         launch=dict(type="foreground", cmd=["cargo", "build"], cwd="/home/alice/src/api"), sig="cargo:build"),
    dict(id="L0123", name="clippy-all", owner="web@claude", actor="cli", machine="workstation", kind="build-light", prio=48,
         eff=50, mem=3.0, cpu=2, cpu_min=1, est=4, waiting=205, cause="slot", slots=["heavy"],
         why="waiting: workstation slot heavy is full, 2 of 2 in use (L0118, L0121)", eta_in=190,
         launch=dict(type="foreground", cmd=["cargo", "clippy", "--all-targets"], cwd="/home/alice/src/web"), sig="cargo:clippy"),
    dict(id="L0127", name="ml-eval", owner="ml@t3:00000003-0000-4000-8000-000000000003", t3=True, actor="mcp",
         machine="workstation", kind="ml-gpu", prio=45, eff=47, mem=10.0, cpu=4, cpu_min=2, est=25, waiting=188, cause="gpu",
         gpu="any", vram=6.0, why="waiting: workstation gpu0 needs 6.0 GB VRAM, free 4.0 GB (8.0 GB used by other processes)",
         eta_in=None, launch=dict(type="cmd", cmd=["python", "eval.py", "--suite", "full"], cwd="/srv/ml"), sig="python:eval"),
    dict(id="L0124", name="review-pr-412", owner="api@claude", actor="mcp", machine="win-box", kind="agent", prio=60, eff=61,
         mem=3.0, cpu=2, cpu_min=1, est=25, waiting=96, cause="lane", claude=1,
         why="waiting: lane cap claude is full, 1 of 1 in use (L0115)", eta_in=1480,
         launch=dict(type="claude", worktree="D:\\work\\api-wt", model="claude-opus-5-5"), sig="agent:claude"),
    dict(id="L0125", name="render-outro", owner="film@claude", actor="cli", machine="gpu-box", kind="render-gpu", prio=50,
         eff=52, mem=24.0, cpu=8, cpu_min=4, est=20, waiting=540, cause="hold", gpu="any", vram=18.0,
         why="waiting: gpu-box on hold: manual hold (firmware update window, no new jobs)", eta_in=None,
         launch=dict(type="shell", script="blender -b outro.blend -a", cwd="/srv/scenes", restartable=True), sig="blender:render"),
    dict(id="L0126", name="lighting-bake", owner="game@claude", actor="cli", machine="win-box", kind="build", prio=40,
         eff=44, mem=10.0, cpu=6, cpu_min=3, est=30, waiting=410, cause="hold", slots=["heavy"],
         why="waiting: win-box paused: game running (eldenring.exe), resumes after 10 min quiet", eta_in=None,
         launch=dict(type="powershell", script="C:\\tools\\bake-lighting.ps1"), sig="powershell:bake"),
    dict(id="L0128", name="nightly-bench", owner="perf@cron", actor="cli", machine="workstation", kind="test", prio=30,
         eff=34, mem=6.0, cpu=4, cpu_min=2, est=35, waiting=700, cause="after", after=["L0121"],
         why="waiting for L0121 (test-suite) to finish", eta_in=260,
         launch=dict(type="shell", script="./bench.sh", cwd="/home/alice/src/web"), sig="shell:bench"),
    dict(id="L0130", name="lint-docs", owner="docs@claude", actor="cli", machine="workstation", kind="build-light", prio=20,
         eff=21, mem=1.0, cpu=1, cpu_min=1, est=2, waiting=60, cause="backfill",
         why="waiting: backfill: would delay L0122 (shadow start in 7 min), 2 min job needs 1.0 GB", eta_in=410,
         launch=dict(type="cmd", cmd=["npm", "run", "lint"], cwd="/home/alice/src/docs"), sig="npm:lint"),
    dict(id="L0131", name="write-docs", owner="docs@claude", actor="mcp", machine="win-box", kind="agent", prio=35,
         eff=35, mem=3.0, cpu=2, cpu_min=1, est=30, waiting=30, cause="usage", claude=1,
         why="waiting: usage: Claude 5-hour limit reached, resets at 21:05", eta_in=None,
         launch=dict(type="claude", worktree="D:\\work\\docs-wt", model="claude-sonnet-5-5"), sig="agent:claude"),
]

# (id, name, machine, kind, state, exit, dur_min, ended_ago_min, peak, reserved, owner)
_RECENT = [
    ("L0117", "cargo check", "workstation", "build-light", "done", 0, 2.4, 3, 3.1, 4.0, "api@claude"),
    ("L0114", "unity-test", "win-box", "test", "failed", 1, 7.9, 9, 11.4, 10.0, "game@claude"),
    ("L0113", "render-teaser", "gpu-box", "render-gpu", "done", 0, 26.0, 14, 20.2, 24.0, "film@claude"),
    ("L0111", "npm test", "workstation", "test", "done", 0, 1.3, 20, 1.8, 3.0, "web@claude"),
    ("L0110", "ffmpeg-proxy", "workstation", "ffmpeg", "cancelled", None, 0.4, 31, 0.9, 2.0, "film@claude"),
    ("L0109", "train-smoke", "gpu-box", "ml-gpu", "done", 0, 4.6, 38, 8.8, 12.0, "ml@t3:04ae91cc"),
    ("L0108", "cargo build", "workstation", "build", "lost", None, 12.5, 52, 12.1, 10.0, "api@claude"),
    ("L0107", "package-installer", "win-box", "script", "done", 0, 3.2, 66, 1.1, 2.0, "game@claude"),
]

_KINDS = ["build", "build-light", "test", "python", "render-gpu", "ffmpeg", "ml-gpu", "agent", "script"]
_HIST_NAMES = ["cargo build", "cargo test", "cargo clippy", "npm test", "pytest", "render-shot", "ffmpeg-encode",
               "train-epoch", "lint", "bake-lightmaps", "docs-build", "go test ./...", "refactor", "review", "gradle build"]
_HIST_OWNERS = ["api@claude", "web@claude", "ml@t3:04ae91cc", "film@claude", "docs@claude", "game@claude", "auth@t3:b20e7f3a"]


def _h(*parts) -> float:
    """Stable pseudo-random in [0, 1) from the parts."""
    return (zlib.crc32("|".join(map(str, parts)).encode()) % 100000) / 100000.0


class DemoSource:
    demo = True

    def __init__(self, clock=time.time):
        self._clock = clock
        self.t0 = clock()
        self.lock = threading.RLock()
        self.bumps = 0
        self._next_event = 1
        self.events: list[dict] = []
        self.running = {}
        self.queue = {}
        self.recent: list[dict] = []
        self.holds = {"gpu-box": [dict(kind="manual", reason="firmware update window, no new jobs", since=self.t0 - 1380.0,
                                       pause=0)]}
        self.denials = []
        self._build()

    # ---- construction -------------------------------------------------------------------------------------------
    def _build(self):
        t0 = self.t0
        for d in _RUNNING:
            d = dict(d)
            d["started_at"] = t0 - d["ago"]
            d["queued_at"] = d["started_at"] - 25 - 60 * _h(d["id"])
            d.setdefault("state", "running")
            d["peak"] = d["base"] * 1.06
            self.running[d["id"]] = d
        for d in _QUEUE:
            d = dict(d)
            d["queued_at"] = t0 - d["waiting"]
            self.queue[d["id"]] = d
        for (i, name, m, kind, state, ex, dur, ended_ago, peak, res, owner) in _RECENT:
            end = t0 - ended_ago * 60
            self.recent.append(dict(id=i, name=name, machine=m, kind=kind, state=state, exit=ex, owner=owner, prio=50,
                                    mem=res, peak=peak, est=max(2, round(dur * 1.2)), started_at=end - dur * 60,
                                    queued_at=end - dur * 60 - 30 - 200 * _h(i), ended_at=end, cpu=4, cpu_min=2, actor="cli",
                                    launch=dict(type="foreground", cmd=name.split()[:3] or [name], cwd="/home/alice/src/api"),
                                    sig=name.split()[0]))
        self._seed_events()
        rnd = random.Random(11)
        for i in range(22):
            ts = t0 - rnd.uniform(60, 14 * HOUR)
            cmd, rule = rnd.choice([("cargo build --release", "cargo build"), ("cargo test --workspace", "cargo test"),
                                    ("make -j16", "make -j"), ("ffmpeg -i in.mov -c:v libx264 out.mp4", "ffmpeg"),
                                    ("gradle build", "gradle build"), ("blender -b scene.blend -a", "blender -b"),
                                    ("cmake --build build -j", "cmake --build"), ("go test ./...", "go test")])
            self.denials.append(dict(ts=ts, cmd=cmd, rule=rule,
                                     cwd=rnd.choice(["/home/alice/src/api", "/home/alice/src/web", "/srv/scenes", "/home/alice/src/engine"]),
                                     session=f"{rnd.getrandbits(32):08x}-{rnd.getrandbits(16):04x}"))
        self.denials.sort(key=lambda x: -x["ts"])

    def _ev(self, ts, lease, machine, kind, actor, msg):
        e = dict(id=self._next_event, ts=ts, lease=lease, machine=machine, kind=kind, actor=actor, msg=msg)
        self._next_event += 1
        self.events.append(e)
        return e

    def _seed_events(self):
        t0 = self.t0
        rnd = random.Random(7)
        raw = []                                          # (ts, lease, machine, kind, actor, msg)
        for n in range(60, 111):                          # filler history, oldest first
            i = f"L{n:04d}"
            m = rnd.choice(list(MACHINES))
            name = rnd.choice(_HIST_NAMES)
            start = t0 - (111 - n) * rnd.uniform(520, 760) - 3600
            mem = rnd.choice([2.0, 4.0, 6.0, 8.0, 12.0])
            who = rnd.choice(["cli", "mcp", "cli"])
            raw.append((start, i, m, "submit", who, f"{i} {name} submitted to {m} ({rnd.choice(_KINDS)}, prio {rnd.choice([30, 40, 50, 60])})"))
            g = start + rnd.uniform(1, 240)
            raw.append((g, i, m, "grant", "broker", f"{i} {name} granted on {m} (mem {mem:.1f}, cpu {rnd.choice([2, 4, 6])})"))
            raw.append((g + 2, i, m, "start", "broker", f"{i} {name} started on {m}"))
            end = g + rnd.uniform(90, 1500)
            r = rnd.random()
            if r < 0.78:
                raw.append((end, i, m, "done", "broker", f"{i} {name} finished (exit 0, peak {mem * rnd.uniform(.5, .95):.1f} GB)"))
            elif r < 0.92:
                raw.append((end, i, m, "fail", "broker", f"{i} {name} failed (exit {rnd.choice([1, 2, 101, 137])})"))
            else:
                raw.append((end - 20, i, m, "cancel", rnd.choice(["web", "cli"]), f"{i} {name} cancelled"))
        for (ts_off, kind, machine, actor, msg) in [
                (-9 * HOUR, "config", "", "broker", "config reloaded (3 machines, 9 kinds)"),
                (-7.4 * HOUR, "node", "win-box", "broker", "win-box node link up (ssh, node 0.1.0)"),
                (-5.1 * HOUR, "hold", "win-box", "broker", "win-box paused: game running (eldenring.exe)"),
                (-4.8 * HOUR, "resume", "win-box", "broker", "win-box resumed: quiet for 10 min"),
                (-2.3 * HOUR, "node", "gpu-box", "broker", "gpu-box node link lost: ssh timed out"),
                (-2.28 * HOUR, "node", "gpu-box", "broker", "gpu-box node link up (ssh, node 0.1.0)"),
                (-1.1 * HOUR, "error", "win-box", "broker", "win-box state older than 20 s, treating machine as unreachable"),
                (-0.6 * HOUR, "pause", "win-box", "broker", "win-box paused: game running (eldenring.exe)"),
                (-0.38 * HOUR, "hold", "gpu-box", "web", "gpu-box manual hold: firmware update window, no new jobs")]:
            raw.append((t0 + ts_off, "", machine, kind, actor, msg))
        for d in self.running.values():
            i, m, name = d["id"], d["machine"], d["name"]
            raw.append((d["queued_at"], i, m, "submit", d["actor"], f"{i} {name} submitted to {m} ({d['kind']}, prio {d['prio']})"))
            raw.append((d["started_at"] - 3, i, m, "grant", "broker", f"{i} {name} granted on {m} (mem {d['mem']:.1f}, cpu {d['cpu']})"))
            raw.append((d["started_at"], i, m, "start", "broker", f"{i} {name} started on {m}"))
            if d["state"] == "paused_suspended":
                raw.append((t0 - 540, i, m, "pause", "broker", f"{i} {name} suspended: win-box paused (game running)"))
        for d in self.queue.values():
            raw.append((d["queued_at"], d["id"], d["machine"], "submit", d["actor"],
                        f"{d['id']} {d['name']} submitted to {d['machine']} ({d['kind']}, prio {d['prio']})"))
        for r in self.recent:
            i, m, name = r["id"], r["machine"], r["name"]
            raw.append((r["queued_at"], i, m, "submit", "cli", f"{i} {name} submitted to {m} ({r['kind']}, prio 50)"))
            raw.append((r["started_at"], i, m, "start", "broker", f"{i} {name} started on {m}"))
            k = {"done": "done", "failed": "fail", "cancelled": "cancel", "lost": "lost"}[r["state"]]
            raw.append((r["ended_at"], i, m, k, "web" if k == "cancel" else "broker", f"{i} {name} {r['state']}"
                        + (f" (exit {r['exit']})" if r["exit"] is not None else "")))
        for ts, lease, machine, kind, actor, msg in sorted(raw, key=lambda x: x[0]):
            self._ev(ts, lease, machine, kind, actor, msg)

    # ---- time-dependent values ----------------------------------------------------------------------------------
    def _measured(self, d, now):
        if d["state"] != "running":
            return d["base"] * 0.97
        ph = _h(d["id"]) * 6.28
        v = d["base"] * (0.9 + 0.1 * math.sin(now / 23.0 + ph) + 0.04 * math.sin(now / 5.3 + ph * 2))
        return round(min(v, d["mem"]), 2)

    def _lease_view(self, d, now, state=None):
        st = state or d.get("state", "queued")
        queued = d["id"] in self.queue
        res = dict(mem_gb=d["mem"], cpu=d.get("cpu", 0), cpu_min=d.get("cpu_min", 0), gpu=d.get("gpu"),
                   vram_gb=d.get("vram", 0), vram_share=0, slots=d.get("slots", []), worktree=d["launch"].get("worktree"),
                   claude=d.get("claude", 0), codex=d.get("codex", 0))
        started = d.get("started_at")
        v = dict(id=d["id"], name=d["name"], owner=d["owner"], t3_thread=d["owner"].split("@t3:")[1] if d.get("t3") else None,
                 actor=d.get("actor", "cli"), machine=d["machine"], kind=d["kind"], prio=d["prio"],
                 eff_prio=d.get("eff", d["prio"]) if queued else d["prio"], state=st, res=res, est_min=d["est"],
                 after=d.get("after", []), created_at=d["queued_at"], queued_at=d["queued_at"],
                 granted_at=None, started_at=started, ended_at=d.get("ended_at"), exit_code=d.get("exit"),
                 reason=None, wait_reason=None, wait_cause=None, eta=None, peak_gb=None, measured_gb=None, log=None,
                 launch=d["launch"], session_id=None, not_before=None, give_up_at=None, sig=d.get("sig"),
                 mem_exact=False, mem_soft=False, retries_left=0, retry_count=0, gpu_assigned=None, cpu_alloc=None,
                 waited_s=None, notify="t3" if d.get("t3") else "none")
        if queued:
            v["wait_reason"], v["wait_cause"] = d["why"], d["cause"]
            if d.get("eta_in") is not None:
                v["eta"] = round(now + max(20.0, d["eta_in"] - (now - self.t0)), 1)
            v["waited_s"] = round(now - d["queued_at"], 1)
        elif started:
            v["granted_at"] = started - 3
            v["waited_s"] = round(started - 3 - d["queued_at"], 1)
            if "base" in d:
                v["measured_gb"] = self._measured(d, now)
                v["peak_gb"] = round(max(d["peak"], v["measured_gb"]), 2)
                v["cpu_alloc"] = d.get("cpu")
                v["gpu_assigned"] = d.get("gpu")
                v["log"] = f"logs/{d['id']}.log"
            else:
                v["granted_at"] = started - 3
                v["measured_gb"] = None
                v["peak_gb"] = d.get("peak")
        if st == "paused_suspended":
            v["reason"] = "suspended: win-box paused (game running)"
        return v

    def _all_views(self, now):
        run = [self._lease_view(d, now) for d in self.running.values()]
        que = sorted((self._lease_view(d, now) for d in self.queue.values()), key=lambda v: -v["eff_prio"])
        rec = [self._lease_view(d, now, d["state"]) for d in sorted(self.recent, key=lambda x: -x["ended_at"])[:8]]
        for v, d in zip(rec, sorted(self.recent, key=lambda x: -x["ended_at"])[:8]):
            v["granted_at"] = d["started_at"] - 2
            v["peak_gb"] = d["peak"]
            v["waited_s"] = round(d["started_at"] - d["queued_at"], 1)
        return run, que, rec

    # ---- routes -------------------------------------------------------------------------------------------------
    def get(self, route, q):
        if route == "wait":
            return self.r_wait(q)
        fn = getattr(self, "r_" + route, None)
        if fn is None:
            raise ApiFailure(404, f"unknown route {route!r}")
        with self.lock:
            return fn(q, self._clock())

    def post(self, route, body):
        now = self._clock()
        fn = getattr(self, "p_" + route, None)
        if fn is None:
            raise ApiFailure(404, f"unknown route {route!r}")
        with self.lock:
            out = fn(body, now)
            self.bumps += 1
            return out

    def _ver(self, now):
        return 1000 + int((now - self.t0) / 3.0) + self.bumps * 7

    def r_ping(self, q, now):
        return {"ok": True, "version": __version__}

    def r_wait(self, q):
        timeout = max(0.0, min(float(q.get("timeout", 25) or 25), 55.0))
        end = self._clock() + timeout
        if q.get("ref"):
            while True:
                with self.lock:
                    lv = self._find(q["ref"])
                    if lv is None:
                        raise ApiFailure(404, f"no lease {q['ref']!r}")
                    done = lv["state"] in ("done", "failed", "cancelled", "expired", "lost")
                    ok = done or (q.get("until") == "granted" and lv["state"] not in ("queued",))
                if ok or self._clock() >= end:
                    return {"lease": lv, "done": done}
                time.sleep(0.3)
        try:
            ver = int(q["ver"])
        except (KeyError, ValueError):
            raise ApiFailure(400, "wait needs ref or ver") from None
        while True:
            cur = self._ver(self._clock())
            if cur != ver or self._clock() >= end:
                return {"ver": cur}
            time.sleep(0.25)

    def _gpu_status(self, name, m, run_views, now):
        out = []
        for gid, gname, total, other_used in m["gpus"]:
            holders = [v["id"] for v in run_views if v["machine"] == name and v["gpu_assigned"] == gid]
            managed = sum(v["res"]["vram_gb"] * 1024 * (0.93 if v["state"] == "running" else 1) for v in run_views
                          if v["machine"] == name and v["gpu_assigned"] == gid)
            busy = any(v["state"] == "running" for v in run_views if v["id"] in holders)
            util = int(70 + 25 * math.sin(now / 11 + len(gid)) + 4 * math.sin(now / 2.7)) if busy else (
                int(4 + 3 * math.sin(now / 9)) if not holders else 0)
            out.append(dict(id=gid, name=gname, total_mb=total, used_mb=int(managed + other_used + 120 * math.sin(now / 7) ** 2),
                            util=max(0, min(100, util)), holders=holders, shared=False))
        return out

    def r_status(self, q, now):
        run, que, rec = self._all_views(now)
        machines = {}
        for name, m in MACHINES.items():
            mine = [v for v in run if v["machine"] == name]
            reserved = sum(max(v["res"]["mem_gb"], v["measured_gb"] or 0) for v in mine)
            measured = sum(v["measured_gb"] or 0 for v in mine)
            unmanaged = round(m["unmanaged"] + 1.1 * math.sin(now / 41 + len(name)) + 0.4 * math.sin(now / 9), 1)
            used = round(unmanaged + measured, 1)
            free = round(max(0.0, m["cap"] - reserved - unmanaged), 1)
            cpu_res = sum(v["cpu_alloc"] or 0 for v in mine)
            load = max(0.2, 0.6 * cpu_res + 1.5 + 1.2 * math.sin(now / 17 + len(name)))
            slots = {}
            for s, cap in m["slots"].items():
                holders = [v["id"] for v in mine if s in v["res"]["slots"]]
                slots[s] = dict(cap=cap, used=len(holders), holders=holders)
            holds = [dict(kind=h["kind"], reason=h["reason"], since=h["since"]) for h in self.holds.get(name, [])]
            pause = dict(active=False, what=None, since=None, quiet_since=None)
            if name == "win-box":
                pause = dict(active=True, what="eldenring.exe", since=self.t0 - 540, quiet_since=None)
                holds.append(dict(kind="pause", reason="game running (eldenring.exe)", since=self.t0 - 540))
            gpus = self._gpu_status(name, m, run, now)
            machines[name] = dict(
                type=m["type"], os=m["os"], reachable=True, note=None,
                mem=dict(basis=m["basis"], total_gb=m["total"], used_gb=used, cap_gb=m["cap"], reserved_gb=round(reserved, 1),
                         unmanaged_gb=unmanaged, free_gb=free),
                cpu=dict(count=m["cpus"], cap=m["cpu_cap"], base=m["cpu_cap"], reserved=cpu_res,
                         load=None if m["os"] == "windows" else [round(load, 1), round(load * 0.93, 1), round(load * 0.88, 1)]),
                gpus=gpus, slots=slots, disks=dict(m["disks"]), disk_gates=dict(m["gates"]),
                psi={"some10": round(max(0.0, 1.2 * math.sin(now / 60) ** 2 - 0.3), 2), "full10": 0.0} if m["os"] == "linux" else None,
                holds=holds, pause_trigger=pause, holders=[v["id"] for v in mine],
                unmanaged_top=[dict(name=n, gb=g) for n, g in m["top"]],
                link=dict(mode=m["link"]["mode"], node_version=__version__, last_sync_at=round(now - m["link"]["state_age_s"], 1),
                          state_age_s=m["link"]["state_age_s"], errors=[]))
        used_claude = sum(v["res"]["claude"] for v in run)
        used_codex = sum(v["res"]["codex"] for v in run)
        manual = [dict(machine=n, reason=h["reason"], pause=h["pause"], set_at=h["since"])
                  for n, hs in self.holds.items() for h in hs if h["kind"] == "manual"]
        peaks = {"build": 7.4, "build-light": 2.1, "test": 6.8, "render-gpu": 19.4, "ml-gpu": 29.6, "agent": 2.6}
        return dict(version=__version__, now=now, timezone=TZ, ver=self._ver(now), config_error=None, tick_error=None,
                    machines=machines, lanes={"claude": dict(cap=1, used=used_claude), "codex": dict(cap=2, used=used_codex)},
                    usage=dict(claude_blocked_until=None, claude_note=None,
                               codex=dict(primary_pct=12.0, secondary_pct=16.0, resets_at=int(now + 9000))),
                    manual_holds=manual, running=run, queue=que, recent=rec, peaks=peaks)

    def _find(self, ref):
        now = self._clock()
        for d in list(self.running.values()) + list(self.queue.values()):
            if ref in (d["id"], d["name"]):
                return self._lease_view(d, now)
        for d in self.recent:
            if ref in (d["id"], d["name"]):
                return self._lease_view(d, now, d["state"])
        return None

    def _log_lines(self, v, n, now):
        if v["state"] in ("queued",):
            return []
        d = self.running.get(v["id"])
        elapsed = (now - v["started_at"]) if v.get("started_at") else 0
        total = int(elapsed / 1.7) + 3 if (d is None or d["state"] == "running") else int(elapsed / 1.7) + 3
        kind = v["kind"]
        crates = ["serde", "tokio", "hyper", "regex", "clap", "tracing", "rand", "bytes", "anyhow", "once_cell", "libc",
                  "syn", "quote", "proc-macro2", "futures", "mio", "socket2", "tower", "http", "uuid"]
        lines = []
        for i in range(max(0, total - n), total):
            r = _h(v["id"], i)
            if kind.startswith("build"):
                lines.append(f"   Compiling {crates[i % len(crates)]} v1.{int(r * 9)}.{int(r * 90)}" if i < total - 1 or True else "")
            elif kind == "test":
                lines.append(f"        PASS [{0.01 + r * 2:7.3f}s] suite::module_{i % 31}::case_{i}")
            elif kind in ("render-gpu",):
                lines.append(f"Fra:{i + 1} Mem:{2.1 + r:.2f}G Peak:{3.4 + r:.2f}G | Rendering {i + 1} / {total + 80} Tiles")
            elif kind == "ml-gpu":
                lines.append(f"step {i * 50:6d} | loss {2.4 / (1 + i / 40) + r * 0.05:.4f} | lr 2.0e-4 | {3.1 + r:.2f} it/s")
            else:
                lines.append(f"[{time.strftime('%H:%M:%S', time.localtime(v['started_at'] + i * 1.7))}] working on step {i}")
        return lines

    def r_lease(self, q, now):
        ref = q.get("ref")
        if not ref:
            raise ApiFailure(400, "ref is required")
        v = self._find(ref)
        if v is None:
            raise ApiFailure(404, f"no lease {ref!r}")
        n = max(1, min(int(q.get("n", 30) or 30), 200))
        hist = [e for e in self.events if e["lease"] == v["id"]][-n:]
        logn = int(q.get("log", 0) or 0)
        return dict(lease=v, history=hist, log_tail=self._log_lines(v, min(logn, 500), now) if logn > 0 else None)

    def r_events(self, q, now):
        n = max(1, min(int(q.get("n", 100) or 100), 1000))
        before = int(q["before"]) if q.get("before") else None
        needle = (q.get("q") or "").lower()
        rows = [e for e in self.events
                if (before is None or e["id"] < before)
                and (not q.get("lease") or e["lease"] == q["lease"])
                and (not q.get("machine") or e["machine"] == q["machine"])
                and (not q.get("kind") or e["kind"] == q["kind"])
                and (not q.get("actor") or e["actor"] == q["actor"])
                and (not needle or needle in e["msg"].lower() or needle in e["lease"].lower())]
        rows.sort(key=lambda e: -e["id"])
        page = rows[:n]
        more = len(rows) > n
        return dict(events=page, next_before=page[-1]["id"] if more and page else None)

    def r_log(self, q, now):
        n = max(1, min(int(q.get("n", 50) or 50), 1000))
        return dict(events=sorted(self.events, key=lambda e: -e["id"])[:n])

    def r_denials(self, q, now):
        n = max(1, min(int(q.get("n", 100) or 100), 1000))
        return dict(denials=self.denials[:n])

    def r_peaks(self, q, now):
        learned = dict(by_sig={}, by_mk={}, dur_by_sig={}, dur_by_mk={})
        gb = {"build": 7.4, "build-light": 2.1, "test": 6.8, "render-gpu": 19.4, "ml-gpu": 29.6, "agent": 2.6, "python": 4.2,
              "ffmpeg": 1.6, "script": 1.1}
        mins = {"build": 8.5, "build-light": 2.3, "test": 5.6, "render-gpu": 21.0, "ml-gpu": 96.0, "agent": 26.0, "python": 6.0,
                "ffmpeg": 4.0, "script": 2.0}
        where = {"workstation": ["build", "build-light", "test", "ffmpeg", "python", "agent"],
                 "gpu-box": ["render-gpu", "ml-gpu", "python"], "win-box": ["build", "test", "script", "agent"]}
        for m, kinds in where.items():
            for k in kinds:
                f = 0.85 + 0.3 * _h(m, k)
                learned["by_mk"][f"{m}/{k}"] = dict(gb=round(gb[k] * f, 2), n=int(6 + 40 * _h(k, m)))
                learned["dur_by_mk"][f"{m}/{k}"] = dict(min=round(mins[k] * f, 1), n=int(6 + 40 * _h(m, k, "d")))
        for sig, m, k, g, mn in [("cargo:build", "workstation", "build", 9.6, 7.8), ("cargo:test", "workstation", "test", 6.1, 5.2),
                                 ("cargo:clippy", "workstation", "build-light", 2.4, 1.8), ("blender:render", "gpu-box", "render-gpu", 19.8, 22.5),
                                 ("python:train", "gpu-box", "ml-gpu", 29.9, 168.0), ("powershell:bake", "win-box", "build", 12.4, 41.0),
                                 ("agent:codex", "workstation", "agent", 2.7, 38.0), ("agent:claude", "win-box", "agent", 2.3, 28.0)]:
            learned["by_sig"][f"{m}/{k}/{sig}"] = dict(gb=g, n=int(4 + 25 * _h(sig)))
            learned["dur_by_sig"][f"{m}/{k}/{sig}"] = dict(min=mn, n=int(4 + 25 * _h(sig, "d")))
        samples = {k: [round(v * (0.8 + 0.4 * _h(k, i)), 2) for i in range(10)] for k, v in gb.items()}
        return dict(peaks=gb, samples=samples, learned=learned)

    def r_stats(self, q, now):
        hours = max(1.0, min(float(q.get("hours", 24) or 24), 2160.0))
        out, causes = {}, {}
        scale = {"workstation": 6.2, "gpu-box": 1.7, "win-box": 2.6}
        for m, per_h in scale.items():
            total = max(1, int(per_h * hours * (0.9 + 0.2 * _h(m, int(hours)))))
            failed, cancelled, lost = int(total * 0.07), int(total * 0.05), int(total * 0.012)
            slow = m == "gpu-box"
            out[m] = dict(total=total, done=total - failed - cancelled - lost, failed=failed, cancelled=cancelled, lost=lost,
                          wait_p50_s=round(30 + 400 * _h(m, "w") * (3 if slow else 1), 2),
                          wait_p90_s=round(300 + 2400 * _h(m, "w9") * (3 if slow else 1), 2),
                          wait_total_min=round(total * (1.5 + 5 * _h(m, "wt")), 1),
                          launch_p50_s=round(1.4 + 2 * _h(m, "l"), 2), launch_p90_s=round(4 + 6 * _h(m, "l9"), 2),
                          run_p50_s=round(180 + 900 * _h(m, "r") * (4 if slow else 1), 2),
                          run_total_min=round(total * (6 + 30 * _h(m, "rt")), 1),
                          decl_to_peak_p50=round(1.1 + 0.9 * _h(m, "dp"), 2))
        base = {"mem": 0.34, "slot": 0.17, "gpu": 0.12, "hold": 0.09, "after": 0.08, "backfill": 0.07, "lane": 0.05,
                "cpu": 0.04, "usage": 0.02, "disk": 0.01, "other": 0.01}
        tot = sum(o["total"] for o in out.values())
        for k, f in base.items():
            c = int(tot * f * 0.55)
            if c:
                causes[k] = c
        return dict(hours=hours, machines=out, wait_causes=dict(sorted(causes.items(), key=lambda kv: -kv[1])))

    def r_metrics(self, q, now):
        hours = max(0.05, min(float(q.get("hours", 6) or 6), 168.0))
        step = max(15.0, hours * HOUR / 900.0)
        only = q.get("machine")
        status = None
        samples = []
        start = int((now - hours * HOUR) / step) * step
        for name, m in MACHINES.items():
            if only and only != name:
                continue
            if status is None:
                status = self.r_status({}, now)["machines"]
            cur = status[name]
            cur_res = cur["mem"]["reserved_gb"]
            cur_run = len(cur["holders"])
            n_gpu = len(m["gpus"])
            ts = start
            while ts <= now:
                blk = int(ts // 900)
                f = 1.0 if ts >= now - 600 else 0.25 + 0.75 * _h(name, blk, "r") ** 0.8
                if name == "win-box" and 0.4 < ((now - ts) / HOUR) % 5.1 < 0.7:
                    f *= 0.2
                reserved = round(cur_res * f, 1)
                unm = m["unmanaged"] + 1.6 * math.sin(ts / 1900 + len(name)) + 1.0 * math.sin(ts / 240)
                used = unm + reserved * (0.78 + 0.1 * math.sin(ts / 310))
                load = max(0.1, m["cpu_cap"] * 0.5 * f * (0.8 + 0.25 * math.sin(ts / 410)) + 1.2 + 0.8 * math.sin(ts / 170))
                running = max(0, round(cur_run * f + (0.4 if _h(name, ts // step) > 0.6 else 0)))
                busy = f > 0.55
                samples.append(dict(
                    ts=round(ts, 1), machine=name, mem_used_gb=round(used, 1), mem_reserved_gb=reserved, mem_cap_gb=m["cap"],
                    cpu_load=None if m["os"] == "windows" else round(load, 2), cpu_reserved=int(cur["cpu"]["reserved"] * f),
                    gpu_util=[int(max(0, min(100, (72 + 18 * math.sin(ts / 600 + k) + 6 * math.sin(ts / 150)) * (1 if busy and (k == 0 or name == "gpu-box") else 0.05))))
                              for k in range(n_gpu)],
                    vram_used_mb=[min(int(m["gpus"][k][2] * 0.96), int(m["gpus"][k][3] + (m["gpus"][k][2] * 0.65 if busy and (k == 0 or name == "gpu-box") else 0)))
                                  for k in range(n_gpu)],
                    running=running, queued=int(max(0, 4 * _h(name, blk, "q") * 3 - 1)) if ts < now - 600 else len([v for v in self.queue.values() if v["machine"] == name]),
                    reachable=not (name == "win-box" and 0.9 < ((now - ts) / HOUR) % 11 < 0.93)))
                ts += step
        return dict(interval_s=int(step), samples=samples)

    def r_eta(self, q, now):
        return dict(machine="workstation", eta=round(now + 420, 1), fits_now=False,
                    reason="workstation mem needs 8.0 GB, free after reservations 7.0 GB (L0118 reserves 14.0)",
                    candidates={"workstation": dict(eta=round(now + 420, 1), fits_now=False),
                                "win-box": dict(eta=None, fits_now=False, reason="paused: game running")})

    # ---- actions ------------------------------------------------------------------------------------------------
    def p_cancel(self, b, now):
        ref = b.get("ref")
        d = next((x for x in list(self.queue.values()) + list(self.running.values()) if ref in (x["id"], x["name"])), None)
        if d is None:
            raise ApiFailure(404, f"no active lease {ref!r}")
        was_running = d["id"] in self.running
        if was_running and not b.get("stop"):
            raise ApiFailure(409, f"{d['id']} is running: use stop to end it")
        v = self._lease_view(d, now)
        (self.running if was_running else self.queue).pop(d["id"], None)
        end = dict(id=d["id"], name=d["name"], machine=d["machine"], kind=d["kind"], state="cancelled", exit=None,
                   owner=d["owner"], prio=d["prio"], mem=d["mem"], peak=v["peak_gb"] or 0.0, est=d["est"],
                   started_at=d.get("started_at") or now, queued_at=d["queued_at"], ended_at=now, cpu=d.get("cpu", 0),
                   cpu_min=d.get("cpu_min", 0), actor=d.get("actor", "cli"), launch=d["launch"], sig=d.get("sig"))
        self.recent.append(end)
        self._ev(now, d["id"], d["machine"], "stop" if was_running else "cancel", b.get("actor", "web"),
                 f"{d['id']} {d['name']} {'stopped' if was_running else 'cancelled'} by {b.get('actor', 'web')}")
        return {"lease": self._lease_view(end, now, "cancelled")}

    def p_prio(self, b, now):
        ref = b.get("ref")
        d = next((x for x in list(self.queue.values()) + list(self.running.values()) if ref in (x["id"], x["name"])), None)
        if d is None:
            raise ApiFailure(404, f"no active lease {ref!r}")
        old = d["prio"]
        d["prio"] = int(b["prio"])
        d["eff"] = d["prio"] + (d.get("eff", old) - old)
        self._ev(now, d["id"], d["machine"], "prio", b.get("actor", "web"), f"{d['id']} {d['name']} priority {old} -> {d['prio']}")
        return {"lease": self._lease_view(d, now)}

    def p_hold(self, b, now):
        m = b.get("machine")
        if m not in MACHINES:
            raise ApiFailure(404, f"unknown machine {m!r}")
        pause = 1 if b.get("pause", 1) else 0
        self.holds.setdefault(m, [])
        self.holds[m] = [h for h in self.holds[m] if h["kind"] != "manual"] + [
            dict(kind="manual", reason=b.get("reason") or "held", since=now, pause=pause)]
        if pause:
            for d in self.running.values():
                if d["machine"] == m and d["state"] == "running":
                    d["state"] = "paused_suspended"
        self._ev(now, "", m, "hold", b.get("actor", "web"), f"{m} manual hold: {b.get('reason')}")
        return {"holds": self.holds[m]}

    def p_release(self, b, now):
        m = b.get("machine")
        if m not in MACHINES:
            raise ApiFailure(404, f"unknown machine {m!r}")
        self.holds[m] = [h for h in self.holds.get(m, []) if h["kind"] != "manual"]
        if m != "win-box":
            for d in self.running.values():
                if d["machine"] == m and d["state"] == "paused_suspended":
                    d["state"] = "running"
        self._ev(now, "", m, "release", b.get("actor", "web"), f"{m} manual hold released")
        return {"holds": self.holds[m]}
