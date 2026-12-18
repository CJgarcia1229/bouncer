"""Portable fallback backend: subprocess + process group (POSIX) / new process group (Windows).

Good enough for tests and for systems without a better container. It cannot adopt jobs it did not start on Windows,
and its memory numbers are a sum of RSS over the group (POSIX, via /proc or `ps`).
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

from .base import Backend, Job, SpawnSpec

GB = 1024.0 ** 3
IS_WINDOWS = os.name == "nt"


def _open_out(path):
    if path is None:
        return None
    parent = os.path.dirname(os.path.abspath(path))
    if not IS_WINDOWS:
        existed = os.path.exists(parent)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        if not existed:
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        return os.fdopen(fd, "ab", buffering=0)
    os.makedirs(parent, exist_ok=True)
    return open(path, "ab", buffering=0)


def _group_pids(pgid):
    if IS_WINDOWS:
        return []
    out = []
    if os.path.isdir("/proc"):
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                with open(f"/proc/{d}/stat", "rb") as f:
                    fields = f.read().rsplit(b")", 1)[1].split()
                if int(fields[2]) == pgid:
                    out.append(int(d))
            except (OSError, IndexError, ValueError):
                pass
        return out
    try:
        r = subprocess.run(["ps", "-A", "-o", "pid=,pgid="], capture_output=True, text=True, timeout=5)
        for line in r.stdout.splitlines():
            p = line.split()
            if len(p) == 2 and int(p[1]) == pgid:
                out.append(int(p[0]))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return out


def _rss_gb(pids):
    if not pids:
        return 0.0
    total = 0
    if os.path.isdir("/proc"):
        page = os.sysconf("SC_PAGE_SIZE")
        for p in pids:
            try:
                with open(f"/proc/{p}/statm") as f:
                    total += int(f.read().split()[1]) * page
            except (OSError, IndexError, ValueError):
                pass
        return total / GB
    try:
        r = subprocess.run(["ps", "-o", "rss=", "-p", ",".join(map(str, pids))], capture_output=True, text=True, timeout=5)
        total = sum(int(x) for x in r.stdout.split() if x.isdigit()) * 1024
    except (OSError, subprocess.SubprocessError):
        pass
    return total / GB


class GenericJob(Job):
    def __init__(self, proc: subprocess.Popen | None, pid: int, pgid: int | None, name: str,
                 start=None, boot_id=None):
        self.proc = proc
        self.pid = pid
        self.pgid = pgid
        self.start = start
        self.boot_id = boot_id
        self._gone = False
        self.peak = 0.0
        self.ref = {"kind": "pgid" if pgid else "pid", "pgid": pgid, "pid": pid, "name": name}
        if start is not None:
            self.ref["start"] = start
        if boot_id is not None:
            self.ref["boot_id"] = boot_id

    def poll(self):
        if self.proc is not None:
            return self.proc.poll()
        return None if self._pid_alive(self.pid) else -1

    def wait(self, timeout=None):
        if self.proc is not None:
            try:
                return self.proc.wait(timeout)
            except subprocess.TimeoutExpired:
                return None
        end = None if timeout is None else time.monotonic() + timeout
        while self._pid_alive(self.pid):
            if end is not None and time.monotonic() >= end:
                return None
            time.sleep(0.2)
        return -1

    @staticmethod
    def _pid_alive(pid):
        if IS_WINDOWS:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def pids(self):
        if IS_WINDOWS or not self.pgid:
            return [self.pid] if (self.proc is not None and self.proc.poll() is None) else []
        if self._gone:
            return []
        from .posix import identity_epoch, processes as posix_processes
        if self.boot_id is not None and identity_epoch() != self.boot_id:
            self._gone = True
            return []
        try:
            rows = posix_processes()
        except (OSError, subprocess.SubprocessError):
            return []
        root = next((p for p in rows if p.pid == self.pid), None)
        if root is not None:
            if self.start is not None and root.start != self.start:
                self._gone = True
                return []
            return [p.pid for p in rows if p.pgid == self.pgid and (not p.sid or p.sid == self.pgid)]
        # Root is gone (reaped or absent). Only trust remaining members if we spawned this job,
        # recorded its start time, and can verify dedicated session ownership (Linux pgid == sid == pid).
        if self.proc is None or self.start is None:
            self._gone = True
            return []
        if self.proc.poll() is None:
            return []
        if not sys.platform.startswith("linux") or not isinstance(self.start, int):
            self._gone = True
            return []
        found = [p.pid for p in rows if p.pgid == self.pgid and p.sid == self.pgid
                 and isinstance(p.start, int) and p.start >= self.start]
        if not found:
            self._gone = True
        return found

    def alive(self):
        if self.proc is not None and self.proc.poll() is None:
            return True
        return bool(self.pids())

    def memory_gb(self):
        cur = _rss_gb(self.pids())
        self.peak = max(self.peak, cur)
        return round(cur, 3), round(self.peak, 3)

    def _signal(self, sig):
        if IS_WINDOWS:
            if self.proc is not None and self.proc.poll() is None:
                self.proc.terminate()
            return
        try:
            if self.pgid:
                if not self.pids():
                    return
                os.killpg(self.pgid, sig)
            elif self.proc is not None and self.proc.poll() is None:
                os.kill(self.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def suspend(self):
        if IS_WINDOWS:
            raise NotImplementedError("the generic backend cannot suspend on Windows")
        self._signal(signal.SIGSTOP)

    def resume(self):
        if IS_WINDOWS:
            raise NotImplementedError("the generic backend cannot resume on Windows")
        self._signal(signal.SIGCONT)

    def stop(self, grace_s=10.0):
        if IS_WINDOWS:
            self._signal(None)
            return
        if self.alive():
            if grace_s > 0:
                self._signal(signal.SIGCONT)
                self._signal(signal.SIGTERM)
                end = time.monotonic() + grace_s
                while time.monotonic() < end and self.alive():
                    time.sleep(0.1)
            if self.alive():
                self._signal(signal.SIGKILL)
                end = time.monotonic() + 2
                while time.monotonic() < end and self.alive():
                    time.sleep(0.03)
        if self.proc is not None:
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                pass


class GenericBackend(Backend):
    name = "generic"

    def spawn(self, spec: SpawnSpec) -> Job:
        if spec.detached and not IS_WINDOWS:
            from .posix import PosixGroups
            return PosixGroups().spawn(spec)
        kw = {}
        if IS_WINDOWS:
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
            if spec.nice > 0:
                n = spec.nice
                kw["preexec_fn"] = lambda: os.nice(n)  # noqa: E731  (start_new_session already does setsid)
        stdin = open(spec.stdin_path, "rb") if spec.stdin_path else (subprocess.DEVNULL if spec.detached else None)
        out = _open_out(spec.stdout_path)
        err = subprocess.STDOUT if spec.stderr_path == "stdout" else _open_out(spec.stderr_path)
        try:
            p = subprocess.Popen(spec.argv, cwd=spec.cwd, env=spec.env, stdin=stdin, stdout=out, stderr=err, **kw)
        finally:
            for f in (stdin, out, err):
                if hasattr(f, "close"):
                    f.close()
        start = boot_id = None
        if not IS_WINDOWS:
            from .posix import identity_epoch, process_identity
            root = process_identity(p.pid)
            start = root.start if root else None
            boot_id = identity_epoch()
        return GenericJob(p, p.pid, None if IS_WINDOWS else p.pid, spec.name, start=start, boot_id=boot_id)

    def adopt(self, ref):
        if not IS_WINDOWS and ref.get("kind") == "pgid" and ref.get("start"):
            from .posix import PosixGroups
            return PosixGroups().adopt(ref)
        return None

    def snapshot(self):
        mem = {"basis": "ram", "total_gb": None, "used_gb": None, "limit_gb": None, "free_gb": None, "known": False}
        load = None
        if hasattr(os, "getloadavg"):
            try:
                load = [round(x, 2) for x in os.getloadavg()]
            except OSError:
                pass
        if os.path.exists("/proc/meminfo"):
            info = {}
            with open("/proc/meminfo") as f:
                for line in f:
                    k, v = line.split(":", 1)
                    info[k] = int(v.split()[0]) * 1024
            tot, avail = info.get("MemTotal", 0) / GB, info.get("MemAvailable", 0) / GB
            mem.update(total_gb=round(tot, 2), used_gb=round(tot - avail, 2), limit_gb=round(tot, 2),
                       free_gb=round(avail, 2), known=True)
        boot_id = None
        if not IS_WINDOWS:
            from .posix import identity_epoch
            boot_id = identity_epoch()
        return {"os": "windows" if IS_WINDOWS else ("macos" if sys.platform == "darwin" else "linux"),
                "boot_time": None, "boot_id": boot_id, "mem": mem,
                "cpu": {"count": os.cpu_count(), "load": load, "util_pct": None},
                "psi": None, "unmanaged_top": []}
