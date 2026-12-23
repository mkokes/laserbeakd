import json

import pytest

from laserbeakd.daemon import Daemon, RpcError, Session
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.paths import resolve_roots
from laserbeakd.store import ProfileStore

SVG_RECT = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 10">'
    '<rect x="0" y="0" width="20" height="10"/></svg>'
)


def test_daemon_prepare_preview_send_roundtrip(tmp_path):
    roots = resolve_roots(data_dir=tmp_path).ensure()
    store = ProfileStore(roots)
    store.seed_defaults()
    fakes = []

    def factory(**kw):
        for k in ("port", "baudrate", "timeout"):
            kw.pop(k, None)
        kw.setdefault("boot_noise", [])
        f = FakeGrblSerial(**kw)
        fakes.append(f)
        return f

    d = Daemon(roots, serial_factory=factory, settle=0.01, stream_timeout=0.5)
    src = tmp_path / "logo.svg"
    src.write_text(SVG_RECT, encoding="utf-8")

    admin = Session(actor="cli", admin=True)
    designer = Session(actor="agent")
    d.register_session(designer)
    d.handle(admin, "grant_access", {"level": "design", "session_id": designer.id})
    prep = d.handle(designer, "prepare_job", {"source": str(src), "material": "wood", "thickness_mm": 3.0})
    assert prep["chosen_preset_id"] == "wood"
    assert prep["armed"]["state"] == "armed"
    assert d.state == "armed"
    job_id = prep["job_id"]

    # preview is read-only: a plain read session can call it
    reader = Session(actor="agent")
    prev = d.handle(reader, "preview", {"job_id": job_id})
    assert prev["preview_exists"] is True
    assert prev["inside_bed"] is True
    assert prev["summary"].endswith("issues found")

    # machine session streams the prepared job end-to-end on the fake controller
    ops = Session(actor="agent")
    d.register_session(ops)
    d.handle(admin, "grant_access", {"level": "machine", "session_id": ops.id})
    d.handle(ops, "attach", {"port": "FAKE0"})
    d.handle(ops, "home", {})
    token = d.handle(admin, "mint_grant", {"kind": "send", "scope": {"job_id": job_id}})["token"]
    started = d.handle(ops, "send", {"job_id": job_id, "token": token})
    d.wait_for_job(timeout=5)
    assert d.state == "idle"
    result = json.loads((roots.jobs_dir / job_id / "result.json").read_text(encoding="utf-8"))
    assert result["lines_total"] == started["lines_total"]
    assert result["lines_ok"] == result["lines_total"]
    assert result["errors"] == [] and result["end_state"] == "Idle"
    assert result["chosen_preset_id"] == "wood"
    st = d.handle(reader, "get_status", {})
    assert st["last_job"]["job_id"] == job_id and st["percent"] == 100.0


def test_daemon_prepare_job_requires_design_and_valid_source(tmp_path):
    roots = resolve_roots(data_dir=tmp_path).ensure()
    store = ProfileStore(roots)
    store.seed_defaults()
    d = Daemon(roots, serial_factory=lambda **kw: FakeGrblSerial(boot_noise=[]), settle=0.01)
    src = tmp_path / "logo.svg"
    src.write_text(SVG_RECT, encoding="utf-8")
    reader = Session(actor="agent")
    with pytest.raises(RpcError) as exc:
        d.handle(reader, "prepare_job", {"source": str(src)})
    assert exc.value.code == -32001
    admin = Session(actor="cli", admin=True)
    designer = Session(actor="agent")
    d.register_session(designer)
    d.handle(admin, "grant_access", {"level": "design", "session_id": designer.id})
    with pytest.raises(RpcError) as exc:
        d.handle(designer, "prepare_job", {"source": str(tmp_path / "missing.svg")})
    assert exc.value.code == -32602
    with pytest.raises(RpcError) as exc:
        d.handle(reader, "preview", {"job_id": "nope"})
    assert exc.value.code == -32002
