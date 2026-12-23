"""SVG geometry extraction — ported from laser-engraving-artwork's svg_to_gcode.py.

Pure stdlib. Handles path/rect/circle/ellipse/line/polyline/polygon, nested <g>
transforms (matrix, translate, scale, rotate, skewX, skewY) and viewBox. Produces
subpaths as lists of (x, y) points in user units.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET

IDENT = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
_NUM_RE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def compose(m1, m2):
    """m1 after m2."""
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )


def apply(m, x, y):
    a, b, c, d, e, f = m
    return (a * x + c * y + e, b * x + d * y + f)


TRANSFORM_RE = re.compile(r"(matrix|translate|scale|rotate|skewX|skewY)\s*\(([^)]*)\)")


def parse_transform(text):
    m_total = IDENT
    if not text:
        return m_total
    for name, raw in TRANSFORM_RE.findall(text):
        nums = [float(v) for v in _NUM_RE.findall(raw)]
        if name == "matrix" and len(nums) == 6:
            m = tuple(nums)
        elif name == "translate":
            tx = nums[0] if nums else 0.0
            ty = nums[1] if len(nums) > 1 else 0.0
            m = (1.0, 0.0, 0.0, 1.0, tx, ty)
        elif name == "scale":
            sx = nums[0] if nums else 1.0
            sy = nums[1] if len(nums) > 1 else sx
            m = (sx, 0.0, 0.0, sy, 0.0, 0.0)
        elif name == "rotate":
            ang = math.radians(nums[0] if nums else 0.0)
            ca, sa = math.cos(ang), math.sin(ang)
            rot = (ca, sa, -sa, ca, 0.0, 0.0)
            if len(nums) >= 3:
                cx, cy = nums[1], nums[2]
                rot = compose(
                    compose((1.0, 0.0, 0.0, 1.0, cx, cy), rot),
                    (1.0, 0.0, 0.0, 1.0, -cx, -cy),
                )
            m = rot
        elif name == "skewX":
            m = (1.0, 0.0, math.tan(math.radians(nums[0])), 1.0, 0.0, 0.0) if nums else IDENT
        elif name == "skewY":
            m = (1.0, math.tan(math.radians(nums[0])), 0.0, 1.0, 0.0, 0.0) if nums else IDENT
        else:
            m = IDENT
        m_total = compose(m_total, m)
    return m_total


def flatten_cubic(p0, p1, p2, p3, tol, out, depth=0):
    dx, dy = p3[0] - p0[0], p3[1] - p0[1]
    seg = math.hypot(dx, dy)
    if seg < 1e-12:
        d1 = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
        d2 = math.hypot(p2[0] - p0[0], p2[1] - p0[1])
    else:
        d1 = abs(dy * (p1[0] - p0[0]) - dx * (p1[1] - p0[1])) / seg
        d2 = abs(dy * (p2[0] - p0[0]) - dx * (p2[1] - p0[1])) / seg
    if depth > 16 or (max(d1, d2) <= tol and seg < 50.0):
        out.append(p3)
        return
    p01 = ((p0[0] + p1[0]) / 2, (p0[1] + p1[1]) / 2)
    p12 = ((p1[0] + p2[0]) / 2, (p1[1] + p2[1]) / 2)
    p23 = ((p2[0] + p3[0]) / 2, (p2[1] + p3[1]) / 2)
    p012 = ((p01[0] + p12[0]) / 2, (p01[1] + p12[1]) / 2)
    p123 = ((p12[0] + p23[0]) / 2, (p12[1] + p23[1]) / 2)
    mid = ((p012[0] + p123[0]) / 2, (p012[1] + p123[1]) / 2)
    flatten_cubic(p0, p01, p012, mid, tol, out, depth + 1)
    flatten_cubic(mid, p123, p23, p3, tol, out, depth + 1)


def flatten_quad(p0, p1, p2, tol, out):
    c1 = (p0[0] + 2.0 / 3.0 * (p1[0] - p0[0]), p0[1] + 2.0 / 3.0 * (p1[1] - p0[1]))
    c2 = (p2[0] + 2.0 / 3.0 * (p1[0] - p2[0]), p2[1] + 2.0 / 3.0 * (p1[1] - p2[1]))
    flatten_cubic(p0, c1, c2, p2, tol, out)


def flatten_arc(p0, rx, ry, phi_deg, large_arc, sweep, p1, out):
    if rx == 0 or ry == 0 or p0 == p1:
        out.append(p1)
        return
    rx, ry = abs(rx), abs(ry)
    phi = math.radians(phi_deg)
    cphi, sphi = math.cos(phi), math.sin(phi)
    dx2, dy2 = (p0[0] - p1[0]) / 2.0, (p0[1] - p1[1]) / 2.0
    x1p = cphi * dx2 + sphi * dy2
    y1p = -sphi * dx2 + cphi * dy2
    lam = (x1p**2) / (rx**2) + (y1p**2) / (ry**2)
    if lam > 1:
        s = math.sqrt(lam)
        rx, ry = rx * s, ry * s
    num = rx**2 * ry**2 - rx**2 * y1p**2 - ry**2 * x1p**2
    den = rx**2 * y1p**2 + ry**2 * x1p**2
    coef = math.sqrt(max(0.0, num / den)) if den else 0.0
    if large_arc == sweep:
        coef = -coef
    cxp = coef * rx * y1p / ry
    cyp = -coef * ry * x1p / rx
    cx = cphi * cxp - sphi * cyp + (p0[0] + p1[0]) / 2.0
    cy = sphi * cxp + cphi * cyp + (p0[1] + p1[1]) / 2.0

    def angle(ux, uy, vx, vy):
        return math.atan2(ux * vy - uy * vx, ux * vx + uy * vy)

    t1 = angle(1, 0, (x1p - cxp) / rx, (y1p - cyp) / ry)
    dt = angle((x1p - cxp) / rx, (y1p - cyp) / ry, (-x1p - cxp) / rx, (-y1p - cyp) / ry)
    if not sweep and dt > 0:
        dt -= 2 * math.pi
    elif sweep and dt < 0:
        dt += 2 * math.pi
    steps = max(4, int(abs(dt) / (math.pi / 24)) + 1)
    for i in range(1, steps + 1):
        t = t1 + dt * i / steps
        x = cx + rx * math.cos(t) * cphi - ry * math.sin(t) * sphi
        y = cy + rx * math.cos(t) * sphi + ry * math.sin(t) * cphi
        out.append((x, y))


class PathReader:
    def __init__(self, d):
        self.d = d or ""
        self.i = 0
        self.n = len(self.d)

    def ws(self):
        while self.i < self.n and self.d[self.i] in " \t\r\n,":
            self.i += 1

    def at_number(self):
        self.ws()
        return self.i < self.n and (self.d[self.i].isdigit() or self.d[self.i] in "+-.")

    def number(self):
        self.ws()
        m = _NUM_RE.match(self.d[self.i :])
        if not m:
            raise ValueError(f"bad number at {self.i} in path data: {self.d[self.i:self.i + 20]!r}")
        self.i += m.end()
        return float(m.group(0))

    def flag(self):
        self.ws()
        if self.i < self.n and self.d[self.i] in "01":
            c = self.d[self.i]
            self.i += 1
            return c == "1"
        raise ValueError(f"bad arc flag at {self.i} in path data")

    def command(self):
        self.ws()
        if self.i < self.n and self.d[self.i].isalpha():
            c = self.d[self.i]
            self.i += 1
            return c
        return None


def parse_path(d, tol):
    r = PathReader(d)
    subpaths = []
    cur_sub = None
    cur = (0.0, 0.0)
    start = (0.0, 0.0)
    prev_cmd = None
    prev_ctrl = None
    cmd = None

    def flush():
        nonlocal cur_sub
        if cur_sub and len(cur_sub) > 1:
            subpaths.append(cur_sub)
        cur_sub = None

    while True:
        c = r.command()
        if c is None:
            if not r.at_number() or cmd is None:
                break
            c = cmd
        if c in "Mm":
            x, y = r.number(), r.number()
            if c == "m":
                x, y = cur[0] + x, cur[1] + y
            flush()
            cur = start = (x, y)
            cur_sub = [cur]
            cmd = "L" if c == "M" else "l"
        elif c in "Zz":
            if cur_sub:
                cur_sub.append(start)
                flush()
            cur = start
            cmd = "Z"
        elif c in "Ll":
            x, y = r.number(), r.number()
            if c == "l":
                x, y = cur[0] + x, cur[1] + y
            if cur_sub is None:
                cur_sub = [cur]
            cur = (x, y)
            cur_sub.append(cur)
        elif c in "Hh":
            x = r.number()
            if c == "h":
                x += cur[0]
            cur = (x, cur[1])
            if cur_sub is None:
                cur_sub = [cur]
            cur_sub.append(cur)
        elif c in "Vv":
            y = r.number()
            if c == "v":
                y += cur[1]
            cur = (cur[0], y)
            if cur_sub is None:
                cur_sub = [cur]
            cur_sub.append(cur)
        elif c in "Cc":
            x1, y1, x2, y2, x, y = (r.number() for _ in range(6))
            if c == "c":
                x1, y1 = cur[0] + x1, cur[1] + y1
                x2, y2 = cur[0] + x2, cur[1] + y2
                x, y = cur[0] + x, cur[1] + y
            pts = []
            flatten_cubic(cur, (x1, y1), (x2, y2), (x, y), tol, pts)
            cur_sub = cur_sub or [cur]
            cur_sub.extend(pts)
            prev_ctrl = (x2, y2)
            cur = (x, y)
        elif c in "Ss":
            x2, y2, x, y = (r.number() for _ in range(4))
            if c == "s":
                x2, y2 = cur[0] + x2, cur[1] + y2
                x, y = cur[0] + x, cur[1] + y
            if prev_cmd in "CcSs" and prev_ctrl:
                x1, y1 = 2 * cur[0] - prev_ctrl[0], 2 * cur[1] - prev_ctrl[1]
            else:
                x1, y1 = cur
            pts = []
            flatten_cubic(cur, (x1, y1), (x2, y2), (x, y), tol, pts)
            cur_sub = cur_sub or [cur]
            cur_sub.extend(pts)
            prev_ctrl = (x2, y2)
            cur = (x, y)
        elif c in "Qq":
            x1, y1, x, y = (r.number() for _ in range(4))
            if c == "q":
                x1, y1 = cur[0] + x1, cur[1] + y1
                x, y = cur[0] + x, cur[1] + y
            pts = []
            flatten_quad(cur, (x1, y1), (x, y), tol, pts)
            cur_sub = cur_sub or [cur]
            cur_sub.extend(pts)
            prev_ctrl = (x1, y1)
            cur = (x, y)
        elif c in "Tt":
            x, y = r.number(), r.number()
            if c == "t":
                x, y = cur[0] + x, cur[1] + y
            if prev_cmd in "QqTt" and prev_ctrl:
                x1, y1 = 2 * cur[0] - prev_ctrl[0], 2 * cur[1] - prev_ctrl[1]
            else:
                x1, y1 = cur
            pts = []
            flatten_quad(cur, (x1, y1), (x, y), tol, pts)
            cur_sub = cur_sub or [cur]
            cur_sub.extend(pts)
            prev_ctrl = (x1, y1)
            cur = (x, y)
        elif c in "Aa":
            rx, ry, rot = r.number(), r.number(), r.number()
            large = r.flag()
            sweep = r.flag()
            x, y = r.number(), r.number()
            if c == "a":
                x, y = cur[0] + x, cur[1] + y
            pts = []
            flatten_arc(cur, rx, ry, rot, large, sweep, (x, y), pts)
            cur_sub = cur_sub or [cur]
            cur_sub.extend(pts)
            cur = (x, y)
        else:
            raise ValueError(f"unsupported path command {c!r}")
        prev_cmd = c
        if prev_cmd not in "CcSs":
            prev_ctrl = None
    flush()
    return subpaths


def local_name(tag):
    return tag.split("}", 1)[-1]


def circle_points(cx, cy, rx, ry, tol):
    steps = 96 if max(rx, ry) > 30 else 64
    return [
        (cx + rx * math.cos(2 * math.pi * i / steps), cy + ry * math.sin(2 * math.pi * i / steps))
        for i in range(steps + 1)
    ]


def shape_subpaths(el, tag, tol):
    def f(name, default=0.0):
        v = el.get(name)
        return float(v) if v not in (None, "") else default

    if tag == "path":
        return parse_path(el.get("d", ""), tol)
    if tag == "rect":
        x, y, w, h = f("x"), f("y"), f("width"), f("height")
        return [[(x, y), (x + w, y), (x + w, y + h), (x, y + h), (x, y)]]
    if tag == "circle":
        return [circle_points(f("cx"), f("cy"), f("r"), f("r"), tol)]
    if tag == "ellipse":
        return [circle_points(f("cx"), f("cy"), f("rx"), f("ry"), tol)]
    if tag == "line":
        return [[(f("x1"), f("y1")), (f("x2"), f("y2"))]]
    if tag in ("polyline", "polygon"):
        nums = [float(v) for v in _NUM_RE.findall(el.get("points", ""))]
        pts = list(zip(nums[0::2], nums[1::2], strict=False))
        if tag == "polygon" and pts:
            pts = pts + [pts[0]]
        return [pts] if pts else []
    return []


def collect(el, parent_m, tol, out):
    tag = local_name(el.tag)
    if tag in ("defs", "clipPath", "mask", "symbol", "title", "desc", "metadata", "style"):
        return
    m = compose(parent_m, parse_transform(el.get("transform", "")))
    if tag in ("svg", "g", "a", "switch"):
        for child in list(el):
            collect(child, m, tol, out)
        return
    if tag in ("path", "rect", "circle", "ellipse", "line", "polyline", "polygon"):
        style = (
            (el.get("style") or "") + ";" + (el.get("fill") or "") + ";" + (el.get("display") or "")
        )
        if "display:none" in style or "display: none" in style:
            return
        for sp in shape_subpaths(el, tag, tol):
            out.append([apply(m, x, y) for x, y in sp])


def parse_svg_text(text: str, tolerance: float = 0.2) -> list[list[tuple[float, float]]]:
    """Parse SVG XML text into subpaths (user units)."""
    root = ET.fromstring(text)
    vb = root.get("viewBox")
    base = IDENT
    if vb:
        nums = [float(v) for v in _NUM_RE.findall(vb)]
        if len(nums) == 4 and nums[2] > 0 and nums[3] > 0:
            base = (1.0, 0.0, 0.0, 1.0, -nums[0], -nums[1])
    out: list[list[tuple[float, float]]] = []
    collect(root, base, tolerance, out)
    return out


def parse_svg_file(path, tolerance: float = 0.2) -> list[list[tuple[float, float]]]:
    tree = ET.parse(str(path))
    root = tree.getroot()
    vb = root.get("viewBox")
    base = IDENT
    if vb:
        nums = [float(v) for v in _NUM_RE.findall(vb)]
        if len(nums) == 4 and nums[2] > 0 and nums[3] > 0:
            base = (1.0, 0.0, 0.0, 1.0, -nums[0], -nums[1])
    out: list[list[tuple[float, float]]] = []
    collect(root, base, tolerance, out)
    return out


def svg_tolerance_for(root_or_text, tolerance_mm: float, bed_avail: float = 54.0) -> float:
    """Pick a flattening tolerance in user units for a 0.05 mm output-error target."""
    return tolerance_mm


def bbox_of(subpaths):
    xs = [p[0] for sp in subpaths for p in sp]
    ys = [p[1] for sp in subpaths for p in sp]
    if not xs:
        raise ValueError("no points")
    return min(xs), min(ys), max(xs), max(ys)


def path_length(subpaths):
    total = 0.0
    for sp in subpaths:
        for (x0, y0), (x1, y1) in zip(sp, sp[1:], strict=False):
            total += math.hypot(x1 - x0, y1 - y0)
    return total


def is_closed(subpath) -> bool:
    if len(subpath) < 2:
        return False
    x0, y0 = subpath[0]
    x1, y1 = subpath[-1]
    return math.hypot(x1 - x0, y1 - y0) < 1e-6
