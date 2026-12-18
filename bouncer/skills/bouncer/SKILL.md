---
name: bouncer
description: Run heavy work (builds, test suites, renders, ffmpeg, model jobs, long scripts) on a machine shared with other agents or its owner through Bouncer, the compute broker. Covers reading status, choosing a kind, `bouncer run` versus `bouncer submit` + `bouncer wait`, why a job waits, pipelines, and what failed. Use before any cargo/cmake/ninja/make -j/gradle/go/ffmpeg/blender-style job, when the bouncer hook refused a command, or when a job is queued, held or failed. Not for light read-only commands, git or file edits, or for installing and configuring Bouncer (use bouncer-setup) or auditing it (use bouncer-ops).
---

# Route heavy work through Bouncer

Bouncer admits each heavy job against reserved memory, CPU, GPU and named slots, and queues the rest with a concrete reason. Going around it starves other agents and the person using the machine. Details of any command: `bouncer <cmd> --help`. Inside an MCP client the same things are the `bouncer_*` tools.

## 1. Look first

`bouncer status` (MCP: `bouncer_status`). Read: free memory per machine, `HOLD` lines, what is running (and whose), and the queue with each reason. If a job that does what you need is already running or queued, `bouncer wait <name>` for it. Do not start a duplicate.

## 2. Pick the form

| You need | Use |
|---|---|
| a command's result in this shell, on this machine | `bouncer run --kind build -- cargo build --locked` (foreground; output streams here; its exit code is the command's) |
| something long, unattended, or on another machine | `bouncer submit --machine auto --kind render-gpu --name render-intro --type shell --cwd . --script 'blender -b x.blend -a'`, then `bouncer wait render-intro` (exit 0 done, 1 failed, 2 timeout) |
| a pipeline | `--after <name>` on each stage, or `bouncer batch plan.json` to submit the whole DAG atomically |

`bouncer wait` blocks; if you have other work, run it in the background and check back. Foreground `bouncer run` is a shell command, not an MCP tool.

Choose the **kind** by what the job is (`build`, `build-light` for check/lint, `test`, `python`, `ffmpeg`, `render-gpu`, `ml-gpu`, `agent`, `script` are the defaults; the config may differ, `bouncer status` and `bouncer eta --kind K` show what exists). The kind supplies memory, CPU, priority and estimate. Override only what you know: `--mem 12`, `--cpu 8`, `--gpu any --vram 6`, `--slot heavy`, `--est 30`. `--mem-exact` for a known fixed size, `--mem-soft` when your number is a rough ceiling Bouncer may learn downward from.

**Name jobs consistently** (`--name api-build`, `hf-fit-H0`): Bouncer learns real peak memory and duration per name and command, so later runs reserve what they need, not a guess.

## 3. When it waits

A queued job is waiting for resources, not failing. Its reason names the shortfall and who holds it. Match the leading words:

| reason says | meaning, and what to do |
|---|---|
| `mem needs X, free after reservations Y (L00nn reserves Z)` | memory is reserved by another job. Wait, or run a lighter variant (`bouncer eta --mem …`). Do not inflate or lower your reservation to squeeze in. |
| `cpu needs …`, `slot heavy …`, `gpu …`, `worktree …`, `lane cap` | same idea for cores, a named slot, GPU/VRAM, a worktree another job uses, or the Claude/Codex lane limit |
| `on hold: …` / `paused: …` | a person put the machine on hold, or it paused for their game. **Only the human lifts it.** Say what is blocked and wait. |
| `waiting for <name> (state)` | your `--after` dependency is not done; look at that job |
| `fits now, but backfill would delay …` | a bigger job ahead is waiting for room; yours starts when it will not delay it |
| `disk …`, `memory pressure`, `unreachable`, `usage:` | free disk gate, memory pressure on the machine, node down, or a model usage limit; these clear by themselves |
| `not before …`, `no eligible machine (…)` | scheduled for later, or no machine can run the kind (read the list; fix the request or tell the human) |

`bouncer eta` (MCP `bouncer_eta`) says where and when a job would start. `bouncer prio REF 70` changes the priority of your own queued job.

## 4. Rules that keep it fair

- **Never lift a hold.** `bouncer release`, `bouncer hold`, editing the config to change limits: only if the human said so in words, in this conversation.
- **`BOUNCER_OK=1` is for tiny runs only** (seconds, little memory), never to skip a queue or because the hook refused a command. When the hook refuses, use the command it suggests.
- **Cancel only your own jobs** (`bouncer cancel REF`, plus `--stop` for a running one). Others' jobs are theirs, unless the human told you.
- Do not poll in a tight loop; `bouncer wait` wakes the moment the state changes. Inside a T3 Code thread a detached job wakes the thread with a one-line result when it ends, so you may end your turn after submitting.
- Use a worktree path that exists; Bouncer never creates one.

## 5. When something fails

Tell scheduling from the job itself. States `cancelled`, `expired`, `lost` are scheduling outcomes (not the command's result): resubmit if still needed. `failed` or a nonzero exit is the command: `bouncer show REF --log 60` for the tail, find the **first actionable error**, and decide whether it is a build/test failure (fix the code), a runtime failure, or a flake. Retry only after a relevant change or a confirmed transient failure (`--retries 1` only for known flakes). A queued job is not a pass, and a green build does not prove the app does what you meant. Report the job name, revision, first error and log path.

## Pipeline file

```json
{"leases": [
  {"name": "bake", "kind": "script", "launch": {"type": "shell", "script": "make bake", "cwd": "/work/scene"}},
  {"name": "render", "kind": "render-gpu", "after": ["bake"], "launch": {"type": "shell", "script": "blender -b scene.blend -a", "cwd": "/work/scene"}}
]}
```

Prerequisites inherit the priority of what waits on them, so a high-priority render pulls its bake forward.
