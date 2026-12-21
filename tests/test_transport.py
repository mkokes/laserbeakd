import os
from types import SimpleNamespace

import pytest

from laserbeakd.discovery import PortInfo, discover_ports, match_ports
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.profiles import MachineProfile
from laserbeakd.store import T1_PRO_DICT
from laserbeakd.transport import (
    GrblDeviceError,
    GrblStreamer,
    GrblTimeout,
    classify_line,
    parse_status,
    probe,
)


def _port(device, vid, pid, desc="USB-SERIAL CH340", serial=None, hwid="USB VID:PID=1A86:7523"):
    return SimpleNamespace(device=device, vid=vid, pid=pid, description=desc, serial_number=serial, hwid=hwid)


def test_discover_ports_formats_vid_pid():
    ports = discover_ports(
        lambda: [_port("COM7", 0x1A86, 0x7523), _port("/dev/ttyS0", None, None, desc="n/a")]
    )
    assert ports[0] == PortInfo(
        device="COM7", vid="1A86", pid="7523", description="USB-SERIAL CH340",
        serial_number=None, hwid="USB VID:PID=1A86:7523",
    )
    assert ports[1].vid is None and ports[1].pid is None


def test_match_ports_and_ambiguity():
    p = MachineProfile.from_dict(T1_PRO_DICT)
    cands = match_ports([p], [PortInfo("COM7", "1A86", "7523", "USB-SERIAL CH340")])
    assert cands[0].machine_ids == ["hanboost-t1-pro"] and not cands[0].ambiguous

    second = dict(T1_PRO_DICT)
    second["id"] = "second"
    q = MachineProfile.from_dict(second)
    cands = match_ports([p, q], [PortInfo("COM7", "1A86", "7523", "USB-SERIAL CH340")])
    assert cands[0].ambiguous is True
    assert sorted(cands[0].machine_ids) == ["hanboost-t1-pro", "second"]
    # mac-style port with no vid/pid: unmatched unless description matches
    cands = match_ports([p], [PortInfo("/dev/cu.usbserial-1", None, None, "USB Serial")])
    assert cands[0].machine_ids == [] and cands[0].ambiguous is False


def test_classify_and_parse_status():
    assert classify_line("ok") == ("ok", "ok")
    assert classify_line("error:20") == ("error", "20")
    assert classify_line("ALARM:2") == ("alarm", "2")
    assert classify_line("<Idle|WPos:1.0,2.0,0.0|FS:0,0>")[0] == "status"
    assert classify_line("[MSG:Home]") == ("info", "[MSG:Home]")
    assert classify_line("Grbl 1.1h ['$' for help]")[0] == "banner"
    st = parse_status("<Idle|WPos:1.500,2.250,0.000|FS:300,400|Pn:XYZ>")
    assert st["state"] == "Idle"
    assert st["wpos"] == [1.5, 2.25, 0.0]
    assert st["fs"] == [300.0, 400.0]
    assert st["fields"] == {"Pn": "XYZ"}


def test_probe_fake_device_drains_and_parses():
    conns = []

    def factory(port, baudrate, timeout):
        c = FakeGrblSerial()
        conns.append((port, baudrate, c))
        return c

    r = probe("FAKE0", baud=115200, timeout=0.5, settle=0.05, serial_factory=factory)
    assert r.ok and r.healthy
    assert r.banner == "Grbl 1.1h"
    assert r.producer == "THMG LS WIFI V1.1"
    assert r.version.startswith("1.1h")
    assert r.settings["30"] == 1000 and r.settings["32"] == 1 and r.settings["130"] == 55
    assert r.status["state"] == "Idle"
    assert any("ESP-ROM" in n for n in r.boot_noise)
    assert conns[0][0] == "FAKE0" and conns[0][1] == 115200
    assert conns[0][2].closed


def test_probe_silent_port_times_out_without_hanging():
    class Silent:
        closed = False

        def write(self, data):
            return len(data)

        def flush(self):
            pass

        def readline(self):
            return b""

        def close(self):
            self.closed = True

    r = probe("COM99", timeout=0.1, settle=0.05, serial_factory=lambda **kw: Silent())
    assert not r.ok and not r.healthy
    assert "banner" in r.error


def test_probe_open_failure():
    def boom(**kw):
        raise OSError("Access is denied")

    r = probe("COM7", serial_factory=boom)
    assert not r.ok and "open failed" in r.error


def test_probe_handles_crlf_double_ok_fork():
    # Vendor fork emits double ok on CRLF; probe sends LF, still verify it parses.
    def factory(**kw):
        return FakeGrblSerial(line_ending_mode="lf")

    r = probe("FAKE0", timeout=0.5, settle=0.02, serial_factory=factory)
    assert r.healthy and r.settings["110"] == 1000


def test_probe_reset_on_open_rebanner():
    state = {"n": 0}

    def factory(**kw):
        state["n"] += 1
        return FakeGrblSerial()

    r1 = probe("FAKE0", timeout=0.5, settle=0.02, serial_factory=factory)
    r2 = probe("FAKE0", timeout=0.5, settle=0.02, serial_factory=factory)
    assert r1.ok and r2.ok and state["n"] == 2


def test_streamer_single_outstanding_ok():
    conn = FakeGrblSerial(boot_noise=[])
    s = GrblStreamer(conn, timeout=0.5)
    s.send_line("$X")  # drain banner+ok on first write if any
    # consume remaining queued lines from reset banner
    conn.reset_input_buffer()
    results = list(s.stream(["G21", "G90", "M5", "G0 X1 Y1", "M3 S400", "G1 X10 Y10 F300", "M5"]))
    assert all(r["ok"] for r in results)
    assert len(results) == 7
    sent = [w.decode() for w in conn.written]
    # each line written ended with LF only (no CR)
    assert all(not w.endswith("\r\n") and "\r" not in w for w in sent)


def test_streamer_error_and_alarm():
    conn = FakeGrblSerial(boot_noise=[])
    s = GrblStreamer(conn, timeout=0.5)
    conn.reset_input_buffer()
    with pytest.raises(GrblDeviceError) as exc:
        s.send_line("NOTACOMMAND")
    assert "error:20" in str(exc.value)
    conn.state = "Alarm"
    with pytest.raises(GrblDeviceError) as exc:
        s.send_line("G1 X1")
    assert "ALARM:2" in str(exc.value)


def test_streamer_timeout_and_stall():
    conn = FakeGrblSerial(boot_noise=[], stall_after=0)
    s = GrblStreamer(conn, timeout=0.05)
    conn.reset_input_buffer()
    with pytest.raises(GrblTimeout):
        s.send_line("G0 X1")


def test_streamer_realtime_status_and_abort():
    conn = FakeGrblSerial(boot_noise=[])
    s = GrblStreamer(conn, timeout=0.2)
    conn.state = "Run"
    conn.reset_input_buffer()
    # opening the fake port resets the board on first write; poll until settled
    st = s.request_status()
    conn.state = "Run"
    conn.reset_input_buffer()
    st = s.request_status()
    assert st["state"] == "Run"
    s.feed_hold()
    assert conn.state == "Hold"
    s.cycle_start()
    assert conn.state == "Run"
    s.abort()
    assert conn.state == "Idle"
    assert b"!" in b"".join(conn.written) and b"\x18" in b"".join(conn.written)
    assert s.unlock()["ok"] is True


def test_fake_serial_settings_write_and_progress():
    conn = FakeGrblSerial(boot_noise=[])
    s = GrblStreamer(conn, timeout=0.2)
    conn.reset_input_buffer()
    s.send_line("$32=1")
    assert conn.settings["32"] == 1
    calls = []
    list(s.stream(["G0 X1", "G0 X2"], on_progress=lambda done, total: calls.append((done, total))))
    assert calls == [(1, 2), (2, 2)]


@pytest.mark.hardware
def test_hardware_probe_live_device():
    port = os.environ.get("LASERBEAKD_PORT", "")
    assert port, "LASERBEAKD_PORT must name a live device"
    r = probe(port, timeout=3.0, settle=2.0)
    assert r.ok, r.error
    assert r.healthy
