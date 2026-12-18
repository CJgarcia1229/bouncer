"""`bouncer service install|uninstall|start|stop|restart|status|logs [--node]`

Runs the broker (`bouncer daemon`) or a node (`bouncer node serve`) as a per-user service, with no admin rights:

  Linux    a systemd user unit  ~/.config/systemd/user/bouncer.service  (bouncer-node.service for --node)
  macOS    a launchd agent      ~/Library/LaunchAgents/dev.bouncer.broker.plist  (dev.bouncer.node.plist)
  Windows  a scheduled task "Bouncer\\Broker" / "Bouncer\\Node" at logon in your interactive session, plus a
           once-a-minute trigger that starts it again when it is not running (the instance policy ignores the
           trigger while it runs)

The units never kill the jobs the daemon started when it stops or restarts (KillMode=process, AbandonProcessGroup);
jobs outlive the daemon by design. The render_* functions are pure so they can be tested without installing anything.
"""
from __future__ import annotations

import argparse
import getpass
import os
import pathlib
import plistlib
import shutil
import subprocess
import sys
import tempfile
from xml.sax.saxutils import escape

from .. import paths

ROLES = {"broker": {"args": ["daemon"], "unit": "bouncer", "label": "dev.bouncer.broker", "task": "Bouncer\\Broker",
                    "log": "bouncerd.log", "what": "Bouncer broker"},
         "node": {"args": ["node", "serve"], "unit": "bouncer-node", "label": "dev.bouncer.node", "task": "Bouncer\\Node",
                  "log": "bouncer-node.log", "what": "Bouncer node"}}
PASS_ENV = ("BOUNCER_HOME", "BOUNCER_CONFIG", "BOUNCER_ENDPOINT", "BOUNCER_NODE_ENDPOINT")
LOG_MAX = 5_000_000

SYSTEMD_MARKER = "# Managed by Bouncer (bouncer service install)"
PLIST_MARKER = "<!-- Managed by Bouncer (bouncer service install) -->"
TASK_XML_MARKER = "<!-- Managed by Bouncer (bouncer service install) -->"
TASK_DESC_MARKER = "[Managed by Bouncer]"


def unique_backup_path(path):
    """Return a non-existent `<path>.bak-YYYYMMDD-HHMMSSffffff` (with -1, -2 suffix on collision)."""
    from datetime import datetime
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S%f")
    base = f"{path}.bak-{stamp}"
    cand = base
    i = 1
    while os.path.lexists(cand):
        cand = f"{base}-{i}"
        i += 1
    return cand


def is_managed_systemd_unit(text):
    return any(ln.strip() == SYSTEMD_MARKER for ln in (text or "").splitlines())


def is_managed_launchd_plist(text):
    return PLIST_MARKER in (text or "")


def is_managed_task_xml(text):
    t = text or ""
    return TASK_XML_MARKER in t or TASK_DESC_MARKER in t


def role_of(node):
    return "node" if node else "broker"


def log_path(role):
    return str(paths.state_dir() / ROLES[role]["log"])


def python_exe(gui=False):
    """The interpreter that runs this very Bouncer (the pipx/uv venv), absolute. gui=True prefers pythonw on Windows."""
    exe = os.path.abspath(sys.executable)
    if gui and paths.IS_WINDOWS:
        w = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.exists(w):
            return w
    return exe


def service_env(environ=None):
    """The environment baked into a service: Bouncer's own overrides and the PATH of the shell that installed it (a
    service does not get your login PATH, and jobs need cargo, python, ... to be found)."""
    environ = os.environ if environ is None else environ
    env = {k: environ[k] for k in PASS_ENV if environ.get(k)}
    path = _stable_path(environ.get("PATH") or "")
    if path:
        env["PATH"] = path
    return env


def _stable_path(path):
    """PATH without duplicates, missing directories or temporary ones (an agent's sandbox adds those to its own PATH)."""
    tmp = os.path.realpath(tempfile.gettempdir())
    seen, keep = set(), []
    for d in path.split(os.pathsep):
        if not d or d in seen or not os.path.isdir(d):
            continue
        seen.add(d)
        real = os.path.realpath(d)
        if real == tmp or real.startswith(tmp + os.sep) or real.startswith("/tmp/"):
            continue
        keep.append(d)
    return os.pathsep.join(keep)


def command_argv(role, python=None):
    return [python or python_exe(), "-m", "bouncer", *ROLES[role]["args"]]


# ---- Linux: systemd user unit ------------------------------------------------------------------------------------------
def _sd_quote(s, escape_dollar=True):
    s = s.replace("%", "%%")
    if escape_dollar:
        s = s.replace("$", "$$")
    if not s or any(c in s for c in ' \t"\'\\;'):
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


def _sd_env_quote(s):
    """Quote a systemd Environment= assignment: `%` specifiers are escaped, but literal `$` is NOT doubled."""
    return _sd_quote(s, escape_dollar=False)


def unit_path(role):
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "systemd", "user", ROLES[role]["unit"] + ".service")


def render_systemd_unit(role, python=None, env=None):
    r = ROLES[role]
    env = {"PYTHONUNBUFFERED": "1", **(service_env() if env is None else env)}
    lines = [SYSTEMD_MARKER, "[Unit]", f"Description={r['what']} (compute broker for shared machines)", "",
             "[Service]", "Type=simple",
             "ExecStart=" + " ".join(_sd_quote(a) for a in command_argv(role, python)),
             "Restart=on-failure", "RestartSec=5",
             "# jobs the daemon started must outlive it: only the main process is signalled on stop/restart",
             "KillMode=process", "TimeoutStopSec=20"]
    for k, v in env.items():
        lines.append("Environment=" + _sd_env_quote(f"{k}={v}"))
    lines += ["", "[Install]", "WantedBy=default.target", ""]
    return "\n".join(lines)


# ---- macOS: launchd agent ----------------------------------------------------------------------------------------------
def plist_path(role):
    return os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents", ROLES[role]["label"] + ".plist")


def render_launchd_plist(role, python=None, env=None, log=None):
    r = ROLES[role]
    log = log or log_path(role)
    d = {"Label": r["label"], "ProgramArguments": command_argv(role, python), "RunAtLoad": True, "KeepAlive": True,
         "ThrottleInterval": 5, "ProcessType": "Interactive",
         "AbandonProcessGroup": True,                      # jobs outlive the daemon
         "StandardOutPath": log, "StandardErrorPath": log,
         "EnvironmentVariables": {"PYTHONUNBUFFERED": "1", **(service_env() if env is None else env)}}
    text = plistlib.dumps(d).decode("utf-8")
    idx = text.find("<plist")
    if idx >= 0:
        text = text[:idx] + PLIST_MARKER + "\n" + text[idx:]
    else:
        text = PLIST_MARKER + "\n" + text
    return text


# ---- Windows: scheduled task -------------------------------------------------------------------------------------------
def render_task_xml(role, python=None, user=None, log=None, start="2000-01-01T00:00:00", env=None):
    """Task Scheduler XML: at logon of the user (interactive token, least privilege, no admin) and every minute after that;
    a new instance is ignored while one runs, so the minute trigger only restarts a daemon that is not running."""
    r = ROLES[role]
    py = python or python_exe(gui=True)
    env_map = service_env() if env is None else dict(env)
    argv = ["-m", "bouncer.setup.service", "_run", role, log or log_path(role)]
    for k, v in env_map.items():
        argv += ["--env", f"{k}={v}"]
    args = subprocess.list2cmdline(argv)
    user = user or windows_user()
    return f"""<?xml version="1.0" encoding="UTF-16"?>
{TASK_XML_MARKER}
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{escape(r['what'])}: started at logon and restarted within a minute if it stops. {TASK_DESC_MARKER}</Description>
    <Source>Bouncer</Source>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>{escape(user)}</UserId></LogonTrigger>
    <TimeTrigger>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
      <Repetition><Interval>PT1M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author"><UserId>{escape(user)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>true</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{escape(py)}</Command><Arguments>{escape(args)}</Arguments></Exec>
  </Actions>
</Task>
"""


def windows_user():
    dom, user = os.environ.get("USERDOMAIN"), os.environ.get("USERNAME") or getpass.getuser()
    return f"{dom}\\{user}" if dom else user


def run_logged(role, log, env=None):
    """Entry point of the Windows task: apply install-time env overrides, redirect output to the log file, then run."""
    os.environ["PYTHONUNBUFFERED"] = "1"
    for k, v in (env or {}).items():
        os.environ[k] = v
    try:
        if os.path.getsize(log) > LOG_MAX:
            os.replace(log, log + ".1")
    except OSError:
        pass
    os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
    f = open(log, "a", buffering=1, encoding="utf-8", errors="replace")
    sys.stdout = sys.stderr = f
    from .. import cli
    return cli.main(ROLES[role]["args"])


# ---- running the platform tools ----------------------------------------------------------------------------------------
def _run(argv, timeout=30):
    """-> (returncode, combined output); (127, message) when the tool does not exist."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: timed out"
    except OSError as e:
        return 126, str(e)


def _write(path, text, mode=0o644, encoding="utf-8"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding=encoding, newline="\n" if encoding == "utf-8" else None) as f:
        f.write(text)
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)


def _uid():
    return os.getuid()


def _launchd_target(role):
    return f"gui/{_uid()}/{ROLES[role]['label']}"


def endpoint_of(role):
    try:
        return str(paths.broker_endpoint() if role == "broker" else paths.node_endpoint())
    except ValueError as e:
        return f"invalid ({e})"


# ---- status ------------------------------------------------------------------------------------------------------------
def status_info(role="broker"):
    """-> {"supported", "installed", "running", "detail", "where", "endpoint"}; used by `status` and by `bouncer doctor`."""
    info = {"supported": True, "installed": False, "running": False, "detail": "", "endpoint": endpoint_of(role), "where": ""}
    if paths.IS_WINDOWS:
        info["where"] = "scheduled task " + ROLES[role]["task"]
        rc, out = _run(["schtasks", "/Query", "/TN", ROLES[role]["task"], "/FO", "LIST", "/V"])
        if rc == 0:
            info["installed"] = True
            fields = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in out.splitlines())}
            st = fields.get("status", "")
            info["running"] = st.lower() == "running"
            info["detail"] = f"task status: {st or '?'}" + (", disabled" if fields.get("scheduled task state", "").lower() == "disabled" else "")
        return info
    if paths.IS_MACOS:
        info["where"] = plist_path(role)
        info["installed"] = os.path.exists(info["where"])
        rc, out = _run(["launchctl", "print", _launchd_target(role)])
        if rc == 0:
            info["running"] = "state = running" in out
            for ln in out.splitlines():
                if ln.strip().startswith("pid ="):
                    info["detail"] = ln.strip()
        return info
    info["where"] = unit_path(role)
    info["installed"] = os.path.exists(info["where"])
    unit = ROLES[role]["unit"] + ".service"
    rc, out = _run(["systemctl", "--user", "is-active", unit])
    if rc == 127:
        info.update(supported=False, detail="systemctl not found (no systemd on this machine)")
        return info
    info["running"] = out.strip() == "active"
    info["detail"] = f"systemd: {out.strip() or 'unknown'}"
    if "Failed to connect" in out or "No medium found" in out:
        info.update(supported=False, detail="the systemd user manager is not running in this session")
    return info


# ---- actions -----------------------------------------------------------------------------------------------------------
def _fail(msg):
    print(f"bouncer service: {msg}", file=sys.stderr)
    return 1


def _read_text(path):
    try:
        return pathlib.Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _check_existing_file(path, is_managed, force, verb):
    """Validate ownership/symlink for an existing service file. -> (ok_to_proceed, backup_path or None)."""
    if os.path.islink(path):
        _fail(f"{path} is a symlink (-> {os.readlink(path)}); refusing to {verb} it")
        return False, None
    if not os.path.exists(path):
        return True, None
    old = _read_text(path)
    if is_managed(old):
        return True, None
    if not force:
        _fail(f"{path} already exists and was not installed by Bouncer; refusing to {verb} it "
              "(use --force to proceed with a backup)")
        return False, None
    backup = unique_backup_path(path)
    shutil.copy2(path, backup)
    print(f"backed up existing unmanaged service file to {backup}")
    return True, backup


def _query_windows_task(task_name):
    """-> (exists, xml_text)"""
    rc, out = _run(["schtasks", "/Query", "/TN", task_name, "/XML"])
    if rc != 0:
        return False, ""
    return True, out


def _backup_windows_task(role, existing_xml):
    backup = unique_backup_path(str(paths.state_dir() / f"{ROLES[role]['unit']}-task.xml"))
    _write(backup, existing_xml, encoding="utf-8")
    print(f"backed up existing unmanaged scheduled task XML to {backup}")
    return backup


def install(role, dry_run=False, force=False):
    r = ROLES[role]
    if paths.IS_WINDOWS:
        xml = render_task_xml(role)
        if dry_run:
            print(xml)
            return 0
        exists, existing_xml = _query_windows_task(r["task"])
        if exists and not is_managed_task_xml(existing_xml):
            if not force:
                return _fail(f"scheduled task {r['task']} already exists and was not installed by Bouncer; "
                             "refusing to overwrite it (use --force to replace it with a backup)")
            _backup_windows_task(role, existing_xml)
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "task.xml")
            _write(f, xml, encoding="utf-16")
            cmd = ["schtasks", "/Create", "/TN", r["task"], "/XML", f]
            if exists:
                cmd.append("/F")
            rc, out = _run(cmd)
        if rc != 0:
            return _fail(f"schtasks could not create the task: {out}")
        _run(["schtasks", "/Change", "/TN", r["task"], "/ENABLE"])
        rc, out = _run(["schtasks", "/Run", "/TN", r["task"]])
        print(f"installed scheduled task {r['task']} (at logon, restarted within a minute if it stops); "
              + ("started." if rc == 0 else f"could not start it now ({out}); it starts at your next logon."))
        print(f"log: {log_path(role)}")
        return 0
    if paths.IS_MACOS:
        text, path = render_launchd_plist(role), plist_path(role)
        if dry_run:
            print(f"# {path}\n{text}")
            return 0
        ok, _bak = _check_existing_file(path, is_managed_launchd_plist, force, "overwrite")
        if not ok:
            return 1
        _write(path, text)
        os.makedirs(os.path.dirname(log_path(role)), exist_ok=True)
        _run(["launchctl", "bootout", _launchd_target(role)])
        rc, out = _run(["launchctl", "bootstrap", f"gui/{_uid()}", path])
        if rc != 0:
            return _fail(f"launchctl bootstrap failed: {out}")
        _run(["launchctl", "enable", _launchd_target(role)])
        _run(["launchctl", "kickstart", "-k", _launchd_target(role)])
        print(f"installed and started launchd agent {r['label']}\nlog: {log_path(role)}")
        return 0
    text, path = render_systemd_unit(role), unit_path(role)
    if dry_run:
        print(f"# {path}\n{text}")
        return 0
    ok, _bak = _check_existing_file(path, is_managed_systemd_unit, force, "overwrite")
    if not ok:
        return 1
    if not shutil.which("systemctl"):
        return _fail("systemctl not found. Run `bouncer %s` under your own supervisor instead." % " ".join(r["args"]))
    _write(path, text)
    _run(["systemctl", "--user", "daemon-reload"])
    rc, out = _run(["systemctl", "--user", "enable", "--now", r["unit"] + ".service"])
    if rc != 0:
        return _fail(f"systemctl could not enable the unit: {out}\nThe unit is at {path}; start it by hand with "
                     f"`systemctl --user enable --now {r['unit']}`.")
    print(f"installed and started {path}\nlogs: bouncer service logs{' --node' if role == 'node' else ''}")
    linger = _linger_state()
    if linger is False:
        print("note: the service stops when you log out. To keep it running without a login session (a headless node, "
              "or a server): sudo loginctl enable-linger " + getpass.getuser())
    return 0


def _linger_state():
    rc, out = _run(["loginctl", "show-user", getpass.getuser(), "-p", "Linger"])
    if rc != 0:
        return None
    return out.strip().endswith("=yes")


def uninstall(role, force=False):
    r = ROLES[role]
    if paths.IS_WINDOWS:
        exists, existing_xml = _query_windows_task(r["task"])
        if not exists:
            print("nothing to remove")
            return 0
        if not is_managed_task_xml(existing_xml):
            if not force:
                return _fail(f"scheduled task {r['task']} was not installed by Bouncer; refusing to remove it "
                             "(use --force to remove it with a backup)")
            _backup_windows_task(role, existing_xml)
        _run(["schtasks", "/End", "/TN", r["task"]])
        rc, out = _run(["schtasks", "/Delete", "/TN", r["task"], "/F"])
        print("removed scheduled task " + r["task"] if rc == 0 else f"nothing to remove ({out})")
        return 0
    if paths.IS_MACOS:
        p = plist_path(role)
        if os.path.islink(p):
            return _fail(f"{p} is a symlink (-> {os.readlink(p)}); refusing to remove it")
        if not os.path.exists(p):
            print("nothing to remove")
            return 0
        ok, _bak = _check_existing_file(p, is_managed_launchd_plist, force, "remove")
        if not ok:
            return 1
        _run(["launchctl", "bootout", _launchd_target(role)])
        os.remove(p)
        print("removed " + p)
        return 0
    p = unit_path(role)
    if os.path.islink(p):
        return _fail(f"{p} is a symlink (-> {os.readlink(p)}); refusing to remove it")
    if not os.path.exists(p):
        print("nothing to remove")
        return 0
    ok, _bak = _check_existing_file(p, is_managed_systemd_unit, force, "remove")
    if not ok:
        return 1
    _run(["systemctl", "--user", "disable", "--now", r["unit"] + ".service"])
    os.remove(p)
    _run(["systemctl", "--user", "daemon-reload"])
    print("removed " + p)
    return 0


def control(role, verb):
    """start | stop | restart"""
    r = ROLES[role]
    if not status_info(role)["installed"]:
        return _fail(f"not installed. Run `bouncer service install{' --node' if role == 'node' else ''}` first.")
    if paths.IS_WINDOWS:
        t = r["task"]
        if verb in ("stop", "restart"):
            _run(["schtasks", "/Change", "/TN", t, "/DISABLE"])        # or the once-a-minute trigger would start it again
            _run(["schtasks", "/End", "/TN", t])
        if verb in ("start", "restart"):
            _run(["schtasks", "/Change", "/TN", t, "/ENABLE"])
            rc, out = _run(["schtasks", "/Run", "/TN", t])
            if rc != 0:
                return _fail(out)
    elif paths.IS_MACOS:
        tgt = _launchd_target(role)
        if verb in ("stop", "restart"):
            _run(["launchctl", "bootout", tgt])
        if verb in ("start", "restart"):
            rc, out = _run(["launchctl", "bootstrap", f"gui/{_uid()}", plist_path(role)])
            if rc != 0 and "already" not in out.lower() and "5:" not in out:
                return _fail(f"launchctl: {out}")
            _run(["launchctl", "kickstart", tgt])
    else:
        rc, out = _run(["systemctl", "--user", verb, r["unit"] + ".service"])
        if rc != 0:
            return _fail(f"systemctl {verb} failed: {out}")
    print(f"{verb}: {r['what']}")
    return 0


def show_status(role):
    i = status_info(role)
    r = ROLES[role]
    print(f"{r['what']} service: " + ("installed" if i["installed"] else "NOT installed")
          + (", running" if i["running"] else ", not running") + (f" ({i['detail']})" if i["detail"] else ""))
    print(f"  where:    {i['where']}\n  endpoint: {i['endpoint']}")
    if role == "broker":
        from .. import client
        up = client.broker_up(0.5)
        print("  broker answers: " + ("yes" if up else "no"))
    if not i["installed"]:
        print(f"  install it with: bouncer service install{' --node' if role == 'node' else ''}")
    return 0 if i["installed"] and i["running"] else 1


def show_logs(role, lines=100, follow=False):
    if not paths.IS_WINDOWS and not paths.IS_MACOS:
        argv = ["journalctl", "--user", "-u", ROLES[role]["unit"] + ".service", "-n", str(lines), "--no-pager"] + (["-f"] if follow else [])
        try:
            return subprocess.call(argv)
        except FileNotFoundError:
            print("journalctl not found; this daemon logs to the service manager only", file=sys.stderr)
            return 1
    p = pathlib.Path(log_path(role))
    if not p.exists():
        print(f"no log yet at {p}", file=sys.stderr)
        return 1
    try:
        data = p.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
    except OSError as e:
        return _fail(str(e))
    print("\n".join(data))
    if follow:
        import time
        with open(p, encoding="utf-8", errors="replace") as f:
            f.seek(0, os.SEEK_END)
            try:
                while True:
                    ln = f.readline()
                    if ln:
                        sys.stdout.write(ln)
                        sys.stdout.flush()
                    else:
                        time.sleep(0.5)
            except KeyboardInterrupt:
                pass
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_run"] and len(argv) >= 3 and argv[1] in ROLES:      # the Windows task's entry point
        env_overrides = {}
        i = 3
        while i < len(argv):
            if argv[i] == "--env" and i + 1 < len(argv):
                k, sep, v = argv[i + 1].partition("=")
                if sep and k:
                    env_overrides[k] = v
                i += 2
            else:
                i += 1
        return run_logged(argv[1], argv[2], env=env_overrides)
    ap = argparse.ArgumentParser(prog="bouncer service", description="Run the broker (or a node with --node) as a per-user service.")
    ap.add_argument("action", choices=["install", "uninstall", "start", "stop", "restart", "status", "logs"])
    ap.add_argument("--node", action="store_true", help="the node runtime (`bouncer node serve`) instead of the broker")
    ap.add_argument("--dry-run", action="store_true", help="install: print the unit / plist / task XML and change nothing")
    ap.add_argument("--force", action="store_true", help="install/uninstall: overwrite or remove an existing unmanaged service (a backup is kept)")
    ap.add_argument("-n", "--lines", type=int, default=100, help="logs: how many lines")
    ap.add_argument("-f", "--follow", action="store_true", help="logs: keep following")
    a = ap.parse_args(argv)
    role = role_of(a.node)
    if a.action == "install":
        return install(role, a.dry_run, force=a.force)
    if a.action == "uninstall":
        return uninstall(role, force=a.force)
    if a.action in ("start", "stop", "restart"):
        return control(role, a.action)
    if a.action == "status":
        return show_status(role)
    return show_logs(role, a.lines, a.follow)


if __name__ == "__main__":
    sys.exit(main())
