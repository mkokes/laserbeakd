<p align="center">
  <img src="assets/logo.svg" alt="laserbeakd logo — a laserbeak with a green laser spark" width="180">
</p>

<h1 align="center">laserbeakd</h1>

<p align="center">Agent-native laser engraver controller: a local device daemon that owns the
GRBL serial port, machine/material profiles, job folders and safety interlocks,
exposed to chat agents over MCP and to scripts over a local API.</p>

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
  ports are exclusive — close LaserGRBL/LightBurn. Opening the port does **not**
  reset the T1 Pro's ESP32: with pyserial's defaults (DTR/RTS asserted) a live,
  idle board emits nothing on open and no banner ever appears, so
  `transport.reset_on_open` is `false` for `hanboost-t1-pro`. `probe` therefore
  drains `settle_s` (for boards that do reset on open), nudges with a blank line
  (the running board answers `ok` only) and, if still no banner, sends a Ctrl-X
  soft reset (0x18) to elicit `Grbl 1.1h ['$' for help]` (≈1 s later, followed by
  boot `[MSG:…]` lines); a controller that answers `$I`/`$$` without a banner is
  accepted as healthy. The probe result reports `banner_source`
  (`drain`/`nudge`/`soft_reset`/empty), `reset_used` and `timings` (`settle_s`,
  `drain_s`, `banner_s`, `first_response_s`, `total_s`). A DTR/RTS toggle on this
  board only produces garbage boot output — do not rely on it. Disable sleep /
  USB selective suspend during long jobs. `probe` is therefore **not read-only**: it can send one Ctrl-X soft reset, so the daemon refuses it while a job is running (`preparing`/`streaming` — it is allowed while a job is only *armed*) or against the port it already owns (detach first; aliases like `\\.\COM8`, `\\?\COM8`, `\.\COM8`, `COM8:` and `/dev/serial/by-id/...` are resolved before the compare), serialises it with the serial lock (`attach`/`detach` take the same lock, so they can block for the duration of an in-flight probe — ~2.3 s live, worst case `settle + 4 × timeout` ≈ 23 s at defaults; `get_status` never blocks on it and returns the cached sample flagged `machine_status_stale: true` along with `motion_evidence: position|feed|none`), validates `baud` numerically against 1–4 000 000 and clamps its `timeout`/`settle`, audits it with the requesting `session_id` (`result: soft_reset` when 0x18 was sent) and clears the daemon's `homed` flag whenever a reset was actually sent.
- **Linux:** in-kernel `ch341` module, no driver install. Add the user to the
  `dialout` group (or a udev rule) for `/dev/ttyUSB*` access.
- **macOS:** may need the WCH `CH34xVCPDriver` (unverified). Device appears
  under `/dev/cu.*` and can drop on sleep. A missing port may mean missing driver.

Verified device: Hanboost T1 Pro, GRBL 1.1h vendor fork (`PRODUCER:THMG LS WIFI V1.1`),
115200 baud, LF-only line endings, 55×55 mm bed, `$30=1000`, `$32=1`, origin bottom-left.

Machine profiles carry `min_feed_mm_per_min` (slowest feed the machine is qualified to run;
it bounds the queued-motion budget). It must be positive and at least 10 mm/min: a
pre-LBK-26 profile that declares a positive value below the floor (e.g. `5`) still loads —
it is clamped to 10 mm/min with a `UserWarning` telling you to migrate the file — while
zero, negative and non-numeric values are rejected. `min_feed_mm_per_min` above
`feed_max_mm_per_min` is rejected.
Profile migrations are gated on `seed_version` so deliberately deleted optional keys stay deleted; if an already-migrated profile is missing a required field (such as `feed_max_mm_per_min`), loading fails closed with a `ValidationError` naming the field and instructing you to fix the JSON or remove it and re-run `laserbeakd seed`.

## Daemon & JSON-RPC surface

`laserbeakd serve` runs the daemon and exposes newline-delimited **JSON-RPC 2.0 over
loopback TCP** (`127.0.0.1`, ephemeral port by default; loopback only, never a public
interface). Loopback TCP is the one local-IPC mechanism identical on Windows, Linux and
macOS. The bound endpoint is published in `<data_root>/daemon.json`
(`{"host": "127.0.0.1", "port": ..., "pid": ..., "admin_port": ...}`); `laserbeakd.rpc.DaemonClient` reads it.
With the HTTP facade enabled (`--http` or `settings.http_enabled`) the facade endpoint is
published there too as `"http": {"host": "127.0.0.1", "port": ...}` (or `http_error`).

Methods: `ping`, `get_status`, `get_job`, `list_jobs`, `list_machines`, `use_machine`,
`get_profile`, `set_profile`, `detect_device`, `probe`, `attach`, `arm_job`, `prepare_job`,
`preview`, `home`, `frame`, `send`, `abort`, `shutdown`, plus the admin-only
`grant_access`/`mint_grant` (refused on the agent socket; CLI admin port only).
`shutdown` is admin-only too: like the grant methods it is refused on the agent socket
and the HTTP facade (it is a lifecycle action, not an always-live safety action — `abort`
is the always-live one), and its audit record names the requesting session id.

Sessions start at access level `read`; a human raises a session to `design` or `machine`
via `laserbeakd grant` (the level persists for that connection and expires on idle timeout).
`send` consumes a single-use grant bound to `job_id` (and gates on controller `Idle` with a bounded wait derived from the job's frame G0 travel at rapid feed `$110`/`$111` — falling back to `feed_max_mm_per_min` if `$110`/`$111` are missing/unusable — floored at 10 s and capped at 120 s); `set_profile` consumes a single-use grant bound to the exact `$n` delta (refused while a send is waiting for `Idle` or streaming). `abort` works at any level. `get_status` reports `wpos_source: "status" | "offsets" | "fallback"` alongside `wpos` (after a `$#` timeout fallback, `soft_reset` does not re-query `$#` until the next `attach`, so a board that later starts answering `$#` without reporting `WCO:` keeps `wpos_source: "fallback"` until re-attached). `send`, `home`, and `frame` refuse fail-closed while the serial stream is desynchronised (`denied:desync`).
A per-machine slot lock refuses concurrent sends.

Safety gate: per-session levels expire after the idle timeout; `send` and `set_profile`
grants are single-use and expire; every streamed line is re-checked for the envelope,
S/F caps and homed-before-move (`S <= 0` and `F <= 0` are both refused on laser-on/motion
lines); a stopped-sender watchdog (client disconnect, `ok`
timeout, or status showing beam-on with no motion) does feed-hold → M5 → soft reset and
records the offending line; `frame` is a beam-off G0 trace; there is no standalone
fire/laser-on tool. An unparseable status report (`<Run|MPos:1.0,zzz,0.0|…>`, wire noise)
is treated as a failed sample: counted and skipped, never an exception out of the read
loop, and three in a row fail the wait closed as a device error. The stream worker catches
every exception and settles fail-closed — only a clean, complete stream ends `done`/`Idle`;
anything else runs the watchdog intervention and ends in an error state. `abort` works at
any access level and any state: feed hold → soft reset, logged once in the job's
`evidence.log`, and an `ok` that arrives after the reset is never counted as a completed
line (`lines_ok` never exceeds `lines_done`).
`audit.jsonl` is append-only and hash-chained (`verify_audit_chain`).

Serial loss (USB unplug, handle closed) is state hygiene, not just an error: `get_status`
reports `attached: false`, `link: "lost"`, `serial_lost: true` with the error, `homed`
cleared and no cached machine status (a dead link never serves a stale `Run / FS 0,150`);
one `serial_lost` audit record is written, a best-effort fail-closed intervention (feed
hold → M5 → soft reset) is attempted on the dead handle and recorded, the job settles
`end_state: Error`, and `abort` reports `delivered: false` with the error instead of a
silent success. Commands that need the controller are refused (`-32004`, "serial link
lost") until the port is re-attached.

The streamer's `ok` wait is motion-aware: in laser mode (`$32=1`) GRBL withholds the `ok`
for a planner-synced line (`M3`/`M4`/`M5`, an `S` change, or a `G0`↔`G1` switch with the
beam on) until the planner has drained, and it also withholds the `ok` of any line its
16-block planner cannot buffer yet. So the wait for any line that still has motion queued
behind it is the base `stream_timeout` plus the estimated execution time of that motion
(segment time from the G-code geometry and feed); the planner-synced case is the one whose
`ok` always waits for the whole planner to empty. A slow vector job of consecutive `G1`
lines whose blocks are longer than `stream_timeout` (e.g. 2 mm at F20 = 6 s) therefore
does not time out on a healthy burn. That estimate is capped at the larger of a full
bed traversal at the profile's `min_feed_mm_per_min` and the job's own queued motion time
at its actual feeds, and the cap is itself clamped to an absolute 30 s ceiling — so
dead-board detection is bounded on every profile, and a legitimate slow-feed job is not
timed out by a profile-only budget. While such a wait is in progress the streamer polls
`?`: if the controller reports the beam on (S > 0) with no meaningful motion for the
no-motion threshold, the daemon intervenes exactly like the watchdog (feed hold → M5 →
soft reset, `_homed` cleared). The threshold is 2 s between lines and, inside an extended
ok-wait, at least `max(5 s, stream_timeout)` — the only live ok-latency measurement with
the beam on (a force-synced `G1 F300` acked after 2.115 s, of which only ~0.25 s can be
motion) sits well below it, so a healthy burn has real headroom.
Motion means *meaningful progress*: the head must advance by more than the reported
position quantisation (0.005 mm) at **half the speed the job commanded** for the motion
being waited on — the feed of the segment the head is executing now, i.e. the head of the
streamer's queued-motion FIFO, which advances by wall time on every status sample as well
as on each outbound line (the modal `F` of the in-flight G1 is the fallback) — clamped to
`max(0.05, min(0.5, commanded_feed_mm_s * 0.5))`. A slow segment queued *behind* a fast
move therefore no longer lowers the bar for the fast move, and a mixed-feed wait
(fast→slow or slow→fast) is judged against each segment's own feed at judgment time.
It is not a fixed floor: a legitimate slow preset (F10…F27, honoured as requested since
LBK-34) is measured
against its own feed and completes, while the 0.5 mm/s ceiling keeps the LBK-32 bar for
fast jobs (the relative rule only ever lowers it). The same rule applies to the 2 s
between-line poll and to the in-wait observer. A pair of 0.001 mm ticks is not progress;
a head that stops trips the rule, and so does a head far slower than commanded (commanded
F300 = 5 mm/s, observed 0.3 mm/s — the real creeping-head case). An absurdly slow command
(F0.001 → ~1.7e-5 mm/s) floors at 0.05 mm/s = 3 mm/min, so the T1 Pro fork's clamped
0.363 mm/s creep is far faster than commanded and completes normally — the 1 mm `F0.001`
"parked-head" fixture is a very slow legitimate move, not a stall. **That 0.05 mm/s floor
is a hard cutoff at F3:** on a board that honours the feed it was given, F3 (0.05 mm/s)
completes while F1 (0.0167 mm/s) and F2 (0.033 mm/s) are below the floor and are therefore
treated as stopped — the in-wait rule trips `laser_on_no_motion` on a head that is really
moving at that speed (both feeds are below the profile's `min_feed_mm_per_min` and are already warned about at
`prepare_job`; on a **position-reporting** board like the T1 Pro, a board that clamps
such a feed up — e.g. ~0.363 mm/s — is far above the floor and completes). A report with no
position field at all (`$10` position bits off, or a fork that omits it) is unknown rather
than stationary: the reported feed is used instead when plausible vs the commanded feed
(`>= half the commanded feed` and `<= max(2x commanded feed, 0.05 mm/s)`, or `>= 10 mm/min`
when the commanded feed is unknown). That two-sided plausibility band assumes a
no-position board honours the commanded feed: a no-position board that clamps low feeds
upward (e.g. `F1`–`F10` clamped to 0.363 mm/s on moves > 5 s) is rejected as implausible,
whereas position-reporting boards measure displacement directly and have no upper bound.
An honest slow no-position job still completes and keeps the
job-scaled cap while a zero-feed head or an implausible parked report (e.g. `FS:300` on
an `F1` job) still trips `laser_on_no_motion` at ~5 s; feed-only evidence with an unknown
commanded feed stays bounded by the base cap alone (`stream_timeout` + 30 s + 1 s + 60 s ≈
96 s). `get_status` exposes `motion_evidence: "position" | "feed" | "none"` so clients
can see which basis the in-wait no-motion rule is using; note the feed-only blind spot:
a no-position board reporting a plausible nonzero `FS` counts as motion even if the head
is parked. The wait may run past the ceiling only while the controller reports such progress,
and the total extension is capped per job as a cumulative budget at `max(60 s, 2 x the
job's own commanded motion time)` — derived fresh for every job from the configured base
cap (60 s; the per-job value is never fed back in, so a large job does not raise the cap
for a following one on the same attachment). Note that the job budget bounds only the
*extension* past each line's un-extended allowance (`stream_timeout + min(backlog, max_queued_s) + 1 s`,
up to ~36 s at the 30 s ceiling), so a no-position board reporting a plausible feed
(`<= 2x commanded`) that never acks can cost up to `N * (stream_timeout + queued + 1 s) + max(60 s, 2 * job motion)`
before timing out, while a silent board costs `N * 36 s`. A 54 mm line at F30 (108 s) is
not truncated, yet a silent, parked, creeping or endlessly "advancing" board still times
out within that bound. Note that extending every line with queued motion moves mid-job dead-board
detection (a board that goes silent with beam off or no status reports) from a flat 5 s to
`stream_timeout + min(backlog, max_queued_s) + 1 s` (28 s on the T1 Pro's 22 s budget, up
to 36 s at the 30 s ceiling); with the beam on and status still reported (parked head),
the in-wait rule still trips at 5 s.
During a controller feed `Hold` (`Hold:0`/`Hold:1`) or `Door` safety pause, the streamer pauses
the wall-time FIFO drain so an operator-initiated pause does not advance the yardstick past the
held segment. A beam-on `Hold` or `Door` pause longer than the no-motion threshold still trips
the watchdog (fail-closed).
Safety interventions (`_trigger_watchdog`'s `M5`) never wait for queued motion; the
intervention sends feed hold → M5 → soft reset before it writes its audit record, so a
broken audit sink cannot leave the beam on.

What the beam-on/no-motion rule can be proven with: a live stall cannot be produced by
allowed job G-code (`G4` dwell lines are rejected by the stream guard, and the `F0.001`
fixture is not a stall), so the stopped-head and under-speed trips are exercised on the
fake serial harness (`tests/test_delta4_fixes.py`). A live pass can prove that a beam-on
job moving as commanded — including a slow preset — completes (live QA note: if testing
an operator feed-hold/resume during a mixed-feed job, confirm the yardstick stays on the
held segment rather than advancing early).

## MCP facade, HTTP API, CLI

MCP over stdio (official `mcp` Python SDK, thin client of the daemon — never opens the
serial port). Register with Hermes and point it at the running daemon (`laserbeakd serve`):

```bash
# system/global python (package installed globally):
hermes mcp add laserbeak -- python -m laserbeakd.mcp
# from the project venv (see Install above):
hermes mcp add laserbeak -- .venv/Scripts/python -m laserbeakd.mcp    # Windows
hermes mcp add laserbeak -- .venv/bin/python -m laserbeakd.mcp        # Linux / macOS
```

Tools: `get_status`, `get_job`, `list_jobs`, `detect_device`, `probe`, `list_machines`,
`use_machine`, `get_profile`, `preview`, `prepare_job`, `set_profile`, `attach`, `home`,
`frame`, `send`, `abort` (sessions start at `read`).

Elevation and consent grants are **human-only** and are not exposed as MCP tools. The
daemon listens on a separate loopback **admin port** (published as `admin_port` in
`daemon.json`) used only by the CLI admin commands; the agent-facing socket refuses
`grant_access`/`mint_grant` and `shutdown` (all three are admin-channel only). The
agent's `get_status` returns its `session_id`:

```bash
laserbeakd grant design --session <session_id>    # or machine
laserbeakd mint-grant send --job-id <job_id>
laserbeakd mint-grant set-profile --machine-id hanboost-t1-pro --delta '{"30": 900}'
```

HTTP/JSON facade (loopback only, `127.0.0.1`, **disabled unless enabled**): set
`"settings": {"http_enabled": true}` in `config/active.json` or run `laserbeakd serve --http`
(port 8787 default). `POST /rpc` takes a JSON-RPC 2.0 body, `GET /health` is liveness.
The facade dispatches only the 16 agent tools plus `ping`, and enforces the same
per-method access map as the daemon: admin/lifecycle methods (`shutdown`, `grant_access`,
`mint_grant`) and internal ones (`arm_job`) are refused (`-32001`, audited as
`denied:facade`), unknown method names are refused (`-32601`), and sessions still start at
`read` (human elevation via the CLI admin port).

CLI (`laserbeakd` or `laserbeak`):

```bash
laserbeakd serve [--http]      # daemon (loopback JSON-RPC; endpoint in daemon.json)
laserbeakd devices             # serial ports + profile matches (JSON)
laserbeakd status              # query the running daemon (JSON)
laserbeakd jobs list
laserbeakd jobs purge --older-than 14
laserbeakd profile show [--machine-id ID]
laserbeakd seed
```

## Artwork pipeline

`prepare_job` turns an SVG or raster image into fitted G-code + `preview.png` + `result.json`:
SVG is parsed/flattened/fitted (Y-flipped for bottom-left origin), rasters are cropped to
their dark-pixel bbox then dithered (Floyd-Steinberg) or thresholded (or vectorized with
the optional `potrace` CLI, detected at startup — clear error if missing). Material presets
carry `thickness_mm` + `match` keys and are auto-selected by material/thickness/machine.
Power is clamped to `$30`, coordinates to the bed minus margin, and the feed is capped at
the machine's `feed_max_mm_per_min` (`$110/$111`). Neither power nor feed is **silently**
rewritten: a preset slower than the profile's `min_feed_mm_per_min` is used as requested and
surfaced as a `feed_below_min_feed` preflight issue, a `result.warnings` entry, a `preview`
issue and a `; WARNING:` line in the G-code header; a feed above `feed_max` or a `power_s`
above `$30` is clamped down and flagged the same way (`feed_clamped_to_feed_max`,
`power_clamped_to_s_max`). Material presets require `feed_mm_per_min >= 0.001` (matching
`emit_gcode`'s floor).
`preview` returns the PNG + bbox verdict + a preflight issue list ("N issues found":
open paths, sub-minimum dots, out-of-bounds bbox, long jobs). Request parameters are
validated strictly before a job folder is created (`threshold` as `int`, `size_mm` and
`min_dot_mm` as `int`/`float`, not strings or `null` — previously coerced or `-32603`): a
bad type or out-of-range value is a `-32602` params error naming the field, and a rejected
or failed prepare never leaves an orphan job folder behind.

## Tests

```bash
.venv/Scripts/python -m pytest -q
ruff check .
```

Hardware tests are marked `hardware` and skipped unless `LASERBEAKD_PORT` names
a live device.

## Brand

Logo: [`assets/logo.svg`](assets/logo.svg) — 512×512 document, dark `#1E1E1E`
background, white line art (`stroke-width` 14, round caps/joins) with a `#BAFF39`
laser beam and starburst. Remove the background `rect` in the file for a
transparent version. The same colours are the project accents.

## License

GPL-3.0-or-later — see [LICENSE](LICENSE).
