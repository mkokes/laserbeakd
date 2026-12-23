"""Serial port discovery (read-only: never opens a port)."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from serial.tools import list_ports

from laserbeakd.profiles import MachineProfile, match_profiles


@dataclass
class PortInfo:
    device: str
    vid: str | None = None
    pid: str | None = None
    description: str | None = None
    serial_number: str | None = None
    hwid: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _fmt_hex(value: int | None) -> str | None:
    return f"{value:04X}" if value is not None else None


def discover_ports(comports_fn=None) -> list[PortInfo]:
    """List serial ports via pyserial's comports(); never opens a port."""
    fn = comports_fn or list_ports.comports
    out: list[PortInfo] = []
    for p in fn():
        out.append(
            PortInfo(
                device=str(p.device),
                vid=_fmt_hex(getattr(p, "vid", None)) or (getattr(p, "vid", None) or None),
                pid=_fmt_hex(getattr(p, "pid", None)) or (getattr(p, "pid", None) or None),
                description=getattr(p, "description", None),
                serial_number=getattr(p, "serial_number", None),
                hwid=getattr(p, "hwid", None),
            )
        )
    return out


@dataclass
class Candidate:
    port: PortInfo
    machine_ids: list[str]
    ambiguous: bool

    def to_dict(self) -> dict:
        d = self.port.to_dict()
        d["machine_ids"] = list(self.machine_ids)
        d["ambiguous"] = self.ambiguous
        return d


def match_ports(
    profiles: list[MachineProfile], ports: list[PortInfo]
) -> list[Candidate]:
    """Match discovered ports to profiles; flags ties when >1 profile matches one port."""
    out: list[Candidate] = []
    for port in ports:
        r = match_profiles(
            profiles,
            vid=port.vid if isinstance(port.vid, str) else None,
            pid=port.pid if isinstance(port.pid, str) else None,
            description=port.description,
            serial_number=port.serial_number,
        )
        out.append(Candidate(port=port, machine_ids=r.matches, ambiguous=r.ambiguous))
    return out
