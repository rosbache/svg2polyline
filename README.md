# svg2polyline
Convert SVG text to polyline 0-1 normaliced coordinates to be used in ifc labels


## Kulturminne symbols

`svg_symbol_converter.py` converts the Geonorge package "Symbolpakke - Kulturminner"
(Riksantikvaren) to `kulturminner_paths.json`, used by gpkg2ifc. It reads all SVG
shapes and path commands, gives strokes their width and writes non-overlapping
coloured areas with the proportions kept.

    pip install svgelements shapely
    python svg_symbol_converter.py --download
