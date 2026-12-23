from laserbeakd.grbl_nc import parse_nc, profile_from_nc, settings_delta

NC_TEXT = "\r\n".join(
    [
        "$0=10",
        "$10=0",
        "$20=0",
        "$21=1",
        "$22=1",
        "$23=3",
        "$30=1000",
        "$31=0",
        "$32=1",
        "$110=1000",
        "$111=1000",
        "$130=55",
        "$131=55.0",
        "",
        "ok",
    ]
)

DUMP_WITH_HEADER = "[PRODUCER:THMG LS WIFI V1.1]\r\n[VER:1.1h.20190825:]\r\n" + NC_TEXT


def test_parse_nc_crlf():
    nc = parse_nc(NC_TEXT)
    assert nc.grbl_settings["30"] == 1000
    assert nc.grbl_settings["130"] == 55
    assert isinstance(nc.grbl_settings["131"], float)
    assert nc.grbl_settings["21"] == 1
    assert set(nc.grbl_settings) == {"0", "10", "20", "21", "22", "23", "30", "31", "32", "110", "111", "130", "131"}


def test_parse_nc_bracket_lines():
    nc = parse_nc(DUMP_WITH_HEADER)
    assert nc.producer == "THMG LS WIFI V1.1"
    assert nc.version == "1.1h.20190825:"
    assert nc.grbl_settings["32"] == 1


def test_parse_nc_ignores_comments_and_garbage():
    nc = parse_nc("; comment\n\n  $32=1  \nBooting esp32...\n]")
    assert nc.grbl_settings == {"32": 1}


def test_profile_from_nc():
    p = profile_from_nc(
        DUMP_WITH_HEADER,
        machine_id="hanboost-t1-pro",
        name="Hanboost T1 Pro",
        transport={"port_match": {"vid": "1A86", "pid": "7523"}},
    )
    assert p.controller.producer == "THMG LS WIFI V1.1"
    assert p.s_scale.max == 1000
    assert p.laser_mode == 1
    assert p.feed_max_mm_per_min == 1000
    assert p.work_area.x == 55 and p.work_area.y == 55
    assert p.homing.enabled is True
    assert p.soft_limits_enforced is False
    assert p.transport.port_match == {"vid": "1A86", "pid": "7523"}


def test_settings_delta():
    d = settings_delta({"30": 1000, "32": 1, "110": 1000}, {"30": 1000, "32": 0})
    assert d == {"32": {"expected": 1, "actual": 0}, "110": {"expected": 1000, "actual": None}}
    assert settings_delta({"30": 1000}, {"30": 1000}) == {}
