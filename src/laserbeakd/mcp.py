"""MCP stdio facade over the daemon JSON-RPC surface (`python -m laserbeakd.mcp`).

Thin adapter: every tool forwards one JSON-RPC call to the running daemon and never
opens the serial port itself. Uses the official `mcp` Python SDK (MCPServer / FastMCP).
Register with Hermes: `hermes mcp add laserbeak -- python -m laserbeakd.mcp`.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import MCPServer

from laserbeakd import __version__
from laserbeakd.paths import resolve_roots
from laserbeakd.rpc import DaemonClient

TOOL_DESCRIPTIONS: dict[str, str] = {
    "get_status": (
        "Read-only daemon status: daemon state, active machine, port/attach/homed, "
        "controller status, and current/last job progress (job_id, lines done, percent, state)."
    ),
    "get_job": "Read-only exact job progress (lines done/total, percent, state) by job_id for reattach/resync.",
    "list_jobs": "Read-only list of job ids in the data root, newest first.",
    "detect_device": "Read-only USB serial port census with VID/PID and profile match; never opens or resets a port.",
    "probe": "Read-only GRBL probe of a serial port: drains reset boot noise, reads banner/$I/$$/? and returns parsed info.",
    "list_machines": "Read-only list of stored machine profiles with active/detected/connected flags and ambiguous VID/PID ties.",
    "use_machine": "Select the active machine (writes config/active.json); refused while a job is running.",
    "get_profile": "Read-only structured machine profile (work area, S scale, $ settings) plus material presets.",
    "preview": "Read-only preview for a prepared job: preview.png path, 'inside bed' verdict, and preflight 'N issues found' list with est time.",
    "grant_access": "Raise this session's access level to read|design|machine (machine is per-session and expires on idle timeout).",
    "abort": "Always-live abort: feed hold, M5, soft reset. Works in any state and at any access level.",
    "prepare_job": "Design-level: prepare an SVG or raster (PNG/JPG) into a job folder with fitted G-code, preview.png, result.json; auto-selects the matching material preset and arms the job. dither/threshold/vectorize modes.",
    "set_profile": "Design-level gated settings write: apply a {$n: value} delta to the active machine; requires a single-use grant minted for that exact delta; returns $$ read-back diff.",
    "mint_grant": "Design-level: mint a single-use, expiring consent grant. kind='send' with scope {job_id}, or kind='set_profile' with scope {machine_id, delta}.",
    "attach": "Design-level: open the serial port for the active machine in the daemon (single-writer ownership).",
    "home": "Machine-level: run the GRBL homing cycle ($H); required before motion/send when the profile requires homing.",
    "frame": "Machine-level: beam-off bounding-box trace (G0 moves only) around a prepared job's bbox. Never turns the laser on.",
    "send": "Machine-level, laser-on: stream a prepared+armed job to the controller with ok flow control and watchdog. Requires a single-use send grant for that job_id and a homed machine.",
}


def build_mcp_server(rpc_call: Callable[[str, dict], Any]) -> MCPServer:
    """Build the MCP server over a JSON-RPC call function (daemon client or test fake)."""
    server = MCPServer(
        "laserbeak",
        version=__version__,
        instructions=(
            "Laser engraver daemon facade. Sessions start at access level 'read'; call "
            "grant_access('design') to prepare jobs or grants, and grant_access('machine') "
            "for home/frame/send. Motion/laser tools need an explicit single-use grant from "
            "mint_grant plus the matching access level. abort always works. There is no "
            "standalone fire/laser-on tool; frame is beam-off."
        ),
    )

    def call(method: str, **params: Any) -> dict:
        try:
            return rpc_call(method, {k: v for k, v in params.items() if v is not None})
        except Exception as e:  # surface daemon errors as MCP tool errors
            raise RuntimeError(str(e)) from e

    @server.tool(name="get_status", description=TOOL_DESCRIPTIONS["get_status"])
    def tool_get_status() -> dict:
        return call("get_status")

    @server.tool(name="get_job", description=TOOL_DESCRIPTIONS["get_job"])
    def tool_get_job(job_id: str) -> dict:
        return call("get_job", job_id=job_id)

    @server.tool(name="list_jobs", description=TOOL_DESCRIPTIONS["list_jobs"])
    def tool_list_jobs() -> dict:
        return call("list_jobs")

    @server.tool(name="detect_device", description=TOOL_DESCRIPTIONS["detect_device"])
    def tool_detect_device() -> dict:
        return call("detect_device")

    @server.tool(name="probe", description=TOOL_DESCRIPTIONS["probe"])
    def tool_probe(port: str, baud: int = 115200) -> dict:
        return call("probe", port=port, baud=baud)

    @server.tool(name="list_machines", description=TOOL_DESCRIPTIONS["list_machines"])
    def tool_list_machines() -> dict:
        return call("list_machines")

    @server.tool(name="use_machine", description=TOOL_DESCRIPTIONS["use_machine"])
    def tool_use_machine(machine_id: str) -> dict:
        return call("use_machine", machine_id=machine_id)

    @server.tool(name="get_profile", description=TOOL_DESCRIPTIONS["get_profile"])
    def tool_get_profile(machine_id: str | None = None) -> dict:
        return call("get_profile", machine_id=machine_id)

    @server.tool(name="preview", description=TOOL_DESCRIPTIONS["preview"])
    def tool_preview(job_id: str) -> dict:
        return call("preview", job_id=job_id)

    @server.tool(name="grant_access", description=TOOL_DESCRIPTIONS["grant_access"])
    def tool_grant_access(level: str) -> dict:
        return call("grant_access", level=level)

    @server.tool(name="abort", description=TOOL_DESCRIPTIONS["abort"])
    def tool_abort() -> dict:
        return call("abort")

    @server.tool(name="prepare_job", description=TOOL_DESCRIPTIONS["prepare_job"])
    def tool_prepare_job(
        source: str,
        material: str = "wood",
        material_id: str | None = None,
        thickness_mm: float | None = None,
        size_mm: float | None = None,
        mode: str | None = None,
        slug: str | None = None,
    ) -> dict:
        return call(
            "prepare_job",
            source=source,
            material=material,
            material_id=material_id,
            thickness_mm=thickness_mm,
            size_mm=size_mm,
            mode=mode,
            slug=slug,
        )

    @server.tool(name="set_profile", description=TOOL_DESCRIPTIONS["set_profile"])
    def tool_set_profile(machine_id: str, delta: dict[str, float], token: str) -> dict:
        return call("set_profile", machine_id=machine_id, delta=delta, token=token)

    @server.tool(name="mint_grant", description=TOOL_DESCRIPTIONS["mint_grant"])
    def tool_mint_grant(kind: str, scope: dict[str, Any], ttl_s: float | None = None) -> dict:
        return call("mint_grant", kind=kind, scope=scope, ttl_s=ttl_s)

    @server.tool(name="attach", description=TOOL_DESCRIPTIONS["attach"])
    def tool_attach(port: str, baud: int | None = None) -> dict:
        return call("attach", port=port, baud=baud)

    @server.tool(name="home", description=TOOL_DESCRIPTIONS["home"])
    def tool_home() -> dict:
        return call("home")

    @server.tool(name="frame", description=TOOL_DESCRIPTIONS["frame"])
    def tool_frame(job_id: str) -> dict:
        return call("frame", job_id=job_id)

    @server.tool(name="send", description=TOOL_DESCRIPTIONS["send"])
    def tool_send(job_id: str, token: str) -> dict:
        return call("send", job_id=job_id, token=token)

    return server


def _make_daemon_rpc(roots) -> Callable[[str, dict], Any]:
    state: dict[str, DaemonClient | None] = {"client": None}

    def rpc_call(method: str, params: dict) -> Any:
        client = state["client"]
        if client is None:
            try:
                client = DaemonClient.from_roots(roots)
                client.connect()
            except (OSError, FileNotFoundError, ValueError, KeyError) as e:
                raise RuntimeError(
                    f"laserbeakd daemon not reachable (start `laserbeakd serve`): {e}"
                ) from e
            state["client"] = client
        try:
            return client.call(method, params)
        except ConnectionError as e:
            client.close()
            state["client"] = None
            raise RuntimeError(f"laserbeakd daemon connection lost: {e}") from e

    return rpc_call


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="laserbeakd-mcp", description="MCP stdio facade over laserbeakd")
    parser.add_argument("--data-dir", help="override the data root (same as LASERBEAKD_HOME)")
    parser.add_argument("--config-dir", help="override only the config split")
    args = parser.parse_args(argv)
    roots = resolve_roots(data_dir=args.data_dir, config_dir=args.config_dir)
    server = build_mcp_server(_make_daemon_rpc(roots))
    server.run("stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
