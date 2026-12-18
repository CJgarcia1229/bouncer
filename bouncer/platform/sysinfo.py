"""Bounded host probes. GPU readings are cached per process."""
from __future__ import annotations

import csv
import os
import shutil
import subprocess
import threading
import time

from .posix import GB, processes as posix_processes


def processes(*, paths=False):
    if os.name == "nt":
        from .windows import processes as windows_processes
        return windows_processes()
    return posix_processes(paths=paths)


def command_output(argv, timeout=3):
    try:
        return subprocess.check_output(argv, text=True, errors="replace", timeout=timeout, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""


def memory(total, available, *, basis="ram", limit=None):
    if limit is None:
        limit = total
    if available is not None and limit is not None:
        available = min(max(0, available), limit)
    used = limit - available if limit is not None and available is not None else None
    def gb(value):
        return round(value / GB, 3) if value is not None else None
    return {"basis": basis, "total_gb": gb(total), "limit_gb": gb(limit), "used_gb": gb(used),
            "free_gb": gb(available), "known": used is not None}


def posix_cpu():
    try:
        load = list(os.getloadavg())
    except OSError:
        load = None
    return {"count": os.cpu_count(), "load": load, "util_pct": None}


def top_processes(rows=None, managed=()):
    if rows is None:
        try:
            rows = processes()
        except (OSError, subprocess.SubprocessError):
            return []
    totals = {}
    for row in rows:
        if row.pid not in managed:
            totals[row.name] = totals.get(row.name, 0) + row.rss
    return [{"name": name, "gb": round(size / GB, 3)}
            for name, size in sorted(totals.items(), key=lambda pair: pair[1], reverse=True)[:10] if size]


def disks(paths):
    values = {}
    for path in paths:
        try:
            # shutil.disk_usage uses GetDiskFreeSpaceExW on Windows.
            target = path + "\\" if os.name == "nt" and path.endswith(":") else path
            values[path] = round(shutil.disk_usage(target).free / GB, 3)
        except OSError:
            continue
    return values


_gpu_lock = threading.Lock()
_gpu_cache = (float("-inf"), [], None)


def _integer(value):
    try:
        return int(value)
    except ValueError:
        return None


def gpus(max_age=30):
    """Return (devices, error), keeping the last successful sample through timeouts."""
    global _gpu_cache
    with _gpu_lock:
        now = time.monotonic()
        stamp, previous, error = _gpu_cache
        if now - stamp < (max(max_age, 60) if error else max_age):
            return previous, error
        try:
            output = subprocess.check_output(
                ["nvidia-smi", "--query-gpu=index,name,memory.used,memory.total,utilization.gpu",
                 "--format=csv,noheader,nounits"], text=True, errors="replace", timeout=5, stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            _gpu_cache = now, [], None
        except (OSError, subprocess.SubprocessError) as exc:
            error = "nvidia-smi timed out" if isinstance(exc, subprocess.TimeoutExpired) else "nvidia-smi failed"
            _gpu_cache = now, previous, error
        else:
            rows = csv.reader(output.splitlines(), skipinitialspace=True)
            values = [{"index": _integer(idx), "name": name, "used_mb": _integer(used),
                       "total_mb": _integer(total), "util": _integer(util)}
                      for idx, name, used, total, util in (row for row in rows if len(row) == 5)
                      if _integer(idx) is not None]
            _gpu_cache = now, values, None
        return _gpu_cache[1:]


def gpu_process_memory():
    output = command_output(["nvidia-smi", "--query-compute-apps=pid,used_memory",
                             "--format=csv,noheader,nounits"], timeout=3)
    totals = {}
    for row in csv.reader(output.splitlines(), skipinitialspace=True):
        if len(row) == 2 and (pid := _integer(row[0])) is not None and (mb := _integer(row[1])) is not None:
            totals[pid] = totals.get(pid, 0) + mb
    return totals
