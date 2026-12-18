"""Generic synthetic machines used by the broker and scheduler tests."""
from bouncer import config

NOW = 1_794_600_000.0
MIN = 60.0


def cfg():
    return config.normalize({"machines": {
        "localbox": {"type": "local", "cpu": 6, "cpu_burst": 7, "cpu_floor": 4,
                     "gpus": ["gpu0"], "gpu_vram_gb": {"gpu0": 8},
                     "disk_gates": {"/": 25, "/scratch": 50}},
        "remotebox": {"type": "ssh", "host": "node.example.invalid",
                      "gpus": ["gpu0", "gpu1"], "gpu_vram_gb": {"gpu0": 8, "gpu1": 16},
                      "slots": {"editor": 1, "heavy": 2}, "disk_gates": {"C:": 18, "D:": 30}},
    }, "lanes": {"claude": 1, "codex": 2}})


def lease(i, name=None, machine="remotebox", kind="script", state="queued", prio=50, mem=10.0, cpu=0,
          gpu=None, slots=(), worktree=None, claude=0, codex=0, est=60, queued_ago=0, started_ago=None,
          after=(), not_before=None, give_up_at=None, launch=None, pending=False, measured=None, pause="suspend"):
    started = NOW - started_ago * MIN if started_ago is not None else None
    return {"id": f"L{i:04d}", "name": name or f"job{i}", "machine": machine, "kind": kind, "prio": prio,
            "state": state, "res": {"mem_gb": mem, "cpu": cpu, "gpu": gpu, "slots": list(slots),
                                    "worktree": worktree, "claude": claude, "codex": codex},
            "est_min": est, "after": list(after), "not_before": not_before, "give_up_at": give_up_at,
            "queued_at": NOW - queued_ago * MIN, "granted_at": started, "started_at": started, "pause": pause,
            "pending_cmd": pending, "launch": launch or {"type": "cmd", "argv": ["job"]}, "on_limit": "none"}


def inp(leases, localbox=None, remotebox=None, holds=None, usage=None, peaks=None, now=NOW, config=None):
    local = {"reachable": True, "os": "linux", "cap_mem": 46.0, "cpu_count": 8, "used_gb": 10.0, "measured": {},
             "disks": {"/": 100, "/scratch": 200}, "ext_gpus_busy": []}
    remote = {"reachable": True, "os": "windows", "cap_mem": 44.8, "used_gb": 5.0, "measured": {},
              "disks": {"C:": 40, "D:": 100}, "ext_gpus_busy": []}
    local.update(localbox or {})
    remote.update(remotebox or {})
    return {"now": now, "cfg": config or cfg(), "leases": leases,
            "machines": {"localbox": local, "remotebox": remote},
            "holds": holds or {}, "usage": usage or {}, "peaks": peaks or {}}
