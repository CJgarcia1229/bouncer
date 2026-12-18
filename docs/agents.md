# Agents and Bouncer

Bouncer gives agents four things: a **hook** that turns bare heavy commands away, an **MCP server**, **skills**, and
T3 Code **thread attribution** with wake-on-finish. `bouncer integrate claude|codex|t3|all` installs them (see
[install.md](install.md)); this page says what each one does.

All of it is optional and none of it is a lock. An agent can still run a command outside Bouncer; these pieces make the
right path the easy one. `bouncer denials` shows what the hook turned away.

## The Claude Code hook

`bouncer-hook` (also `bouncer hook`) is a `PreToolUse` hook on the `Bash` tool. It reads Claude Code's JSON on stdin and
either prints nothing (allow) or a `permissionDecision: "deny"` with a one-line reason that names the fix:

```
Heavy job: run it as `bouncer run --kind build -- cargo build --release` so it waits its turn (or prefix `BOUNCER_OK=1` if it is tiny). Check `bouncer status` first.
```

It denies a command when a heavy program is the command word of a pipeline or list segment and the command is not already
going through `bouncer run`, `bouncer submit` or `bouncer batch`, and is not prefixed `BOUNCER_OK=1`. It understands:

- separators and structure: `;`, `&&`, `||`, `|`, subshells, `#` shell comments (comments do not trigger), `if/then/while`,
  and line continuations;
- command substitutions: `$(...)` and backticks (`` `...` ``), both unquoted and inside double-quoted strings
  (`echo "$(cargo build)"` is caught), while single-quoted strings (`'$(cargo build)'`) and escaped `\$()` / `` \` ``
  inside double quotes stay inert;
- wrappers: `env`, `nice`, `ionice`, `timeout`, `time`, `nohup`, `setsid`, `stdbuf`, `sudo`, `chrt`, `taskset`, `xargs`,
  `watch`, with their options;
- `bash -c '...'`, `sh -lc`, and scripts fed on stdin: `bash <<EOF`, `<<<`, `cat <<EOF | sh`; other heredocs are data and
  never trigger it, nor does plain text inside quotes (`git commit -m "cargo test passes"`);
- `BOUNCER_OK=1` as a prefix or in `env` (that segment only) or exported (everything after it);
- cargo's `+toolchain`, aliases (`cargo b`) and option values; `--version` and `--help` are never heavy;
- `ssh` to a node host (from `[machines.*].host` and `extra_hosts`, with `~/.ssh/config` aliases resolved to their
  `HostName`) when the remote command is heavy, including PowerShell (`-Command`, `-File`, `-EncodedCommand`, abbreviated
  parameters), `cmd /c`, `Start-Process`, and scripts fed to `ssh host powershell -Command -`.

Because the hook parses commands statically in a few milliseconds, it does not evaluate dynamic shell constructs such as
`eval`, indirect variable expansion (`$cmd`, `${!var}`), runtime shell aliases/functions, or dynamically assembled
command strings. It is a fast guardrail to keep normal workflows on the queue, not a security sandbox. Anything it cannot
parse (unbalanced quotes) or any internal error allows the command, and so does a broker that is not running (a 150 ms
connect probe), so a stopped broker never blocks an agent. It imports nothing from Bouncer except the path helpers.

### What counts as heavy

The `[hook]` table of the config (defaults written by `bouncer init`):

```toml
[hook]
heavy = ["cargo build", "cargo test", "ninja", "make -j*", "cmake --build", "go build", "gradle*", "./gradlew*",
         "blender -b", "ffmpeg", ...]
remote_heavy = ["blender", "UnrealEditor*", "Unity", "houdini*", "hython", "cargo build", "cargo test", "ffmpeg"]
extra_hosts = []
[hook.suggest_kind]
cargo = "build"
ffmpeg = "ffmpeg"
blender = "render-gpu"
```

An entry is a program name (basename, `.exe` optional, trailing `*` = prefix); `cargo build` also needs the first
non-option argument to be `build`; `make -j*` and `blender -b` need that option somewhere before `--`. `suggest_kind`
picks the kind named in the message. `enabled = false` switches the hook off.

`bouncer hook --check 'timeout 600 cargo build'` prints what the hook would do with a command and exits 1 on deny.

### Denial log

Each denial is one JSON line in `<state>/hook-denials.jsonl` (`ts`, `iso`, `cmd` cut at 500 characters, `rule`, `cwd`,
`session_id`), rotated at 1 MB with one old file kept. `bouncer denials` and the dashboard's audit view read it.

### Manual setup

`bouncer integrate claude` adds this to `~/.claude/settings.json` (merged with your other hooks, with a backup):

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "/path/to/bouncer-hook", "timeout": 5}]}]}}
```

## The MCP server

`bouncer mcp` speaks MCP over stdio (JSON-RPC 2.0, newline-delimited, protocol revision 2025-06-18, older revisions
accepted). Register it by hand with `claude mcp add --scope user bouncer -- bouncer mcp`, or in any client as a stdio
server with command `bouncer` and args `["mcp"]` (use the full path or `python -m bouncer mcp` if `bouncer` is not on the
client's PATH).

| Tool | Use |
|---|---|
| `bouncer_status` | Read first: machines, free memory after reservations, holds, running jobs, the queue with reasons. `full=true` adds the raw JSON. |
| `bouncer_submit` | Queue a detached job (`type` cmd, shell, powershell, claude, codex) on a machine or `auto`, with `kind`, `name`, resources, `after`, `prio`, `est_min`, `give_up_in_min`. Returns the lease. |
| `bouncer_wait` | Block up to 55 s for `until` granted or done; says whether it is done, the state, exit code and what to do next. Call again until done. |
| `bouncer_show` | One lease in detail: reservation, launch, owner, history, log tail. |
| `bouncer_log` | The tail of a job's log. |
| `bouncer_cancel` | Cancel a queued job, or stop a running job by passing `stop=true` (without `stop=true`, only queued jobs are cancelled). Your own jobs only unless `force=true`, which is for when the human said so. |
| `bouncer_prio` | Change the priority of your own job. |
| `bouncer_eta` | Where and when a job with these resources would start, without queueing it. |
| `bouncer_hold`, `bouncer_release` | Only when `[mcp] allow_holds = true`. Holds are a human control. |

Foreground `bouncer run` is not a tool on purpose: an agent runs `bouncer run -- <cmd>` in its own shell so output streams
to it. Submits made through MCP carry `actor = "mcp"` and the owner the CLI would record: `$BOUNCER_OWNER`, else
`<project folder>@t3:<thread id>` inside T3 Code, else the project folder. A broker that is not running gives a tool
error that says how to start it.

## Skills

Three skills ship in `bouncer/skills/` and are copied to `~/.claude/skills/` and `~/.codex/skills/` (a `.bouncer-managed`
marker file and `<state>/integrations.json` track the exact files Bouncer installed, so updates and `--uninstall` never
touch user-owned skills or custom notes added inside a skill directory):

- **`bouncer`**: for any agent about to run heavy work. Read status, pick a kind, `run` versus `submit` + `wait`, how to
  read a wait reason, reuse a running job, name jobs consistently, never lift a hold, `BOUNCER_OK=1` only for tiny runs,
  pipelines with `--after` and `batch`, and telling scheduling failures from build and runtime failures.
- **`bouncer-setup`**: install, configure, add a node (including Windows OpenSSH), pause on gaming, occupy rules, kinds.
- **`bouncer-ops`**: diagnose waits, `stats`/`peaks`/`log`/`denials`, who did what, the dashboard, cancelling stuck work
  safely.

## T3 Code

`bouncer integrate t3` registers the MCP server in T3 Code's `settings.json` (`$T3CODE_HOME/userdata/settings.json`,
default `~/.t3/userdata/settings.json`, under `mcpServers.bouncer` as a stdio server) and installs the skills for the
Claude and Codex agents that T3 runs. T3 reads its settings at start, so restart it; from inside a T3 thread an agent can
also add the server with T3's own MCP-server tool without a restart.

- **Attribution.** With `T3CODE_THREAD_ID` set, the owner is `<project folder>@t3:<thread id>`, and `t3_thread` and
  `t3_cli` (`$T3CODE_CLI_PATH`) are stored with the lease. The dashboard links the thread.
- **Wake on finish.** With `[integrations.t3] notify = true` (the default), a detached job submitted from a thread uses
  `notify = "t3"`: when the lease ends the broker runs `t3 thread send <thread> "<one-line result>"`, so the agent wakes
  without polling. It finds `t3` from the path recorded at submit, `[integrations.t3] cli`, or `PATH`. Pass
  `--notify none` (or `notify: "none"`) to opt out per job.

## Codex

`bouncer integrate codex` adds an MCP block to `~/.codex/config.toml` between `# bouncer:begin` and `# bouncer:end`
markers, installs the skills in `~/.codex/skills/`, and appends a short rule to `~/.codex/AGENTS.md` between
`<!-- bouncer -->` and `<!-- /bouncer -->`. Codex has no hook, so the rule and the skill carry the routing; restart Codex
to load the MCP server. A `[mcp_servers.bouncer]` you wrote yourself is left alone. `CODEX_HOME` is honoured.

## Other agents and scripts

Anything that can run a shell command can use the CLI (`bouncer run`, `submit`, `wait --json`); anything that speaks MCP
can use the server. Set `BOUNCER_OWNER` to give a script a readable owner in the audit log.

## Troubleshooting

- A command was denied and you do not see why: `bouncer hook --check '<command>'`.
- The hook does nothing: `bouncer doctor` (hook installed? stale path after an upgrade? is the broker up?). The hook only
  acts while the broker answers.
- The MCP tools do not appear: restart the client; `claude mcp list` / `codex mcp list` show the registration; run
  `bouncer mcp` by hand and send `{"jsonrpc":"2.0","id":1,"method":"tools/list"}`.
- After moving or upgrading Bouncer into a different environment, run `bouncer integrate <target>` again: it rewrites a
  stale command path instead of adding a second entry.
