"""TOML configuration with validation and a last-good startup fallback."""
from __future__ import annotations

import copy
from contextlib import suppress
import math
import os
import re
import tempfile
import tomllib
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import paths

HOOK_HEAVY = [
    "cargo build", "cargo test", "cargo check", "cargo clippy", "cargo run", "cargo bench", "cargo nextest",
    "cargo xtask", "ninja", "make -j*", "cmake --build", "go build", "go test", "gradle*", "./gradlew*",
    "blender -b", "blender --background", "ffmpeg", "bazel build", "bazel test", "msbuild", "dotnet build",
    "dotnet test",
]
HOOK_REMOTE_HEAVY = ["blender", "UnrealEditor*", "Unity", "houdini*", "hython", "cargo build", "cargo test", "ffmpeg"]

DEFAULTS = {
    "broker": dict(listen="auto", timezone="local", history_days=30, metrics_days=7),
    "web": dict(port=paths.DEFAULT_WEB_PORT, actions=True),
    "mcp": dict(allow_holds=False),
    "lanes": dict(claude=1, codex=2),
    "usage": dict(claude_resume_margin_min=2, unparsed_limit_block_min=60, codex_primary_block_pct=95,
                  codex_secondary_block_pct=100, claude_cmd="claude", codex_cmd="codex"),
    "sched": dict(aging_minutes=10, aging_cap=30, peak_samples=10, peak_min_samples=3, peak_mult=1.1,
                  peak_halflife_days=7, peak_max_age_days=14, peak_down_min_samples=6, dur_samples=12,
                  dur_min_samples=3, dur_mult=1.15, generic_kinds=["script", "python", "adhoc"],
                  default_est_min=60, heartbeat_timeout_s=90),
    "sync": dict(interval_s=15, active_interval_s=4, busy_interval_s=6, node_stale_s=60,
                 wake_after_s=180, wake_every_s=600),
    "hook": dict(heavy=HOOK_HEAVY, remote_heavy=HOOK_REMOTE_HEAVY, extra_hosts=[],
                 suggest_kind={p: "build" for p in ("cargo", "ninja", "make", "cmake", "go")}
                 | {"ffmpeg": "ffmpeg", "blender": "render-gpu"}),
}
MACHINE = dict(mem_reserve_gb=8, cpu=0, gpus="auto", vram_margin_gb=0.5, burst_load_max=2.0,
               throttle_load_min=10.0, psi_mem_some_max=25.0, psi_mem_full_max=10.0, nice=10,
               gpu_vram_gb={}, slots={}, disk_gates={}, occupy=[], poll_s=5, log_dir="")
SSH = dict(host="", ssh_args=[], bouncer_cmd="bouncer", wake_cmd="")
PAUSE = dict(processes=[], steam=False, steam_ignore_appids=[0, 480, 431960], steam_exclude_dirs=["wallpaper_engine"],
             quiet_min=20, escalate_min=10, escalate_mem_free_gb=8)
KINDS = {
    "build": dict(mem_gb=6, cpu=4, cpu_min=2, est_min=15),
    "build-light": dict(mem_gb=3, cpu=2, prio=55, est_min=5),
    "test": dict(mem_gb=4, cpu=4, cpu_min=2, est_min=10),
    "python": dict(mem_gb=2, cpu=1, est_min=10),
    "ffmpeg": dict(mem_gb=3, cpu=4, cpu_min=2, est_min=10),
    "render-gpu": dict(machine="auto", mem_gb=6, cpu=2, gpu="any", vram_gb=4, est_min=20),
    "ml-gpu": dict(machine="auto", mem_gb=12, gpu="any", vram_gb=8, est_min=60),
    "agent": dict(machine="auto", mem_gb=4, est_min=90),
    "script": dict(mem_gb=2, est_min=10),
}


class ConfigError(Exception):
    pass


def _table(value, label):
    if not isinstance(value, dict):
        raise ConfigError(f"{label} must be a table")
    return value


def _number(value, label, minimum=0, maximum=math.inf, integer=False, positive=False):
    valid_type = type(value) is int if integer else type(value) in (int, float)
    if not valid_type or not math.isfinite(value):
        raise ConfigError(f"{label} must be {'an integer' if integer else 'a finite number'}")
    if value < minimum or value > maximum or (positive and value == 0):
        if positive and minimum == 0 and maximum == math.inf:
            raise ConfigError(f"{label} must be positive")
        if maximum == math.inf:
            raise ConfigError(f"{label} must be at least {minimum:g}")
        raise ConfigError(f"{label} must be between {minimum:g} and {maximum:g}")


def _fields(table, label, defaults, numeric_tables=(), positive=(), integer=(), skip=()):
    table = copy.deepcopy(defaults) | _table(table, label)
    for key, default in defaults.items():
        value = table[key]
        field = f"{label} {key}"
        if key in skip:
            continue
        if type(default) in (int, float):
            _number(value, field, integer=key in integer, positive=key in positive)
        elif isinstance(default, list):
            item_type = type(default[0]) if default else str
            if not isinstance(value, list) or any(type(item) is not item_type for item in value):
                raise ConfigError(f"{field} must be a list of {item_type.__name__} values")
        elif isinstance(default, dict):
            for name, item in _table(value, field).items():
                if key in numeric_tables:
                    _number(item, f"{field}.{name}", integer=key == "slots")
                elif not isinstance(item, str):
                    raise ConfigError(f"{field}.{name} must be a string")
        elif type(value) is not type(default):
            expected = "a boolean" if isinstance(default, bool) else "a string"
            raise ConfigError(f"{field} must be {expected}")
    return table


def _machine(name, raw):
    label = f"[machines.{name}]"
    _table(raw, label)
    mode = raw.get("type")
    if mode not in ("local", "ssh"):
        raise ConfigError(f'{label} type must be "local" or "ssh"')
    defaults = MACHINE | (SSH if mode == "ssh" else {})
    m = _fields(raw, label, defaults, numeric_tables=("gpu_vram_gb", "slots", "disk_gates"),
                positive=("poll_s",), integer=("nice",), skip=("cpu", "gpus", "occupy"))
    if mode == "ssh" and (not m["host"].strip() or m["host"].startswith("-") or any(c.isspace() for c in m["host"])):
        raise ConfigError(f"{label} host must be a non-empty SSH destination")
    if mode == "ssh" and not m["bouncer_cmd"].strip():
        raise ConfigError(f"{label} bouncer_cmd must be non-empty")
    cpu = m["cpu"]
    if isinstance(cpu, str):
        if not re.fullmatch(r"(?:\d+(?:\.\d+)?)%", cpu) or not 0 < float(cpu[:-1]) <= 100:
            raise ConfigError(f"{label} cpu must be a core count or a percentage in (0%, 100%]")
    else:
        _number(cpu, f"{label} cpu")
    for key in ("cpu_burst", "cpu_floor"):
        if key in m:
            _number(m[key], f"{label} {key}")
    if m["gpus"] != "auto":
        gpus = m["gpus"]
        if not isinstance(gpus, list) or any(not isinstance(g, str) or not g or g == "any" for g in gpus):
            raise ConfigError(f'{label} gpus must be "auto" or a list of GPU names')
        if len(gpus) != len(set(gpus)):
            raise ConfigError(f"{label} gpus contains duplicate names")
    if "pause_on" in m:
        m["pause_on"] = _fields(m["pause_on"], f"{label} pause_on", PAUSE)
    if not isinstance(m["occupy"], list):
        raise ConfigError(f"{label} occupy must be an array of tables")
    for i, rule in enumerate(m["occupy"]):
        field = f"{label} occupy[{i}]"
        rule = _fields(rule, field, dict(process="", lockfile="", slots=[]))
        if bool(rule["process"]) == bool(rule["lockfile"]):
            raise ConfigError(f"{field} requires exactly one of process and lockfile")
        m["occupy"][i] = rule
    return m


def normalize(raw):
    cfg = dict(raw)
    for key, defaults in DEFAULTS.items():
        integer = {
            "sched": ("aging_cap", "peak_samples", "peak_min_samples", "peak_down_min_samples",
                      "dur_samples", "dur_min_samples"),
            "lanes": ("claude", "codex"), "web": ("port",),
        }.get(key, ())
        positive = {
            "broker": ("history_days", "metrics_days"),
            "sync": ("interval_s", "active_interval_s", "busy_interval_s", "node_stale_s", "wake_every_s"),
            "sched": ("aging_minutes", "peak_samples", "peak_min_samples", "peak_mult", "peak_down_min_samples",
                      "dur_samples", "dur_min_samples", "dur_mult", "default_est_min"),
            "usage": ("unparsed_limit_block_min",),
        }.get(key, ())
        cfg[key] = _fields(cfg.get(key, {}), f"[{key}]", defaults, positive=positive, integer=integer)
    broker = cfg["broker"]
    listen = broker["listen"]
    if listen != "auto":
        try:
            endpoint = paths.parse_endpoint(listen, "")
            if endpoint.kind == "tcp" and (endpoint.host != "127.0.0.1" or not 0 < endpoint.port <= 65535):
                raise ValueError("TCP listen requires 127.0.0.1 and a port from 1 to 65535")
            if endpoint.kind == "unix" and not endpoint.path:
                raise ValueError("unix listen requires a socket path")
        except ValueError as exc:
            raise ConfigError(f"[broker] listen: {exc}") from None
    if broker["timezone"] != "local":
        try:
            ZoneInfo(broker["timezone"])
        except (ZoneInfoNotFoundError, ValueError):
            raise ConfigError(f"[broker] unknown timezone {broker['timezone']!r}") from None
    _number(cfg["web"]["port"], "[web] port", minimum=1, maximum=65535)
    _number(cfg["sched"]["heartbeat_timeout_s"], "[sched] heartbeat_timeout_s", minimum=15)
    for key in ("codex_primary_block_pct", "codex_secondary_block_pct"):
        _number(cfg["usage"][key], f"[usage] {key}", maximum=100)
    machines = _table(cfg.get("machines", {"workstation": {"type": "local"}}), "[machines]")
    for name in machines:
        if not name or name == "auto":
            raise ConfigError(f"invalid machine name {name!r}")
    cfg["machines"] = {name: _machine(name, value) for name, value in machines.items()}
    locals_ = [name for name, value in cfg["machines"].items() if value["type"] == "local"]
    if len(locals_) != 1:
        raise ConfigError("[machines] requires exactly one machine with type = \"local\"")
    cfg["local_machine"] = locals_[0]
    if "local" in machines and locals_[0] != "local":
        raise ConfigError('[machines.local] is reserved for the machine with type = "local"')
    windows = _table(cfg.get("windows", {}), "[windows]")
    cfg["windows"] = {}
    for name, raw_window in windows.items():
        label = f"[windows.{name}]"
        window = dict(_table(raw_window, label))
        window["machine"] = resolve_machine(cfg, window.get("machine", "local"))
        if window["machine"] not in machines:
            raise ConfigError(f"{label} unknown machine {window['machine']!r}")
        for field in ("start", "end"):
            value = window.get(field)
            if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
                raise ConfigError(f"{label} {field} must be HH:MM, not {value!r}")
        cfg["windows"][name] = window
    integrations = dict(_table(cfg.get("integrations", {}), "[integrations]"))
    integrations["t3"] = _fields(integrations.get("t3", {}), "[integrations.t3]", dict(notify=True, cli=""))
    cfg["integrations"] = integrations
    kinds = _table(cfg.get("kinds", KINDS), "[kinds]")
    cfg["kinds"] = {}
    for name, kind in kinds.items():
        label = f"[kinds.{name}]"
        defaults = dict(machine="local", prio=50, mem_gb=1, cpu=0, cpu_min=0, vram_gb=0, vram_share=0, slots=[])
        k = _fields(kind, label, defaults, integer=("prio",))
        if resolve_machine(cfg, k["machine"]) not in {*machines, "auto"}:
            raise ConfigError(f"{label} unknown machine {k['machine']!r}")
        _number(k["prio"], f"{label} prio", maximum=100)
        if "est_min" in k:
            _number(k["est_min"], f"{label} est_min", positive=True)
        if "gpu" in k and (not isinstance(k["gpu"], str) or not k["gpu"]):
            raise ConfigError(f"{label} gpu must be a non-empty string")
        if k["cpu_min"] > k["cpu"]:
            raise ConfigError(f"{label} cpu_min ({k['cpu_min']}) cannot exceed cpu ({k['cpu']})")
        cfg["kinds"][name] = k
    return cfg


def resolve_machine(cfg, name):
    return cfg["local_machine"] if name == "local" else name


def cpu_cap(value, count):
    if isinstance(value, str):
        return max(1, int(count * float(value[:-1]) / 100)) if count else 0
    return float(value)


def last_good_path():
    return paths.state_dir() / "config.last-good.toml"


def read(path=None):
    p = Path(path) if path is not None else paths.config_path()
    try:
        raw = p.read_bytes()
        return normalize(tomllib.loads(raw.decode("utf-8"))), raw
    except (ConfigError, OSError, ValueError) as exc:
        raise ConfigError(f"{p}: {exc}") from None


def save_last_good(raw):
    target = last_good_path()
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
            temp = Path(f.name)
            f.write(raw)
        os.replace(temp, target)
    except OSError:
        pass
    finally:
        if temp is not None:
            with suppress(OSError):
                temp.unlink(missing_ok=True)


def load(path=None):
    """Load a config without changing the last-good copy."""
    return read(path)[0]


def startup_read():
    """Return config, any fallback error, and the source to persist after startup."""
    try:
        cfg, raw = read()
        return cfg, None, raw
    except ConfigError as exc:
        try:
            return load(last_good_path()), str(exc), None
        except ConfigError:
            raise exc from None


def load_startup():
    """Return (config, error). Use the last accepted config when the current file is broken."""
    cfg, error, raw = startup_read()
    if raw is not None:
        save_last_good(raw)
    return cfg, error
