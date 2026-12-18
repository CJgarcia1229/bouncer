"""`bouncer` entry point: a thin dispatcher. Each subcommand lives in its owner's module and is imported lazily, so
`bouncer status` never pays for the GUI or the node runtime.

Each module function takes argv (the arguments after the subcommand) and returns an exit code.
"""
from __future__ import annotations

import importlib
import sys

from . import __version__

# name -> ("module", "function", "one-line help"). Teams add only their own rows.
SUBCOMMANDS = {
    # core (bouncer/commands.py, bouncer/run.py, bouncer/daemon.py)
    "status":    ("bouncer.commands", "cmd_status", "machines, holds, running jobs and the queue with reasons"),
    "run":       ("bouncer.run", "main", "run a command under a foreground lease on this machine"),
    "submit":    ("bouncer.commands", "cmd_submit", "queue a detached job on any machine"),
    "batch":     ("bouncer.commands", "cmd_batch", "submit a DAG of jobs atomically from a JSON file"),
    "wait":      ("bouncer.commands", "cmd_wait", "wait for a lease to be granted or to finish"),
    "show":      ("bouncer.commands", "cmd_show", "one lease, its history and log tail"),
    "cancel":    ("bouncer.commands", "cmd_cancel", "drop a queued lease or stop a running one"),
    "prio":      ("bouncer.commands", "cmd_prio", "change a lease's priority"),
    "hold":      ("bouncer.commands", "cmd_hold", "hold a machine (human control)"),
    "release":   ("bouncer.commands", "cmd_release", "release a manual hold (human control)"),
    "peaks":     ("bouncer.commands", "cmd_peaks", "learned memory peaks and runtimes"),
    "stats":     ("bouncer.commands", "cmd_stats", "throughput and wait causes"),
    "log":       ("bouncer.commands", "cmd_log", "the audit/event log"),
    "denials":   ("bouncer.commands", "cmd_denials", "commands the hook turned away"),
    "eta":       ("bouncer.commands", "cmd_eta", "where and when a job would start"),
    "reload":    ("bouncer.commands", "cmd_reload", "reload the config file"),
    "daemon":    ("bouncer.daemon", "main", "run the broker in the foreground (same as bouncerd)"),
    # node runtime (bouncer/node/cli.py)
    "node":      ("bouncer.node.cli", "main", "node runtime: serve | bridge | status"),
    # integrations (bouncer/setup/*, bouncer/hook.py, bouncer/mcp.py)
    "init":      ("bouncer.setup.init", "main", "write a config from this machine's hardware"),
    "doctor":    ("bouncer.setup.doctor", "main", "check config, service, endpoint, nodes and integrations"),
    "service":   ("bouncer.setup.service", "main", "install/uninstall/start/stop the daemon service"),
    "integrate": ("bouncer.setup.integrate", "main", "wire up Claude Code, Codex and T3 Code"),
    "hook":      ("bouncer.hook", "main", "the Claude Code PreToolUse hook (reads JSON on stdin)"),
    "mcp":       ("bouncer.mcp", "main", "MCP server on stdio for agents"),
    # GUI (bouncer/web)
    "web":       ("bouncer.web", "main", "serve the dashboard on 127.0.0.1"),
    "gui":       ("bouncer.web", "gui_main", "open the dashboard as an app window"),
}


def usage(out=sys.stdout):
    w = max(len(k) for k in SUBCOMMANDS)
    lines = [f"bouncer {__version__}: a compute broker for machines shared by AI agents", "",
             "usage: bouncer <command> [args]", ""]
    lines += [f"  {k.ljust(w)}  {v[2]}" for k, v in SUBCOMMANDS.items()]
    lines += ["", "bouncer <command> --help for details."]
    print("\n".join(lines), file=out)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        usage()
        return 0
    if argv[0] in ("-V", "--version", "version"):
        print(f"bouncer {__version__}")
        return 0
    name, rest = argv[0], argv[1:]
    if name not in SUBCOMMANDS:
        print(f"bouncer: unknown command {name!r}\n", file=sys.stderr)
        usage(sys.stderr)
        return 2
    mod, fn, _ = SUBCOMMANDS[name]
    try:
        f = getattr(importlib.import_module(mod), fn)
    except (ImportError, AttributeError) as e:
        print(f"bouncer {name}: not available in this build ({e})", file=sys.stderr)
        return 2
    rc = f(rest)
    return int(rc or 0)


def daemon_entry():
    """console script `bouncerd`."""
    sys.exit(main(["daemon", *sys.argv[1:]]))


def hook_entry():
    """console script `bouncer-hook` (kept separate so the hook imports as little as possible)."""
    from . import hook
    sys.exit(hook.main(sys.argv[1:]) or 0)


def entry():
    sys.exit(main())
