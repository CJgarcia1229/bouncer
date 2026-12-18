"""macOS sessions, RSS accounting, and host telemetry."""
import re

from .base import Backend
from .posix import PosixGroups
from .sysinfo import command_output, memory, posix_cpu, top_processes


class MacBackend(PosixGroups, Backend):
    name = "macos"

    def snapshot(self):
        raw_total = command_output(["sysctl", "-n", "hw.memsize"]).strip()
        total = int(raw_total) if raw_total.isdecimal() else None
        vm = command_output(["vm_stat"])
        page = re.search(r"page size of (\d+) bytes", vm)
        counts = dict(re.findall(r"^(Pages [^:]+):\s*(\d+)\.", vm, re.M))
        available = None
        if page and "Pages free" in counts:
            available = int(page[1]) * sum(int(counts.get(key, 0)) for key in
                                           ("Pages free", "Pages inactive", "Pages speculative"))
        boot = re.search(r"\bsec\s*=\s*(\d+)", command_output(["sysctl", "-n", "kern.boottime"]))
        return {"os": self.name, "boot_time": int(boot[1]) if boot else None, "mem": memory(total, available),
                "cpu": posix_cpu(), "psi": None, "unmanaged_top": top_processes()}
