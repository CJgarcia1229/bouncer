# Configuration

`bouncer init` writes a starting configuration from the detected hardware. Set `BOUNCER_CONFIG` to use a specific
file. Otherwise Bouncer looks for `bouncer.toml` under `BOUNCER_HOME` if it exists there, or uses the platform
configuration directory (`~/.config/bouncer`, `~/Library/Application Support/bouncer`, or `%APPDATA%\bouncer`).

`bouncer reload` and SIGHUP apply a valid config to a running broker. A rejected reload leaves the previous config
active and reports the error in `bouncer status`. Startup can recover from a broken file using the last accepted
copy in the state directory.

## Broker and clients

| Table | Key | Meaning and default |
|---|---|---|
| `broker` | `listen` | `auto` selects a Unix socket on POSIX and token-authenticated loopback TCP on Windows. Specify `unix:/path` or `tcp:127.0.0.1:PORT` to override. Changing the listener requires a restart. |
| | `timezone` | Display zone, `local` or an IANA name available to Python's zoneinfo. Default `local`. |
| | `history_days`, `metrics_days` | Lease and event retention (30 days), metric retention (7 days). Successful completion events stay for one year. |
| `web` | `port`, `actions` | Dashboard loopback port (47811) and whether to allow actions (true). |
| `mcp` | `allow_holds` | Expose hold/release to MCP clients (false). |
| `integrations.t3` | `notify`, `cli` | Notify the originating T3 thread for detached jobs by default (true). Optional path to the T3 executable. A submitted executable path has priority, then the configured path, then the broker's environment and PATH. |

## Machines

Define one table per machine under `machines`. Exactly one has `type = "local"`. Remote tables use `type = "ssh"`.
Without a `machines` table the local machine is named `workstation`. When used as a target, `local` resolves to the
local table's name.

| Key | Meaning and default |
|---|---|
| `type` | Required machine type. |
| `host`, `ssh_args`, `bouncer_cmd` | SSH destination (required for SSH), additional local SSH arguments ([]), remote command (`bouncer`). |
| `wake_cmd` | Optional local shell command to wake an unreachable SSH machine with queued work. |
| `mem_reserve_gb` | Memory kept for the desktop and unmanaged jobs (8 GB). Subtracted from physical RAM on Linux/macOS and the commit limit on Windows. |
| `cpu` | Reservation capacity in cores or as a percentage of detected cores, such as `"75%"`. Zero or omitted disables the CPU admission limit. |
| `cpu_burst`, `cpu_floor` | Optional higher and lower capacities when load telemetry supports them. Each defaults to the base capacity. |
| `burst_load_max`, `throttle_load_min` | Unmanaged one-minute load thresholds for burst and throttle (2 and 10). |
| `psi_mem_some_max`, `psi_mem_full_max` | Measured memory PSI avg10 launch gates (25% and 10%). |
| `gpus` | `auto` uses detected GPUs identified by index (`gpu0`, `gpu1`, …). A list restricts the pool. Names of the form `gpuN` select index N. Other names map by list position. |
| `gpu_vram_gb` | Table of nominal GB by GPU ID. Fresh measured VRAM takes precedence. |
| `vram_margin_gb` | GPU memory left free when placing jobs (0.5 GB). |
| `disk_gates` | Table of path or drive to minimum free GB for a new launch. |
| `slots` | Table of named slot capacities. A requested slot with no configured capacity has one seat. |
| `nice` | Foreground platform priority setting (10). |
| `poll_s`, `log_dir` | Node probe interval (5 seconds) and optional node log directory. |
| `occupy` | Array of rules. A `process` glob consumes each named `slots` entry for every unmanaged match. A `lockfile` path relative to known worktrees marks a worktree occupied when an unmanaged process holds that file. |

A machine with a `pause_on` table can pause managed jobs while games are active.

| Key | Meaning and default |
|---|---|
| `processes` | Executable basename patterns, with a trailing `*` for a prefix match ([]). |
| `steam` | Detect running Steam games (false). |
| `steam_ignore_appids`, `steam_exclude_dirs` | Steam exceptions ([0, 480, 431960] and [`wallpaper_engine`]). |
| `quiet_min` | Quiet period before launching or resuming (20 minutes). |
| `escalate_min`, `escalate_mem_free_gb` | Node can escalate a suspension to a resumable stop after this many minutes (10) or under this much free memory (8 GB). |

## Scheduling

| Table | Keys | Meaning and default |
|---|---|---|
| `lanes` | `claude`, `codex` | Global concurrent model leases (1 and 2). |
| `usage` | `claude_resume_margin_min`, `unparsed_limit_block_min` | Additional wait after a parsed reset (2 minutes) and fallback wait when a reset cannot be parsed (60 minutes). |
| | `codex_primary_block_pct`, `codex_secondary_block_pct` | Usage thresholds (95% and 100%). |
| | `claude_cmd`, `codex_cmd` | Node executable commands (`claude` and `codex`). |
| `windows.<name>` | `machine`, `start`, `end` | Launch block for one machine (default local). Required `HH:MM` endpoints use the broker display zone and may cross midnight. |
| `sched` | `aging_minutes`, `aging_cap` | Give one effective priority point per 10 minutes queued, capped at 30 extra points. |
| | `peak_samples`, `peak_min_samples`, `peak_mult` | Memory learning uses weighted p90 of the last 10 peaks, with at least 3 samples and a 1.1 multiplier. |
| | `peak_halflife_days`, `peak_max_age_days`, `peak_down_min_samples` | Peak time decay (7 days), cutoff (14 days), and minimum sample count for downward learning (6). Zero days disables decay or the cutoff. |
| | `dur_samples`, `dur_min_samples`, `dur_mult` | Duration learning uses up to 12 successful durations, needs 3 samples, and applies a 1.15 multiplier. |
| | `generic_kinds` | Kinds which do not borrow unrelated per-kind peaks or durations (script, python, adhoc). |
| | `default_est_min`, `heartbeat_timeout_s` | Fallback estimate (60 minutes) and lost foreground heartbeat limit (90 seconds, minimum 15). |
| `sync` | `interval_s`, `active_interval_s`, `busy_interval_s` | Exchange intervals when idle (15 s), a command is in flight (4 s), or jobs are running (6 s). |
| | `node_stale_s` | Age limit for a node state (60 s). |
| | `wake_after_s`, `wake_every_s` | Delay before invoking a wake command (180 s) and minimum gap between wake commands (600 s). |

A `kinds.<name>` table provides job defaults. `machine` accepts a machine name, `local` (default), or `auto`.
`prio` is an integer from 0 to 100 (50). `est_min` is the initial estimate in minutes. `mem_gb` defaults to 1 GB.
`cpu` and `cpu_min` reserve cores and set the elastic floor (0). `gpu` accepts a GPU name or `any`.
`vram_gb` is the minimum VRAM and `vram_share` is the shared VRAM budget (both 0). `slots` lists slot names ([]).
When the entire `kinds` table is omitted, generic build, test, Python, rendering, media, model, and script
defaults are available. See the annotated example for individual kind values.

## Hook

`hook.heavy` lists local command patterns and `hook.remote_heavy` lists patterns for commands sent over SSH to a
known machine. `hook.extra_hosts` adds destinations beyond the configured SSH nodes. `hook.suggest_kind` maps a
program basename to the kind used in the remediation hint. The annotated example lists the default patterns.
