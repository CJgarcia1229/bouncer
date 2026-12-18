# Broker API (v1)

HTTP/1.1 with JSON bodies. Clients use `bouncer/client.py`, which knows the endpoint (`bouncer/paths.py`):

- POSIX: a unix socket (default `$XDG_RUNTIME_DIR/bouncer.sock`, mode 0600). No token.
- Windows (or `listen = "tcp:127.0.0.1:PORT"` anywhere): TCP on 127.0.0.1, header
  `Authorization: Bearer <token>`, where the token is read from `<state>/token` (created by the broker, readable only by
  the user). Requests without the right token get 401.

Every route lives under `/v1/`. Errors return `{"error": "<message>"}` with 400/401/404/409/500. Mutating requests
may carry `"actor"` (`cli`, `mcp`, `web`, `hook`, or free text). The broker writes it into the event log.

## Shapes

### Lease view

```json
{"id": "L0042", "name": "build-api", "owner": "api@t3:6f1c…", "t3_thread": "6f1c…", "actor": "cli",
 "machine": "workstation", "kind": "build", "prio": 50, "eff_prio": 53, "state": "queued",
 "res": {"mem_gb": 8, "cpu": 4, "cpu_min": 2, "gpu": null, "vram_gb": 0, "vram_share": 0, "slots": [],
         "worktree": null, "claude": 0, "codex": 0},
 "est_min": 15, "after": [], "created_at": 1797000000.0, "queued_at": 1797000000.0, "granted_at": null,
 "started_at": null, "ended_at": null, "exit_code": null, "reason": null,
 "wait_reason": "waiting: workstation mem needs 8.0 GB, free after reservations 3.2 GB (L0040 reserves 9.0)",
 "wait_cause": "mem", "eta": 1797000600.0, "peak_gb": null, "measured_gb": null, "log": null,
 "launch": {"type": "foreground", "cmd": ["cargo", "build"], "cwd": "/home/alice/src/api"},
 "session_id": null, "not_before": null, "give_up_at": null, "sig": "cargo:build", "mem_exact": false,
 "mem_soft": false, "retries_left": 0, "retry_count": 0, "gpu_assigned": null, "cpu_alloc": null,
 "waited_s": null, "notify": "none"}
```

`eta` is the scheduler's estimate of the start time for queued leases (null if unknown).

### Status (`GET /v1/status`)

```json
{"version": "0.1.0", "now": 1797000000.0, "timezone": "Europe/Berlin", "ver": 1234,
 "config_error": null, "tick_error": null,
 "machines": {
   "workstation": {
     "type": "local", "os": "linux", "reachable": true, "note": null,
     "mem": {"basis": "ram", "total_gb": 62.0, "used_gb": 21.3, "cap_gb": 54.0, "reserved_gb": 12.0,
             "unmanaged_gb": 14.1, "free_gb": 27.9},
     "cpu": {"count": 16, "cap": 12, "base": 12, "reserved": 6, "load": [3.1, 2.8, 2.5]},
     "gpus": [{"id": "gpu0", "name": "NVIDIA GeForce RTX 4070", "total_mb": 12282, "used_mb": 812, "util": 3,
               "holders": ["L0041"], "shared": false}],
     "slots": {"heavy": {"cap": 2, "used": 1, "holders": ["L0041"]}},
     "disks": {"/": 120.5}, "disk_gates": {"/": 20},
     "psi": {"some10": 0.0, "full10": 0.0},
     "holds": [{"kind": "manual", "reason": "recording a demo", "since": 1796999000.0}],
     "pause_trigger": {"active": false, "what": null, "since": null, "quiet_since": 1796990000.0},
     "holders": ["L0041"],
     "unmanaged_top": [{"name": "firefox", "gb": 3.2}],
     "link": {"mode": "local", "node_version": "0.1.0", "last_sync_at": 1797000000.0, "state_age_s": 0.4,
              "errors": []}
   }},
 "lanes": {"claude": {"cap": 1, "used": 0}, "codex": {"cap": 2, "used": 1}},
 "usage": {"claude_blocked_until": null, "claude_note": null,
           "codex": {"primary_pct": 12.0, "secondary_pct": 16.0, "resets_at": 1797010000}},
 "manual_holds": [{"machine": "workstation", "reason": "recording a demo", "pause": 1, "set_at": 1796999000.0}],
 "running": ["<lease view>"], "queue": ["<lease view, effective-priority order>"],
 "recent": ["<last 8 terminal lease views>"],
 "peaks": {"build": 7.4}}
```

`ver` increases on every state change. Pass it to `/v1/wait?ver=` to long-poll for the next change.

## Routes

| method + path | body / query | returns |
|---|---|---|
| GET `ping` | | `{"ok": true, "version"}` |
| GET `status` | | status |
| GET `lease` | `ref`, `n` (history events, 30), `log` (tail lines, 0) | `{"lease": view, "history": [event], "log_tail": [str] or null}` |
| GET `wait` | `ref`, `until` (`granted`/`done`), `timeout` (s, ≤ 55); or `ver` alone = wait for any change | `{"lease": view, "done": bool}` / `{"ver": n}` |
| GET `peaks` | | `{"peaks", "samples", "learned"}` (as the original) |
| GET `stats` | `hours` (1…2160, default 24) | `{"hours", "machines": {m: {...}}, "wait_causes": {...}}` |
| GET `events` | `n` (≤ 1000, default 100), `before` (event id), `lease`, `machine`, `kind`, `actor`, `q` (substring) | `{"events": [event], "next_before": id or null}` |
| GET `log` | `n` | `{"events": [event]}` (alias kept for the CLI) |
| GET `metrics` | `hours` (≤ 168, default 6), `machine` | `{"interval_s": 15, "samples": [sample]}` |
| GET `denials` | `n` (default 100) | `{"denials": [{"ts", "cmd", "rule", "cwd", "session"}]}` |
| GET `heartbeat` | `id`, `m` (measured GB), `wait` | heartbeat reply |
| GET `eta` | as the `submit` body, in the query as JSON `spec` | `{"machine", "eta", "fits_now", "reason", "candidates": {m: {...}}}` |
| POST `submit` | lease request (below) | `{"lease": view}` |
| POST `batch` | `{"leases": [request]}` | `{"leases": [view]}` |
| POST `cancel` | `ref`, `stop` | `{"lease": view}` |
| POST `prio` | `ref`, `prio` | `{"lease": view}` |
| POST `hold` | `machine`, `reason`, `pause` | `{"holds": [...]}` |
| POST `release` | `machine` | `{"holds": [...]}` |
| POST `heartbeat` | `id`, `measured_gb`, `peak_gb`, `ref` (platform container ref) | `{"state", "ctl": null or {"op": "stop"/"suspend"/"resume"/"cpu", "cpu": n}}` |
| POST `started` | `id`, `ref` | `{"lease": view}` |
| POST `finish` | `id`, `exit_code`, `peak_gb` | `{"lease": view}` |
| POST `reload` | | `{"ok": true, "config_error": null}` |

### Event

`{"id": 991, "ts": 1797000000.0, "lease": "L0042", "machine": "workstation", "kind": "grant", "actor": "broker",
"msg": "L0042 build-api granted on workstation (mem 8.0, cpu 4)"}`. Kinds include `submit`, `grant`, `start`, `done`,
`fail`, `cancel`, `stop`, `expire`, `lost`, `pause`, `resume`, `hold`, `release`, `prio`, `retry`, `node`, `error`,
`config`, `notify`.

### Sample (metrics)

`{"ts": 1797000000.0, "machine": "workstation", "mem_used_gb": 21.3, "mem_reserved_gb": 12.0, "mem_cap_gb": 54.0,
"cpu_load": 3.1, "cpu_reserved": 6, "gpu_util": [3], "vram_used_mb": [812], "running": 2, "queued": 1,
"reachable": true}`. The broker records one sample per machine every 15 s into the `samples` table and keeps 7 days.

### Lease request (`submit`)

```json
{"name": "render-intro", "owner": "...", "actor": "cli", "machine": "gpu-box" , "kind": "render-gpu",
 "prio": 60, "est_min": 20, "after": ["bake-intro"], "give_up_in_min": 120, "retries": 1, "idem": "uuid",
 "notify": "t3", "t3_thread": "...", "t3_cli": "/path/to/t3",
 "res": {"mem_gb": 6, "gpu": "any", "vram_gb": 6},
 "launch": {"type": "shell", "script": "blender -b scene.blend -a", "cwd": "/srv/scenes", "restartable": true}}
```

Omitted fields come from the kind. `machine` may be `auto` (placed by ETA among machines that can run the kind).
