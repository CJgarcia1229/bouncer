# Contributing to Bouncer

Thanks for helping. Bouncer is small on purpose: pure Python 3.11+ standard library, no runtime dependencies, the same code
on Linux, macOS and Windows.

## Set up

Clone this repository and run these commands from its root directory.

```sh
python -m unittest discover -s tests          # everything; no pytest, no install needed
python -m bouncer --help                      # run from the checkout
pip install -e .                              # optional: the `bouncer` command from your checkout
```

Run one module while iterating: `python -m unittest tests.test_hook`. Heavy compute is not needed for any test.

For dashboard changes, run `node scripts/web-smoke.mjs` with Node 22.4+ and Chromium. Set `CHROMIUM` and
`PYTHON` to override the executable names. The check uses synthetic data and a temporary browser profile.

## Layout

```
bouncer/cli.py                  the dispatcher: a SUBCOMMANDS table, modules imported lazily
bouncer/paths.py client.py util.py     where things live per OS, the HTTP client, small helpers
bouncer/config.py db.py sched.py broker.py api.py nodesync.py commands.py run.py daemon.py     the broker and its CLI
bouncer/platform/  node/        process containers per OS, the node runtime (executor, bridge, server)
bouncer/hook.py mcp.py setup/ skills/    agent integrations: hook, MCP server, init/service/integrate/doctor, skills
bouncer/web/                    the dashboard (vanilla JS, no build step)
docs/                           api.md, node-protocol.md, config.md, agents.md, install.md
examples/bouncer.toml           the annotated config reference
tests/                          unittest; fake_node.py stands in for a remote node
```

`sched.py` is pure (no clock, no I/O): admission, backfill, aging and DAG priority are testable with plain dicts. Keep it
that way.

## Rules

- **Standard library only.** Anything OS-specific is imported inside a guard so every module imports everywhere.
- **Tests never touch your real state.** Set `BOUNCER_HOME` and `BOUNCER_CONFIG` to a temp directory; for the setup
  commands also point `HOME`, `USERPROFILE`, `CLAUDE_CONFIG_DIR`, `CODEX_HOME` and `T3CODE_HOME` at temp directories. Tests
  that need another OS skip with `unittest.skipUnless`; the render functions in `setup/service.py` are pure for that
  reason.
- **Safety first.** Never suspend, stop or kill anything that is not a managed job; find a job's process tree through its
  container (cgroup, Job Object, process group), never by matching command lines. Jobs must outlive the node daemon and
  the broker. Never touch power state. The broker never listens on a network interface. Changes near these lines need a
  test that would fail without the change.
- **The hook must stay fast and light.** It imports only `bouncer.paths`, adds no parsing dependency and allows when in
  doubt. `tests/test_hook.py` has a table of command lines that must deny and must allow; add rows there.
- **Docs and code agree.** If `docs/api.md`, `docs/node-protocol.md` or `docs/config.md` and the code disagree, fix one of
  them in the same change. A new config key goes into `docs/config.md` and `examples/bouncer.toml`.
- **No personal data in the repository:** no user, host or project names, home paths, addresses or e-mail addresses, in
  code, comments, tests, docs or commit messages. Examples use `workstation`, `gpu-box`, `win-box`, `alice`. Run
  `scripts/privacy-scan.sh` before you push; extra private patterns can live in `~/.config/bouncer-privacy-extra.txt`.
- **Keep integrations reversible.** Anything `bouncer integrate` writes must be exactly removable by `--uninstall`, back up
  what it replaces, and never touch other tools' entries.

## Adding things

- **A subcommand:** add a row to `SUBCOMMANDS` in `bouncer/cli.py` (module, function taking `argv`, one-line help). The
  function returns an exit code.
- **A job kind default:** `examples/bouncer.toml`, `bouncer/config.py` defaults and `bouncer/setup/init.py` all list the
  default kinds; change them together.
- **A hook pattern:** add it to `DEFAULT_HEAVY` in `bouncer/hook.py`, to the `[hook]` table of `examples/bouncer.toml`
  (a test keeps them equal) and to the deny/allow tables in the tests.
- **A skill:** `bouncer/skills/<name>/SKILL.md` with `name` and a `description` that says when to use it and when not.
  `tests/test_setup_skills.py` checks that every command and flag it mentions exists.

## Pull requests

Small, focused changes with tests. Say what changed and why in the description, and what you ran. CI runs the suite on
Ubuntu, Windows and macOS with Python 3.11 and 3.13; a change that only passes on one OS is not done.

By contributing you agree that your work is released under the MIT license.
