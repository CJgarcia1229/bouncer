"""`bouncer integrate claude|codex|t3|all [--dry-run] [--uninstall] [--force]`

Wires Bouncer into the agents that run on this machine, and takes it out again:

  claude  the PreToolUse hook in ~/.claude/settings.json (merged, never replacing other hooks), the MCP server
          (`claude mcp add --scope user`, else ~/.claude.json), the skills in ~/.claude/skills
  codex   the MCP server in ~/.codex/config.toml, the skills in ~/.codex/skills, a rule in ~/.codex/AGENTS.md
  t3      the MCP server in T3 Code's settings.json, plus the Claude and Codex skills; explains thread attribution
          and wake-on-finish

Every file that changes is backed up first (<name>.bak-<timestamp>), written atomically, and tracked in an ownership
manifest (`<state>/integrations.json`) so `--uninstall` removes only what Bouncer installed and never overwrites or
deletes user-owned entries unless `--force` is passed. `--dry-run` prints unified diffs and changes nothing. Re-running
is a no-op. The paths follow HOME / USERPROFILE, CLAUDE_CONFIG_DIR, CODEX_HOME and T3CODE_HOME.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from datetime import datetime

from .. import __version__, paths

MARKER = ".bouncer-managed"               # in every skill directory we install
TOML_BEGIN = "# bouncer:begin (managed by `bouncer integrate codex`; remove with `bouncer integrate codex --uninstall`)"
TOML_END = "# bouncer:end"
MD_BEGIN = "<!-- bouncer -->"
MD_END = "<!-- /bouncer -->"
HOOK_TIMEOUT_S = 5

AGENTS_RULE = """\
## Bouncer: heavy work waits its turn

This machine shares compute between agents and its owner through Bouncer. Before a build, test run, render or model job:

- `bouncer status` shows free memory, what runs, the queue and any hold.
- A command you will wait for: `bouncer run --kind <kind> -- <cmd>`. Something long, or for another machine: `bouncer submit ...`, then `bouncer wait <name>`.
- A queued job is waiting for resources, not failing; its reason says what it needs. Do not work around the queue, and never lift a hold (`bouncer release`) unless the owner told you to in words.
- `BOUNCER_OK=1` as a command prefix is only for tiny runs.
- The `bouncer` skill has the details.
"""


class IntegrationError(Exception):
    pass


# ---- where things are --------------------------------------------------------------------------------------------------
class Ctx:
    def __init__(self, env=None):
        explicit = env is not None
        env = os.environ if env is None else env
        self.home = pathlib.Path(env.get("HOME") or env.get("USERPROFILE") or pathlib.Path.home())
        cc = env.get("CLAUDE_CONFIG_DIR")
        self.claude_dir = pathlib.Path(cc) if cc else self.home / ".claude"
        self.claude_json = (self.claude_dir / ".claude.json") if cc else self.home / ".claude.json"
        self.codex_dir = pathlib.Path(env.get("CODEX_HOME") or self.home / ".codex")
        self.t3_home = pathlib.Path(env.get("T3CODE_HOME") or self.home / ".t3")
        self.t3_settings = self.t3_home / "userdata" / "settings.json"
        if env.get("BOUNCER_HOME"):
            state = pathlib.Path(env["BOUNCER_HOME"]).expanduser()
        elif not explicit:
            state = paths.state_dir()
        elif paths.IS_WINDOWS:
            state = pathlib.Path(env.get("LOCALAPPDATA") or str(self.home / "AppData" / "Local")) / "bouncer"
        elif paths.IS_MACOS:
            state = self.home / "Library" / "Application Support" / "bouncer" / "state"
        else:
            state = pathlib.Path(env.get("XDG_STATE_HOME") or str(self.home / ".local" / "state")) / "bouncer"
        self.manifest_path = state / "integrations.json"

    @property
    def claude_settings(self):
        return self.claude_dir / "settings.json"

    @property
    def codex_config(self):
        return self.codex_dir / "config.toml"

    @property
    def codex_agents(self):
        return self.codex_dir / "AGENTS.md"


def script_dir():
    return os.path.dirname(os.path.abspath(sys.executable))


def _script(name):
    for n in (name, name + ".exe"):
        p = os.path.join(script_dir(), n)
        if os.path.isfile(p):
            return p
    return None


def mcp_command():
    """-> (command, args) that starts the MCP server: the installed `bouncer` script, else this interpreter with -m bouncer."""
    s = _script("bouncer")
    return (s, ["mcp"]) if s else (os.path.abspath(sys.executable), ["-m", "bouncer", "mcp"])


def hook_command():
    """The hook's command line as Claude Code runs it (one shell string)."""
    s = _script("bouncer-hook")
    argv = [s] if s else [os.path.abspath(sys.executable), "-m", "bouncer", "hook"]
    if paths.IS_WINDOWS:
        return subprocess.list2cmdline([a.replace("\\", "/") if " " not in a else a for a in argv])
    return " ".join(shlex.quote(a) for a in argv)


def _parse_hook_argv(command):
    if not isinstance(command, str) or not command.strip():
        return None
    s = command.strip()
    win_like = bool(re.match(r'^["\']?[A-Za-z]:\\', s)) or ("\\" in s and "'" not in s and not s.startswith("/"))
    try:
        toks = shlex.split(s, posix=not win_like)
    except ValueError:
        return None
    if win_like:
        toks = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ('"', "'") else t for t in toks]
    return toks


def is_our_hook(command):
    """True ONLY when `command` is an exact Bouncer hook invocation (never substring-matching unrelated tools)."""
    argv = _parse_hook_argv(command)
    if not argv:
        return False
    base = re.split(r"[\\/]", argv[0])[-1].lower()
    if base in ("bouncer-hook", "bouncer-hook.exe"):
        return len(argv) == 1
    if base in ("bouncer", "bouncer.exe"):
        return argv[1:] == ["hook"]
    if base.startswith("python") or base in ("py", "py.exe"):
        return argv[1:] in (["-m", "bouncer", "hook"], ["-m", "bouncer.hook"])
    return False


def _hook_binary_missing(command):
    argv = _parse_hook_argv(command)
    if not argv:
        return False
    exe = argv[0]
    if os.path.isabs(exe) or "/" in exe or "\\" in exe:
        return not os.path.exists(exe)
    return shutil.which(exe) is None


# ---- ownership manifest ------------------------------------------------------------------------------------------------
MANIFEST_SECTIONS = ("claude_hooks", "claude_mcp", "codex_mcp", "codex_agents", "t3_mcp", "skills")


def _path_key(path):
    return os.path.abspath(str(path))


class Manifest:
    """Ownership ledger stored in `<state>/integrations.json`."""

    def __init__(self, path):
        self.path = pathlib.Path(path)
        self.dirty = False
        self.data = {"version": 1, **{k: {} for k in MANIFEST_SECTIONS}}
        self._load()

    def _load(self):
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for k in MANIFEST_SECTIONS:
            v = raw.get(k)
            if isinstance(v, dict):
                self.data[k] = dict(v)

    def get(self, section, path):
        return self.data[section].get(_path_key(path))

    def set(self, section, path, value):
        key = _path_key(path)
        if self.data[section].get(key) != value:
            self.data[section][key] = value
            self.dirty = True

    def delete(self, section, path):
        key = _path_key(path)
        if key in self.data[section]:
            del self.data[section][key]
            self.dirty = True

    def save(self, dry_run=False):
        if dry_run or not self.dirty:
            return
        _check_not_symlink(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".bouncer-tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(self.data, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, self.path)
        self.dirty = False


# ---- backups and symlink protection ------------------------------------------------------------------------------------
def unique_backup_path(path):
    """Return a non-existent `<path>.bak-YYYYMMDD-HHMMSSffffff` (with -1, -2 suffix on collision)."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S%f")
    base = f"{path}.bak-{stamp}"
    cand = base
    i = 1
    while os.path.lexists(cand):
        cand = f"{base}-{i}"
        i += 1
    return cand


def _check_not_symlink(path):
    p = pathlib.Path(path)
    if os.path.islink(p):
        raise IntegrationError(
            f"{p} is a symlink (-> {os.readlink(p)}); refusing to replace it. "
            "Edit the target directly or replace the symlink with a regular file."
        )


# ---- applying changes --------------------------------------------------------------------------------------------------
class Changer:
    """Collects what happened; with dry_run it only prints diffs and commands."""

    def __init__(self, dry_run=False, out=None, force=False, manifest=None):
        self.dry = dry_run
        self.out = out or sys.stdout
        self.force = force
        self.manifest = manifest
        self.changed = 0
        self.conflicts = 0
        self.notes = []

    def say(self, msg):
        print(msg, file=self.out)

    def note(self, msg):
        self.notes.append(msg)

    def conflict(self, msg):
        self.conflicts += 1
        self.say(f"  ! {msg}")

    def backup(self, path):
        """Create a unique backup of an existing non-symlink file (skipped in dry-run). -> backup path or None."""
        path = pathlib.Path(path)
        _check_not_symlink(path)
        if not path.exists():
            return None
        if self.dry:
            return None
        bak = unique_backup_path(path)
        shutil.copy2(path, bak)
        return bak

    def edit_text(self, path, new, what):
        """Set the text of a file (new=None deletes it). Backs up first; writes atomically. -> True when it changed."""
        path = pathlib.Path(path)
        _check_not_symlink(path)
        old = _read(path)
        if new == old:
            self.say(f"  = {what}: already {'removed' if new is None else 'in place'} ({path})")
            return False
        self.changed += 1
        verb = "remove" if new is None else ("create" if old is None else "update")
        if self.dry:
            self.say(f"  ~ would {verb} {what}: {path}")
            diff = difflib.unified_diff((old or "").splitlines(True), (new or "").splitlines(True), f"a/{path.name}", f"b/{path.name}")
            self.say("".join("      " + ln if ln.endswith("\n") else "      " + ln + "\n" for ln in diff).rstrip("\n"))
            return True
        bak = None
        if old is not None:
            bak = unique_backup_path(path)
            shutil.copy2(path, bak)
        if new is None:
            path.unlink()
            self.say(f"  - removed {what}: {path}" + (f" (backup {os.path.basename(bak)})" if bak else ""))
            return True
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".bouncer-tmp")
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        if old is not None:
            try:
                shutil.copymode(path, tmp)
            except OSError:
                pass
        os.replace(tmp, path)
        self.say(f"  + {verb}d {what}: {path}" + ("" if bak is None else f" (backup {os.path.basename(bak)})"))
        return True

    def edit_json(self, path, mutate, what):
        """mutate(dict) -> True if it changed the dict. Preserves the file's indentation. A file that is not valid JSON
        is never touched."""
        path = pathlib.Path(path)
        _check_not_symlink(path)
        old = _read(path)
        try:
            data = json.loads(old) if old and old.strip() else {}
        except ValueError as e:
            raise IntegrationError(f"{path} is not valid JSON ({e}); fix it by hand, nothing was changed") from None
        if not isinstance(data, dict):
            raise IntegrationError(f"{path} is not a JSON object; nothing was changed")
        if not mutate(data):
            self.say(f"  = {what}: already as wanted ({path})")
            return False
        indent = _indent_of(old) if old else 2
        new = json.dumps(data, indent=indent, ensure_ascii=False) + ("\n" if (old is None or old.endswith("\n")) else "")
        if old and "\r\n" in old:
            new = new.replace("\n", "\r\n")                # keep a Windows file Windows-style
        return self.edit_text(path, new, what)

    def run(self, argv, what):
        if self.dry:
            self.say(f"  ~ would run: {' '.join(argv)}")
            self.changed += 1
            return 0
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as e:
            self.say(f"  ! {what}: {e}")
            return 127
        if r.returncode:
            self.say(f"  ! {what} failed: {(r.stderr or r.stdout).strip()[:300]}")
        else:
            self.say(f"  + {what}")
            self.changed += 1
        return r.returncode


def _read(path):
    """The file's text exactly as stored (no newline translation), or None when it does not exist."""
    try:
        return pathlib.Path(path).read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None


def _indent_of(text):
    m = re.search(r"\n( +|\t)\S", text or "")
    if not m:
        return None if text and "\n" not in text.strip() else 2
    return m.group(1) if m.group(1) == "\t" else len(m.group(1))


# ---- skills ------------------------------------------------------------------------------------------------------------
def bundled_skills():
    src = paths.skills_source_dir()
    if not src.is_dir():
        return []
    return sorted(d for d in src.iterdir() if (d / "SKILL.md").is_file())


def _skill_files(d):
    return sorted(p for p in d.rglob("*") if p.is_file() and not p.is_symlink() and "__pycache__" not in p.parts)


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _safe_rel(dest, rel):
    """Return dest / rel only when `rel` is a safe relative path staying strictly within `dest`."""
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        return None
    parts = pathlib.PurePosixPath(rel).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        return None
    return dest.joinpath(*parts)


def _read_skill_marker(dest):
    """-> set of tracked relative file paths from `.bouncer-managed` JSON, or None for legacy/missing marker."""
    marker = dest / MARKER
    if not marker.is_file() or marker.is_symlink():
        return None
    try:
        doc = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    files = doc.get("files") if isinstance(doc, dict) else None
    if isinstance(files, list) and all(isinstance(x, str) for x in files):
        return set(files)
    return None


def _tracked_skill_files(dest, want_files, manifest):
    rec = manifest.get("skills", dest) if manifest else None
    if isinstance(rec, dict) and isinstance(rec.get("files"), dict):
        return set(rec["files"].keys())
    from_marker = _read_skill_marker(dest)
    if from_marker is not None:
        return from_marker
    # Legacy plain-text marker: only claim files that match our bundled relative paths, never user-added files
    return {rel for rel in want_files if (dest / rel).is_file() and not (dest / rel).is_symlink()}


def _prune_empty_dirs(root):
    if not root.is_dir():
        return
    for cur, dirs, files in os.walk(root, topdown=False):
        p = pathlib.Path(cur)
        if p == root:
            continue
        try:
            p.rmdir()
        except OSError:
            pass


def install_skills(ch, dest_root, uninstall=False, label="skills"):
    dest_root = pathlib.Path(dest_root)
    names = [d.name for d in bundled_skills()]
    manifest = ch.manifest
    for d in bundled_skills():
        dest = dest_root / d.name
        if os.path.islink(dest):
            ch.conflict(f"skill {d.name}: {dest} is a symlink (-> {os.readlink(dest)}); left alone")
            continue
        want_files = {p.relative_to(d).as_posix(): p.read_bytes() for p in _skill_files(d)}
        marker_exists = (dest / MARKER).exists() and not os.path.islink(dest / MARKER)
        in_manifest = bool(manifest and manifest.get("skills", dest))
        managed = marker_exists or in_manifest
        if uninstall:
            if not dest.exists():
                ch.say(f"  = skill {d.name}: not installed")
                if manifest:
                    manifest.delete("skills", dest)
                continue
            if not managed:
                ch.say(f"  ! skill {d.name}: {dest} was not installed by Bouncer; left alone")
                continue
            tracked = _tracked_skill_files(dest, want_files, manifest)
            to_remove = sorted(tracked | {MARKER})
            if ch.dry:
                ch.say(f"  ~ would remove skill {d.name}: {dest} ({len(to_remove)} managed file(s))")
                ch.changed += 1
                continue
            for rel in to_remove:
                t = _safe_rel(dest, rel)
                if t is None or os.path.islink(t):
                    continue
                if t.is_file():
                    t.unlink()
            _prune_empty_dirs(dest)
            kept_user = False
            try:
                dest.rmdir()
            except OSError:
                kept_user = dest.exists()
            if manifest:
                manifest.delete("skills", dest)
            if kept_user:
                ch.say(f"  - removed Bouncer files from skill {d.name} (kept user files in {dest})")
            else:
                ch.say(f"  - removed skill {d.name}: {dest}")
            ch.changed += 1
            continue
        if dest.exists() and not managed:
            ch.say(f"  ! skill {d.name}: {dest} exists and is not Bouncer's; left alone (move it away to install ours)")
            continue
        marker_bytes = (json.dumps({"bouncer": __version__, "files": sorted(want_files)}, indent=2) + "\n").encode("utf-8")
        want = dict(want_files)
        want[MARKER] = marker_bytes
        tracked = _tracked_skill_files(dest, want_files, manifest) if dest.exists() else set()
        stale = sorted((tracked - set(want_files)) - {MARKER})
        symlink_bad = [rel for rel in list(want) + stale if (t := _safe_rel(dest, rel)) is not None and os.path.islink(t)]
        if symlink_bad:
            ch.conflict(f"skill {d.name}: refusing to overwrite symlink(s) in {dest}: {', '.join(symlink_bad)}")
            continue
        needs_write = any(not (dest / rel).is_file() or (dest / rel).read_bytes() != data for rel, data in want.items())
        needs_prune = any((t := _safe_rel(dest, rel)) is not None and t.is_file() for rel in stale)
        if not needs_write and not needs_prune:
            if manifest:
                manifest.set("skills", dest, {"files": {rel: _sha256(data) for rel, data in want_files.items()}})
            ch.say(f"  = skill {d.name}: up to date ({dest})")
            continue
        ch.changed += 1
        if ch.dry:
            verb = "update" if dest.exists() else "install"
            ch.say(f"  ~ would {verb} skill {d.name}: {dest} ({len(want_files)} file(s))")
            continue
        for rel in stale:
            t = _safe_rel(dest, rel)
            if t is not None and t.is_file() and not os.path.islink(t):
                t.unlink()
        _prune_empty_dirs(dest)
        for rel, data in want.items():
            t = _safe_rel(dest, rel)
            if t is None:
                continue
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_bytes(data)
        if manifest:
            manifest.set("skills", dest, {"files": {rel: _sha256(data) for rel, data in want_files.items()}})
        ch.say(f"  + installed skill {d.name}: {dest}")
    return names


def skills_installed(dest_root):
    """-> (installed names, missing names) of the bundled skills under dest_root."""
    have, missing = [], []
    for d in bundled_skills():
        (have if (pathlib.Path(dest_root) / d.name / MARKER).exists() else missing).append(d.name)
    return have, missing


# ---- Claude Code -------------------------------------------------------------------------------------------------------
def _hook_groups(settings):
    if not isinstance(settings, dict):
        return []
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return []
    pre = hooks.get("PreToolUse")
    return pre if isinstance(pre, list) else []


def claude_hook_state(settings, command):
    """-> "ours" (installed and current), "stale" (installed with another Bouncer command), or None"""
    state = None
    for g in _hook_groups(settings):
        if not isinstance(g, dict):
            continue
        items = g.get("hooks")
        if not isinstance(items, list):
            continue
        for h in items:
            if isinstance(h, dict) and is_our_hook(h.get("command")):
                if h.get("command") == command:
                    return "ours"
                state = "stale"
    return state


def _validate_claude_hooks_shape(settings, path=None):
    where = f"{path}: " if path else ""
    hooks = settings.get("hooks")
    if hooks is not None and not isinstance(hooks, dict):
        raise IntegrationError(f"{where}'hooks' is not an object; nothing was changed")
    if isinstance(hooks, dict):
        pre = hooks.get("PreToolUse")
        if pre is not None and not isinstance(pre, list):
            raise IntegrationError(f"{where}'hooks.PreToolUse' is not a list; nothing was changed")


def _hook_entry_matches_recorded(h, recorded):
    if not isinstance(h, dict) or not isinstance(recorded, dict):
        return False
    return h.get("type") == "command" and h.get("command") == recorded.get("command")


def _is_legacy_stale_hook(h):
    if not isinstance(h, dict):
        return False
    return (h.get("type") == "command" and h.get("timeout") == HOOK_TIMEOUT_S
            and is_our_hook(h.get("command")) and _hook_binary_missing(h.get("command")))


def merge_claude_hook(settings, command, recorded=None, force=False, conflicts=None):
    _validate_claude_hooks_shape(settings)
    hooks = settings.get("hooks")
    pre = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
    if isinstance(pre, list):
        # 1. Already installed with exact current command?
        for g in pre:
            if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
                continue
            for h in g["hooks"]:
                if isinstance(h, dict) and h.get("command") == command:
                    return False
        # 2. Recorded managed hook or legacy dead Bouncer hook?
        updated = False
        custom_bouncer = []
        for g in pre:
            if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
                continue
            for h in g["hooks"]:
                if not isinstance(h, dict):
                    continue
                if (recorded and _hook_entry_matches_recorded(h, recorded)) or (recorded is None and _is_legacy_stale_hook(h)):
                    h["command"] = command
                    updated = True
                elif is_our_hook(h.get("command")):
                    custom_bouncer.append(h)
        if updated:
            return True
        if custom_bouncer:
            if not force:
                if conflicts is not None:
                    conflicts.append(custom_bouncer[0].get("command"))
                return False
            for h in custom_bouncer:
                h["command"] = command
            return True
    hooks = settings.setdefault("hooks", {})
    pre = hooks.setdefault("PreToolUse", [])
    pre.append({"matcher": "Bash", "hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT_S}]})
    return True


def remove_claude_hook(settings, command=None, recorded=None, force=False, skipped=None):
    _validate_claude_hooks_shape(settings)
    changed = False
    hooks = settings.get("hooks")
    pre = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
    if not isinstance(pre, list):
        return False
    current_cmd = hook_command() if command is None else command

    def owned(h):
        if not isinstance(h, dict):
            return False
        cmd = h.get("command")
        if recorded and _hook_entry_matches_recorded(h, recorded):
            return True
        if h.get("type", "command") == "command" and cmd == current_cmd:
            return True
        if force and is_our_hook(cmd):
            return True
        if is_our_hook(cmd) and skipped is not None:
            skipped.append(cmd)
        return False

    for g in list(pre):
        if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
            continue
        keep = [h for h in g["hooks"] if not owned(h)]
        if len(keep) != len(g["hooks"]):
            changed = True
            g["hooks"] = keep
            if not keep:
                pre.remove(g)
    if changed:
        if not pre:
            del hooks["PreToolUse"]
        if not hooks:
            del settings["hooks"]
    return changed


def _claude_mcp_entry(cmd, args):
    return {"type": "stdio", "command": cmd, "args": list(args), "env": {}}


def _claude_mcp_matches(entry, cmd, args):
    if not isinstance(entry, dict):
        return False
    if entry.get("type", "stdio") != "stdio":
        return False
    if entry.get("command") != cmd:
        return False
    raw_args = entry.get("args")
    if raw_args is None:
        raw_args = []
    if not isinstance(raw_args, list) or raw_args != list(args):
        return False
    env = entry.get("env")
    if env is not None and env != {}:
        return False
    if set(entry) - {"type", "command", "args", "env"}:
        return False
    return True


def _is_stale_bouncer_claude_mcp(entry):
    if not isinstance(entry, dict):
        return False
    if entry.get("type", "stdio") != "stdio":
        return False
    env = entry.get("env")
    if env is not None and env != {}:
        return False
    if set(entry) - {"type", "command", "args", "env"}:
        return False
    cmd = entry.get("command")
    args = entry.get("args")
    if not isinstance(cmd, str) or not isinstance(args, list):
        return False
    base = re.split(r"[\\/]", cmd)[-1].lower()
    is_bouncer = ((base in ("bouncer", "bouncer.exe") and args == ["mcp"])
                  or ((base.startswith("python") or base in ("py", "py.exe")) and args == ["-m", "bouncer", "mcp"]))
    if not is_bouncer:
        return False
    if os.path.isabs(cmd) or "/" in cmd or "\\" in cmd:
        return not os.path.exists(cmd)
    return shutil.which(cmd) is None


def _claude_mcp_owned(entry, cmd, args, recorded):
    if _claude_mcp_matches(entry, cmd, args):
        return True
    if isinstance(recorded, dict) and isinstance(recorded.get("entry"), dict):
        re_entry = recorded["entry"]
        return _claude_mcp_matches(entry, re_entry.get("command"), re_entry.get("args") or [])
    return False


def _read_claude_mcp_entry(ctx):
    """-> (entry_or_None, exists_file); raises IntegrationError if file is corrupt JSON / invalid shape."""
    old = _read(ctx.claude_json)
    if old is None or not old.strip():
        return None, old is not None
    try:
        d = json.loads(old)
    except ValueError as e:
        raise IntegrationError(f"{ctx.claude_json} is not valid JSON ({e}); fix it by hand, nothing was changed") from None
    if not isinstance(d, dict):
        raise IntegrationError(f"{ctx.claude_json} is not a JSON object; nothing was changed")
    servers = d.get("mcpServers")
    if servers is None:
        return None, True
    if not isinstance(servers, dict):
        raise IntegrationError(f"{ctx.claude_json}: mcpServers is not an object; nothing was changed")
    return servers.get("bouncer"), True


def claude_mcp_state(ctx):
    """-> "ours" / "stale" / None, read from the user-scope config (read-only)."""
    state, _err = _inspect_claude_json(ctx)
    return state if state in ("ours", "stale") else None


def integrate_claude(ctx, ch, uninstall=False, skills=True):
    ch.say("Claude Code:")
    cmd, args = mcp_command()
    hook = hook_command()
    manifest = ch.manifest
    rec_hook = manifest.get("claude_hooks", ctx.claude_settings) if manifest else None
    hook_conflicts = []
    hook_skipped = []
    if uninstall:
        changed_hook = ch.edit_json(
            ctx.claude_settings,
            lambda d: remove_claude_hook(d, command=hook, recorded=rec_hook, force=ch.force, skipped=hook_skipped),
            "hook",
        )
        if hook_skipped:
            ch.conflict(f"hook in {ctx.claude_settings} ({hook_skipped[0]}) was not installed by Bouncer; left alone (use --force to remove it)")
        elif manifest and (changed_hook or rec_hook):
            manifest.delete("claude_hooks", ctx.claude_settings)
    else:
        ch.edit_json(
            ctx.claude_settings,
            lambda d: merge_claude_hook(d, hook, recorded=rec_hook, force=ch.force, conflicts=hook_conflicts),
            "hook (PreToolUse, Bash)",
        )
        if hook_conflicts:
            ch.conflict(f"hook in {ctx.claude_settings} ({hook_conflicts[0]}) is not managed by Bouncer; left alone (use --force to replace it)")
        elif manifest:
            manifest.set("claude_hooks", ctx.claude_settings, {"matcher": "Bash", "command": hook, "timeout": HOOK_TIMEOUT_S})

    cli = shutil.which("claude")
    rec_mcp = manifest.get("claude_mcp", ctx.claude_json) if manifest else None
    want_mcp = _claude_mcp_entry(cmd, args)
    try:
        existing, _file_exists = _read_claude_mcp_entry(ctx)
    except IntegrationError as e:
        ch.conflict(str(e))
        if not uninstall:
            ch.note(f"register the MCP server by hand: claude mcp add --scope user bouncer -- {cmd} {' '.join(args)}")
        existing = _UNREADABLE

    if existing is not _UNREADABLE:
        if uninstall:
            if existing is None:
                ch.say("  = MCP server: not registered")
                if manifest:
                    manifest.delete("claude_mcp", ctx.claude_json)
            elif not _claude_mcp_owned(existing, cmd, args, rec_mcp) and not ch.force:
                ch.conflict(f"MCP server: 'bouncer' in {ctx.claude_json} was not installed by Bouncer (or was modified); "
                            "left alone (use --force to remove it with a backup)")
            elif cli:
                if ch.force and ctx.claude_json.exists():
                    ch.backup(ctx.claude_json)
                rc = ch.run([cli, "mcp", "remove", "--scope", "user", "bouncer"], "removed the MCP server")
                if rc == 0 and manifest:
                    manifest.delete("claude_mcp", ctx.claude_json)
            else:
                def rm_mcp(d):
                    servers = d.get("mcpServers")
                    if not isinstance(servers, dict) or "bouncer" not in servers:
                        return False
                    del servers["bouncer"]
                    return True
                ch.edit_json(ctx.claude_json, rm_mcp, "MCP server")
                if manifest:
                    manifest.delete("claude_mcp", ctx.claude_json)
        elif existing is not None and _claude_mcp_matches(existing, cmd, args):
            ch.say("  = MCP server: already registered")
            if manifest:
                manifest.set("claude_mcp", ctx.claude_json, {"entry": want_mcp, "via_cli": bool(rec_mcp and rec_mcp.get("via_cli"))})
        elif existing is not None and not _claude_mcp_owned(existing, cmd, args, rec_mcp) and not (rec_mcp is None and _is_stale_bouncer_claude_mcp(existing)) and not ch.force:
            ch.conflict(f"MCP server: 'bouncer' already exists in {ctx.claude_json} and is not managed by Bouncer (or was modified); "
                        "left alone (use --force to replace it with a backup)")
        elif cli:
            if existing is not None:
                if ch.force and ctx.claude_json.exists():
                    ch.backup(ctx.claude_json)
                ch.run([cli, "mcp", "remove", "--scope", "user", "bouncer"], "dropped the outdated MCP registration")
            rc = ch.run([cli, "mcp", "add", "--scope", "user", "bouncer", "--", cmd, *args], "registered the MCP server (user scope)")
            if rc == 0 and manifest:
                manifest.set("claude_mcp", ctx.claude_json, {"entry": want_mcp, "via_cli": True})
            if rc and not ch.dry:
                ch.note(f"register the MCP server by hand: claude mcp add --scope user bouncer -- {cmd} {' '.join(args)}")
        else:
            def add(d):
                servers = d.setdefault("mcpServers", {})
                if not isinstance(servers, dict):
                    raise IntegrationError(f"{ctx.claude_json}: mcpServers is not an object; nothing was changed")
                if servers.get("bouncer") == want_mcp:
                    return False
                servers["bouncer"] = want_mcp
                return True
            try:
                ch.edit_json(ctx.claude_json, add, "MCP server (the `claude` CLI is not on PATH, edited the user config directly)")
                if manifest:
                    manifest.set("claude_mcp", ctx.claude_json, {"entry": want_mcp, "via_cli": False})
                ch.note("a running Claude Code may rewrite ~/.claude.json and drop the entry; if `claude mcp list` does not show "
                        f"bouncer, run: claude mcp add --scope user bouncer -- {cmd} {' '.join(args)}")
            except IntegrationError as e:
                ch.conflict(str(e))
                ch.note(f"register the MCP server by hand: claude mcp add --scope user bouncer -- {cmd} {' '.join(args)}")
    if skills:
        install_skills(ch, ctx.claude_dir / "skills", uninstall)
    if not uninstall:
        ch.note("restart Claude Code (or start a new session) to load the hook and the MCP server")


_UNREADABLE = object()


# ---- Codex -------------------------------------------------------------------------------------------------------------
def _toml_str(s):
    return json.dumps(s, ensure_ascii=False)             # a JSON string is a valid TOML basic string


def codex_block(cmd, args):
    return (f"{TOML_BEGIN}\n[mcp_servers.bouncer]\ncommand = {_toml_str(cmd)}\n"
            f"args = [{', '.join(_toml_str(a) for a in args)}]\n{TOML_END}\n")


def _nl(text):
    return "\r\n" if "\r\n" in text else "\n"


def _toml_comment_lines(text):
    """Return [(line_start, line_end, comment_text), ...] for standalone `# ...` comments strictly outside TOML strings."""
    out = []
    i, n = 0, len(text)
    state = None
    line_start = 0
    only_ws = True
    while i < n:
        c = text[i]
        if state is None:
            if c == "\n":
                line_start = i + 1
                only_ws = True
                i += 1
            elif c in " \t\r":
                i += 1
            elif c == "#":
                nl = text.find("\n", i)
                end = n if nl < 0 else nl + 1
                if only_ws:
                    out.append((line_start, end, text[i:end].rstrip("\r\n")))
                line_start = end
                only_ws = True
                i = end
            elif text.startswith('"""', i):
                state = '"""'
                only_ws = False
                i += 3
            elif text.startswith("'''", i):
                state = "'''"
                only_ws = False
                i += 3
            elif c == '"':
                state = '"'
                only_ws = False
                i += 1
            elif c == "'":
                state = "'"
                only_ws = False
                i += 1
            else:
                only_ws = False
                i += 1
        elif state == '"':
            if c == "\\":
                i += 2
            elif c == '"':
                state = None
                i += 1
            elif c == "\n":
                state = None
                line_start = i + 1
                only_ws = True
                i += 1
            else:
                i += 1
        elif state == "'":
            if c == "'":
                state = None
                i += 1
            elif c == "\n":
                state = None
                line_start = i + 1
                only_ws = True
                i += 1
            else:
                i += 1
        elif state == '"""':
            if c == "\\":
                if i + 1 < n and text[i + 1] in " \t\r\n":
                    j = i + 1
                    while j < n and text[j] in " \t\r":
                        j += 1
                    if j < n and text[j] == "\n":
                        line_start = j + 1
                        only_ws = False
                        i = j + 1
                    else:
                        i += 2
                else:
                    i += 2
            elif text.startswith('"""', i):
                k = i
                while k < n and text[k] == '"':
                    k += 1
                state = None
                i = min(k, i + 5)
            elif c == "\n":
                line_start = i + 1
                only_ws = False
                i += 1
            else:
                i += 1
        elif state == "'''":
            if text.startswith("'''", i):
                k = i
                while k < n and text[k] == "'":
                    k += 1
                state = None
                i = min(k, i + 5)
            elif c == "\n":
                line_start = i + 1
                only_ws = False
                i += 1
            else:
                i += 1
    return out


def _find_toml_block_span(text, begin=TOML_BEGIN, end=TOML_END):
    """Structurally locate the Bouncer-managed TOML comment block strictly outside TOML strings.
    -> (start, stop) offsets including one preceding separator line if present, or None."""
    comments = _toml_comment_lines(text)
    begins = [(s, e) for s, e, txt in comments if txt == begin]
    ends = [(s, e) for s, e, txt in comments if txt == end]
    if not begins and not ends:
        return None
    if len(begins) != 1 or len(ends) != 1 or ends[0][0] < begins[0][1]:
        raise IntegrationError(f"found mismatched {begin!r} / {end!r} markers; edit the file by hand")
    start, stop = begins[0][0], ends[0][1]
    nl = _nl(text)
    n = len(nl)
    if start >= n and text[start - n:start] == nl and (start == n or text[start - 2 * n:start - n] == nl):
        start -= n
    return start, stop


def _block_span(text, begin, end):
    """-> (start, stop) offsets of the managed block including its end line and the one blank line we put before it, or None"""
    b = text.find(begin)
    if b < 0:
        return None
    e = text.find(end, b)
    if e < 0:
        raise IntegrationError(f"found {begin!r} without {end!r}; edit the file by hand")
    stop = text.find("\n", e)
    stop = len(text) if stop < 0 else stop + 1
    start, nl = b, _nl(text)
    n = len(nl)
    if start >= n and text[start - n:start] == nl and (start == n or text[start - 2 * n:start - n] == nl):
        start -= n                                       # the separator line we added
    return start, stop


def _apply_span(text, block, span):
    nl = _nl(text)
    if nl != "\n":
        block = block.replace("\n", nl)
    if span:
        cur = text[span[0]:span[1]]
        want = (nl if cur.startswith(nl) else "") + block
        return text if cur == want else text[:span[0]] + want + text[span[1]:]
    if text and not text.endswith("\n"):
        text += nl
    return text + (nl if text else "") + block


def append_block(text, block, begin, end):
    span = _find_toml_block_span(text, begin, end) if begin == TOML_BEGIN else _block_span(text, begin, end)
    return _apply_span(text, block, span)


def remove_block(text, begin, end):
    span = _find_toml_block_span(text, begin, end) if begin == TOML_BEGIN else _block_span(text, begin, end)
    return text if not span else text[:span[0]] + text[span[1]:]


def _verify_codex_span_contents(snippet, cfg):
    try:
        doc = tomllib.loads(snippet)
    except ValueError as e:
        raise IntegrationError(f"{cfg}: managed block is not valid TOML ({e}); edit the file by hand") from None
    servers = doc.get("mcp_servers")
    if set(doc) - {"mcp_servers"} or not isinstance(servers, dict) or set(servers) != {"bouncer"}:
        raise IntegrationError(f"{cfg}: managed block contains entries other than [mcp_servers.bouncer]; edit the file by hand")
    return servers["bouncer"]


def codex_mcp_state(ctx):
    """-> "ours" (our managed block), "user" (a bouncer entry the user wrote), or None"""
    state, _err = _inspect_codex_config(ctx)
    return state if state in ("ours", "user") else None


def integrate_codex(ctx, ch, uninstall=False, skills=True):
    ch.say("Codex:")
    cmd, args = mcp_command()
    cfg = ctx.codex_config
    manifest = ch.manifest
    _check_not_symlink(cfg)
    text = _read(cfg) or ""
    want_block = codex_block(cmd, args)
    if text.strip():
        try:
            orig_doc = tomllib.loads(text)
        except ValueError as e:
            raise IntegrationError(f"{cfg} is not valid TOML ({e}); fix it by hand, nothing was changed") from None
    else:
        orig_doc = {}
    servers = orig_doc.get("mcp_servers")
    if servers is not None and not isinstance(servers, dict):
        raise IntegrationError(f"{cfg}: mcp_servers is not a table; nothing was changed")
    has_bouncer = isinstance(servers, dict) and "bouncer" in servers
    span = _find_toml_block_span(text, TOML_BEGIN, TOML_END)
    rec_codex = manifest.get("codex_mcp", cfg) if manifest else None

    if uninstall:
        if span is None:
            ch.say("  = MCP server: not registered by Bouncer" + (" (a [mcp_servers.bouncer] you wrote is left alone)" if has_bouncer else ""))
            if manifest:
                manifest.delete("codex_mcp", cfg)
        else:
            snippet = text[span[0]:span[1]]
            _verify_codex_span_contents(snippet, cfg)
            norm_snippet = snippet.replace("\r\n", "\n").lstrip("\n")
            block_modified = (rec_codex is not None and norm_snippet != rec_codex.get("block") and norm_snippet != want_block)
            if block_modified and not ch.force:
                ch.conflict(f"MCP server: managed block in {cfg} was modified; left alone (use --force to remove it with a backup)")
            else:
                left = text[:span[0]] + text[span[1]:]
                if left.strip():
                    try:
                        tomllib.loads(left)
                    except ValueError as e:
                        raise IntegrationError(f"{cfg} would not be valid TOML after removal ({e}); edit it by hand") from None
                ch.edit_text(cfg, left if left.strip() else None, "MCP server")
                if manifest:
                    manifest.delete("codex_mcp", cfg)
    elif span is None and has_bouncer:
        ch.conflict(f"MCP server: [mcp_servers.bouncer] already exists in {cfg} (yours; left alone)")
    else:
        block_modified = False
        if span is not None:
            snippet = text[span[0]:span[1]]
            _verify_codex_span_contents(snippet, cfg)
            norm_snippet = snippet.replace("\r\n", "\n").lstrip("\n")
            block_modified = (rec_codex is not None and norm_snippet != rec_codex.get("block") and norm_snippet != want_block)
        if block_modified and not ch.force:
            ch.conflict(f"MCP server: managed block in {cfg} was modified; left alone (use --force to replace it with a backup)")
        else:
            new = _apply_span(text, want_block, span)
            try:
                tomllib.loads(new)
            except ValueError as e:
                raise IntegrationError(f"{cfg} would not be valid TOML after the edit ({e}); fix the file by hand and retry") from None
            ch.edit_text(cfg, new, "MCP server")
            if manifest:
                manifest.set("codex_mcp", cfg, {"command": cmd, "args": list(args), "block": want_block})

    ag = ctx.codex_agents
    _check_not_symlink(ag)
    atext = _read(ag) or ""
    block = f"{MD_BEGIN}\n{AGENTS_RULE}{MD_END}\n"
    if uninstall:
        if MD_BEGIN not in atext:
            ch.say("  = AGENTS.md rule: not present")
            if manifest:
                manifest.delete("codex_agents", ag)
        else:
            left = remove_block(atext, MD_BEGIN, MD_END)
            ch.edit_text(ag, left if left.strip() else None, "AGENTS.md rule")
            if manifest:
                manifest.delete("codex_agents", ag)
    else:
        ch.edit_text(ag, append_block(atext, block, MD_BEGIN, MD_END), "AGENTS.md rule")
        if manifest:
            manifest.set("codex_agents", ag, {"block": block})
    if skills:
        install_skills(ch, ctx.codex_dir / "skills", uninstall)
    if not uninstall:
        ch.note("restart Codex to load the MCP server (`codex mcp list` shows it)")


# ---- T3 Code -----------------------------------------------------------------------------------------------------------
def t3_entry(cmd, args):
    return {"enabled": True, "transport": {"type": "stdio", "command": cmd, "args": list(args), "env": []}}


def _t3_matches(entry, expected):
    if not isinstance(entry, dict) or not isinstance(expected, dict):
        return False
    if set(entry) != {"enabled", "transport"}:
        return False
    if not isinstance(entry.get("enabled"), bool):
        return False
    return entry.get("transport") == expected.get("transport")


def _t3_owned(entry, want, recorded):
    if _t3_matches(entry, want):
        return True
    if isinstance(recorded, dict) and _t3_matches(entry, recorded.get("entry")):
        return True
    return False


def t3_mcp_state(ctx):
    state, _err = _inspect_t3_settings(ctx)
    return state if state in ("ours", "stale") else None


def integrate_t3(ctx, ch, uninstall=False, skills=True):
    ch.say("T3 Code:")
    cmd, args = mcp_command()
    want = t3_entry(cmd, args)
    manifest = ch.manifest
    rec_t3 = manifest.get("t3_mcp", ctx.t3_settings) if manifest else None
    t3_conflict = []
    t3_manifest_action = [None]       # ("set", entry) or ("delete", None)

    def add(d):
        servers = d.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise IntegrationError(f"{ctx.t3_settings}: mcpServers is not an object; nothing was changed")
        old = servers.get("bouncer")
        if old is None:
            servers["bouncer"] = want
            t3_manifest_action[0] = ("set", {"entry": want})
            return True
        if old == want:
            t3_manifest_action[0] = ("set", {"entry": want})
            return False
        if _t3_matches(old, want) and old.get("enabled") is False:
            t3_manifest_action[0] = ("set", {"entry": want})
            return False                                  # the user switched Bouncer's own entry off in T3; respect that
        if rec_t3 and _t3_matches(old, rec_t3.get("entry")):
            updated = dict(want, enabled=old["enabled"])
            servers["bouncer"] = updated
            t3_manifest_action[0] = ("set", {"entry": want})
            return True
        if not ch.force:
            t3_conflict.append(f"MCP server: 'bouncer' already exists in {ctx.t3_settings} and is not managed by Bouncer "
                               "(or was modified); left alone (use --force to replace it with a backup)")
            return False
        servers["bouncer"] = want
        t3_manifest_action[0] = ("set", {"entry": want})
        return True

    def remove(d):
        servers = d.get("mcpServers")
        if servers is not None and not isinstance(servers, dict):
            raise IntegrationError(f"{ctx.t3_settings}: mcpServers is not an object; nothing was changed")
        if not isinstance(servers, dict) or "bouncer" not in servers:
            t3_manifest_action[0] = ("delete", None)
            return False
        old = servers["bouncer"]
        if not _t3_owned(old, want, rec_t3) and not ch.force:
            t3_conflict.append(f"MCP server: 'bouncer' in {ctx.t3_settings} was not installed by Bouncer (or was modified); "
                               "left alone (use --force to remove it with a backup)")
            return False
        del servers["bouncer"]
        if not servers:
            del d["mcpServers"]
        t3_manifest_action[0] = ("delete", None)
        return True

    ch.edit_json(ctx.t3_settings, remove if uninstall else add, "MCP server in T3 Code's settings")
    if t3_conflict:
        ch.conflict(t3_conflict[0])
    elif manifest and t3_manifest_action[0] is not None:
        act, payload = t3_manifest_action[0]
        if act == "set":
            manifest.set("t3_mcp", ctx.t3_settings, payload)
        else:
            manifest.delete("t3_mcp", ctx.t3_settings)
    if skills:
        install_skills(ch, ctx.claude_dir / "skills", uninstall)
        install_skills(ch, ctx.codex_dir / "skills", uninstall)
    if not uninstall:
        ch.note("a running T3 Code reads its settings at start: restart it (or its server) to see the `bouncer` MCP server. "
                "From inside a T3 thread an agent can also register it without a restart with T3's own MCP-server tool "
                f"(t3_mcp_server_update: stdio, command {cmd}, args {json.dumps(args)}).")
        ch.note("thread attribution is automatic: jobs submitted from a T3 thread get owner '<project>@t3:<thread id>' and, "
                "with [integrations.t3] notify = true (the default), the thread is woken with a one-line result when the "
                "job ends. T3Code's own `t3` CLI is found through $T3CODE_CLI_PATH, [integrations.t3] cli, or PATH.")


# ---- safe config inspection for `bouncer doctor` -----------------------------------------------------------------------
def _load_json_object(path):
    """-> (dict_or_None, error_msg_or_None). Never raises."""
    p = pathlib.Path(path)
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except OSError as e:
        return None, f"{p}: cannot read ({e})"
    if not raw.strip():
        return {}, None
    try:
        doc = json.loads(raw)
    except ValueError as e:
        return None, f"{p}: invalid JSON ({e})"
    if not isinstance(doc, dict):
        return None, f"{p}: expected a JSON object, got {type(doc).__name__}"
    return doc, None


def _inspect_claude_settings(ctx):
    doc, err = _load_json_object(ctx.claude_settings)
    if err:
        return "error", err
    if doc is None:
        return None, None
    hooks = doc.get("hooks")
    if hooks is not None:
        if not isinstance(hooks, dict):
            return "error", f"{ctx.claude_settings}: 'hooks' must be an object, got {type(hooks).__name__}"
        pre = hooks.get("PreToolUse")
        if pre is not None:
            if not isinstance(pre, list):
                return "error", f"{ctx.claude_settings}: 'hooks.PreToolUse' must be a list, got {type(pre).__name__}"
            for g in pre:
                if not isinstance(g, dict):
                    return "error", f"{ctx.claude_settings}: entries in 'hooks.PreToolUse' must be objects"
                items = g.get("hooks")
                if items is not None and not isinstance(items, list):
                    return "error", f"{ctx.claude_settings}: 'hooks.PreToolUse[].hooks' must be a list"
    return claude_hook_state(doc, hook_command()), None


def _inspect_claude_json(ctx):
    doc, err = _load_json_object(ctx.claude_json)
    if err:
        return "error", err
    if doc is None:
        return None, None
    servers = doc.get("mcpServers")
    if servers is None:
        return None, None
    if not isinstance(servers, dict):
        return "error", f"{ctx.claude_json}: 'mcpServers' must be an object, got {type(servers).__name__}"
    e = servers.get("bouncer")
    if e is None:
        return None, None
    if not isinstance(e, dict):
        return "error", f"{ctx.claude_json}: 'mcpServers.bouncer' must be an object, got {type(e).__name__}"
    raw_args = e.get("args")
    if raw_args is not None and not isinstance(raw_args, list):
        return "error", f"{ctx.claude_json}: 'mcpServers.bouncer.args' must be a list, got {type(raw_args).__name__}"
    cmd, args = mcp_command()
    return ("ours" if (e.get("command") == cmd and list(raw_args or []) == args) else "stale"), None


def _inspect_codex_config(ctx):
    p = ctx.codex_config
    try:
        text = _read(p)
    except OSError as e:
        return "error", f"{p}: cannot read ({e})"
    if text is None:
        return None, None
    try:
        doc = tomllib.loads(text)
    except ValueError as e:
        return "error", f"{p}: invalid TOML ({e})"
    servers = doc.get("mcp_servers")
    if servers is not None and not isinstance(servers, dict):
        return "error", f"{p}: 'mcp_servers' must be a table, got {type(servers).__name__}"
    has = isinstance(servers, dict) and "bouncer" in servers
    try:
        span = _find_toml_block_span(text, TOML_BEGIN, TOML_END)
    except IntegrationError as e:
        return "error", f"{p}: {e}"
    if span is not None:
        return "ours", None
    return ("user" if has else None), None


def _inspect_t3_settings(ctx):
    doc, err = _load_json_object(ctx.t3_settings)
    if err:
        return "error", err
    if doc is None:
        return None, None
    servers = doc.get("mcpServers")
    if servers is None:
        return None, None
    if not isinstance(servers, dict):
        return "error", f"{ctx.t3_settings}: 'mcpServers' must be an object, got {type(servers).__name__}"
    e = servers.get("bouncer")
    if e is None:
        return None, None
    if not isinstance(e, dict):
        return "error", f"{ctx.t3_settings}: 'mcpServers.bouncer' must be an object, got {type(e).__name__}"
    t = e.get("transport")
    if t is not None and not isinstance(t, dict):
        return "error", f"{ctx.t3_settings}: 'mcpServers.bouncer.transport' must be an object, got {type(t).__name__}"
    t = t or {}
    raw_args = t.get("args")
    if raw_args is not None and not isinstance(raw_args, list):
        return "error", f"{ctx.t3_settings}: 'mcpServers.bouncer.transport.args' must be a list, got {type(raw_args).__name__}"
    cmd, args = mcp_command()
    return ("ours" if (t.get("command") == cmd and list(raw_args or []) == args and e.get("enabled", True)) else "stale"), None


# ---- status for `bouncer doctor` ----------------------------------------------------------------------------------------
def status(ctx=None):
    """-> {"claude_hook", "claude_mcp", "codex_mcp", "t3_mcp", "claude_skills", "codex_skills", "errors"}:
    each state is "ok"/"stale"/"error"/None (skills: (have, missing))."""
    ctx = ctx or Ctx()
    ok = {"ours": "ok", "stale": "stale", "user": "ok", "error": "error", None: None}
    errors = {}
    ch_st, ch_err = _inspect_claude_settings(ctx)
    cm_st, cm_err = _inspect_claude_json(ctx)
    cx_st, cx_err = _inspect_codex_config(ctx)
    t3_st, t3_err = _inspect_t3_settings(ctx)
    for k, err in (("claude_hook", ch_err), ("claude_mcp", cm_err), ("codex_mcp", cx_err), ("t3_mcp", t3_err)):
        if err:
            errors[k] = err
    return {"claude_hook": ok[ch_st], "claude_mcp": ok[cm_st], "codex_mcp": ok[cx_st],
            "t3_mcp": ok[t3_st], "claude_skills": skills_installed(ctx.claude_dir / "skills"),
            "codex_skills": skills_installed(ctx.codex_dir / "skills"), "errors": errors}


# ---- CLI ---------------------------------------------------------------------------------------------------------------
TARGETS = {"claude": integrate_claude, "codex": integrate_codex, "t3": integrate_t3}


def present(ctx, target):
    """Is the app there at all? (`all` skips the ones that are not)."""
    if target == "claude":
        return ctx.claude_dir.exists() or ctx.claude_json.exists() or bool(shutil.which("claude"))
    if target == "codex":
        return ctx.codex_dir.exists() or bool(shutil.which("codex"))
    return ctx.t3_home.exists() or ctx.t3_settings.exists()


def main(argv=None, ctx=None, out=None):
    ap = argparse.ArgumentParser(prog="bouncer integrate", description="Wire Bouncer into Claude Code, Codex and T3 Code.")
    ap.add_argument("target", choices=["claude", "codex", "t3", "all"])
    ap.add_argument("--dry-run", action="store_true", help="show what would change (diffs) and change nothing")
    ap.add_argument("--uninstall", action="store_true", help="remove what `integrate` added")
    ap.add_argument("--force", action="store_true", help="replace or remove conflicting unmanaged entries (a backup is kept)")
    ap.add_argument("--no-skills", action="store_true", help="do not install or remove the skills")
    a = ap.parse_args(argv)
    ctx = ctx or Ctx()
    manifest = Manifest(ctx.manifest_path)
    ch = Changer(a.dry_run, out, force=a.force, manifest=manifest)
    names = list(TARGETS) if a.target == "all" else [a.target]
    rc = 0
    for n in names:
        if a.target == "all" and not present(ctx, n):
            ch.say(f"{n}: not found on this machine, skipped")
            continue
        try:
            TARGETS[n](ctx, ch, a.uninstall, not a.no_skills)
        except IntegrationError as e:
            ch.say(f"  ! {e}")
            rc = 1
    try:
        manifest.save(dry_run=a.dry_run)
    except IntegrationError as e:
        ch.say(f"  ! {e}")
        rc = 1
    if ch.conflicts:
        rc = 1
    seen = []
    for n in ch.notes:
        if n not in seen:
            seen.append(n)
    if seen:
        ch.say("")
        for n in seen:
            ch.say(f"note: {n}")
    if a.dry_run:
        ch.say("\n(dry run: nothing was changed)")
    return rc


if __name__ == "__main__":
    sys.exit(main())
