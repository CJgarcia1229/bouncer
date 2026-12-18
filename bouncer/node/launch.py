"""Translate detached launch records into backend inputs."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from bouncer.platform.base import SpawnSpec

POWERSHELL = ["powershell.exe", "-NoProfile", "-NonInteractive"]
MODELS = {"claude", "codex"}


def safe_name(name):
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", str(name)).strip("-")[:80] or "job"


def _args(args):
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise ValueError("arguments must be an array of strings")
    return args


def _windows_shim(argv, extra, env):
    exe = shutil.which(argv[0], path=env.get("PATH")) or argv[0]
    suffix = Path(exe).suffix.lower()
    if suffix == ".ps1":
        return [*POWERSHELL, "-File", exe, *argv[1:]]
    if suffix in (".bat", ".cmd"):
        # Batch files need cmd's own quoting, which differs from CreateProcess argv quoting.
        def quote(arg):
            value = subprocess.list2cmdline([arg])
            return re.sub(r'([()!^"<>&|])', r'^\1', value).replace("%", "%%")

        cmd = os.environ.get("COMSPEC") or "cmd.exe"
        tail = " ".join(map(quote, argv[1:]))
        quoted_exe = exe.replace("%", "%%")
        extra["windows_command_line"] = f'{subprocess.list2cmdline([cmd])} /d /v:off /s /c "call "{quoted_exe}" {tail}"'
        return [cmd, "/d", "/v:off", "/s", "/c", "call", exe, *argv[1:]]
    return [exe, *argv[1:]]


def build_spawn(root, record, config, *, resume=False, note=None):
    lease = record["lease"]
    launch = lease.get("launch") or {}
    kind = launch.get("type", "cmd")
    worktree = launch.get("worktree") or (lease.get("res") or {}).get("worktree")
    cwd = worktree if kind in MODELS else launch.get("cwd") or worktree
    if worktree and not Path(worktree).is_dir():
        raise ValueError(f"worktree not found: {worktree}")
    if kind in MODELS and not worktree:
        raise ValueError("model launch requires a worktree")
    if cwd and not Path(cwd).is_dir():
        raise ValueError(f"working directory not found: {cwd}")
    env = dict(os.environ)
    custom = launch.get("env") or {}
    for k, v in custom.items():
        ks, vs = str(k), str(v)
        if not ks or "=" in ks or "\x00" in ks or "\x00" in vs:
            raise ValueError(f"invalid environment variable: {ks!r}")
        env[ks] = vs
    env["BOUNCER_LEASE_ID"] = record["id"]
    env["BOUNCER_MACHINE"] = str(config.get("machine") or lease.get("machine") or "local")
    res = lease.get("res") or {}
    cpu = record.get("cpu", res.get("cpu"))
    if cpu:
        count = str(max(1, int(cpu)))
        env["BOUNCER_CPU"] = str(cpu)
        for key, value in (("CARGO_BUILD_JOBS", count), ("MAKEFLAGS", "-j" + count),
                           ("CMAKE_BUILD_PARALLEL_LEVEL", count), ("NINJAFLAGS", "-j" + count)):
            if key not in custom:
                env[key] = value
    gpu = res.get("gpu_assigned")
    match = re.fullmatch(r"(?:gpu)?(\d+)", str(gpu))
    if type(res.get("gpu_index")) is int and res["gpu_index"] >= 0:
        env["CUDA_VISIBLE_DEVICES"] = str(res["gpu_index"])
    elif match:
        env["CUDA_VISIBLE_DEVICES"] = match[1]

    extra = {"exit_file": record["exit_file"]}
    grace_s = launch.get("grace_s")
    if isinstance(grace_s, (int, float)) and not isinstance(grace_s, bool) and grace_s > 0:
        extra["grace_s"] = float(grace_s)
    stdin = None
    if kind == "cmd":
        argv = _args(launch.get("argv"))
        if not argv or not argv[0]:
            raise ValueError("cmd launch requires argv")
    elif kind == "shell":
        script = launch.get("script")
        if not isinstance(script, str):
            raise ValueError("shell launch requires a script")
        argv = [*POWERSHELL, "-Command", script] if os.name == "nt" else ["sh", "-c", script]
    elif kind == "powershell":
        if os.name != "nt":
            raise ValueError("powershell launch requires Windows")
        script = Path(launch["script"]).expanduser().resolve()
        if not script.is_file():
            raise ValueError(f"script not found: {script}")
        cwd = cwd or str(script.parent)
        argv = [*POWERSHELL, "-File", str(script), *_args(launch.get("args", []))]
    elif kind in MODELS:
        executable = str(config.get(kind + "_cmd") or kind)
        sid = record.get("session_id") if resume else None
        if sid:
            note = note or "You were paused. Check the worktree and continue where you left off."
            if kind == "claude":
                argv = [executable, "-p", "--resume", sid, "--output-format", "stream-json", "--verbose", note]
            else:
                argv = [executable, "exec", "resume", sid, "--json", note]
        else:
            if launch.get("prompt_file"):
                prompt = Path(launch["prompt_file"]).expanduser().resolve()
                if not prompt.is_file():
                    raise ValueError(f"prompt file not found: {prompt}")
            elif isinstance(launch.get("prompt"), str):
                prompt = root / "jobs" / f'{record["id"]}.prompt'
                fd = os.open(prompt, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(launch["prompt"])
            else:
                raise ValueError("model launch requires prompt or prompt_file")
            stdin = str(prompt)
            model = ["--model", str(launch["model"])] if launch.get("model") else []
            effort = str(launch["effort"]) if launch.get("effort") else None
            args = _args(launch.get("extra_args", []))
            if kind == "claude":
                argv = [executable, "-p", "--output-format", "stream-json", "--verbose", *model,
                        *(["--effort", effort] if effort else []), *args]
            else:
                argv = [executable, "exec", "--json", *model,
                        *(["-c", f"model_reasoning_effort={effort}"] if effort else []), *args, "-"]
    else:
        raise ValueError(f"unknown launch type: {kind}")

    if os.name == "nt" and kind in (MODELS | {"cmd"}):
        argv = _windows_shim(argv, extra, env)
    stderr = record["log"] + ".err" if kind in MODELS else "stdout"
    return SpawnSpec(argv, cwd=str(Path(cwd).resolve()) if cwd else str(root), env=env, name=record["container"],
                     cpu=cpu, nice=int(lease.get("nice", 10)), stdin_path=stdin, stdout_path=record["log"],
                     stderr_path=stderr, detached=True, extra=extra)


def json_events(raw):
    for line in raw.splitlines():
        try:
            value = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(value, dict):
            yield value


def session_id(path, kind):
    try:
        with open(path, "rb") as f:
            raw = f.read(256 * 1024)
    except OSError:
        return None
    for event in json_events(raw):
        if kind == "claude" and event.get("type") == "system" and event.get("subtype") == "init":
            return event.get("session_id")
        if kind == "codex" and event.get("type") == "thread.started":
            return event.get("thread_id")
    return None


def rotate_log(path, retained=5):
    path = Path(path)
    if not path.exists():
        return
    for index in range(retained, 1, -1):
        older = path.with_name(f"{path.name}.{index - 1}")
        if older.exists():
            older.replace(path.with_name(f"{path.name}.{index}"))
    path.replace(path.with_name(f"{path.name}.1"))


def read_tail(path, size=256 * 1024):
    try:
        with open(path, "rb") as f:
            end = f.seek(0, os.SEEK_END)
            f.seek(max(0, end - size))
            if end > size:
                f.readline(size)
            return f.read(size), os.fstat(f.fileno()).st_mtime
    except OSError:
        return b"", None
