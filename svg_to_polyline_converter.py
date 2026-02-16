"""
SVG to Polyline Converter for IFC Character Generation

This module converts SVG path data to normalized polyline coordinates suitable for
IFC character extrusion. It processes SVG files from the svgtextlib/ folder and
outputs Python dictionaries matching the solid_text_plate.py CHAR_PATHS format.

Features:
---------
- Parse SVG path 'd' attributes (m, c, h, v, z commands)
- Apply viewBox scaling and transform matrices
- Flatten Bézier curves to polylines (adaptive tessellation)
- Normalize coordinates to 0-1 range
- Flip Y-axis (SVG Y-down → IFC Y-up)
- Detect holes using winding order (shoelace algorithm)
- Output format: {'outer': [...], 'holes': [[...]]}

Coordinate System Transformation:
----------------------------------
SVG (Y-down) → Normalized 0-1 (Y-up) → IFC Scaled (runtime)
Example: (35, 61) to (69, 97.4) → (0, 0) to (1, 1)

Usage:
------
    converter = SVGToPolylineConverter('svgtextlib/A.svg')
    char_data = converter.convert()
    # Output: {'outer': [(0.0, 0.0), ...], 'holes': [...]}

Author: MULTICONSULT
Date: 2025
"""

import xml.etree.ElementTree as ET
import re
import math
import json
import os
from glob import glob
from pathlib import Path
from typing import List, Tuple, Dict, Optional


class SVGToPolylineConverter:
    """
    Converts SVG path data to normalized polylines for IFC character extrusion.
    
    Attributes:
        svg_file (str): Path to SVG file
        tolerance (float): Maximum distance for Bézier curve tessellation (normalized units)
        precision (int): Number of decimal places for coordinate rounding
    """
    
    def __init__(self, svg_file: str, tolerance: float = 0.01, precision: int = 4):
        """
        Initialize converter.
        
        Args:
            svg_file: Path to SVG file
            tolerance: Tessellation tolerance for Bézier curves (0.01 = 1% of normalized space)
            precision: Decimal places for coordinate rounding
        """
        self.svg_file = svg_file
        self.tolerance = tolerance
        self.precision = precision
        self.current_pos = (0.0, 0.0)  # Current pen position during path parsing
        
    def convert(self) -> Dict[str, any]:
        """
        Main conversion pipeline.
        
        Returns:
            Dictionary with 'outer' (list of tuples) and optional 'holes' (list of lists)
        """
        # Step 1: Parse SVG and extract path data
        path_d, viewbox, transform = self._parse_svg()
        
        # Step 2: Parse path commands to absolute coordinates
        subpaths = self._parse_path_d(path_d)
        
        # Step 3: Apply SVG transforms
        subpaths = self._apply_transforms(subpaths, viewbox, transform)
        
        # Step 4: Normalize to 0-1 range and flip Y-axis
        subpaths = self._normalize_and_flip_y(subpaths)
        
        # Step 5: Detect holes using winding order
        result = self._detect_holes(subpaths)
        
        return result
    
    def _parse_svg(self) -> Tuple[str, Tuple[float, float, float, float], Optional[Tuple[float, float]]]:
        """
        Parse SVG file and extract path 'd' attribute, viewBox, and transform.
        
        Returns:
            Tuple of (path_d_string, viewbox_tuple, transform_translate_tuple)
        """
        tree = ET.parse(self.svg_file)
        root = tree.getroot()
        
        # Extract viewBox (format: "minX minY width height")
        viewbox_str = root.get('viewBox', '0 0 100 100')
        viewbox = tuple(map(float, viewbox_str.split()))
        
        # Find path element (usually in <g> group)
        ns = {'svg': 'http://www.w3.org/2000/svg'}
        path_elem = root.find('.//svg:path', ns)
        if path_elem is None:
            path_elem = root.find('.//path')  # Try without namespace
        
        if path_elem is None:
            raise ValueError(f"No <path> element found in {self.svg_file}")
        
        path_d = path_elem.get('d', '')
        
        # Extract transform from parent <g> element (e.g., "translate(-35 -61)")
        g_elem = root.find('.//svg:g', ns)
        if g_elem is None:
            g_elem = root.find('.//g')
        
        transform = None
        if g_elem is not None:
            transform_str = g_elem.get('transform', '')
            # Parse translate(x y) pattern
            match = re.search(r'translate\s*\(\s*([-\d.]+)\s+[,\s]*([-\d.]+)\s*\)', transform_str)
            if match:
                transform = (float(match.group(1)), float(match.group(2)))
        
        return path_d, viewbox, transform
    
    def _parse_path_d(self, path_d: str) -> List[List[Tuple[float, float]]]:
        """
        Parse SVG path 'd' attribute into subpaths (separate closed paths).
        
        Handles commands: M/m (moveto), C/c (cubic bezier), H/h (horizontal line),
        V/v (vertical line), Z/z (closepath).
        
        Args:
            path_d: SVG path 'd' attribute string
            
        Returns:
            List of subpaths, each subpath is a list of (x, y) tuples
        """
        subpaths = []
        current_subpath = []
        self.current_pos = (0.0, 0.0)
        subpath_start = (0.0, 0.0)
        
        # Tokenize path data (commands + numbers)
        tokens = re.findall(r'[MmCcHhVvLlZz]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?', path_d)
        
        i = 0
        while i < len(tokens):
            cmd = tokens[i]
            i += 1
            
            if cmd in 'Mm':  # Moveto
                x = float(tokens[i])
                y = float(tokens[i + 1])
                i += 2
                
                if cmd == 'm':  # Relative
                    x += self.current_pos[0]
                    y += self.current_pos[1]
                
                # Start new subpath (close previous if exists)
                if current_subpath:
                    # Auto-close if not already closed
                    if current_subpath[-1] != subpath_start:
                        current_subpath.append(subpath_start)
                    subpaths.append(current_subpath)
                current_subpath = [(x, y)]
                self.current_pos = (x, y)
                subpath_start = (x, y)
                
            elif cmd in 'Cc':  # Cubic Bézier curve
                # SVG allows implicit command repetition: c x1 y1 x2 y2 x y x1' y1' ...
                # Process all coordinate sets until we hit another command
                while i < len(tokens) and tokens[i] not in 'MmCcHhVvLlZz':
                    # Extract control points and end point
                    x1 = float(tokens[i])
                    y1 = float(tokens[i + 1])
                    x2 = float(tokens[i + 2])
                    y2 = float(tokens[i + 3])
                    x = float(tokens[i + 4])
                    y = float(tokens[i + 5])
                    i += 6
                    
                    if cmd == 'c':  # Relative
                        x1 += self.current_pos[0]
                        y1 += self.current_pos[1]
                        x2 += self.current_pos[0]
                        y2 += self.current_pos[1]
                        x += self.current_pos[0]
                        y += self.current_pos[1]
                    
                    # Flatten cubic Bézier to polyline
                    bezier_points = self._flatten_cubic_bezier(
                        self.current_pos, (x1, y1), (x2, y2), (x, y)
                    )
                    current_subpath.extend(bezier_points[1:])  # Skip first (already in path)
                    self.current_pos = (x, y)
                
            elif cmd in 'Hh':  # Horizontal line
                # SVG allows implicit command repetition: h x1 x2 x3 ...
                while i < len(tokens) and tokens[i] not in 'MmCcHhVvLlZz':
                    x = float(tokens[i])
                    i += 1
                    
                    if cmd == 'h':  # Relative
                        x += self.current_pos[0]
                    
                    y = self.current_pos[1]
                    current_subpath.append((x, y))
                    self.current_pos = (x, y)
                
            elif cmd in 'Vv':  # Vertical line
                # SVG allows implicit command repetition: v y1 y2 y3 ...
                while i < len(tokens) and tokens[i] not in 'MmCcHhVvLlZz':
                    y = float(tokens[i])
                    i += 1
                    
                    if cmd == 'v':  # Relative
                        y += self.current_pos[1]
                    
                    x = self.current_pos[0]
                    current_subpath.append((x, y))
                    self.current_pos = (x, y)
                
            elif cmd in 'Ll':  # Line to
                # SVG allows implicit command repetition: l x1 y1 x2 y2 ...
                while i < len(tokens) and tokens[i] not in 'MmCcHhVvLlZz':
                    x = float(tokens[i])
                    y = float(tokens[i + 1])
                    i += 2
                    
                    if cmd == 'l':  # Relative
                        x += self.current_pos[0]
                        y += self.current_pos[1]
                    
                    current_subpath.append((x, y))
                    self.current_pos = (x, y)
                
            elif cmd in 'Zz':  # Close path
                if current_subpath and current_subpath[-1] != subpath_start:
                    current_subpath.append(subpath_start)
                self.current_pos = subpath_start
        
        # Add final subpath
        if current_subpath:
            subpaths.append(current_subpath)
        
        return subpaths
    
    def _flatten_cubic_bezier(self, p0: Tuple[float, float], p1: Tuple[float, float],
                              p2: Tuple[float, float], p3: Tuple[float, float],
                              depth: int = 0, max_depth: int = 10) -> List[Tuple[float, float]]:
        """
        Flatten cubic Bézier curve to polyline using adaptive subdivision.
        
        Uses de Casteljau's algorithm for subdivision and flatness test.
        
        Args:
            p0: Start point
            p1: First control point
            p2: Second control point
            p3: End point
            depth: Current recursion depth
            max_depth: Maximum recursion depth
            
        Returns:
            List of points approximating the curve
        """
        # Flatness test: check if control points are close to line p0-p3
        def point_line_distance(point, line_start, line_end):
            """Calculate perpendicular distance from point to line."""
            x0, y0 = point
            x1, y1 = line_start
            x2, y2 = line_end
            
            dx = x2 - x1
            dy = y2 - y1
            line_len = math.sqrt(dx*dx + dy*dy)
            
            if line_len < 1e-10:
                return math.sqrt((x0 - x1)**2 + (y0 - y1)**2)
            
            # Project point onto line
            t = max(0, min(1, ((x0 - x1) * dx + (y0 - y1) * dy) / (line_len ** 2)))
            proj_x = x1 + t * dx
            proj_y = y1 + t * dy
            
            return math.sqrt((x0 - proj_x)**2 + (y0 - proj_y)**2)
        
        d1 = point_line_distance(p1, p0, p3)
        d2 = point_line_distance(p2, p0, p3)
        
        # Use absolute tolerance scaled by curve span
        span = math.sqrt((p3[0] - p0[0])**2 + (p3[1] - p0[1])**2)
        tolerance_abs = self.tolerance * max(span, 1.0)  # At least use self.tolerance
        
        if (d1 + d2 < tolerance_abs) or depth >= max_depth:
            return [p0, p3]
        
        # Subdivide using de Casteljau's algorithm
        # First level
        p01 = ((p0[0] + p1[0]) / 2, (p0[1] + p1[1]) / 2)
        p12 = ((p1[0] + p2[0]) / 2, (p1[1] + p2[1]) / 2)
        p23 = ((p2[0] + p3[0]) / 2, (p2[1] + p3[1]) / 2)
        
        # Second level
        p012 = ((p01[0] + p12[0]) / 2, (p01[1] + p12[1]) / 2)
        p123 = ((p12[0] + p23[0]) / 2, (p12[1] + p23[1]) / 2)
        
        # Third level (midpoint)
        p0123 = ((p012[0] + p123[0]) / 2, (p012[1] + p123[1]) / 2)
        
        # Recursively subdivide
        left = self._flatten_cubic_bezier(p0, p01, p012, p0123, depth + 1, max_depth)
        right = self._flatten_cubic_bezier(p0123, p123, p23, p3, depth + 1, max_depth)
        
        return left + right[1:]  # Merge, avoiding duplicate midpoint
    
    def _apply_transforms(self, subpaths: List[List[Tuple[float, float]]],
                         viewbox: Tuple[float, float, float, float],
                         transform: Optional[Tuple[float, float]]) -> List[List[Tuple[float, float]]]:
        """
        Apply SVG viewBox and transform matrix to coordinates.
        
        Args:
            subpaths: List of subpaths with raw SVG coordinates
            viewbox: ViewBox tuple (minX, minY, width, height)
            transform: Translate tuple (tx, ty) or None
            
        Returns:
            Transformed subpaths
        """
        # Apply translate transform if present
        if transform:
            tx, ty = transform
            subpaths = [
                [(x + tx, y + ty) for x, y in subpath]
                for subpath in subpaths
            ]
        
        return subpaths
    
    def _normalize_and_flip_y(self, subpaths: List[List[Tuple[float, float]]]) -> List[List[Tuple[float, float]]]:
        """
        Normalize coordinates to 0-1 range and flip Y-axis (SVG Y-down → IFC Y-up).
        
        Args:
            subpaths: Subpaths with absolute SVG coordinates
            
        Returns:
            Normalized subpaths with Y-up orientation
        """
        # Compute bounding box across all subpaths
        all_points = [pt for subpath in subpaths for pt in subpath]
        
        if not all_points:
            return subpaths
        
        xs = [x for x, y in all_points]
        ys = [y for x, y in all_points]
        
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        
        width = max_x - min_x
        height = max_y - min_y
        
        # Avoid division by zero
        if width < 1e-10 or height < 1e-10:
            return subpaths
        
        # Normalize and flip Y
        normalized_subpaths = []
        for subpath in subpaths:
            normalized = [
                (
                    round((x - min_x) / width, self.precision),
                    round(1.0 - (y - min_y) / height, self.precision)  # Y-flip
                )
                for x, y in subpath
            ]
            normalized_subpaths.append(normalized)
        
        return normalized_subpaths
    
    def _detect_holes(self, subpaths: List[List[Tuple[float, float]]]) -> Dict[str, any]:
        """
        Detect holes using winding order (shoelace algorithm) and containment tests.
        
        FALLBACK: If only one subpath exists, attempts to split it into outer/holes
        by detecting winding order reversals (for single-path SVG designs).
        
        Outer boundary = largest area with CCW winding (in Y-up system)
        Holes = smaller paths with CW winding contained in outer boundary
        
        Args:
            subpaths: Normalized subpaths
            
        Returns:
            Dictionary with 'outer' and optional 'holes' keys
        """
        if not subpaths:
            return {'outer': []}
        
        # NOTE: Fallback single-path splitting disabled as it's too error-prone
        # for typical font SVG exports. If you have SVG fonts that draw outer+hole
        # in one continuous path, re-export them with separate subpaths instead.
        # The split logic was incorrectly fragmenting valid single-loop characters
        # like C, G, J into hundreds of tiny loops.
        
        # Calculate signed area for each subpath (shoelace formula)
        def signed_area(path):
            """Calculate signed area. Positive = CCW, Negative = CW (in Y-up system)."""
            area = 0.0
            n = len(path)
            for i in range(n - 1):
                x1, y1 = path[i]
                x2, y2 = path[i + 1]
                area += x1 * y2 - x2 * y1
            return area / 2.0
        
        # Calculate areas and sort by absolute area (largest first)
        subpath_data = []
        for subpath in subpaths:
            area = signed_area(subpath)
            subpath_data.append({
                'path': subpath,
                'area': area,
                'abs_area': abs(area),
                'is_ccw': area > 0
            })
        
        subpath_data.sort(key=lambda x: x['abs_area'], reverse=True)
        
        # Largest path is outer boundary
        outer_data = subpath_data[0]
        outer_path = outer_data['path']
        
        # Ensure outer path is CCW (if not, reverse it)
        if not outer_data['is_ccw']:
            outer_path = list(reversed(outer_path))
        
        # Check remaining paths for holes
        # Strategy: Require BOTH opposite winding AND containment
        # - Holes must have opposite winding order from outer (CW vs CCW)
        # - AND the hole's centroid must be inside the outer boundary
        holes = []
        for data in subpath_data[1:]:
            hole_path = data['path']
            
            # Calculate centroid for robust containment test
            centroid_x = sum(x for x, y in hole_path) / len(hole_path)
            centroid_y = sum(y for x, y in hole_path) / len(hole_path)
            centroid = (centroid_x, centroid_y)
            
            # Check winding order: holes should have opposite winding from outer
            has_opposite_winding = (outer_data['is_ccw'] != data['is_ccw'])
            
            # Check containment using centroid
            is_contained = self._is_point_in_polygon(centroid, outer_path)
            
            # Require BOTH conditions for a proper hole
            if has_opposite_winding and is_contained:
                # Ensure hole is CW (if not, reverse it)
                if data['is_ccw']:
                    hole_path = list(reversed(hole_path))
                holes.append(hole_path)
        
        result = {'outer': outer_path}
        if holes:
            result['holes'] = holes
        
        return result
    
    def _is_point_in_polygon(self, point: Tuple[float, float], polygon: List[Tuple[float, float]]) -> bool:
        """
        Ray casting algorithm to test if point is inside polygon.
        
        Args:
            point: Test point (x, y)
            polygon: Polygon vertices
            
        Returns:
            True if point is inside polygon
        """
        x, y = point
        n = len(polygon)
        inside = False
        
        p1x, p1y = polygon[0]
        for i in range(1, n + 1):
            p2x, p2y = polygon[i % n]
            if y > min(p1y, p2y):
                if y <= max(p1y, p2y):
                    if x <= max(p1x, p2x):
                        if p1y != p2y:
                            xinters = (y - p1y) * (p2x - p1x) / (p2y - p1y) + p1x
                        if p1x == p2x or x <= xinters:
                            inside = not inside
            p1x, p1y = p2x, p2y
        
        return inside
    
    def _split_single_path_into_loops(self, path: List[Tuple[float, float]]) -> Optional[List[List[Tuple[float, float]]]]:
        """
        FALLBACK HOLE DETECTION: Split a single continuous path into separate loops
        by detecting where the path returns to a previous point (closing a loop).
        
        This handles SVG paths where outer and inner contours are drawn in one
        continuous path (common in font exports). Works by finding "loop closure"
        points where the path returns close to an earlier point.
        
        Args:
            path: Single path with potentially multiple loops
            
        Returns:
            List of separate loop paths, or None if no loops detected
            
        Example:
            Input: Outer CCW → move to hole start → Hole CW → back to outer
            Output: [outer_loop, hole_loop]
        """
        if len(path) < 6:  # Need at least 2 triangles to have outer + hole
            return None
        
        loops = []
        current_loop = [path[0]]
        
        # Tolerance for detecting when path returns to a point (in normalized 0-1 space)
        CLOSURE_TOLERANCE = 0.02  # 2% of normalized space
        
        for i in range(1, len(path)):
            pt = path[i]
            current_loop.append(pt)
            
            # Check if this point is close to any previous point in current loop
            # (excluding the immediately previous point)
            for j in range(len(current_loop) - 2):
                prev_pt = current_loop[j]
                dist = math.sqrt((pt[0] - prev_pt[0])**2 + (pt[1] - prev_pt[1])**2)
                
                if dist < CLOSURE_TOLERANCE:
                    # Found a loop closure - extract the loop
                    loop = current_loop[j:i+1]  # From closure start to current point
                    
                    # Only accept loops with at least 3 points
                    if len(loop) >= 3:
                        loops.append(loop)
                    
                    # Start new loop from current point
                    current_loop = [pt]
                    break
        
        # Add remaining points as final loop
        if len(current_loop) >= 3:
            loops.append(current_loop)
        
        # Only return if we found multiple loops (outer + holes)
        if len(loops) > 1:
            return loops
        
        return None


# ============================================================================
# UTILITY FUNCTIONS
# ============================================================================

def convert_svg_file(svg_file: str, tolerance: float = 0.005, precision: int = 4) -> Dict[str, any]:
    """
    Convenience function to convert a single SVG file.
    
    Args:
        svg_file: Path to SVG file
        tolerance: Bézier curve tessellation tolerance (default 0.005 = 0.5% of normalized space)
        precision: Decimal places for rounding (default 4)
        
    Returns:
        Character data dictionary: {'outer': [...], 'holes': [...]}
        
    Example:
        >>> char_data = convert_svg_file('svgtextlib/A.svg')
        >>> print(f"Outer path: {len(char_data['outer'])} points")
        >>> print(f"Holes: {len(char_data.get('holes', []))} hole(s)")
    """
    converter = SVGToPolylineConverter(svg_file, tolerance, precision)
    return converter.convert()


def convert_multiple_svg_files(svg_files: Dict[str, str], **kwargs) -> Dict[str, Dict[str, any]]:
    """
    Convert multiple SVG files to character data.
    
    Args:
        svg_files: Dictionary mapping character names to SVG file paths
                   Example: {'A': 'svgtextlib/A.svg', 'B': 'svgtextlib/B.svg'}
        **kwargs: Additional arguments passed to SVGToPolylineConverter
        
    Returns:
        Dictionary mapping character names to character data
        
    Example:
        >>> files = {'A': 'svgtextlib/A.svg', 'B': 'svgtextlib/B.svg'}
        >>> all_chars = convert_multiple_svg_files(files)
        >>> print(f"Converted {len(all_chars)} characters")
    """
    results = {}
    for char_name, svg_file in svg_files.items():
        print(f"Converting {char_name} from {svg_file}...")
        try:
            char_data = convert_svg_file(svg_file, **kwargs)
            results[char_name] = char_data
            
            # Print stats
            outer_pts = len(char_data['outer'])
            holes = char_data.get('holes', [])
            hole_count = len(holes)
            hole_pts = sum(len(h) for h in holes) if holes else 0
            print(f"  ✓ Outer: {outer_pts} points, Holes: {hole_count} ({hole_pts} points total)")
            
        except Exception as e:
            print(f"  ✗ Error: {e}")
            results[char_name] = None
    
    return results


def convert_folder(folder_path: str, **kwargs) -> Dict[str, Dict[str, any]]:
    """
    Auto-discover and convert all SVG files in a folder.
    
    Args:
        folder_path: Path to folder containing SVG files
        **kwargs: Additional arguments passed to SVGToPolylineConverter
        
    Returns:
        Dictionary mapping character names to character data
        
    Example:
        >>> char_data = convert_folder('svgtextlib/', tolerance=0.005)
        >>> print(f"Converted {len(char_data)} characters")
    """
    # Find all SVG files in folder
    svg_pattern = os.path.join(folder_path, '*.svg')
    svg_files_list = glob(svg_pattern)
    
    if not svg_files_list:
        print(f"Warning: No SVG files found in {folder_path}")
        return {}
    
    # Build dictionary mapping character names to file paths
    # Character name = filename without extension
    svg_files = {}
    for svg_path in svg_files_list:
        char_name = Path(svg_path).stem  # Filename without .svg extension
        svg_files[char_name] = svg_path
    
    print(f"Found {len(svg_files)} SVG file(s) in {folder_path}")
    
    # Convert using existing function
    return convert_multiple_svg_files(svg_files, **kwargs)


def export_to_json(char_data: Dict[str, Dict[str, any]], output_file: str, 
                   indent: int = 2, validate: bool = True) -> None:
    """
    Export character data to JSON file with schema validation.
    
    JSON Schema:
        {
            "version": "1.0",
            "schema": "ifcRoadTools_character_paths",
            "description": "Character polyline data for IFC text extrusion",
            "characters": {
                "<char_name>": {
                    "outer": [[x, y], ...],
                    "holes": [[[x, y], ...], ...]  // Optional
                }
            }
        }
    
    Args:
        char_data: Dictionary mapping character names to character data
        output_file: Output JSON file path
        indent: JSON indentation spaces (default 2)
        validate: Perform schema validation before export (default True)
        
    Raises:
        ValueError: If validation fails
        
    Example:
        >>> char_data = convert_folder('svgtextlib/')
        >>> export_to_json(char_data, 'testdata/character_paths.json')
    """
    # Validate schema if requested
    if validate:
        for char_name, data in char_data.items():
            if data is None:
                raise ValueError(f"Character '{char_name}' has None data (conversion failed)")
            
            if 'outer' not in data:
                raise ValueError(f"Character '{char_name}' missing required 'outer' key")
            
            if not isinstance(data['outer'], list):
                raise ValueError(f"Character '{char_name}' 'outer' must be a list")
            
            if len(data['outer']) < 3:
                raise ValueError(f"Character '{char_name}' 'outer' must have at least 3 points")
            
            # Validate holes if present
            if 'holes' in data:
                if not isinstance(data['holes'], list):
                    raise ValueError(f"Character '{char_name}' 'holes' must be a list")
                
                for idx, hole in enumerate(data['holes']):
                    if not isinstance(hole, list):
                        raise ValueError(f"Character '{char_name}' hole {idx} must be a list")
                    if len(hole) < 3:
                        raise ValueError(f"Character '{char_name}' hole {idx} must have at least 3 points")
    
    # Build JSON structure with schema metadata
    json_output = {
        "version": "1.0",
        "schema": "ifcRoadTools_character_paths",
        "description": "Character polyline data for IFC text extrusion (normalized 0-1 coordinates, Y-up)",
        "characters": char_data
    }
    
    # Ensure output directory exists
    output_dir = os.path.dirname(output_file)
    if output_dir and not os.path.exists(output_dir):
        os.makedirs(output_dir)
    
    # Write JSON file
    with open(output_file, 'w', encoding='utf-8') as f:
        json.dump(json_output, f, indent=indent)
    
    print(f"\n✓ Exported {len(char_data)} character(s) to {output_file}")


# ============================================================================
# MAIN FUNCTION FOR TESTING
# ============================================================================

# ============================================================================
# USER CONFIGURABLE PARAMETERS
# ============================================================================

if __name__ == "__main__":
    """
    Convert all SVG files in folder to JSON polyline data.
    
    This script auto-discovers all .svg files in the specified folder,
    converts them to normalized polylines (0-1 coordinates, Y-up),
    and exports the results to a JSON file with schema validation.
    """
    
    # Input/Output paths
    SVG_FOLDER = 'svgtextlib/'              # Folder containing SVG character files
    JSON_OUTPUT = 'testdata/character_paths.json'  # Output JSON file
    
    # Conversion parameters
    TOLERANCE = 0.005       # Bézier curve tessellation tolerance (0.005 = 0.5% of normalized space)
    PRECISION = 4           # Decimal places for coordinate rounding
    
    # JSON export options
    JSON_INDENT = 2         # JSON indentation spaces (2 = readable, 0 = compact)
    VALIDATE_SCHEMA = True  # Perform schema validation before export
    
    # ========================================================================
    # CONVERSION PROCESS
    # ========================================================================
    
    print("="*60)
    print("SVG TO POLYLINE CONVERTER - FOLDER AUTO-DISCOVERY")
    print("="*60)
    print(f"\nInput folder: {SVG_FOLDER}")
    print(f"Output file: {JSON_OUTPUT}")
    print(f"Tolerance: {TOLERANCE}, Precision: {PRECISION} decimal places")
    
    # Step 1: Auto-discover and convert all SVG files in folder
    print("\n" + "="*60)
    print("STEP 1: AUTO-DISCOVER SVG FILES")
    print("="*60)
    
    char_data = convert_folder(
        SVG_FOLDER,
        tolerance=TOLERANCE,
        precision=PRECISION
    )
    
    if not char_data:
        print("\n❌ No characters converted. Exiting.")
        exit(1)
    
    # Step 2: Print conversion results
    print("\n" + "="*60)
    print("STEP 2: CONVERSION RESULTS")
    print("="*60)
    
    successful = [name for name, data in char_data.items() if data is not None]
    failed = [name for name, data in char_data.items() if data is None]
    
    print(f"\nSuccessful: {len(successful)} character(s)")
    print(f"Failed: {len(failed)} character(s)")
    
    for char_name in sorted(successful):
        data = char_data[char_name]
        outer_pts = len(data['outer'])
        holes = data.get('holes', [])
        hole_count = len(holes)
        hole_pts = sum(len(h) for h in holes) if holes else 0
        
        print(f"  {char_name}: {outer_pts} outer points, {hole_count} hole(s) ({hole_pts} hole points)")
    
    if failed:
        print("\nFailed conversions:")
        for char_name in sorted(failed):
            print(f"  {char_name}: CONVERSION FAILED")
        
        # Remove failed entries
        char_data = {k: v for k, v in char_data.items() if v is not None}
    
    # Step 3: Export to JSON
    print("\n" + "="*60)
    print("STEP 3: EXPORT TO JSON")
    print("="*60)
    
    try:
        export_to_json(
            char_data,
            JSON_OUTPUT,
            indent=JSON_INDENT,
            validate=VALIDATE_SCHEMA
        )
        
        # Print file size
        file_size = os.path.getsize(JSON_OUTPUT)
        print(f"File size: {file_size:,} bytes ({file_size/1024:.1f} KB)")
        
    except ValueError as e:
        print(f"\n❌ Schema validation failed: {e}")
        exit(1)
    except Exception as e:
        print(f"\n❌ Export failed: {e}")
        exit(1)
    
    # Step 4: Summary
    print("\n" + "="*60)
    print("SUMMARY")
    print("="*60)
    print(f"\n✓ Converted {len(char_data)} character(s) from {SVG_FOLDER}")
    print(f"✓ Exported to {JSON_OUTPUT}")
    print(f"\nCharacters: {', '.join(sorted(char_data.keys()))}")
    print("\nNext step: Run test_svg_characters_to_ifc.py to generate IFC file")
