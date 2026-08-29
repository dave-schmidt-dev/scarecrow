# Scarecrow brand assets

The approved launcher artwork is `scarecrow-app-icon.png`: the textured tan field
hat, wheat sprig, straw collar, and single stake on field green. It is the source
for every iOS and macOS launcher-icon size. `scarecrow-mark.svg` remains the flat
UI mark, while `scarecrow-wordmark.svg` is the editable horizontal lockup.

## Rules

- Keep the wheat sprig on the viewer's right.
- Do not replace the launcher artwork with a simplified geometric redraw.
- The launcher artwork keeps its restrained paper texture; UI marks stay flat.
- Use the mark alone below 96 px; use the horizontal lockup only when its word is
  at least 120 px wide.
- Light: soil ink `#1a1913` on field paper `#f5ede0`.
- Dark: straw `#d2b48c` on field night `#1a1511`.
- Preserve clear space equal to the stake width on all sides.

The Xcode asset catalogs contain generated raster/icon derivatives. Edit these
SVG masters first, then regenerate the derivatives.
