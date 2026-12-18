# Installing Bouncer

Bouncer is pure Python 3.11+ (standard library only), so one install works the same on Linux, macOS and Windows. You
install it once per machine: on the machine that runs the broker, and on every machine you want to use as a node.

## Requirements

- Python 3.11 or newer (`python3 --version`; Windows: `winget install Python.Python.3.12`, macOS: `brew install python`).
- `pipx` or `uv` to put the `bouncer` command on your PATH without touching system Python.
- For nodes: an SSH server on the node and key login from the broker machine.
- Linux: systemd with a user manager and cgroup v2 give the best job control (`bouncer doctor` checks); everything works
  without them using process groups.

## Install the package

Clone or download the Bouncer repository, then run these commands from its root directory.

```sh
pipx install .          # or: uv tool install .
bouncer --version
```

To upgrade, pull the latest changes or download a fresh copy. From that directory, run `pipx install --force .`
or `uv tool install --force .`, then `bouncer service restart`. Running jobs survive the restart.

Windows PowerShell: `py -m pip install --user pipx; py -m pipx ensurepath`, reopen the terminal, then the same
`pipx install`. Installing as a normal user needs no admin rights.

## Write a config

```sh
bouncer init
```

`bouncer init` detects RAM (on Windows also the commit limit), CPU count, NVIDIA GPUs (`nvidia-smi`) and the system disk,
and writes one local machine named after the host with these defaults: memory reserve about 15% of RAM (4 to 16 GB),
75% of the CPUs, a disk gate, a `heavy` slot, the default job kinds, the hook patterns and the T3 setting. It never
overwrites an existing file (`--force` replaces it and keeps a timestamped backup; `--print` only shows it; `--name`
chooses the machine name). Edit the file, then `bouncer reload`. Every key is in [config.md](config.md).

| | config | state (db, logs, tokens) |
|---|---|---|
| Linux | `~/.config/bouncer/bouncer.toml` | `~/.local/state/bouncer/`, socket in `$XDG_RUNTIME_DIR` |
| macOS | `~/Library/Application Support/bouncer/bouncer.toml` | `~/Library/Application Support/bouncer/state/` |
| Windows | `%APPDATA%\bouncer\bouncer.toml` | `%LOCALAPPDATA%\bouncer\` (broker on `127.0.0.1:47810` with a token file) |

`BOUNCER_HOME` (state), `BOUNCER_CONFIG` (config file), `BOUNCER_ENDPOINT` and `BOUNCER_NODE_ENDPOINT` override these;
that is how tests and second instances stay out of your real setup.

## Run it as a service

```sh
bouncer service install          # install and start the broker
bouncer service status           # installed? running? which endpoint?
bouncer service logs -f          # journalctl / the log file
bouncer service stop | start | restart | uninstall
```

Add `--node` for the node runtime (`bouncer node serve`) on a remote machine. `--dry-run` on `install` prints the unit,
plist or task XML without touching anything.

| OS | What is installed | Notes |
|---|---|---|
| Linux | systemd user unit `~/.config/systemd/user/bouncer.service` (`bouncer-node.service`), `Restart=on-failure`, enabled and started | `KillMode=process`: stopping or restarting the daemon never kills the jobs it started. To keep it running while you are logged out (a server or headless node): `sudo loginctl enable-linger $USER`. |
| macOS | launchd agent `~/Library/LaunchAgents/dev.bouncer.broker.plist` (`dev.bouncer.node.plist`), `KeepAlive`, logs in the state directory, `launchctl bootstrap gui/$UID` | `AbandonProcessGroup` keeps jobs alive across a restart. |
| Windows | scheduled task `Bouncer\Broker` (`Bouncer\Node`) that starts at your logon, in your interactive session, least privilege, no admin; it also fires every minute and the "ignore new instance" policy turns that into restart-if-not-running | Runs `pythonw.exe` hidden, logging to `%LOCALAPPDATA%\bouncer\bouncerd.log`. A node must be logged in to run (use auto-logon on a dedicated box). `stop` disables the task so the minute trigger does not restart it; `start` enables it again. |

The systemd unit, launchd plist and Windows scheduled task all carry your install-time `PATH` and `BOUNCER_*`
environment overrides (`BOUNCER_HOME`, `BOUNCER_CONFIG`, `BOUNCER_ENDPOINT`, `BOUNCER_NODE_ENDPOINT`), so jobs find
`cargo`, `python` and friends; run `bouncer service install` again after changing them. Existing unmanaged services are
never overwritten or deleted unless you pass `--force` (which writes a timestamped backup first).

## Wire up your agents

```sh
bouncer integrate all --dry-run     # show the diffs
bouncer integrate all               # claude, codex and t3 where they are present
bouncer integrate claude|codex|t3   # one at a time
bouncer integrate all --uninstall   # remove exactly what was added
```

Files are backed up with unique timestamped names (`<name>.bak-<timestamp>`) before they change, and ownership is
tracked in `<state>/integrations.json` so existing user-owned MCP servers, unrelated hooks, symlinks and custom files
inside skill directories are left untouched (pass `--force` to replace or remove a conflicting MCP entry with a backup).
What each target does is in [agents.md](agents.md). Restart the agent (or start a new session) to load the hook, MCP
server and skills.

## Adding a node

A node is any machine the broker reaches with `ssh <host>`.

1. **On the node:** install Bouncer the same way (same version), then `bouncer service install --node`.
2. **Key login from the broker machine,** with no prompts: `ssh-copy-id gpu-box`, then
   `ssh -o BatchMode=yes gpu-box true` must succeed. A `Host gpu-box` alias in `~/.ssh/config` keeps the config short.
3. **In the broker's config:**

   ```toml
   [machines.gpu-box]
   type = "ssh"
   host = "gpu-box"            # anything ssh accepts
   bouncer_cmd = "bouncer"     # how to run bouncer there; "py -m bouncer" if it is not on a non-interactive PATH
   mem_reserve_gb = 6
   gpus = ["gpu0"]
   [machines.gpu-box.slots]
   heavy = 2
   ```

4. `bouncer reload`, then `bouncer doctor`: it runs `ssh -o BatchMode=yes -o ConnectTimeout=5 gpu-box bouncer --version`
   and tells you what to fix if that fails.

**Windows node.** Install OpenSSH Server (Settings > Optional features, or in an elevated PowerShell
`Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0`), then `Start-Service sshd` and
`Set-Service sshd -StartupType Automatic`. Put the broker's public key in `%USERPROFILE%\.ssh\authorized_keys` (for an
administrator account: `C:\ProgramData\ssh\administrators_authorized_keys`). Install Python and Bouncer as that user,
`bouncer service install --node`, and set `bouncer_cmd = "py -m bouncer"` if `bouncer` is not found by a
non-interactive session. Memory capacity on Windows is the commit limit minus `mem_reserve_gb`.

**macOS node.** Enable Remote Login (System Settings > General > Sharing), install, `bouncer service install --node`.

**Wake on demand.** `wake_cmd = "wakeonlan AA:BB:CC:DD:EE:FF"` (any local shell command) runs when work is queued for a
node that has been unreachable for a while. Bouncer never suspends or powers anything off.

## Pausing jobs while you game

On any machine table:

```toml
[machines.workstation.pause_on]
processes = ["eldenring*", "cs2*"]
steam = true
quiet_min = 20
```

Jobs are suspended while a game runs, stopped (and relaunched later) if the pause outlasts `escalate_min` or memory runs
low, and resumed highest priority first after `quiet_min` of quiet.

## Linux notes

- cgroup v2 delegation: if `bouncer doctor` reports that the `memory` or `cpu` controller is not delegated to your user
  session, a root drop-in fixes it: `/etc/systemd/system/user@.service.d/delegate.conf` with
  `[Service]` and `Delegate=cpu memory pids io`, then log in again.
- No systemd (containers, minimal servers): run `bouncer daemon` (or `bouncer node serve`) under your own supervisor.

## Uninstall

```sh
bouncer integrate all --uninstall
bouncer service uninstall            # and --node on nodes
pipx uninstall bouncer-broker
```

The config and state directories stay until you delete them.

## When something is wrong

`bouncer doctor` checks the Python version, the config, the broker endpoint and version, the service, each ssh node,
`nvidia-smi`, the systemd user manager and cgroup v2, the hook, the MCP registrations and the skills, and prints a fix
line under each problem. It exits 1 if anything is broken, so it also works in scripts.
