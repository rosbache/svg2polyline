"""EPS to Colored Polyline JSON Converter

Converts Adobe Illustrator EPS traffic sign files to normalized polyline data
with sRGB color information, using Inkscape for EPS → SVG conversion.

Features:
---------
- Auto-detect Inkscape on Windows
- EPS → SVG via Inkscape 1.x CLI (preserves vector paths + color)
- Recursive SVG tree walk with full style/color inheritance
- Handles inline style='', presentation attributes, and <g> inheritance
- SVG transform accumulation: matrix(), translate(), scale(), rotate()
- Hole detection per colored path (reuses parent _detect_holes logic)
- Global bounding box normalization to 0-1 (Y-up, consistent with character_paths.json)
- One JSON file per sign folder; folder name becomes the "category" key

Output JSON format:
-------------------
{
  "version": "1.0",
  "schema": "skiltsymboler",
  "category": "fareskilt",
  "signs": {
    "100_1": {
      "paths": [
        {
          "fill":   "#ee1c25",   // sRGB hex or null (transparent)
          "stroke": null,
          "outer":  [[0.0, 0.1], ...],   // normalized 0-1, Y-up
          "holes":  [[[0.3, 0.4], ...]]  // omitted when empty
        }
      ]
    }
  }
}

Usage:
------
    python eps_to_sign_converter.py skiltsymboler/fareskilt
    python eps_to_sign_converter.py skiltsymboler/fareskilt --output fareskilt.json
    python eps_to_sign_converter.py skiltsymboler/fareskilt --inkscape-path "C:/Program Files/Inkscape/bin/inkscape.exe"

Author: MULTICONSULT
Date: 2026
"""

import os
import re
import sys
import json
import math
import shutil
import subprocess
import argparse
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import xml.etree.ElementTree as ET

# Import geometry helpers from the sibling SVG converter
from svg_to_polyline_converter import SVGToPolylineConverter


# ---------------------------------------------------------------------------
# CSS named colors (subset covering traffic sign palette + web basics)
# ---------------------------------------------------------------------------
_CSS_COLORS: Dict[str, Optional[str]] = {
    'black':     '#000000',  'white':   '#ffffff',  'red':     '#ff0000',
    'green':     '#008000',  'lime':    '#00ff00',  'blue':    '#0000ff',
    'yellow':    '#ffff00',  'orange':  '#ffa500',  'purple':  '#800080',
    'gray':      '#808080',  'grey':    '#808080',  'silver':  '#c0c0c0',
    'maroon':    '#800000',  'olive':   '#808000',  'navy':    '#000080',
    'teal':      '#008080',  'aqua':    '#00ffff',  'fuchsia': '#ff00ff',
    'none':      None,       'transparent': None,
}

# SVG tags that never contain visible drawing paths (skip subtree)
_SKIP_TAGS = frozenset({
    'defs', 'metadata', 'title', 'desc', 'style', 'script',
    'symbol', 'lineargradient', 'radialgradient', 'pattern',
    'clippath', 'mask', 'filter', 'marker', 'text', 'tspan', 'use',
})

# Affine identity matrix (a, b, c, d, e, f)
_IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


# ===========================================================================
# Phase 1 – Inkscape integration
# ===========================================================================

def find_inkscape() -> str:
    """
    Auto-detect the Inkscape executable.

    Search order:
        1. 'inkscape' / 'inkscape.exe' on PATH
        2. Common Windows install directories under Program Files

    Returns:
        Absolute path to inkscape executable.

    Raises:
        FileNotFoundError: If Inkscape cannot be found.
    """
    for name in ('inkscape', 'inkscape.exe'):
        found = shutil.which(name)
        if found:
            return found

    # Scan common Windows install roots
    for base in (r'C:\Program Files', r'C:\Program Files (x86)'):
        if not os.path.isdir(base):
            continue
        try:
            entries = os.scandir(base)
        except PermissionError:
            continue
        for entry in entries:
            if entry.is_dir() and entry.name.lower().startswith('inkscape'):
                for sub in ('bin', ''):
                    exe = os.path.join(entry.path, sub, 'inkscape.exe')
                    if os.path.isfile(exe):
                        return exe

    raise FileNotFoundError(
        "Inkscape not found. Install from https://inkscape.org/ "
        "or pass --inkscape-path <path>."
    )


def eps_to_svg(eps_path: str, output_svg: str, inkscape_exe: str) -> None:
    """
    Convert an EPS file to SVG using Inkscape 1.x CLI.

    Args:
        eps_path:     Path to the source .eps file.
        output_svg:   Destination .svg path.
        inkscape_exe: Absolute path to the inkscape executable.

    Raises:
        RuntimeError: If Inkscape exits with a non-zero return code.
    """
    cmd = [
        inkscape_exe,
        '--export-type=svg',
        f'--export-filename={output_svg}',
        str(eps_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        raise RuntimeError(
            f"Inkscape failed for '{Path(eps_path).name}':\n"
            f"  stdout: {result.stdout.strip()}\n"
            f"  stderr: {result.stderr.strip()}"
        )


# ===========================================================================
# Phase 2 – Color-aware SVG parser
# ===========================================================================

class SignSVGParser(SVGToPolylineConverter):
    """
    Parses an Inkscape-exported SVG to extract colored sign paths.

    Inherits and reuses from SVGToPolylineConverter (unchanged):
        _parse_path_d()         – tokenize and parse SVG path 'd' attribute
        _flatten_cubic_bezier() – adaptive Bézier tessellation
        _detect_holes()         – winding-order hole detection
        _is_point_in_polygon()  – ray-casting containment test

    Adds:
        parse_sign()              – main entry point; returns colored path list
        _collect_paths()          – recursive SVG tree walk with style inheritance
        _parse_style_attr()       – inline style + presentation attribute parser
        _resolve_color()          – resolve fill/stroke from merged style
        _parse_color()            – normalize any SVG color to '#rrggbb' or None
        _parse_transform_matrix() – parse SVG transform attribute to affine matrix
        _multiply_matrices()      – compose two affine matrices
    """

    def __init__(self, svg_file: str, tolerance: float = 0.01, precision: int = 4):
        super().__init__(svg_file, tolerance, precision)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def parse_sign(self) -> List[Dict]:
        """
        Parse the sign SVG and return a list of colored path dictionaries.

        All paths share ONE global bounding box, so coordinates are normalized
        relative to the full sign extent (consistent with character_paths.json).

        Returns:
            List of dicts:
            {
                'fill':   '#rrggbb' or None,
                'stroke': '#rrggbb' or None,
                'outer':  [[x, y], ...],           # normalized 0-1, Y-up
                'holes':  [[[x, y], ...], ...]     # omitted when empty
            }
        """
        tree = ET.parse(self.svg_file)
        root = tree.getroot()

        # Collect all (subpaths, fill, stroke) with transforms already applied
        raw_paths: List[Tuple[List, Optional[str], Optional[str]]] = []
        self._collect_paths(root, {}, _IDENTITY, raw_paths)

        if not raw_paths:
            return []

        # Compute ONE global bounding box across every path of the sign
        all_pts = [pt for subpaths, _, __ in raw_paths for sp in subpaths for pt in sp]
        if not all_pts:
            return []

        xs = [p[0] for p in all_pts]
        ys = [p[1] for p in all_pts]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        w = max_x - min_x
        h = max_y - min_y

        if w < 1e-10 or h < 1e-10:
            return []

        # Normalize each path's subpaths, then detect holes
        sign_paths = []
        for subpaths, fill, stroke in raw_paths:
            normalized = [
                [
                    (
                        round((x - min_x) / w, self.precision),
                        round(1.0 - (y - min_y) / h, self.precision),  # Y-flip (SVG Y-down → Y-up)
                    )
                    for x, y in sp
                ]
                for sp in subpaths
                if len(sp) >= 3  # discard degenerate sub-paths
            ]
            if not normalized:
                continue

            hole_data = self._detect_holes(normalized)  # inherited from parent
            entry: Dict = {'fill': fill, 'stroke': stroke}
            entry.update(hole_data)
            sign_paths.append(entry)

        return sign_paths

    # ------------------------------------------------------------------
    # Recursive SVG tree walk
    # ------------------------------------------------------------------

    def _collect_paths(
        self,
        element,
        inherited_style: Dict[str, str],
        parent_transform: Tuple,
        result: List,
    ) -> None:
        """
        Recursively walk the SVG element tree.

        Collects tuples of (subpaths, fill_hex, stroke_hex) into `result`.
        Accumulates transforms and inherits style (fill/stroke) from parents.
        """
        # Strip XML namespace prefix, e.g. {http://www.w3.org/2000/svg}path → path
        tag = element.tag.split('}')[-1] if '}' in element.tag else element.tag

        if tag.lower() in _SKIP_TAGS:
            return  # Skip non-drawing subtrees entirely

        # Merge this element's style over the inherited style
        elem_style = self._parse_style_attr(element)
        merged_style = {**inherited_style, **elem_style}

        # Accumulate transform matrix
        current_transform = parent_transform
        t_attr = element.get('transform')
        if t_attr:
            t = self._parse_transform_matrix(t_attr)
            if t is not None:
                current_transform = self._multiply_matrices(parent_transform, t)

        if tag == 'path':
            d_attr = element.get('d', '').strip()
            if d_attr:
                fill   = self._resolve_color(merged_style, 'fill')
                stroke = self._resolve_color(merged_style, 'stroke')

                # Only process paths that are actually visible
                if fill is not None or stroke is not None:
                    subpaths = self._parse_path_d(d_attr)  # inherited from parent

                    # Apply accumulated affine transform to each point
                    if current_transform != _IDENTITY:
                        a, b, c, d, e, f = current_transform
                        subpaths = [
                            [(a * x + c * y + e, b * x + d * y + f) for x, y in sp]
                            for sp in subpaths
                        ]

                    if subpaths:
                        result.append((subpaths, fill, stroke))
            return  # <path> elements have no children to recurse into

        # Recurse into container elements (<svg>, <g>, <a>, <switch>, …)
        for child in element:
            self._collect_paths(child, merged_style, current_transform, result)

    # ------------------------------------------------------------------
    # Style / color helpers
    # ------------------------------------------------------------------

    def _parse_style_attr(self, element) -> Dict[str, str]:
        """
        Build a style dict from an element's presentation attributes and
        inline style='...' attribute. Inline style takes priority.
        """
        style: Dict[str, str] = {}

        # Presentation attributes (lower priority)
        for attr in ('fill', 'stroke', 'fill-opacity', 'stroke-opacity',
                     'opacity', 'display', 'visibility'):
            val = element.get(attr)
            if val is not None:
                style[attr] = val.strip()

        # Inkscape may also lowercase attributes; pick them up
        for attr in ('fill', 'stroke'):
            val = element.get(attr.upper())
            if val is not None:
                style.setdefault(attr, val.strip())

        # Inline style='fill:#red; stroke:none' (higher priority)
        style_str = element.get('style', '')
        if style_str:
            for part in style_str.split(';'):
                part = part.strip()
                if ':' in part:
                    k, v = part.split(':', 1)
                    style[k.strip().lower()] = v.strip()

        return style

    def _resolve_color(self, style: Dict[str, str], prop: str) -> Optional[str]:
        """Return the normalized '#rrggbb' hex for `prop`, or None."""
        val = style.get(prop)
        if val is None:
            return None
        return self._parse_color(val)

    def _parse_color(self, value: str) -> Optional[str]:
        """
        Normalize any SVG color value to lowercase '#rrggbb' hex or None.

        Handles:
            - CSS named colors (subset in _CSS_COLORS)
            - #rrggbb, #rgb
            - #rrrrggggbbbb  (16-bit per channel, used by some Inkscape versions)
            - rgb(r, g, b)  with integers 0-255
            - rgb(r%, g%, b%) with percentages

        Returns None for 'none', 'transparent', url(...), currentColor, etc.
        """
        if not value:
            return None
        v = value.strip().lower()

        # Named colors (includes 'none' → None)
        if v in _CSS_COLORS:
            return _CSS_COLORS[v]

        # #rrggbb
        if re.fullmatch(r'#[0-9a-f]{6}', v):
            return v

        # #rrrrggggbbbb → truncate to #rrggbb  (16-bit color from Inkscape)
        m = re.fullmatch(r'#([0-9a-f]{2})[0-9a-f]{2}([0-9a-f]{2})[0-9a-f]{2}([0-9a-f]{2})[0-9a-f]{2}', v)
        if m:
            return f'#{m.group(1)}{m.group(2)}{m.group(3)}'

        # #rgb → #rrggbb
        m = re.fullmatch(r'#([0-9a-f])([0-9a-f])([0-9a-f])', v)
        if m:
            return f'#{m.group(1) * 2}{m.group(2) * 2}{m.group(3) * 2}'

        # rgb(r, g, b)  integers 0-255
        m = re.fullmatch(r'rgb\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)', v)
        if m:
            r = min(255, int(m.group(1)))
            g = min(255, int(m.group(2)))
            b = min(255, int(m.group(3)))
            return f'#{r:02x}{g:02x}{b:02x}'

        # rgb(r%, g%, b%)  percentages
        m = re.fullmatch(r'rgb\(\s*([\d.]+)%\s*,\s*([\d.]+)%\s*,\s*([\d.]+)%\s*\)', v)
        if m:
            r = min(255, round(float(m.group(1)) * 255 / 100))
            g = min(255, round(float(m.group(2)) * 255 / 100))
            b = min(255, round(float(m.group(3)) * 255 / 100))
            return f'#{r:02x}{g:02x}{b:02x}'

        # url(...), currentColor, inherit, etc. – skip
        return None

    # ------------------------------------------------------------------
    # Transform helpers
    # ------------------------------------------------------------------

    def _parse_transform_matrix(self, transform_str: str) -> Optional[Tuple]:
        """
        Parse an SVG transform attribute into an affine matrix (a,b,c,d,e,f).

        Multiple transforms are composed left-to-right as per the SVG spec:
        e.g. transform="translate(10,5) scale(2)" → T * S

        Returns None when the result equals the identity matrix.
        """
        result = list(_IDENTITY)

        for func, args_str in re.findall(r'([a-z]+)\s*\(([^)]*)\)', transform_str, re.I):
            raw = args_str.strip()
            nums = [float(n) for n in re.split(r'[\s,]+', raw) if n] if raw else []
            t = list(_IDENTITY)

            func = func.lower()
            if func == 'matrix' and len(nums) == 6:
                t = nums[:]
            elif func == 'translate':
                tx = nums[0] if nums else 0.0
                ty = nums[1] if len(nums) > 1 else 0.0
                t = [1.0, 0.0, 0.0, 1.0, tx, ty]
            elif func == 'scale':
                sx = nums[0] if nums else 1.0
                sy = nums[1] if len(nums) > 1 else sx
                t = [sx, 0.0, 0.0, sy, 0.0, 0.0]
            elif func == 'rotate' and nums:
                angle = math.radians(nums[0])
                cos_a, sin_a = math.cos(angle), math.sin(angle)
                if len(nums) == 3:
                    cx, cy = nums[1], nums[2]
                    t = [
                        cos_a, sin_a, -sin_a, cos_a,
                        cx - cx * cos_a + cy * sin_a,
                        cy - cx * sin_a - cy * cos_a,
                    ]
                else:
                    t = [cos_a, sin_a, -sin_a, cos_a, 0.0, 0.0]
            # skewX / skewY are rare; skip them (identity falls through)

            result = list(self._multiply_matrices(tuple(result), tuple(t)))

        if all(abs(result[i] - _IDENTITY[i]) < 1e-10 for i in range(6)):
            return None
        return tuple(result)

    def _multiply_matrices(self, m1: Tuple, m2: Tuple) -> Tuple:
        """
        Compose two SVG affine matrices [a, b, c, d, e, f].

        SVG affine convention:
            x' = a*x + c*y + e
            y' = b*x + d*y + f

        Full 3×3 multiplication (last row [0, 0, 1] implicit):
            [a1 c1 e1]   [a2 c2 e2]
            [b1 d1 f1] × [b2 d2 f2]
            [0  0  1 ]   [0  0  1 ]
        """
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


# ===========================================================================
# Phase 3 – Folder conversion
# ===========================================================================

def convert_eps_file(
    eps_path: Path,
    inkscape_exe: str,
    tmp_dir: Path,
    tolerance: float = 0.01,
    precision: int = 4,
) -> Dict:
    """
    Convert a single EPS file to a sign path dictionary.

    Uses a temporary SVG file (deleted after parsing).

    Returns:
        {'paths': [{fill, stroke, outer, holes?}, ...]}
    """
    eps_path = Path(eps_path)
    tmp_svg = tmp_dir / (eps_path.stem + '.svg')
    try:
        eps_to_svg(str(eps_path), str(tmp_svg), inkscape_exe)
        parser = SignSVGParser(str(tmp_svg), tolerance=tolerance, precision=precision)
        paths = parser.parse_sign()
        return {'paths': paths}
    finally:
        if tmp_svg.exists():
            tmp_svg.unlink()


def convert_folder(
    folder_path,
    inkscape_exe: Optional[str] = None,
    output_path: Optional[str] = None,
    tolerance: float = 0.01,
    precision: int = 4,
) -> Path:
    """
    Convert all EPS files in a folder to a single JSON signs file.

    The output file is named after the folder (e.g. fareskilt/fareskilt.json)
    unless overridden with `output_path`.

    Args:
        folder_path:  Folder containing .eps files (sub-folders are ignored).
        inkscape_exe: Inkscape path (auto-detected if None).
        output_path:  Destination JSON path (default: <folder>/<name>.json).
        tolerance:    Bézier curve tessellation tolerance (0-1 normalized space).
        precision:    Decimal places for coordinates.

    Returns:
        Path of the written JSON file.
    """
    folder_path = Path(folder_path)
    if not folder_path.is_dir():
        raise NotADirectoryError(f"Not a directory: {folder_path}")

    if inkscape_exe is None:
        inkscape_exe = find_inkscape()

    category = folder_path.name
    out = Path(output_path) if output_path else folder_path / f'{category}.json'

    eps_files = sorted(
        (f for f in folder_path.iterdir() if f.suffix.lower() == '.eps'),
        key=lambda f: f.stem,
    )

    if not eps_files:
        print(f"Warning: no .eps files found in {folder_path}")
        return out

    print(f"Converting {len(eps_files)} EPS file(s) from '{category}'")
    print(f"  Inkscape : {inkscape_exe}")
    print(f"  Output   : {out}")
    print()

    signs: Dict[str, Dict] = {}
    with tempfile.TemporaryDirectory(prefix='eps2sign_') as tmp:
        tmp_dir = Path(tmp)
        for i, eps_f in enumerate(eps_files, 1):
            label = f"[{i:>2}/{len(eps_files)}] {eps_f.name}"
            print(f"  {label} ...", end=' ', flush=True)
            try:
                data = convert_eps_file(
                    eps_f, inkscape_exe, tmp_dir, tolerance, precision
                )
                n = len(data['paths'])
                print(f"OK  ({n} path{'s' if n != 1 else ''})")
                signs[eps_f.stem] = data
            except Exception as exc:
                print(f"FAILED  ({exc})")

    output_doc = {
        'version': '1.0',
        'schema': 'skiltsymboler',
        'description': (
            'Traffic sign polyline data '
            '(normalized 0-1 coordinates, Y-up, sRGB colors)'
        ),
        'category': category,
        'signs': signs,
    }

    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, 'w', encoding='utf-8') as fh:
        json.dump(output_doc, fh, indent=2, ensure_ascii=False)

    ok  = len(signs)
    err = len(eps_files) - ok
    print(f"\nDone: {ok} sign(s) written, {err} failed → {out}")
    return out


# ===========================================================================
# Phase 4 – CLI
# ===========================================================================

def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            'Convert EPS traffic sign files to a colored polyline JSON '
            'using Inkscape for EPS → SVG conversion.'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        'folder',
        help='Folder containing .eps sign files (e.g. skiltsymboler/fareskilt)',
    )
    parser.add_argument(
        '--output', '-o',
        default=None,
        metavar='PATH',
        help='Output JSON path (default: <folder>/<folder_name>.json)',
    )
    parser.add_argument(
        '--inkscape-path',
        default=None,
        metavar='PATH',
        help='Path to inkscape executable (auto-detected if omitted)',
    )
    parser.add_argument(
        '--tolerance',
        type=float,
        default=0.01,
        metavar='FLOAT',
        help='Bézier curve tessellation tolerance in normalized 0-1 space (default: 0.01)',
    )
    parser.add_argument(
        '--precision',
        type=int,
        default=4,
        metavar='INT',
        help='Decimal places for coordinates (default: 4)',
    )

    args = parser.parse_args()

    inkscape_exe = args.inkscape_path
    if inkscape_exe is None:
        try:
            inkscape_exe = find_inkscape()
            print(f"Inkscape found: {inkscape_exe}")
        except FileNotFoundError as exc:
            print(f'Error: {exc}', file=sys.stderr)
            sys.exit(1)

    try:
        convert_folder(
            args.folder,
            inkscape_exe=inkscape_exe,
            output_path=args.output,
            tolerance=args.tolerance,
            precision=args.precision,
        )
    except Exception as exc:
        print(f'Error: {exc}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
