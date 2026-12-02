# 3D Toolpath Viewer

The File Library viewer performs interactive toolpath inspection entirely in
the browser. It supports uploaded G-code and G-code embedded in compatible 3MF
archives.

## Capabilities

- Solid extrusion preview for normal-size models: every extrusion is drawn as a lit bead sized from
  the slicer's `LINE_WIDTH` and `LAYER_HEIGHT` comments, so prints read the way
  they do in OrcaSlicer's preview
- OrcaSlicer-style feature colours (outer/inner wall, infill, top/bottom
  surface, bridge, support, ironing, and more) with a legend to show or hide
  each feature
- Layer slider showing the print up to any layer, with the current Z height
- Printer bed and grid for scale, plus **Reset view** and **Top** buttons
- Left-drag rotation, right-drag (or Shift-drag) panning, wheel or pinch zoom,
  double-click to reset
- Arc approximation (G2/G3), including closed full circles, with a 0.01 mm
  chord target and a 64-segment limit per arc
- No external rendering service or printer plugin

## Performance Notes

The server parses each file once and sends the viewer a compact binary
toolpath (`GET /api/library/files/<id>/toolpath?format=bin`), cached in memory
for recently viewed files; the JSON form without `format=bin` remains
available. The browser draws extrusions with GPU instancing and only redraws
when the view changes. The parser streams the entire G-code, including the final
layer, for both plain files and compatible 3MF archives. Thumbnail byte limits do
not apply to the interactive viewer.

Above 1.5 million extrusion segments, the viewer switches to lightweight coloured
lines instead of solid beads. Every extrusion segment and layer is retained;
feature visibility, layer selection and camera controls continue to work. A
message explains the lighter appearance. The server limits the preview cache to
128 MiB and six entries; a preview larger than that is served without caching.
This avoids retaining several large previews indefinitely.

The toolpath viewer's 3D controls are separate from the printer-camera
rotation control described in [Printers and OrcaSlicer](printers-and-orcaslicer.md#camera-feeds).
