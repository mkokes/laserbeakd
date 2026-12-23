import hashlib
import json

import pytest
from PIL import Image, ImageDraw

from laserbeakd import artwork
from laserbeakd.artwork import (
    ArtworkError,
    PotraceMissing,
    clamp_fitted,
    clamp_gcode_check,
    content_bbox,
    crop_to_content,
    emit_gcode,
    estimate_time_s,
    fit_to_bed,
    preflight,
    prepare_job,
    preview_job,
    raster_runs,
    to_binary,
    vectorize_image,
)
from laserbeakd.paths import resolve_roots
from laserbeakd.profiles import MaterialPreset, select_material
from laserbeakd.store import WOOD_DICT, ProfileStore

SVG_RECT = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 10">'
    '<rect x="0" y="0" width="20" height="10"/></svg>'
)


@pytest.fixture
def roots(tmp_path):
    r = resolve_roots(data_dir=tmp_path).ensure()
    store = ProfileStore(r)
    store.seed_defaults()
    return r


def _write(tmp_path, name, content):
    p = tmp_path / name
    if isinstance(content, bytes):
        p.write_bytes(content)
    else:
        p.write_text(content, encoding="utf-8")
    return p


def _png(tmp_path, name, draw_fn, size=(64, 64)):
    img = Image.new("RGB", size, (255, 255, 255))
    draw_fn(ImageDraw.Draw(img))
    p = tmp_path / name
    img.save(p)
    return p


def test_svg_rect_fit_centre_yflip(tmp_path):
    src = _write(tmp_path, "rect.svg", SVG_RECT)
    sub = artwork.svg_subpaths(src)
    assert len(sub) == 1 and len(sub[0]) == 5
    fitted, scale, (w, h) = fit_to_bed(sub, 55, 55, 0.5)
    assert scale == pytest.approx(2.7)
    assert (w, h) == (pytest.approx(54.0), pytest.approx(27.0))
    xs = [p[0] for p in fitted[0]]
    ys = [p[1] for p in fitted[0]]
    assert min(xs) == pytest.approx(0.5) and max(xs) == pytest.approx(54.5)
    assert min(ys) == pytest.approx(14.0) and max(ys) == pytest.approx(41.0)


def test_y_flip_bottom_left_origin():
    sub = [[(0.0, 0.0), (0.0, 10.0), (20.0, 10.0)]]
    fitted, _, _ = fit_to_bed(sub, 55, 55, 0.5)
    pts = fitted[0]
    # SVG y=0 (top) must land at the HIGH y of the bed after the flip
    assert pts[0][1] > pts[1][1]
    assert pts[0][1] == pytest.approx(41.0)
    assert pts[1][1] == pytest.approx(14.0)


def test_size_mm_override_centres():
    sub = [[(0.0, 0.0), (20.0, 10.0), (20.0, 0.0)]]
    fitted, scale, (w, h) = fit_to_bed(sub, 55, 55, 0.5, size_mm=10)
    assert scale == pytest.approx(0.5)
    assert (w, h) == (pytest.approx(10.0), pytest.approx(5.0))
    xs = [p[0] for p in fitted[0]]
    ys = [p[1] for p in fitted[0]]
    assert min(xs) == pytest.approx(22.5) and max(xs) == pytest.approx(32.5)
    assert min(ys) == pytest.approx(25.0) and max(ys) == pytest.approx(30.0)


def test_emit_gcode_clamps_envelope_and_caps_s_f():
    fitted = [[(-5.0, 200.0), (100.0, -20.0)], [(1.0, 1.0), (2.0, 2.0)]]
    g = emit_gcode(
        fitted,
        power_s=5000,
        feed_mm_per_min=5000,
        passes=2,
        bed_x=55,
        bed_y=55,
        margin=0.5,
        s_max=1000,
        feed_max=1000,
        header_lines=["test"],
    )
    assert g.startswith("; test\n")
    assert "M3 S1000" in g and "G1 F1000" in g
    assert "; pass 1/2" in g and "; pass 2/2" in g
    assert clamp_gcode_check(g, 55, 55, 0.5, 1000, 1000) == []
    import re

    for line in g.splitlines():
        if line.startswith(("G0 ", "G1 X")) and line != "G0 X0.000 Y0.000":
            for _axis, val in re.findall(r"([XY])(-?\d+(?:\.\d+)?)", line):
                assert 0.5 - 1e-6 <= float(val) <= 54.5 + 1e-6


def test_emit_gcode_scales_values():
    fitted, _, _ = fit_to_bed([[(0, 0), (10, 10)]], 55, 55, 0.5)
    g = emit_gcode(fitted, power_s=400, feed_mm_per_min=300, passes=1, bed_x=55, bed_y=55,
                   margin=0.5, s_max=1000, feed_max=1000)
    lines = g.splitlines()
    assert lines[:5] == ["G21", "G90", "M5", "G0 X0.000 Y0.000", "M3 S400"]
    assert "G1 F300" in lines
    assert lines[-2:] == ["M5", "G0 X0.000 Y0.000"]
    assert any(ln.startswith("G0 X") for ln in lines[3:])


def test_clamp_fitted_bounds():
    out = clamp_fitted([[(-1, 99), (99, -1)]], 55, 55, 0.5)
    assert out == [[(0.5, 54.5), (54.5, 0.5)]]


def test_crop_to_content_bbox_and_pad(tmp_path):
    p = _png(tmp_path, "sq.png", lambda d: d.rectangle([20, 40, 29, 49], fill=(0, 0, 0)))
    img = Image.open(p)
    assert content_bbox(img) == (20, 40, 30, 50)
    cropped = crop_to_content(img, pad=2)
    assert cropped.size == (14, 14)
    blank = Image.new("RGB", (20, 20), (255, 255, 255))
    assert content_bbox(blank) is None
    with pytest.raises(ArtworkError):
        crop_to_content(blank)


def test_raster_runs_and_dither_determinism(tmp_path):
    # gradient image to exercise Floyd-Steinberg
    img = Image.new("L", (16, 16))
    px = img.load()
    for y in range(16):
        for x in range(16):
            px[x, y] = (x * 16 + y * 7) % 256
    p = tmp_path / "grad.png"
    img.save(p)
    loaded = Image.open(p)
    b1 = to_binary(loaded, mode="dither")
    b2 = to_binary(loaded, mode="dither")
    assert b1.tobytes() == b2.tobytes()
    runs_a, pitch_a = raster_runs(b1, 54, 54, min_dot_mm=0.1)
    runs_b, pitch_b = raster_runs(to_binary(Image.open(p), mode="dither"), 54, 54, min_dot_mm=0.1)
    assert runs_a == runs_b and pitch_a == pitch_b
    assert len(runs_a) > 0
    for run in runs_a:
        assert len(run) == 2 and run[0][1] == run[1][1] and run[0][0] < run[1][0]


def test_prepare_job_svg_deterministic_hash_and_folder(roots, tmp_path):
    src = _write(tmp_path, "logo.svg", SVG_RECT)
    r1 = prepare_job(roots, src, material="wood", thickness_mm=3.0, slug="logo")
    r2 = prepare_job(roots, src, material="wood", thickness_mm=3.0, slug="logo")
    assert r1["job_id"] != r2["job_id"]
    assert r1["gcode_sha256"] == r2["gcode_sha256"]
    assert r1["mode"] == "vector"
    assert r1["chosen_preset_id"] == "wood" and r1["material_id"] == "wood"
    assert r1["power_s"] == 400 and r1["feed_mm_per_min"] == 300 and r1["passes"] == 1
    assert r1["bbox"] == {"x_min": 0.5, "y_min": 14.0, "x_max": 54.5, "y_max": 41.0}
    assert r1["line_count"] > 5 and r1["est_time_s"] > 0
    job_dir = roots.jobs_dir / r1["job_id"]
    assert (job_dir / "input.svg").is_file()
    assert (job_dir / "job.gcode").is_file()
    assert (job_dir / "preview.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    result = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
    assert result["chosen_preset_id"] == "wood"
    assert result["job_id"] == r1["job_id"]
    gcode = (job_dir / "job.gcode").read_text(encoding="ascii")
    assert hashlib.sha256(gcode.encode("ascii")).hexdigest() == r1["gcode_sha256"]
    assert clamp_gcode_check(gcode, 55, 55, 0.5, 1000, 1000) == []


def test_prepare_job_raster_folder_and_preview(roots, tmp_path):
    src = _png(tmp_path, "sq.png", lambda d: d.rectangle([20, 20, 30, 30], fill=(0, 0, 0)))
    res = prepare_job(roots, src, material="wood", thickness_mm=3.0, mode="threshold")
    assert res["mode"] == "threshold"
    assert res["bbox"]["x_min"] >= 0.5 and res["bbox"]["x_max"] <= 54.5
    assert res["line_count"] > 0
    job_dir = roots.jobs_dir / res["job_id"]
    assert (job_dir / "input.png").is_file()
    prev = preview_job(roots, res["job_id"])
    assert prev["preview_exists"] is True
    assert prev["inside_bed"] is True
    assert prev["verdict"] == "inside bed"
    assert prev["summary"].endswith("issues found")


def test_prepare_job_caps_feed_and_power(roots, tmp_path):
    store = ProfileStore(roots)
    store.save_material(
        MaterialPreset.from_dict(
            {
                "schema_version": 1,
                "id": "hot",
                "power_s": 5000,
                "feed_mm_per_min": 9000,
                "passes": 2,
                "match": {"material": "hot"},
            }
        )
    )
    src = _write(tmp_path, "rect.svg", SVG_RECT)
    res = prepare_job(roots, src, material="hot")
    assert res["power_s"] == 1000 and res["feed_mm_per_min"] == 1000 and res["passes"] == 2
    gcode = (roots.jobs_dir / res["job_id"] / "job.gcode").read_text(encoding="ascii")
    assert "M3 S1000" in gcode and "G1 F1000" in gcode
    assert clamp_gcode_check(gcode, 55, 55, 0.5, 1000, 1000) == []


def test_prepare_job_material_autoselect(roots, tmp_path):
    src = _write(tmp_path, "rect.svg", SVG_RECT)
    res = prepare_job(roots, src, material="wood", thickness_mm=2.8)
    assert res["chosen_preset_id"] == "wood"
    with pytest.raises(ArtworkError) as exc:
        prepare_job(roots, src, material="wood", thickness_mm=10.0)
    assert "no material preset" in str(exc.value)
    with pytest.raises(ArtworkError):
        prepare_job(roots, src, material="acrylic")
    # explicit id overrides matching
    res2 = prepare_job(roots, src, material_id="wood")
    assert res2["chosen_preset_id"] == "wood"


def test_select_material_match_keys():
    wood = MaterialPreset.from_dict(WOOD_DICT)
    thin = MaterialPreset.from_dict(
        {**WOOD_DICT, "id": "wood-thin", "thickness_mm": 1.0,
         "match": {"material": "wood", "thickness_mm": 1.0, "machine": None, "head": None}}
    )
    acrylic = MaterialPreset.from_dict(
        {**WOOD_DICT, "id": "acrylic", "thickness_mm": 3.0,
         "match": {"material": "acrylic", "thickness_mm": 3.0, "machine": "hanboost-t1-pro"}}
    )
    mats = [wood, thin, acrylic]
    assert select_material(mats, material="wood", thickness_mm=3.0, machine_id="hanboost-t1-pro").id == "wood"
    assert select_material(mats, material="wood", thickness_mm=1.0, machine_id="hanboost-t1-pro").id == "wood-thin"
    assert select_material(mats, material="wood", machine_id="other-machine").id == "wood-thin"
    assert select_material(mats, material="acrylic", thickness_mm=3.1).id == "acrylic"
    assert select_material(mats, material="acrylic", thickness_mm=3.1, machine_id="other") is None
    assert select_material(mats, material="metal") is None


def test_preflight_issues_and_summary():
    # open path + tiny element + (fitted) bbox inside
    raw = [[(0.0, 0.0), (10.0, 0.0), (10.0, 10.0)], [(0.0, 0.0), (0.01, 0.0)]]
    fitted, _, _ = fit_to_bed(raw, 55, 55, 0.5)
    pre = preflight(fitted, raw, bed_x=55, bed_y=55, margin=0.5, est_time_s=5.0, min_dot_mm=0.1)
    codes = {i["code"] for i in pre["issues"]}
    assert "open_paths" in codes and "below_min_dot" in codes
    assert "bbox_outside_bed" not in codes
    assert pre["issues_found"] == len(pre["issues"]) >= 2
    assert pre["summary"] == f"{pre['issues_found']} issues found"
    assert pre["inside_bed"] is True

    outside = preflight(
        [[(-2.0, -2.0), (60.0, 60.0)]], [[(0, 0), (1, 1)]], bed_x=55, bed_y=55, margin=0.5, est_time_s=5.0
    )
    assert outside["inside_bed"] is False
    assert any(i["code"] == "bbox_outside_bed" for i in outside["issues"])

    long_job = preflight(
        [[(1.0, 1.0), (2.0, 2.0)]], [[(0, 0), (1, 1)]], bed_x=55, bed_y=55, margin=0.5, est_time_s=900.0
    )
    assert any(i["code"] == "long_job" for i in long_job["issues"])


def test_prepare_job_reports_preflight_issues(roots, tmp_path):
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20">'
        '<rect x="0" y="0" width="20" height="20"/>'
        '<path d="M0 0 L100 0 L100 100"/>'  # open path
        '<path d="M5 5 L5.01 5"/>'  # sub-minimum dot after scaling (~0.027 mm)
        "</svg>"
    )
    src = _write(tmp_path, "issues.svg", svg)
    res = prepare_job(roots, src, material="wood", thickness_mm=3.0)
    pre = res["preflight"]
    codes = {i["code"] for i in pre["issues"]}
    assert "open_paths" in codes and "below_min_dot" in codes
    assert pre["issues_found"] == pre["issues_found"] >= 2
    assert pre["summary"].startswith(f"{pre['issues_found']} issues found")


def test_potrace_missing_and_fake_runner(tmp_path, monkeypatch):
    img = Image.new("1", (8, 8), 255)
    img.putpixel((2, 2), 0)
    monkeypatch.setattr(artwork.shutil, "which", lambda name: None)
    assert artwork.potrace_available() is False
    with pytest.raises(PotraceMissing) as exc:
        vectorize_image(img, tmp_path / "tmp")
    assert "potrace" in str(exc.value)

    # fake potrace: writes a small SVG to the -o path
    def fake_run(cmd, **kwargs):
        out = cmd[cmd.index("-o") + 1]
        with open(out, "w", encoding="utf-8") as fh:
            fh.write('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8">'
                     '<path d="M1 1 L7 1 L7 7 Z"/></svg>')
        class R:
            returncode = 0
        return R()

    monkeypatch.setattr(artwork.subprocess, "run", fake_run)
    subs = vectorize_image(img, tmp_path / "tmp", potrace_path="potrace")
    assert len(subs) == 1 and len(subs[0]) >= 3


def test_prepare_job_vectorize_without_potrace_errors(roots, tmp_path, monkeypatch):
    src = _png(tmp_path, "sq.png", lambda d: d.rectangle([20, 20, 30, 30], fill=(0, 0, 0)))
    monkeypatch.setattr(artwork.shutil, "which", lambda name: None)
    with pytest.raises(ArtworkError) as exc:
        prepare_job(roots, src, material="wood", thickness_mm=3.0, mode="vectorize")
    assert "potrace" in str(exc.value)


def test_raster_not_double_flipped(tmp_path, roots):
    # two black rows: row 0 = top of image, row 7 = bottom
    img = Image.new("L", (8, 8), 255)
    px = img.load()
    for x in range(8):
        px[x, 0] = 0
        px[x, 7] = 0
    src = tmp_path / "rows.png"
    img.save(src)
    import re

    for mode in ("threshold", "dither"):
        res = prepare_job(roots, src, material="wood", thickness_mm=3.0, mode=mode, slug=mode)
        gcode = (roots.jobs_dir / res["job_id"] / "job.gcode").read_text(encoding="ascii")
        moves = [
            (float(x), float(y))
            for x, y in re.findall(r"G[01] X(-?\d+\.\d+) Y(-?\d+\.\d+)", gcode)
            if (float(x), float(y)) != (0.0, 0.0)
        ]
        assert moves, f"no moves for {mode}"
        ys = [y for _, y in moves]
        # first scanline is pixel row 0 (top of image) → must be the HIGHEST Y on the bed
        assert moves[0][1] == pytest.approx(max(ys)), f"{mode}: top row not at high Y"
        assert min(ys) < max(ys)
        # and the two rows are separated by ~7 pixel pitches (not collapsed/overlapping)
        assert max(ys) - min(ys) > 5.0


def test_estimate_time_includes_travel():
    fitted = [[(10.0, 0.0), (20.0, 0.0)]]
    est = estimate_time_s(fitted, 60.0, 1)
    # (length 10 + travel 10) / 60 mm/min * 60 s = 20 s
    assert est == pytest.approx(20.0)
