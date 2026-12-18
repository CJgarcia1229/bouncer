"""`bouncer web` (the dashboard server) and `bouncer gui` (the same, opened as an app window).

Imports stay light: the server and the demo data source load only when used.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import webbrowser

__all__ = ["main", "gui_main", "open_app_window"]

LOOPBACK = "127.0.0.1"


# ---- opening an app window -------------------------------------------------------------------------------------
_LINUX_BROWSERS = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "brave-browser", "brave",
                   "microsoft-edge", "microsoft-edge-stable", "vivaldi")
_MAC_APPS = ("Google Chrome", "Brave Browser", "Microsoft Edge", "Chromium", "Vivaldi")


def _windows_browsers() -> list[str]:
    roots = [os.environ.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
    rel = (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe",
           r"BraveSoftware\Brave-Browser\Application\brave.exe", r"Chromium\Application\chrome.exe")
    found = [os.path.join(r, x) for x in rel for r in roots if r and os.path.isfile(os.path.join(r, x))]
    for exe in ("msedge", "chrome", "brave"):
        w = shutil.which(exe)
        if w and w not in found:
            found.append(w)
    return found


def app_window_commands(url: str) -> list[list[str]]:
    """Candidate commands that open `url` as a chromeless app window, best first. Empty when no chromium-family
    browser is found (the caller falls back to the default browser)."""
    flag = f"--app={url}"
    if os.name == "nt":
        return [[exe, flag] for exe in _windows_browsers()]
    if sys.platform == "darwin":
        out = []
        for app in _MAC_APPS:
            # macOS paths are POSIX paths whatever os.path is (keeps this testable on Windows too)
            if any(os.path.isdir(f"{d}/{app}.app") for d in ("/Applications", os.path.expanduser("~/Applications"))):
                out.append(["open", "-na", app, "--args", flag])
        return out
    return [[p, flag] for p in (shutil.which(n) for n in _LINUX_BROWSERS) if p]


def open_app_window(url: str) -> str:
    """Open `url` as an app window if a chromium-family browser exists, else in the default browser.
    Returns what was used ("app:<browser>", "browser" or "none")."""
    for cmd in app_window_commands(url):
        try:
            kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
            if os.name == "nt":
                kw["creationflags"] = 0x00000008 | 0x00000200      # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
            else:
                kw["start_new_session"] = True
            subprocess.Popen(cmd, **kw)
            return "app:" + os.path.basename(cmd[0] if cmd[0] != "open" else cmd[3])
        except OSError:
            continue
    try:
        return "browser" if webbrowser.open(url) else "none"
    except Exception:
        return "none"


def _auth_url(host: str, port: int, token: str | None) -> str:
    base = f"http://{'[' + host + ']' if ':' in host else host}:{port}"
    if token:
        return f"{base}/auth?token={urllib.parse.quote(token, safe='')}"
    return f"{base}/"


# ---- bouncer web -----------------------------------------------------------------------------------------------
def _parser(prog, with_serve_opts=True):
    p = argparse.ArgumentParser(prog=prog, description=(
        "Serve the Bouncer dashboard on 127.0.0.1." if with_serve_opts else
        "Open the Bouncer dashboard as an app window, starting `bouncer web` first when needed."))
    p.add_argument("--port", type=int, default=None, help="port (default: [web] port in the config, else 47811)")
    p.add_argument("--demo", action="store_true", help="serve synthetic data instead of talking to a broker")
    if with_serve_opts:
        p.add_argument("--host", default=LOOPBACK, help="loopback address to bind (default 127.0.0.1; others refused)")
        p.add_argument("--open", action="store_true", help="open the dashboard in an app window or browser")
        p.add_argument("-v", "--verbose", action="store_true", help="log every request")
    else:
        p.add_argument("--no-app", action="store_true", help="use the default browser, not a chromeless app window")
    return p


def main(argv=None) -> int:
    args = _parser("bouncer web").parse_args(list(sys.argv[1:] if argv is None else argv))
    from . import server
    port = args.port if args.port is not None else server.web_settings()["port"]
    source = None
    if args.demo:
        from . import demo
        source = demo.DemoSource()
    try:
        srv = server.make_server(args.host, port, source=source, verbose=args.verbose)
    except ValueError as e:
        print(f"bouncer web: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        who = "Bouncer's dashboard is already running there" if server.probe(port) else "something else is using it"
        print(f"bouncer web: cannot bind {args.host}:{port}: {e.strerror or e} ({who}).\n"
              f"Pick another port with --port, or set [web] port in the config.", file=sys.stderr)
        return 1
    host, bound = srv.server_address[:2]
    server.write_auth_file(bound, srv.auth_token)
    login_url = _auth_url(host, bound, srv.auth_token)
    print(f"Bouncer dashboard{' (demo data)' if args.demo else ''}: {login_url}\n"
          f"Token: {srv.auth_token}\nCtrl+C to stop.", flush=True)
    if args.open:
        open_app_window(login_url)
    try:
        srv.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.remove_auth_file(bound, expected_token=srv.auth_token)
        srv.server_close()
    return 0


# ---- bouncer gui -----------------------------------------------------------------------------------------------
def _spawn_web(port, demo):
    from .. import paths
    cmd = [sys.executable, "-m", "bouncer", "web", "--port", str(port)] + (["--demo"] if demo else [])
    log = open(paths.state_dir() / "web.log", "ab")
    kw = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200
    else:
        kw["start_new_session"] = True
    return subprocess.Popen(cmd, **kw), log.name


def gui_main(argv=None) -> int:
    args = _parser("bouncer gui", with_serve_opts=False).parse_args(list(sys.argv[1:] if argv is None else argv))
    from . import server
    port = args.port if args.port is not None else server.web_settings()["port"]
    health = server.probe(port)
    spawned = False
    if health is None:
        spawned = True
        proc, logname = _spawn_web(port, args.demo)
        deadline = time.time() + 8
        while time.time() < deadline and health is None:
            if proc.poll() is not None:
                break
            time.sleep(0.15)
            health = server.probe(port)
        if health is None:
            print(f"bouncer gui: the dashboard did not start on port {port}. See {logname}", file=sys.stderr)
            return 1
    elif bool(health.get("demo")) != bool(args.demo):
        print(f"bouncer gui: note: the dashboard already running on port {port} is "
              f"{'in demo mode' if health.get('demo') else 'live'}.", file=sys.stderr)
    auth = server.read_auth_file(port)
    if auth is None and spawned:
        deadline = time.time() + 1.5
        while time.time() < deadline and auth is None:
            time.sleep(0.05)
            auth = server.read_auth_file(port)
    token = auth["token"] if auth else None
    url = _auth_url(LOOPBACK, port, token)
    how = open_app_window(url) if not args.no_app else ("browser" if webbrowser.open(url) else "none")
    if how == "none":
        print(f"bouncer gui: could not open a browser. Open {url} yourself.", file=sys.stderr)
        return 1
    print(f"Bouncer dashboard: http://{LOOPBACK}:{port}/")
    return 0
