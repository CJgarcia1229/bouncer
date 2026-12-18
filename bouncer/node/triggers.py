"""Read-only game detection and occupancy sampling."""
from __future__ import annotations

from fnmatch import fnmatchcase
import os
from pathlib import Path
import sys
import time

from bouncer.platform import sysinfo


def _matches(name, glob):
    folded = name.casefold()
    pattern = glob.casefold()
    return fnmatchcase(folded, pattern) or (folded.endswith(".exe") and fnmatchcase(folded[:-4], pattern))


def _steam_app(ignored):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            app, _ = winreg.QueryValueEx(key, "RunningAppID")
            app = int(app)
            return f"Steam app {app}" if app and app not in ignored else None
    except (OSError, ValueError, TypeError):
        return None


def _steam_dir(path, excluded):
    parts = path.replace("\\", "/").casefold().split("/")
    for i in range(len(parts) - 2):
        if parts[i:i + 2] == ["steamapps", "common"] and parts[i + 2] not in excluded:
            return parts[i + 2] or None
    return None


def game(config, rows, managed=()):
    patterns = config.get("processes", [])
    excluded = {name.casefold() for name in config.get("steam_exclude_dirs", [])}
    if config.get("steam") and os.name == "nt":
        app = _steam_app(config.get("steam_ignore_appids", []))
        if app:
            return app
    for row in rows:
        if row.pid in managed:
            continue
        if any(_matches(name, pattern) for pattern in patterns
               for name in (row.name, os.path.basename(row.exe) if row.exe else row.name)):
            return row.name
        if config.get("steam") and os.name != "nt":
            for path in (row.exe, row.cwd):
                if directory := _steam_dir(path, excluded):
                    return f"Steam: {directory}"
    if config.get("steam") and sys.platform == "darwin":
        pid = None
        user_pids = {row.pid for row in rows if row.pid not in managed}
        output = sysinfo.command_output(["lsof", "-nP", "-d", "cwd", "-Fpn"], timeout=2)
        for line in output.splitlines():
            if line.startswith("p") and line[1:].isdecimal():
                pid = int(line[1:])
            if pid in user_pids and line.startswith("n") and (directory := _steam_dir(line[1:], excluded)):
                return f"Steam: {directory}"
    return None


class PauseTrigger:
    def __init__(self):
        self.active = False
        self.what = self.since = self.quiet_since = None

    def update(self, what, now, config):
        before = self.view()
        if what:
            if not self.active and not self.holds(now, config):
                self.since = now
            self.active, self.what, self.quiet_since = True, what, None
        elif self.active:
            self.active, self.quiet_since = False, now
        return before != self.view()

    def holds(self, now, config):
        return self.active or (self.quiet_since is not None and
                               now - self.quiet_since < config.get("quiet_min", 20) * 60)

    def escalate(self, now, config, free_gb):
        return self.active and (now - self.since >= config.get("escalate_min", 10) * 60 or
                                (free_gb is not None and free_gb < config.get("escalate_mem_free_gb", 8)))

    def view(self):
        return {"active": self.active, "what": self.what, "since": self.since, "quiet_since": self.quiet_since}


def _linux_lock_owners(st):
    key = (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
    owners = set()
    try:
        with open("/proc/locks") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 8 or parts[1] == "->":
                    continue
                dev = parts[5].split(":")
                if len(dev) == 3 and (int(dev[0], 16), int(dev[1], 16), int(dev[2])) == key:
                    owners.add(int(parts[4]))
    except (OSError, ValueError):
        pass
    return owners


def _linux_openers(st, rows, end):
    owners = set()
    for row in rows:
        if time.monotonic() >= end:
            break
        try:
            with os.scandir(f"/proc/{row.pid}/fd") as entries:
                for fd in entries:
                    try:
                        opened = fd.stat(follow_symlinks=True)
                    except OSError:
                        continue
                    if (opened.st_dev, opened.st_ino) == (st.st_dev, st.st_ino):
                        owners.add(row.pid)
                        break
        except OSError:
            continue
    return owners


def _lockfile(path, rows, managed, end):
    if not path.is_file():
        return False
    if os.name == "nt":
        from bouncer.platform.windows import locked_by_unmanaged
        return locked_by_unmanaged(path, managed)
    import fcntl
    try:
        with path.open("rb") as f:
            st = os.fstat(f.fileno())
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                flocked = False
            except BlockingIOError:
                flocked = True
    except OSError:
        return False
    if sys.platform.startswith("linux"):
        owners = _linux_lock_owners(st)
        if not owners:
            owners = _linux_openers(st, rows, end)
        owners.discard(os.getpid())
        return bool(owners - managed) if owners else flocked
    output = sysinfo.command_output(["lsof", "-t", "--", str(path)], timeout=1)
    owners = {int(pid) for pid in output.split() if pid.isdecimal()} - {os.getpid()}
    return bool(owners - managed) if owners else flocked


def occupancy(rules, worktrees, rows, managed=(), timeout=4):
    managed = set(managed)
    slots, locked, matched = {}, set(), []
    end = time.monotonic() + timeout
    for index, rule in enumerate(rules):
        if time.monotonic() >= end:
            break
        if pattern := rule.get("process"):
            for row in rows:
                if row.pid not in managed and _matches(row.name, pattern):
                    for slot in rule.get("slots", []):
                        slots[slot] = slots.get(slot, 0) + 1
                    matched.append({"rule": index, "name": row.name, "pid": row.pid})
        if relative := rule.get("lockfile"):
            for worktree in worktrees:
                if time.monotonic() >= end:
                    break
                root = Path(worktree).resolve()
                path = (root / relative).resolve()
                if path.is_relative_to(root) and _lockfile(path, rows, managed, end):
                    locked.add(worktree)
    return {"slots": slots, "worktrees_locked": sorted(locked), "matched": matched}
