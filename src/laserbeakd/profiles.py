"""Machine-profile and material-preset schema with validation, plus port matching."""

from __future__ import annotations

import json
import re
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_VIDPID_RE = re.compile(r"^[0-9A-Fa-f]{4}$")
# LBK-26: a sane floor for `min_feed_mm_per_min`. It is the basis of the queued-motion
# budget (bed traversal / min_feed): an effectively-zero value would make the budget
# meaningless and mark a parked head as a legitimate slow move. LBK-38(e): a positive
# value below the floor (a pre-LBK-26 profile, e.g. min_feed 5) is clamped to the floor
# with a UserWarning instead of failing to load; non-positive / non-numeric still fail.
MIN_FEED_FLOOR_MM_PER_MIN = 10.0


class ValidationError(ValueError):
    """Raised when a profile/preset document fails schema validation."""


def _req(d: dict, key: str, kind: type | tuple[type, ...], where: str) -> Any:
    if key not in d:
        raise ValidationError(f"{where}: missing required field '{key}'")
    val = d[key]
    if not isinstance(val, kind) or isinstance(val, bool) and kind is not bool:
        raise ValidationError(f"{where}: field '{key}' has invalid type {type(val).__name__}")
    return val


def _check_id(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise ValidationError(f"{where}: id must match [a-z0-9][a-z0-9._-]{{0,63}}, got {value!r}")
    return value


def is_valid_id(value: Any) -> bool:
    """Strict machine/material id check: no path separators, no '..', no leading dot."""
    return isinstance(value, str) and bool(_ID_RE.match(value))


@dataclass
class Controller:
    dialect: str = "grbl"
    banner: str = ""
    producer: str = ""
    note: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> Controller:
        if not isinstance(d, dict):
            raise ValidationError("controller: must be an object")
        c = cls(
            dialect=_req(d, "dialect", str, "controller"),
            banner=d.get("banner", ""),
            producer=d.get("producer", ""),
            note=d.get("note", ""),
        )
        if c.dialect != "grbl":
            raise ValidationError(f"controller.dialect: unsupported {c.dialect!r}")
        return c

    def to_dict(self) -> dict:
        return {
            "dialect": self.dialect,
            "banner": self.banner,
            "producer": self.producer,
            "note": self.note,
        }


@dataclass
class Transport:
    type: str = "serial"
    port_match: dict[str, str] = field(default_factory=dict)
    baud: int = 115200
    line_ending: str = "\n"
    reset_on_open: bool = True
    settle_s: float = 1.5  # drain window after open (only boards that reset on open emit boot noise)

    @classmethod
    def from_dict(cls, d: dict) -> Transport:
        if not isinstance(d, dict):
            raise ValidationError("transport: must be an object")
        settle = d.get("settle_s", 1.5)
        if isinstance(settle, bool) or not isinstance(settle, (int, float)) or settle < 0:
            raise ValidationError("transport.settle_s: must be a number >= 0")
        t = cls(
            type=d.get("type", "serial"),
            port_match=dict(d.get("port_match", {}) or {}),
            baud=_req(d, "baud", int, "transport"),
            line_ending=d.get("line_ending", "\n"),
            reset_on_open=d.get("reset_on_open", True),
            settle_s=float(settle),
        )
        if t.type != "serial":
            raise ValidationError(f"transport.type: unsupported {t.type!r} (MVP is serial only)")
        if t.baud <= 0:
            raise ValidationError("transport.baud: must be positive")
        if t.line_ending not in ("\n", "\r\n"):
            raise ValidationError("transport.line_ending: must be '\\n' or '\\r\\n'")
        for k in ("vid", "pid"):
            v = t.port_match.get(k)
            if v is not None and (not isinstance(v, str) or not _VIDPID_RE.match(v)):
                raise ValidationError(f"transport.port_match.{k}: must be 4 hex chars, got {v!r}")
        return t

    def to_dict(self) -> dict:
        return {
            "type": self.type,
            "port_match": dict(self.port_match),
            "baud": self.baud,
            "line_ending": self.line_ending,
            "reset_on_open": self.reset_on_open,
            "settle_s": self.settle_s,
        }


@dataclass
class WorkArea:
    x: float = 55.0
    y: float = 55.0
    units: str = "mm"
    origin: str = "bottom-left"
    margin_mm: float = 0.5

    @classmethod
    def from_dict(cls, d: dict) -> WorkArea:
        if not isinstance(d, dict):
            raise ValidationError("work_area: must be an object")
        w = cls(
            x=_req(d, "x", (int, float), "work_area"),
            y=_req(d, "y", (int, float), "work_area"),
            units=d.get("units", "mm"),
            origin=d.get("origin", "bottom-left"),
            margin_mm=d.get("margin_mm", 0.5),
        )
        if w.units != "mm":
            raise ValidationError(f"work_area.units: only 'mm' supported, got {w.units!r}")
        if w.origin not in ("bottom-left", "top-left"):
            raise ValidationError(f"work_area.origin: unsupported {w.origin!r}")
        if w.x <= 0 or w.y <= 0:
            raise ValidationError("work_area: x and y must be positive")
        if w.margin_mm < 0 or 2 * w.margin_mm >= min(w.x, w.y):
            raise ValidationError("work_area.margin_mm: must be >= 0 and leave usable area")
        return w

    def to_dict(self) -> dict:
        return {
            "x": self.x,
            "y": self.y,
            "units": self.units,
            "origin": self.origin,
            "margin_mm": self.margin_mm,
        }


@dataclass
class SScale:
    max: float = 1000
    power_pct: str = "S / 10"

    @classmethod
    def from_dict(cls, d: dict) -> SScale:
        if not isinstance(d, dict):
            raise ValidationError("s_scale: must be an object")
        s = cls(max=_req(d, "max", (int, float), "s_scale"), power_pct=d.get("power_pct", "S / 10"))
        if s.max <= 0:
            raise ValidationError("s_scale.max: must be positive")
        return s

    def to_dict(self) -> dict:
        return {"max": self.max, "power_pct": self.power_pct}


@dataclass
class Homing:
    enabled: bool = True
    require_homed: bool = True

    @classmethod
    def from_dict(cls, d: dict) -> Homing:
        if not isinstance(d, dict):
            raise ValidationError("homing: must be an object")
        return cls(enabled=bool(d.get("enabled", True)), require_homed=bool(d.get("require_homed", True)))

    def to_dict(self) -> dict:
        return {"enabled": self.enabled, "require_homed": self.require_homed}


_KNOWN_PROFILE_KEYS = frozenset(
    {
        "schema_version",
        "id",
        "name",
        "controller",
        "transport",
        "work_area",
        "s_scale",
        "laser_mode",
        "feed_max_mm_per_min",
        "min_feed_mm_per_min",
        "homing",
        "soft_limits_enforced",
        "grbl_settings",
    }
)


@dataclass
class MachineProfile:
    schema_version: int
    id: str
    name: str
    controller: Controller
    transport: Transport
    work_area: WorkArea
    s_scale: SScale
    laser_mode: int
    feed_max_mm_per_min: float
    homing: Homing
    soft_limits_enforced: bool
    grbl_settings: dict[str, float] = field(default_factory=dict)
    # Slowest feed a job is expected to use on this machine. Bounds the motion-aware
    # ok-wait: the queued-motion estimate is capped at a full bed traversal at this feed.
    min_feed_mm_per_min: float = 60.0
    # Forward-compatibility / migration markers: unknown top-level keys preserved on round-trip.
    extra: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_dict(cls, d: dict) -> MachineProfile:
        if not isinstance(d, dict):
            raise ValidationError("machine profile: must be an object")
        sv = _req(d, "schema_version", int, "profile")
        if sv != 1:
            raise ValidationError(f"schema_version: unsupported {sv}")
        p = cls(
            schema_version=sv,
            id=_check_id(_req(d, "id", str, "profile"), "profile"),
            name=_req(d, "name", str, "profile"),
            controller=Controller.from_dict(_req(d, "controller", dict, "profile")),
            transport=Transport.from_dict(_req(d, "transport", dict, "profile")),
            work_area=WorkArea.from_dict(_req(d, "work_area", dict, "profile")),
            s_scale=SScale.from_dict(_req(d, "s_scale", dict, "profile")),
            laser_mode=_req(d, "laser_mode", int, "profile"),
            feed_max_mm_per_min=_req(d, "feed_max_mm_per_min", (int, float), "profile"),
            homing=Homing.from_dict(_req(d, "homing", dict, "profile")),
            soft_limits_enforced=bool(d.get("soft_limits_enforced", False)),
            grbl_settings={},
        )
        if p.laser_mode not in (0, 1):
            raise ValidationError("laser_mode: must be 0 or 1")
        if p.feed_max_mm_per_min <= 0:
            raise ValidationError("feed_max_mm_per_min: must be positive")
        min_feed = d.get("min_feed_mm_per_min", 60.0)
        if isinstance(min_feed, bool) or not isinstance(min_feed, (int, float)):
            raise ValidationError("min_feed_mm_per_min: must be a number")
        if float(min_feed) <= 0:
            raise ValidationError(
                f"min_feed_mm_per_min: must be positive (got {min_feed!r})"
            )
        if float(min_feed) < MIN_FEED_FLOOR_MM_PER_MIN:
            # LBK-38(e): the >= 10 mm/min floor used to reject previously valid profiles
            # (e.g. min_feed 5) with a ValidationError on load. Accept and clamp with a
            # warning so existing configs keep loading; migrate the file to the floor.
            warnings.warn(
                f"min_feed_mm_per_min {min_feed!r} is below the {MIN_FEED_FLOOR_MM_PER_MIN:g} "
                f"mm/min floor; clamping to {MIN_FEED_FLOOR_MM_PER_MIN:g} "
                f"(migrate config/machines/{p.id}.json)",
                UserWarning,
                stacklevel=2,
            )
            min_feed = MIN_FEED_FLOOR_MM_PER_MIN
        if float(min_feed) > float(p.feed_max_mm_per_min):
            raise ValidationError(
                f"min_feed_mm_per_min: must be <= feed_max_mm_per_min={p.feed_max_mm_per_min:g} "
                f"(got {min_feed!r})"
            )
        p.min_feed_mm_per_min = float(min_feed)
        raw_settings = d.get("grbl_settings", {}) or {}
        if not isinstance(raw_settings, dict):
            raise ValidationError("grbl_settings: must be an object")
        for k, v in raw_settings.items():
            if not str(k).lstrip("-").isdigit():
                raise ValidationError(f"grbl_settings: non-numeric setting key {k!r}")
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                raise ValidationError(f"grbl_settings[{k}]: must be numeric")
            p.grbl_settings[str(k)] = v
        extra_keys = {k: v for k, v in d.items() if k not in _KNOWN_PROFILE_KEYS}
        if extra_keys:
            p.extra = json.loads(json.dumps(extra_keys))
        return p

    def to_dict(self) -> dict:
        out = json.loads(json.dumps(self.extra)) if self.extra else {}
        out.update(
            {
                "schema_version": self.schema_version,
                "id": self.id,
                "name": self.name,
                "controller": self.controller.to_dict(),
                "transport": self.transport.to_dict(),
                "work_area": self.work_area.to_dict(),
                "s_scale": self.s_scale.to_dict(),
                "laser_mode": self.laser_mode,
                "feed_max_mm_per_min": self.feed_max_mm_per_min,
                "homing": self.homing.to_dict(),
                "soft_limits_enforced": self.soft_limits_enforced,
                "grbl_settings": dict(self.grbl_settings),
                "min_feed_mm_per_min": self.min_feed_mm_per_min,
            }
        )
        return out


@dataclass
class MaterialPreset:
    schema_version: int
    id: str
    power_s: float
    feed_mm_per_min: float
    passes: int = 1
    note: str = ""
    thickness_mm: float | None = None
    match: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict) -> MaterialPreset:
        if not isinstance(d, dict):
            raise ValidationError("material preset: must be an object")
        sv = _req(d, "schema_version", int, "material")
        if sv != 1:
            raise ValidationError(f"material schema_version: unsupported {sv}")
        thickness = d.get("thickness_mm")
        if thickness is not None:
            if isinstance(thickness, bool) or not isinstance(thickness, (int, float)):
                raise ValidationError("material thickness_mm: must be numeric or null")
            if thickness < 0:
                raise ValidationError("material thickness_mm: must be >= 0")
        match = d.get("match", {}) or {}
        if not isinstance(match, dict):
            raise ValidationError("material match: must be an object")
        for k in ("material", "machine", "head"):
            v = match.get(k)
            if v is not None and not isinstance(v, str):
                raise ValidationError(f"material match.{k}: must be a string or null")
        mt = match.get("thickness_mm")
        if mt is not None and (isinstance(mt, bool) or not isinstance(mt, (int, float))):
            raise ValidationError("material match.thickness_mm: must be numeric or null")
        m = cls(
            schema_version=sv,
            id=_check_id(_req(d, "id", str, "material"), "material"),
            power_s=_req(d, "power_s", (int, float), "material"),
            feed_mm_per_min=_req(d, "feed_mm_per_min", (int, float), "material"),
            passes=_req(d, "passes", int, "material"),
            note=d.get("note", ""),
            thickness_mm=thickness,
            match=dict(match),
        )
        if m.power_s < 0:
            raise ValidationError("material power_s: must be >= 0")
        if m.feed_mm_per_min < 0.001:
            raise ValidationError("material feed_mm_per_min: must be >= 0.001")
        if m.passes < 1:
            raise ValidationError("material passes: must be >= 1")
        return m

    def to_dict(self) -> dict:
        out = {
            "schema_version": self.schema_version,
            "id": self.id,
            "power_s": self.power_s,
            "feed_mm_per_min": self.feed_mm_per_min,
            "passes": self.passes,
            "note": self.note,
        }
        if self.thickness_mm is not None:
            out["thickness_mm"] = self.thickness_mm
        if self.match:
            out["match"] = dict(self.match)
        return out

    def match_material(self) -> str | None:
        return self.match.get("material")


def select_material(
    materials: list[MaterialPreset],
    *,
    material: str | None = None,
    thickness_mm: float | None = None,
    machine_id: str | None = None,
    head: str | None = None,
    thickness_tolerance_mm: float = 0.5,
) -> MaterialPreset | None:
    """Pick the best preset by match keys (material/thickness/machine/head).

    `machine=None` and `head=None` in a preset are wildcards. Ties prefer the preset with
    the closest thickness match, then the most specific match, then preset id order.
    """
    ranked: list[tuple[int, float, int, str, MaterialPreset]] = []
    for m in materials:
        mm = dict(m.match or {})
        pm = mm.get("material") or (m.id if material is None else None)
        if material and (pm or "").lower() != material.lower():
            continue
        pmac = mm.get("machine")
        if machine_id and pmac and pmac != machine_id:
            continue
        phead = mm.get("head")
        if head and phead and phead != head:
            continue
        if head is None and phead:
            continue
        pth = mm.get("thickness_mm", m.thickness_mm)
        if thickness_mm is not None:
            if pth is None:
                continue
            delta = abs(float(pth) - float(thickness_mm))
            if delta > thickness_tolerance_mm:
                continue
        else:
            delta = 0.0
        specificity = sum(1 for k in ("material", "thickness_mm", "machine", "head") if mm.get(k) is not None)
        ranked.append((specificity, -delta, len(ranked), m.id, m))
    if not ranked:
        return None
    # highest specificity, then smallest thickness delta (stored negated), then insertion order
    ranked.sort(key=lambda r: (-r[0], -r[1], r[2]))
    return ranked[0][4]


def load_json(path: Path) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValidationError(f"{path}: invalid JSON: {e}") from e


def load_machine_profile(path: Path) -> MachineProfile:
    try:
        p = MachineProfile.from_dict(load_json(path))
    except ValidationError as e:
        raise ValidationError(
            f"{path}: {e}. Fix the JSON or remove the file and re-run 'laserbeakd seed'."
        ) from e
    if path.stem != p.id:
        raise ValidationError(f"{path}: id '{p.id}' does not match filename stem '{path.stem}'")
    return p


def load_material_preset(path: Path) -> MaterialPreset:
    m = MaterialPreset.from_dict(load_json(path))
    if path.stem != m.id:
        raise ValidationError(f"{path}: id '{m.id}' does not match filename stem '{path.stem}'")
    return m


@dataclass
class MatchResult:
    matches: list[str]
    ambiguous: bool


def match_profiles(
    profiles: list[MachineProfile],
    *,
    vid: str | None = None,
    pid: str | None = None,
    description: str | None = None,
    serial_number: str | None = None,
) -> MatchResult:
    """Match a port to profiles. VID/PID when present, else description/serial fallback.

    Returns ambiguous=True when more than one profile matches.
    """
    vid_u = vid.upper() if vid else None
    pid_u = pid.upper() if pid else None
    desc_u = (description or "").lower()
    serial_u = (serial_number or "").lower()

    exact: list[MachineProfile] = []
    fallback: list[MachineProfile] = []
    for p in profiles:
        pm = p.transport.port_match
        p_vid = pm.get("vid")
        p_pid = pm.get("pid")
        if vid_u and pid_u and p_vid and p_pid:
            if p_vid.upper() == vid_u and p_pid.upper() == pid_u:
                exact.append(p)
            continue
        if pm.get("description") and desc_u and pm["description"].lower() in desc_u:
            fallback.append(p)
        elif pm.get("serial_number") and serial_u and pm["serial_number"].lower() == serial_u:
            fallback.append(p)
    chosen = exact or fallback
    ids = [p.id for p in chosen]
    return MatchResult(matches=ids, ambiguous=len(ids) > 1)
