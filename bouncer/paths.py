"""Where Bouncer keeps things on each OS, and how clients find the broker and the node daemon.

Environment overrides (handy for tests and for running several instances):
  BOUNCER_HOME      state directory (db, logs, tokens, sockets when on POSIX)
  BOUNCER_CONFIG    config file path
  BOUNCER_ENDPOINT  broker endpoint, "unix:/path" or "tcp:127.0.0.1:PORT"
  BOUNCER_NODE_ENDPOINT  node daemon endpoint, same syntax
"""
from __future__ import annotations

import os
import pathlib
import secrets
import stat
import sys

IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

DEFAULT_BROKER_PORT = 47810
DEFAULT_WEB_PORT = 47811
DEFAULT_NODE_PORT = 47812


def os_name() -> str:
    return "windows" if IS_WINDOWS else "macos" if IS_MACOS else "linux"


def _env_path(name):
    v = os.environ.get(name)
    return pathlib.Path(v).expanduser() if v else None


def ensure_private_dir(path: pathlib.Path) -> pathlib.Path:
    """Create a directory (and missing parents) with mode 0o700 on POSIX."""
    p = pathlib.Path(path)
    existed = p.exists()
    if not IS_WINDOWS:
        p.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not existed:
            try:
                os.chmod(p, 0o700)
            except OSError:
                pass
    else:
        p.mkdir(parents=True, exist_ok=True)
    return p


def chmod_private(path, mode=0o600):
    if IS_WINDOWS:
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def state_dir() -> pathlib.Path:
    p = _env_path("BOUNCER_HOME")
    if p is None:
        if IS_WINDOWS:
            base = os.environ.get("LOCALAPPDATA") or str(pathlib.Path.home() / "AppData" / "Local")
            p = pathlib.Path(base) / "bouncer"
        elif IS_MACOS:
            p = pathlib.Path.home() / "Library" / "Application Support" / "bouncer" / "state"
        else:
            base = os.environ.get("XDG_STATE_HOME") or str(pathlib.Path.home() / ".local" / "state")
            p = pathlib.Path(base) / "bouncer"
    return ensure_private_dir(p)


def config_dir() -> pathlib.Path:
    if IS_WINDOWS:
        base = os.environ.get("APPDATA") or str(pathlib.Path.home() / "AppData" / "Roaming")
        return pathlib.Path(base) / "bouncer"
    if IS_MACOS:
        return pathlib.Path.home() / "Library" / "Application Support" / "bouncer"
    base = os.environ.get("XDG_CONFIG_HOME") or str(pathlib.Path.home() / ".config")
    return pathlib.Path(base) / "bouncer"


def config_path() -> pathlib.Path:
    """$BOUNCER_CONFIG, else <BOUNCER_HOME>/bouncer.toml when BOUNCER_HOME is set and that file exists, else the
    per-user config dir."""
    p = _env_path("BOUNCER_CONFIG")
    if p:
        return p
    h = _env_path("BOUNCER_HOME")
    if h and (h / "bouncer.toml").exists():
        return h / "bouncer.toml"
    return config_dir() / "bouncer.toml"


def db_path() -> pathlib.Path:
    return state_dir() / "bouncer.db"


def node_dir() -> pathlib.Path:
    return ensure_private_dir(state_dir() / "node")


def denials_path() -> pathlib.Path:
    return state_dir() / "hook-denials.jsonl"


def skills_source_dir() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parent / "skills"


# ---- endpoints -------------------------------------------------------------------------------------------------
class Endpoint:
    """A parsed endpoint. kind is "unix" (path) or "tcp" (host, port, token_path)."""

    def __init__(self, kind, path=None, host=None, port=None, token_path=None):
        self.kind, self.path, self.host, self.port, self.token_path = kind, path, host, port, token_path

    def token(self) -> str | None:
        if self.kind != "tcp" or not self.token_path:
            return None
        try:
            return pathlib.Path(self.token_path).read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    def __str__(self):
        return f"unix:{self.path}" if self.kind == "unix" else f"tcp:{self.host}:{self.port}"

    def __repr__(self):
        return f"Endpoint({self})"


def parse_endpoint(spec: str, token_path) -> Endpoint:
    spec = spec.strip()
    if spec.startswith("unix:"):
        if IS_WINDOWS:
            raise ValueError("unix: endpoints are not supported on Windows; use tcp:127.0.0.1:PORT")
        return Endpoint("unix", path=os.path.expanduser(spec[5:]))
    if spec.startswith("tcp:"):
        hostport = spec[4:]
        host, _, port = hostport.rpartition(":")
        if host not in ("127.0.0.1", "localhost", "::1", "[::1]"):
            raise ValueError(f"refusing non-loopback endpoint {spec!r}: Bouncer never listens on the network")
        return Endpoint("tcp", host="127.0.0.1" if host == "localhost" else host.strip("[]"), port=int(port),
                        token_path=str(token_path))
    raise ValueError(f"endpoint must start with unix: or tcp:, not {spec!r}")


def _runtime_dir() -> pathlib.Path:
    if _env_path("BOUNCER_HOME"):
        return state_dir()
    rt = os.environ.get("XDG_RUNTIME_DIR")
    if rt and os.path.isdir(rt):
        return pathlib.Path(rt)
    return state_dir()


def _config_listen() -> str | None:
    """Prefer the endpoint accepted by the daemon over unaccepted configuration edits."""
    import tomllib

    for path in (state_dir() / "config.last-good.toml", config_path()):
        try:
            with path.open("rb") as f:
                listen = tomllib.load(f).get("broker", {}).get("listen", "auto")
            if isinstance(listen, str) and listen:
                return listen
        except (OSError, ValueError, AttributeError):
            continue
    return None


SUN_PATH_MAX = 100      # sockaddr_un.sun_path is 104 (macOS) / 108 (Linux) bytes incl. NUL; keep a margin


def _verified_uid_dir(parent: str) -> str:
    uid = os.getuid()
    d = os.path.join(parent, f"bouncer-uid-{uid}")
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(f"refusing non-directory socket dir {d}")
    if st.st_uid != uid:
        raise PermissionError(f"socket dir {d} is owned by uid {st.st_uid}, expected {uid}")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(d, 0o700)
        st = os.lstat(d)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or stat.S_IMODE(st.st_mode) != 0o700:
            raise PermissionError(f"socket dir {d} does not have private 0700 permissions")
    return d


def verify_unix_socket(path: str) -> None:
    """Verify a unix socket is a real socket owned by the current user before connecting."""
    if IS_WINDOWS:
        return
    st = os.lstat(path)
    if not stat.S_ISSOCK(st.st_mode):
        raise OSError(f"endpoint is not a unix socket: {path}")
    uid = os.getuid()
    if st.st_uid != uid:
        raise PermissionError(f"refusing to connect to unix socket {path} owned by uid {st.st_uid} (expected {uid})")


def _short_socket(path: pathlib.Path) -> str:
    """A unix socket path that fits sun_path. Too-long paths (deep BOUNCER_HOME) move to a short, stable name derived
    from the full path, in $XDG_RUNTIME_DIR or a private per-uid 0700 directory under temp."""
    p = str(path)
    if len(os.fsencode(p)) <= SUN_PATH_MAX:
        return p
    import hashlib
    import tempfile
    tag = hashlib.sha256(os.fsencode(p)).hexdigest()[:12]
    fname = f"bouncer-{tag}-{path.name}"
    rt = os.environ.get("XDG_RUNTIME_DIR")
    if rt:
        try:
            st = os.stat(rt)
            cand = os.path.join(rt, fname)
            if (stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()
                    and (stat.S_IMODE(st.st_mode) & 0o077) == 0
                    and len(os.fsencode(cand)) <= SUN_PATH_MAX):
                return cand
        except OSError:
            pass
    tmp = tempfile.gettempdir()
    base = _verified_uid_dir(tmp)
    cand = os.path.join(base, fname)
    if len(os.fsencode(cand)) > SUN_PATH_MAX and tmp != "/tmp" and os.path.isdir("/tmp"):
        base = _verified_uid_dir("/tmp")
        cand = os.path.join(base, fname)
    return cand


def broker_endpoint(listen: str | None = None) -> Endpoint:
    token = state_dir() / "token"
    spec = os.environ.get("BOUNCER_ENDPOINT") or listen or _config_listen()
    if spec and spec != "auto":
        return parse_endpoint(spec, token)
    if IS_WINDOWS:
        return Endpoint("tcp", host="127.0.0.1", port=DEFAULT_BROKER_PORT, token_path=str(token))
    return Endpoint("unix", path=_short_socket(_runtime_dir() / "bouncer.sock"))


def node_endpoint() -> Endpoint:
    token = node_dir() / "token"
    spec = os.environ.get("BOUNCER_NODE_ENDPOINT")
    if spec:
        return parse_endpoint(spec, token)
    if IS_WINDOWS:
        return Endpoint("tcp", host="127.0.0.1", port=DEFAULT_NODE_PORT, token_path=str(token))
    return Endpoint("unix", path=_short_socket(node_dir() / "node.sock"))


def ensure_token(path) -> str:
    """Create (once) and return a random token file readable only by this user."""
    path = pathlib.Path(path)
    try:
        t = path.read_text(encoding="utf-8").strip()
        if t:
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(t)
    os.replace(tmp, path)
    if IS_WINDOWS:
        _restrict_windows_acl(path)
    return t


def _restrict_windows_acl(path):
    """Best effort: limit the token file to the current user (icacls). The per-user %LOCALAPPDATA% is already private."""
    try:
        import subprocess
        user = os.environ.get("USERNAME")
        if user:
            subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
                           capture_output=True, timeout=10, check=False)
    except Exception:
        pass
