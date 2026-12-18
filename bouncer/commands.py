"""Command-line clients for the broker's public API."""
from __future__ import annotations

import argparse
import json
import math
import os
import shlex
import sys
import time
import uuid
from functools import wraps
from pathlib import Path

from . import client, config, util


def owner_default(environ=None, cwd=None):
    env = os.environ if environ is None else environ
    base = Path.cwd().name if cwd is None else Path(cwd).name
    thread = env.get("T3CODE_THREAD_ID")
    return env.get("BOUNCER_OWNER") or (f"{base}@t3:{thread}" if thread else base)


def attribution(environ=None, cwd=None):
    env = os.environ if environ is None else environ
    result = {"owner": owner_default(env, cwd), "actor": "cli"}
    if env.get("T3CODE_THREAD_ID"):
        result.update(t3_thread=env["T3CODE_THREAD_ID"], t3_cli=env.get("T3CODE_CLI_PATH"))
    return result


def parser_for(name, description):
    return argparse.ArgumentParser(prog=f"bouncer {name}", description=description)


def _client_command(fn):
    @wraps(fn)
    def command(argv=None):
        try:
            return fn(argv)
        except (client.ApiFailure, client.BrokerDown, OSError, ValueError) as exc:
            print(f"bouncer: {exc}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
    return command


def positive_float(value):
    try:
        n = float(value)
        if math.isfinite(n) and n > 0:
            return n
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("must be a positive number")


def resource_flags(parser):
    parser.add_argument("--name", help="unique name while the lease is active")
    parser.add_argument("--kind", help="resource defaults from a configured kind")
    parser.add_argument("--mem", type=float, help="memory reservation in GB")
    parser.add_argument("--mem-exact", action="store_true", help="skip learned increases to the declared memory")
    parser.add_argument("--mem-soft", action="store_true", help="allow learned memory to fall below the declared hint")
    parser.add_argument("--cpu", type=float, help="CPU reservation in cores")
    parser.add_argument("--cpu-min", type=float, help="minimum cores for elastic scheduling")
    parser.add_argument("--gpu", metavar="NAME|any", help="GPU name, or any suitable GPU")
    parser.add_argument("--vram", type=float, help="minimum GPU VRAM in GB")
    parser.add_argument("--vram-share", type=float, help="shared GPU VRAM reservation in GB")
    parser.add_argument("--slot", action="append", metavar="NAME", help="reserve a named slot, repeatable")
    parser.add_argument("--prio", type=int, help="priority from 0 to 100")
    parser.add_argument("--est", type=positive_float, help="estimated running time in minutes")
    parser.add_argument("--retries", type=int, default=0, help="number of retries on a nonzero exit")
    parser.add_argument("--after", nargs="+", metavar="REF", help="wait for named leases to finish successfully")
    parser.add_argument("--give-up-in", type=positive_float, help="expire if still queued after this many minutes")
    parser.add_argument("--worktree", help="lock a worktree for this lease")
    parser.add_argument("--owner", help="override the owner recorded in the ledger")


def resource_request(args):
    req = attribution()
    for key, value in dict(name=args.name, kind=args.kind, prio=args.prio, est_min=args.est, retries=args.retries,
                           after=args.after, give_up_in_min=args.give_up_in).items():
        if value is not None:
            req[key] = value
    if args.owner is not None:
        req["owner"] = args.owner
    req.update(mem_exact=args.mem_exact, mem_soft=args.mem_soft)
    req["res"] = {key: value for key, value in dict(mem_gb=args.mem, cpu=args.cpu, cpu_min=args.cpu_min,
                 gpu=args.gpu, vram_gb=args.vram, vram_share=args.vram_share, slots=args.slot,
                 worktree=args.worktree).items() if value is not None}
    return req


def _timezone():
    try:
        cfg = config.load()
        util.set_timezone(cfg["broker"]["timezone"])
    except config.ConfigError:
        util.set_timezone("local")


def _json(value):
    print(json.dumps(value, ensure_ascii=True), flush=True)


def _summary(lease):
    reason = lease.get("wait_reason") or lease.get("reason")
    return f"{lease['id']} {lease['name']} {lease['state']}" + (f" · {reason}" if reason else "")


@_client_command
def cmd_submit(argv=None):
    p = parser_for("submit", "Queue a detached job and print its lease ID.")
    resource_flags(p)
    p.add_argument("--machine", metavar="NAME|auto", help="target machine or automatic placement")
    p.add_argument("--type", required=True, choices=("cmd", "shell", "claude", "codex", "powershell"))
    p.add_argument("--cmd", help="command and arguments as a shell-quoted string for type cmd")
    p.add_argument("--argv", help="JSON array of command arguments for type cmd")
    p.add_argument("--cwd", help="working directory on the target machine")
    p.add_argument("--script", help="shell source, or a script path for type powershell")
    p.add_argument("--arg", action="append", dest="args", help="PowerShell script argument, repeatable")
    p.add_argument("--prompt", help="model prompt text")
    p.add_argument("--prompt-file", help="path to a prompt on the target machine")
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--extra-arg", action="append", dest="extra_args", help="additional model CLI argument, repeatable")
    p.add_argument("--env", action="append", metavar="KEY=VALUE", help="job environment override, repeatable")
    p.add_argument("--restartable", action="store_true", help="allow a stopped command to restart from the beginning")
    p.add_argument("--not-before", help="start at epoch seconds or +MINUTES")
    p.add_argument("--pause", choices=("suspend", "stop", "never"))
    p.add_argument("--on-limit", choices=("resume", "none"))
    p.add_argument("--notify", choices=("none", "t3"))
    p.add_argument("--json", action="store_true")
    p.add_argument("command", nargs=argparse.REMAINDER, help="type cmd arguments after --")
    a = p.parse_args(argv)
    req = resource_request(a)
    req["idem"] = uuid.uuid4().hex
    launch = {"type": a.type}
    for key in ("cwd", "script", "args", "prompt", "prompt_file", "model", "effort", "extra_args", "worktree"):
        value = getattr(a, key)
        if value is not None:
            launch[key] = value
    if a.type == "cmd":
        rest = a.command[1:] if a.command[:1] == ["--"] else a.command
        if sum(bool(x) for x in (rest, a.cmd, a.argv)) != 1:
            p.error("type cmd requires exactly one of --cmd, --argv or arguments after --")
        launch["argv"] = rest or (json.loads(a.argv) if a.argv else shlex.split(a.cmd))
    elif a.type == "shell" and a.command and not (a.cmd or a.argv):
        rest = a.command[1:] if a.command[:1] == ["--"] else a.command
        if a.script:
            p.error("type shell takes either --script or arguments after --, not both")
        # one argument = a script as written; several = a command line, quoted so it means the same thing
        launch["script"] = rest[0] if len(rest) == 1 else shlex.join(rest)
    elif a.cmd or a.argv or a.command:
        p.error("command arguments are for --type cmd (or a script after -- for --type shell)")
    if a.env:
        env = {}
        for entry in a.env:
            key, sep, val = entry.partition("=")
            if not sep or not key:
                p.error("--env requires KEY=VALUE")
            env[key] = val
        launch["env"] = env
    if a.restartable:
        launch["restartable"] = True
    for key in ("machine", "pause", "on_limit", "notify"):
        if getattr(a, key) is not None:
            req[key] = getattr(a, key)
    if a.not_before:
        value = float(a.not_before)
        req["not_before"] = time.time() + value * 60 if a.not_before.startswith("+") else value
    req["launch"] = launch
    lease = client.post("submit", req)["lease"]
    _json(lease) if a.json else print(_summary(lease))
    return 0


@_client_command
def cmd_batch(argv=None):
    p = parser_for("batch", "Atomically submit a list of jobs and their dependencies.")
    p.add_argument("file", help="JSON file, or - to read standard input")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    data = json.load(sys.stdin) if a.file == "-" else json.loads(Path(a.file).read_text(encoding="utf-8"))
    leases = data.get("leases") if isinstance(data, dict) else data
    if not isinstance(leases, list) or any(not isinstance(l, dict) for l in leases):
        p.error("expected a JSON list of lease objects or an object with a leases list")
    attrs = attribution()
    result = client.post("batch", {"leases": [dict(attrs | l, actor="cli") for l in leases], "actor": "cli"})
    if a.json:
        _json(result)
    else:
        for lease in result["leases"]:
            print(_summary(lease))
    return 0


@_client_command
def cmd_wait(argv=None):
    p = parser_for("wait", "Wait for a lease. Exit 0 on success, 1 on failure, or 2 on timeout.")
    p.add_argument("ref")
    p.add_argument("--until", choices=("granted", "done"), default="done")
    p.add_argument("--timeout", type=positive_float, metavar="MIN", help="wait at most this many minutes")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    deadline = time.monotonic() + a.timeout * 60 if a.timeout is not None else math.inf
    while True:
        timeout = max(0, min(55, deadline - time.monotonic()))
        result = client.get("wait", query=dict(ref=a.ref, until=a.until, timeout=timeout), timeout=timeout + 5)
        l = result["lease"]
        if result["done"] or time.monotonic() >= deadline:
            _json(result) if a.json else print(_summary(l))
            if not result["done"]:
                return 2
            good = ("done", "granted", "running", "paused_suspended") if a.until == "granted" else ("done",)
            return 0 if l["state"] in good else 1


def render_status(status, md=False):
    now = status["now"]
    if status.get("timezone"):
        util.set_timezone(status["timezone"])
    lines = [f"Bouncer · {util.fmt_time(now, True)} · {util.timezone_name()}"]
    for key in ("config_error", "tick_error"):
        error = status.get(key)
        if error:
            lines.append(error.get("msg") if isinstance(error, dict) else error)

    def section(title):
        lines.extend(("", f"### {title}" if md else title.upper()))

    def item(text):
        lines.append(("- " if md else "  ") + text)

    def gb(value):
        return "?" if value is None else f"{value:.1f}"

    section("Machines")
    for name, m in status["machines"].items():
        memory, cpu = m["mem"], m["cpu"]
        label = f"**{name}**" if md else name
        line = f"{label}  {memory['basis'] or 'memory'} {gb(memory['free_gb'])} GB free, " \
               f"{gb(memory['reserved_gb'])} reserved, {gb(memory['unmanaged_gb'])} unmanaged, {gb(memory['cap_gb'])} cap"
        if cpu.get("cap"):
            line += f"  CPU {cpu['reserved']:g}/{cpu['cap']:g}"
        if cpu.get("load") and cpu["load"][0] is not None:
            line += f"  load {cpu['load'][0]:.1f}"
        if not m["reachable"]:
            line += f"  unreachable ({m.get('note') or 'no sync'})"
        item(line)
        for hold in m.get("holds") or ():
            lines.append(f"    Hold ({hold['kind']}) · {hold['reason']}")
        if m["gpus"]:
            lines.append("    GPUs · " + ", ".join(f"{g['id']} {g['name']} ({g['used_mb'] or 0}/{g['total_mb']} MB)"
                                                          for g in m["gpus"]))
        if m["slots"]:
            lines.append("    Slots · " + ", ".join(f"{name} {s['used']}/{s['cap']}" for name, s in m["slots"].items()))
        if m["disks"]:
            lines.append("    Disks · " + ", ".join(f"{name} {size:g} GB free" for name, size in m["disks"].items()))
    usage = status.get("usage") or {}
    lanes = status.get("lanes") or {}
    if lanes or usage:
        section("Model lanes")
        for name, lane in lanes.items():
            item(f"{name} {lane['used']}/{lane['cap']}")
        if usage.get("claude_blocked_until"):
            note = usage.get("claude_note")
            suffix = f" · {note}" if note else ""
            item(f"Claude blocked until {util.fmt_time(usage['claude_blocked_until'], True)}{suffix}")
        if usage.get("codex"):
            c = usage["codex"]
            primary, secondary = c.get("primary_pct"), c.get("secondary_pct")
            if primary is not None or secondary is not None:
                p_txt = f"{primary:g}%" if primary is not None else "n/a"
                s_txt = f"{secondary:g}%" if secondary is not None else "n/a"
                item(f"Codex usage · primary {p_txt}, secondary {s_txt}")
    for key, heading in (("running", "Running"), ("queue", "Queue"), ("recent", "Recent")):
        if key == "recent" and (md or not status[key]):
            continue
        section(heading)
        if not status[key]:
            lines.append("(empty)")
        for lease in status[key]:
            res = lease["res"]
            measured = lease.get("measured_gb")
            memory = f"{measured:.1f}/{res['mem_gb']:g}" if measured is not None else f"{res['mem_gb']:g}"
            item(f"{lease['id']} {lease['name']}  {lease['machine']}  {lease['kind']}  {lease['state']}  "
                 f"prio {lease['eff_prio']}  mem {memory} GB" +
                 (f"  {lease['owner']}" if lease["owner"] else ""))
            if lease.get("wait_reason"):
                eta = f" · ETA {util.fmt_time(lease['eta'], True)}" if lease.get("eta") is not None else ""
                lines.append(f"    {lease['wait_reason']}{eta}")
    return "\n".join(lines)


@_client_command
def cmd_status(argv=None):
    p = parser_for("status", "Show machines, holds, usage, and queued or running jobs.")
    output = p.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="emit the broker status JSON")
    output.add_argument("--md", action="store_true", help="render Markdown")
    p.add_argument("--watch", action="store_true", help="print updates as the broker state changes")
    a = p.parse_args(argv)
    while True:
        result = client.get("status")
        _json(result) if a.json else print(render_status(result, a.md), flush=True)
        if not a.watch:
            return 0
        ver = result["ver"]
        while client.get("wait", query={"ver": ver, "timeout": 55}, timeout=60)["ver"] == ver:
            pass


def _event_line(event):
    fields = (util.fmt_time(event["ts"], True), event["kind"], event.get("actor"), event.get("machine"), event.get("lease"))
    return "  ".join(str(x) for x in fields if x) + f"  {event['msg']}"


@_client_command
def cmd_show(argv=None):
    p = parser_for("show", "Show a lease, its event history, and optionally node logs.")
    p.add_argument("ref")
    p.add_argument("--log", type=int, default=0, metavar="N", help="tail N detached log lines")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    result = client.get("lease", query={"ref": a.ref, "log": a.log})
    if a.json:
        _json(result)
        return 0
    _timezone()
    for field, value in result["lease"].items():
        if value is not None and value != "" and value != []:
            print(f"{field:16} {util.fmt_time(value, True) if field.endswith('_at') or field == 'eta' else value}")
    if result["history"]:
        print("\nHistory")
        for event in result["history"]:
            print(_event_line(event))
    if a.log:
        print("\nLog tail")
        if result["log_tail"] is None:
            print("(unavailable)")
        else:
            for line in result["log_tail"]:
                print(line.rstrip("\r\n"))
    return 0


@_client_command
def cmd_cancel(argv=None):
    p = parser_for("cancel", "Cancel a queued lease or stop a running job.")
    p.add_argument("ref")
    p.add_argument("--stop", action="store_true", help="allow stopping a running job")
    a = p.parse_args(argv)
    print(_summary(client.post("cancel", dict(ref=a.ref, stop=a.stop, actor="cli"))["lease"]))
    return 0


@_client_command
def cmd_prio(argv=None):
    p = parser_for("prio", "Set a lease's priority from 0 to 100.")
    p.add_argument("ref")
    p.add_argument("prio", type=int)
    a = p.parse_args(argv)
    l = client.post("prio", dict(ref=a.ref, prio=a.prio, actor="cli"))["lease"]
    print(f"{l['id']} {l['name']} priority {l['prio']}")
    return 0


@_client_command
def cmd_hold(argv=None):
    p = parser_for("hold", "Hold new launches on a machine and optionally pause running jobs.")
    p.add_argument("machine")
    p.add_argument("--reason", required=True)
    p.add_argument("--no-pause", action="store_true", help="allow running jobs to continue")
    a = p.parse_args(argv)
    client.post("hold", dict(machine=a.machine, reason=a.reason, pause=not a.no_pause, actor="cli"))
    print(f"Held {a.machine} · {a.reason}")
    return 0


@_client_command
def cmd_release(argv=None):
    p = parser_for("release", "Lift a manual machine hold.")
    p.add_argument("machine")
    a = p.parse_args(argv)
    client.post("release", dict(machine=a.machine, actor="cli"))
    print(f"Released {a.machine}")
    return 0


@_client_command
def cmd_peaks(argv=None):
    p = parser_for("peaks", "Show learned memory peaks and estimated runtimes.")
    p.add_argument("-v", "--detail", action="store_true")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    result = client.get("peaks")
    if a.json:
        _json(result)
    else:
        for name, gb in sorted(result["peaks"].items()):
            print(f"{name:20} {gb:g} GB")
        if a.detail:
            for group, entry in result["learned"].items():
                for name, v in entry.items():
                    amount = f"{v['gb']:g} GB" if "gb" in v else f"{v['min']:g} min"
                    print(f"{group:12} {name:30} {amount} ({v['n']} samples)")
    return 0


@_client_command
def cmd_stats(argv=None):
    p = parser_for("stats", "Show throughput, wait causes, and run and launch timings.")
    p.add_argument("-H", "--hours", type=positive_float, default=24)
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    result = client.get("stats", query={"hours": a.hours})
    if a.json:
        _json(result)
    else:
        print(f"Last {result['hours']:g} hours")
        for name, stats in result["machines"].items():
            print(f"{name} · " + ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in stats.items() if v is not None))
        if result["wait_causes"]:
            print("Wait causes · " + ", ".join(f"{k} {v}" for k, v in result["wait_causes"].items()))
    return 0


@_client_command
def cmd_log(argv=None):
    p = parser_for("log", "Read the broker audit log.")
    p.add_argument("-n", type=int, default=100, help="maximum events")
    for field in ("lease", "machine", "kind", "actor", "q"):
        p.add_argument(f"--{field}", help="substring of the event message" if field == "q" else f"filter by {field}")
    p.add_argument("--before", type=int, help="read events older than this event ID")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    result = client.get("events", query={k: v for k, v in vars(a).items() if k != "json"})
    if a.json:
        _json(result)
    else:
        _timezone()
        for e in result["events"]:
            print(_event_line(e))
    return 0


@_client_command
def cmd_denials(argv=None):
    p = parser_for("denials", "Show recent commands denied by the hook.")
    p.add_argument("-n", type=int, default=100)
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    result = client.get("denials", query={"n": a.n})
    if a.json:
        _json(result)
    else:
        _timezone()
        for d in result["denials"]:
            ts = d.get("ts")
            stamp = util.fmt_time(ts, True) if isinstance(ts, (int, float)) else ts
            print(f"{stamp or '-'}  {d.get('rule', '')}  {d.get('cmd', '')}")
    return 0


@_client_command
def cmd_eta(argv=None):
    p = parser_for("eta", "Estimate where and when a lease could start.")
    resource_flags(p)
    p.add_argument("--machine", help="target machine or auto")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    req = resource_request(a)
    if a.machine:
        req["machine"] = a.machine
    result = client.get("eta", query={"spec": json.dumps(req)})
    if a.json:
        _json(result)
    else:
        _timezone()
        when = "now" if result["fits_now"] else util.fmt_time(result["eta"], True) if result["eta"] is not None else "unknown"
        print(f"{result['machine'] or 'No eligible machine'} · ETA {when}")
        for m, detail in result["candidates"].items():
            if detail.get("reason"):
                print(f"  {m} · {detail['reason']}")
    return 0


@_client_command
def cmd_reload(argv=None):
    parser_for("reload", "Reload and validate the broker configuration.").parse_args(argv)
    result = client.post("reload", {"actor": "cli"})
    if not result["ok"]:
        print(result["config_error"], file=sys.stderr)
        return 1
    print("Reloaded Bouncer configuration.")
    return 0
