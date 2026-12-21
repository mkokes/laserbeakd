# laserbeakd

Agent-native laser engraver controller: a local device daemon that owns the
GRBL serial port, machine/material profiles, job folders and safety interlocks,
exposed to chat agents over MCP and to scripts over a local API.

## Install

```bash
uv venv .venv
uv pip install -e ".[dev]"
.venv/Scripts/python -m laserbeakd --help      # Windows
.venv/bin/python -m laserbeakd --help          # Linux / macOS
```

Console scripts: `laserbeakd` and `laserbeak`.

## Data root

Resolved with `platformdirs`:

- Windows: `%LOCALAPPDATA%\laserbeakd\`
- Linux: `~/.local/share/laserbeakd` (data) + `~/.config/laserbeakd` (config)
- macOS: `~/Library/Application Support/laserbeakd`

Override the whole root with `LASERBEAKD_HOME` (or `--data-dir`), or just the
config split with `--config-dir`.

```
config/machines/<id>.json   machine profiles
config/materials/<id>.json  material presets
config/active.json          selected machine_id + daemon settings
incoming/                   staged uploads
jobs/<job_id>/              input.<ext>, job.gcode, preview.png, result.json, evidence.log
logs/daemon.log
tmp/
```

## Platform notes

- **Windows (first-class):** WCH CH340 driver (`CH341SER`) is required; the
  board enumerates as `USB-SERIAL CH340 (COMx)`, VID `1A86` PID `7523`. Serial
  ports are exclusive — close LaserGRBL/LightBurn. Opening the port toggles
  DTR/RTS and resets the ESP32; allow ~2 s settle. Disable sleep / USB selective
  suspend during long jobs.
- **Linux:** in-kernel `ch341` module, no driver install. Add the user to the
  `dialout` group (or a udev rule) for `/dev/ttyUSB*` access.
- **macOS:** may need the WCH `CH34xVCPDriver` (unverified). Device appears
  under `/dev/cu.*` and can drop on sleep. A missing port may mean missing driver.

Verified device: Hanboost T1 Pro, GRBL 1.1h vendor fork (`PRODUCER:THMG LS WIFI V1.1`),
115200 baud, LF-only line endings, 55×55 mm bed, `$30=1000`, `$32=1`, origin bottom-left.

## Tests

```bash
.venv/Scripts/python -m pytest -q
ruff check .
```

Hardware tests are marked `hardware` and skipped unless `LASERBEAKD_PORT` names
a live device.

## License

GPL-3.0-or-later — see [LICENSE](LICENSE).
