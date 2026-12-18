"""Windows Job Objects and process telemetry using the Win32 and NT APIs."""
from __future__ import annotations

from contextlib import ExitStack, suppress
import ctypes as C
from ctypes import wintypes as W
import os
from pathlib import Path
import subprocess
import sys
import time

if __package__:
    from .base import Backend, Job
    from .posix import GB, Process, read_receipt
else:
    # The holder uses the same bindings and is started by absolute path.
    Backend = Job = object

if os.name == "nt":
    import msvcrt

PTR = C.c_void_p
SIZE = C.c_size_t
DWORD = W.DWORD
HANDLE = W.HANDLE
BOOL = W.BOOL
FILETIME = W.FILETIME
U64 = C.c_uint64
INVALID_HANDLE = C.c_void_p(-1).value
QUERY = 0x1000
SYNCHRONIZE = 0x100000
THREAD_QUERY = 0x0800
THREAD_SUSPEND_RESUME = 0x0002
JOB_ACCESS = 0x001F001F
ERROR_ACCESS_DENIED = 5
ERROR_MORE_DATA = 234
JOB_LIMIT_BREAKAWAY_OK = 0x00000800
JOB_LIMIT_SILENT_BREAKAWAY_OK = 0x00001000
JOB_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
WAIT_OBJECT = 0
WAIT_TIMEOUT = 258
INFINITE = 0xFFFFFFFF
CREATE_SUSPENDED = 4
NEW_GROUP = 0x200
UNICODE_ENV = 0x400
BREAKAWAY = 0x01000000
NO_WINDOW = 0x08000000
EXTENDED_STARTUP = 0x80000
BELOW_NORMAL = 0x4000


class StartInfo(C.Structure):
    _fields_ = [("cb", DWORD), ("reserved", W.LPWSTR), ("desktop", W.LPWSTR), ("title", W.LPWSTR),
                *[(name, DWORD) for name in ("x", "y", "width", "height", "cols", "rows", "fill", "flags")],
                ("show", W.WORD), ("reserved_size", W.WORD), ("reserved_ptr", PTR),
                ("stdin", HANDLE), ("stdout", HANDLE), ("stderr", HANDLE)]


class StartInfoEx(C.Structure):
    _fields_ = [("info", StartInfo), ("attributes", PTR)]


class ProcInfo(C.Structure):
    _fields_ = [("process", HANDLE), ("thread", HANDLE), ("pid", DWORD), ("tid", DWORD)]


class BasicLimits(C.Structure):
    _fields_ = [("process_time", C.c_int64), ("job_time", C.c_int64), ("flags", DWORD),
                ("min_ws", SIZE), ("max_ws", SIZE), ("active_count", DWORD),
                ("affinity", SIZE), ("priority_class", DWORD), ("scheduling_class", DWORD)]


class ExtendedLimits(C.Structure):
    _fields_ = [("basic", BasicLimits), ("io", U64 * 6), ("process_memory", SIZE),
                ("job_limit", SIZE), ("peak_process", SIZE), ("peak_job", SIZE)]


class JobMemory(C.Structure):
    _fields_ = [("current", U64), ("peak", U64)]


class CpuRate(C.Structure):
    _fields_ = [("flags", DWORD), ("rate", DWORD)]


class Performance(C.Structure):
    _fields_ = [("cb", DWORD), *[(name, SIZE) for name in
                 ("commit", "limit", "peak", "physical", "available", "cache", "kernel", "paged", "nonpaged", "page")],
                ("handles", DWORD), ("processes", DWORD), ("threads", DWORD)]


class Physical(C.Structure):
    _fields_ = [("length", DWORD), ("load", DWORD), *[(name, U64) for name in
                ("total", "available", "page_total", "page_available", "virtual", "virtual_available", "extended")]]


class ProcessEntry(C.Structure):
    _fields_ = [("size", DWORD), ("usage", DWORD), ("pid", DWORD), ("heap", SIZE), ("module", DWORD),
                ("threads", DWORD), ("parent", DWORD), ("priority", W.LONG), ("flags", DWORD),
                ("exe", W.WCHAR * 260)]


class ThreadEntry(C.Structure):
    _fields_ = [("size", DWORD), ("usage", DWORD), ("tid", DWORD), ("pid", DWORD),
                ("base_priority", W.LONG), ("delta_priority", W.LONG), ("flags", DWORD)]


class ProcessMemory(C.Structure):
    _fields_ = [("cb", DWORD), ("faults", DWORD), *[(name, SIZE) for name in
                ("peak_ws", "ws", "peak_paged", "paged", "peak_nonpaged", "nonpaged",
                 "pagefile", "peak_pagefile", "private")]]


class LockProcess(C.Structure):
    _fields_ = [("pid", DWORD), ("start", FILETIME)]


class LockApplication(C.Structure):
    _fields_ = [("process", LockProcess), ("name", W.WCHAR * 256), ("service", W.WCHAR * 64),
                ("type", C.c_int), ("status", W.ULONG), ("session", DWORD), ("restartable", BOOL)]


def _bind(dll, name, result, *args):
    func = getattr(dll, name)
    func.restype = result
    func.argtypes = args
    return func


if os.name == "nt":
    kernel = C.WinDLL("kernel32", use_last_error=True)
    psapi = C.WinDLL("psapi", use_last_error=True)
    ntdll = C.WinDLL("ntdll", use_last_error=True)
    close_handle = _bind(kernel, "CloseHandle", BOOL, HANDLE)
    create_job = _bind(kernel, "CreateJobObjectW", HANDLE, PTR, W.LPCWSTR)
    open_job = _bind(kernel, "OpenJobObjectW", HANDLE, DWORD, BOOL, W.LPCWSTR)
    query_job = _bind(kernel, "QueryInformationJobObject", BOOL, HANDLE, C.c_int, PTR, DWORD, PTR)
    set_job = _bind(kernel, "SetInformationJobObject", BOOL, HANDLE, C.c_int, PTR, DWORD)
    assign_job = _bind(kernel, "AssignProcessToJobObject", BOOL, HANDLE, HANDLE)
    terminate_job = _bind(kernel, "TerminateJobObject", BOOL, HANDLE, DWORD)
    is_in_job = _bind(kernel, "IsProcessInJob", BOOL, HANDLE, HANDLE, C.POINTER(BOOL))
    create_process = _bind(kernel, "CreateProcessW", BOOL, W.LPCWSTR, W.LPWSTR, PTR, PTR, BOOL, DWORD,
                           PTR, W.LPCWSTR, PTR, C.POINTER(ProcInfo))
    current_process = _bind(kernel, "GetCurrentProcess", HANDLE)
    duplicate = _bind(kernel, "DuplicateHandle", BOOL, HANDLE, HANDLE, HANDLE, C.POINTER(HANDLE), DWORD, BOOL, DWORD)
    open_process = _bind(kernel, "OpenProcess", HANDLE, DWORD, BOOL, DWORD)
    terminate_process = _bind(kernel, "TerminateProcess", BOOL, HANDLE, DWORD)
    proc_times = _bind(kernel, "GetProcessTimes", BOOL, HANDLE, *([C.POINTER(FILETIME)] * 4))
    wait_handle = _bind(kernel, "WaitForSingleObject", DWORD, HANDLE, DWORD)
    exit_code = _bind(kernel, "GetExitCodeProcess", BOOL, HANDLE, C.POINTER(DWORD))
    open_thread = _bind(kernel, "OpenThread", HANDLE, DWORD, BOOL, DWORD)
    thread_pid = _bind(kernel, "GetProcessIdOfThread", DWORD, HANDLE)
    resume_thread = _bind(kernel, "ResumeThread", DWORD, HANDLE)
    std_handle = _bind(kernel, "GetStdHandle", HANDLE, DWORD)
    init_attributes = _bind(kernel, "InitializeProcThreadAttributeList", BOOL, PTR, DWORD, DWORD, C.POINTER(SIZE))
    update_attributes = _bind(kernel, "UpdateProcThreadAttribute", BOOL, PTR, DWORD, SIZE, PTR, SIZE, PTR, PTR)
    delete_attributes = _bind(kernel, "DeleteProcThreadAttributeList", None, PTR)
    nt_suspend = _bind(ntdll, "NtSuspendProcess", C.c_long, HANDLE)
    nt_resume = _bind(ntdll, "NtResumeProcess", C.c_long, HANDLE)
    nt_thread_info = _bind(ntdll, "NtQueryInformationThread", C.c_long, HANDLE, C.c_int, PTR, DWORD, PTR)
    ctrl_event = _bind(kernel, "GenerateConsoleCtrlEvent", BOOL, DWORD, DWORD)
    sys_times = _bind(kernel, "GetSystemTimes", BOOL, *([C.POINTER(FILETIME)] * 3))
    sys_ticks = _bind(kernel, "GetTickCount64", U64)
    sys_physical = _bind(kernel, "GlobalMemoryStatusEx", BOOL, C.POINTER(Physical))
    sys_performance = _bind(psapi, "GetPerformanceInfo", BOOL, C.POINTER(Performance), DWORD)
    snapshot_procs = _bind(kernel, "CreateToolhelp32Snapshot", HANDLE, DWORD, DWORD)
    first_proc = _bind(kernel, "Process32FirstW", BOOL, HANDLE, C.POINTER(ProcessEntry))
    next_proc = _bind(kernel, "Process32NextW", BOOL, HANDLE, C.POINTER(ProcessEntry))
    first_thread = _bind(kernel, "Thread32First", BOOL, HANDLE, C.POINTER(ThreadEntry))
    next_thread = _bind(kernel, "Thread32Next", BOOL, HANDLE, C.POINTER(ThreadEntry))
    process_memory = _bind(psapi, "GetProcessMemoryInfo", BOOL, HANDLE, C.POINTER(ProcessMemory), DWORD)
    execution_state = _bind(kernel, "SetThreadExecutionState", DWORD, DWORD)
    open_file = _bind(kernel, "CreateFileW", HANDLE, W.LPCWSTR, DWORD, DWORD, PTR, DWORD, DWORD, HANDLE)


def _last_error():
    return C.get_last_error()


def _check(ok):
    if not ok:
        err = _last_error()
        if hasattr(C, "WinError"):
            raise C.WinError(err)
        raise OSError(err, f"Win32 error {err}")
    return ok


def parent_job_risk() -> str | None:
    """Return an actionable diagnostic if this process is inside a parent Windows Job Object with
    KILL_ON_JOB_CLOSE and without BREAKAWAY_OK/SILENT_BREAKAWAY_OK (or whose limits cannot be queried)."""
    in_job = BOOL()
    if not is_in_job(current_process(), None, C.byref(in_job)) or not in_job.value:
        return None
    limits = ExtendedLimits()
    if not query_job(None, 9, C.byref(limits), C.sizeof(limits), None):
        return ("parent Windows Job Object limits could not be queried; detached children may be "
                "terminated when the parent exits")
    flags = limits.basic.flags
    if (flags & JOB_LIMIT_KILL_ON_JOB_CLOSE) and not (flags & (JOB_LIMIT_BREAKAWAY_OK | JOB_LIMIT_SILENT_BREAKAWAY_OK)):
        return ("current process is inside a Windows Job Object with KILL_ON_JOB_CLOSE and without "
                "BREAKAWAY_OK; detached jobs cannot survive parent exit (run the node as a Windows "
                "service or scheduled task outside this job)")
    return None


def _filetime(value):
    return (value.dwHighDateTime << 32) | value.dwLowDateTime


def _start(handle):
    times = [FILETIME() for _ in range(4)]
    return _filetime(times[0]) if proc_times(handle, *(C.byref(t) for t in times)) else None


def _job_pids(handle):
    count = 32
    while True:
        data = C.create_string_buffer(8 + count * C.sizeof(SIZE))
        if query_job(handle, 3, data, C.sizeof(data), None):
            actual = DWORD.from_buffer(data, 4).value
            return [int(pid) for pid in (SIZE * actual).from_buffer(data, 8)]
        if C.get_last_error() != ERROR_MORE_DATA:
            _check(False)
        count = max(count * 2, DWORD.from_buffer(data).value)


def _read_exit(handle):
    code = DWORD()
    if handle and wait_handle(handle, 0) == WAIT_OBJECT and exit_code(handle, C.byref(code)):
        return C.c_int32(code.value).value
    return None


def _duplicate(handle, files):
    new = HANDLE()
    current = current_process()
    _check(duplicate(current, handle, current, C.byref(new), 0, True, 2))
    files.callback(close_handle, new)
    return new.value


def _create(argv, cwd, env, flags, handles=(), standard=(), *, require_breakaway=False):
    with ExitStack() as files:
        si = StartInfoEx()
        si.info.cb = C.sizeof(StartInfo)
        if standard:
            si.info.flags = 0x100
            si.info.stdin, si.info.stdout, si.info.stderr = standard
        if handles:
            n = SIZE()
            init_attributes(None, 1, 0, C.byref(n))
            attrs = C.create_string_buffer(n.value)
            _check(init_attributes(attrs, 1, 0, C.byref(n)))
            files.callback(delete_attributes, attrs)
            handle_list = (HANDLE * len(handles))(*handles)
            _check(update_attributes(attrs, 0, 0x20002, handle_list, C.sizeof(handle_list), None, None))
            si.info.cb = C.sizeof(si)
            si.attributes = C.addressof(attrs)
            flags |= EXTENDED_STARTUP
        # list2cmdline follows the Windows argv convention. Batch shims supply their own command tail.
        cmdline = argv if isinstance(argv, str) else subprocess.list2cmdline(argv)
        env_block = None
        if env is not None:
            env_block = C.create_unicode_buffer("\0".join(f"{k}={v}" for k, v in
                                                          sorted(env.items(), key=lambda pair: pair[0].upper())) + "\0")
            flags |= UNICODE_ENV
        pi = ProcInfo()
        def start(options):
            return create_process(None, C.create_unicode_buffer(cmdline), None, None, bool(handles),
                                  options, env_block, cwd, C.byref(si), C.byref(pi))
        ok = start(flags | BREAKAWAY)
        if not ok and _last_error() == ERROR_ACCESS_DENIED:
            if require_breakaway:
                risk = parent_job_risk()
                if risk:
                    raise PermissionError(f"detached breakaway refused by parent Job Object: {risk}")
            ok = start(flags)
        _check(ok)
        return pi


def _start_holder(job, process, receipt, *, detached=False):
    with ExitStack() as files:
        handles = [_duplicate(job, files), _duplicate(process, files)]
        argv = [sys.executable, str(Path(__file__).resolve()), "--hold", *map(str, handles), receipt or ""]
        info = _create(argv, None, None, NO_WINDOW, handles, require_breakaway=detached)
        close_handle(info.thread)
        return info.process, info.pid


def _hold(job, process, receipt):
    try:
        wait_handle(process, INFINITE)
        if receipt and (code := _read_exit(process)) is not None:
            path = Path(receipt)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(str(code), encoding="ascii")
            tmp.replace(path)
        while _job_pids(job):
            time.sleep(0.25)
    finally:
        close_handle(process)
        close_handle(job)


def _private_bytes(process):
    info = ProcessMemory()
    info.cb = C.sizeof(info)
    if process_memory(process, C.byref(info), C.sizeof(info)):
        return info.private
    return 0


def processes():
    snap = snapshot_procs(2, 0)
    if snap in (None, INVALID_HANDLE):
        return []
    rows = []
    try:
        entry = ProcessEntry()
        entry.size = C.sizeof(entry)
        ok = first_proc(snap, C.byref(entry))
        while ok:
            handle = open_process(QUERY | 0x400 | 0x10, False, entry.pid)
            size = 0
            if handle:
                try:
                    size = _private_bytes(handle)
                finally:
                    close_handle(handle)
            rows.append(Process(entry.pid, entry.exe, size))
            ok = next_proc(snap, C.byref(entry))
    finally:
        close_handle(snap)
    return rows


def _suspend_counts(pids):
    counts = {}
    snapshot = snapshot_procs(4, 0)
    if snapshot in (None, INVALID_HANDLE):
        return counts
    try:
        entry = ThreadEntry()
        entry.size = C.sizeof(entry)
        valid = first_thread(snapshot, C.byref(entry))
        while valid:
            pid = entry.pid
            if pid in pids and counts.get(pid) != 0:
                thread = open_thread(THREAD_QUERY, False, entry.tid)
                if thread:
                    try:
                        count = DWORD()
                        if thread_pid(thread) == pid and nt_thread_info(thread, 35, C.byref(count), C.sizeof(count), None) >= 0:
                            counts[pid] = min(counts.get(pid, count.value), count.value)
                    finally:
                        close_handle(thread)
            entry.size = C.sizeof(entry)
            valid = next_thread(snapshot, C.byref(entry))
        return counts
    finally:
        close_handle(snapshot)


def _file_users(path):
    rm = C.WinDLL("rstrtmgr", use_last_error=True)
    start_session = _bind(rm, "RmStartSession", DWORD, C.POINTER(DWORD), DWORD, W.LPWSTR)
    end_session = _bind(rm, "RmEndSession", DWORD, DWORD)
    register = _bind(rm, "RmRegisterResources", DWORD, DWORD, W.UINT, C.POINTER(W.LPCWSTR),
                     W.UINT, C.POINTER(LockProcess), W.UINT, C.POINTER(W.LPCWSTR))
    get_list = _bind(rm, "RmGetList", DWORD, DWORD, C.POINTER(W.UINT), C.POINTER(W.UINT),
                     C.POINTER(LockApplication), C.POINTER(DWORD))
    session = DWORD()
    if start_session(C.byref(session), 0, C.create_unicode_buffer(33)):
        return set()
    try:
        if register(session, 1, (W.LPCWSTR * 1)(str(path)), 0, None, 0, None):
            return set()
        needed, count, reasons = W.UINT(), W.UINT(), DWORD()
        apps = None
        for _ in range(3):
            result = get_list(session, C.byref(needed), C.byref(count), apps, C.byref(reasons))
            if result == 0:
                return {apps[i].process.pid for i in range(count.value)}
            if result != ERROR_MORE_DATA or not needed.value:
                break
            apps = (LockApplication * needed.value)()
            count.value = len(apps)
        return set()
    finally:
        end_session(session)


def locked_by_unmanaged(path, managed):
    handle = open_file(str(path), 0x40000000, 0, None, 3, 0x80, None)
    if handle != INVALID_HANDLE:
        if handle:
            close_handle(handle)
        return False
    if C.get_last_error() not in (32, 33):
        return False
    if not managed:
        return True
    try:
        owners = _file_users(path)
    except OSError:
        owners = set()
    return bool(owners - managed) if owners else True


class WindowsJob(Job):
    def __init__(self, handle, process, ref, holder=None):
        self.handle = handle
        self.process = process
        self.holder = holder
        self.ref = ref
        self.pid = ref["pid"]
        self.peak = 0.0
        self._suspended = {}

    def close(self):
        if self.holder:
            with suppress(OSError):
                if self.ref.get("exit_file") and not self.alive():
                    wait_handle(self.holder, 2000)
            close_handle(self.holder)
            self.holder = None
        if self.process:
            close_handle(self.process)
            self.process = None
        if self.handle:
            close_handle(self.handle)
            self.handle = None

    def __del__(self):
        self.close()

    def poll(self):
        code = _read_exit(self.process)
        if code is None and self.ref.get("exit_file"):
            return read_receipt(self.ref["exit_file"])
        return code

    def wait(self, timeout=None):
        if self.process:
            ms = INFINITE if timeout is None else min(INFINITE - 1, max(0, int(timeout * 1000)))
            result = wait_handle(self.process, ms)
            if result == WAIT_TIMEOUT:
                return None
            _check(result == WAIT_OBJECT)
            return self.poll()
        end = None if timeout is None else time.monotonic() + timeout
        while self.alive() and self.poll() is None:
            if end is not None and time.monotonic() >= end:
                return None
            time.sleep(0.05)
        code = self.poll()
        return code if code is not None else -1

    def pids(self):
        return _job_pids(self.handle) if self.handle else []

    def alive(self):
        return bool(self.pids())

    def memory_gb(self):
        current = peak = 0
        info = JobMemory()
        if query_job(self.handle, 28, C.byref(info), C.sizeof(info), None):
            current, peak = info.current, info.peak
        else:
            limits = ExtendedLimits()
            if query_job(self.handle, 9, C.byref(limits), C.sizeof(limits), None):
                peak = limits.peak_job
            for pid in self.pids():
                handle = open_process(QUERY | 0x400 | 0x10, False, pid)
                if handle:
                    try:
                        member = BOOL()
                        if is_in_job(handle, self.handle, C.byref(member)) and member.value:
                            current += _private_bytes(handle)
                    finally:
                        close_handle(handle)
        self.peak = max(self.peak, current / GB, peak / GB)
        return current / GB, self.peak

    def _freeze_processes(self, freeze):
        recorded = self._suspended
        current = set()
        for _ in range(3 if freeze else 6):
            current = set(self.pids())
            if not current:
                break
            counts = _suspend_counts(current)
            if not self._freeze_pass(freeze, recorded, current, counts):
                break
        else:
            if not freeze and any(_suspend_counts(set(self.pids())).values()):
                raise OSError("job processes are still suspended")
        for key in list(recorded):
            if int(key) not in current:
                recorded.pop(key)

    def _freeze_pass(self, freeze, recorded, current, counts):
        changed = False
        for pid in current:
            handle = open_process(QUERY | SYNCHRONIZE | 0x0800, False, pid)
            if not handle:
                if pid in self.pids():
                    _check(False)
                continue
            try:
                member = BOOL()
                if wait_handle(handle, 0) != WAIT_TIMEOUT or not is_in_job(handle, self.handle, C.byref(member)) or not member.value:
                    continue
                start = _start(handle)
                if start is None:
                    raise OSError(f"cannot verify process {pid}")
                key = str(pid)
                # The durable intent may have survived a crash after the native call. Read the
                # actual count before incrementing or decrementing it again.
                count = counts.get(pid, int(recorded.get(key) == start))
                if freeze:
                    if count == 0:
                        if nt_suspend(handle) < 0 and wait_handle(handle, 0) == WAIT_TIMEOUT:
                            raise OSError(f"cannot suspend process {pid}")
                        changed = True
                    recorded[key] = start
                else:
                    if count > 0:
                        if nt_resume(handle) < 0 and wait_handle(handle, 0) == WAIT_TIMEOUT:
                            raise OSError(f"cannot resume process {pid}")
                        changed = True
                    recorded.pop(key, None)
            finally:
                close_handle(handle)
        return changed

    def suspend(self):
        self._freeze_processes(True)

    def resume(self):
        self._freeze_processes(False)

    def stop(self, grace_s=10.0):
        if grace_s > 0 and not self.ref.get("detached") and self.process and self.pid in self.pids():
            if wait_handle(self.process, 0) == WAIT_TIMEOUT and ctrl_event(1, self.pid):
                until = time.monotonic() + grace_s
                while self.alive() and time.monotonic() < until:
                    time.sleep(0.05)
        if self.alive():
            _check(terminate_job(self.handle, 1))
            until = time.monotonic() + 2
            while self.alive() and time.monotonic() < until:
                time.sleep(0.025)
        if self.holder and self.ref.get("exit_file") and not self.alive():
            # Finish publishing the exit receipt before callers forget the job or remove its state directory.
            wait_handle(self.holder, 2000)

    def set_cpu(self, cores):
        rate = CpuRate(5 if cores else 0, max(1, min(10000, int(10000 * cores / (os.cpu_count() or 1)))) if cores else 0)
        return bool(set_job(self.handle, 15, C.byref(rate), C.sizeof(rate)))


class WindowsBackend(Backend):
    name = "windows"

    def __init__(self):
        if os.name != "nt":
            raise ImportError("Windows APIs are unavailable")
        self._cpu_times = None
        self._boot = time.time() - sys_ticks() / 1000
        self.breakaway_warning = parent_job_risk()

    def diagnostics(self):
        return [self.breakaway_warning] if self.breakaway_warning else []

    def spawn(self, spec):
        name = spec.name if spec.name.startswith("bouncer-") else "bouncer-" + spec.name
        name = "Local\\" + name
        handle = _check(create_job(None, name))
        if C.get_last_error() == 183:
            close_handle(handle)
            raise FileExistsError(name)
        pi = None
        job = None
        try:
            with ExitStack() as files:
                def stream(path, mode, index):
                    raw = std_handle(index & 0xffffffff) if path is None else None
                    if raw in (None, INVALID_HANDLE, 0):
                        file = files.enter_context(open(path or os.devnull, mode, buffering=0))
                        raw = msvcrt.get_osfhandle(file.fileno())
                    return _duplicate(raw, files)

                inp = stream(spec.stdin_path or (os.devnull if spec.detached else None), "rb", -10)
                out = stream(spec.stdout_path, "ab", -11)
                err = out if spec.stderr_path == "stdout" else stream(spec.stderr_path, "ab", -12)
                std = (inp, out, err)
                flags = CREATE_SUSPENDED | NEW_GROUP
                if spec.detached:
                    flags |= NO_WINDOW
                if spec.nice > 0:
                    flags |= BELOW_NORMAL
                argv = spec.extra.get("windows_command_line") or spec.argv
                pi = _create(argv, spec.cwd, spec.env, flags, tuple(dict.fromkeys(std)), std,
                             require_breakaway=spec.detached)
            _check(assign_job(handle, pi.process))
            start = _start(pi.process)
            _check(start)
            receipt = spec.extra.get("exit_file")
            ref = {"kind": "winjob", "name": name, "pid": pi.pid, "start": start,
                   "detached": spec.detached, "exit_file": receipt}
            job = WindowsJob(handle, pi.process, ref)
            if spec.cpu:
                job.set_cpu(spec.cpu)
            job.holder, holder_pid = _start_holder(handle, pi.process, receipt, detached=spec.detached)
            if receipt:
                ref.update(holder_pid=holder_pid, holder_start=_start(job.holder))
            if persist := spec.extra.get("persist_ref"):
                ref["start_thread"] = pi.tid
                persist(ref)
            _check(resume_thread(pi.thread) != INFINITE)
            ref.pop("start_thread", None)
            return job
        except BaseException:
            if pi:
                terminate_process(pi.process, 1)
            if job:
                job.close()
            else:
                if pi:
                    close_handle(pi.process)
                close_handle(handle)
            raise
        finally:
            if pi:
                close_handle(pi.thread)

    def adopt(self, ref):
        if ref.get("kind") != "winjob" or not ref.get("start"):
            return None
        name = ref.get("name", "")
        pid = ref.get("pid", 0)
        if not name.startswith("Local\\bouncer-") or "\\" in name[6:] or not isinstance(pid, int) or pid <= 0:
            return None
        job_handle = open_job(JOB_ACCESS, False, name)
        if not job_handle:
            return None
        process = holder = None
        try:
            if pid in _job_pids(job_handle):
                process = open_process(QUERY | SYNCHRONIZE, False, pid)
                member = BOOL()
                if (not process or not is_in_job(process, job_handle, C.byref(member)) or
                        not member.value or ref["start"] != _start(process)):
                    return None
            elif not _job_pids(job_handle):
                return None
            ref = dict(ref)
            if tid := ref.pop("start_thread", None):
                if process and wait_handle(process, 0) == WAIT_TIMEOUT:
                    thread = open_thread(THREAD_QUERY | THREAD_SUSPEND_RESUME, False, tid)
                    if thread:
                        try:
                            if thread_pid(thread) == pid and wait_handle(process, 0) == WAIT_TIMEOUT:
                                _check(resume_thread(thread) != INFINITE)
                        finally:
                            close_handle(thread)
            holder_pid = ref.get("holder_pid")
            if ref.get("holder_start") and type(holder_pid) is int and holder_pid > 0:
                holder = open_process(QUERY | SYNCHRONIZE, False, holder_pid)
                if holder and _start(holder) != ref["holder_start"]:
                    close_handle(holder)
                    holder = None
            job = WindowsJob(job_handle, process, ref, holder)
            job_handle = process = holder = None
            return job
        finally:
            if process:
                close_handle(process)
            if job_handle:
                close_handle(job_handle)
            if holder:
                close_handle(holder)

    def keep_awake(self, enabled):
        _check(execution_state(0x80000001 if enabled else 0x80000000))

    def snapshot(self):
        from .sysinfo import memory, top_processes
        perf = Performance()
        perf.cb = C.sizeof(perf)
        phys = Physical()
        phys.length = C.sizeof(phys)
        known = sys_performance(C.byref(perf), perf.cb)
        total = phys.total if sys_physical(C.byref(phys)) else (perf.physical * perf.page if known else None)
        # A failed commit read remains unknown even if a physical reading was available.
        mem = memory(total, (perf.limit - perf.commit) * perf.page if known else None,
                     basis="commit", limit=perf.limit * perf.page if known else None)
        if not known:
            mem["limit_gb"] = None
        times = [FILETIME() for _ in range(3)]
        util = None
        if sys_times(*(C.byref(t) for t in times)):
            sample = tuple(map(_filetime, times))
            if self._cpu_times:
                idle, kernel_time, user = (new - old for new, old in zip(sample, self._cpu_times))
                if kernel_time + user > 0:
                    util = round(100 * (1 - idle / (kernel_time + user)), 2)
            self._cpu_times = sample
        return {"os": self.name, "boot_time": round(self._boot), "mem": mem,
                "cpu": {"count": os.cpu_count(), "load": None, "util_pct": util},
                "psi": None, "unmanaged_top": top_processes()}


if __name__ == "__main__" and sys.argv[1:2] == ["--hold"]:
    _hold(int(sys.argv[2]), int(sys.argv[3]), sys.argv[4])
