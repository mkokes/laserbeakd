import json
import time

import pytest

from laserbeakd.artwork import prepare_job
from laserbeakd.daemon import Daemon, RpcError, Session
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.jobs import create_job
from laserbeakd.paths import resolve_roots
from laserbeakd.profiles import MachineProfile, Transport, ValidationError
from laserbeakd.store import T1_PRO_DICT, ProfileStore

SVG_RECT = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 10">'
    '<rect x="0" y="0" width="20" height="10"/></svg>'
)


def _env(tmp_path, **daemon_kw):
    roots = resolve_roots(data_dir=tmp_path).ensure()
    store = ProfileStore(roots)
    store.seed_defaults()
    fakes = []

    def factory(**kw):
        for k in ("port", "baudrate", "timeout"):
            kw.pop(k, None)
        f = FakeGrblSerial(boot_noise=[])
        fakes.append(f)
        return f

    kw = {"settle": 0.01, "stream_timeout": 0.5}
    kw.update(daemon_kw)
    d = Daemon(roots, serial_factory=factory, **kw)
    admin = Session(actor="cli", admin=True)
    return {"roots": roots, "store": store, "daemon": d, "admin": admin, "fakes": fakes}


def _session(d, admin, level="machine"):
    s = Session(actor="agent")
    d.register_session(s)
    d.handle(admin, "grant_access", {"level": level, "session_id": s.id})
    return s


# --------------------------------------------------------------------------- #
# send grant bound to machine_id
# --------------------------------------------------------------------------- #
def test_send_grant_bound_to_machine_id(tmp_path):
    e = _env(tmp_path)
    d, store, admin = e["daemon"], e["store"], e["admin"]
    # second machine profile (different S scale) stored; A stays active
    second = json.loads(json.dumps(T1_PRO_DICT))
    second["id"] = "second-laser"
    second["s_scale"]["max"] = 255
    store.save_machine(MachineProfile.from_dict(second))

    s = _session(d, admin)
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    job = create_job(e["roots"], slug="j", input_bytes=b"x")
    job.gcode_path.write_text("G21\nG90\nM5\n", encoding="utf-8")
    job.write_result({"machine_id": "hanboost-t1-pro"})
    d.handle(s, "arm_job", {"job_id": job.job_id})
    minted = d.handle(admin, "mint_grant", {"kind": "send", "scope": {"job_id": job.job_id}})
    assert minted["scope"] == {"job_id": job.job_id, "machine_id": "hanboost-t1-pro"}
    token = minted["token"]

    # switching the active machine makes arm_job refuse a job prepared for another machine
    d.handle(s, "use_machine", {"machine_id": "second-laser"})
    with pytest.raises(RpcError) as exc:
        d.handle(s, "arm_job", {"job_id": job.job_id})
    assert exc.value.code == -32004
    assert "prepared for machine" in exc.value.message

    # back on machine A the token was bound to A; a grant minted for B cannot run on A
    d.handle(s, "use_machine", {"machine_id": "hanboost-t1-pro"})
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    d.handle(s, "arm_job", {"job_id": job.job_id})
    tok_b = d.handle(
        admin, "mint_grant",
        {"kind": "send", "scope": {"job_id": job.job_id, "machine_id": "second-laser"}},
    )["token"]
    with pytest.raises(RpcError) as exc:
        d.handle(s, "send", {"job_id": job.job_id, "token": tok_b})
    assert exc.value.code == -32001
    # the A-bound token still works (refusal above did not consume it)
    d.handle(s, "send", {"job_id": job.job_id, "token": token})
    d.wait_for_job(timeout=3)
    assert d.state == "idle"


# --------------------------------------------------------------------------- #
# configurable port-open settle
# --------------------------------------------------------------------------- #
def test_transport_settle_s_schema_and_attach(tmp_path):
    t = Transport.from_dict({"type": "serial", "baud": 115200, "settle_s": 0.25})
    assert t.settle_s == 0.25 and t.to_dict()["settle_s"] == 0.25
    assert Transport.from_dict({"type": "serial", "baud": 115200}).settle_s == 1.5
    p = MachineProfile.from_dict(T1_PRO_DICT)
    assert p.transport.settle_s == 1.5
    bad = json.loads(json.dumps(T1_PRO_DICT))
    bad["transport"]["settle_s"] = -1
    with pytest.raises(ValidationError):
        MachineProfile.from_dict(bad)

    # Daemon(settle=None) waits for the profile's settle_s on attach
    e = _env(tmp_path, settle=None)
    store, d = e["store"], e["daemon"]
    prof = store.get_machine("hanboost-t1-pro")
    prof.transport.settle_s = 0.08
    store.save_machine(prof)
    t0 = time.monotonic()
    d.attach("FAKE0")
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.07, f"attach did not honour profile settle_s ({elapsed:.3f}s)"


# --------------------------------------------------------------------------- #
# open_paths preflight false positive on raster
# --------------------------------------------------------------------------- #
def test_raster_preflight_has_no_open_paths_issue(tmp_path):
    from PIL import Image, ImageDraw

    e = _env(tmp_path)
    src = tmp_path / "sq.png"
    img = Image.new("RGB", (32, 32), (255, 255, 255))
    ImageDraw.Draw(img).rectangle([8, 8, 20, 20], fill=(0, 0, 0))
    img.save(src)
    res = prepare_job(e["roots"], src, material="wood", thickness_mm=3.0, mode="threshold")
    codes = {i["code"] for i in res["preflight"]["issues"]}
    assert "open_paths" not in codes
    # SVG still reports real open paths
    svg = tmp_path / "open.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20">'
        '<path d="M0 0 L20 0 L20 20"/></svg>',
        encoding="utf-8",
    )
    res_svg = prepare_job(e["roots"], svg, material="wood", thickness_mm=3.0)
    assert any(i["code"] == "open_paths" for i in res_svg["preflight"]["issues"])
