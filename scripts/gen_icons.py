"""Rasterise resources/icon.svg into the PNG sizes and .ico Emberleaf ships.

Rasteriser preference, best first:

1. ``cairosvg``            - full SVG support, used when the Python package is present
2. ``rsvg-convert``        - librsvg CLI
3. ``inkscape``            - Inkscape CLI
4. a built-in Pillow renderer - no SVG toolchain required

The Pillow fallback is not a general SVG engine: it understands exactly the primitives
this icon uses (rounded rect, circles, polygons, a simple ``M/L/Z`` path, linear and
radial gradients, per-shape opacity and strokes), rendered 4x supersampled. It exists so
a build machine without any SVG tooling still produces usable icons.

Whichever path was taken is printed, so the build log records it.
"""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
SVG = ROOT / "resources" / "icon.svg"
PNG_DIR = ROOT / "resources" / "icons"
ICO_PATH = ROOT / "packaging" / "emberleaf.ico"

PNG_SIZES = [16, 32, 48, 64, 128, 256, 512]
ICO_SIZES = [16, 24, 32, 48, 64, 128, 256]
SVG_NS = "{http://www.w3.org/2000/svg}"
SUPERSAMPLE = 4


# --------------------------------------------------------------------------
# rasteriser backends
# --------------------------------------------------------------------------


def render_cairosvg(svg: Path, size: int) -> Image.Image | None:
    try:
        import cairosvg
    except ImportError:
        return None
    png = cairosvg.svg2png(
        url=str(svg), output_width=size, output_height=size, background_color=None
    )
    import io

    return Image.open(io.BytesIO(png)).convert("RGBA")


def render_cli(tool: str, svg: Path, size: int, out: Path) -> Image.Image | None:
    if shutil.which(tool) is None:
        return None
    if tool == "rsvg-convert":
        command = [tool, "-w", str(size), "-h", str(size), "-o", str(out), str(svg)]
    else:  # inkscape
        command = [
            tool,
            str(svg),
            f"--export-filename={out}",
            f"--export-width={size}",
            f"--export-height={size}",
        ]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=120)
    except (subprocess.SubprocessError, OSError):
        return None
    if not out.is_file():
        return None
    return Image.open(out).convert("RGBA")


# --------------------------------------------------------------------------
# built-in Pillow fallback
# --------------------------------------------------------------------------


def _parse_color(value: str, opacity: float = 1.0) -> tuple[int, int, int, int]:
    value = value.strip()
    if value.startswith("#"):
        value = value[1:]
        if len(value) == 3:
            value = "".join(c * 2 for c in value)
        red, green, blue = (int(value[i : i + 2], 16) for i in (0, 2, 4))
    else:
        red = green = blue = 0
    return (red, green, blue, int(round(255 * opacity)))


def _gradients(root: ET.Element) -> dict[str, dict]:
    """Collect every gradient definition, keyed by id."""
    found: dict[str, dict] = {}
    for tag in ("linearGradient", "radialGradient"):
        for node in root.iter(f"{SVG_NS}{tag}"):
            stops = []
            for stop in node.findall(f"{SVG_NS}stop"):
                raw = stop.get("offset", "0")
                offset = float(raw.rstrip("%")) / (100.0 if raw.endswith("%") else 1.0)
                stops.append(
                    (
                        offset,
                        _parse_color(
                            stop.get("stop-color", "#000000"),
                            float(stop.get("stop-opacity", "1")),
                        ),
                    )
                )
            found[node.get("id", "")] = {
                "kind": tag,
                "stops": sorted(stops),
                "x1": node.get("x1", "0%"),
                "y1": node.get("y1", "0%"),
                "x2": node.get("x2", "100%"),
                "y2": node.get("y2", "0%"),
                "cx": node.get("cx", "50%"),
                "cy": node.get("cy", "50%"),
                "r": node.get("r", "50%"),
            }
    return found


def _blur_radii(root: ET.Element) -> dict[str, float]:
    """Map filter ids to their Gaussian blur deviation (the only filter we support)."""
    radii: dict[str, float] = {}
    for node in root.iter(f"{SVG_NS}filter"):
        blur = node.find(f"{SVG_NS}feGaussianBlur")
        if blur is not None:
            radii[node.get("id", "")] = float(blur.get("stdDeviation", "0"))
    return radii


def _lerp(a: tuple, b: tuple, t: float) -> tuple:
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(4))


def _sample(stops: list[tuple[float, tuple]], t: float) -> tuple:
    t = min(max(t, 0.0), 1.0)
    if not stops:
        return (0, 0, 0, 255)
    if t <= stops[0][0]:
        return stops[0][1]
    for (o0, c0), (o1, c1) in zip(stops, stops[1:]):
        if o0 <= t <= o1:
            span = (o1 - o0) or 1.0
            return _lerp(c0, c1, (t - o0) / span)
    return stops[-1][1]


def _pct(value: str) -> float:
    return float(value.rstrip("%")) / 100.0 if value.endswith("%") else float(value)


def _gradient_image(spec: dict, box: tuple[int, int, int, int]) -> Image.Image:
    """Render a gradient over ``box``.

    SVG gradients default to ``gradientUnits="objectBoundingBox"``, so their coordinates
    are fractions of the shape's own bounding box rather than of the canvas.
    """
    left, top, right, bottom = box
    width, height = max(right - left, 1), max(bottom - top, 1)
    image = Image.new("RGBA", (width, height))
    pixels = image.load()
    stops = spec["stops"]
    if spec["kind"] == "linearGradient":
        x1, y1 = _pct(spec["x1"]) * width, _pct(spec["y1"]) * height
        x2, y2 = _pct(spec["x2"]) * width, _pct(spec["y2"]) * height
        dx, dy = x2 - x1, y2 - y1
        length2 = dx * dx + dy * dy or 1.0
        for y in range(height):
            for x in range(width):
                pixels[x, y] = _sample(stops, ((x - x1) * dx + (y - y1) * dy) / length2)
    else:
        cx, cy = _pct(spec["cx"]) * width, _pct(spec["cy"]) * height
        radius = _pct(spec["r"]) * max(width, height) or 1.0
        for y in range(height):
            for x in range(width):
                pixels[x, y] = _sample(stops, math.hypot(x - cx, y - cy) / radius)
    return image


def _fill(
    canvas: Image.Image,
    mask: Image.Image,
    paint: str,
    opacity: float,
    size: int,
    gradients: dict,
    blur: float = 0.0,
) -> None:
    """Composite ``paint`` onto ``canvas`` through ``mask``."""
    box = mask.getbbox()
    if box is None:
        return
    if paint.startswith("url(#"):
        spec = gradients.get(paint[5:-1])
        if spec is None:
            return
        patch = _gradient_image(spec, box)
    else:
        patch = Image.new(
            "RGBA", (box[2] - box[0], box[3] - box[1]), _parse_color(paint)
        )

    layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    layer.paste(patch, (box[0], box[1]))

    shape = mask.filter(ImageFilter.GaussianBlur(blur)) if blur else mask
    # Final coverage is the shape, modulated by the paint's own alpha (gradients fade
    # out) and by the element/group opacity.
    alpha = ImageChops.multiply(shape, layer.getchannel("A"))
    if opacity < 1.0:
        alpha = alpha.point(lambda v: int(v * opacity))
    canvas.alpha_composite(Image.merge("RGBA", (*layer.convert("RGB").split(), alpha)))


def _points(raw: str, scale: float) -> list[tuple[float, float]]:
    numbers = [float(n) for n in re.findall(r"-?\d+\.?\d*", raw)]
    return [(numbers[i] * scale, numbers[i + 1] * scale) for i in range(0, len(numbers) - 1, 2)]


#: Presentation attributes that cascade from a <g> to its children.
_INHERITED = ("fill", "stroke", "stroke-width")


def render_pillow(svg: Path, size: int) -> Image.Image:
    """Draw the icon's primitives directly with Pillow, supersampled for antialiasing."""
    root = ET.parse(svg).getroot()
    view = [float(v) for v in root.get("viewBox", "0 0 512 512").split()]
    work = size * SUPERSAMPLE
    scale = work / view[2]
    gradients = _gradients(root)
    blurs = _blur_radii(root)
    canvas = Image.new("RGBA", (work, work), (0, 0, 0, 0))

    def visit(node: ET.Element, opacity: float, style: dict[str, str]) -> None:
        tag = node.tag.replace(SVG_NS, "")
        if tag in ("defs", "metadata"):
            return
        opacity *= float(node.get("opacity", "1"))
        style = {**style, **{k: node.get(k) for k in _INHERITED if node.get(k) is not None}}
        if tag in ("g", "svg"):
            for child in node:
                visit(child, opacity, style)
            return

        fill = style.get("fill", "#000000")
        stroke = style.get("stroke")
        mask = Image.new("L", (work, work), 0)
        draw = ImageDraw.Draw(mask)
        stroking = False

        if tag == "rect":
            x, y = float(node.get("x", 0)) * scale, float(node.get("y", 0)) * scale
            width = float(node.get("width", 0)) * scale
            height = float(node.get("height", 0)) * scale
            radius = float(node.get("rx", 0)) * scale
            box = (x, y, x + width, y + height)
            if radius:
                draw.rounded_rectangle(box, radius=radius, fill=255)
            else:
                draw.rectangle(box, fill=255)
        elif tag == "circle":
            cx, cy = float(node.get("cx", 0)) * scale, float(node.get("cy", 0)) * scale
            r = float(node.get("r", 0)) * scale
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=255)
        elif tag == "polygon":
            pts = _points(node.get("points", ""), scale)
            if len(pts) < 3:
                return
            if fill and fill != "none":
                draw.polygon(pts, fill=255)
            elif stroke and stroke != "none":
                stroking = True
                width = max(1, int(round(float(style.get("stroke-width", "1")) * scale)))
                draw.line([*pts, pts[0]], fill=255, width=width, joint="curve")
        elif tag == "path":
            pts = _points(node.get("d", ""), scale)
            if len(pts) < 3:
                return
            draw.polygon(pts, fill=255)
        else:
            return

        paint = stroke if stroking else fill
        if not paint or paint == "none":
            return
        blur = blurs.get((node.get("filter") or "")[5:-1], 0.0) * scale
        _fill(canvas, mask, paint, opacity, work, gradients, blur)

    visit(root, 1.0, {})
    return canvas.resize((size, size), Image.LANCZOS)


# --------------------------------------------------------------------------


def rasterise(size: int, backend: str, scratch: Path) -> Image.Image:
    if backend == "cairosvg":
        image = render_cairosvg(SVG, size)
    elif backend in ("rsvg-convert", "inkscape"):
        image = render_cli(backend, SVG, size, scratch / f"icon-{size}.png")
    else:
        image = render_pillow(SVG, size)
    if image is None:
        raise RuntimeError(f"backend {backend} failed at {size}px")
    return image


def pick_backend() -> str:
    try:
        import cairosvg  # noqa: F401

        return "cairosvg"
    except ImportError:
        pass
    for tool in ("rsvg-convert", "inkscape"):
        if shutil.which(tool):
            return tool
    return "pillow"


def main(argv: list[str]) -> int:
    if not SVG.is_file():
        print(f"error: {SVG} is missing", file=sys.stderr)
        return 1

    backend = argv[0] if argv else pick_backend()
    print(f"icon rasteriser: {backend}")

    PNG_DIR.mkdir(parents=True, exist_ok=True)
    ICO_PATH.parent.mkdir(parents=True, exist_ok=True)
    scratch = PNG_DIR / ".scratch"
    scratch.mkdir(exist_ok=True)

    for size in PNG_SIZES:
        image = rasterise(size, backend, scratch)
        target = PNG_DIR / f"{size}.png"
        image.save(target, optimize=True)
        print(f"  wrote {target.relative_to(ROOT)} ({image.width}x{image.height})")

    master = rasterise(256, backend, scratch)
    master.save(ICO_PATH, sizes=[(s, s) for s in ICO_SIZES])
    print(f"  wrote {ICO_PATH.relative_to(ROOT)} ({len(ICO_SIZES)} resolutions)")

    for leftover in scratch.glob("*"):
        leftover.unlink()
    scratch.rmdir()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
