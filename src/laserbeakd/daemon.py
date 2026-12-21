"""Daemon core: single-writer serial ownership, job state machine, slot+lock, JSON-RPC methods.

The daemon is the only process that opens the serial port. Clients (MCP/HTTP facades)
talk to it over the JSON-RPC surface in `rpc.py` (loopback TCP, newline-delimited
JSON-RPC 2.0). Session access levels, single-use grants and an audit hook live here so
the full safety gate (LBK-7) plugs in without changing the call surface.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from laserbeakd import __version__
from laserbeakd.discovery import discover_ports, match_ports
from laserbeakd.jobs import JobFolder, clear_tmp, list_jobs, open_job, rotate_logs
from laserbeakd.paths import Roots
from laserbeakd.profiles import MachineProfile
from laserbeakd.store import ProfileStore
from laserbeakd.transport import (
    GrblDeviceError,
    GrblStreamer,
    GrblTimeout,
    probe,
)

LEVELS = {"read": 0, "design": 1, "machine": 2}

# Tool → minimum session access level (see PLAN.md "Access levels & audit").
TOOL_LEVELS: dict[str, str] = {
    "ping": "read",
    "get_status": "read",
    "get_job": "read",
    "list_jobs": "read",
    "list_machines": "read",
    "use_machine": "read",
    "get_profile": "read",
    "detect_device": "read",
    "probe": "read",
    "preview": "read",
    "grant_access": "read",
    "abort": "read",
    "shutdown": "read",
    "mint_grant": "design",
    "prepare_job": "design",
    "arm_job": "design",
    "set_profile": "design",
    "attach": "design",
    "home": "machine",
    "send": "machine",
}

STATES = ("idle", "preparing", "armed", "streaming", "error")


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


# JSON-RPC error codes used by the daemon
ERR_PARAMS = -32602
ERR_PERMISSION = -32001
ERR_NOT_FOUND = -32002
ERR_BUSY = -32003
ERR_STATE = -32004
ERR_DEVICE = -32005


@dataclass
class Session:
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    level: str = "read"
    actor: str = "rpc"

    def has_level(self, required: str) -> bool:
        return LEVELS.get(self.level, 0) >= LEVELS.get(required, 0)


class TokenStore:
    """Single-use grants bound to an exact scope (e.g. `$n` delta, job_id)."""

    def __init__(self) -> None:
        self._tokens: dict[str, dict] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _scope_key(kind: str, scope: Any) -> str:
        return json.dumps({"kind": kind, "scope": scope}, sort_keys=True, separators=(",", ":"))

    def mint(self, kind: str, scope: Any) -> str:
        token = uuid.uuid4().hex
        with self._lock:
            self._tokens[token] = {"kind": kind, "scope": scope}
        return token

    def consume(self, token: str | None, kind: str, scope: Any) -> bool:
        if not token:
            return False
        with self._lock:
            rec = self._tokens.get(token)
            if rec is None or rec["kind"] != kind:
                return False
            if self._scope_key(kind, rec["scope"]) != self._scope_key(kind, scope):
                return False
            del self._tokens[token]
            return True


@dataclass
class JobProgress:
    job_id: str
    state: str = "armed"  # armed | streaming | done | error | aborted
    lines_done: int = 0
    lines_total: int = 0
    percent: float = 0.0
    errors: list[str] = field(default_factory=list)
    started_at: float | None = None
    finished_at: float | None = None
    end_state: str = ""

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "state": self.state,
            "lines_done": self.lines_done,
            "lines_total": self.lines_total,
            "percent": self.percent,
            "errors": list(self.errors),
            "end_state": self.end_state,
        }


def _default_factory(**kwargs) -> Any:
    import serial

    return serial.Serial(**kwargs)


class Daemon:
    def __init__(
        self,
        roots: Roots,
        *,
        serial_factory: Callable[..., Any] | None = None,
        settle: float = 0.05,
        stream_timeout: float = 5.0,
        audit_hooks: list[Callable[[dict], None]] | None = None,
    ):
        self.roots = roots.ensure()
        self.store = ProfileStore(roots)
        self.serial_factory = serial_factory or _default_factory
        self.settle = settle
        self.stream_timeout = stream_timeout
        self._state = "idle"
        self._state_lock = threading.RLock()
        self._job: JobProgress | None = None
        self._last_job: dict | None = None
        self._job_folder: JobFolder | None = None
        self._stream_thread: threading.Thread | None = None
        self._aborted = False
        self._homed = False
        self._port: str | None = None
        self._streamer: GrblStreamer | None = None
        self._last_machine_status: dict | None = None
        self._slots: dict[str, threading.Lock] = {}
        self._slots_lock = threading.Lock()
        self.tokens = TokenStore()
        self.audit_hooks: list[Callable[[dict], None]] = list(audit_hooks or [])
        self.audit_log = self.roots.logs_dir / "audit.jsonl"
        self._closed = False

    # ------------------------------------------------------------------ #
    # public state helpers
    # ------------------------------------------------------------------ #
    @property
    def state(self) -> str:
        return self._state

    def _set_state(self, state: str) -> None:
        assert state in STATES, state
        with self._state_lock:
            self._state = state

    def _slot_lock(self, machine_id: str) -> threading.Lock:
        with self._slots_lock:
            if machine_id not in self._slots:
                self._slots[machine_id] = threading.Lock()
            return self._slots[machine_id]

    def is_job_running(self) -> bool:
        return self._state in ("preparing", "streaming") or (
            self._stream_thread is not None and self._stream_thread.is_alive()
        )

    # ------------------------------------------------------------------ #
    # audit
    # ------------------------------------------------------------------ #
    def audit(self, actor: str, action: str, args: Any, result: Any, token: str | None = None) -> None:
        rec = {
            "ts": time.time(),
            "actor": actor,
            "action": action,
            "args": args,
            "result": result,
            "token": token,
        }
        for hook in self.audit_hooks:
            try:
                hook(rec)
            except Exception:
                pass
        try:
            self.roots.logs_dir.mkdir(parents=True, exist_ok=True)
            with self.audit_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str, sort_keys=True) + "\n")
        except OSError:
            pass

    # ------------------------------------------------------------------ #
    # serial ownership
    # ------------------------------------------------------------------ #
    def attach(self, port: str, baud: int | None = None) -> dict:
        self._require_attachable()
        profile = self._active_profile()
        baud = baud or profile.transport.baud
        self.detach()
        conn = self.serial_factory(port=port, baudrate=baud, timeout=0.1)
        # drain reset-on-open boot noise
        deadline = time.monotonic() + self.settle
        while time.monotonic() < deadline:
            raw = conn.readline()
            if not raw:
                time.sleep(0.01)
        self._streamer = GrblStreamer(conn, timeout=self.stream_timeout)
        self._port = port
        self._homed = False
        self._last_machine_status = None
        return {"port": port, "baud": baud, "attached": True}

    def detach(self) -> None:
        if self._streamer is not None:
            try:
                self._streamer.close()
            except Exception:
                pass
        self._streamer = None
        self._port = None
        self._homed = False
        self._last_machine_status = None

    def _require_attachable(self) -> None:
        if self.is_job_running():
            raise RpcError(ERR_BUSY, "job running; cannot reattach while streaming")

    def _require_streamer(self) -> GrblStreamer:
        if self._streamer is None:
            raise RpcError(ERR_STATE, "no serial port attached")
        return self._streamer

    def _active_profile(self) -> MachineProfile:
        active = self.store.get_active_machine_id()
        if not active:
            raise RpcError(ERR_STATE, "no active machine selected")
        try:
            return self.store.get_machine(active)
        except KeyError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e

    # ------------------------------------------------------------------ #
    # authorization
    # ------------------------------------------------------------------ #
    def _authorize(self, session: Session, method: str, token: str | None = None) -> str:
        required = TOOL_LEVELS.get(method, "machine")
        if not session.has_level(required):
            self.audit(session.actor, method, {"level": session.level}, "denied:level")
            raise RpcError(
                ERR_PERMISSION, f"{method} requires access level '{required}', session has '{session.level}'"
            )
        return required

    # ------------------------------------------------------------------ #
    # RPC dispatch
    # ------------------------------------------------------------------ #
    def handle(self, session: Session, method: str, params: dict | None = None) -> Any:
        params = params or {}
        if not isinstance(params, dict):
            raise RpcError(ERR_PARAMS, "params must be an object")
        if method == "ping":
            return {"pong": True, "version": __version__}
        handler = getattr(self, f"rpc_{method}", None)
        if handler is None:
            raise RpcError(-32601, f"method not found: {method}")
        # `abort` is always live at any level; everything else is level-checked.
        if method == "abort":
            return handler(session, params)
        self._authorize(session, method, params.get("token"))
        return handler(session, params)

    # ------------------------------------------------------------------ #
    # read-only RPCs
    # ------------------------------------------------------------------ #
    def rpc_get_status(self, session: Session, params: dict) -> dict:
        active = self.store.get_active_machine_id()
        job = self._job
        out = {
            "state": self._state,
            "machine_id": active,
            "port": self._port,
            "attached": self._streamer is not None,
            "homed": self._homed,
            "machine_status": self._last_machine_status,
            "wpos": (self._last_machine_status or {}).get("wpos"),
            "mpos": (self._last_machine_status or {}).get("mpos"),
            "fs": (self._last_machine_status or {}).get("fs"),
            "job_id": job.job_id if job else None,
            "lines_done": job.lines_done if job else 0,
            "lines_total": job.lines_total if job else 0,
            "percent": job.percent if job else 0.0,
            "job_state": job.state if job else None,
            "current_job": job.to_dict() if job else None,
            "last_job": self._last_job,
            "session_level": session.level,
        }
        if self._streamer is not None:
            try:
                self._last_machine_status = self._streamer.request_status()
                out["machine_status"] = self._last_machine_status
                out["wpos"] = self._last_machine_status.get("wpos")
                out["mpos"] = self._last_machine_status.get("mpos")
                out["fs"] = self._last_machine_status.get("fs")
            except (GrblTimeout, GrblDeviceError, OSError):
                pass
        return out

    def rpc_get_job(self, session: Session, params: dict) -> dict:
        job_id = params.get("job_id")
        if not job_id:
            raise RpcError(ERR_PARAMS, "job_id is required")
        if self._job is not None and self._job.job_id == job_id:
            return self._job.to_dict()
        try:
            folder = open_job(self.roots, job_id)
        except KeyError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e
        result = folder.read_result() or {}
        lines_total = result.get("lines_total", 0)
        lines_done = result.get("lines_ok", lines_total if result.get("end_state") else 0)
        return {
            "job_id": job_id,
            "state": "error" if result.get("errors") else "done",
            "lines_done": lines_done,
            "lines_total": lines_total,
            "percent": 100.0 if lines_total and lines_done >= lines_total else 0.0,
            "errors": result.get("errors", []),
            "end_state": result.get("end_state", ""),
        }

    def rpc_list_jobs(self, session: Session, params: dict) -> dict:
        return {"jobs": [j.job_id for j in list_jobs(self.roots)]}

    def rpc_list_machines(self, session: Session, params: dict) -> dict:
        profiles = self.store.list_machines()
        active = self.store.get_active_machine_id()
        ports = discover_ports()
        candidates = match_ports(profiles, ports)
        matched: dict[str, list[dict]] = {}
        for cand in candidates:
            for mid in cand.machine_ids:
                matched.setdefault(mid, []).append(
                    {"device": cand.port.device, "ambiguous": cand.ambiguous}
                )
        out = []
        for p in profiles:
            connected = p.id == active and self._streamer is not None
            hits = matched.get(p.id, [])
            out.append(
                {
                    "id": p.id,
                    "name": p.name,
                    "active": p.id == active,
                    "connected": connected,
                    "detected": bool(hits),
                    "candidate_ports": hits,
                    "ambiguous": any(h["ambiguous"] for h in hits),
                }
            )
        return {"machines": out, "active_machine_id": active}

    def rpc_use_machine(self, session: Session, params: dict) -> dict:
        machine_id = params.get("machine_id")
        if not machine_id:
            raise RpcError(ERR_PARAMS, "machine_id is required")
        if self.is_job_running():
            raise RpcError(ERR_BUSY, "refusing to switch machine while a job is running")
        try:
            self.store.set_active(machine_id)
        except KeyError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e
        if self._port is not None:
            self.detach()
        self.audit(session.actor, "use_machine", {"machine_id": machine_id}, "ok")
        return {"machine_id": machine_id, "active_machine_id": machine_id}

    def rpc_get_profile(self, session: Session, params: dict) -> dict:
        machine_id = params.get("machine_id") or self.store.get_active_machine_id()
        if not machine_id:
            raise RpcError(ERR_STATE, "no active machine selected")
        try:
            profile = self.store.get_machine(machine_id)
        except KeyError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e
        return {
            "machine": profile.to_dict(),
            "materials": [m.to_dict() for m in self.store.list_materials()],
        }

    def rpc_prepare_job(self, session: Session, params: dict) -> dict:
        from laserbeakd import artwork

        source = params.get("source")
        if not source:
            raise RpcError(ERR_PARAMS, "source path is required")
        try:
            result = artwork.prepare_job(
                self.roots,
                source,
                store=self.store,
                machine_id=params.get("machine_id"),
                material=params.get("material") or "wood",
                material_id=params.get("material_id"),
                thickness_mm=params.get("thickness_mm"),
                size_mm=params.get("size_mm"),
                mode=params.get("mode"),
                threshold=int(params.get("threshold", 128)),
                min_dot_mm=float(params.get("min_dot_mm", artwork.DEFAULT_MIN_DOT_MM)),
                slug=params.get("slug"),
            )
        except artwork.ArtworkError as e:
            raise RpcError(ERR_PARAMS, str(e)) from e
        job_id = result["job_id"]
        try:
            prog = self.arm_job(job_id)
        except RpcError:
            raise
        self.audit(session.actor, "prepare_job", {"source": str(source)}, {"job_id": job_id})
        out = dict(result)
        out["armed"] = prog.to_dict()
        return out

    def rpc_preview(self, session: Session, params: dict) -> dict:
        from laserbeakd import artwork

        job_id = params.get("job_id")
        if not job_id:
            raise RpcError(ERR_PARAMS, "job_id is required")
        try:
            return artwork.preview_job(self.roots, job_id)
        except artwork.ArtworkError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e

    def rpc_attach(self, session: Session, params: dict) -> dict:
        port = params.get("port")
        if not port:
            raise RpcError(ERR_PARAMS, "port is required")
        try:
            out = self.attach(port, baud=params.get("baud"))
        except Exception as e:
            raise RpcError(ERR_DEVICE, f"attach failed: {e}") from e
        self.audit(session.actor, "attach", {"port": port}, "ok")
        return out

    def rpc_detect_device(self, session: Session, params: dict) -> dict:
        ports = discover_ports()
        cands = match_ports(self.store.list_machines(), ports)
        return {"ports": [c.to_dict() for c in cands]}

    def rpc_probe(self, session: Session, params: dict) -> dict:
        port = params.get("port")
        if not port:
            raise RpcError(ERR_PARAMS, "port is required")
        baud = int(params.get("baud") or 115200)
        r = probe(
            port,
            baud=baud,
            timeout=float(params.get("timeout", 2.0)),
            settle=float(params.get("settle", 1.5)),
            serial_factory=self.serial_factory,
        )
        return r.to_dict()

    # ------------------------------------------------------------------ #
    # access / grants
    # ------------------------------------------------------------------ #
    def rpc_grant_access(self, session: Session, params: dict) -> dict:
        level = params.get("level")
        if level not in LEVELS:
            raise RpcError(ERR_PARAMS, f"level must be one of {sorted(LEVELS)}")
        old = session.level
        session.level = level
        self.audit(session.actor, "grant_access", {"from": old, "to": level}, "ok")
        return {"level": session.level, "session_id": session.id}

    def rpc_mint_grant(self, session: Session, params: dict) -> dict:
        kind = params.get("kind")
        scope = params.get("scope")
        if kind not in ("send", "set_profile") or not isinstance(scope, dict):
            raise RpcError(ERR_PARAMS, "kind must be send|set_profile with a dict scope")
        if kind == "send" and not scope.get("job_id"):
            raise RpcError(ERR_PARAMS, "send grant scope requires job_id")
        if kind == "set_profile":
            scope = self._normalize_delta_scope(scope)
        token = self.tokens.mint(kind, scope)
        self.audit(session.actor, "mint_grant", {"kind": kind, "scope": scope}, "ok")
        return {"token": token, "kind": kind, "scope": scope}

    @staticmethod
    def _normalize_delta_scope(scope: dict) -> dict:
        machine_id = scope.get("machine_id")
        delta = scope.get("delta")
        if not machine_id or not isinstance(delta, dict) or not delta:
            raise RpcError(ERR_PARAMS, "set_profile scope requires machine_id and non-empty delta")
        norm = {}
        for k, v in delta.items():
            if not str(k).lstrip("-").isdigit() or isinstance(v, bool) or not isinstance(v, (int, float)):
                raise RpcError(ERR_PARAMS, f"invalid delta entry {k!r}: {v!r}")
            norm[str(int(k))] = v
        return {"machine_id": machine_id, "delta": norm}

    # ------------------------------------------------------------------ #
    # job lifecycle
    # ------------------------------------------------------------------ #
    def arm_job(self, job_id: str, meta: dict | None = None) -> JobProgress:
        """Validate a job folder's job.gcode and mark it armed (the job slot for the machine)."""
        if self.is_job_running():
            raise RpcError(ERR_BUSY, "another job is already running")
        try:
            folder = open_job(self.roots, job_id)
        except KeyError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e
        if not folder.gcode_path.is_file():
            raise RpcError(ERR_NOT_FOUND, f"job {job_id} has no job.gcode")
        lines = self._read_gcode(folder.gcode_path)
        if not lines:
            raise RpcError(ERR_STATE, f"job {job_id} has no executable lines")
        result = folder.read_result() or {}
        if meta:
            result.update(meta)
        result.setdefault("job_id", job_id)
        folder.write_result(result)
        self._set_state("preparing")
        self._job_folder = folder
        self._job = JobProgress(job_id=job_id, state="armed", lines_total=len(lines))
        self._set_state("armed")
        return self._job

    def rpc_arm_job(self, session: Session, params: dict) -> dict:
        job_id = params.get("job_id")
        if not job_id:
            raise RpcError(ERR_PARAMS, "job_id is required")
        prog = self.arm_job(job_id, params.get("meta"))
        self.audit(session.actor, "arm_job", {"job_id": job_id}, "ok")
        return prog.to_dict()

    @staticmethod
    def _read_gcode(path: Path) -> list[str]:
        lines = []
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = raw.strip()
            if not s or s.startswith(";"):
                continue
            lines.append(s)
        return lines

    def rpc_home(self, session: Session, params: dict) -> dict:
        streamer = self._require_streamer()
        try:
            streamer.send_line("$H")
        except (GrblDeviceError, GrblTimeout) as e:
            raise RpcError(ERR_DEVICE, str(e)) from e
        self._homed = True
        self.audit(session.actor, "home", {}, "ok")
        return {"homed": True}

    def rpc_send(self, session: Session, params: dict) -> dict:
        job_id = params.get("job_id")
        token = params.get("token")
        if not job_id:
            raise RpcError(ERR_PARAMS, "job_id is required")
        if self._job is None or self._job.job_id != job_id:
            raise RpcError(ERR_STATE, f"job {job_id} is not armed")
        if self._state != "armed":
            raise RpcError(ERR_STATE, f"cannot send while state is '{self._state}'")
        if self._streamer is None:
            raise RpcError(ERR_STATE, "no serial port attached")
        profile = self._active_profile()
        if profile.homing.require_homed and not self._homed:
            raise RpcError(ERR_STATE, "machine is not homed; run home first")
        if not self.tokens.consume(token, "send", {"job_id": job_id}):
            self.audit(session.actor, "send", {"job_id": job_id}, "denied:token", token)
            raise RpcError(ERR_PERMISSION, "missing or invalid single-use send grant for this job")
        machine_id = profile.id
        lock = self._slot_lock(machine_id)
        if not lock.acquire(blocking=False):
            raise RpcError(ERR_BUSY, f"machine '{machine_id}' already has a running job")
        try:
            folder = self._job_folder or open_job(self.roots, job_id)
            lines = self._read_gcode(folder.gcode_path)
            self._aborted = False
            self._job.state = "streaming"
            self._job.lines_done = 0
            self._job.percent = 0.0
            self._job.started_at = time.time()
            self._job.errors = []
            self._set_state("streaming")
            self._stream_thread = threading.Thread(
                target=self._stream_worker,
                args=(machine_id, folder, lines, lock),
                name=f"laserbeakd-stream-{job_id}",
                daemon=True,
            )
            self._stream_thread.start()
        except Exception:
            lock.release()
            self._set_state("error")
            raise
        self.audit(session.actor, "send", {"job_id": job_id}, "started", token)
        return {"job_id": job_id, "started": True, "lines_total": len(lines)}

    def _stream_worker(
        self, machine_id: str, folder: JobFolder, lines: list[str], lock: threading.Lock
    ) -> None:
        streamer = self._streamer
        assert streamer is not None and self._job is not None
        job = self._job
        start = time.monotonic()
        lines_ok = 0
        errors: list[str] = []
        end_state = "Idle"
        try:
            with folder.evidence_path.open("w", encoding="utf-8") as ev:
                ev.write(f"# job {job.job_id} machine {machine_id} lines {len(lines)}\n")
                for i, line in enumerate(lines):
                    if self._aborted:
                        end_state = "Aborted"
                        ev.write("# abort requested; stream stopped\n")
                        break
                    ev.write(f"> {line}\n")
                    try:
                        streamer.send_line(line)
                    except GrblDeviceError as e:
                        msg = str(e)
                        errors.append(msg)
                        end_state = "Alarm" if "ALARM" in msg else "Error"
                        ev.write(f"< {msg}\n")
                        job.errors = errors
                        break
                    except GrblTimeout as e:
                        msg = f"timeout: {e}"
                        errors.append(msg)
                        end_state = "Timeout"
                        ev.write(f"< {msg}\n")
                        job.errors = errors
                        break
                    lines_ok += 1
                    ev.write("ok\n")
                    job.lines_done = i + 1
                    job.percent = round(100.0 * (i + 1) / max(len(lines), 1), 1)
                duration = time.monotonic() - start
                if self._aborted:
                    end_state = "Aborted"
                    ev.write("# abort requested; stream stopped\n")
                if self._aborted:
                    job.state = "aborted"
                elif errors:
                    job.state = "error"
                else:
                    job.state = "done"
                job.end_state = end_state
                job.finished_at = time.time()
                ev.write(
                    f"# done lines_ok={lines_ok} lines_total={len(lines)} errors={len(errors)} "
                    f"duration_s={duration:.2f} end_state={end_state}\n"
                )
        finally:
            duration = time.monotonic() - start
            if self._aborted:
                end_state = "Aborted"
                job.state = "aborted"
                self._set_state("idle")
            elif errors:
                job.state = "error"
                self._set_state("error")
            else:
                job.state = "done"
                self._set_state("idle")
            result = folder.read_result() or {}
            result.update(
                {
                    "job_id": job.job_id,
                    "machine_id": machine_id,
                    "lines_total": len(lines),
                    "lines_ok": lines_ok,
                    "errors": errors,
                    "duration_s": round(duration, 3),
                    "end_state": end_state,
                    "state": job.state,
                }
            )
            folder.write_result(result)
            self._last_job = {
                "job_id": job.job_id,
                "state": job.state,
                "end_state": end_state,
                "lines_ok": lines_ok,
                "lines_total": len(lines),
                "errors": errors,
                "duration_s": round(duration, 3),
            }
            try:
                clear_tmp(self.roots)
            except OSError:
                pass
            lock.release()
            self._aborted = False

    # ------------------------------------------------------------------ #
    # settings write (token bound to exact delta + read-back diff)
    # ------------------------------------------------------------------ #
    def rpc_set_profile(self, session: Session, params: dict) -> dict:
        machine_id = params.get("machine_id") or self.store.get_active_machine_id()
        delta = params.get("delta")
        token = params.get("token")
        if not machine_id or not isinstance(delta, dict) or not delta:
            raise RpcError(ERR_PARAMS, "machine_id and non-empty delta are required")
        scope = self._normalize_delta_scope({"machine_id": machine_id, "delta": delta})
        if scope["machine_id"] != self.store.get_active_machine_id():
            raise RpcError(ERR_STATE, "set_profile only applies to the active machine")
        if not self.tokens.consume(token, "set_profile", scope):
            self.audit(session.actor, "set_profile", scope, "denied:token", token)
            raise RpcError(ERR_PERMISSION, "missing or invalid single-use grant for this exact delta")
        streamer = self._require_streamer()
        try:
            profile = self.store.get_machine(machine_id)
        except KeyError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e
        try:
            for key, value in scope["delta"].items():
                v = int(value) if float(value).is_integer() else value
                streamer.send_line(f"${key}={v}")
            res = streamer.send_line("$$")
        except (GrblDeviceError, GrblTimeout) as e:
            self.audit(session.actor, "set_profile", scope, f"error:{e}", token)
            raise RpcError(ERR_DEVICE, str(e)) from e
        readback: dict[str, float] = {}
        for msg in res.get("messages", []):
            s = msg.strip()
            if s.startswith("$") and "=" in s:
                k, _, val = s[1:].partition("=")
                try:
                    readback[str(int(k))] = float(val) if "." in val else int(val)
                except ValueError:
                    continue
        expected = dict(profile.grbl_settings)
        expected.update({k: (int(v) if float(v).is_integer() else v) for k, v in scope["delta"].items()})
        from laserbeakd.grbl_nc import settings_delta

        diff = settings_delta(expected, readback)
        if not diff and readback:
            profile.grbl_settings = {k: readback.get(k, v) for k, v in profile.grbl_settings.items()}
            self.store.save_machine(profile)
        out = {
            "machine_id": machine_id,
            "applied": scope["delta"],
            "readback": readback,
            "diff": diff,
            "zero": len(diff) == 0,
        }
        self.audit(session.actor, "set_profile", scope, "ok" if out["zero"] else "diff", token)
        return out

    # ------------------------------------------------------------------ #
    # abort / shutdown
    # ------------------------------------------------------------------ #
    def rpc_abort(self, session: Session, params: dict) -> dict:
        was_streaming = self._state == "streaming"
        self._aborted = True
        if self._streamer is not None:
            try:
                self._streamer.abort()
            except Exception:
                pass
        self.audit(session.actor, "abort", {}, "ok")
        return {"aborted": True, "was_streaming": was_streaming}

    def wait_for_job(self, timeout: float = 5.0) -> None:
        t = self._stream_thread
        if t is not None:
            t.join(timeout=timeout)

    def shutdown(self) -> dict:
        was_streaming = self._state == "streaming"
        if was_streaming:
            try:
                self.rpc_abort(Session(actor="daemon"), {})
            except Exception:
                pass
        self.wait_for_job(timeout=5.0)
        self.detach()
        try:
            rotate_logs(self.roots)
        except OSError:
            pass
        self._set_state("idle")
        self._closed = True
        self.audit("daemon", "shutdown", {"was_streaming": was_streaming}, "ok")
        return {"ok": True, "was_streaming": was_streaming}

    def rpc_shutdown(self, session: Session, params: dict) -> dict:
        return self.shutdown()
