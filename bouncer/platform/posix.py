"""POSIX sessions and process identities shared by the Linux and macOS backends."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

if __package__:
    from .base import Job
else:
    Job = object

GB = 1024 ** 3


@dataclass(frozen=True)
class Process:
    pid: int
    name: str
    rss: int = 0
    pgid: int = 0
    start: int | str | None = None
    state: str = ""
    exe: str = ""
    cwd: str = ""
    sid: int = 0


def linux_process(pid, *, paths=False):
    try:
        comm, fields = Path(f"/proc/{pid}/stat").read_text(errors="replace").rsplit(")", 1)
        parts = fields.split()
        base = f"/proc/{pid}"
        values = {}
        if paths:
            for key in ("exe", "cwd"):
                try:
                    values[key] = os.readlink(f"{base}/{key}")
                except OSError:
                    pass
        return Process(pid, comm.split("(", 1)[1], max(0, int(parts[21])) * os.sysconf("SC_PAGE_SIZE"),
                       int(parts[2]), int(parts[19]), parts[0], **values, sid=int(parts[3]))
    except (OSError, IndexError, ValueError):
        return None


def _parse_ps_line(line, *, include_zombies=False):
    fields = line.split(None, 9)
    if len(fields) != 10 or (not include_zombies and fields[3].startswith("Z")):
        return None
    try:
        pid, pgid, rss = map(int, fields[:3])
    except ValueError:
        return None
    exe = fields[9]
    return Process(pid, os.path.basename(exe), rss * 1024, pgid, " ".join(fields[4:9]), fields[3], exe)


def processes(*, paths=False):
    if sys.platform.startswith("linux"):
        return [p for entry in os.scandir("/proc") if entry.name.isdecimal()
                if (p := linux_process(int(entry.name), paths=paths)) and p.state != "Z"]
    command = ["ps", "-axww", "-o", "pid=,pgid=,rss=,state=,lstart=,comm="]
    # A detached wrapper checks its own process group for surviving children.
    # Keep the ps probe outside that group so it never counts itself as a child.
    result = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=4, check=True,
                            start_new_session=True, env={**os.environ, "LC_ALL": "C"})
    rows = []
    for line in result.stdout.splitlines():
        row = _parse_ps_line(line, include_zombies=False)
        if row is not None:
            rows.append(row)
    return rows


def process_identity(pid):
    if sys.platform.startswith("linux"):
        return linux_process(pid)
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "pid=,pgid=,rss=,state=,lstart=,comm="],
                                capture_output=True, text=True, errors="replace", timeout=4, check=False,
                                env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    for line in result.stdout.splitlines():
        row = _parse_ps_line(line, include_zombies=True)
        if row is not None and row.pid == pid:
            return row
    return None


def popen(spec, argv, **kwargs):
    env = kwargs.pop("env", spec.env)
    with ExitStack() as files:
        def output(path):
            if path is None:
                return None
            p = Path(path)
            existed = p.parent.exists()
            p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not existed:
                try:
                    os.chmod(p.parent, 0o700)
                except OSError:
                    pass
            fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            return files.enter_context(os.fdopen(fd, "ab", buffering=0))

        stdin = (files.enter_context(open(spec.stdin_path, "rb")) if spec.stdin_path
                 else subprocess.DEVNULL if spec.detached else None)
        out = output(spec.stdout_path)
        err = subprocess.STDOUT if spec.stderr_path == "stdout" else output(spec.stderr_path)
        return subprocess.Popen(argv, cwd=spec.cwd, env=env, stdin=stdin, stdout=out, stderr=err, **kwargs)


def wrapper_command(receipt, argv, gate=None, group=False):
    return [sys.executable, str(Path(__file__).resolve()), "--job", str(receipt), gate or "", str(int(group)), *argv]


def release_gate(ref):
    if gate := ref.get("gate"):
        Path(gate).touch(mode=0o600, exist_ok=True)


def identity_epoch():
    if sys.platform.startswith("linux"):
        try:
            return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except OSError:
            pass
    return None


def resolve_executable(spec):
    argv = spec.argv
    path = spec.env.get("PATH", os.defpath) if spec.env is not None else None
    cwd = Path(spec.cwd or os.getcwd())
    directories = os.get_exec_path() if path is None else path.split(os.pathsep)
    search_path = os.pathsep.join(str(cwd / directory) for directory in directories)
    program = str(cwd / argv[0]) if os.sep in argv[0] else argv[0]
    if not (executable := shutil.which(program, path=search_path)):
        raise FileNotFoundError(argv[0])
    return [executable, *argv[1:]]


def read_receipt(path):
    try:
        return int(Path(path).read_text(encoding="ascii"))
    except (OSError, ValueError):
        return None


class GroupJob(Job):
    def __init__(self, ref, proc=None):
        self.ref = ref
        self.pid = ref["pid"]
        self.proc = proc
        self.peak = 0.0
        self._gone = False

    def members(self):
        if self._gone:
            return []
        if self.ref.get("boot_id") is not None and self.ref.get("boot_id") != identity_epoch():
            self._gone = True
            return []
        rows = processes()
        root = next((p for p in rows if p.pid == self.pid), None)
        start = self.ref.get("start")
        if root is not None:
            if start is not None and root.start != start:
                self._gone = True
                return []
            return [p for p in rows if p.pgid == self.pid and (not p.sid or p.sid == self.pid)]
        if self.proc is None:
            self._gone = True
            return []
        if self.proc.poll() is None:
            return []
        if sys.platform.startswith("linux"):
            found = [p for p in rows if p.pgid == self.pid and p.sid == self.pid
                     and (not isinstance(start, int) or (isinstance(p.start, int) and p.start >= start))]
        else:
            found = [p for p in rows if p.pgid == self.pid]
        if not found:
            self._gone = True
        return found

    def poll(self):
        receipt = self.ref.get("exit_file")
        if receipt and (code := read_receipt(receipt)) is not None:
            return code
        return self.proc.poll() if self.proc else None

    def wait(self, timeout=None):
        if self.proc is not None and not self.ref.get("exit_file"):
            try:
                return self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                return None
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
                return self.poll() if self.poll() is not None else -1
            if end is not None and time.monotonic() >= end:
                return None
            time.sleep(0.05)

    def pids(self):
        rows = self.members()
        # The detached session leader stays alive to anchor the group after the workload exits.
        if self.ref.get("exit_file") and self.poll() is not None:
            rows = [p for p in rows if p.pid != self.pid]
        return [p.pid for p in rows]

    def alive(self):
        return bool(self.pids())

    def memory_gb(self):
        current = sum(p.rss for p in self.members()) / GB
        self.peak = max(current, self.peak)
        return current, self.peak

    def _signal(self, sig):
        members = self.members()
        if not members:
            return
        has_root = any(p.pid == self.pid for p in members)
        if not has_root:
            # After root exits, only signal our own spawned session/pgid while verified members remain.
            if self.proc is None or self._gone:
                return
            if sys.platform.startswith("linux") and not all(p.pgid == self.pid and p.sid == self.pid for p in members):
                return
        try:
            os.killpg(self.pid, sig)
        except ProcessLookupError:
            pass

    def suspend(self):
        self._signal(signal.SIGSTOP)

    def resume(self):
        self._signal(signal.SIGCONT)

    def stop(self, grace_s=10.0):
        if grace_s > 0:
            self.resume()
            self._signal(signal.SIGTERM)
            end = time.monotonic() + grace_s
            while self.alive() and time.monotonic() < end:
                time.sleep(0.05)
        if self.alive():
            self._signal(signal.SIGKILL)
            end = time.monotonic() + 2
            while self.alive() and time.monotonic() < end:
                time.sleep(0.03)
        if self.proc is not None:
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass


class PosixGroups:
    def spawn(self, spec):
        argv = resolve_executable(spec)
        receipt = spec.extra.get("exit_file") if spec.detached else None
        persist = spec.extra.get("persist_ref")
        gate = receipt + ".start" if receipt and persist else None
        if receipt:
            argv = wrapper_command(receipt, argv, gate, group=True)
        if spec.nice > 0:
            argv = ["nice", "-n", str(spec.nice), *argv]
        proc = popen(spec, argv, start_new_session=True)
        root = process_identity(proc.pid)
        ref = {"kind": "pgid", "pid": proc.pid, "pgid": proc.pid, "name": spec.name,
               "start": root.start if root else None, "exit_file": receipt, "gate": gate,
               "boot_id": identity_epoch()}
        job = GroupJob(ref, proc)
        if gate:
            try:
                persist(ref)
                release_gate(ref)
            except BaseException:
                job.stop(grace_s=0)
                raise
        return job

    def adopt(self, ref):
        if ref.get("kind") != "pgid" or not ref.get("start"):
            return None
        if ref.get("boot_id") != identity_epoch():
            return None
        pid = ref.get("pid")
        if not isinstance(pid, int) or pid <= 1 or pid != ref.get("pgid"):
            return None
        root = process_identity(pid)
        if not root or root.pgid != pid or root.start != ref["start"] or root.state.startswith("Z"):
            return None
        release_gate(ref)
        return GroupJob(dict(ref))


def _wait_for_workload(path, gate, group, argv):
    # A caught signal is reset to its default on exec in the workload.
    signal.signal(signal.SIGTERM, lambda *_: None)
    if gate:
        end = time.monotonic() + 30
        while not Path(gate).exists():
            if time.monotonic() >= end:
                return 125
            time.sleep(0.025)
    try:
        code = subprocess.call(argv)
    except OSError as exc:
        print(exc, file=sys.stderr)
        code = 127
    path = Path(path)
    tmp = path.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write(str(code))
    tmp.replace(path)
    if group == "1":
        while any(p.pgid == os.getpid() and p.pid != os.getpid() for p in processes()):
            time.sleep(0.25)
    return code if code >= 0 else 128 - code


if __name__ == "__main__" and sys.argv[1:2] == ["--job"]:
    raise SystemExit(_wait_for_workload(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5:]))
