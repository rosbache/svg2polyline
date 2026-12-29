"""SVG Symbol Converter — Geonorge symbol packages -> *_paths.json for gpkg2ifc

Unlike the traffic sign converter this reads every SVG shape (path, polygon,
circle, ...), every path command (arcs, quadratic curves) and gives strokes
their width.  Shapes are painted in document order: each one is cut out of
those below it, so the result is a flat set of coloured areas that never
overlap.  Everything is clipped to the first shape (the symbol's background).

Output layout is that of trafikkskilt_paths.json ({"signs": {key: {"paths":
[{"fill", "outer", "holes"}]}}}), with coordinates 0-1, Y-up.  Both axes are
divided by the same number, so the proportions of a symbol are kept.

Requires: pip install svgelements shapely

Usage
-----
    python svg_symbol_converter.py --download                     # kulturminner_paths.json
    python svg_symbol_converter.py --download --set bygning       # bygning_paths.json
    python svg_symbol_converter.py --input symbols.zip --output kulturminner_paths.json
    python svg_symbol_converter.py --input folder_with_svgs
"""

import argparse
import io
import json
import math
import re
import sys
import urllib.request
import zipfile
from pathlib import Path

from shapely.geometry import LinearRing, LineString, Polygon
from shapely.ops import unary_union
from shapely.validation import make_valid
from svgelements import SVG, Close, Line, Move, Path as SVGPath, Shape

_DOWNLOAD = "https://register.geonorge.no/symbol/symbolpackages/Download/"

SETS = {
    # "Symbolpakke - Kulturminner" (owner: Riksantikvaren), every symbol
    "kulturminner": {"url": _DOWNLOAD + "8c0e9a24-8ca0-4ce9-adbe-11190eda01f5"},
    # "Symbolpakke - Friluftsliv og sport" (owner: Kartverket): the building
    # types, white figure on a black square.  The figure is a hole in the
    # square, so white is put behind it.
    "bygning": {
        "url": _DOWNLOAD + "865ea269-0c71-4981-b919-18df9f2da8e0",
        "suffix": "_negativ_sort.svg",
        "background": "#ffffff",
        "only": """baathus bank bensindrivstoff bibliotek campinghytter helsestudio
                   idrettshall ishallkunstishall jernbanestasjon kafeteria kino kiosk
                   kirke kulturhus lege museum parkeringsplass skoleanlegg spisested
                   svoemmehall sykehus teater vandrerhjem""".split(),
    },
}

CURVE_STEPS = 16        # points per curve segment
SIMPLIFY = 0.001        # tolerances relative to the size of the symbol
MIN_AREA = 0.0001

_COLOUR_SUFFIX = re.compile(
    r"_(?:(?:negativ|positiv)_)?(?:lilla|blaa|brun2?|rosa|oransje|gul|graa|roed|sort)$")


def symbol_key(file_name: str) -> str:
    """``"sefrak---annet-sefrak-bygg_gul.svg"`` -> ``"sefrak_annet_sefrak_bygg"``."""
    stem = _COLOUR_SUFFIX.sub("", Path(file_name).stem)
    return re.sub(r"[^0-9a-z]+", "_", stem.lower()).strip("_")


def _paint(shape, name: str):
    """Hex colour of ``fill`` / ``stroke``, or None when nothing is painted."""
    colour = getattr(shape, name)
    if colour is None or colour.value is None or colour.alpha == 0:
        return None
    if float(shape.values.get(f"{name}-opacity", 1)) == 0:
        return None
    return f"#{colour.red:02x}{colour.green:02x}{colour.blue:02x}"


def _subpaths(shape):
    """The shape as ``[(points, closed)]`` with transforms applied."""
    result, points, closed = [], [], False
    for segment in abs(SVGPath(shape)):
        if isinstance(segment, Move):
            if len(points) > 1:
                result.append((points, closed))
            points, closed = [(segment.end.x, segment.end.y)], False
            continue
        if isinstance(segment, (Line, Close)):
            steps = [1.0]
            closed = closed or isinstance(segment, Close)
        else:
            steps = [i / CURVE_STEPS for i in range(1, CURVE_STEPS + 1)]
        for t in steps:
            p = segment.point(t)
            if not points or math.dist(points[-1], (p.x, p.y)) > 1e-9:
                points.append((p.x, p.y))
    if len(points) > 1:
        result.append((points, closed))
    return result


def _fill_area(subpaths):
    """Even-odd area of the subpaths."""
    area = Polygon()
    for points, _closed in subpaths:
        if len(points) >= 3:
            area = area.symmetric_difference(make_valid(Polygon(points)))
    return area


def _stroke_area(subpaths, width: float):
    """Area covered by a stroke of *width* (butt caps, mitred joins)."""
    parts = []
    for points, closed in subpaths:
        if math.dist(points[0], points[-1]) < 1e-9:
            points, closed = points[:-1], True
        line = LinearRing(points) if closed and len(points) >= 3 else LineString(points)
        parts.append(line.buffer(width / 2, cap_style="flat", join_style="mitre"))
    return unary_union(parts)


def _polygons(geometry):
    if geometry.geom_type == "Polygon":
        return [] if geometry.is_empty else [geometry]
    return [p for g in getattr(geometry, "geoms", []) for p in _polygons(g)]


def convert_svg(source, under: str = None) -> list:
    """Coloured, non-overlapping areas of one SVG.

    Args:
        source: File path or binary file object.
        under: Colour put behind the first shape's holes, or None.

    Returns:
        ``[{"fill": "#rrggbb", "outer": [[x, y], ...], "holes": [...]}]``.
    """
    areas = []          # [colour, geometry] in paint order
    background = None
    for shape in SVG.parse(source, width=20, height=20, reify=False).elements():
        if not isinstance(shape, Shape):
            continue
        fill, stroke = _paint(shape, "fill"), _paint(shape, "stroke")
        if not (fill or stroke):
            continue
        subpaths = _subpaths(shape)
        layers = []
        if fill:
            layers.append((fill, _fill_area(subpaths)))
        if stroke:
            m = shape.transform
            scale = math.sqrt(abs(m.a * m.d - m.b * m.c))
            width = float(shape.values.get("stroke-width", 1)) * scale
            if width > 0:
                layers.append((stroke, _stroke_area(subpaths, width)))
        if not layers:
            continue
        if background is None:
            background = unary_union([geometry for _, geometry in layers])
            if under:
                background = unary_union([Polygon(p.exterior) for p in _polygons(background)])
                areas.append([under, background])
        for colour, geometry in layers:
            geometry = geometry.intersection(background)
            if geometry.is_empty:
                continue
            for area in areas:
                area[1] = area[1].difference(geometry)
            areas.append([colour, geometry])

    if background is None:
        return []
    min_x, min_y, max_x, max_y = background.bounds
    size = max(max_x - min_x, max_y - min_y)

    def ring(coords):
        return [[round((x - min_x) / size, 4), round((max_y - y) / size, 4)]
                for x, y in list(coords)[:-1]]

    paths = []
    for colour, geometry in areas:
        for polygon in _polygons(geometry.simplify(SIMPLIFY * size)):
            if polygon.area < MIN_AREA * size * size:
                continue
            entry = {"fill": colour, "outer": ring(polygon.exterior.coords)}
            holes = [ring(h.coords) for h in polygon.interiors
                     if Polygon(h).area >= MIN_AREA * size * size]
            if holes:
                entry["holes"] = holes
            paths.append(entry)
    return paths


def read_svgs(source: str) -> dict:
    """``{file name: content}`` of a zip (path or bytes) or a folder."""
    if isinstance(source, bytes) or str(source).lower().endswith(".zip"):
        data = io.BytesIO(source) if isinstance(source, bytes) else source
        with zipfile.ZipFile(data) as archive:
            return {Path(n).name: archive.read(n)
                    for n in archive.namelist() if n.lower().endswith(".svg")}
    return {p.name: p.read_bytes() for p in sorted(Path(source).rglob("*.svg"))}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--input", "-i", help="Zip file or folder with SVG files")
    group.add_argument("--download", action="store_true",
                       help="Download the set's package from Geonorge")
    parser.add_argument("--set", choices=sorted(SETS), default="kulturminner")
    parser.add_argument("--output", "-o", help="default: <set>_paths.json")
    args = parser.parse_args()
    chosen = SETS[args.set]
    output = args.output or f"{args.set}_paths.json"

    if args.download:
        with urllib.request.urlopen(chosen["url"], timeout=120) as response:
            source = response.read()
    else:
        source = args.input

    files = {name: content for name, content in read_svgs(source).items()
             if name.endswith(chosen.get("suffix", ".svg"))
             and ("only" not in chosen or symbol_key(name) in chosen["only"])}
    signs, failed = {}, 0
    for name in sorted(set(chosen.get("only", [])) - {symbol_key(n) for n in files}):
        print(f"MISSING {name}", file=sys.stderr)
        failed += 1
    for name, content in sorted(files.items(), key=lambda item: symbol_key(item[0])):
        try:
            paths = convert_svg(io.BytesIO(content), chosen.get("background"))
            if not paths:
                raise ValueError("nothing painted")
            signs[symbol_key(name)] = {"paths": paths}
        except Exception as error:  # report every symbol, not only the first failure
            print(f"FAILED {name}: {error}", file=sys.stderr)
            failed += 1

    document = {"version": "1.0", "schema": f"{args.set}_symboler",
                "source": chosen["url"], "signs": signs}
    Path(output).write_text(json.dumps(document, separators=(",", ":")) + "\n",
                                 encoding="utf-8")
    print(f"{len(signs)} symbol(s) written, {failed} failed -> {output}")
    if failed or not signs:
        sys.exit(1)


if __name__ == "__main__":
    main()
