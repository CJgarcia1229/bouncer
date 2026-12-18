"""Small shared helpers: time formatting (in the configured display zone), durations, workload signatures."""
import re
import time
from zoneinfo import ZoneInfo

TZ = None          # None = the system local zone; set_timezone() from [broker] timezone


def set_timezone(name):
    """"local"/None/"" = system zone, else an IANA name. Unknown names fall back to local."""
    global TZ
    if not name or name == "local":
        TZ = None
        return
    try:
        TZ = ZoneInfo(name)
    except Exception:
        TZ = None


def timezone_name():
    if TZ is not None:
        return str(TZ)
    try:
        from datetime import datetime
        return datetime.now().astimezone().tzname()
    except Exception:
        return "local"


def fmt_time(ts, with_date=False):
    if ts is None:
        return "-"
    from datetime import datetime
    d = datetime.fromtimestamp(ts, TZ)
    return d.strftime("%a %H:%M" if with_date else "%H:%M")


def fmt_dur(sec):
    if sec is None:
        return "-"
    sec = max(0, int(sec))
    if sec < 90:
        return f"{sec}s"
    m = sec // 60
    if m < 120:
        return f"{m}m"
    return f"{m // 60}h{m % 60:02d}m"


def norm_path(p, case_insensitive=False):
    """Normalise a worktree path for locking: forward slashes, no trailing slash, lower case on Windows/macOS nodes."""
    if not p:
        return None
    p = str(p).replace("\\", "/").rstrip("/")
    return p.lower() if case_insensitive else p


def lease_num(lid):
    """Numeric sort key for lease IDs so L10000 sorts after L9999."""
    if not lid:
        return (0, "")
    s = str(lid)
    if len(s) > 1 and s[0] == "L" and s[1:].isdigit():
        return (int(s[1:]), s)
    return (0, s)


_SIG_WRAPPERS = {"env", "nice", "ionice", "time", "timeout", "nohup", "stdbuf", "setsid", "sudo", "command", "exec", "chrt", "taskset"}


def _base(path):
    """Last component of a POSIX or Windows path, lower-cased."""
    return re.split(r"[\\/]", str(path))[-1].lower()


def _cmd_sig(cmd):
    """Derive a stable workload signature from a command argv list."""
    words = [str(w) for w in cmd if str(w)]
    i = 0
    while i < len(words):
        w = words[i]
        base = w.rsplit("/", 1)[-1]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
            i += 1
        elif base in _SIG_WRAPPERS:
            i += 1
            while i < len(words) and (words[i].startswith("-") or re.match(r"^[0-9.]+[smhd]?$", words[i])):
                i += 1
        else:
            break
    if i >= len(words):
        return None
    prog = words[i].rsplit("/", 1)[-1].lower()
    rest = words[i + 1:]
    if prog == "cargo":
        sub = next((a for a in rest if not a.startswith(("-", "+"))), "")
        if sub:
            return f"cargo:{sub.lower()}"
    if prog.startswith("python") or prog == "pytest":
        for j, a in enumerate(rest):
            if a == "-m" and j + 1 < len(rest):
                return f"py:{rest[j + 1].lower()}"
            if a.endswith(".py"):
                return f"py:{_base(a)}"
    if prog in ("bash", "sh", "zsh", "dash"):
        for a in rest:
            if a.endswith(".sh"):
                return f"sh:{_base(a)}"
    if prog == "blender":
        for j, a in enumerate(rest):
            if a in ("-P", "--python") and j + 1 < len(rest):
                return f"blender:{_base(rest[j + 1])}"
        for a in rest:
            if a.endswith(".blend"):
                return f"blender:{_base(a)}"
    return f"cmd:{prog}"


def workload_sig(name, kind="", owner="", launch=None):
    """Extract a stable workload signature so related batch jobs share peaks & durations without cross-polluting."""
    name = (name or "").strip()
    if not name or re.fullmatch(r"(?:[a-z0-9_-]+-)?L\d+", name):
        if isinstance(launch, dict):
            cmd = launch.get("cmd")
            if isinstance(cmd, list) and cmd:
                sig = _cmd_sig(cmd)
                if sig:
                    return sig
            scr = launch.get("script")
            if scr:
                return "ps1:" + re.split(r"[\\/]", str(scr))[-1].lower()
        return f"owner:{owner}" if owner else None
    parts = re.split(r"[-_]", name)
    kept = []
    for p in parts:
        if not p:
            continue
        if re.fullmatch(r"\d+[a-z]{0,2}", p, re.I) or re.fullmatch(r"[a-z]\d+[a-z0-9]{0,2}", p, re.I):
            if kept:
                continue
        stem = re.sub(r"\d+[a-zA-Z0-9]*$", "", p)
        if stem and len(stem) >= 2:
            if stem != p and len(stem) >= 3 and stem[-1].isupper() and stem[-2].islower():
                stem = stem[:-1]
            kept.append(stem.lower())
        elif not kept and p:
            kept.append(p.lower())
        if len(kept) >= 2:
            break
    sig = "-".join(kept) if kept else None
    return sig if sig and len(sig) >= 2 else None


def classify_wait(wait_reason):
    """Bucket a wait_reason string into a short telemetry category."""
    if not wait_reason:
        return None
    w = wait_reason.lower()
    if "backfill" in w or "shadow start" in w:
        return "backfill"
    if "waiting for " in w:
        return "after"
    if "on hold:" in w or w.startswith("paused:"):
        return "hold"
    if "unreachable" in w or "node down" in w:
        return "unreachable"
    if "disk " in w:
        return "disk"
    if "memory pressure" in w or "psi" in w:
        return "psi"
    if "usage:" in w:
        return "usage"
    if "not before" in w:
        return "not_before"
    if "gpu " in w or "gpu:" in w:
        return "gpu"
    if "mem needs" in w:
        return "mem"
    if "cpu needs" in w:
        return "cpu"
    if "slot " in w:
        return "slot"
    if "worktree" in w:
        return "worktree"
    if "lane cap" in w:
        return "lane"
    return "other"
