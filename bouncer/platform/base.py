"""The platform backend interface. `run.py` (foreground leases) and `node/executor.py` (detached jobs) use only this.

A backend runs a job inside a *container* that holds the job's whole process tree:
  linux   a systemd transient scope/service under the user manager (cgroup v2); falls back to a process group
  windows a named Job Object (no kill-on-close, no breakaway), created suspended then resumed
  macos   a new session / process group (setsid)
  generic plain subprocess + process group where available (portable fallback, used by tests)

A container is identified by a JSON-serialisable *ref* dict, so a different process (the broker, a restarted node)
can find it again: {"kind": "scope", "unit": "bouncer-L0042.scope", "cgroup": "/sys/fs/cgroup/...", "pid": 123,
"start": <proc start time>} / {"kind": "winjob", "name": "Local\\bouncer-L0042", "pid": 123, "start": <FILETIME>} /
{"kind": "pgid", "pgid": 123, "pid": 123, "start": <proc start time>}. `start` guards against pid reuse.

Safety: every operation acts only on processes inside the container. Nothing ever matches command lines.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field


@dataclass
class SpawnSpec:
    argv: list[str]                      # program + args (already resolved; no shell unless argv says so)
    cwd: str | None = None
    env: dict[str, str] | None = None    # full environment for the child (None = inherit)
    name: str = "job"                    # container name stem, e.g. "bouncer-L0042"
    cpu: float | None = None             # CPU cap in cores (None = uncapped)
    nice: int = 10                       # POSIX nice / Windows below-normal when > 0
    stdin_path: str | None = None        # file to feed on stdin (prompts); None = inherit (foreground) / devnull
    stdout_path: str | None = None       # None = inherit (foreground); else append to this file
    stderr_path: str | None = None       # None = inherit; "stdout" = same as stdout
    detached: bool = False               # True: must outlive the calling process (node jobs)
    extra: dict = field(default_factory=dict)


class Job(abc.ABC):
    """A running (or adopted) container."""

    ref: dict
    pid: int | None

    @abc.abstractmethod
    def poll(self) -> int | None:
        """Exit code of the root process if it has exited, else None. For adopted jobs whose exit code is unknowable
        (not our child), return None while alive and -1 ... implementations document their choice; executor treats an
        unknowable exit as `lost` unless a sidecar recorded it."""

    @abc.abstractmethod
    def wait(self, timeout: float | None = None) -> int | None:
        """Block up to timeout; return the exit code or None on timeout."""

    @abc.abstractmethod
    def alive(self) -> bool:
        """Any process still in the container (root or leftovers)."""

    @abc.abstractmethod
    def pids(self) -> list[int]:
        """All pids in the container."""

    @abc.abstractmethod
    def memory_gb(self) -> tuple[float, float]:
        """(current, peak) memory of the whole container in GB. Linux: cgroup memory.current/peak (RSS-ish);
        Windows: JobMemoryUsed/PeakJobMemoryUsed (commit); macOS/generic: Σ RSS and the max seen by this object."""

    @abc.abstractmethod
    def suspend(self) -> None:
        """Freeze every process in the container (cgroup.freeze / NtSuspendProcess each / SIGSTOP the group)."""

    @abc.abstractmethod
    def resume(self) -> None:
        ...

    @abc.abstractmethod
    def stop(self, grace_s: float = 10.0) -> None:
        """Terminate the whole tree: polite first (SIGTERM / CTRL_BREAK where possible), then hard after grace_s
        (SIGKILL the cgroup or group / TerminateJobObject)."""

    def set_cpu(self, cores: float | None) -> bool:
        """Change the CPU cap live. Return False if unsupported."""
        return False


class Backend(abc.ABC):
    name = "abstract"

    @abc.abstractmethod
    def spawn(self, spec: SpawnSpec) -> Job:
        ...

    @abc.abstractmethod
    def adopt(self, ref: dict) -> Job | None:
        """Re-open a container from its ref (after a restart, or from the broker). None if it no longer exists or
        the ref's pid/start no longer match."""

    def stop_ref(self, ref: dict, grace_s: float = 10.0) -> bool:
        j = self.adopt(ref)
        if j is None:
            return False
        j.stop(grace_s)
        return True

    @abc.abstractmethod
    def snapshot(self) -> dict:
        """Whole-machine measurements, shaped like the node-protocol state fields:
        {"os", "boot_time", "mem": {"basis", "total_gb", "used_gb", "limit_gb", "free_gb", "known"},
         "cpu": {"count", "load": [1,5,15] or None, "util_pct" or None}, "psi": {...} or None,
         "unmanaged_top": [{"name", "gb"}]}   (disks and GPUs come from sysinfo helpers)"""
