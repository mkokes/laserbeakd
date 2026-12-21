"""Command-line entry point for laserbeakd / laserbeak."""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time

from laserbeakd import __version__
from laserbeakd.daemon import Daemon
from laserbeakd.discovery import discover_ports, match_ports
from laserbeakd.http_api import DEFAULT_HTTP_PORT, HttpApiServer, http_enabled
from laserbeakd.jobs import list_jobs, purge_jobs
from laserbeakd.paths import resolve_roots
from laserbeakd.rpc import DaemonClient, DaemonServer
from laserbeakd.store import ProfileStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="laserbeakd", description="Laser engraver controller daemon")
    parser.add_argument("--version", action="version", version=f"laserbeakd {__version__}")
    parser.add_argument("--data-dir", help="override the data root (same as LASERBEAKD_HOME)")
    parser.add_argument("--config-dir", help="override only the config split")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("seed", help="write default machine/material profiles and active.json")

    serve = sub.add_parser("serve", help="run the daemon (loopback JSON-RPC over TCP)")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=0, help="0 = ephemeral; endpoint in daemon.json")
    serve.add_argument("--http", action="store_true", help="also enable the loopback HTTP/JSON facade")
    serve.add_argument("--http-port", type=int, default=DEFAULT_HTTP_PORT)

    sub.add_parser("devices", help="list serial ports and profile matches (JSON)")
    st = sub.add_parser("status", help="query the running daemon for status (JSON)")
    st.add_argument("--json", action="store_true", help="JSON output (default)")

    jobs = sub.add_parser("jobs", help="list or purge job folders")
    jobs_sub = jobs.add_subparsers(dest="jobs_action")
    jobs_sub.add_parser("list", help="list job ids, newest first")
    jp = jobs_sub.add_parser("purge", help="delete job folders older than N days")
    jp.add_argument("--older-than", type=float, required=True, metavar="DAYS")

    purge = sub.add_parser("purge", help="alias for `jobs purge --older-than N`")
    purge.add_argument("--older-than", type=float, required=True, metavar="DAYS")

    prof = sub.add_parser("profile", help="inspect machine profiles")
    prof_sub = prof.add_subparsers(dest="profile_action")
    show = prof_sub.add_parser("show", help="show a machine profile + material presets (JSON)")
    show.add_argument("--machine-id", default=None)
    return parser


def _print_json(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _cmd_devices(roots) -> int:
    store = ProfileStore(roots)
    ports = discover_ports()
    cands = match_ports(store.list_machines(), ports)
    _print_json({"ports": [c.to_dict() for c in cands]})
    return 0


def _cmd_status(roots) -> int:
    try:
        client = DaemonClient.from_roots(roots, timeout=5.0)
        status = client.call("get_status")
    except (FileNotFoundError, ConnectionError, OSError) as e:
        print(f"laserbeakd: daemon not reachable: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # RPC error
        print(f"laserbeakd: error: {e}", file=sys.stderr)
        return 1
    _print_json(status)
    return 0


def _cmd_profile_show(roots, machine_id: str | None) -> int:
    store = ProfileStore(roots)
    mid = machine_id or store.get_active_machine_id()
    if not mid:
        print("laserbeakd: no active machine; run `laserbeakd seed` first", file=sys.stderr)
        return 1
    try:
        machine = store.get_machine(mid)
    except KeyError as e:
        print(f"laserbeakd: {e}", file=sys.stderr)
        return 1
    _print_json(
        {
            "machine": machine.to_dict(),
            "materials": [m.to_dict() for m in store.list_materials()],
            "active_machine_id": store.get_active_machine_id(),
        }
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    roots = resolve_roots(data_dir=args.data_dir, config_dir=args.config_dir)
    if args.command == "seed":
        ProfileStore(roots).seed_defaults()
        print(f"seeded {roots.data_dir}")
    elif args.command == "devices":
        return _cmd_devices(roots)
    elif args.command == "status":
        return _cmd_status(roots)
    elif args.command == "profile":
        if args.profile_action == "show":
            return _cmd_profile_show(roots, args.machine_id)
        parser.print_help()
        return 2
    elif args.command == "jobs":
        if args.jobs_action == "purge":
            removed = purge_jobs(roots, args.older_than)
            _print_json({"purged": removed, "count": len(removed)})
        else:
            _print_json({"jobs": [j.job_id for j in list_jobs(roots)]})
    elif args.command == "purge":
        removed = purge_jobs(roots, args.older_than)
        _print_json({"purged": removed, "count": len(removed)})
    elif args.command == "serve":
        store = ProfileStore(roots)
        store.seed_defaults()
        daemon = Daemon(roots)
        server = DaemonServer(daemon, host=args.host, port=args.port)
        info = server.start()
        http_server = None
        if args.http or http_enabled(roots):
            http_server = HttpApiServer(daemon, port=args.http_port)
            try:
                info["http"] = http_server.start()
            except OSError as e:
                info["http_error"] = str(e)
        print(json.dumps(info), flush=True)

        stop = {"flag": False}

        def _handle(signum, frame):
            stop["flag"] = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle)
            except (ValueError, AttributeError):
                pass
        try:
            while not stop["flag"]:
                time.sleep(0.2)
        except KeyboardInterrupt:
            pass
        finally:
            daemon.shutdown()
            if http_server is not None:
                http_server.stop()
            server.stop()
    return 0
