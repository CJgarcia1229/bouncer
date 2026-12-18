"""`bouncer mcp`: an MCP server on stdio so agents can ask the broker about load and queue detached jobs.

JSON-RPC 2.0, one JSON object per line (newline-delimited), MCP protocol revision 2025-06-18 (an older revision is
negotiated when the client asks for one). Only protocol messages go to stdout; diagnostics go to stderr. The tools talk
to the broker through `bouncer.client` (docs/api.md). Foreground `bouncer run` is deliberately not a tool: an agent just
runs `bouncer run -- <cmd>` in its shell so the output streams to it.
"""
from __future__ import annotations

import json
import os
import sys
import time

from . import __version__, client, paths

LATEST = "2025-06-18"
SUPPORTED = (LATEST, "2025-03-26", "2024-11-05")
WAIT_MAX_S = 55
SERVER_NAME = "bouncer"

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603

INSTRUCTIONS = """\
Bouncer is the compute broker for this machine (and any nodes it manages). Heavy jobs (builds, test suites, renders, \
model runs, long scripts) ask it for a lease; it admits each against reservations of memory, CPU, GPU and named slots \
and queues the rest with a concrete reason.

How to use it:
1. bouncer_status first: free memory, running jobs, the queue and holds. A machine on hold takes no new work; holds are \
set by the human and only the human lifts them.
2. For a command you will wait for, run it in your own shell as `bouncer run --kind <kind> -- <cmd>`. That foreground \
form is not an MCP tool, because its output should stream to you.
3. For anything that can run on its own (long, or on another machine, or while you do other work): bouncer_submit, \
then bouncer_wait (at most 55 s per call; call it again until done). Reuse a matching running or queued job instead of \
submitting a duplicate.
4. A job that waits is not failing. Read the reason in the result (what is short, and which lease holds it). Do not work \
around the queue.
5. Use stable job names (e.g. `api-build`, `render-intro`) so Bouncer learns real peak memory and duration per job.
Failures: distinguish scheduling (cancelled, expired, lost), build or test failures (exit code, read bouncer_log) and \
runtime failures. Never cancel other agents' jobs unless the human told you to.\
"""

_OWNER_HINT = ("Defaults to $BOUNCER_OWNER, else '<project folder>@t3:<thread id>' inside T3 Code, else '<project "
               "folder>' (the same owner the CLI records).")


# ---- identity and config ------------------------------------------------------------------------------------------
def identity(env=None, cwd=None):
    """-> (owner, t3_thread or None, t3_cli or None), filled the way the CLI fills them."""
    env = os.environ if env is None else env
    thread = env.get("T3CODE_THREAD_ID") or None
    cli = env.get("T3CODE_CLI_PATH") or None
    base = os.path.basename(os.path.abspath(cwd or os.getcwd())) or "agent"
    owner = env.get("BOUNCER_OWNER") or (f"{base}@t3:{thread}" if thread else base)
    return owner, thread, cli


_cfg_cache = {"path": None, "mtime": None, "doc": {}}


def config_doc():
    """The config as a plain dict (tomllib, no validation); {} when absent or broken. Cached by mtime."""
    try:
        p = paths.config_path()
        m = p.stat().st_mtime
        if _cfg_cache["path"] != str(p) or _cfg_cache["mtime"] != m:
            import tomllib
            with open(p, "rb") as f:
                _cfg_cache.update(path=str(p), mtime=m, doc=tomllib.load(f))
        return _cfg_cache["doc"]
    except Exception:
        _cfg_cache.update(path=None, mtime=None, doc={})
        return {}


def allow_holds():
    mcp = config_doc().get("mcp")
    return isinstance(mcp, dict) and mcp.get("allow_holds") is True


# ---- formatting ---------------------------------------------------------------------------------------------------
def _dur(sec):
    from .util import fmt_dur
    return fmt_dur(sec)


def _gb(x):
    return "?" if x is None else f"{float(x):.1f}"


def _rel(ts, now):
    return "unknown" if ts is None else ("now" if ts <= now else "in " + _dur(ts - now))


def lease_line(v, now=None, mine=None):
    now = now or time.time()
    st = v.get("state", "?")
    head = f"{v.get('id', '?')} {v.get('name') or '-'} [{v.get('kind') or '-'}]"
    bits = [head, st]
    if v.get("machine"):
        bits.append(f"on {v['machine']}")
    if mine:
        bits.append("(yours)")
    if st == "queued":
        bits.append(f"prio {v.get('prio')}" + (f" (effective {v.get('eff_prio')})" if v.get("eff_prio") not in (None, v.get("prio")) else ""))
        if v.get("wait_reason"):
            bits.append("- " + v["wait_reason"])
        if v.get("eta"):
            bits.append(f"- expected start {_rel(v['eta'], now)}")
    elif st in ("running", "granted", "stopping", "paused_suspended", "paused_stopped"):
        if v.get("started_at"):
            bits.append(f"for {_dur(now - v['started_at'])}")
        if v.get("measured_gb") is not None:
            bits.append(f"using {_gb(v['measured_gb'])} GB")
        if v.get("est_min"):
            bits.append(f"(estimate {v['est_min']:g} min)")
    else:
        if v.get("exit_code") is not None:
            bits.append(f"exit {v['exit_code']}")
        if v.get("started_at") and v.get("ended_at"):
            bits.append(f"after {_dur(v['ended_at'] - v['started_at'])}")
        if v.get("peak_gb") is not None:
            bits.append(f"peak {_gb(v['peak_gb'])} GB")
        if v.get("reason"):
            bits.append("- " + str(v["reason"]))
    return " ".join(bits)


def format_status(st, mine_ids=(), now=None, machine=None):
    now = st.get("now") or now or time.time()
    out = [f"Bouncer {st.get('version', '?')}, {len(st.get('running') or [])} running, {len(st.get('queue') or [])} queued"]
    if st.get("config_error"):
        out.append(f"CONFIG ERROR (last good config is still active): {st['config_error']}")
    if st.get("tick_error"):
        out.append(f"scheduler error: {st['tick_error']}")
    for name, m in (st.get("machines") or {}).items():
        if machine and name != machine:
            continue
        mem, cpu = m.get("mem") or {}, m.get("cpu") or {}
        head = f"{name} ({m.get('os', '?')}, {m.get('type', '?')})"
        if not m.get("reachable", True):
            out.append(f"{head}: UNREACHABLE" + (f" - {m['note']}" if m.get("note") else ""))
            continue
        line = [f"{head}: memory {_gb(mem.get('free_gb'))} GB free of {_gb(mem.get('cap_gb'))} "
                f"(reserved {_gb(mem.get('reserved_gb'))}, other processes {_gb(mem.get('unmanaged_gb'))})"]
        if cpu:
            line.append(f"cpu {cpu.get('reserved', 0)}/{cpu.get('cap', '?')} reserved, load "
                        f"{(cpu.get('load') or [None])[0] if cpu.get('load') else '?'}")
        for g in m.get("gpus") or []:
            line.append(f"{g.get('id')} {g.get('name', '')}: {_gb((g.get('total_mb', 0) - g.get('used_mb', 0)) / 1024)} GB VRAM free"
                        + (" (in use by " + ",".join(g["holders"]) + ")" if g.get("holders") else ""))
        slots = {k: f"{v.get('used', 0)}/{v.get('cap', '?')}" for k, v in (m.get("slots") or {}).items()}
        if slots:
            line.append("slots " + ", ".join(f"{k} {v}" for k, v in slots.items()))
        out.append("; ".join(line))
        for h in m.get("holds") or []:
            tail = " - no new work starts here until the human lifts it" if h.get("kind") == "manual" else ""
            out.append(f"  HOLD ({h.get('kind')}): {h.get('reason') or 'no reason given'}{tail}")
        pt = m.get("pause_trigger") or {}
        if pt.get("active"):
            out.append(f"  pause trigger active: {pt.get('what') or 'game running'}; jobs are suspended until it has been quiet")
        link = m.get("link") or {}
        if link.get("errors"):
            out.append("  link errors: " + "; ".join(str(e) for e in link["errors"][:2]))
    lanes = st.get("lanes") or {}
    if lanes:
        out.append("model lanes: " + ", ".join(f"{k} {v.get('used', 0)}/{v.get('cap', '?')}" for k, v in lanes.items()))
    use = st.get("usage") or {}
    if use.get("claude_blocked_until"):
        out.append(f"claude usage limit until {_rel(use['claude_blocked_until'], now)} ({use.get('claude_note') or ''})".rstrip())
    mine_ids = set(mine_ids)
    run = [v for v in st.get("running") or [] if not machine or v.get("machine") == machine]
    if run:
        out.append("Running:")
        out += ["  " + lease_line(v, now, v.get("id") in mine_ids) for v in run]
    q = [v for v in st.get("queue") or [] if not machine or v.get("machine") == machine]
    if q:
        out.append("Queue (next first):")
        out += [f"  {i}. " + lease_line(v, now, v.get("id") in mine_ids) for i, v in enumerate(q, 1)]
    rec = st.get("recent") or []
    if rec:
        out.append("Recently finished:")
        out += ["  " + lease_line(v, now, v.get("id") in mine_ids) for v in rec[:5]]
    return "\n".join(out)


def format_show(r, mine=False, now=None):
    now = now or time.time()
    v = r.get("lease") or {}
    out = [lease_line(v, now, mine)]
    l = v.get("launch") or {}
    if l:
        what = " ".join(map(str, l["cmd"])) if l.get("cmd") else (l.get("script") or l.get("prompt") or "")
        out.append(f"launch: {l.get('type')} {str(what)[:200]}" + (f" (cwd {l['cwd']})" if l.get("cwd") else ""))
    res = {k: x for k, x in (v.get("res") or {}).items() if x not in (None, 0, [], "", False)}
    if res:
        out.append("reserves: " + ", ".join(f"{k}={x}" for k, x in res.items()) + (f"; est {v['est_min']:g} min" if v.get("est_min") else ""))
    if v.get("owner"):
        out.append(f"owner: {v['owner']} (submitted via {v.get('actor') or '?'})")
    if v.get("after"):
        out.append("after: " + ", ".join(map(str, v["after"])))
    hist = r.get("history") or []
    if hist:
        out.append("History:")
        out += [f"  {_ts(e.get('ts'))} {e.get('kind')}: {e.get('msg')}" for e in hist[-10:]]
    tail = r.get("log_tail")
    if tail:
        out.append(f"Log tail ({len(tail)} lines):")
        out += ["  " + str(x).rstrip("\n") for x in tail]
    elif tail is not None:
        out.append("Log: empty so far.")
    return "\n".join(out)


def _ts(ts):
    if not ts:
        return "-"
    return time.strftime("%H:%M:%S", time.localtime(ts))


# ---- tool plumbing ------------------------------------------------------------------------------------------------
class ToolError(Exception):
    """A tool-level failure: returned to the model as isError content so it can react."""


BROKER_DOWN = ("The Bouncer broker is not running ({detail}). Start it with `bouncer daemon` in a terminal, or "
               "`bouncer service install && bouncer service start` to run it at login; `bouncer doctor` says what is "
               "missing, and `bouncer init` writes a config if there is none yet. While it is down nothing is gated: "
               "you may run commands directly, but keep them modest.")


def api(method, path, body=None, query=None, timeout=15):
    try:
        if method == "GET":
            return client.get(path, query=query, timeout=timeout)
        body = dict(body or {})
        body.setdefault("actor", "mcp")
        return client.post(path, body, timeout=timeout)
    except client.BrokerDown as e:
        raise ToolError(BROKER_DOWN.format(detail=str(e))) from None
    except client.ApiFailure as e:
        raise ToolError(f"The broker refused the request ({e.code}): {e}") from None


def _str(a, key, required=False):
    v = a.get(key)
    if v is None or v == "":
        if required:
            raise ToolError(f"'{key}' is required")
        return None
    if not isinstance(v, str):
        raise ToolError(f"'{key}' must be a string")
    return v


def _num(a, key, lo=None, hi=None):
    v = a.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ToolError(f"'{key}' must be a number")
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        raise ToolError(f"'{key}' must be between {lo} and {hi}")
    return v


def _list(a, key):
    v = a.get(key)
    if v is None:
        return None
    if not isinstance(v, list) or not all(isinstance(x, (str, int)) and not isinstance(x, bool) for x in v):
        raise ToolError(f"'{key}' must be a list of strings")
    return [str(x) for x in v]


def _bool(a, key, default=False):
    v = a.get(key)
    if v is None:
        return default
    if not isinstance(v, bool):
        raise ToolError(f"'{key}' must be a boolean")
    return v


def _own(lease):
    owner, thread, _ = identity()
    lease_thread = lease.get("t3_thread") or None
    if lease_thread or thread:
        return bool(lease_thread and thread and lease_thread == thread)
    lease_owner = lease.get("owner") or None
    return bool(lease_owner and lease_owner == owner)


def _lease(ref, **q):
    return api("GET", "lease", query={"ref": ref, **q})


def _mine_ids(st):
    return {v["id"] for v in (st.get("running") or []) + (st.get("queue") or []) + (st.get("recent") or [])
            if _own(v)}


def _result(text, structured=None):
    return {"text": text, "structured": structured}


# ---- the tools ----------------------------------------------------------------------------------------------------
def tool_status(a):
    machine = _str(a, "machine")
    full = _bool(a, "full")
    st = api("GET", "status")
    text = format_status(st, _mine_ids(st), machine=machine)
    if full:
        text += "\n\nFull JSON:\n" + json.dumps(st, indent=1)
    return _result(text, {"status": st} if full else None)


RES_KEYS = ("mem_gb", "cpu", "cpu_min", "gpu", "vram_gb", "vram_share")


def _res(a):
    res = {}
    for k in RES_KEYS:
        if a.get(k) is not None:
            res[k] = _str(a, k) if k == "gpu" else _num(a, k, 0)
    slots = _list(a, "slots")
    if slots:
        res["slots"] = slots
    if a.get("worktree"):
        res["worktree"] = _str(a, "worktree")
    return res


def _launch(a):
    t = _str(a, "type", True)
    if t not in ("cmd", "shell", "claude", "codex", "powershell"):
        raise ToolError("'type' must be one of cmd, shell, claude, codex, powershell")
    l = {"type": t}
    if t == "cmd":
        argv = _list(a, "argv")
        if not argv:
            raise ToolError("type 'cmd' needs 'argv': the program and its arguments as a list of strings")
        l["argv"] = argv
    elif t in ("shell", "powershell"):
        l["script"] = _str(a, "script", True)
        if t == "powershell" and a.get("args"):
            l["args"] = _list(a, "args")
    else:
        if not (a.get("prompt") or a.get("prompt_file")):
            raise ToolError(f"type '{t}' needs 'prompt' or 'prompt_file'")
        for k in ("prompt", "prompt_file", "model", "effort"):
            if a.get(k):
                l[k] = _str(a, k)
        if a.get("extra_args"):
            l["extra_args"] = _list(a, "extra_args")
        if a.get("worktree"):
            l["worktree"] = _str(a, "worktree")
    for k in ("cwd",):
        if a.get(k):
            l[k] = _str(a, k)
    if a.get("env"):
        env = a["env"]
        if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
            raise ToolError("'env' must be an object of string values")
        l["env"] = env
    restartable = _bool(a, "restartable")
    if restartable and t in ("cmd", "shell", "powershell"):
        l["restartable"] = True
    return l


def build_submit(a):
    owner, thread, t3cli = identity()
    req = {"actor": "mcp", "owner": _str(a, "owner") or owner, "launch": _launch(a)}
    for k in ("name", "kind", "machine"):
        if a.get(k):
            req[k] = _str(a, k)
    res = _res(a)
    if res:
        req["res"] = res
    if _bool(a, "mem_exact"):
        req["mem_exact"] = True
    if _bool(a, "mem_soft"):
        req["mem_soft"] = True
    for k, lo, hi in (("prio", 0, 100), ("est_min", 0, None), ("give_up_in_min", 0, None), ("retries", 0, 10)):
        v = _num(a, k, lo, hi)
        if v is not None:
            req[k] = v
    after = _list(a, "after")
    if after:
        req["after"] = after
    if "cwd" not in req["launch"] and a.get("type") in ("cmd", "shell", "powershell") and req.get("machine") in (None, "local"):
        req["launch"]["cwd"] = os.getcwd()               # a local job runs where the agent is; a remote one needs its own path
    if thread:
        req["t3_thread"] = thread
        if t3cli:
            req["t3_cli"] = t3cli
    notify = _str(a, "notify")
    if notify not in (None, "none", "t3"):
        raise ToolError("'notify' must be 'none' or 't3'")
    if notify:
        req["notify"] = notify                           # unset: the broker decides (t3 inside a T3 thread, if configured)
    return req


def tool_submit(a):
    req = build_submit(a)
    r = api("POST", "submit", req)
    v = r.get("lease") or {}
    text = "Submitted: " + lease_line(v, mine=True)
    if v.get("notify") == "t3":
        text += "\nThis T3 thread will be woken with a message when the job ends."
    text += (f"\nNext: bouncer_wait {{ref: \"{v.get('id')}\"}} (until 'done'; it returns after at most {WAIT_MAX_S} s, call it again "
             "until done), or carry on with other work. bouncer_show gives history and the log tail.")
    return _result(text, {"lease": v})


def tool_wait(a):
    ref = _str(a, "ref", True)
    until = _str(a, "until") or "done"
    if until not in ("granted", "done"):
        raise ToolError("'until' must be 'granted' or 'done'")
    t = _num(a, "timeout_s", 1, WAIT_MAX_S)
    t = int(t if t is not None else 50)
    r = api("GET", "wait", query={"ref": ref, "until": until, "timeout": t}, timeout=t + 10)
    v, done = r.get("lease") or {}, bool(r.get("done"))
    text = [("DONE: " if done else "NOT YET (still waiting): ") + lease_line(v, mine=_own(v))]
    st = v.get("state")
    if not done:
        text.append("Call bouncer_wait again with the same ref, or do other work. A queued job is not an error: the reason above says what it needs.")
    elif st == "done" and not v.get("exit_code"):
        text.append("Finished with exit code 0.")
    elif st in ("done", "failed"):
        text.append(f"The job ended with exit code {v.get('exit_code')}. Read the end of its log with bouncer_log {{ref: \"{v.get('id')}\"}} "
                    "and decide whether it is a build/test failure, a runtime failure or a flake.")
    elif st in ("cancelled", "expired", "lost"):
        text.append(f"The lease ended as '{st}' (a scheduling outcome, not the command's result): {v.get('reason') or 'no reason recorded'}. "
                    "Submit again if you still need it.")
    elif st in ("granted", "running"):
        text.append("The job has been admitted and is running; wait with until 'done' for its end.")
    elif st == "paused_suspended":
        text.append("The job has been admitted and is currently suspended; wait with until 'done' for its end.")
    elif st == "stopping":
        text.append("The job is stopping; wait with until 'done' for its end.")
    else:
        text.append(f"The lease is in state '{st}'.")
    return _result("\n".join(text), {"lease": v, "done": done})


def tool_show(a):
    ref = _str(a, "ref", True)
    r = _lease(ref, n=int(_num(a, "history", 0, 200) or 10), log=int(_num(a, "log_lines", 0, 500) or 20))
    mine = _own(r.get("lease") or {})
    return _result(format_show(r, mine), {"lease": r.get("lease"), "history": r.get("history"), "log_tail": r.get("log_tail")})


def tool_log(a):
    ref = _str(a, "ref", True)
    n = int(_num(a, "lines", 1, 1000) or 60)
    r = _lease(ref, n=0, log=n)
    v = r.get("lease") or {}
    tail = r.get("log_tail")
    if tail is None:
        text = f"{v.get('id')} has no log (state {v.get('state')}). Foreground jobs stream to the terminal that ran them."
    elif not tail:
        text = f"{v.get('id')} ({v.get('state')}): the log is empty so far."
    else:
        text = f"Last {len(tail)} lines of {v.get('id')} ({v.get('state')}):\n" + "\n".join(str(x).rstrip("\n") for x in tail)
    return _result(text, {"lease": v, "log_tail": tail})


def _guard_own(ref, force, what):
    v = (_lease(ref, n=0).get("lease")) or {}
    if not force and not _own(v):
        owner_desc = v.get("owner") or "someone else"
        if v.get("t3_thread"):
            owner_desc = f"{owner_desc} (thread {v['t3_thread']})"
        raise ToolError(f"{v.get('id')} belongs to {owner_desc}, not to you, so {what} is refused. "
                        "Other agents' work is theirs to cancel. If the human explicitly told you to, repeat with force=true.")
    return v


def tool_cancel(a):
    ref = _str(a, "ref", True)
    force = _bool(a, "force")
    stop = _bool(a, "stop")
    v = _guard_own(ref, force, "cancel")
    r = api("POST", "cancel", {"ref": v.get("id") or ref, "stop": stop})
    nv = r.get("lease") or {}
    text = "Cancelled: " + lease_line(nv, mine=_own(nv))
    if v.get("state") in ("running", "granted", "paused_suspended", "paused_stopped") and not stop:
        text += "\nNote: stopping an active running job requires stop=true."
    return _result(text, {"lease": nv})


def tool_prio(a):
    ref = _str(a, "ref", True)
    p = _num(a, "prio", 0, 100)
    if p is None:
        raise ToolError("'prio' is required (0-100, higher runs first)")
    force = _bool(a, "force")
    v = _guard_own(ref, force, "re-prioritising")
    nv = api("POST", "prio", {"ref": v.get("id") or ref, "prio": p}).get("lease") or {}
    return _result("Priority set: " + lease_line(nv, mine=_own(nv)), {"lease": nv})


def tool_eta(a):
    spec = {}
    for k in ("kind", "machine"):
        val = _str(a, k)
        if val is not None:
            spec[k] = val
    est = _num(a, "est_min", 0)
    if est is not None:
        spec["est_min"] = est
    res = _res(a)
    if res:
        spec["res"] = res
    if not spec.get("kind") and not res:
        raise ToolError("give a 'kind' or at least one resource (mem_gb, gpu, ...) to estimate")
    r = api("GET", "eta", query={"spec": json.dumps(spec)})
    now = time.time()
    lines = [f"Would run on {r.get('machine') or '?'}: " + ("starts now" if r.get("fits_now") else f"expected start {_rel(r.get('eta'), now)}")
             + (f" - {r['reason']}" if r.get("reason") else "")]
    for m, c in (r.get("candidates") or {}).items():
        lines.append(f"  {m}: {json.dumps(c, separators=(',', ':'))[:200]}")
    return _result("\n".join(lines), r)


def tool_hold(a):
    m = _str(a, "machine", True)
    reason = _str(a, "reason", True)
    pause = _bool(a, "pause", default=True)
    r = api("POST", "hold", {"machine": m, "reason": reason, "pause": pause})
    return _result(f"Hold set on {m}. Only the human should lift it.", r)


def tool_release(a):
    m = _str(a, "machine", True)
    return _result(f"Released the manual hold on {m}.", api("POST", "release", {"machine": m}))


_REF = {"type": "string", "description": "A lease id (L0042) or a job name (the newest lease with that name)."}
_RES_PROPS = {
    "mem_gb": {"type": "number", "description": "Memory to reserve in GB (default from the kind). Declare honestly: the broker learns real peaks over time."},
    "cpu": {"type": "number", "description": "CPU cores to reserve."},
    "cpu_min": {"type": "number", "description": "Smallest CPU share the job can run with (lets it start earlier on a busy machine)."},
    "gpu": {"type": "string", "description": "'any' or a GPU name from bouncer_status."},
    "vram_gb": {"type": "number", "description": "Exclusive VRAM in GB."},
    "vram_share": {"type": "number", "description": "VRAM in GB when the job can share the GPU with others."},
    "slots": {"type": "array", "items": {"type": "string"}, "description": "Named slots to hold (see 'slots' in bouncer_status)."},
}
_RO = {"readOnlyHint": True, "openWorldHint": False}

TOOLS = {
    "bouncer_status": dict(
        fn=tool_status, annotations={"title": "Bouncer status", **_RO},
        description=("Read this first, before any heavy job. Shows every machine (memory free after reservations, CPU, GPUs, slots), "
                     "holds, the jobs running and the queue with the concrete reason each waits. Use it to pick a kind and a machine, "
                     "to find a matching job you can wait for instead of starting a duplicate, and to see why your job is waiting. "
                     "A machine marked HOLD takes no new work; that is a human decision. Pass full=true only when you need the raw JSON."),
        schema={"type": "object", "properties": {
            "machine": {"type": "string", "description": "Only this machine."},
            "full": {"type": "boolean", "description": "Also return the full status JSON."}}}),
    "bouncer_submit": dict(
        fn=tool_submit, annotations={"title": "Queue a detached job", "readOnlyHint": False, "destructiveHint": False,
                                     "idempotentHint": False, "openWorldHint": False},
        description=("Queue a job that runs on its own on a machine (this one or a node), detached from this conversation. Use it for work "
                     "that is long, can run elsewhere, or should not block you. The broker starts it when it fits and the job survives "
                     "restarts. Returns the lease id; then call bouncer_wait. Describe the command by 'type': cmd (argv list), shell "
                     "(script run by sh, or PowerShell on Windows), powershell (script path + args), claude/codex (a model-agent lane "
                     "with prompt, worktree, model). Give a stable 'name' and a 'kind' (see the kinds in your config, e.g. build, test, "
                     "render-gpu); resources default from the kind, so only override what you know. Check bouncer_status first and do "
                     "not submit what is already running or queued. For a command you will wait for in your shell, run `bouncer run` "
                     "instead (not available as a tool)."),
        schema={"type": "object", "required": ["type"], "properties": {
            "type": {"type": "string", "enum": ["cmd", "shell", "claude", "codex", "powershell"], "description": "How the job is launched."},
            "name": {"type": "string", "description": "Stable job name, e.g. 'api-build'. Reused names let Bouncer learn peaks and durations."},
            "kind": {"type": "string", "description": "Job class with default resources (build, build-light, test, python, ffmpeg, render-gpu, ml-gpu, agent, script, or your own)."},
            "machine": {"type": "string", "description": "A machine name, 'auto' (best ETA among machines that can run it), or omit to use the kind's default."},
            "argv": {"type": "array", "items": {"type": "string"}, "description": "type cmd: program and arguments."},
            "script": {"type": "string", "description": "type shell: the script text; type powershell: the script path."},
            "args": {"type": "array", "items": {"type": "string"}, "description": "type powershell: script arguments."},
            "cwd": {"type": "string", "description": "Working directory on the target machine. Defaults to this server's directory for local jobs; give it for a node."},
            "env": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Extra environment variables."},
            "restartable": {"type": "boolean", "description": "Safe to relaunch from the start if the machine pauses and stops it."},
            "prompt": {"type": "string", "description": "type claude/codex: the prompt."},
            "prompt_file": {"type": "string", "description": "type claude/codex: a file holding the prompt."},
            "worktree": {"type": "string", "description": "type claude/codex: the worktree the agent works in (must exist; one agent per worktree)."},
            "model": {"type": "string"}, "effort": {"type": "string"},
            "extra_args": {"type": "array", "items": {"type": "string"}},
            **_RES_PROPS,
            "mem_exact": {"type": "boolean", "description": "The memory figure is exact; ignore learned peaks."},
            "mem_soft": {"type": "boolean", "description": "The memory figure is a rough upper bound; let learned peaks tighten it."},
            "after": {"type": "array", "items": {"type": "string"}, "description": "Lease ids or names that must finish first (pipelines)."},
            "prio": {"type": "number", "description": "0-100, higher first (default from the kind). Waiting time adds to it."},
            "est_min": {"type": "number", "description": "Expected runtime in minutes."},
            "give_up_in_min": {"type": "number", "description": "Expire the lease if it has not started within this many minutes."},
            "retries": {"type": "number", "description": "Automatic retries; only for confirmed transient flakes."},
            "notify": {"type": "string", "enum": ["none", "t3"], "description": "t3: wake this T3 Code thread when the job ends (default inside T3 threads)."},
            "owner": {"type": "string", "description": _OWNER_HINT},
        }}),
    "bouncer_wait": dict(
        fn=tool_wait, annotations={"title": "Wait for a job", **_RO},
        description=(f"Wait for a job to be admitted (until=granted) or to finish (until=done, the default). Blocks for at most {WAIT_MAX_S} s per call "
                     "and returns whether it is done, the state, the exit code and what to do next; call it again until done=true. "
                     "Prefer this to polling bouncer_status. A job that is still queued is waiting for resources, not failing: the "
                     "reason in the result says what it needs."),
        schema={"type": "object", "required": ["ref"], "properties": {
            "ref": _REF, "until": {"type": "string", "enum": ["granted", "done"]},
            "timeout_s": {"type": "number", "description": f"Seconds to block, 1-{WAIT_MAX_S} (default 50)."}}}),
    "bouncer_show": dict(
        fn=tool_show, annotations={"title": "Show one job", **_RO},
        description=("One lease in detail: state, reason, what it reserves and launched, who owns it, its event history and the tail of its log. "
                     "Use it to understand a failure, to check what a running job is doing, or before deciding whether a matching job already exists."),
        schema={"type": "object", "required": ["ref"], "properties": {
            "ref": _REF, "log_lines": {"type": "number", "description": "Log lines to include (default 20)."},
            "history": {"type": "number", "description": "Events to include (default 10)."}}}),
    "bouncer_log": dict(
        fn=tool_log, annotations={"title": "Tail a job's log", **_RO},
        description=("The last lines of a detached job's log. For a failed job read the end first: the first actionable error is usually "
                     "there. Decide if it is a build/test failure (fix the code), a runtime failure, or a flake before retrying."),
        schema={"type": "object", "required": ["ref"], "properties": {
            "ref": _REF, "lines": {"type": "number", "description": "How many lines (default 60, max 1000)."}}}),
    "bouncer_cancel": dict(
        fn=tool_cancel, annotations={"title": "Cancel a job", "readOnlyHint": False, "destructiveHint": True,
                                     "idempotentHint": True, "openWorldHint": False},
        description=("Cancel a queued job, or stop a running job by passing stop=true. Without stop=true, only queued leases are "
                     "cancelled and running leases are refused until you pass stop=true. Only your own jobs (same T3 thread when "
                     "inside T3 Code, else same owner) unless force=true, which you may use only when the human told you to cancel "
                     "someone else's job. Do not cancel to jump the queue; raise nothing, wait."),
        schema={"type": "object", "required": ["ref"], "properties": {
            "ref": _REF, "stop": {"type": "boolean", "description": "Required to stop a running job (without it only queued jobs are cancelled)."},
            "force": {"type": "boolean", "description": "Cancel a job that is not yours (only on the human's instruction)."}}}),
    "bouncer_prio": dict(
        fn=tool_prio, annotations={"title": "Change a job's priority", "readOnlyHint": False, "destructiveHint": False,
                                   "idempotentHint": True, "openWorldHint": False},
        description=("Change the priority (0-100, higher first) of one of your queued jobs, e.g. to lower a background job so interactive "
                     "work goes first, or to raise a prerequisite. Your own jobs only unless force=true on the human's instruction."),
        schema={"type": "object", "required": ["ref", "prio"], "properties": {
            "ref": _REF, "prio": {"type": "number", "description": "0-100"}, "force": {"type": "boolean"}}}),
    "bouncer_eta": dict(
        fn=tool_eta, annotations={"title": "Where and when would it start", **_RO},
        description=("Ask where and when a job with these resources would start, without queueing it: the best machine, whether it fits now, "
                     "and if not, the expected start and what blocks it. Use it to choose between waiting and a lighter variant of the job."),
        schema={"type": "object", "properties": {
            "kind": {"type": "string"}, "machine": {"type": "string"}, "est_min": {"type": "number"}, **_RES_PROPS}}),
    "bouncer_hold": dict(
        fn=tool_hold, annotations={"title": "Hold a machine", "readOnlyHint": False, "destructiveHint": False,
                                   "idempotentHint": True, "openWorldHint": False},
        description="Hold a machine: no new work starts there and running jobs are suspended. Enabled only because [mcp] allow_holds = true; "
                    "holds are human controls, use it only when the human asked.",
        schema={"type": "object", "required": ["machine", "reason"], "properties": {
            "machine": {"type": "string"}, "reason": {"type": "string"},
            "pause": {"type": "boolean", "description": "Also suspend running jobs (default true)."}}}),
    "bouncer_release": dict(
        fn=tool_release, annotations={"title": "Release a hold", "readOnlyHint": False, "destructiveHint": False,
                                      "idempotentHint": True, "openWorldHint": False},
        description="Lift a manual hold. Enabled only because [mcp] allow_holds = true. Release only when the human has said so in words.",
        schema={"type": "object", "required": ["machine"], "properties": {"machine": {"type": "string"}}}),
}
HOLD_TOOLS = ("bouncer_hold", "bouncer_release")


def visible_tools():
    held = allow_holds()
    return {k: v for k, v in TOOLS.items() if held or k not in HOLD_TOOLS}


def list_tools():
    return [{"name": k, "title": v["annotations"].get("title", k), "description": v["description"],
             "inputSchema": v["schema"], "annotations": v["annotations"]} for k, v in visible_tools().items()]


def call_tool(name, args, structured_ok=True):
    tools = visible_tools()
    if name not in tools:
        raise RpcError(INVALID_PARAMS, f"unknown tool: {name}")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise RpcError(INVALID_PARAMS, "arguments must be an object")
    try:
        r = tools[name]["fn"](args)
        out = {"content": [{"type": "text", "text": r["text"]}], "isError": False}
        if structured_ok and r.get("structured") is not None:
            out["structuredContent"] = r["structured"]
        return out
    except ToolError as e:
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    except (TypeError, ValueError, KeyError) as e:
        return {"content": [{"type": "text", "text": f"Invalid arguments for {name}: {e}"}], "isError": True}


# ---- JSON-RPC -----------------------------------------------------------------------------------------------------
class RpcError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code, self.data = code, data


def _valid_id(mid):
    return isinstance(mid, (str, int)) and not isinstance(mid, bool)


class Server:
    def __init__(self):
        self.version = LATEST
        self.initialized = False

    def handle(self, msg):
        """-> a response dict, or None for notifications"""
        if not isinstance(msg, dict):
            return _err(None, INVALID_REQUEST, "invalid JSON-RPC request")
        resp_id = msg.get("id") if _valid_id(msg.get("id")) else None
        if msg.get("jsonrpc") == "2.0" and "method" not in msg and "id" in msg and ("result" in msg or "error" in msg):
            return None                                  # a response to something we never sent: ignore
        method = msg.get("method")
        if msg.get("jsonrpc") != "2.0" or not isinstance(method, str) or not method:
            return _err(resp_id, INVALID_REQUEST, "invalid JSON-RPC request")
        if "id" in msg:
            mid = msg["id"]
            if not _valid_id(mid):
                return _err(None, INVALID_REQUEST, "request id must be a string or integer")
            if method.startswith("notifications/"):
                return _err(mid, INVALID_REQUEST, "notifications must not include an id")
            notification = False
        else:
            if not method.startswith("notifications/"):
                return _err(None, INVALID_REQUEST, f"request '{method}' requires an id")
            mid = None
            notification = True
        try:
            result = self.dispatch(method, msg.get("params"))
        except RpcError as e:
            return None if notification else _err(mid, e.code, str(e), e.data)
        except Exception as e:                           # never take the server down for one bad call
            print(f"bouncer mcp: internal error in {method}: {e!r}", file=sys.stderr)
            return None if notification else _err(mid, INTERNAL_ERROR, f"internal error: {e}")
        return None if notification else {"jsonrpc": "2.0", "id": mid, "result": result}

    def dispatch(self, method, params):
        if params is not None and not isinstance(params, dict):
            raise RpcError(INVALID_PARAMS, "params must be an object")
        params = params or {}
        if method == "initialize":
            asked = params.get("protocolVersion")
            self.version = asked if asked in SUPPORTED else LATEST
            return {"protocolVersion": self.version, "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "title": "Bouncer", "version": __version__},
                    "instructions": INSTRUCTIONS}
        if method == "notifications/initialized":
            self.initialized = True
            return None
        if method.startswith("notifications/"):
            return None
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": list_tools()}
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str):
                raise RpcError(INVALID_PARAMS, "tools/call needs a tool name")
            return call_tool(name, params.get("arguments"), structured_ok=self.version >= "2025-06-18")
        raise RpcError(METHOD_NOT_FOUND, f"method not found: {method}")

    def handle_line(self, line):
        """-> the text to write (one line), or None"""
        if isinstance(line, (bytes, bytearray)):
            try:
                line = line.decode("utf-8")
            except UnicodeDecodeError:
                return json.dumps(_err(None, PARSE_ERROR, "parse error: invalid UTF-8"))
        line = line.strip()
        if not line:
            return None
        try:
            msg = json.loads(line)
        except ValueError:
            return json.dumps(_err(None, PARSE_ERROR, "parse error"))
        if isinstance(msg, list):                        # batches were removed in MCP 2025-06-18
            if self.version >= "2025-06-18":
                return json.dumps(_err(None, INVALID_REQUEST, f"JSON-RPC batches are not supported in protocol version {self.version}"))
            if not msg:
                return json.dumps(_err(None, INVALID_REQUEST, "empty batch"))
            out = [r for r in (self.handle(m) for m in msg) if r is not None]
            return json.dumps(out) if out else None
        r = self.handle(msg)
        return json.dumps(r) if r is not None else None


def _err(mid, code, message, data=None):
    e = {"code": code, "message": message}
    if data is not None:
        e["data"] = data
    return {"jsonrpc": "2.0", "id": mid, "error": e}


def serve(stdin, stdout):
    srv = Server()
    stream = getattr(stdin, "buffer", None)
    if stream is None:
        stream = stdin
    while True:
        try:
            raw = stream.readline()
        except UnicodeDecodeError:
            out = json.dumps(_err(None, PARSE_ERROR, "parse error: invalid UTF-8"))
            stdout.write(out + "\n")
            stdout.flush()
            continue
        if not raw:
            break
        out = srv.handle_line(raw)
        if out is not None:
            stdout.write(out + "\n")
            stdout.flush()
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("-h", "--help"):
        print("usage: bouncer mcp\n\nMCP server on stdio (JSON-RPC, one message per line). Register it with `bouncer integrate "
              "claude|codex|t3`, or by hand: `claude mcp add --scope user bouncer -- bouncer mcp`.")
        return 0
    try:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")      # no CRLF on Windows
    except Exception:
        pass
    real_out = sys.stdout
    sys.stdout = sys.stderr                              # a stray print can never corrupt the protocol stream
    try:
        return serve(sys.stdin, real_out)
    except KeyboardInterrupt:
        return 0
    finally:
        sys.stdout = real_out


if __name__ == "__main__":
    sys.exit(main())
