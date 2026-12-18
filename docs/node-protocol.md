# Node protocol (v2)

The broker drives each machine's **node runtime** with one protocol: numbered commands from the broker, one state
document from the node. Commands are idempotent and acknowledged by sequence number, so a dropped connection only
delays things; it never loses or doubles an action.

## Transport

- **Local machine:** `LocalLink` holds a `bouncer.node.executor.NodeRuntime` in the broker process and calls
  `runtime.exchange(request: dict) -> state: dict`. It registers `runtime.on_change(callback)` so the node can push
  a state the moment a job changes.
- **SSH node:** `SshLink` runs `ssh -T -o BatchMode=yes -o ServerAliveInterval=15 <ssh_args> <host> <bouncer_cmd> node bridge`
  and keeps that process for as long as it lives. It reconnects with backoff (1, 2, 5, 10, 30 s). After
  `wake_after_s` of failure with queued work for that machine, it runs `wake_cmd` (at most every `wake_every_s`).
  `bouncer node bridge` connects to the node daemon's local endpoint (`paths.node_endpoint()`) and relays lines
  both ways. It never launches jobs itself. If the daemon is not running, the bridge answers every sync with
  `{"t": "state", "v": 2, "node_alive": false}`.
- **Framing:** UTF-8 JSON, one object per line (`\n`), no BOM, each line ≤ 16 MiB. Each message has `"t"`.

| t | direction | meaning |
|---|---|---|
| `hello` | node → broker, first line | `{"t": "hello", "v": 2, "node_version": "0.1.0", "os": "windows", "hostname_hash": "…"}` |
| `sync` | broker → node | a request (below). The node answers with one `state`. |
| `state` | node → broker | the reply to a `sync`, or a push after a job event |
| `log_tail` | broker → node | `{"t": "log_tail", "rid": 7, "id": "L0042", "lines": 200}` |
| `log_tail` | node → broker | `{"t": "log_tail", "rid": 7, "lines": ["…"], "path": "…"}` (`lines: null` if unknown) |
| `ping` / `pong` | either | keepalive, `{"t": "ping", "rid": n}` |

The broker syncs every `sync.interval_s` (15 s), every `active_interval_s` (4 s) while a command is in flight, and
every `busy_interval_s` (6 s) while that machine has running jobs. A pushed `state` is applied at once.

## Request (`t: "sync"`)

```json
{"t": "sync", "v": 2, "broker_epoch": "9f1c2ab04e77d3a1", "broker_time": 1797000000.0,
 "holds": {"manual": false, "reason": null},
 "config": {"pause_on": {"processes": ["game.exe"], "steam": true, "steam_ignore_appids": [0, 480, 431960],
                         "steam_exclude_dirs": ["wallpaper_engine"], "quiet_min": 20, "escalate_min": 10,
                         "escalate_mem_free_gb": 8},
            "occupy": [{"process": "UnrealEditor*", "slots": ["heavy"]}, {"lockfile": "Temp/UnityLockfile"}],
            "worktrees": ["D:/work/game"], "disks": ["C:", "D:"], "poll_s": 5,
            "claude_cmd": "claude", "codex_cmd": "codex", "log_dir": null},
 "commands": [
   {"seq": 41, "op": "launch", "id": "L0042", "lease": {
      "name": "render-intro", "kind": "render-gpu", "pause": "suspend", "on_limit": "resume", "attempt": 1,
      "res": {"cpu": 0, "gpu_assigned": "gpu1"},
      "launch": {"type": "claude", "worktree": "D:/work/game", "prompt_file": "D:/work/prompts/intro.md",
                 "model": "claude-opus-5-5", "effort": "high", "extra_args": []}}},
   {"seq": 42, "op": "suspend", "id": "L0040"},
   {"seq": 43, "op": "resume", "id": "L0040"},
   {"seq": 44, "op": "stop", "id": "L0039", "reason": "cancelled by bouncer cancel --stop", "resumable": false},
   {"seq": 45, "op": "relaunch_resume", "id": "L0038", "note": "You were paused (game). …"},
   {"seq": 46, "op": "forget", "id": "L0030"},
   {"seq": 47, "op": "set_cpu", "id": "L0042", "cpu": 3}
 ]}
```

- `config` is sent on every sync (it is small); the node applies it when it changes. (v1.1 sent a `config` command.)
- `launch.type`: `cmd` (`argv`, `cwd`, `env`), `shell` (`script`, `cwd`, `env`), `claude`/`codex` (`worktree`,
  `prompt` or `prompt_file`, `model`, `effort`, `extra_args`), `powershell` (`script`, `args`; Windows). `restartable`
  for the non-model types. Unknown fields are ignored.
- The env the node gives every job: `BOUNCER_LEASE_ID`, `BOUNCER_MACHINE`, `BOUNCER_CPU` (when `res.cpu`),
  `CUDA_VISIBLE_DEVICES` (when `gpu_assigned` maps to an index), and with `res.cpu`: `CARGO_BUILD_JOBS`, `MAKEFLAGS=-jN`,
  `CMAKE_BUILD_PARALLEL_LEVEL`, `NINJAFLAGS=-jN`, unless the job's env sets them.
- Model-lane command lines (port of the original `Build-Launch`, without personal paths):
  - claude: `<claude_cmd> -p --output-format stream-json --verbose --model M [--effort E] [extra_args] < prompt`, cwd =
    worktree; resume = `<claude_cmd> -p --resume <session_id> --output-format stream-json --verbose "<note>"`.
    The session id is parsed from the stream-json `system/init` line.
  - codex: `<codex_cmd> exec --json --model M [-c model_reasoning_effort=E] [extra_args] -` with the prompt on stdin,
    cwd = worktree; resume = `<codex_cmd> exec resume <thread_id> --json "<note>"`. The thread id comes from the first
    `thread.started` event.
- Logs go to `<node state>/logs/<id>-<safe name>.{log,jsonl}` unless `config.log_dir`; rotated, never deleted
  while the job is known.

## State (`t: "state"`)

```json
{"t": "state", "v": 2, "node_version": "0.1.0", "node_alive": true, "os": "windows", "broker_epoch": "9f1c2ab04e77d3a1",
 "boot_time": 1796900000.0, "now": 1797000001.2, "acked_seq": 47,
 "mem": {"basis": "commit", "total_gb": 63.8, "used_gb": 37.0, "limit_gb": 80.0, "free_gb": 43.0, "known": true},
 "cpu": {"count": 24, "load": null, "util_pct": 31.0},
 "psi": null,
 "disks": {"C:": 120.0, "D:": 500.0},
 "gpus": [{"index": 0, "name": "NVIDIA GeForce RTX 4070", "used_mb": 812, "total_mb": 12282, "util": 3}],
 "pause_trigger": {"active": false, "what": null, "since": null, "quiet_since": 1796990000.0},
 "jobs": [{"id": "L0040", "name": "render-intro", "state": "running", "attempt": 1, "pids": [5555, 5601],
           "measured_gb": 11.2, "peak_gb": 12.9, "started": 1796990000.0, "ended": null, "exit_code": null,
           "session_id": "c0ffee…", "log": "C:/Users/alice/AppData/Local/bouncer/node/logs/L0040-render-intro.jsonl",
           "reason": null, "limit_hit": null, "held_manual": false, "leftover_pids": [], "pause_kind": null}],
 "occupancy": {"slots": {"heavy": 1}, "worktrees_locked": ["D:/work/game"], "matched": [{"rule": 0, "name": "UnrealEditor.exe", "pid": 812}]},
 "claude_blocked_until": null,
 "codex": {"primary_pct": 12.0, "secondary_pct": 16.0, "resets_at": 1797010000, "read_at": 1796999900},
 "unmanaged_top": [{"name": "firefox", "gb": 3.2}],
 "broker_holds": {"manual": false, "reason": null},
 "meas": {"gpu_at": 1797000000.0, "codex_at": 1796999900.0, "occupancy_at": 1797000000.0, "gpu_err": null},
 "errors": ["L0039: stop failed: access denied"]}
```

- `mem.basis` is `commit` on Windows (`limit_gb` = commit limit, `used_gb` = committed) and `ram` elsewhere (`limit_gb`
  = total RAM, `used_gb` = total − available). The broker's capacity = `limit_gb − mem_reserve_gb`.
- `cpu.load` is the 1/5/15-minute load on POSIX. Windows reports `util_pct` instead. `psi` is Linux only.
- Job `state`: `starting`, `running`, `suspended`, `stopped` (resumable: pause escalation or a resumable stop),
  `exited` (with `exit_code`), `lost` (gone without an exit code, e.g. after a reboot), `launch_failed` (`reason`),
  `launch_deferred` (`reason`; a gate refused it, e.g. a codex limit).
- Rules: epoch reset of `acked_seq`, gaps in `seq`, unknown fields ignored, `node_alive: false` =
  down, clock-skew correction by the broker, idempotent commands, at most one stop resend a minute, `boot_time`
  null/0 = unknown, resumable stops, `attempt`, leftovers terminated through the container on stop and forget, a
  manual hold that blocks auto-resume after a pause trigger.

## Node daemon

`bouncer node serve` is resident (user service at logon, so jobs run in the user's desktop session with its GPU and
license access). It keeps everything under `<state>/node/`: `jobs/<id>.json` (atomic writes), `acked_seq`,
`broker_epoch`, `logs/`. It listens only on `paths.node_endpoint()` (unix socket 0600 / 127.0.0.1 + token). On start
it re-adopts every non-terminal job through its persisted container ref (cgroup path / Job Object name / pgid +
start time). It must never block its main loop on a slow probe: GPU (`nvidia-smi`), codex rollout reads and occupancy
scans run in worker threads with timeouts and publish their latest result.
