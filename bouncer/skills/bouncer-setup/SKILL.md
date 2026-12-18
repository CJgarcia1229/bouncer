---
name: bouncer-setup
description: Install and configure Bouncer (the compute broker for machines shared by AI agents) on a machine: install with pipx or uv, `bouncer init`, run it as a service, wire up Claude Code, Codex and T3 Code, add an SSH node (Linux, macOS, Windows with OpenSSH), pause jobs while gaming, occupy rules, tune kinds. Use when asked to set up, add a machine to, upgrade or change the limits of Bouncer. Not for running jobs through an existing Bouncer (use bouncer) or diagnosing a slow queue (use bouncer-ops).
---

# Set up Bouncer

Change nothing outside what the user asked for. `bouncer integrate` and `bouncer init` back up what they replace and `integrate --dry-run` shows diffs first. Read `bouncer <cmd> --help` for flags; the config reference is `docs/config.md` and `examples/bouncer.toml` in the Bouncer repository.

## One machine in a few minutes

Run these commands from the root of the Bouncer source checkout.

```
pipx install .
bouncer init                       # writes the config from this machine's RAM, CPUs, GPUs and disk
bouncer service install            # broker as a systemd user unit / launchd agent / Windows logon task
bouncer integrate all --dry-run    # then without --dry-run: hook + MCP + skills for Claude Code, Codex, T3 Code
bouncer doctor                     # every check with a fix line; exit 1 if something is broken
```

Python 3.11 or newer, standard library only. Windows: `winget install Python.Python.3.12`, then `py -m pip install pipx` or `uv tool install`. The service needs no admin rights. Headless Linux: `sudo loginctl enable-linger $USER` so the user service survives logout.

After installing, open a fresh Claude Code / Codex session (or restart T3 Code) so the hook, MCP server and skills load. `bouncer integrate <target> --uninstall` removes exactly what it added.

## The config in practice

`bouncer init` writes one `[machines.<name>] type = "local"`. The parts people change:

- `mem_reserve_gb`: memory kept for the desktop and anything Bouncer does not manage (capacity = RAM minus this; Windows: commit limit minus this). Raise it when the desktop stutters, lower it on a dedicated box.
- `cpu` (cores or `"75%"`), `slots` (named counters such as `heavy = 2`; kinds and `--slot` take them), `disk_gates` (new jobs wait while free GB is under the number).
- `[kinds.<name>]`: default `mem_gb`, `cpu`, `cpu_min`, `prio`, `est_min`, `gpu`, `vram_gb`, `slots`, `machine` (`local`, a name, or `auto`). Start generous; Bouncer learns real peaks per job name (`bouncer peaks -v`) and tightens reservations after a few runs. Add a kind for a recurring workload rather than passing flags every time.
- `[lanes] claude = 1, codex = 2` cap concurrent model-agent jobs across all machines.
- `[hook] heavy = [...]` is what the Claude Code hook turns away; `bouncer hook --check 'cargo build'` shows what it would do to a command.
- `[mcp] allow_holds = false` keeps hold/release away from agents; leave it false unless the user insists.

After editing run `bouncer reload`. A rejected edit keeps the last good config and shows the error in `bouncer status`.

**Pause when gaming** (any OS), on the machine table:

```toml
[machines.workstation.pause_on]
processes = ["eldenring*", "cs2*"]   # executable names, case-insensitive, trailing * = prefix
steam = true                         # any running Steam game
quiet_min = 20                       # no game for this long before jobs resume
escalate_min = 10                    # suspended jobs are stopped after this long, or at once when memory runs low
```

**Programs that occupy slots** (an editor you opened yourself):

```toml
[[machines.workstation.occupy]]
process = "UnrealEditor*"
slots = ["heavy"]
```
`lockfile = "Temp/UnityLockfile"` marks a worktree taken while that file is locked by a process Bouncer does not manage.

## Add another machine over SSH

On the **node**, run these commands from a checkout of the same Bouncer version.

```
pipx install .
bouncer service install --node       # keeps `bouncer node serve` running at login; jobs outlive it
```

On the **broker machine**:

1. Key login that works without a prompt: `ssh-copy-id gpu-box`, then `ssh -o BatchMode=yes gpu-box true`. Prefer a `Host gpu-box` alias in `~/.ssh/config`.
2. Add to the config:
   ```toml
   [machines.gpu-box]
   type = "ssh"
   host = "gpu-box"
   mem_reserve_gb = 6
   gpus = ["gpu0"]
   ```
3. `bouncer reload`, then `bouncer doctor` (it runs `ssh … bouncer --version` against each node).

**Windows node:** install OpenSSH Server (Settings > Optional features, or `Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0` in an elevated PowerShell), `Start-Service sshd; Set-Service sshd -StartupType Automatic`, put the broker's public key in `%USERPROFILE%\.ssh\authorized_keys` (administrators: `C:\ProgramData\ssh\administrators_authorized_keys`). If `bouncer` is not on the non-interactive PATH, set `bouncer_cmd = "py -m bouncer"` (or the full path). `bouncer service install --node` registers a logon task in the user's interactive session; no admin needed, but the user must be logged in (use auto-logon on a dedicated box). Jobs on Windows use the commit limit as memory capacity.

`wake_cmd = "wakeonlan AA:BB:CC:DD:EE:FF"` (any local shell command) wakes a node that stays unreachable while work is queued.

## Agents

- **Claude Code:** `bouncer integrate claude` (hook in `~/.claude/settings.json`, MCP via `claude mcp add`, skills).
- **Codex:** `bouncer integrate codex` (MCP in `~/.codex/config.toml`, skills, a short rule in `AGENTS.md`).
- **T3 Code:** `bouncer integrate t3` (MCP in T3's settings plus both skill sets). Restart T3 Code, or from inside a T3 thread register the server with T3's own MCP-server tool. Jobs submitted from a thread carry owner `<project>@t3:<thread id>`, and with `[integrations.t3] notify = true` the thread is woken when a detached job ends.

## Upgrading and removing

From an updated checkout, run `pipx install --force .`, then `bouncer service restart` (and on each node). Jobs keep running across restarts. Remove: `bouncer integrate all --uninstall`, `bouncer service uninstall` (`--node` on nodes), `pipx uninstall bouncer-broker`; the config and state directories are left for you to delete.
