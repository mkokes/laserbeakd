"""Command-line entry point for laserbeakd."""

import argparse

from laserbeakd import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="laserbeakd", description="Laser engraver controller daemon")
    parser.add_argument("--version", action="version", version=f"laserbeakd {__version__}")
    parser.add_argument("--data-dir", help="override the data root (same as LASERBEAKD_HOME)")
    parser.add_argument("--config-dir", help="override only the config split")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    parser.parse_args(argv)
    return 0
