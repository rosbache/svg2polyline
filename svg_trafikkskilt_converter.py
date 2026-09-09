"""SVG Traffic Sign Converter — trafikkskilt/ → trafikkskilt_paths.json

Reads the existing SVG files from the trafikkskilt/ folder hierarchy
(no EPS / Inkscape conversion needed) and produces a single JSON file
containing normalized, colored polyline data for every sign.

Folder layout expected
----------------------
trafikkskilt/
  {outer_folder}/          ← named after the sign code, optionally with a
    {sign_code}/           |  verbose description suffix (e.g.
      {sign_code}.svg      |  "102_2 Farlige svinger den første til venstre")
      {sign_code}.png      ← only the .svg is parsed; other assets ignored
      ...

Output JSON format
------------------
{
  "version": "1.0",
  "schema": "trafikkskilt_paths",
  "description": "Traffic sign polyline data (normalized 0-1, Y-up, sRGB colors)",
  "signs": {
    "102_2": {
      "paths": [
        {
          "fill":   "#ee1c25",          // sRGB hex or null (transparent)
          "stroke": null,
          "outer":  [[0.0, 0.1], ...],  // normalized 0-1, Y-up
          "holes":  [[[0.3, 0.4], ...]] // omitted when empty
        }
      ]
    },
    ...
  }
}

Usage
-----
    python svg_trafikkskilt_converter.py
    python svg_trafikkskilt_converter.py --input trafikkskilt --output trafikkskilt_paths.json
    python svg_trafikkskilt_converter.py --skip-colors "#ffffff,#ffffffff"

Author: MULTICONSULT
Date: 2026
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set

# Reuse the colour-aware SVG parser that already lives in the project
from eps_to_sign_converter import SignSVGParser


# ---------------------------------------------------------------------------
# SVG discovery
# ---------------------------------------------------------------------------

def discover_sign_svgs(root_dir: Path) -> Dict[str, Path]:
    """
    Walk *root_dir* two levels deep and return a mapping of sign_code → SVG path.

    Expected structure::

        root_dir/
          {outer_folder}/      ← may have a verbose name; first word = sign code
            {sign_code}/       ← inner folder; its name IS the sign code
              {sign_code}.svg  ← the file we want

    The sign code is taken from the **inner** folder name, so verbose outer
    names like "102_2 Farlige svinger den første til venstre" are handled
    automatically.

    Returns
    -------
    dict
        ``{sign_code: absolute_svg_path}``  — one entry per discovered SVG.
        If multiple SVGs share the same code (shouldn't happen in practice)
        the last one found wins; a warning is printed.
    """
    found: Dict[str, Path] = {}

    if not root_dir.is_dir():
        raise NotADirectoryError(f"Not a directory: {root_dir}")

    for outer in sorted(root_dir.iterdir()):
        if not outer.is_dir():
            continue

        for inner in sorted(outer.iterdir()):
            if not inner.is_dir():
                continue

            sign_code = inner.name
            svg_file  = inner / f"{sign_code}.svg"

            if not svg_file.is_file():
                # Fallback: pick the first .svg in the inner folder
                svgs = sorted(inner.glob("*.svg"))
                if not svgs:
                    continue
                svg_file = svgs[0]

            if sign_code in found:
                print(
                    f"  Warning: duplicate sign code '{sign_code}' "
                    f"(keeping {found[sign_code]}, ignoring {svg_file})"
                )
                continue

            found[sign_code] = svg_file

    return found


# ---------------------------------------------------------------------------
# Per-sign conversion
# ---------------------------------------------------------------------------

def convert_sign(
    svg_path: Path,
    skip_colors: Set[str],
    tolerance: float = 0.01,
    precision: int = 4,
) -> List[Dict]:
    """
    Parse one sign SVG and return its colored path list.

    Parameters
    ----------
    svg_path:
        Absolute path to the .svg file.
    skip_colors:
        Set of normalised lowercase hex colors to exclude (e.g. ``{'#ffffff'}``).
        Useful for stripping white background rectangles.
    tolerance:
        Bézier curve tessellation tolerance (passed to SignSVGParser).
    precision:
        Decimal places for output coordinates.

    Returns
    -------
    list
        List of path dicts: ``{fill, stroke, outer, holes?}``.
        Paths whose fill *and* stroke both fall in *skip_colors* are removed.
    """
    parser = SignSVGParser(str(svg_path), tolerance=tolerance, precision=precision)
    paths  = parser.parse_sign()

    if not skip_colors:
        return paths

    filtered = []
    for p in paths:
        fill   = p.get("fill")
        stroke = p.get("stroke")
        fill_skipped   = fill   is None or fill   in skip_colors
        stroke_skipped = stroke is None or stroke in skip_colors
        if fill_skipped and stroke_skipped:
            continue  # nothing visible after skipping
        filtered.append(p)

    return filtered


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------

def build_json(
    root_dir: Path,
    skip_colors: Set[str],
    tolerance: float = 0.01,
    precision: int = 4,
) -> Dict:
    """
    Discover all signs under *root_dir*, convert each, and assemble the
    output document.

    Returns
    -------
    dict
        The full JSON document (not yet serialised).
    """
    svg_map = discover_sign_svgs(root_dir)
    total   = len(svg_map)

    if total == 0:
        print("Warning: no sign SVGs found under", root_dir)

    signs: Dict[str, Dict] = {}
    ok_count  = 0
    err_count = 0

    for i, (sign_code, svg_path) in enumerate(sorted(svg_map.items()), 1):
        label = f"[{i:>{len(str(total))}}/{total}] {sign_code}"
        print(f"  {label} ...", end=" ", flush=True)
        try:
            paths = convert_sign(svg_path, skip_colors, tolerance, precision)
            n = len(paths)
            print(f"OK  ({n} path{'s' if n != 1 else ''})")
            signs[sign_code] = {"paths": paths}
            ok_count += 1
        except Exception as exc:
            print(f"FAILED  ({exc})")
            err_count += 1

    doc = {
        "version":     "1.0",
        "schema":      "trafikkskilt_paths",
        "description": (
            "Traffic sign polyline data "
            "(normalized 0-1 coordinates, Y-up, sRGB colors)"
        ),
        "signs": signs,
    }
    return doc, ok_count, err_count


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Convert trafikkskilt/ SVG files to a colored polyline JSON file."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--input", "-i",
        default="trafikkskilt",
        metavar="DIR",
        help="Root folder containing sign sub-folders (default: ./trafikkskilt)",
    )
    parser.add_argument(
        "--output", "-o",
        default="trafikkskilt_paths.json",
        metavar="PATH",
        help="Output JSON path (default: ./trafikkskilt_paths.json)",
    )
    parser.add_argument(
        "--skip-colors",
        default="#ffffff",
        metavar="HEX[,HEX...]",
        help=(
            "Comma-separated list of fill/stroke colors to exclude "
            "(default: #ffffff to strip white backgrounds)"
        ),
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=0.01,
        metavar="FLOAT",
        help="Bézier curve tessellation tolerance in 0-1 space (default: 0.01)",
    )
    parser.add_argument(
        "--precision",
        type=int,
        default=4,
        metavar="INT",
        help="Decimal places for output coordinates (default: 4)",
    )

    args = parser.parse_args()

    root_dir  = Path(args.input).resolve()
    out_path  = Path(args.output).resolve()
    skip_colors: Set[str] = {
        c.strip().lower()
        for c in args.skip_colors.split(",")
        if c.strip()
    }

    print(f"Input  : {root_dir}")
    print(f"Output : {out_path}")
    print(f"Skip   : {', '.join(sorted(skip_colors)) or '(none)'}")
    print()

    doc, ok_count, err_count = build_json(
        root_dir,
        skip_colors,
        tolerance=args.tolerance,
        precision=args.precision,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2, ensure_ascii=False)

    print()
    print(f"Done: {ok_count} sign(s) written, {err_count} failed -> {out_path}")
    if err_count:
        sys.exit(1)


if __name__ == "__main__":
    main()
