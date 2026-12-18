"""Claude Code PreToolUse hook for Bash: turn away heavy jobs that bypass Bouncer.

Reads the hook JSON on stdin; prints a `permissionDecision: deny` object when the command line runs a heavy program
outside `bouncer run|submit|batch` and without a `BOUNCER_OK=1` prefix, and nothing otherwise (= allow). Everything is
allowed when the broker is not running, so a stopped broker never blocks an agent.

Standard library only, and it imports nothing from Bouncer except `paths` (a few lines of path logic). shlex is imported
only when a command mentions a heavy program, so the common case is a regex and an exit. It looks only at command
words (the first word of each pipeline/list segment, after env assignments and wrappers), so text inside quotes or
heredocs never triggers it, except a heredoc/here-string fed to sh/bash, which is executed. Anything it cannot parse
(unbalanced quotes) is allowed, and so is any internal error: a parser bug must never block the agent.

Patterns come from the `[hook]` table of the config (defaults below = examples/bouncer.toml):

  heavy         local programs: "cargo build" (program + first non-option argument), "ninja" (any use), "gradle*"
                (prefix), "make -j*" / "blender -b" (an option anywhere before `--`).
  remote_heavy  the same syntax, scanned in the remote command of an `ssh` to a node host (PowerShell/cmd aware).
  extra_hosts   more hosts that count as nodes; `[machines.*].host` of type "ssh" are added automatically, and a
                `Host` alias in ~/.ssh/config is resolved to its HostName, in both directions.
  suggest_kind  program -> kind named in the deny message.
"""
from __future__ import annotations

import json
import os
import re
import socket
import sys

DEFAULT_HEAVY = ["cargo build", "cargo test", "cargo check", "cargo clippy", "cargo run", "cargo bench",
                 "cargo nextest", "cargo xtask", "ninja", "make -j*", "cmake --build", "go build", "go test",
                 "gradle*", "./gradlew*", "blender -b", "blender --background", "ffmpeg", "bazel build",
                 "bazel test", "msbuild", "dotnet build", "dotnet test"]
DEFAULT_REMOTE_HEAVY = ["blender", "UnrealEditor*", "Unity", "houdini*", "hython", "cargo build", "cargo test",
                        "ffmpeg"]
DEFAULT_SUGGEST_KIND = {"cargo": "build", "ninja": "build", "make": "build", "cmake": "build", "go": "build",
                        "ffmpeg": "ffmpeg", "blender": "render-gpu"}
FALLBACK_KIND = "script"

MAX_CMD = 100_000                    # longer than this is not a typed command: allow
MAX_DEPTH = 5
MAX_SCAN_NEST = 16
SEPS = set(";&|()\n`")
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}", "fi", "done", "case", "esac"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
SSH_VALUED = set("bcDEeFIiJLlmOopQRSWw")                   # ssh options that take a separate value
CARGO_ALIASES = {"b": "build", "t": "test", "c": "check", "r": "run"}
CARGO_VALUE_OPTS = {"-c", "-z", "--color", "--config", "--manifest-path"}     # lower case: matching is case-insensitive
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
SHELL_C = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")
DURATION = re.compile(r"^[0-9.]+[smhd]?$")
BOUNCER_SUBCOMMANDS = ("run", "submit", "batch")
# wrapper -> options that take a separate value
WRAPPERS = {"timeout": {"-s", "-k", "--signal", "--kill-after"}, "nice": {"-n", "--adjustment"},
            "ionice": {"-c", "-n", "-p", "-P", "-u"}, "env": {"-u", "-C", "-S", "--unset", "--chdir"},
            "time": {"-f", "-o", "--format", "--output"}, "nohup": set(), "command": set(), "exec": set(),
            "setsid": set(),
            "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U"}, "stdbuf": {"-i", "-o", "-e"},
            "chrt": {"-T", "-P", "-D", "--sched-runtime", "--sched-period", "--sched-deadline"},   # then the priority
            "taskset": {"-c", "--cpu-list"},                                                         # else the mask
            "xargs": {"-I", "-L", "-n", "-P", "-s", "-E", "-d", "-a", "--max-args", "--max-procs", "--max-lines",
                      "--max-chars", "--delimiter", "--arg-file", "--eof"},
            "watch": {"-n", "--interval"}}
STDIN_REDIR = re.compile(r"^\d*(<<<|<<-?|<|>>|>|&>|>&)")
OK_VAR = "BOUNCER_OK=1"

CMD_FLAGS = {"-command", "-c", "/c", "/k"}
SKIP_WORDS = {"&", ".", "call", "start-process", "-filepath", "cmd", "cmd.exe", "-wait", "-nonewwindow", "-passthru",
              "/c", "/k"}
SKIP_VALUED = {"-executionpolicy", "-workingdirectory", "-windowstyle", "-verb"}      # Start-Process parameters
POWERSHELL = {"powershell", "pwsh"}
INFO_ARGS = {"--version", "-version", "-v", "--help", "-h", "-help", "/?", "-?"}
NO_V_INFO = {"ffmpeg", "ffprobe", "ffplay"}              # `ffmpeg -v quiet ...` sets the log level, it is not --version


class Hit(str):
    """The rule that made a command heavy (a str, so `is_heavy()` stays truthy/falsy) plus what the message needs."""
    prog = ""            # program base name, e.g. "cargo"
    words = ()           # the program and its arguments as the shell saw them (local hits)
    machine = ""         # node machine name for an ssh hit ("" when unknown)
    remote = ""          # the remote command line of an ssh hit

    def __new__(cls, rule, prog="", words=(), machine="", remote=""):
        o = str.__new__(cls, rule)
        o.prog, o.words, o.machine, o.remote = prog, tuple(words), machine, remote
        return o


# ---- configuration ----------------------------------------------------------------------------------------------
_cfg_cache = {}


def _norm_entry(text):
    words = text.lower().split()
    if not words:
        return None
    w0 = re.split(r"[\\/]", words[0])[-1]
    if w0.endswith(".exe"):
        w0 = w0[:-4]
    return [w0] + words[1:]


def _entries(v, default):
    if not (isinstance(v, list) and all(isinstance(x, str) for x in v)):
        v = default
    return [e for e in (_norm_entry(x) for x in v) if e]


def _host_of(dest):
    d = dest.lower()
    if d.startswith("ssh://"):
        d = d[6:]
    d = d.rsplit("@", 1)[-1]
    if d.startswith("["):
        return d[1:].split("]")[0]
    return d.split(":")[0] if d.count(":") == 1 else d


def _ssh_alias_hostname(host):
    """HostName of an exact `Host <host>` block in ~/.ssh/config (a plain parse: `ssh -G` is too slow for a hook)."""
    path = os.environ.get("BOUNCER_SSH_CONFIG") or os.path.expanduser("~/.ssh/config")
    try:
        with open(path, errors="replace") as f:
            lines = f.read().splitlines()
    except Exception:                                   # unreadable or odd config: only an alias goes unresolved
        return None
    inside = False
    for ln in lines:
        m = re.match(r"^\s*(\w+)\s*[=\s]\s*(.*?)\s*$", ln)
        if not m:
            continue
        key, val = m.group(1).lower(), m.group(2)
        if key == "host":
            inside = host in [x.lower() for x in val.split()]
        elif key == "match":
            inside = False
        elif inside and key == "hostname":
            return val.split("#")[0].strip().strip('"').lower()
    return None


def _prefilter(heavy, remote, has_hosts):
    stems = set()
    for entries in ((heavy, remote) if has_hosts else (heavy,)):
        for e in entries:
            stems.add((e[0].rstrip("*"), e[0].endswith("*")))
    parts = [re.escape(s) + ("" if prefix else r"(?![A-Za-z0-9_-])") for s, prefix in sorted(stems) if s]
    if has_hosts:
        parts.append(r"ssh(?![A-Za-z0-9_-])")
    return re.compile(r"(?<![A-Za-z0-9_-])(?:" + "|".join(parts) + ")", re.I) if parts else None


def _hook_cfg():
    """-> dict(heavy, remote, hosts {host: machine}, suggest, words regex, enabled). Never raises."""
    if "v" in _cfg_cache:
        return _cfg_cache["v"]
    hook, machines = {}, {}
    try:
        import tomllib
        from . import paths
        with open(paths.config_path(), "rb") as f:
            doc = tomllib.load(f)
        hook = doc.get("hook") if isinstance(doc.get("hook"), dict) else {}
        machines = doc.get("machines") if isinstance(doc.get("machines"), dict) else {}
    except Exception:
        pass
    hosts = {}
    for name, m in machines.items():
        if isinstance(m, dict) and m.get("type") == "ssh" and isinstance(m.get("host"), str) and m["host"].strip():
            hosts.setdefault(_host_of(m["host"].strip()), str(name))
    extra = hook.get("extra_hosts")
    for h in (extra if isinstance(extra, list) else []):
        if isinstance(h, str) and h.strip():
            hosts.setdefault(_host_of(h.strip()), "")
    for h, name in list(hosts.items()):                 # an alias in ssh config also answers to its HostName
        real = _ssh_alias_hostname(h)
        if real:
            hosts.setdefault(real, name)
    suggest = dict(DEFAULT_SUGGEST_KIND)
    sk = hook.get("suggest_kind")
    if isinstance(sk, dict):
        suggest.update({str(k).lower(): str(v) for k, v in sk.items() if isinstance(v, str)})
    heavy = _entries(hook.get("heavy"), DEFAULT_HEAVY)
    remote = _entries(hook.get("remote_heavy"), DEFAULT_REMOTE_HEAVY)
    cfg = {"heavy": heavy, "remote": remote, "hosts": hosts, "suggest": suggest,
           "words": _prefilter(heavy, remote, bool(hosts)), "enabled": hook.get("enabled", True) is not False}
    _cfg_cache["v"] = cfg
    return cfg


# ---- shell parsing ----------------------------------------------------------------------------------------------
def _heredoc_delims(line):
    """delimiters of the unquoted `<<WORD` / `<<-'WORD'` heredocs opened on this line"""
    out, quote, i, n, in_word = [], None, 0, len(line), False
    while i < n:
        c = line[i]
        if quote:
            if c == "\\" and quote == '"':
                i += 1
            elif c == quote:
                quote = None
        elif c == "#" and not in_word:
            break
        elif c in " \t\r;&|()":
            in_word = False
        elif c in "'\"":
            quote, in_word = c, True
        elif c == "\\":
            in_word = True
            i += 1
        elif line.startswith("<<", i) and not line.startswith("<<<", i) and (i == 0 or line[i - 1] != "<"):
            m = re.match(r"<<-?\s*(?:'([^']*)'|\"([^\"]*)\"|\\?([A-Za-z_][A-Za-z0-9_]*))", line[i:])
            if m:
                out.append(next(g for g in m.groups() if g is not None))
                i += m.end() - 1
                in_word = False
        else:
            in_word = True
        i += 1
    return out


def strip_heredocs(cmd, docs=None):
    """drop heredoc bodies: they are data, not commands. docs (a list) collects (line index in the result, body)."""
    lines = cmd.split("\n")
    out, i = [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for d in _heredoc_delims(line):
            start = i
            while i < len(lines) and lines[i].strip() != d:
                i += 1
            if docs is not None:
                docs.append((len(out) - 1, "\n".join(lines[start:i])))
            i += 1                          # the delimiter line itself
    return "\n".join(out)


def _scan_backtick(cmd, start, in_dquote=False):
    """Scan a backtick command substitution starting at `cmd[start] == '`'`.
    -> (end_index, unescaped_inner_command) or None if unbalanced."""
    i, n = start + 1, len(cmd)
    out = []
    esc = ("$", "`", "\\", '"') if in_dquote else ("$", "`", "\\")
    while i < n:
        c = cmd[i]
        if c == "\\":
            if cmd.startswith("\\\n", i):
                i += 2
                continue
            if cmd.startswith("\\\r\n", i):
                i += 3
                continue
            if i + 1 < n and cmd[i + 1] in esc:
                out.append(cmd[i + 1])
                i += 2
                continue
            out.append(c)
            i += 1
        elif c == "`":
            return i, "".join(out)
        else:
            out.append(c)
            i += 1
    return None


def _scan_dquote(cmd, start, subs=None, nest=0):
    """Scan a double-quoted string starting at `cmd[start] == '"'`.
    Appends any executable command substitutions (`$(...)` and backticks) to `subs` if provided.
    -> (end_index, unquoted_text) or None if unbalanced."""
    if nest >= MAX_SCAN_NEST:
        return None
    i, n = start + 1, len(cmd)
    out = []
    while i < n:
        c = cmd[i]
        if c == '"':
            return i, "".join(out)
        if c == "\\":
            if cmd.startswith("\\\n", i):
                i += 2
                continue
            if cmd.startswith("\\\r\n", i):
                i += 3
                continue
            if i + 1 >= n:
                return None
            nxt = cmd[i + 1]
            if nxt in ("$", "`", '"', "\\"):
                out.append(nxt)
            else:
                out.append("\\")
                out.append(nxt)
            i += 2
        elif c == "$" and cmd.startswith("$(", i):
            res = _scan_dollar_paren(cmd, i, nest + 1)
            if res is None:
                return None
            end, inner_subs = res
            if subs is not None:
                subs.extend(inner_subs)
            out.append(cmd[i:end + 1])
            i = end + 1
        elif c == "`":
            res = _scan_backtick(cmd, i, in_dquote=True)
            if res is None:
                return None
            end, inner = res
            if subs is not None:
                subs.append(inner)
            out.append(cmd[i:end + 1])
            i = end + 1
        else:
            out.append(c)
            i += 1
    return None


def _scan_dollar_paren(cmd, start, nest=0):
    """Scan `$(...)` or `$((...))` starting at `cmd[start:start+2] == '$('`.
    -> (end_index, list_of_inner_command_strings) or None if unbalanced."""
    if nest >= MAX_SCAN_NEST:
        return None
    n = len(cmd)
    if cmd.startswith("$((", start):
        # Arithmetic expansion `$((...))` unless the inner `(` closes before a matching `))`
        i, depth, nested, not_arith = start + 3, 2, [], False
        while i < n:
            c = cmd[i]
            if c == "\\":
                if cmd.startswith("\\\n", i):
                    i += 2
                elif cmd.startswith("\\\r\n", i):
                    i += 3
                elif i + 1 < n:
                    i += 2
                else:
                    return None
            elif c == "'":
                j = cmd.find("'", i + 1)
                if j < 0:
                    return None
                i = j + 1
            elif c == '"':
                res = _scan_dquote(cmd, i, nested, nest + 1)
                if res is None:
                    return None
                i = res[0] + 1
            elif c == "`":
                res = _scan_backtick(cmd, i, in_dquote=False)
                if res is None:
                    return None
                nested.append(res[1])
                i = res[0] + 1
            elif c == "$" and cmd.startswith("$(", i):
                res = _scan_dollar_paren(cmd, i, nest + 1)
                if res is None:
                    return None
                nested.extend(res[1])
                i = res[0] + 1
            elif c == "(":
                depth += 1
                i += 1
            elif c == ")":
                if depth == 2:
                    if i + 1 < n and cmd[i + 1] == ")":
                        return i + 1, nested
                    not_arith = True
                    break
                depth -= 1
                i += 1
            else:
                i += 1
        if not not_arith:
            return None
    i, depth, in_word = start + 2, 1, False
    while i < n:
        c = cmd[i]
        if c == "#" and not in_word:
            j = cmd.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "\\":
            if cmd.startswith("\\\n", i):
                i += 2
            elif cmd.startswith("\\\r\n", i):
                i += 3
            elif i + 1 < n:
                in_word = True
                i += 2
            else:
                return None
        elif c == "'":
            j = cmd.find("'", i + 1)
            if j < 0:
                return None
            in_word = True
            i = j + 1
        elif c == '"':
            res = _scan_dquote(cmd, i, None, nest + 1)
            if res is None:
                return None
            in_word = True
            i = res[0] + 1
        elif c == "`":
            res = _scan_backtick(cmd, i, in_dquote=False)
            if res is None:
                return None
            in_word = True
            i = res[0] + 1
        elif c == "$" and cmd.startswith("$(", i):
            res = _scan_dollar_paren(cmd, i, nest + 1)
            if res is None:
                return None
            in_word = True
            i = res[0] + 1
        elif c == "(":
            depth += 1
            in_word = False
            i += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i, [cmd[start + 2:i]]
            in_word = False
            i += 1
        elif c in " \t\r\n;&|":
            in_word = False
            i += 1
        else:
            in_word = True
            i += 1
    return None


def _lex_segments(cmd):
    """POSIX-shell-aware split -> list of (words, command_substitutions) per pipeline/list segment,
    or None when quoting / substitutions are unbalanced."""
    segs, cur, cur_subs, buf, in_word = [], [], [], [], False
    i, n = 0, len(cmd)

    def flush_word():
        nonlocal in_word
        if in_word:
            cur.append("".join(buf))
            buf.clear()
            in_word = False

    def flush_seg():
        nonlocal cur, cur_subs
        flush_word()
        if cur or cur_subs:
            segs.append((cur, cur_subs))
            cur, cur_subs = [], []

    while i < n:
        c = cmd[i]
        if c == "#" and not in_word:
            j = cmd.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "\\":
            if cmd.startswith("\\\n", i):
                i += 2
                continue
            if cmd.startswith("\\\r\n", i):
                i += 3
                continue
            if i + 1 >= n:
                return None
            in_word = True
            buf.append(cmd[i + 1])
            i += 2
            continue
        if c in " \t\r":
            flush_word()
            i += 1
            continue
        if c == "&":
            # Keep redirection operators (`2>&1`, `<&0`, `&>file`) inside a word; otherwise `&` / `&&` is a separator
            if (in_word and buf and buf[-1] in "<>") or (not in_word and i + 1 < n and cmd[i + 1] == ">"):
                in_word = True
                buf.append(c)
                i += 1
                continue
            flush_seg()
            i += 1
            continue
        if c in ";|()\n":
            flush_seg()
            i += 1
            continue
        if c == "'":
            j = cmd.find("'", i + 1)
            if j < 0:
                return None
            in_word = True
            buf.append(cmd[i + 1:j])
            i = j + 1
            continue
        if c == '"':
            res = _scan_dquote(cmd, i, cur_subs)
            if res is None:
                return None
            end, text = res
            in_word = True
            buf.append(text)
            i = end + 1
            continue
        if c == "$" and cmd.startswith("$(", i):
            res = _scan_dollar_paren(cmd, i)
            if res is None:
                return None
            end, inner_subs = res
            cur_subs.extend(inner_subs)
            in_word = True
            buf.append(cmd[i:end + 1])
            i = end + 1
            continue
        if c == "`":
            res = _scan_backtick(cmd, i, in_dquote=False)
            if res is None:
                return None
            end, inner = res
            cur_subs.append(inner)
            in_word = True
            buf.append(cmd[i:end + 1])
            i = end + 1
            continue
        in_word = True
        buf.append(c)
        i += 1
    flush_seg()
    return segs


def segments(cmd):
    """list of word lists, one per pipeline/list segment; None when the quoting is unbalanced"""
    lexed = _lex_segments(strip_heredocs(cmd))
    return None if lexed is None else [w for w, _subs in lexed]


def _base(word):
    b = re.split(r"[\\/]", word)[-1].lower()
    return b[:-4] if b.endswith(".exe") else b


def _skip_wrapper(name, w, j):
    """w[j] is the first word after the wrapper: skip its options (and values) -> (index, saw BOUNCER_OK=1)"""
    valued, ok, cpulist = WRAPPERS[name], False, False
    n = len(w)
    while j < n:
        a = w[j]
        if a == "--":
            j += 1
            break
        if name == "env" and ASSIGN.match(a):
            ok = ok or a == OK_VAR
            j += 1
        elif a.startswith("-") and len(a) > 1:
            if a in valued or (name == "taskset" and re.match(r"^-[A-Za-z]*c$", a)):
                cpulist = cpulist or name == "taskset"
                j += 2
            else:
                cpulist = cpulist or (name == "taskset" and bool(re.match(r"^--cpu-list=|^-[A-Za-z]*c\d", a)))
                j += 1
        else:
            break
    if name == "timeout" and j < n and DURATION.match(w[j]):
        j += 1
    elif name == "taskset" and not cpulist and j < n:
        j += 1                               # the affinity mask
    elif name == "chrt" and j < n:
        j += 1                               # the priority (after the policy flags)
    return j, ok


# ---- matching a program against the [hook] entries --------------------------------------------------------------
def _subcommand(base, rest, slash_opts):
    """the first non-option argument (cargo: after +toolchain and its value options), lower-cased, or None"""
    i = 1 if base == "cargo" and rest and rest[0].startswith("+") else 0
    while i < len(rest):
        a = rest[i].lower()
        if a.startswith("-") and len(a) > 1 or (slash_opts and a.startswith("/")):
            i += 2 if (base == "cargo" and a in CARGO_VALUE_OPTS) else 1
        else:
            break
    if i >= len(rest):
        return None
    s = rest[i].lower()
    return CARGO_ALIASES.get(s, s) if base == "cargo" else s


def _has_option(rest, spec):
    for a in rest:
        a = a.lower()
        if a == "--":
            return False
        if spec.endswith("*"):
            if a.startswith(spec[:-1]) or (spec.startswith("-j") and a.startswith("--jobs")):
                return True
        elif a == spec or a.split("=", 1)[0] == spec:
            return True
    return False


def _help_asked(rest):
    for a in rest:
        if a == "--":
            return False
        if a in ("--help", "-h"):
            return True
    return False


def _matches(entries, base, rest, slash_opts=False):
    """-> the matching entry as text ("cargo build"), else None"""
    for words in entries:
        w0 = words[0]
        if not (base.startswith(w0[:-1]) if w0.endswith("*") else base == w0):
            continue
        if len(words) == 1:
            return " ".join(words)
        spec = words[1]
        if spec.startswith("-"):
            if _has_option(rest, spec):
                return " ".join(words)
        elif _subcommand(base, rest, slash_opts) == spec and not _help_asked(rest):
            return " ".join(words)
    return None


def _heavy_program(w, rest, entries, slash_opts=False):
    base = _base(w)
    lowered = [r.lower() for r in rest]
    info = bool(lowered) and ((lowered[0] in INFO_ARGS and not (lowered[0] == "-v" and base in NO_V_INFO))
                              or (len(lowered) > 1 and lowered[1] in ("--help", "-h")))
    return None if info else _matches(entries, base, rest, slash_opts)


# ---- ssh to a node host: scan the remote (usually Windows) command line for heavy programs ----------------------
def _ssh_split(args):
    """-> (destination, remote command words) of ssh's arguments; (None, []) when there is no destination.
    Options (and `--`) are accepted before and after the destination, as ssh does."""
    dest, i, n = None, 0, len(args)
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            if dest is None and i < n:
                dest, i = args[i], i + 1
            break
        if a.startswith("-") and len(a) > 1:
            i += 2 if (len(a) == 2 and a[1] in SSH_VALUED) else 1
        elif dest is None:
            dest, i = a, i + 1
        else:
            break
    return dest, args[i:]


def _node_machine(dest, hosts):
    """-> (is a node host, its machine name or "")"""
    h = _host_of(dest)
    if h in hosts:
        return True, hosts[h]
    alias = _ssh_alias_hostname(h)
    if alias and alias in hosts:
        return True, hosts[alias]
    return False, ""


def _ps_param(flag):
    """a powershell.exe parameter (abbreviations allowed) -> 'value' (takes the next word), 'file', 'command', 'encoded'
    or 'flag'"""
    n = flag[1:].split(":")[0]
    if ":" in flag or not n:
        return "flag"
    if n == "ep" or (n.startswith("ex") and "executionpolicy".startswith(n)):
        return "value"
    if n == "ec" or "encodedcommand".startswith(n):
        return "encoded"
    if n.startswith("conf") and "configurationname".startswith(n):
        return "value"
    if "command".startswith(n):
        return "command"
    if "file".startswith(n):
        return "file"
    if "windowstyle".startswith(n) or "workingdirectory".startswith(n) or "version".startswith(n):
        return "value"
    if n.startswith("ps") and "psconsolefile".startswith(n):
        return "value"
    if (n.startswith("inp") and "inputformat".startswith(n)) or (n.startswith("o") and "outputformat".startswith(n)) \
            or (n.startswith("se") and "settingsfile".startswith(n)) \
            or (n.startswith("cu") and "custompipename".startswith(n)):
        return "value"
    return "flag"


def _ps_tokens(text):
    """quote-aware split of a Windows command line -> segments of (word, quoted). Backslash is not an escape, except
    that \\" is a quote (CRT rule): inside a double-quoted string it is a literal quote that the nested scan re-parses."""
    segs, cur, buf, quote, flag = [], [], [], None, [False]

    def flush():
        if buf or flag[0]:
            cur.append(("".join(buf), flag[0]))
        buf.clear()
        flag[0] = False
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "\\" and text.startswith('\\"', i):
            if quote == '"':
                buf.append('"')
                i += 2
                continue
            c, i = '"', i + 1                        # outside a string, \" opens or closes one
        if quote:
            if c == quote:
                quote = None
            else:
                buf.append(c)
        elif c == "<" and text.startswith("<#", i):         # PowerShell block comment: not code
            j = text.find("#>", i + 2)
            i = n if j < 0 else j + 2
            continue
        elif c == "#" and not buf:                           # a comment to the end of the line
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        elif c in "'\"":
            quote, flag[0] = c, True
        elif c in " \t\r":
            flush()
        elif c in ";|&(){}\n":
            flush()
            if cur:
                segs.append(cur)
                cur = []
            if c == "&" and not text.startswith("&&", i) and (i == 0 or text[i - 1] != "&"):
                cur.append(("&", False))
        else:
            buf.append(c)
        i += 1
    flush()
    if cur:
        segs.append(cur)
    return segs


def _remote_heavy(text, entries, depth=0, in_ps=False):
    """-> the matching entry text when the remote command line runs a heavy program, else None"""
    import base64
    import binascii
    for seg in _ps_tokens(text):
        i, n, mode, nested, invoked, saw_ps = 0, len(seg), None, False, False, False
        while i < n:
            w, quoted = seg[i]
            lw = w.lower()
            if mode == "ps" and not quoted and lw.startswith("-") and len(lw) > 1:
                kind = _ps_param(lw)
                if kind == "encoded":
                    if depth < 2 and i + 1 < n:
                        try:
                            dec = base64.b64decode(seg[i + 1][0], validate=True).decode("utf-16-le")
                        except (binascii.Error, ValueError):
                            dec = ""
                        hit = dec and _remote_heavy(dec, entries, depth + 1, in_ps=True)
                        if hit:
                            return hit
                    break
                i += 2 if kind == "value" else 1
                if kind == "command":
                    mode, nested = None, True
                elif kind == "file":
                    mode = None
                continue
            if not quoted and lw in ("start", "start.exe"):             # cmd's start: [/flags] ["title"] program
                i += 1
                invoked = True
                if i < n and seg[i][0].lower() == "/d":
                    i += 1
                while i < n and not seg[i][1] and seg[i][0].startswith("/"):
                    i += 2 if seg[i][0].lower() == "/d" else 1
                if i < n and seg[i][1]:
                    i += 1
                continue
            if not quoted and lw in SKIP_VALUED:
                i += 2
                continue
            if not quoted and lw in SKIP_WORDS:
                nested = nested or lw in CMD_FLAGS
                if lw in ("&", ".", "call", "start-process", "-filepath"):
                    invoked = True
                i += 1
                continue
            pathlike = bool(re.search(r"[\\/]", w)) or lw.endswith(".exe")
            if " " in w and ((quoted and not pathlike and (nested or mode == "ps")) or (nested and not lw.endswith(".exe"))):
                if depth < 3:
                    hit = _remote_heavy(w, entries, depth + 1, in_ps=in_ps or saw_ps)
                    if hit:
                        return hit
                break
            base = _base(w)
            if base in POWERSHELL:
                mode, saw_ps, i = "ps", True, i + 1
                continue
            if w.startswith("$") and not invoked:
                break                                        # PowerShell variable / expression
            if quoted and not nested and mode != "ps" and (not pathlike or (in_ps and not invoked)):
                break                                        # a PowerShell string literal is output, not a program
            if not quoted and i + 1 < n and seg[i + 1][0] == "=":
                break                                        # a hashtable key / assignment
            hit = _heavy_program(w, [t for t, _q in seg[i + 1:]], entries, slash_opts=True)
            if hit:
                return hit
            break
    return None


def _ssh_target(args, cfg):
    """-> (is a node host, machine name, remote command words) for ssh's arguments"""
    dest, remote = _ssh_split(args)
    if dest is None:
        return False, "", []
    ok, machine = _node_machine(dest, cfg["hosts"])
    return ok, machine, remote


def _ssh_no_stdin(args):
    """-n, -N or -f (alone or bundled, e.g. -fN) before the destination: ssh reads no script from stdin"""
    for a in args:
        if a == "--" or not a.startswith("-") or len(a) < 2:
            return False
        if a[1] not in SSH_VALUED and any(c in "nNf" for c in a[1:]):
            return True
    return False


def _remote_reads_stdin(remote):
    """no remote command, or a shell that will read its script from stdin (`powershell -Command -`, bare `powershell`)"""
    remote = " ".join(remote).split()                # `ssh host 'powershell -Command -'` is one argument
    if not remote or remote[-1] == "-":
        return True
    base = _base(remote[0])
    if base in POWERSHELL or base == "cmd":
        return not any(a.lower().startswith(("-c", "-f", "-e", "/c", "/k")) for a in remote[1:])
    return False


def _ssh_hit(args, cfg):
    ok, machine, remote = _ssh_target(args, cfg)
    if not ok or not remote:
        return False                         # no remote command: an interactive login or a bare connection
    text = " ".join(remote)
    entry = _remote_heavy(text, cfg["remote"])
    return Hit("ssh-node", prog=(entry or "").split(" ")[0], machine=machine, remote=text) if entry else False


# ---- segments --------------------------------------------------------------------------------------------------
def _program_heavy(base, args, cfg):
    """-> a Hit, or False"""
    if base == "ssh":
        return _ssh_hit(args, cfg) if cfg["hosts"] else False
    entry = _heavy_program(base, args, cfg["heavy"])
    return Hit(entry, prog=base, words=[base, *args]) if entry else False


def _resolve(w, exported):
    """the first real command of a segment -> (program, its args, BOUNCER_OK=1 covers it, BOUNCER_OK exported for later
    segments). BOUNCER_OK=1 as a prefix or in `env` covers this segment only; only `export BOUNCER_OK=1` carries on."""
    i, n, exempt, last = 0, len(w), exported, None
    while True:
        while i < n and w[i] in KEYWORDS:
            i += 1
        if i >= n:
            return None, [], exempt, exported
        a = w[i]
        if ASSIGN.match(a):
            exempt = exempt or a == OK_VAR
            i += 1
            continue
        base = _base(a)
        if base == "export":
            return None, [], exempt, exported or OK_VAR in w[i + 1:]
        if base in WRAPPERS:
            i, ok = _skip_wrapper(base, w, i + 1)
            exempt = exempt or ok
            last = base
            continue
        if last == "watch" and re.search(r"\s", a):          # watch 'cargo test': one word that is a command line
            return "sh", ["-c", a], exempt, exported
        return base, w[i + 1:], exempt, exported


def _is_bouncer_run(base, args):
    """`bouncer run|submit|batch ...` or `python -m bouncer run|submit|batch ...`"""
    if base == "bouncer":
        return bool(args) and args[0] in BOUNCER_SUBCOMMANDS
    if base.startswith("python") or base == "py":
        for k in range(len(args) - 2):
            if args[k] == "-m" and args[k + 1] == "bouncer":
                return args[k + 2] in BOUNCER_SUBCOMMANDS
    return False


def _segment_heavy(w, subs, depth, exported, cfg):
    """-> (Hit or False, BOUNCER_OK exported for later segments)"""
    base, args, exempt, exported = _resolve(w, exported)
    if not exempt and subs and depth < MAX_DEPTH:
        for sub in subs:
            hit = _is_heavy(sub, depth + 1, False, cfg)
            if hit:
                return hit, exported
    if base is None:
        return False, exported
    if exempt or _is_bouncer_run(base, args):
        return False, exported
    if base in SHELLS:
        if depth >= MAX_DEPTH:
            return False, exported
        for k in range(len(args) - 1):
            if SHELL_C.match(args[k]):
                return _is_heavy(args[k + 1], depth + 1, False, cfg), exported
        return False, exported               # a script file: not our business
    return _program_heavy(base, args, cfg), exported


def _reads_stdin(args):
    """a shell with no -c and no script file runs what arrives on stdin"""
    i = 0
    while i < len(args):
        a = args[i]
        m = STDIN_REDIR.match(a)
        if m:
            i += 1 if a[m.end():] else 2
        elif SHELL_C.match(a):
            return False
        elif a.startswith("-"):
            i += 1
        else:
            return False
    return True


def _doc_line_heavy(line, bodies, depth, cfg):
    """a heredoc or here-string fed to a shell is a script that gets executed: look inside it. The same goes for one fed to
    an ssh to a node host with no remote command (or `powershell -Command -`): scan it as a remote script."""
    segs = segments(line)
    if segs is None:
        return False
    bodies, feeds, remote = list(bodies), False, None
    for w in segs:
        for k, t in enumerate(w):
            if t.startswith("<<<"):
                bodies.append(t[3:] if len(t) > 3 else (w[k + 1] if k + 1 < len(w) else ""))
        base, args, exempt, _ = _resolve(w, False)
        if base in SHELLS and not exempt and _reads_stdin(args):
            feeds = True
        elif base == "ssh" and cfg["hosts"] and not exempt and not _ssh_no_stdin(args):
            ok, machine, rcmd = _ssh_target([a for a in args if not STDIN_REDIR.match(a)], cfg)
            if ok and _remote_reads_stdin(rcmd):
                remote = machine
    if remote is not None:
        for b in bodies:
            entry = _remote_heavy(b, cfg["remote"])
            if entry:
                return Hit("ssh-node", prog=entry.split(" ")[0], machine=remote, remote=b.strip())
    if feeds:
        for b in bodies:
            r = _is_heavy(b, depth + 1, False, cfg)
            if r:
                return r
    return False


def _is_heavy(cmd, depth, exported, cfg):
    docs = []
    stripped = strip_heredocs(cmd, docs) if "<<" in cmd else cmd
    lexed = _lex_segments(stripped)
    if lexed is None:
        return False                         # unbalanced quotes: when in doubt, allow
    for w, subs in lexed:
        heavy, exported = _segment_heavy(w, subs, depth, exported, cfg)
        if heavy:
            return heavy
    if "<<" in cmd and depth < MAX_DEPTH and not exported:
        for idx, line in enumerate(stripped.split("\n")):
            if "<<" in line:
                r = _doc_line_heavy(line, [b for ln, b in docs if ln == idx], depth, cfg)
                if r:
                    return r
    return False


def find_heavy(cmd):
    """-> a Hit (its str value is the rule name) when the command line runs a heavy program outside `bouncer run` /
    `BOUNCER_OK=1`, else False."""
    cfg = _hook_cfg()
    if not cfg["enabled"] or len(cmd) > MAX_CMD or cfg["words"] is None or not cfg["words"].search(cmd):
        return False
    return _is_heavy(cmd, 0, False, cfg)


def is_heavy(cmd):
    return find_heavy(cmd)


# ---- messages and the denial log ---------------------------------------------------------------------------------
def _shown(words, limit=110):
    import shlex
    s = " ".join(shlex.quote(w) if re.search(r"[\s'\"$`\\;&|<>()*?]", w) else w for w in words)
    return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"


def message(hit):
    cfg = _hook_cfg()
    kind = cfg["suggest"].get(hit.prog.rstrip("*"), FALLBACK_KIND) if hit.prog else FALLBACK_KIND
    if hit == "ssh-node":
        m = hit.machine or "<machine>"
        return (f"Heavy job on node {m}: don't run it over ssh. Queue it with `bouncer submit --machine {m} --kind {kind} "
                f"--name <name> --type shell|powershell|cmd ...` and `bouncer wait <name>` in the background "
                f"(or prefix `{OK_VAR}` if it is tiny). Check `bouncer status` first.")
    return (f"Heavy job: run it as `bouncer run --kind {kind} -- {_shown(hit.words)}` so it waits its turn "
            f"(or prefix `{OK_VAR}` if it is tiny). Check `bouncer status` first.")


LOG_MAX = 1_000_000
LOG_CMD_MAX = 500


def log_denial(data, cmd, rule):
    """one JSON line per denial; rotates past 1 MB (one old file kept). Never raises."""
    try:
        import time
        from datetime import datetime
        from . import paths
        path = str(paths.denials_path())
        try:
            if os.path.getsize(path) > LOG_MAX:
                os.replace(path, path + ".1")
        except OSError:
            pass
        now = time.time()
        data = data if isinstance(data, dict) else {}
        sid = data.get("session_id")
        rec = {"ts": round(now, 3), "iso": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
               "cmd": cmd[:LOG_CMD_MAX], "rule": str(rule), "cwd": data.get("cwd") or os.getcwd(),
               "session_id": sid, "session": sid}           # `session` mirrors session_id: the shape /v1/denials returns
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass


# ---- is the broker there? ----------------------------------------------------------------------------------------
CONNECT_TIMEOUT = 0.15


def broker_up():
    """A fast liveness probe: the socket file exists and accepts, or the TCP port accepts (150 ms at most)."""
    try:
        from . import paths
        ep = paths.broker_endpoint()
        if ep.kind == "unix":
            if not os.path.exists(ep.path):
                return False
            s = socket.socket(socket.AF_UNIX)
            s.settimeout(CONNECT_TIMEOUT)
            try:
                s.connect(ep.path)
                return True
            finally:
                s.close()
        s = socket.create_connection((ep.host, ep.port), timeout=CONNECT_TIMEOUT)
        s.close()
        return True
    except Exception:
        return False


def decision(cmd):
    """-> the deny reason (str) or None. Used by main() and `bouncer hook --check`."""
    try:
        hit = find_heavy(cmd) if cmd else False
    except Exception:
        return None
    return (hit, message(hit)) if hit else None


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--check"]:                       # bouncer hook --check 'cargo build': what would happen?
        cmd = " ".join(argv[1:])
        d = decision(cmd)
        print(f"deny ({d[0]}): {d[1]}" if d else "allow")
        return 1 if d else 0
    if argv and argv[0] in ("-h", "--help"):
        print("usage: bouncer-hook   (reads a Claude Code PreToolUse JSON object on stdin)\n"
              "       bouncer hook --check '<command>'   show what the hook would do with a command line")
        return 0
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict) or data.get("tool_name") not in (None, "Bash"):
            return 0
        cmd = (data.get("tool_input") or {}).get("command") or ""
    except Exception:
        return 0
    d = decision(cmd)
    if not d:
        return 0
    if not broker_up():
        return 0
    hit, msg = d
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                              "permissionDecisionReason": msg}}), flush=True)
    log_denial(data, cmd, str(hit))
    return 0


if __name__ == "__main__":
    sys.exit(main())
