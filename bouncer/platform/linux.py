"""Linux cgroup v2 backend, with isolated POSIX sessions as a fallback."""
from __future__ import annotations

import os
from pathlib import Path
import re
import signal
import subprocess
import time

from .base import Backend, Job
from .posix import (GB, PosixGroups, identity_epoch, linux_process, popen, read_receipt, release_gate,
                    resolve_executable, wrapper_command)

CGROUPS = Path("/sys/fs/cgroup")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _ctl(*args, timeout=3):
    return subprocess.run(["systemctl", "--user", "--no-ask-password", *args],
                          capture_output=True, text=True, timeout=timeout, check=False)


def _unit_info(unit):
    result = _ctl("show", "-p", "ControlGroup,InvocationID,MainPID,ExecMainCode,ExecMainStatus", unit)
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


def _read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""


class CgroupJob(Job):
    def __init__(self, ref, proc=None):
        self.ref = ref
        self.pid = ref.get("pid")
        self.dir = Path(ref["cgroup"])
        self.unit = ref["unit"]
        self.proc = proc
        self.peak = 0.0

    def _same_cgroup(self):
        try:
            return list(self.ref["identity"]) == [self.dir.stat().st_dev, self.dir.stat().st_ino]
        except OSError:
            return False

    def _all_pids(self):
        if not self._same_cgroup():
            return []
        pids = set()
        for path in [self.dir / "cgroup.procs", *self.dir.glob("**/cgroup.procs")]:
            pids.update(int(pid) for pid in _read(path).split() if pid.isdecimal())
        return sorted(pids)

    def pids(self):
        pids = self._all_pids()
        receipt = self.ref.get("exit_file")
        if receipt and read_receipt(receipt) is not None:
            return [pid for pid in pids if pid != self.pid]
        return pids

    def alive(self):
        return bool(self.pids())

    def poll(self):
        receipt = self.ref.get("exit_file")
        if receipt and (code := read_receipt(receipt)) is not None:
            return code
        return self.proc.poll() if self.proc else None

    def wait(self, timeout=None):
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            code = self.poll()
            if code is not None:
                return code
            if not self.alive():
                if self.proc is not None:
                    remaining = None if end is None else max(0, end - time.monotonic())
                    try:
                        return self.proc.wait(timeout=remaining)
                    except subprocess.TimeoutExpired:
                        return None
                return -1
            if end is not None and time.monotonic() >= end:
                return None
            time.sleep(0.05)

    def memory_gb(self):
        cur = peak = 0
        if self._same_cgroup():
            cur = int(_read(self.dir / "memory.current") or 0)
            peak = int(_read(self.dir / "memory.peak") or 0)
        self.peak = max(self.peak, cur / GB, peak / GB)
        return cur / GB, self.peak

    def _signal_members(self, sig):
        # pidfds pin identity across lookup and signal. Verify membership after opening each one.
        for pid in self._all_pids():
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
            try:
                if pid in self._all_pids():
                    signal.pidfd_send_signal(fd, sig)
            except ProcessLookupError:
                pass
            finally:
                os.close(fd)

    def _freeze(self, enabled):
        if not self._same_cgroup():
            return
        value = "1" if enabled else "0"
        try:
            (self.dir / "cgroup.freeze").write_text(value)
        except OSError:
            # systemd may have write access even when its client does not.
            op = "freeze" if enabled else "thaw"
            if _ctl(op, self.unit).returncode:
                self._signal_members(signal.SIGSTOP if enabled else signal.SIGCONT)
        if not enabled:
            # A previous freeze may have used signals.
            self._signal_members(signal.SIGCONT)

    def suspend(self):
        self._freeze(True)

    def resume(self):
        self._freeze(False)

    def stop(self, grace_s=10.0):
        if self._same_cgroup() and grace_s > 0:
            self.resume()
            if _ctl("kill", "--signal=TERM", self.unit).returncode:
                self._signal_members(signal.SIGTERM)
            until = time.monotonic() + grace_s
            while self._all_pids() and time.monotonic() < until:
                time.sleep(0.03)
        if self._same_cgroup() and self._all_pids():
            try:
                (self.dir / "cgroup.kill").write_text("1")
            except OSError:
                _ctl("kill", "--signal=KILL", self.unit)
        until = time.monotonic() + 2
        while self.alive() and time.monotonic() < until:
            time.sleep(0.03)
        if self.proc is not None and not self.alive():
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass

    def set_cpu(self, cores):
        if not self._same_cgroup():
            return False
        quota = f"{max(1, cores * 100):g}%" if cores else ""
        return _ctl("set-property", "--runtime", self.unit, f"CPUQuota={quota}").returncode == 0


class LinuxBackend(PosixGroups, Backend):
    name = "linux"

    def __init__(self):
        self._probe_at = float("-inf")
        self._systemd = False
        self._version = 0

    def _manager(self):
        now = time.monotonic()
        if now - self._probe_at > 30:
            self._probe_at = now
            self._systemd = False
            if (CGROUPS / "cgroup.controllers").exists():
                try:
                    reply = _ctl("show-environment", timeout=1)
                    if reply.returncode == 0:
                        version = subprocess.check_output(["systemd-run", "--version"], text=True, timeout=1)
                        self._version = int(version.split()[1])
                        self._systemd = True
                except (OSError, ValueError, IndexError, subprocess.SubprocessError):
                    pass
        return self._systemd

    def spawn(self, spec):
        if not self._manager():
            return super().spawn(spec)
        stem = re.sub(r"[^a-zA-Z0-9_-]", "-", spec.name).strip("-") or "job"
        if not stem.startswith("bouncer-"):
            stem = "bouncer-" + stem
        unit = stem + (".service" if spec.detached else ".scope")
        args = ["systemd-run", "--user", "--quiet", "--collect", "--unit", unit, "--property=MemoryAccounting=yes"]
        if spec.cpu:
            args.append(f"--property=CPUQuota={max(1, spec.cpu * 100):g}%")
        argv = resolve_executable(spec)
        receipt = spec.extra.get("exit_file") if spec.detached else None
        persist = spec.extra.get("persist_ref")
        gate = receipt + ".start" if receipt and persist else None
        run_env = spec.env
        if spec.detached:
            grace_s = spec.extra.get("grace_s")
            timeout_stop = f"{max(0.1, float(grace_s)):g}s" if grace_s is not None else "10s"
            args.extend(["--pipe", "--wait", "--service-type=exec", "--property=KillMode=control-group",
                         f"--property=TimeoutStopSec={timeout_stop}"])
            if self._version >= 250:
                args.append("--property=ExitType=cgroup")
            if spec.nice:
                args.append(f"--property=Nice={spec.nice}")
            args.append(f"--working-directory={spec.cwd or os.getcwd()}")
            env_source = os.environ if spec.env is None else spec.env
            # Pass names only (--setenv=KEY) so systemd-run reads values from its private environ
            # instead of exposing secrets in world-readable /proc/<pid>/cmdline.
            for key, value in env_source.items():
                if (isinstance(key, str) and isinstance(value, str)
                        and _ENV_NAME.fullmatch(key) and "\x00" not in value):
                    args.append(f"--setenv={key}")
            if spec.env is not None:
                run_env = {k: v for k, v in spec.env.items()
                           if isinstance(k, str) and isinstance(v, str)
                           and k and "=" not in k and "\x00" not in k and "\x00" not in v}
                for bus_key in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "PATH"):
                    if bus_key not in run_env and bus_key in os.environ:
                        run_env[bus_key] = os.environ[bus_key]
            if receipt:
                argv = wrapper_command(receipt, argv, gate)
            if self._version >= 254:
                args.append("--expand-environment=no")
            else:
                argv = [arg.replace("$", "$$") for arg in argv]
        else:
            args.append("--scope")
            if spec.nice > 0:
                argv = ["nice", "-n", str(spec.nice), *argv]
            if self._version >= 254:
                args.append("--expand-environment=no")
        if _unit_info(unit).get("ControlGroup"):
            raise RuntimeError(f"container {unit} already exists")
        proc = popen(spec, [*args, "--", *argv], start_new_session=spec.detached, env=run_env)
        until = time.monotonic() + 4
        while True:
            info = _unit_info(unit)
            group = info.get("ControlGroup")
            if group:
                folder = CGROUPS / group.lstrip("/")
                try:
                    st = folder.stat()
                except FileNotFoundError:
                    pass
                else:
                    pid = int(info.get("MainPID", "0")) or proc.pid
                    root = linux_process(pid)
                    ref = {"kind": "scope", "unit": unit, "cgroup": str(folder), "pid": pid,
                           "identity": [st.st_dev, st.st_ino], "start": root.start if root else None,
                           "exit_file": receipt, "gate": gate, "boot_id": identity_epoch()}
                    job = CgroupJob(ref, proc)
                    if gate:
                        try:
                            persist(ref)
                            release_gate(ref)
                        except BaseException:
                            job.stop(grace_s=0)
                            raise
                    return job
            if (code := proc.poll()) is not None:
                if code != 0 and (not receipt or read_receipt(receipt) is None):
                    raise RuntimeError(f"{unit} exited with code {code} before registration")
                return CgroupJob({"kind": "scope", "unit": unit, "cgroup": str(CGROUPS / unit),
                                  "identity": [], "pid": proc.pid, "exit_file": receipt}, proc)
            if time.monotonic() >= until:
                proc.terminate()
                _ctl("stop", unit)
                raise TimeoutError(f"could not register {unit}")
            time.sleep(0.025)

    def adopt(self, ref):
        if ref.get("kind") != "scope":
            return super().adopt(ref)
        group = Path(ref.get("cgroup", ""))
        if (not group.is_relative_to(CGROUPS) or not re.fullmatch(r"bouncer-[\w-]+\.(scope|service)", ref.get("unit", ""))
                or group.name != ref["unit"] or ".." in group.parts):
            return None
        job = CgroupJob(dict(ref))
        if ref.get("boot_id") != identity_epoch() or not job._same_cgroup():
            return None
        release_gate(ref)
        return job

    def snapshot(self):
        from .sysinfo import memory, posix_cpu, top_processes
        values = {}
        for line in _read(Path("/proc/meminfo")).splitlines():
            key, _, value = line.partition(":")
            values[key] = int(value.split()[0]) * 1024
        total = values.get("MemTotal")
        avail = values.get("MemAvailable")
        boot = next((int(line.split()[1]) for line in _read(Path("/proc/stat")).splitlines()
                     if line.startswith("btime ")), None)
        psi = {}
        for line in _read(Path("/proc/pressure/memory")).splitlines():
            kind, *pairs = line.split()
            psi.update({f"{kind}{k.removeprefix('avg')}": float(v) for k, v in (pair.split("=") for pair in pairs) if k != "total"})
        return {"os": self.name, "boot_time": boot, "boot_id": identity_epoch(), "mem": memory(total, avail),
                "cpu": posix_cpu(), "psi": psi or None, "unmanaged_top": top_processes()}
