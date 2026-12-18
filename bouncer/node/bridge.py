"""Relay JSON lines between an SSH stdio session and the resident node."""
from __future__ import annotations

from queue import Queue
import sys
import threading

from bouncer import paths
from .server import connect, encode, hello, read_message, shutdown


def _read(stream, enqueue, source):
    try:
        while (message := read_message(stream)) is not None:
            enqueue((source, message))
    except (OSError, ValueError):
        pass
    finally:
        enqueue((source, None))


def _socket_read(sock, enqueue, source):
    with sock.makefile("rb") as stream:
        _read(stream, enqueue, source)


def _down(request):
    kind = request.get("t")
    if kind == "sync":
        return {"t": "state", "v": 2, "node_alive": False}
    if kind == "log_tail":
        return {"t": "log_tail", "rid": request.get("rid"), "lines": None, "path": None}
    if kind == "ping":
        return {"t": "pong", "rid": request.get("rid")}
    return None


def bridge(stdin=None, stdout=None, endpoint=None):
    stdin = stdin if stdin is not None else sys.stdin.buffer
    stdout = stdout if stdout is not None else sys.stdout.buffer
    endpoint = endpoint if endpoint is not None else paths.node_endpoint()

    def send(message):
        if message is not None:
            stdout.write(encode(message))
            stdout.flush()

    def attach():
        try:
            sock = connect(endpoint)
            try:
                sock.sendall(encode({"t": "attach"}))
            except BaseException:
                shutdown(sock)
                raise
        except OSError:
            return None
        threading.Thread(target=_socket_read, args=(sock, inbox.put, sock), daemon=True).start()
        return sock

    send(hello())
    inbox = Queue()
    active = attach()
    pending = []
    eof = False
    threading.Thread(target=_read, args=(stdin, inbox.put, "input"), daemon=True).start()
    try:
        while not eof or pending:
            source, message = inbox.get()
            if source is active:
                if message is None:
                    shutdown(active)
                    active = None
                    for request in pending:
                        send(_down(request))
                    pending.clear()
                    # A newer broker bridge may have taken over. Let the broker re-establish this link.
                    return 0
                send(message)
                kind = message.get("t")
                expected = {"state": "sync", "log_tail": "log_tail", "pong": "ping"}.get(kind)
                for i, request in enumerate(pending):
                    if request.get("t") == expected and (kind == "state" or request.get("rid") == message.get("rid")):
                        pending.pop(i)
                        break
            elif source == "input":
                if message is None:
                    eof = True
                    continue
                if not active:
                    active = attach()
                if active:
                    try:
                        active.sendall(encode(message))
                        if message.get("t") in {"sync", "log_tail", "ping"}:
                            pending.append(message)
                        continue
                    except OSError:
                        shutdown(active)
                        active = None
                        for request in pending:
                            send(_down(request))
                        pending.clear()
                send(_down(message))
    except (BrokenPipeError, ConnectionResetError):
        return 0
    finally:
        if active:
            shutdown(active)
    return 0
