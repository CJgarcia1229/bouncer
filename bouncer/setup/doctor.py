"""`bouncer doctor`: what works, what does not, and the one command that fixes it.

Prints ✓ (fine), ! (works, but worth a look), ✗ (broken) or - (not applicable here), each ✗ and ! with a fix line.
Exits 1 when anything is ✗.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys

from .. import __version__, paths

OK, WARN, FAIL, NA = "ok", "warn", "fail", "na"
SYMBOL = {OK: "✓", WARN: "!", FAIL: "✗", NA: "-"}


class Check:
    def __init__(self, status, name, detail="", fix=""):
        self.status, self.name, self.detail, self.fix = status, name, detail, fix

    def as_dict(self):
        return {"status": self.status, "name": self.name, "detail": self.detail, "fix": self.fix}


def _run(argv, timeout=15):
    """-> (returncode, output); 127 when the program does not exist, 124 on timeout."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    except OSError as e:
        return 126, str(e)


def _which(name):
    return shutil.which(name)


# ---- individual checks -------------------------------------------------------------------------------------------------
def check_python():
    v = sys.version_info
    ver = f"{v[0]}.{v[1]}.{v[2]}"
    if tuple(v[:2]) < (3, 11):
        return Check(FAIL, "python", f"{ver}: Bouncer needs 3.11 or newer",
                     "install Python 3.11+ and reinstall Bouncer with it (pipx install --python python3.12 ...)")
    return Check(OK, "python", f"{ver} at {sys.executable}")


def check_config():
    p = paths.config_path()
    if not p.exists():
        return Check(FAIL, "config", f"no config at {p}", "bouncer init"), None
    try:
        from .. import config
        cfg = config.load(p)
    except Exception as e:                           # ConfigError, OSError, TOML errors
        return Check(FAIL, "config", f"{p}: {e}", f"edit {p} (the broker keeps its last good copy meanwhile), then `bouncer reload`"), None
    n_ssh = sum(1 for m in cfg["machines"].values() if m["type"] == "ssh")
    return Check(OK, "config", f"{p} ({len(cfg['machines'])} machine(s), {n_ssh} over ssh, {len(cfg['kinds'])} kinds)"), cfg


def check_broker():
    from .. import client
    ep = paths.broker_endpoint()
    try:
        r = client.get("ping", timeout=2)
    except client.BrokerDown as e:
        return Check(FAIL, "broker", f"not reachable at {ep}: {e}", "bouncer service start   (or `bouncer daemon` in a terminal)"), None
    except client.ApiFailure as e:
        return Check(FAIL, "broker", f"answers at {ep} but refuses us: {e}", "check the token file and BOUNCER_ENDPOINT"), None
    v = r.get("version")
    if v and v != __version__:
        return Check(WARN, "broker", f"{ep}, version {v} but this CLI is {__version__}",
                     "restart the broker after upgrading: bouncer service restart"), r
    detail = f"{ep}, version {v}"
    try:
        st = client.get("status", timeout=3)
        if st.get("config_error"):
            return Check(WARN, "broker", f"{detail}; it is running the last good config: {st['config_error']}",
                         "fix the config file, then `bouncer reload`"), r
        down = [n for n, m in (st.get("machines") or {}).items() if not m.get("reachable", True)]
        if down:
            return Check(WARN, "broker", f"{detail}; unreachable machine(s): {', '.join(down)}", "see the node checks below"), r
    except (client.BrokerDown, client.ApiFailure):
        pass
    return Check(OK, "broker", detail), r


def check_service(broker_up):
    from . import service
    info = service.status_info("broker")
    if not info["supported"]:
        return Check(WARN if broker_up else FAIL, "service", info["detail"],
                     "run `bouncer daemon` under your own supervisor, or log in through a normal session so the systemd user manager exists")
    if info["installed"] and info["running"]:
        return Check(OK, "service", f"{info['where']} ({info['detail'] or 'running'})")
    if info["installed"]:
        return Check(FAIL, "service", f"installed ({info['where']}) but not running: {info['detail']}", "bouncer service start; bouncer service logs")
    if broker_up:
        return Check(WARN, "service", "the broker runs, but not as a service: it will not come back after a reboot or logout",
                     "bouncer service install")
    return Check(FAIL, "service", "not installed", "bouncer service install")


def check_node(name, m):
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", *m.get("ssh_args", []), m["host"],
            *m["bouncer_cmd"].split(), "--version"]
    rc, out = _run(argv, timeout=20)
    label = f"node {name}"
    if rc == 0 and "bouncer" in out.lower():
        v = out.split()[-1] if out.split() else "?"
        if v != __version__:
            return Check(WARN, label, f"{m['host']} runs bouncer {v}, the broker is {__version__}",
                         f"upgrade it: ssh {m['host']} {m['bouncer_cmd']} ... (pipx upgrade bouncer-broker), then restart the node service")
        return Check(OK, label, f"{m['host']} answers: {out.strip().splitlines()[-1]}")
    low = out.lower()
    if out == "ssh: not found":
        return Check(FAIL, label, "the ssh client is not installed", "install OpenSSH client")
    if "permission denied" in low or "publickey" in low:
        fix = f"set up key login: ssh-copy-id {m['host']}   (BatchMode forbids password prompts)"
    elif "not found" in low or "not recognized" in low or "no such file" in low or "is not recognized" in low:
        fix = (f"install Bouncer on {m['host']} and make `{m['bouncer_cmd']} --version` work in a non-interactive ssh session "
               f"(set bouncer_cmd = \"/full/path/bouncer\" or \"py -m bouncer\" for Windows in [machines.{name}])")
    elif rc == 124 or "timed out" in low or "connection refused" in low or "no route" in low or "could not resolve" in low:
        fix = f"is {m['host']} on and reachable? try: ssh {m['host']}   (add wake_cmd to the config to wake it)"
    elif "host key" in low:
        fix = f"accept the host key once: ssh {m['host']}"
    else:
        fix = f"run it by hand to see why: ssh {m['host']} {m['bouncer_cmd']} --version"
    return Check(FAIL, label, f"{m['host']}: {out.strip().splitlines()[-1] if out.strip() else 'no output'} (exit {rc})", fix)


def check_nvidia(cfg):
    exe = _which("nvidia-smi")
    wants_gpu = False
    if cfg:
        for m in cfg["machines"].values():
            if m["type"] == "local" and m.get("gpus") not in ("auto", [], None) and m.get("gpus"):
                wants_gpu = True
    if not exe:
        if wants_gpu:
            return Check(FAIL, "nvidia-smi", "not found, but the local machine lists GPUs", "install the NVIDIA driver, or remove `gpus` from the config")
        return Check(NA, "nvidia-smi", "not found (fine without an NVIDIA GPU)")
    rc, out = _run([exe, "--query-gpu=name,memory.total", "--format=csv,noheader"], timeout=8)
    if rc != 0:
        return Check(FAIL, "nvidia-smi", f"exit {rc}: {out[:150]}", "check the driver: nvidia-smi; reboot after a driver update")
    n = len([ln for ln in out.splitlines() if ln.strip()])
    return Check(OK, "nvidia-smi", f"{n} GPU(s): {out.splitlines()[0].strip()}" + (" ..." if n > 1 else ""))


def check_systemd_user():
    if not paths.IS_LINUX:
        return Check(NA, "systemd user manager", "Linux only")
    if not _which("systemctl"):
        return Check(WARN, "systemd user manager", "no systemd: jobs run in process groups and the daemon needs your own supervisor",
                     "run `bouncer daemon` from your init system or a terminal multiplexer")
    rc, out = _run(["systemctl", "--user", "is-system-running"], timeout=8)
    state = out.strip().splitlines()[-1] if out.strip() else ""
    if state in ("running", "degraded"):
        return Check(OK, "systemd user manager", state)
    return Check(FAIL, "systemd user manager", state or f"exit {rc}",
                 "log in through a normal session (ssh needs `loginctl enable-linger $USER` and a re-login), then retry")


def check_cgroup():
    if not paths.IS_LINUX:
        return Check(NA, "cgroup v2", "Linux only")
    if not os.path.exists("/sys/fs/cgroup/cgroup.controllers"):
        return Check(WARN, "cgroup v2", "not mounted: jobs are tracked as process groups, without exact memory accounting, CPU caps or freezing",
                     "boot with systemd.unified_cgroup_hierarchy=1 (the default on current distributions)")
    uid = os.getuid()
    deleg = f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/cgroup.controllers"
    try:
        with open(deleg, encoding="ascii") as f:
            ctl = f.read().split()
    except OSError:
        return Check(OK, "cgroup v2", "unified hierarchy (delegation not visible from here)")
    missing = [c for c in ("memory", "cpu") if c not in ctl]
    if missing:
        return Check(WARN, "cgroup v2", f"user session has no delegated {', '.join(missing)} controller: jobs cannot be accounted or capped precisely",
                     "add Delegate=cpu memory to a drop-in for user@.service (see docs/install.md)")
    return Check(OK, "cgroup v2", "unified hierarchy, memory and cpu delegated to your session")


def integration_checks(ctx=None):
    from . import integrate
    ctx = ctx or integrate.Ctx()
    st = integrate.status(ctx)
    errors = st.get("errors") or {}
    out = []
    claude, codex, t3 = (integrate.present(ctx, n) for n in ("claude", "codex", "t3"))
    if claude:
        out.append(_installed("hook (Claude Code)", st["claude_hook"], "bouncer integrate claude", errors.get("claude_hook")))
        out.append(_installed("MCP server (Claude Code)", st["claude_mcp"], "bouncer integrate claude", errors.get("claude_mcp")))
    else:
        out.append(Check(NA, "Claude Code", "not found on this machine"))
    if codex:
        out.append(_installed("MCP server (Codex)", st["codex_mcp"], "bouncer integrate codex", errors.get("codex_mcp")))
    else:
        out.append(Check(NA, "Codex", "not found on this machine"))
    if t3:
        out.append(_installed("MCP server (T3 Code)", st["t3_mcp"], "bouncer integrate t3", errors.get("t3_mcp")))
    else:
        out.append(Check(NA, "T3 Code", "not found on this machine"))
    for label, key, there in (("Claude Code", "claude_skills", claude), ("Codex", "codex_skills", codex)):
        have, missing = st[key]
        if not there:
            continue
        if not missing:
            out.append(Check(OK, f"skills ({label})", ", ".join(have)))
        else:
            out.append(Check(WARN if have else FAIL, f"skills ({label})", f"missing: {', '.join(missing)}",
                             f"bouncer integrate {'claude' if label == 'Claude Code' else 'codex'}"))
    return out


def _installed(name, state, fix, error=None):
    if error or state == "error":
        return Check(FAIL, name, error or "configuration file is invalid", f"fix the invalid configuration file, then run `{fix}`")
    if state == "ok":
        return Check(OK, name, "installed")
    if state == "stale":
        return Check(FAIL, name, "installed, but it points at a Bouncer that is no longer at that path", fix)
    return Check(FAIL, name, "not installed", fix)


def run_checks(ctx=None, nodes=True):
    checks = [check_python()]
    cfg_check, cfg = check_config()
    checks.append(cfg_check)
    broker_check, ping = check_broker()
    checks.append(broker_check)
    checks.append(check_service(ping is not None))
    if cfg and nodes:
        for name, m in cfg["machines"].items():
            if m["type"] == "ssh":
                checks.append(check_node(name, m))
    checks.append(check_nvidia(cfg))
    checks.append(check_systemd_user())
    checks.append(check_cgroup())
    checks += integration_checks(ctx)
    return checks


def main(argv=None):
    ap = argparse.ArgumentParser(prog="bouncer doctor", description="Check config, broker, service, nodes and agent integrations.")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--no-nodes", action="store_true", help="skip the ssh reachability checks")
    a = ap.parse_args(argv)
    checks = run_checks(nodes=not a.no_nodes)
    if a.json:
        print(json.dumps([c.as_dict() for c in checks], indent=1))
    else:
        for c in checks:
            print(f"{SYMBOL[c.status]} {c.name}" + (f": {c.detail}" if c.detail else ""))
            if c.fix and c.status in (FAIL, WARN):
                print(f"    fix: {c.fix}")
        bad = sum(c.status == FAIL for c in checks)
        warn = sum(c.status == WARN for c in checks)
        parts = [f"{n} {w}" for n, w in ((bad, "problem(s)"), (warn, "warning(s)")) if n]
        print("\n" + (", ".join(parts) if parts else "all good"))
    return 1 if any(c.status == FAIL for c in checks) else 0


if __name__ == "__main__":
    sys.exit(main())
