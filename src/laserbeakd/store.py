"""Profile store: machines, materials, active machine selection, and default seed data."""

from __future__ import annotations

import json
from pathlib import Path

from laserbeakd.paths import Roots
from laserbeakd.profiles import (
    MachineProfile,
    MaterialPreset,
    ValidationError,
    is_valid_id,
    load_machine_profile,
    load_material_preset,
    match_profiles,
)

DEFAULT_MACHINE_ID = "hanboost-t1-pro"
SEED_VERSION = 1

T1_PRO_DICT: dict = {
    "schema_version": 1,
    "id": "hanboost-t1-pro",
    "name": "Hanboost T1 Pro",
    "controller": {
        "dialect": "grbl",
        "banner": "Grbl 1.1h",
        "producer": "THMG LS WIFI V1.1",
        "note": "vendor fork: error codes > 38 unverified",
    },
    "transport": {
        "type": "serial",
        "port_match": {"vid": "1A86", "pid": "7523"},
        "baud": 115200,
        "line_ending": "\n",
        # Empirical (live T1 Pro, 2026-12-23): opening COM8 with pyserial defaults
        # (DTR=True, RTS=True) does NOT reset the ESP32 and emits nothing; a Ctrl-X
        # soft reset (or DTR toggle) is needed to elicit the banner.
        "reset_on_open": False,
        "settle_s": 1.5,
    },
    "work_area": {"x": 55, "y": 55, "units": "mm", "origin": "bottom-left", "margin_mm": 0.5},
    "s_scale": {"max": 1000, "power_pct": "S / 10"},
    "laser_mode": 1,
    "feed_max_mm_per_min": 1000,
    "min_feed_mm_per_min": 300,
    "homing": {"enabled": True, "require_homed": True},
    "soft_limits_enforced": False,
    "grbl_settings": {
        "30": 1000,
        "32": 1,
        "110": 1000,
        "111": 1000,
        "130": 55,
        "131": 55,
        "21": 1,
        "22": 1,
        "23": 3,
    },
}

WOOD_DICT: dict = {
    "schema_version": 1,
    "id": "wood",
    "power_s": 400,
    "feed_mm_per_min": 300,
    "passes": 1,
    "thickness_mm": 3.0,
    "match": {
        "material": "wood",
        "thickness_mm": 3.0,
        "machine": "hanboost-t1-pro",
        "head": None,
    },
    "note": "measured on T1 Pro; ~0.08 J/mm reads dark, 0.04 clean",
}


def _valid_id(value: str) -> str:
    if not is_valid_id(value):
        raise KeyError(f"invalid id: {value!r}")
    return value


def _merge_defaults(existing: dict, defaults: dict) -> bool:
    """Fill missing keys from `defaults` into `existing` without overwriting user edits."""
    changed = False
    for k, v in defaults.items():
        if k not in existing:
            existing[k] = json.loads(json.dumps(v))
            changed = True
        elif isinstance(v, dict) and isinstance(existing[k], dict):
            if _merge_defaults(existing[k], v):
                changed = True
    return changed


class ProfileStore:
    def __init__(self, roots: Roots):
        self.roots = roots

    # --- machines ---
    def list_machines(self) -> list[MachineProfile]:
        if not self.roots.machines_dir.is_dir():
            return []
        out = []
        for p in sorted(self.roots.machines_dir.glob("*.json")):
            out.append(load_machine_profile(p))
        return out

    def get_machine(self, machine_id: str) -> MachineProfile:
        _valid_id(machine_id)
        path = self.roots.machines_dir / f"{machine_id}.json"
        if not path.is_file():
            raise KeyError(f"unknown machine: {machine_id}")
        return load_machine_profile(path)

    def save_machine(self, profile: MachineProfile) -> Path:
        # round-trip through schema validation
        validated = MachineProfile.from_dict(profile.to_dict())
        _valid_id(validated.id)
        self.roots.machines_dir.mkdir(parents=True, exist_ok=True)
        path = self.roots.machines_dir / f"{validated.id}.json"
        path.write_text(json.dumps(validated.to_dict(), indent=2) + "\n", encoding="utf-8")
        return path

    def delete_machine(self, machine_id: str) -> bool:
        _valid_id(machine_id)
        path = self.roots.machines_dir / f"{machine_id}.json"
        if path.is_file():
            path.unlink()
            return True
        return False

    # --- materials ---
    def list_materials(self) -> list[MaterialPreset]:
        if not self.roots.materials_dir.is_dir():
            return []
        return [load_material_preset(p) for p in sorted(self.roots.materials_dir.glob("*.json"))]

    def get_material(self, material_id: str) -> MaterialPreset:
        _valid_id(material_id)
        path = self.roots.materials_dir / f"{material_id}.json"
        if not path.is_file():
            raise KeyError(f"unknown material: {material_id}")
        return load_material_preset(path)

    def save_material(self, preset: MaterialPreset) -> Path:
        validated = MaterialPreset.from_dict(preset.to_dict())
        _valid_id(validated.id)
        self.roots.materials_dir.mkdir(parents=True, exist_ok=True)
        path = self.roots.materials_dir / f"{validated.id}.json"
        path.write_text(json.dumps(validated.to_dict(), indent=2) + "\n", encoding="utf-8")
        return path

    # --- active selection ---
    def get_active(self) -> dict:
        path = self.roots.active_file
        if not path.is_file():
            return {"schema_version": 1, "machine_id": None, "settings": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ValidationError(f"{path}: invalid JSON: {e}") from e
        if not isinstance(data, dict):
            raise ValidationError(f"{path}: must be a JSON object")
        return {
            "schema_version": data.get("schema_version", 1),
            "machine_id": data.get("machine_id"),
            "settings": data.get("settings", {}) or {},
        }

    def get_active_machine_id(self) -> str | None:
        return self.get_active()["machine_id"]

    def set_active(self, machine_id: str) -> dict:
        _valid_id(machine_id)
        if not (self.roots.machines_dir / f"{machine_id}.json").is_file():
            raise KeyError(f"unknown machine: {machine_id}")
        data = {"schema_version": 1, "machine_id": machine_id, "settings": {}}
        self.roots.config_dir.mkdir(parents=True, exist_ok=True)
        self.roots.active_file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return data

    # --- matching ---
    def match_port(self, **port_fields):
        return match_profiles(self.list_machines(), **port_fields)

    def seed_defaults(self) -> None:
        self.roots.ensure()
        machine_path = self.roots.machines_dir / f"{DEFAULT_MACHINE_ID}.json"
        if not machine_path.exists():
            seeded = json.loads(json.dumps(T1_PRO_DICT))
            seeded["seed_version"] = SEED_VERSION
            self.save_machine(MachineProfile.from_dict(seeded))
        else:
            try:
                existing = json.loads(machine_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = None
            if isinstance(existing, dict):
                sv = existing.get("seed_version", 0)
                if isinstance(sv, bool) or not isinstance(sv, int):
                    sv = 0
                if sv < SEED_VERSION:
                    _merge_defaults(existing, T1_PRO_DICT)
                    tr = existing.get("transport")
                    if isinstance(tr, dict) and tr.get("reset_on_open") is True:
                        tr["reset_on_open"] = T1_PRO_DICT["transport"]["reset_on_open"]
                    existing["seed_version"] = SEED_VERSION
                    self.save_machine(MachineProfile.from_dict(existing))
        if not (self.roots.materials_dir / "wood.json").exists():
            self.save_material(MaterialPreset.from_dict(WOOD_DICT))
        if not self.roots.active_file.exists():
            self.set_active(DEFAULT_MACHINE_ID)
