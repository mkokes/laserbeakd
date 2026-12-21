"""GRBL vendor `.nc` / `$$` dump parser and profile seeding."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from laserbeakd.profiles import MachineProfile

_SETTING_RE = re.compile(r"^\$(\d+)\s*=\s*(-?\d+(?:\.\d+)?)\s*$")
_BRACKET_RE = re.compile(r"^\[([A-Za-z_]+):(.*)\]$")


@dataclass
class NcProfile:
    grbl_settings: dict[str, float] = field(default_factory=dict)
    meta: dict[str, str] = field(default_factory=dict)
    raw_lines: list[str] = field(default_factory=list)

    @property
    def producer(self) -> str:
        return self.meta.get("PRODUCER", "")

    @property
    def version(self) -> str:
        return self.meta.get("VER", "")


def parse_nc(text: str) -> NcProfile:
    """Parse a `.nc` GRBL `$$` dump. Handles CRLF, blank lines, comments and [KEY:VALUE] lines."""
    out = NcProfile()
    for raw in text.splitlines():
        line = raw.strip().strip("\r\n\x00")
        if not line:
            continue
        out.raw_lines.append(line)
        if line.startswith(";") or line.startswith("#"):
            continue
        m = _SETTING_RE.match(line)
        if m:
            key, val = m.group(1), m.group(2)
            out.grbl_settings[key] = int(val) if "." not in val else float(val)
            continue
        b = _BRACKET_RE.match(line)
        if b:
            out.meta[b.group(1).upper()] = b.group(2).strip()
            continue
        # ignore ok / banner / anything else
    return out


def profile_from_nc(text: str, *, machine_id: str, name: str, **overrides) -> MachineProfile:
    """Build a MachineProfile from a `.nc` dump plus explicit capability fields.

    Capability fields (work_area, s_scale, transport, ...) are passed via overrides;
    settings derived from `$$` win where relevant (30 -> s_scale.max, 32 -> laser_mode,
    110/111 -> feed ceiling, 130/131 -> work area, 22 -> homing.enabled).
    """
    nc = parse_nc(text)
    g = nc.grbl_settings
    work_x = g.get("130", 55)
    work_y = g.get("131", 55)
    feed_110 = g.get("110")
    feed_111 = g.get("111")
    feeds = [f for f in (feed_110, feed_111) if f is not None]
    feed_max = min(feeds) if feeds else 1000
    data: dict = {
        "schema_version": 1,
        "id": machine_id,
        "name": name,
        "controller": {
            "dialect": "grbl",
            "banner": "Grbl 1.1h",
            "producer": nc.producer,
        },
        "transport": {"type": "serial", "baud": 115200, "line_ending": "\n", "reset_on_open": True},
        "work_area": {
            "x": work_x,
            "y": work_y,
            "units": "mm",
            "origin": "bottom-left",
            "margin_mm": 0.5,
        },
        "s_scale": {"max": g.get("30", 1000), "power_pct": "S / 10"},
        "laser_mode": int(g.get("32", 1)),
        "feed_max_mm_per_min": feed_max,
        "homing": {"enabled": bool(g.get("22", 1)), "require_homed": True},
        "soft_limits_enforced": bool(g.get("20", 0)),
        "grbl_settings": g,
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key].update(value)
        else:
            data[key] = value
    return MachineProfile.from_dict(data)


def settings_delta(expected: dict[str, float], actual: dict[str, float]) -> dict[str, dict]:
    """Diff two setting maps. Returns {key: {'expected': x, 'actual': y}} for mismatches/missing."""
    delta: dict[str, dict] = {}
    for key, exp in expected.items():
        act = actual.get(key)
        if act is None:
            delta[key] = {"expected": exp, "actual": None}
        elif isinstance(exp, (int, float)) and isinstance(act, (int, float)):
            if abs(exp - act) > 1e-9:
                delta[key] = {"expected": exp, "actual": act}
    return delta
