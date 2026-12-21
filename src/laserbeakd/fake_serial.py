"""Fake GRBL serial device for tests (no hardware). Speaks the subset the daemon uses.

Simulates a GRBL 1.1h vendor fork: banner + boot noise on open/reset, $I, $$, $G, $#,
`?` status, `!` feed hold, `~` cycle start, 0x18 soft reset, $X unlock, $H homing, $n=v
writes, and G-code lines answered with `ok` / `error:N` / `ALARM:N`.
"""

from __future__ import annotations

import threading
from collections import deque

DEFAULT_SETTINGS: dict[str, float] = {
    "0": 10,
    "10": 0,
    "20": 0,
    "21": 1,
    "22": 1,
    "23": 3,
    "30": 1000,
    "31": 0,
    "32": 1,
    "110": 1000,
    "111": 1000,
    "130": 55,
    "131": 55,
}


class FakeGrblSerial:
    """In-memory stand-in for serial.Serial with a GRBL firmware model."""

    def __init__(
        self,
        *,
        banner: str = "Grbl 1.1h ['$' for help]",
        producer: str = "THMG LS WIFI V1.1",
        version: str = "1.1h.20190825:",
        settings: dict[str, float] | None = None,
        boot_noise: list[str] | None = None,
        state: str = "Idle",
        line_ending_mode: str = "lf",
        stall_after: int | None = None,
        reply_delay: float = 0.0,
        run_feed: float | None = None,
        run_spindle: float = 0.0,
        error_on: str | None = None,
    ):
        self.banner = banner
        self.producer = producer
        self.version = version
        self.settings: dict[str, float] = dict(DEFAULT_SETTINGS if settings is None else settings)
        self.boot_noise = (
            ["ESP-ROM:esp32s3-20210327", "E (43) efuse: Range of data does not match"]
            if boot_noise is None
            else list(boot_noise)
        )
        self.state = state
        self.line_ending_mode = line_ending_mode  # "lf" or "crlf-double-ok" (vendor quirk)
        self.stall_after = stall_after
        self.reply_delay = reply_delay
        self.run_feed = run_feed
        self.run_spindle = run_spindle
        self.error_on = error_on
        self.is_open = True
        self.timeout = 0.1
        self.closed = False
        self.written: list[bytes] = []
        self._out: deque[str] = deque()
        self._buf = ""
        self._welcomed = False
        self._line_count = 0
        self._lock = threading.Lock()
        self._reset_pending = True  # opening the port resets the ESP32

    # --- pyserial-compatible surface ---
    @property
    def in_waiting(self) -> int:
        with self._lock:
            return sum(len(x) + 1 for x in self._out)

    def reset_input_buffer(self) -> None:
        with self._lock:
            self._out.clear()

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True
        self.is_open = False

    def readline(self) -> bytes:
        with self._lock:
            pending = bool(self._out)
        if pending and self.reply_delay:
            import time as _time

            _time.sleep(self.reply_delay)
        with self._lock:
            if not self._out:
                return b""
            return (self._out.popleft() + "\n").encode("ascii", errors="replace")

    def read(self, size: int = 1) -> bytes:
        with self._lock:
            if not self._out:
                return b""
            data = self._out.popleft().encode("ascii", errors="replace")
            return data[:size]

    def write(self, data: bytes) -> int:
        text = data.decode("ascii", errors="replace") if isinstance(data, bytes) else str(data)
        with self._lock:
            self.written.append(data if isinstance(data, bytes) else data.encode())
            if self._reset_pending:
                self._reset_pending = False
                self._on_reset()
            for ch in text:
                if ch == "\x18":
                    self._on_reset()
                    continue
                if ch == "?" and not self._buf:
                    self._emit(self._status_line())
                    continue
                if ch == "!" and not self._buf:
                    self.state = "Hold"
                    continue
                if ch == "~" and not self._buf:
                    self.state = "Run"
                    continue
                if ch == "\r":
                    # vendor fork treating CR as a line end -> double ok quirk on CRLF
                    if self.line_ending_mode == "crlf-double-ok":
                        self._process(self._buf)
                        self._buf = ""
                    continue
                if ch == "\n":
                    line = self._buf
                    self._buf = ""
                    self._process(line)
                    continue
                self._buf += ch
        return len(data) if hasattr(data, "__len__") else 0

    # --- firmware model ---
    def _emit(self, line: str) -> None:
        if line is not None:
            self._out.append(line)

    def _on_reset(self) -> None:
        for n in self.boot_noise:
            self._emit(n)
        self._emit(self.banner)
        self.state = "Idle"

    def _status_line(self) -> str:
        if self.state in ("Run", "Hold", "Idle"):
            coords = "0.000,0.000,0.000"
            if self.state == "Idle":
                feed, spindle = 0, 0
            else:
                feed = self.run_feed if self.run_feed is not None else self.settings.get("110", 0)
                spindle = self.run_spindle
            return f"<{self.state}|WPos:{coords}|FS:{feed},{spindle}|Pn:XYZ>"
        return f"<{self.state}>"

    def _process(self, line: str) -> None:
        cmd = line.strip().upper()  # GRBL accepts lowercase G-code; normalise like the firmware
        if self.stall_after is not None and self._line_count >= self.stall_after:
            return  # simulate a dropped reply / dead board
        if cmd == "":
            if not self._welcomed:
                self._welcomed = True
                self._emit(self.banner)
            self._emit("ok")
            return
        self._line_count += 1
        if self.error_on is not None and cmd == self.error_on:
            self._emit("error:20")
            return
        if cmd == "$I":
            self._emit(f"[PRODUCER:{self.producer}]")
            self._emit(f"[VER:{self.version}]")
            self._emit("[OPT:V,15,128]")
        elif cmd == "$$":
            for k, v in self.settings.items():
                self._emit(f"${k}={int(v) if float(v).is_integer() else v}")
        elif cmd == "$G":
            self._emit("[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]")
        elif cmd == "$#":
            self._emit("[G54:0.000,0.000,0.000]")
        elif cmd == "$X":
            self.state = "Idle"
        elif cmd == "$H":
            if self.state == "Alarm":
                self._emit("ALARM:1")
                self._emit("Homing fail")
                return
            self.state = "Idle"
            self._emit("[MSG:Home]")
        elif cmd.startswith("$") and "=" in cmd:
            key, _, val = cmd[1:].partition("=")
            try:
                float(val)
                int(key)
            except ValueError:
                self._emit("error:3")
                return
            self.settings[key] = int(val) if "." not in val else float(val)
        elif cmd.startswith("$"):
            self._emit("error:3")
            return
        elif cmd[0] in "GMFST":
            if self.state == "Alarm":
                self._emit("ALARM:2")
                return
            if cmd.startswith(("G0", "G1")):
                self.state = "Run"
        else:
            self._emit("error:20")
            return
        self._emit("ok")
