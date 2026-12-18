"""Run a foreground command through the broker and the local platform backend."""
from __future__ import annotations
import argparse

import os
import re
import shlex
import signal
import sys
import threading
import time
import uuid
from pathlib import Path

from . import client, config
from .commands import parser_for, resource_flags, resource_request
from .platform import SpawnSpec, get_backend

WRAPPERS = {"env", "nice", "ionice", "time", "timeout", "nohup", "stdbuf", "setsid", "sudo", "command", "exec",
            "chrt", "taskset"}
SHELLS = {"bash", "sh", "zsh", "dash"}
BUILDS = {"rustc", "ninja", "make", "gmake", "cmake", "msbuild", "bazel", "gradle", "gradlew"}
TERMINAL = ("cancelled", "expired", "failed", "lost", "done", "stopping")


def infer_kind(cmd, depth=0):
    words = [str(w) for w in (cmd or [])]
    i = 0
    while i < len(words):
        word = words[i]
        prog = re.split(r"[\\/]", word)[-1].lower().removesuffix(".exe")
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", word):
            i += 1
            continue
        if prog in WRAPPERS:
            i += 1
            while i < len(words) and (words[i].startswith("-") or re.match(r"^[0-9.]+[smhd]?$", words[i])):
                i += 1
            continue
        rest = words[i + 1:]
        if prog in SHELLS and depth < 3:
            for j, flag in enumerate(rest[:-1]):
                if re.fullmatch(r"-[a-z]*c[a-z]*", flag):
                    try:
                        return infer_kind(shlex.split(rest[j + 1]), depth + 1)
                    except ValueError:
                        break
        elif prog in ("cargo", "go", "dotnet"):
            sub = next((w for w in rest if not w.startswith(("-", "+"))), "")
            if sub in ("test", "nextest"):
                return "test"
            if sub in ("check", "clippy"):
                return "build-light"
            return "build"
        elif prog in BUILDS:
            return "build"
        elif prog == "pytest" or (prog.startswith("python") and any(w in ("pytest", "unittest") for w in rest)):
            return "test"
        elif prog.startswith("python") or prog == "py":
            return "python"
        elif prog == "blender":
            return "render-gpu"
        elif prog == "ffmpeg":
            return "ffmpeg"
        return "script"
    return "script"


def build_env(res, lid, environ=None, cpu_override=None, gpu_assigned=None, gpu_index=None):
    env = dict(os.environ if environ is None else environ)
    env["BOUNCER_LEASE_ID"] = lid
    cpu = cpu_override if cpu_override is not None else res.get("cpu")
    if cpu:
        jobs = str(max(1, int(cpu)))
        for key, value in dict(CARGO_BUILD_JOBS=jobs, MAKEFLAGS=f"-j{jobs}", CMAKE_BUILD_PARALLEL_LEVEL=jobs,
                               NINJAFLAGS=f"-j{jobs}").items():
            env.setdefault(key, value)
    gpu = gpu_assigned or res.get("gpu")
    if gpu_index is None and gpu:
        match = re.fullmatch(r"gpu(\d+)", gpu)
        gpu_index = match.group(1) if match else None
    if gpu_index is not None:
        env["CUDA_VISIBLE_DEVICES"] = str(gpu_index)
    return env


def _say(msg):
    print(f"bouncer: {msg}", file=sys.stderr, flush=True)


def _terminal_report(lid, code, peak, attempt=0, timeout=15):
    deadline = time.monotonic() + timeout
    while True:
        try:
            return client.post("finish", dict(id=lid, exit_code=code, peak_gb=peak, attempt=attempt, actor="cli"), timeout=3)["lease"]
        except client.ApiFailure as exc:
            _say(f"could not complete {lid} ({exc})")
            return None
        except client.BrokerDown as exc:
            if time.monotonic() >= deadline:
                _say(f"could not complete {lid} ({exc})")
                return None
            time.sleep(0.25)


def _wait_to_spawn(lid, interrupted, hb_interval, poll_interval):
    last_reason = None
    while not interrupted.is_set():
        try:
            hb = client.get("heartbeat", query=dict(id=lid, wait=hb_interval), timeout=hb_interval + 2)
        except client.BrokerDown:
            interrupted.wait(max(0.2, poll_interval))
            continue
        if hb["state"] == "granted":
            return hb
        if hb["state"] in TERMINAL:
            _say(f"{lid} {hb['state']}")
            return None
        reason = hb.get("wait_reason")
        if reason and reason != last_reason:
            _say(f"{lid} {reason}")
            last_reason = reason
        interrupted.wait(poll_interval)
    return None


def _cancel(lid):
    try:
        client.post("cancel", dict(ref=lid, stop=True, actor="cli"), timeout=3)
    except (client.BrokerDown, client.ApiFailure):
        pass


def _run_granted(lease, hb, launch, cmd, backend, interrupted, hb_interval, poll_interval):
    lid = lease["id"]
    job = None
    started = False
    safe_to_release = True
    peak = 0.0
    code = 1
    try:
        try:
            cfg = config.load()
            nice = cfg["machines"][cfg["local_machine"]]["nice"]
        except config.ConfigError:
            nice = 10
        worktree = lease["res"].get("worktree")
        if worktree and not Path(worktree).is_dir():
            raise ValueError(f"worktree does not exist: {worktree}")
        cpu, gpu = hb.get("cpu_alloc"), hb.get("gpu_assigned")
        env = build_env(lease["res"], lid, cpu_override=cpu, gpu_assigned=gpu, gpu_index=hb.get("gpu_index"))
        job = backend.spawn(SpawnSpec(argv=cmd, cwd=launch.get("cwd"), env=env, name=f"bouncer-{lid}",
                                      cpu=cpu or None, nice=nice))
        ref = dict(job.ref)
        next_hb = 0.0
        ctl_seq = None
        last_applied_cpu = cpu
        while not interrupted.is_set():
            rc = job.poll()
            if rc is not None and started:
                code = rc if rc >= 0 else 128 - rc
                break
            mono = time.monotonic()
            if mono >= next_hb:
                measured, sampled_peak = job.memory_gb()
                peak = max(peak, measured, sampled_peak)
                try:
                    if not started:
                        result = client.post("started", dict(id=lid, ref=ref, actor="cli"), timeout=3)["lease"]
                        started = result["state"] == "running"
                        if result["state"] in TERMINAL:
                            break
                    result = client.post("heartbeat", dict(id=lid, measured_gb=measured, peak_gb=peak, ref=ref,
                                                           ctl_seq=ctl_seq, actor="cli"), timeout=3)
                    ctl = result.get("ctl") or {}
                    op = ctl.get("op")
                    if op == "stop":
                        _say(f"{lid} stop requested by the broker")
                        break
                    if op in ("resume", "suspend") and ctl.get("seq") != ctl_seq:
                        try:
                            job.resume() if op == "resume" else job.suspend()
                            ctl_seq = ctl.get("seq")
                        except NotImplementedError as exc:
                            _say(exc)
                    target = ctl.get("cpu", result.get("cpu_alloc"))
                    if target != last_applied_cpu:
                        job.set_cpu(target or None)
                        last_applied_cpu = target
                    if op == "cpu":
                        ctl_seq = ctl.get("seq")
                except client.BrokerDown:
                    pass
                if rc is not None:
                    code = rc if rc >= 0 else 128 - rc
                    break
                next_hb = mono + hb_interval
            interrupted.wait(min(poll_interval, max(0, next_hb - time.monotonic())))
    except (client.ApiFailure, OSError, ValueError, RuntimeError, NotImplementedError) as exc:
        _say(exc)
        code = 127 if isinstance(exc, FileNotFoundError) else 3
    finally:
        if job is not None:
            try:
                measured, final_peak = job.memory_gb()
                peak = max(peak, measured, final_peak)
            except (OSError, RuntimeError, NotImplementedError) as exc:
                _say(f"could not measure the job container ({exc})")
            try:
                if job.alive():
                    job.stop(grace_s=2)
                safe_to_release = not job.alive()
            except (OSError, RuntimeError, NotImplementedError) as exc:
                _say(f"could not stop the job container ({exc})")
                safe_to_release = False
    return code, peak, safe_to_release


def run(req, cmd, hb_interval=5, poll_interval=0.2, backend=None):
    backend = backend or get_backend()
    req = dict(req)
    req.setdefault("idem", uuid.uuid4().hex)
    req.setdefault("launch", dict(type="foreground", cmd=cmd, cwd=os.getcwd()))
    req["machine"] = "local"
    caught = None
    interrupted = threading.Event()
    old = {}

    def on_signal(signum, _frame):
        nonlocal caught
        caught = signum
        interrupted.set()

    if threading.current_thread() is threading.main_thread():
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is not None:
                old[sig] = signal.signal(sig, on_signal)
    try:
        deadline = time.monotonic() + 600
        uncertain = False
        lease = None
        while not interrupted.is_set():
            try:
                lease = client.post("submit", req, timeout=5)["lease"]
                break
            except client.BrokerDown as exc:
                if (exc.refused and not uncertain) or time.monotonic() >= deadline:
                    _say(exc)
                    return 3
                uncertain = True
                interrupted.wait(max(0.2, poll_interval))
        if lease is None:
            return 128 + caught if caught is not None else 3
        lid = lease["id"]
        while True:
            hb = _wait_to_spawn(lid, interrupted, hb_interval, poll_interval)
            code, peak, safe = (1, 0, True) if hb is None else _run_granted(
                lease, hb, req["launch"], cmd, backend, interrupted, hb_interval, poll_interval)
            if caught is not None:
                code = 128 + caught
                _cancel(lid)
            elif hb is None:
                return code
            if not safe:
                # Keep the reservation until the broker confirms that the container has stopped.
                return code or 1
            reported = _terminal_report(lid, code, peak, lease.get("retry_count", 0)) or {}
            if caught is not None or reported.get("state") not in ("queued", "granted") or not reported.get("retry_count"):
                return code
            lease = reported
            _say(f"{lid} {lease['reason']}")
    except (client.ApiFailure, OSError, ValueError, NotImplementedError) as exc:
        _say(exc)
        return 3
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def main(argv=None):
    p = parser_for("run", "Run a command under a foreground lease on the local machine.")
    resource_flags(p)
    p.add_argument("command", nargs=argparse.REMAINDER, help="command and arguments after --")
    a = p.parse_args(argv)
    cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not cmd:
        p.error("a command is required after --")
    req = resource_request(a)
    return run(req, cmd)
