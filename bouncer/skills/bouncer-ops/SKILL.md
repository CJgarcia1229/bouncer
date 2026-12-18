---
name: bouncer-ops
description: Operate and audit a running Bouncer: find out why a job waits or was lost, read stats, learned peaks and the audit log, see what the hook refused, open the dashboard, handle a stuck or runaway job, an unreachable node or a rejected config. Use when the queue is slow, a lease failed or vanished, you need to know who did what, or something must be cancelled or stopped safely. Not for submitting normal work (use bouncer) or for first-time installation (use bouncer-setup).
---

# Operate and audit Bouncer

Everything is read through the broker; nothing here needs root. `bouncer <cmd> --help` has the flags; add `--json` to most commands for scripting. When the broker is down every command says how to start it (`bouncer service start`, or `bouncer daemon`).

## Why is it slow or waiting?

1. `bouncer status`: per machine free memory after reservations, holds, link health, and each queued job's reason. The reason names the blocker (`L0040 reserves 9.0`); `bouncer show L0040` says who owns it and for how long it has run.
2. `bouncer stats -H 24`: throughput and **wait causes** (mem, cpu, gpu, slot, hold, backfill, after, unreachable, ...). A pile of `mem` waits with idle CPUs means reservations are too generous: look at `bouncer peaks -v` (learned peak memory and duration per job signature) and lower the kind's `mem_gb`, or let learning converge. A pile of `hold` or `unreachable` is a person or a node.
3. `bouncer eta --kind build` shows where and when a new job would start, per machine.
4. Reservations far above real use: peaks show declared vs learned. `--mem-soft` lets a rough hint shrink; `--mem-exact` pins a number.

## Who did what

- `bouncer log -n 50` is the audit trail: every submit, grant, start, finish, cancel, stop, hold, release, priority change, reload, node event. Filters: `--lease REF`, `--actor cli|mcp|web|hook|broker|<owner>`, `--machine`, `--kind`, `--q text`.
- `bouncer show REF --log 60`: history, owner (`<project>@t3:<thread>` inside T3 Code), who submitted it (`actor`), and the log tail.
- `bouncer denials`: commands the Claude Code hook refused (time, rule, directory, session). Repeated denials of the same command show an agent that has not learned `bouncer run`; the denial text tells it the fix.
- The dashboard: `bouncer gui` (an app window) or `bouncer web` (http://127.0.0.1:47811): machines with memory bars, running and queued jobs with reasons, performance charts, the audit log with filters, and (if `[web] actions = true`) cancel, priority and hold buttons that are logged with actor `web`.

## A job is stuck, lost or runaway

Check before acting: `bouncer show REF`.

- **Queued and not needed:** `bouncer cancel REF`.
- **Running but wrong:** `bouncer cancel REF --stop` stops its process tree (managed jobs only; Bouncer never touches anything it did not start). Prefer your own jobs; for someone else's, ask the human.
- **State `lost`:** a foreground client stopped heartbeating (terminal closed, machine slept). The reservation is released by itself; look for the command's leftovers only inside the same shell session.
- **Suspended or paused:** a hold or the gaming trigger. `bouncer status` shows which; jobs resume by themselves after the trigger has been quiet (`quiet_min`), or after the human lifts a manual hold. Do not run `bouncer release` yourself.
- **Never** kill a job's processes by hand with `kill`/`taskkill` or pattern matching: use `bouncer cancel --stop` so the ledger, the container and the node agree.

## Node unreachable

`bouncer doctor` runs `ssh -o BatchMode=yes <host> <bouncer_cmd> --version` per node and prints the failing step with a fix (key login, `bouncer_cmd`, host down, version skew). Jobs already running on a node keep running while it is unreachable and are re-adopted when the link returns. Queued jobs that need the node wait with `unreachable`; `wake_cmd` can wake it.

## Config and daemon health

- `bouncer status` prints `config_error` when the file on disk is invalid; the broker keeps running the last good copy. Fix the file, then `bouncer reload`.
- `bouncer service status` / `bouncer service logs [-f] [--node]` for the daemon; `bouncer doctor` for everything at once.
- After upgrading: `bouncer service restart` on the broker and on each node. Running jobs survive.
