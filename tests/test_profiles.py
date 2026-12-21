import json

import pytest

from laserbeakd.paths import resolve_roots
from laserbeakd.profiles import (
    MachineProfile,
    MaterialPreset,
    ValidationError,
    match_profiles,
)
from laserbeakd.store import T1_PRO_DICT, WOOD_DICT, ProfileStore


def test_machine_round_trip():
    p = MachineProfile.from_dict(T1_PRO_DICT)
    again = MachineProfile.from_dict(p.to_dict())
    assert again.to_dict() == p.to_dict()
    assert p.work_area.x == 55
    assert p.s_scale.max == 1000
    assert p.grbl_settings["30"] == 1000
    assert p.transport.port_match == {"vid": "1A86", "pid": "7523"}


def test_material_round_trip():
    m = MaterialPreset.from_dict(WOOD_DICT)
    assert MaterialPreset.from_dict(m.to_dict()) == m


@pytest.mark.parametrize(
    "mutate,msg",
    [
        (lambda d: d.pop("transport"), "transport"),
        (lambda d: d.update(schema_version=2), "schema_version"),
        (lambda d: d.update(id="Bad Id"), "id"),
        (lambda d: d["controller"].update(dialect="marlin"), "dialect"),
        (lambda d: d["transport"].update(baud=0), "baud"),
        (lambda d: d["transport"].update(line_ending="\r"), "line_ending"),
        (lambda d: d["transport"].update(port_match={"vid": "ZZZZ"}), "port_match"),
        (lambda d: d["work_area"].update(x=-1), "work_area"),
        (lambda d: d["work_area"].update(origin="center"), "origin"),
        (lambda d: d["work_area"].update(margin_mm=30), "margin_mm"),
        (lambda d: d.update(laser_mode=2), "laser_mode"),
        (lambda d: d.update(feed_max_mm_per_min=0), "feed_max"),
        (lambda d: d["grbl_settings"].update({"30": "x"}), "grbl_settings"),
    ],
)
def test_machine_validation_rejects(mutate, msg):
    d = json.loads(json.dumps(T1_PRO_DICT))
    mutate(d)
    with pytest.raises(ValidationError) as exc:
        MachineProfile.from_dict(d)
    assert msg in str(exc.value)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(power_s=-1),
        lambda d: d.update(feed_mm_per_min=0),
        lambda d: d.update(passes=0),
        lambda d: d.update(id="nope!"),
    ],
)
def test_material_validation_rejects(mutate):
    d = json.loads(json.dumps(WOOD_DICT))
    mutate(d)
    with pytest.raises(ValidationError):
        MaterialPreset.from_dict(d)


def test_load_machine_id_mismatch(tmp_path):
    (tmp_path / "other.json").write_text(json.dumps(T1_PRO_DICT), encoding="utf-8")
    from laserbeakd.profiles import load_machine_profile

    with pytest.raises(ValidationError):
        load_machine_profile(tmp_path / "other.json")


def test_load_material(tmp_path):
    from laserbeakd.profiles import load_material_preset as load

    p = tmp_path / "wood.json"
    p.write_text(json.dumps(WOOD_DICT), encoding="utf-8")
    assert load(p).id == "wood"


def test_store_seed_and_active(tmp_path):
    roots = resolve_roots(data_dir=tmp_path)
    store = ProfileStore(roots)
    store.seed_defaults()
    assert [m.id for m in store.list_machines()] == ["hanboost-t1-pro"]
    assert [m.id for m in store.list_materials()] == ["wood"]
    assert store.get_active_machine_id() == "hanboost-t1-pro"
    assert store.get_active()["schema_version"] == 1
    with pytest.raises(KeyError):
        store.set_active("missing")
    # re-seeding is idempotent
    store.seed_defaults()
    assert len(store.list_machines()) == 1


def test_match_profiles_exact_and_fallback():
    p = MachineProfile.from_dict(T1_PRO_DICT)
    r = match_profiles([p], vid="1A86", pid="7523")
    assert r.matches == ["hanboost-t1-pro"] and not r.ambiguous
    r = match_profiles([p], vid="10C4", pid="EA60")
    assert r.matches == [] and not r.ambiguous

    d = json.loads(json.dumps(T1_PRO_DICT))
    d["id"] = "other"
    d["transport"]["port_match"] = {"description": "USB-SERIAL CH340"}
    q = MachineProfile.from_dict(d)
    r = match_profiles([p, q], vid=None, pid=None, description="USB-SERIAL CH340 (COM7)")
    assert r.matches == ["other"] and not r.ambiguous
    # description fallback when vid/pid missing on port
    r = match_profiles([q], description="USB-SERIAL CH340 (COM7)", vid=None, pid=None)
    assert r.matches == ["other"]
    # serial number fallback
    d2 = json.loads(json.dumps(T1_PRO_DICT))
    d2["id"] = "ser"
    d2["transport"]["port_match"] = {"serial_number": "ABC123"}
    s = MachineProfile.from_dict(d2)
    r = match_profiles([s], serial_number="abc123", vid=None, pid=None)
    assert r.matches == ["ser"]


def test_match_profiles_ambiguous_tie():
    a = MachineProfile.from_dict(T1_PRO_DICT)
    d = json.loads(json.dumps(T1_PRO_DICT))
    d["id"] = "second-ch340"
    b = MachineProfile.from_dict(d)
    r = match_profiles([a, b], vid="1A86", pid="7523")
    assert r.ambiguous is True
    assert sorted(r.matches) == ["hanboost-t1-pro", "second-ch340"]
