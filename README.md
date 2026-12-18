# Bouncer

**A compute broker for machines shared by AI coding agents.** When five agents all run `cargo build` at once, the
desktop freezes and somebody's job gets OOM-killed. With Bouncer, heavy jobs ask for a *lease* first. The broker admits
each one against a ledger of reservations (memory, CPU, GPU/VRAM, named slots, worktrees, model lanes) and queues the
rest in one fair queue, with the concrete reason each one waits. The person at the keyboard keeps a hold button.

Pure Python 3.11+ standard library. Linux, macOS and Windows. One broker, any number of machines over SSH.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/dashboard-dark.png">
  <img alt="Bouncer showing machine health, one hour of memory history and active jobs with resource use and elapsed time" src="docs/img/dashboard.png">
</picture>

## Install in a minute

Clone or download this repository and open a terminal in its root directory. You’ll need Python 3.11 or newer.

```sh
# Linux / macOS
pipx install .                         # or: uv tool install .
bouncer init                           # writes a config from this machine's RAM, CPUs, GPUs and disk
bouncer service install                # systemd user unit / launchd agent, started now and at login
bouncer integrate all                  # Claude Code hook + MCP server, Codex, T3 Code, skills
bouncer doctor                         # every check with a fix line
```

```powershell
# Windows (PowerShell, no admin needed)
winget install Python.Python.3.12      # if you have no Python yet
py -m pip install pipx; py -m pipx ensurepath
pipx install .
bouncer init
bouncer service install                # a scheduled task at logon, restarted within a minute if it stops
bouncer integrate all
bouncer doctor
```

More in [docs/install.md](docs/install.md). `bouncer integrate all --dry-run` shows every diff before it writes anything,
and `bouncer integrate all --uninstall` takes it all out again.

## The five commands agents need

```sh
bouncer status                      # read first: machines, holds, what runs, the queue with a reason per job
bouncer run --kind build -- cargo build        # wait for the turn, then run here; output streams to you
bouncer submit --machine auto --kind render-gpu --name intro --type shell --script 'blender -b intro.blend -a'
bouncer wait intro                  # exit 0 done, 1 failed, 2 timeout; wakes the moment the state changes
bouncer cancel intro                # your own job only
```

A job that waits is not failing. `bouncer status` shows lines like

```
L0042 build-api  waiting: gpu-box mem needs 26.0 GB, free after reservations 13.8 GB (L0040 reserves 13.0)
```

`bouncer eta`, `bouncer peaks`, `bouncer stats`, `bouncer log` and `bouncer denials` explain and audit it
(`bouncer <command> --help` for flags).

## How admission works

```
 agent ─ bouncer run / submit ─▶ broker ──── does it fit? ────▶ yes: granted, runs inside a container
                                   │      unmanaged_now                (cgroup / Job Object / process group),
                                   │    + Σ reserve(running)           measured every few seconds
                                   │    + reserve(new)  ≤  capacity
                                   │
                                   └─ no ─▶ queue: priority + aging + backfill
                                            "waiting: … mem needs 26.0 GB, free after reservations 13.8 GB"

   reserve = max(declared, learned peak of this kind of job, measured now)
```

`unmanaged_now` is whatever else is using the machine (your browser, an editor, a game), measured live. Capacity is RAM
minus a reserve kept for the desktop (on Windows the commit limit, because commit exhaustion kills jobs before RAM
does). A job's reservation starts from its **kind** (`build`, `test`, `render-gpu`, ...), sharpens as Bouncer learns real
peaks per job name, and a smaller job may jump ahead only if it cannot delay the one waiting for room (backfill).

## Agents and T3 Code

- **Claude Code**: a `PreToolUse` hook turns away bare heavy commands (`cargo build`, `ninja`, `make -j`, `ffmpeg`,
  `blender -b`, even over `ssh` to a node, inside `bash -c`, heredocs and wrappers like `nice`/`timeout`) with the exact
  fix: ``Heavy job: run it as `bouncer run --kind build -- cargo build` ...``. It lets everything through while the broker
  is down.
- **MCP server** (`bouncer mcp`) for Claude Code, Codex, T3 Code or any client: status, submit, wait, show, log, cancel,
  prio, eta. No hold tools unless you enable them.
- **Skills** (`bouncer`, `bouncer-setup`, `bouncer-ops`) teach agents when and how to use it, how to read a wait reason,
  and that holds are the human's.
- **T3 Code**: jobs submitted from a thread carry `<project>@t3:<thread id>`, and the thread is woken with a one-line
  result when a detached job ends.

Details: [docs/agents.md](docs/agents.md).

## The dashboard

Try `python -m bouncer gui --demo` from a checkout to explore simulated jobs without connecting to your broker.
For live data, run `bouncer gui` for an app window or `bouncer web` for a local browser session at `127.0.0.1:47811`.

- Select a machine to inspect reservations, slots, GPUs and holds. Collapse **Machines** to give jobs more space.
- Press **Q** to see why jobs are waiting and when they might start. Press **/** to filter. Queue positions stay
  relative to the full queue, even when a filter is active.
- Open a job for its timeline, command and actions. Choose **Live log** to search and follow captured output.
  Foreground jobs can stream directly to their terminal instead.
- Use **Performance** for resource history and **Audit log** to trace decisions and actions. Changes made from
  the dashboard are recorded under the web actor.

Press **Ctrl+K** or **⌘K** to find a job or action and **?** for all shortcuts. The dashboard works offline,
follows your system theme and needs no build step.

## More than one machine

One broker; every other machine is a node reached over SSH (the broker never accepts network connections, it only
connects out). Install Bouncer on the node, run `bouncer service install --node`, add a `[machines.<name>] type = "ssh"`
table, `bouncer reload`. Linux, macOS and Windows (OpenSSH) nodes work; jobs outlive the node daemon and the broker.
`bouncer doctor` checks each node. See [docs/install.md](docs/install.md#adding-a-node).

## Omarchy

A bar widget for [Omarchy](https://omarchy.org) lives in a separate repository, `omarchy-bouncer`. It reads the same
broker API as the dashboard.

## Configuration

`bouncer init` writes a small commented config. [docs/config.md](docs/config.md) documents every key and
[examples/bouncer.toml](examples/bouncer.toml) is the annotated reference. The broker re-reads it on `bouncer reload`
and keeps the last good copy if an edit is invalid. The HTTP API is in [docs/api.md](docs/api.md) and the broker-node
protocol in [docs/node-protocol.md](docs/node-protocol.md).

## Safety guarantees

- Bouncer never suspends, stops or kills anything that is not a job it started. A job's process tree is found through its
  container, never by matching command lines.
- Jobs do not die with the node daemon or the broker, and the node does not die with its jobs. A restarted daemon adopts
  its running jobs again.
- It never reboots, suspends, logs off or changes power settings. (`wake_cmd`, e.g. wake-on-LAN, is allowed.)
- The broker listens only on a unix socket (mode 0600) or on `127.0.0.1` with a random token only you can read. The
  dashboard binds `127.0.0.1` and needs its per-process token for actions. Nothing is sent anywhere.
- Leases never create worktrees; one that does not exist fails at launch.
- Every action is in the audit log with who took it. Holds are a human control: agents have no tool to release one.

## FAQ

**Does it need root?** No. The service is a per-user unit, agent or task. On Linux each job runs in a transient systemd
user unit (cgroup v2), which gives Bouncer exact memory accounting, CPU caps, freezing for holds and a reliable stop; without
cgroup v2 it falls back to process groups (`bouncer doctor` says which you have).

**What if the broker is down?** The hook lets every command through, so a stopped broker never blocks an agent. Start it
with `bouncer service start` (or `bouncer daemon` in a terminal).

**Can agents bypass it?** Nothing stops a determined agent from running a command outside Bouncer. The hook, skills and
rules make the right path the easy one and tell the agent what to do instead. `bouncer denials` shows what was turned
away.

**Why did my job get a different memory number than I passed?** Admission reserves `max(declared, learned peak, measured)`.
Use `--mem-exact` for a fixed size or `--mem-soft` to let learning lower a rough ceiling.

**Does it pause while I game?** Add a `pause_on` table to a machine (processes, or any running Steam game). Jobs are
suspended, escalated to stopped if the pause lasts, and resumed highest priority first after a quiet period.

**Where is the state?** `bouncer service status` prints the paths. `BOUNCER_HOME` and `BOUNCER_CONFIG` move it, handy for
tests and for running a second instance.

## License

MIT. See [LICENSE](LICENSE). Contributing: [CONTRIBUTING.md](CONTRIBUTING.md).
