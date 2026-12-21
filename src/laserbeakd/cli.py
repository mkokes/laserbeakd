"""Command-line entry point for laserbeakd."""

import argparse

from laserbeakd import __version__
from laserbeakd.jobs import list_jobs, purge_jobs
from laserbeakd.paths import resolve_roots
from laserbeakd.store import ProfileStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="laserbeakd", description="Laser engraver controller daemon")
    parser.add_argument("--version", action="version", version=f"laserbeakd {__version__}")
    parser.add_argument("--data-dir", help="override the data root (same as LASERBEAKD_HOME)")
    parser.add_argument("--config-dir", help="override only the config split")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("seed", help="write default machine/material profiles and active.json")
    sub.add_parser("jobs", help="list jobs").add_argument("action", nargs="?", default="list")

    purge = sub.add_parser("purge", help="delete job folders older than N days")
    purge.add_argument("--older-than", type=float, required=True, metavar="DAYS")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    roots = resolve_roots(data_dir=args.data_dir, config_dir=args.config_dir)
    if args.command == "seed":
        ProfileStore(roots).seed_defaults()
        print(f"seeded {roots.data_dir}")
    elif args.command == "purge":
        removed = purge_jobs(roots, args.older_than)
        print(f"purged {len(removed)} job(s)")
    elif args.command == "jobs":
        for job in list_jobs(roots):
            print(job.job_id)
    return 0
