"""`bouncer init`: write a commented, minimal config from this machine's hardware.

    bouncer init [--force] [--print] [--name NAME] [--path FILE]

Detects RAM (Windows: the commit limit as well), CPU count, NVIDIA GPUs and the system disk, and writes one local
machine with sensible reservations. Never overwrites an existing config without --force (the old file is kept as a
timestamped backup). The result is checked with `bouncer.config` before anything is written.
"""
from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
import time

from .. import paths

GIB = 1024 ** 3


# ---- hardware probes (each can be replaced in tests) -----------------------------------------------------------------
def probe_hostname():
    return platform.node() or os.environ.get("HOSTNAME") or os.environ.get("COMPUTERNAME") or ""


def probe_cpus():
    return os.cpu_count() or 1


def probe_ram_bytes():
    """Physical RAM in bytes, or None."""
    try:
        if paths.IS_WINDOWS:
            return _win_memory_status()[0]
        if paths.IS_MACOS:
            return int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout.strip())
        with open("/proc/meminfo", encoding="ascii", errors="replace") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except Exception:
        return None


def _win_memory_status():
    import ctypes

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    m = MEMORYSTATUSEX()
    m.dwLength = ctypes.sizeof(m)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
        raise OSError("GlobalMemoryStatusEx failed")
    return m.ullTotalPhys, m.ullTotalPageFile


def probe_commit_bytes():
    """Windows commit limit (RAM + page files) in bytes via GetPerformanceInfo; None elsewhere or on failure."""
    if not paths.IS_WINDOWS:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class PERFORMANCE_INFORMATION(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("CommitTotal", ctypes.c_size_t), ("CommitLimit", ctypes.c_size_t),
                        ("CommitPeak", ctypes.c_size_t), ("PhysicalTotal", ctypes.c_size_t),
                        ("PhysicalAvailable", ctypes.c_size_t), ("SystemCache", ctypes.c_size_t),
                        ("KernelTotal", ctypes.c_size_t), ("KernelPaged", ctypes.c_size_t),
                        ("KernelNonpaged", ctypes.c_size_t), ("PageSize", ctypes.c_size_t),
                        ("HandleCount", wintypes.DWORD), ("ProcessCount", wintypes.DWORD), ("ThreadCount", wintypes.DWORD)]
        pi = PERFORMANCE_INFORMATION()
        pi.cb = ctypes.sizeof(pi)
        if not ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(pi), pi.cb):
            return None
        return pi.CommitLimit * pi.PageSize
    except Exception:
        return None


def probe_gpus():
    """NVIDIA GPUs as [{"name", "vram_mb"}] (nvidia-smi, 5 s timeout); [] when there is none."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        r = subprocess.run([exe, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    if r.returncode == 0:
        for line in r.stdout.splitlines():
            name, _, mem = line.rpartition(",")
            try:
                out.append({"name": name.strip() or "GPU", "vram_mb": int(float(mem))})
            except ValueError:
                continue
    return out


def probe_disks():
    """{path: {"total_gb", "free_gb"}} for / (or the system drive on Windows)."""
    root = (os.environ.get("SystemDrive") or "C:") if paths.IS_WINDOWS else "/"
    try:
        u = shutil.disk_usage(root + ("\\" if paths.IS_WINDOWS else ""))
    except OSError:
        return {}
    return {root: {"total_gb": u.total / GIB, "free_gb": u.free / GIB}}


PROBES = {"hostname": probe_hostname, "cpus": probe_cpus, "ram_bytes": probe_ram_bytes, "commit_bytes": probe_commit_bytes,
          "gpus": probe_gpus, "disks": probe_disks}


def detect(probes=None):
    p = dict(PROBES, **(probes or {}))
    ram = p["ram_bytes"]()
    commit = p["commit_bytes"]()
    return {"os": paths.os_name(), "hostname": p["hostname"](), "cpus": int(p["cpus"]() or 1),
            "ram_gb": ram / GIB if ram else None, "commit_gb": commit / GIB if commit else None,
            "gpus": list(p["gpus"]() or []), "disks": dict(p["disks"]() or {})}


# ---- config text ------------------------------------------------------------------------------------------------------
def sanitize_name(raw, fallback="workstation"):
    """A machine name usable as a bare TOML key and in `--machine NAME`: lower case letters, digits, - and _."""
    s = re.sub(r"[^a-z0-9_-]+", "-", (raw or "").split(".")[0].strip().lower()).strip("-_")
    if not s or s in ("auto", "local"):
        return fallback
    return s


def plan(hw, name=None):
    """-> the numbers the config is built from (kept separate from the text so tests can pin them)."""
    basis = hw["commit_gb"] if (hw["os"] == "windows" and hw.get("commit_gb")) else hw.get("ram_gb")
    basis = basis or 16.0
    reserve = min(16, max(4, round(basis * 0.15)))
    reserve = min(reserve, max(1, int(basis * 0.4)))                 # tiny machines: never reserve most of the memory
    cap = max(1.0, basis - reserve)
    cpus = hw["cpus"]
    cpu = max(1, int(cpus * 0.75))
    out = {"name": sanitize_name(name or hw.get("hostname")), "basis": basis, "reserve": reserve, "cap": cap, "cpus": cpus, "cpu": cpu,
           "slots_heavy": 1 if cpus <= 4 else 2, "gpus": hw["gpus"], "disks": {}}
    for d, u in hw["disks"].items():
        out["disks"][d] = int(max(5, min(20, round(u["total_gb"] * 0.1)))) if u.get("total_gb") else 20
    if not out["disks"]:
        out["disks"] = {"C:" if hw["os"] == "windows" else "/": 20}
    return out


KIND_BASE = [
    ("build", dict(machine="local", mem_gb=6, cpu=4, cpu_min=2, prio=50, est_min=15)),
    ("build-light", dict(machine="local", mem_gb=3, cpu=2, prio=55, est_min=5)),
    ("test", dict(machine="local", mem_gb=4, cpu=4, cpu_min=2, prio=50, est_min=10)),
    ("python", dict(machine="local", mem_gb=2, cpu=1, prio=50, est_min=10)),
    ("ffmpeg", dict(machine="local", mem_gb=3, cpu=4, cpu_min=2, prio=50, est_min=10)),
]
GPU_KINDS = [
    ("render-gpu", dict(machine="auto", mem_gb=6, cpu=2, gpu="any", vram_gb=4, prio=50, est_min=20)),
    ("ml-gpu", dict(machine="auto", mem_gb=12, gpu="any", vram_gb=8, prio=50, est_min=60)),
]
TAIL_KINDS = [
    ("agent", dict(machine="auto", mem_gb=4, prio=50, est_min=90)),
    ("script", dict(machine="local", mem_gb=2, prio=50, est_min=10)),
]
KIND_COMMENTS = {"agent": "a Claude Code / Codex lane (type claude|codex adds the lane automatically)"}


def _num(x):
    return f"{x:g}" if isinstance(x, float) else str(x)


def _kind_text(name, k, cap, min_vram_gb=None, comment=None, prefix=""):
    k = dict(k)
    k["mem_gb"] = min(k["mem_gb"], max(1, int(cap * 0.5)))           # a kind must fit on this machine's capacity
    if "cpu" in k:
        k["cpu"] = max(1, k["cpu"])
    if "vram_gb" in k and min_vram_gb:
        k["vram_gb"] = min(k["vram_gb"], max(1, int(min_vram_gb)))
    lines = [f"[kinds.{name}]" + (f"                 # {comment}" if comment else "")]
    for key, v in k.items():
        lines.append(f"{key} = " + (f'"{v}"' if isinstance(v, str) else _num(v)))
    return "\n".join(prefix + ln for ln in lines)


def render_config(hw, name=None, now=None):
    from ..hook import DEFAULT_HEAVY, DEFAULT_REMOTE_HEAVY, DEFAULT_SUGGEST_KIND
    p = plan(hw, name)
    n = p["name"]
    win = hw["os"] == "windows"
    basis_note = (f"commit limit {p['basis']:.0f} GB (RAM + page files)" if win and hw.get("commit_gb")
                  else f"{p['basis']:.0f} GB RAM" if hw.get("ram_gb") else "memory not detected, assumed 16 GB")
    when = time.strftime("%Y-%m-%d", time.localtime(now or time.time()))
    L = []
    a = L.append
    a(f"# Bouncer configuration, written by `bouncer init` on {when}.")
    a("# The reference with every option is examples/bouncer.toml in the Bouncer repository. Edit freely: the broker")
    a("# re-reads this file on `bouncer reload` (or SIGHUP) and keeps the last good copy if a change is invalid.")
    a("")
    a("[broker]")
    a('listen = "auto"            # a unix socket on Linux/macOS, 127.0.0.1:47810 + a token file on Windows')
    a('timezone = "local"         # display zone for times: "local" or an IANA name like "Europe/Berlin"')
    a("")
    a("[web]")
    a("port = 47811               # `bouncer web` / `bouncer gui`, bound to 127.0.0.1 only")
    a("actions = true             # allow cancel / priority / hold from the dashboard")
    a("")
    a("[mcp]")
    a("allow_holds = false        # holds are a human control; agents may read, submit and cancel their own jobs")
    a("")
    a("# ---- this machine -----------------------------------------------------------------------------------------------")
    a("# Exactly one machine has type = \"local\": the one the broker runs on.")
    a(f"# Detected: {basis_note}, {p['cpus']} CPUs, " + (f"{len(p['gpus'])} NVIDIA GPU(s)" if p["gpus"] else "no NVIDIA GPU")
      + f", {hw['os']}.")
    a(f"[machines.{n}]")
    a('type = "local"')
    a(f"mem_reserve_gb = {p['reserve']}            # kept free for the desktop and everything Bouncer does not manage; "
      f"capacity = {p['basis']:.0f} - {p['reserve']}")
    a(f"cpu = {p['cpu']}                       # cores jobs may reserve (a number, or a percentage such as \"75%\")")
    if p["gpus"]:
        a('gpus = "auto"                # every GPU nvidia-smi reports, named gpu0, gpu1, ...')
        for i, g in enumerate(p["gpus"]):
            a(f"#   gpu{i}: {g['name']}, {g['vram_mb'] / 1024:.0f} GB")
    a("nice = 10                    # jobs run at lower priority than your desktop")
    a("")
    a(f"[machines.{n}.disk_gates]       # new jobs wait while free space (GB) is below these")
    for d, gb in p["disks"].items():
        a(f'"{d}" = {gb}')
    a("")
    a(f"[machines.{n}.slots]            # named counters that kinds and --slot can take")
    a(f"heavy = {p['slots_heavy']}")
    a("")
    a("# To pause jobs while you game, add to this machine:")
    a(f"# [machines.{n}.pause_on]")
    a('# processes = ["eldenring*", "cs2*"]')
    a("# steam = true")
    a("# quiet_min = 20")
    a("")
    a("# To add another machine over SSH (install Bouncer there and run `bouncer service install --node`):")
    a("# [machines.gpu-box]")
    a('# type = "ssh"')
    a('# host = "gpu-box"            # anything `ssh` accepts; an alias from ~/.ssh/config is best')
    a('# bouncer_cmd = "bouncer"     # Windows nodes: "py -m bouncer"')
    a("# mem_reserve_gb = 6")
    a("")
    a("# ---- model lanes: concurrent Claude / Codex jobs across all machines ---------------------------------------------")
    a("[lanes]")
    a("claude = 1")
    a("codex = 2")
    a("")
    a("# ---- agent integrations -----------------------------------------------------------------------------------------")
    a("[hook]")
    a("# Commands the Claude Code hook turns away unless they run through `bouncer run` / `bouncer submit` or start with")
    a("# BOUNCER_OK=1. A word is a program name (trailing * = prefix); two words match the program plus its first")
    a("# argument; \"make -j*\" matches an option.")
    a("heavy = [" + _wrap([f'"{h}"' for h in DEFAULT_HEAVY]) + "]")
    a("# ssh to a node host with one of these as the remote program is turned away too (use `bouncer submit`).")
    a("remote_heavy = [" + _wrap([f'"{h}"' for h in DEFAULT_REMOTE_HEAVY]) + "]")
    a("extra_hosts = []           # node hosts are added automatically from [machines.*].host")
    a("")
    a("[hook.suggest_kind]        # program -> kind named in the hook's message")
    for k, v in DEFAULT_SUGGEST_KIND.items():
        a(f'{k} = "{v}"')
    a("")
    a("[integrations.t3]")
    a("notify = true              # a job submitted from a T3 Code thread wakes that thread when it ends")
    a('cli = ""                   # path to `t3`; default: $T3CODE_CLI_PATH at submit time, then PATH')
    a("")
    a("# ---- kinds: default resources per class of job (command-line flags override each) -------------------------------")
    a("# machine: \"local\", a machine name, or \"auto\" (best ETA). prio 0-100, higher first.")
    a("")
    min_vram = min((g["vram_mb"] for g in p["gpus"]), default=0) / 1024
    kinds = [_kind_text(k, v, p["cap"]) for k, v in KIND_BASE]
    if p["gpus"]:
        kinds += [_kind_text(k, v, p["cap"], min_vram) for k, v in GPU_KINDS]
    else:
        kinds.append("# GPU kinds: uncomment when this machine or a node has an NVIDIA GPU.\n" + "\n\n".join(
            _kind_text(k, v, p["cap"], prefix="# ") for k, v in GPU_KINDS))
    kinds += [_kind_text(k, v, p["cap"], comment=KIND_COMMENTS.get(k)) for k, v in TAIL_KINDS]
    a("\n\n".join(kinds))
    a("")
    return "\n".join(L)


def _wrap(items, width=112, indent="         "):
    lines, cur = [], ""
    for it in items:
        piece = it + ", "
        if cur and len(cur) + len(piece) > width:
            lines.append(cur.rstrip())
            cur = ""
        cur += piece
    lines.append(cur.rstrip().rstrip(","))
    return ("\n" + indent).join(lines)


# ---- writing ----------------------------------------------------------------------------------------------------------
def target_path(explicit=None):
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    if os.environ.get("BOUNCER_CONFIG"):
        return os.path.abspath(os.path.expanduser(os.environ["BOUNCER_CONFIG"]))
    if os.environ.get("BOUNCER_HOME"):
        return os.path.join(os.path.expanduser(os.environ["BOUNCER_HOME"]), "bouncer.toml")
    return str(paths.config_dir() / "bouncer.toml")


def validate(text):
    """Raise ValueError if the text is not valid TOML or the config module rejects it."""
    import tomllib
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"not valid TOML: {e}") from None
    try:
        from .. import config
        normalize = getattr(config, "normalize", None)
        err = getattr(config, "ConfigError", ValueError)
    except ImportError:
        return raw
    if normalize:
        try:
            normalize(raw)
        except err as e:
            raise ValueError(str(e)) from None
    return raw


def unique_backup_path(path):
    """Return a non-existent `<path>.bak-YYYYMMDD-HHMMSSffffff` (with -1, -2 suffix on collision)."""
    from datetime import datetime
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S%f")
    base = f"{path}.bak-{stamp}"
    cand = base
    i = 1
    while os.path.lexists(cand):
        cand = f"{base}-{i}"
        i += 1
    return cand


def main(argv=None):
    ap = argparse.ArgumentParser(prog="bouncer init", description="Write a Bouncer config from this machine's hardware.")
    ap.add_argument("--force", action="store_true", help="overwrite an existing config (a timestamped backup is kept)")
    ap.add_argument("--print", dest="print_only", action="store_true", help="print the config instead of writing it")
    ap.add_argument("--name", help="machine name (default: the sanitised host name)")
    ap.add_argument("--path", help="config file to write (default: $BOUNCER_CONFIG or the per-user config directory)")
    args = ap.parse_args(argv)
    hw = detect()
    text = render_config(hw, args.name)
    try:
        validate(text)
    except ValueError as e:
        print(f"bouncer init: the generated config is invalid ({e}). This is a bug; please report it. "
              "Use --print to see it.", file=sys.stderr)
        return 1
    if args.print_only:
        sys.stdout.write(text)
        return 0
    path = target_path(args.path)
    if os.path.islink(path):
        print(f"bouncer init: {path} is a symlink (-> {os.readlink(path)}); refusing to replace it. "
              "Edit the target directly or replace the symlink with a regular file.", file=sys.stderr)
        return 1
    if os.path.exists(path) and not args.force:
        print(f"bouncer init: {path} already exists. Use --force to replace it (a backup is kept) or --print to see what "
              "init would write.", file=sys.stderr)
        return 1
    os.makedirs(os.path.dirname(path), exist_ok=True)
    backup = None
    if os.path.exists(path):
        backup = unique_backup_path(path)
        shutil.copy2(path, backup)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)
    p = plan(hw, args.name)
    print(f"wrote {path}" + (f" (previous config saved as {backup})" if backup else ""))
    print(f"  machine {p['name']}: {p['basis']:.0f} GB memory basis - {p['reserve']} GB kept free, {p['cpu']} of {p['cpus']} CPUs"
          + (f", {len(p['gpus'])} GPU(s)" if p["gpus"] else ""))
    print("next:\n  bouncer service install && bouncer service start    # run the broker at login\n"
          "  bouncer integrate claude                              # or: codex, t3, all\n"
          "  bouncer doctor                                        # check everything")
    return 0


if __name__ == "__main__":
    sys.exit(main())
