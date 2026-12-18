"""CLI entry points for the node daemon and bridge."""
import argparse
import json
import signal
import sys

from bouncer import paths

from .bridge import bridge
from .server import NodeServer, connect, encode, read_message


def main(argv=None):
    parser = argparse.ArgumentParser(prog="bouncer node")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the resident node daemon")
    commands.add_parser("bridge", help="relay stdin/stdout to the daemon")
    status = commands.add_parser("status", help="print a summary from the running daemon")
    status.add_argument("--json", action="store_true", help="print the complete state as JSON")
    args = parser.parse_args(argv)
    try:
        if args.command == "bridge":
            return bridge()
        if args.command == "serve":
            server = NodeServer()
            previous = signal.signal(signal.SIGTERM, lambda *_: server.stop.set())
            try:
                server.serve()
            except KeyboardInterrupt:
                pass
            finally:
                signal.signal(signal.SIGTERM, previous)
            return 0
        with connect(paths.node_endpoint()) as client:
            client.settimeout(5)
            client.sendall(encode({"t": "status"}))
            with client.makefile("rb") as stream:
                reply = read_message(stream)
        if reply is None:
            raise OSError("node daemon disconnected")
        if args.json:
            print(json.dumps(reply, indent=2))
        else:
            jobs = reply.get("jobs", [])
            print(f'Node {reply["os"]} · {len(jobs)} jobs · acknowledged {reply["acked_seq"]}')
            for job in jobs:
                print(f'{job["id"]}  {job["state"]:16s} {job["name"]}')
            for error in reply.get("errors", []):
                print(error, file=sys.stderr)
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"bouncer node {args.command}: {exc}", file=sys.stderr)
        return 1
