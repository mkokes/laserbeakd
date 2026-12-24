"""Deterministic artwork → G-code pipeline (SVG + raster via Pillow, optional potrace)."""

from __future__ import annotations

import hashlib
import math
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw

from laserbeakd import svg_geom
from laserbeakd.jobs import create_job
from laserbeakd.paths import Roots
from laserbeakd.profiles import MachineProfile, MaterialPreset, select_material
from laserbeakd.store import ProfileStore

DEFAULT_DARK_THRESHOLD = 200
DEFAULT_MIN_DOT_MM = 0.1
DEFAULT_DOT_PITCH_MM = 0.1


class ArtworkError(ValueError):
    """Artwork could not be prepared (bad file, empty content, missing tool)."""


class PotraceMissing(ArtworkError):
    """potrace CLI is not installed."""


# --------------------------------------------------------------------------- #
# startup tool detection
# --------------------------------------------------------------------------- #
def potrace_available() -> bool:
    return shutil.which("potrace") is not None


def tool_status() -> dict:
    return {"potrace": potrace_available()}


# --------------------------------------------------------------------------- #
# raster: crop to content bbox (port of crop_to_content.ps1 dark-pixel logic)
# --------------------------------------------------------------------------- #
def content_bbox(img: Image.Image, threshold: int = DEFAULT_DARK_THRESHOLD):
    """Bounding box of dark pixels (luminance < threshold), or None if the image is blank."""
    gray = img.convert("L")
    w, h = gray.size
    px = gray.load()
    min_x, min_y, max_x, max_y = w, h, -1, -1
    for y in range(h):
        for x in range(w):
            if px[x, y] < threshold:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    if max_x < 0:
        return None
    return (min_x, min_y, max_x + 1, max_y + 1)


def crop_to_content(
    img: Image.Image, pad: int = 2, threshold: int = DEFAULT_DARK_THRESHOLD
) -> Image.Image:
    """Crop to the dark-pixel bbox expanded by `pad`, clamped to the image."""
    box = content_bbox(img, threshold)
    if box is None:
        raise ArtworkError("no dark content found in image")
    w, h = img.size
    x0 = max(0, box[0] - pad)
    y0 = max(0, box[1] - pad)
    x1 = min(w, box[2] + pad)
    y1 = min(h, box[3] + pad)
    return img.crop((x0, y0, x1, y1))


def to_binary(
    img: Image.Image,
    *,
    mode: str = "dither",
    threshold: int = 128,
) -> Image.Image:
    """Return a 1-bit image where 0 (black) = burn, 255 (white) = no burn."""
    gray = img.convert("L")
    if mode == "dither":
        return gray.convert("1", dither=Image.Dither.FLOYDSTEINBERG)
    if mode == "threshold":
        return gray.point(lambda v: 255 if v < threshold else 0, mode="1")
    raise ArtworkError(f"unsupported raster mode {mode!r}")


def raster_runs(
    binary: Image.Image,
    avail_w: float,
    avail_h: float,
    *,
    min_dot_mm: float = DEFAULT_DOT_PITCH_MM,
    size_mm: float | None = None,
) -> tuple[list[list[tuple[float, float]]], float]:
    """Scanline segments for a 1-bit image. Coordinates are artwork-local, origin bottom-left.

    Returns (subpaths, pitch_mm). Each subpath is a horizontal run [(x0, y), (x1, y)].
    """
    w_px, h_px = binary.size
    if w_px == 0 or h_px == 0:
        raise ArtworkError("empty image")
    if size_mm:
        avail_w = min(avail_w, float(size_mm))
        avail_h = min(avail_h, float(size_mm))
    fit = min(avail_w / w_px, avail_h / h_px)
    pitch = max(fit, min_dot_mm)
    cols = w_px
    rows = h_px
    if pitch > fit:
        cols = max(1, int(avail_w / pitch))
        rows = max(1, int(avail_h / pitch))
        binary = binary.resize((cols, rows), resample=Image.Resampling.NEAREST)
        pitch = min(avail_w / cols, avail_h / rows)
    px = binary.convert("1").load()
    runs: list[list[tuple[float, float]]] = []
    for r in range(rows):
        y = (rows - 1 - r) * pitch + pitch / 2.0
        c = 0
        while c < cols:
            if px[c, r] == 0:
                start = c
                while c < cols and px[c, r] == 0:
                    c += 1
                x0 = start * pitch
                x1 = c * pitch
                runs.append([(x0, y), (x1, y)])
            else:
                c += 1
    return runs, pitch


# --------------------------------------------------------------------------- #
# optional potrace vectorize
# --------------------------------------------------------------------------- #
def vectorize_image(
    binary: Image.Image,
    tmp_dir: Path,
    *,
    potrace_path: str | None = None,
) -> list[list[tuple[float, float]]]:
    """Trace a 1-bit image (black = burn) with potrace CLI → SVG subpaths."""
    exe = potrace_path or shutil.which("potrace")
    if not exe:
        raise PotraceMissing(
            "potrace CLI not found on PATH; install it (winget/choco potrace, "
            "apt install potrace, brew install potrace) or use mode='dither'|'threshold'"
        )
    tmp_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(tmp_dir)) as td:
        td_path = Path(td)
        bg = Image.new("L", binary.size, 255)
        bg.paste(0, mask=Image.eval(binary.convert("L"), lambda v: 255 - v))
        pbm = td_path / "art.pbm"
        bg.convert("1").save(pbm)
        svg = td_path / "art.svg"
        try:
            subprocess.run(
                [exe, "-s", "-o", str(svg), "--flat", str(pbm)],
                check=True,
                capture_output=True,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise ArtworkError(f"potrace failed: {e}") from e
        if not svg.is_file():
            raise ArtworkError("potrace produced no SVG output")
        return svg_geom.parse_svg_text(svg.read_text(encoding="utf-8", errors="replace"))


# --------------------------------------------------------------------------- #
# SVG path
# --------------------------------------------------------------------------- #
def svg_subpaths(source: Path, tolerance_mm: float = 0.05) -> list[list[tuple[float, float]]]:
    """Parse an SVG file into subpaths, refining the flattening tolerance to output mm."""
    try:
        raw = svg_geom.parse_svg_file(source, tolerance=0.2)
    except Exception as e:
        raise ArtworkError(f"cannot parse SVG {source}: {e}") from e
    if not raw:
        raise ArtworkError(f"no drawable shapes found in {source}")
    # refine flattening tolerance so the output error is ~tolerance_mm
    minx, miny, maxx, maxy = svg_geom.bbox_of(raw)
    scale_est = min(
        (55.0 - 1.0) / max(maxx - minx, 1e-9),
        (55.0 - 1.0) / max(maxy - miny, 1e-9),
    )
    tol = max(1e-5, tolerance_mm / max(scale_est, 1e-9))
    if tol * 4 < 0.2:
        try:
            raw = svg_geom.parse_svg_file(source, tolerance=tol)
        except Exception:
            pass
    return raw


# --------------------------------------------------------------------------- #
# fit to bed (scale + centre + Y-flip for bottom-left origin)
# --------------------------------------------------------------------------- #
def fit_to_bed(
    subpaths: list[list[tuple[float, float]]],
    bed_x: float,
    bed_y: float,
    margin: float,
    *,
    size_mm: float | None = None,
    no_flip: bool = False,
):
    """Scale + centre subpaths inside the bed minus margin; Y-flip to bottom-left origin.

    Returns (fitted, scale, (w_mm, h_mm)).
    """
    if not subpaths:
        raise ArtworkError("nothing to fit")
    minx, miny, maxx, maxy = svg_geom.bbox_of(subpaths)
    w = max(maxx - minx, 1e-9)
    h = max(maxy - miny, 1e-9)
    avail_w = bed_x - 2 * margin
    avail_h = bed_y - 2 * margin
    if avail_w <= 0 or avail_h <= 0:
        raise ArtworkError("work area too small for margin")
    s = min(avail_w / w, avail_h / h)
    if size_mm:
        s = min(s, float(size_mm) / max(w, h))
    ox = margin + (avail_w - w * s) / 2.0
    oy = margin + (avail_h - h * s) / 2.0
    fitted = []
    for sp in subpaths:
        pts = []
        for x, y in sp:
            mx = ox + (x - minx) * s
            my = oy + ((y - miny) * s if no_flip else (maxy - y) * s)
            pts.append((mx, my))
        fitted.append(pts)
    return fitted, s, (w * s, h * s)


def fitted_bbox(fitted) -> dict:
    minx, miny, maxx, maxy = svg_geom.bbox_of(fitted)
    return {"x_min": round(minx, 3), "y_min": round(miny, 3), "x_max": round(maxx, 3), "y_max": round(maxy, 3)}


def clamp_point(x: float, y: float, bed_x: float, bed_y: float, margin: float) -> tuple[float, float]:
    lo_x, hi_x = margin, bed_x - margin
    lo_y, hi_y = margin, bed_y - margin
    return min(max(x, lo_x), hi_x), min(max(y, lo_y), hi_y)


def clamp_fitted(fitted, bed_x: float, bed_y: float, margin: float):
    return [
        [clamp_point(x, y, bed_x, bed_y, margin) for x, y in sp] for sp in fitted
    ]


# --------------------------------------------------------------------------- #
# G-code emit
# --------------------------------------------------------------------------- #
def estimate_time_s(fitted, feed_mm_per_min: float, passes: int = 1) -> float:
    length = svg_geom.path_length(fitted)
    if feed_mm_per_min <= 0:
        return 0.0
    # burn time + ~30% travel allowance (laser-engraving-artwork rule of thumb)
    travel = 0.0
    for sp in fitted:
        if sp:
            x, y = sp[0]
            travel += math.hypot(x, y)
    return round((length * passes + travel) / feed_mm_per_min * 60.0, 2)


def emit_gcode(
    fitted,
    *,
    power_s: float,
    feed_mm_per_min: float,
    passes: int,
    bed_x: float,
    bed_y: float,
    margin: float,
    s_max: float,
    feed_max: float,
    header_lines: list[str] | None = None,
) -> str:
    """Emit GRBL laser G-code: clamped envelope, S on machine scale, F capped at feed_max.

    LBK-34: the feed is used as requested. Only the machine's `feed_max` is a hard limit
    (clamped down); a feed below the profile's `min_feed_mm_per_min` is honoured and
    flagged in preflight by `prepare_job` — never silently raised.
    """
    power = min(max(float(power_s), 0.0), float(s_max))
    feed = min(max(float(feed_mm_per_min), 1e-3), float(feed_max))
    passes = max(int(passes), 1)
    safe = clamp_fitted(fitted, bed_x, bed_y, margin)
    lines: list[str] = []
    for h in header_lines or []:
        lines.append(f"; {h}")
    lines += ["G21", "G90", "M5", "G0 X0.000 Y0.000", f"M3 S{power:g}"]
    first_feed = True
    for n in range(passes):
        if passes > 1:
            lines.append(f"; pass {n + 1}/{passes}")
        for sp in safe:
            if len(sp) < 2:
                continue
            x0, y0 = sp[0]
            lines.append(f"G0 X{x0:.3f} Y{y0:.3f}")
            for x, y in sp[1:]:
                if first_feed:
                    lines.append(f"G1 F{feed:g}")
                    first_feed = False
                lines.append(f"G1 X{x:.3f} Y{y:.3f}")
    lines += ["M5", "G0 X0.000 Y0.000"]
    return "\n".join(lines) + "\n"


def clamp_gcode_check(gcode: str, bed_x: float, bed_y: float, margin: float, s_max: float, feed_max: float):
    """Re-check every emitted move: coords inside envelope, S <= s_max, F <= feed_max."""
    import re

    issues = []
    coord_re = re.compile(r"([XY])(-?\d+(?:\.\d+)?)")
    for n, line in enumerate(gcode.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith(";"):
            continue
        if s.startswith("M3"):
            m = re.search(r"S(-?\d+(?:\.\d+)?)", s)
            if m and float(m.group(1)) > s_max:
                issues.append(f"line {n}: S{m.group(1)} exceeds $30={s_max:g}")
            continue
        if not s.startswith(("G0", "G1")):
            continue
        # park-to-origin moves (header/footer) are not burn moves; envelope applies to path
        if s in ("G0 X0.000 Y0.000", "G0 X0 Y0"):
            continue
        for axis, val in coord_re.findall(s):
            limit_max = (bed_x if axis == "X" else bed_y) - margin
            if float(val) < margin - 1e-6 or float(val) > limit_max + 1e-6:
                issues.append(f"line {n}: {axis}{val} outside [{margin:g}, {limit_max:g}]")
        m = re.search(r"F(-?\d+(?:\.\d+)?)", s)
        if m and float(m.group(1)) > feed_max:
            issues.append(f"line {n}: F{m.group(1)} exceeds feed_max={feed_max:g}")
    return issues


# --------------------------------------------------------------------------- #
# preview render
# --------------------------------------------------------------------------- #
def render_preview(
    fitted,
    *,
    bed_x: float,
    bed_y: float,
    margin: float,
    out_path: Path,
    bbox: dict | None = None,
    px_per_mm: float = 8.0,
) -> dict:
    """Render burn path + bed border + bbox to a PNG at bed scale."""
    pad = 16
    w = int(round(bed_x * px_per_mm)) + 2 * pad
    h = int(round(bed_y * px_per_mm)) + 2 * pad
    img = Image.new("RGB", (w, h), (255, 255, 255))
    d = ImageDraw.Draw(img)

    def to_px(x, y):
        return (pad + x * px_per_mm, h - pad - y * px_per_mm)

    # bed border and usable (margin) border
    d.rectangle([pad, pad, pad + bed_x * px_per_mm, h - pad - bed_y * px_per_mm], outline=(120, 120, 120))
    d.rectangle(
        [
            pad + margin * px_per_mm,
            h - pad - (bed_y - margin) * px_per_mm,
            pad + (bed_x - margin) * px_per_mm,
            h - pad - margin * px_per_mm,
        ],
        outline=(200, 200, 200),
    )
    for sp in fitted:
        if len(sp) >= 2:
            d.line([to_px(x, y) for x, y in sp], fill=(0, 0, 0), width=1)
    bb = bbox or fitted_bbox(fitted)
    d.rectangle(
        [
            *to_px(bb["x_min"], bb["y_max"]),
            *to_px(bb["x_max"], bb["y_min"]),
        ],
        outline=(220, 40, 40),
    )
    # origin marker (bottom-left)
    ox, oy = to_px(0, 0)
    d.ellipse([ox - 3, oy - 3, ox + 3, oy + 3], outline=(0, 120, 220))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG")
    return {"width_px": w, "height_px": h, "px_per_mm": px_per_mm}


# --------------------------------------------------------------------------- #
# preflight design check
# --------------------------------------------------------------------------- #
def preflight(
    fitted,
    subpaths_raw,
    *,
    bed_x: float,
    bed_y: float,
    margin: float,
    est_time_s: float,
    min_dot_mm: float = DEFAULT_MIN_DOT_MM,
    long_job_s: float = 600.0,
    check_open_paths: bool = True,
) -> dict:
    """Explicit design-check issues: open paths, sub-minimum dots, out-of-bounds bbox, long job."""
    issues: list[dict] = []
    bb = fitted_bbox(fitted)
    inside = (
        bb["x_min"] >= margin - 1e-6
        and bb["y_min"] >= margin - 1e-6
        and bb["x_max"] <= bed_x - margin + 1e-6
        and bb["y_max"] <= bed_y - margin + 1e-6
    )
    if not inside:
        issues.append(
            {
                "code": "bbox_outside_bed",
                "message": (
                    f"bbox x {bb['x_min']:.2f}..{bb['x_max']:.2f}, y {bb['y_min']:.2f}..{bb['y_max']:.2f} "
                    f"is outside the usable bed {margin}..{bed_x - margin} x {margin}..{bed_y - margin} mm"
                ),
            }
        )
    open_count = (
        sum(1 for sp in subpaths_raw if len(sp) > 1 and not svg_geom.is_closed(sp))
        if check_open_paths
        else 0
    )
    if open_count:
        issues.append(
            {
                "code": "open_paths",
                "message": f"{open_count} open/unclosed path(s) — outline strokes will show a seam",
                "count": open_count,
            }
        )
    small = 0
    for sp in fitted:
        if len(sp) < 2:
            continue
        xs = [p[0] for p in sp]
        ys = [p[1] for p in sp]
        extent = max(max(xs) - min(xs), max(ys) - min(ys))
        if extent < min_dot_mm:
            small += 1
    if small:
        issues.append(
            {
                "code": "below_min_dot",
                "message": f"{small} element(s) smaller than the {min_dot_mm} mm minimum dot size",
                "count": small,
            }
        )
    if est_time_s > long_job_s:
        issues.append(
            {
                "code": "long_job",
                "message": f"estimated time {est_time_s:.0f} s exceeds {long_job_s:.0f} s",
            }
        )
    return {
        "issues_found": len(issues),
        "issues": issues,
        "inside_bed": inside,
        "est_time_s": est_time_s,
        "bbox": bb,
        "summary": f"{len(issues)} issues found",
    }


# --------------------------------------------------------------------------- #
# prepare_job
# --------------------------------------------------------------------------- #
@dataclass
class PreparedSummary:
    job_id: str
    mode: str
    machine_id: str
    material_id: str
    power_s: float
    feed_mm_per_min: float
    passes: int
    scale: float
    size_mm: tuple[float, float]
    bbox: dict
    line_count: int
    est_time_s: float
    preflight: dict


def _detect_source_kind(source: Path) -> str:
    ext = source.suffix.lower()
    if ext == ".svg":
        return "svg"
    if ext in (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp"):
        return "raster"
    raise ArtworkError(f"unsupported source type: {source.name}")


def load_subpaths(
    source_path: Path,
    *,
    mode: str | None,
    tmp_dir: Path,
    threshold: int,
    min_dot_mm: float,
    avail_w: float,
    avail_h: float,
    size_mm: float | None,
) -> tuple[list[list[tuple[float, float]]], str]:
    """Return (subpaths, resolved_mode)."""
    kind = _detect_source_kind(source_path)
    if kind == "svg":
        return svg_subpaths(source_path), "vector"
    img = Image.open(source_path)
    img.load()
    cropped = crop_to_content(img, pad=2, threshold=DEFAULT_DARK_THRESHOLD)
    if mode is None:
        mode = "dither"
    if mode == "vectorize":
        binary = to_binary(cropped, mode="threshold", threshold=threshold)
        binary = binary.resize(
            (
                max(1, int(avail_w / min_dot_mm)),
                max(1, int(avail_h / min_dot_mm)),
            ),
            resample=Image.Resampling.NEAREST,
        ) if cropped.size[0] > avail_w / min_dot_mm else binary
        subpaths = vectorize_image(binary, tmp_dir)
        return subpaths, "vectorize"
    if mode not in ("dither", "threshold"):
        raise ArtworkError(f"unsupported mode {mode!r} for raster (dither|threshold|vectorize)")
    binary = to_binary(cropped, mode=mode, threshold=threshold)
    subpaths, _pitch = raster_runs(binary, avail_w, avail_h, min_dot_mm=min_dot_mm, size_mm=size_mm)
    if not subpaths:
        raise ArtworkError("raster produced no burn segments (image is blank)")
    return subpaths, mode


def _check_number(
    name: str,
    value: object,
    *,
    allow_none: bool = True,
    positive: bool = False,
    non_negative: bool = False,
) -> float | None:
    """Validate one numeric prepare_job argument up front (LBK-39)."""
    if value is None:
        if allow_none:
            return None
        raise ArtworkError(f"{name} is required")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ArtworkError(f"{name} must be a number, got {type(value).__name__}")
    out = float(value)
    if not math.isfinite(out):
        raise ArtworkError(f"{name} must be a finite number, got {value!r}")
    if positive and out <= 0:
        raise ArtworkError(f"{name} must be > 0, got {value!r}")
    if non_negative and out < 0:
        raise ArtworkError(f"{name} must be >= 0, got {value!r}")
    return out


def validate_prepare_args(
    *,
    source: object,
    machine_id: object = None,
    material: object = "wood",
    material_id: object = None,
    thickness_mm: object = None,
    size_mm: object = None,
    mode: object = None,
    threshold: object = 128,
    min_dot_mm: object = DEFAULT_MIN_DOT_MM,
    tolerance_mm: object = 0.05,
    slug: object = None,
) -> dict:
    """Validate prepare_job's caller-supplied arguments before any job folder exists (LBK-39).

    Raises ArtworkError naming the offending parameter, so a rejected request (bad type or
    out-of-range value) never creates or leaves behind an orphan job folder.
    """
    if isinstance(source, Path):
        pass
    elif not (isinstance(source, str) and source.strip()):
        raise ArtworkError(f"source must be a path string, got {type(source).__name__}")
    for name, val in (("machine_id", machine_id), ("material_id", material_id), ("slug", slug)):
        if val is not None and (not isinstance(val, str) or not val.strip()):
            raise ArtworkError(f"{name} must be a non-empty string, got {val!r}")
    if not isinstance(material, str) or not material.strip():
        raise ArtworkError(f"material must be a non-empty string, got {material!r}")
    if mode is not None and not isinstance(mode, str):
        raise ArtworkError(f"mode must be a string, got {type(mode).__name__}")
    if isinstance(threshold, bool) or not isinstance(threshold, int):
        raise ArtworkError(f"threshold must be an integer, got {type(threshold).__name__}")
    return {
        "size_mm": _check_number("size_mm", size_mm, positive=True),
        "thickness_mm": _check_number("thickness_mm", thickness_mm, non_negative=True),
        "min_dot_mm": _check_number("min_dot_mm", min_dot_mm, allow_none=False, positive=True),
        "tolerance_mm": _check_number("tolerance_mm", tolerance_mm, allow_none=False, positive=True),
    }


def prepare_job(
    roots: Roots,
    source: str | Path,
    *,
    store: ProfileStore | None = None,
    machine_id: str | None = None,
    material: str = "wood",
    material_id: str | None = None,
    thickness_mm: float | None = None,
    size_mm: float | None = None,
    mode: str | None = None,
    threshold: int = 128,
    min_dot_mm: float = DEFAULT_MIN_DOT_MM,
    tolerance_mm: float = 0.05,
    slug: str | None = None,
    now: datetime | None = None,
    move_input: bool = False,
) -> dict:
    """Deterministic source → fitted G-code + preview + result.json in a job folder."""
    roots = roots.ensure()
    store = store or ProfileStore(roots)
    # LBK-39: validate every caller-supplied parameter BEFORE a job folder exists, so a
    # rejected request never leaves an orphan folder behind (it used to leave input.svg)
    checked = validate_prepare_args(
        source=source,
        machine_id=machine_id,
        material=material,
        material_id=material_id,
        thickness_mm=thickness_mm,
        size_mm=size_mm,
        mode=mode,
        threshold=threshold,
        min_dot_mm=min_dot_mm,
        tolerance_mm=tolerance_mm,
        slug=slug,
    )
    size_mm = checked["size_mm"]
    thickness_mm = checked["thickness_mm"]
    min_dot_mm = checked["min_dot_mm"]
    machine_id = machine_id or store.get_active_machine_id()
    if not machine_id:
        raise ArtworkError("no active machine selected")
    machine: MachineProfile = store.get_machine(machine_id)

    preset: MaterialPreset | None = None
    if material_id:
        preset = store.get_material(material_id)
    else:
        preset = select_material(
            store.list_materials(),
            material=material,
            thickness_mm=thickness_mm,
            machine_id=machine_id,
        )
        if preset is None:
            raise ArtworkError(
                f"no material preset matches material={material!r} thickness={thickness_mm!r} "
                f"machine={machine_id!r}; add config/materials/<id>.json or pass material_id"
            )

    src = Path(source)
    if not src.is_file():
        raise ArtworkError(f"source file not found: {src}")
    raw_bytes = src.read_bytes()
    job = create_job(
        roots,
        slug=slug or src.stem,
        now=now,
        input_name=src.name,
        input_bytes=raw_bytes,
    )
    # work from the job's own input copy (never mutate the caller's file)
    job_input = job.input_file
    if job_input is None:
        shutil.rmtree(job.path, ignore_errors=True)
        raise ArtworkError(f"job folder for {src.name} has no input copy")
    try:
        return _fill_job_folder(
            roots,
            job,
            job_input,
            src,
            machine,
            preset,
            mode=mode,
            threshold=threshold,
            min_dot_mm=min_dot_mm,
            size_mm=size_mm,
            now=now,
        )
    except ArtworkError:
        # LBK-39: any rejected/failed prepare leaves no orphan job folder behind
        shutil.rmtree(job.path, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(job.path, ignore_errors=True)
        raise ArtworkError(f"failed to prepare job: {type(e).__name__}: {e}") from e


def _fill_job_folder(
    roots: Roots,
    job,
    job_input: Path,
    src: Path,
    machine: MachineProfile,
    preset: MaterialPreset,
    *,
    mode: str | None,
    threshold: int,
    min_dot_mm: float,
    size_mm: float | None,
    now: datetime | None,
) -> dict:
    """Build the G-code/preview/result for an already-created job folder (LBK-39 split)."""
    wa = machine.work_area
    avail_w = wa.x - 2 * wa.margin_mm
    avail_h = wa.y - 2 * wa.margin_mm

    subpaths, resolved_mode = load_subpaths(
        job_input,
        mode=mode,
        tmp_dir=roots.tmp_dir,
        threshold=threshold,
        min_dot_mm=min_dot_mm,
        avail_w=avail_w,
        avail_h=avail_h,
        size_mm=size_mm,
    )

    # raster_runs() already maps pixel row 0 to the top of the coordinate space, so
    # raster scanlines must not be Y-flipped a second time (SVG/potrace are y-down and are).
    raster_mode = resolved_mode in ("dither", "threshold")
    fitted, scale, (w_mm, h_mm) = fit_to_bed(
        subpaths, wa.x, wa.y, wa.margin_mm, size_mm=size_mm, no_flip=raster_mode
    )
    power_s = float(preset.power_s)
    # LBK-34: never silently rewrite the preset's feed or power. LBK-28's job-derived
    # ok-wait budget already covers a job slower than the profile floor, so the clamp up
    # to `min_feed_mm_per_min` is gone: the requested feed is used (only the machine's
    # hard `feed_max_mm_per_min` and `s_scale.max` clamp down) and any clamp or
    # below-floor feed is surfaced as a preflight warning + gcode header note.
    feed = float(preset.feed_mm_per_min)
    clamp_warnings: list[dict] = []
    if power_s > float(machine.s_scale.max):
        clamp_warnings.append(
            {
                "code": "power_clamped_to_s_max",
                "message": (
                    f"preset power S{preset.power_s:g} exceeds "
                    f"$30={machine.s_scale.max:g}; "
                    f"clamped down to S{machine.s_scale.max:g}"
                ),
            }
        )
        power_s = float(machine.s_scale.max)
    if feed < float(machine.min_feed_mm_per_min):
        clamp_warnings.append(
            {
                "code": "feed_below_min_feed",
                "message": (
                    f"preset feed F{feed:g} mm/min is below the profile's "
                    f"min_feed_mm_per_min={machine.min_feed_mm_per_min:g} mm/min; "
                    f"using F{feed:g} as requested (slower burn, more energy per mm)"
                ),
            }
        )
    if feed > float(machine.feed_max_mm_per_min):
        clamp_warnings.append(
            {
                "code": "feed_clamped_to_feed_max",
                "message": (
                    f"preset feed F{preset.feed_mm_per_min:g} exceeds "
                    f"feed_max_mm_per_min={machine.feed_max_mm_per_min:g}; "
                    f"clamped down to F{machine.feed_max_mm_per_min:g}"
                ),
            }
        )
        feed = float(machine.feed_max_mm_per_min)
    passes = int(preset.passes)
    est = estimate_time_s(fitted, feed, passes)
    bbox = fitted_bbox(fitted)
    pre = preflight(
        fitted,
        subpaths,
        bed_x=wa.x,
        bed_y=wa.y,
        margin=wa.margin_mm,
        est_time_s=est,
        min_dot_mm=min_dot_mm,
        # raster scanlines are always open line runs — only vector sources have real "open paths"
        check_open_paths=resolved_mode in ("vector", "vectorize"),
    )
    if clamp_warnings:
        # LBK-34 / LBK-41: power/feed deviations are operator-visible, not silent
        warnings = [w["message"] for w in clamp_warnings]
        pre["issues"] = list(pre["issues"]) + clamp_warnings
        pre["issues_found"] = len(pre["issues"])
        pre["summary"] = f"{pre['issues_found']} issues found"
        pre["warnings"] = warnings
    header = [
        f"laserbeakd from {src.name}",
        f"machine {machine.id} | bed {wa.x:g} x {wa.y:g} mm | margin {wa.margin_mm:g} mm",
        f"artwork {w_mm:.2f} x {h_mm:.2f} mm | scale {scale:.4f} | mode {resolved_mode}",
        f"preset {preset.id} | power S{power_s:g} of ${machine.s_scale.max:g} | feed F{feed:g} mm/min | passes {passes}",
    ]
    header += [f"WARNING: {w['message']}" for w in clamp_warnings]
    gcode = emit_gcode(
        fitted,
        power_s=power_s,
        feed_mm_per_min=feed,
        passes=passes,
        bed_x=wa.x,
        bed_y=wa.y,
        margin=wa.margin_mm,
        s_max=machine.s_scale.max,
        feed_max=machine.feed_max_mm_per_min,
        header_lines=header,
    )
    clamp_issues = clamp_gcode_check(
        gcode, wa.x, wa.y, wa.margin_mm, machine.s_scale.max, machine.feed_max_mm_per_min
    )
    if clamp_issues:
        raise ArtworkError(f"generated G-code violates envelope clamp: {clamp_issues[:3]}")

    job.gcode_path.write_text(gcode, encoding="ascii", newline="\n")
    preview_meta = render_preview(
        fitted,
        bed_x=wa.x,
        bed_y=wa.y,
        margin=wa.margin_mm,
        out_path=job.preview_path,
        bbox=bbox,
    )
    line_count = sum(
        1 for ln in gcode.splitlines() if ln.strip() and not ln.strip().startswith(";")
    )
    result = {
        "job_id": job.job_id,
        "source": src.name,
        "mode": resolved_mode,
        "machine_id": machine.id,
        "material_id": preset.id,
        "chosen_preset_id": preset.id,
        "power_s": power_s,
        "feed_mm_per_min": feed,
        "passes": passes,
        "scale": scale,
        "size_mm": [round(w_mm, 3), round(h_mm, 3)],
        "bbox": bbox,
        "line_count": line_count,
        "est_time_s": est,
        "preflight": pre,
        "warnings": [w["message"] for w in clamp_warnings],
        "work_area": {"x": wa.x, "y": wa.y, "margin_mm": wa.margin_mm, "origin": wa.origin},
        "gcode_sha256": hashlib.sha256(gcode.encode("ascii")).hexdigest(),
        "preview": preview_meta,
        "created_at": (now or datetime.now()).isoformat(timespec="seconds"),
    }
    job.write_result(result)
    result["paths"] = {
        "job_dir": str(job.path),
        "gcode": str(job.gcode_path),
        "preview": str(job.preview_path),
        "result": str(job.result_path),
        "input": str(job_input),
    }
    return result


def preview_job(roots: Roots, job_id: str) -> dict:
    """Return existing preview + preflight verdict for a prepared job."""
    from laserbeakd.jobs import open_job

    try:
        job = open_job(roots, job_id)
    except KeyError as e:
        raise ArtworkError(f"unknown job: {job_id}") from e
    result = job.read_result()
    if result is None:
        raise ArtworkError(f"job {job_id} has no result.json")
    pre = result.get("preflight") or {"issues_found": 0, "issues": [], "inside_bed": True}
    return {
        "job_id": job_id,
        "preview_path": str(job.preview_path),
        "preview_exists": job.preview_path.is_file(),
        "bbox": result.get("bbox"),
        "size_mm": result.get("size_mm"),
        "est_time_s": result.get("est_time_s"),
        "inside_bed": pre.get("inside_bed", True),
        "issues_found": pre.get("issues_found", 0),
        "issues": pre.get("issues", []),
        "summary": f"{pre.get('issues_found', 0)} issues found",
        "verdict": "inside bed" if pre.get("inside_bed", True) else "OUTSIDE BED",
    }
