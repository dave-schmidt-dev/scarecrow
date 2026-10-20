# Scarecrow motifs: incorporation guide for the 2026-10-12 approved designs

Status: approved by the owner on 2026-10-12; nothing is integrated into the app yet. The package
holds the nine approved Scarecrow motifs as flattened SVGs (`assets/`), black-ink templates,
contact-strip frames (`frames/`), the contract (`approved.json`) and the pixel-match report
(`verify.json`). The earlier Due Good and Argus approvals (2026-10-11) are unchanged and outside this package.

The source of truth is [approved.json](approved.json); this guide only says where and how to
incorporate it. Approval came from a design comparison gallery outside this repo. The native
app is dark-only (`native/ScarecrowShared/ScarecrowDesign.swift:210`); every element here has a
single dark surface, `colors[].light` is null, and only `-dark` assets ship. Do not synthesize
a light variant.

## Approved elements

| id | title | approved option (ownerSelection) | kind | sizes (px) | multicolor | primary asset |
|----|-------|----------------------------------|------|-----------|------------|---------------|
| `loading-wheat-growth` | Loading: wheat growth, offshoots grow one at a time on a fixed stalk | wheat-growth: offshoots grow one at a time on a fixed stalk | animated | 20, 64 | no | `assets/loading-wheat-growth-64-dark.svg` |
| `recordings-hat-over-open-inbox` | Recordings: A Field hat over an open inbox | A: Field hat over an open inbox | static | 20, 64 | no | `assets/recordings-hat-over-open-inbox-64-dark.svg` |
| `capture-hat-topped-microphone` | Capture: A Hat-topped microphone | A: Hat-topped microphone | static | 20, 64 | no | `assets/capture-hat-topped-microphone-64-dark.svg` |
| `refresh-continuous-circular-arrow` | Refresh: A One continuous circular arrow | A: One continuous circular arrow | static | 20, 64 | no | `assets/refresh-continuous-circular-arrow-64-dark.svg` |
| `wait-search-lens-sweeps-furrows` | Waiting / search: lens sweeps furrows | lens sweeps furrows | animated | 20, 64 | yes: `#daa520`, `#e8c84a` | `assets/wait-search-lens-sweeps-furrows-64-dark.svg` |
| `wait-save-record-settles-into-tray` | Waiting / save: record settles into open tray | record settles into open tray | animated | 20, 64 | yes: `#daa520`, `#e8c84a` | `assets/wait-save-record-settles-into-tray-64-dark.svg` |
| `wait-generate-grain-gathers-into-lines` | Waiting / generate: grain gathers into lines | grain gathers into lines | animated | 20, 64 | no | `assets/wait-generate-grain-gathers-into-lines-64-dark.svg` |
| `wait-verify-check-over-record` | Waiting / verify: check traced over record | check traced over record | animated | 20, 64 | no | `assets/wait-verify-check-over-record-64-dark.svg` |
| `wait-compact-pared-down-wheat` | Waiting / compact inline busy: pared-down wheat (16 px) | pared-down wheat (16 px) | animated | 16, 20, 64 | no | `assets/wait-compact-pared-down-wheat-16-dark.svg` |

No stock (SF Symbol) picks are in this package, so every element ships assets. `sizes[k].displayPx`
is the CSS size the gallery rendered each element at; every size here is exactly 16, 20 or 64.

## Where each element goes

All paths below exist in this checkout; line numbers are from this working tree.

- `loading-wheat-growth`: replaces the indeterminate spinner in the recorder connection
  capsule, `native/ScarecrowMac/Views/ScarecrowMacContentView+Layout.swift:105`
  (`ProgressView().controlSize(.small)` inside `recorderConnectionStatus`), shown while the
  bridge connects (`native/ScarecrowMac/Views/ScarecrowMacContentView+Capture.swift:246`).
  The 64 px form fits the full-area loader in `ScarecrowMacArtifactViewer`,
  `native/ScarecrowMac/Views/ScarecrowMacComponents.swift:238`.
- `recordings-hat-over-open-inbox`: replaces the Recordings destination symbol
  `tray.full` (`native/ScarecrowShared/ScarecrowDesign.swift:51`), rendered in the sidebar at
  `native/ScarecrowMac/Views/ScarecrowMacContentView+Capture.swift:151` and `:154`. iOS renders
  the same symbol at `native/ScarecrowiOS/ScarecrowiOSContentView.swift:56`; keep `symbolName` as the
  fallback there and resolve the motif from the Mac view layer.
- `capture-hat-topped-microphone`: replaces the Capture destination symbol `waveform`
  (`native/ScarecrowShared/ScarecrowDesign.swift:50`), rendered in the sidebar at
  `native/ScarecrowMac/Views/ScarecrowMacContentView+Capture.swift:151` and `:154`.
- `refresh-continuous-circular-arrow`: replaces `arrow.clockwise` on the Refresh button,
  `native/ScarecrowMac/Views/ScarecrowRecordingLibraryView.swift:49`. Do not use it for
  processing or status glyphs (`arrow.triangle.2.circlepath` at
  `native/ScarecrowMac/Views/ScarecrowMacContentView+Capture.swift:261`,
  `native/ScarecrowMac/Views/ScarecrowMacContentView+Layout.swift:21`,
  `native/ScarecrowMac/Views/ScarecrowMacContentView+Screens.swift:354`). iOS uses
  `arrow.clockwise` at `native/ScarecrowiOS/ScarecrowiOSContentView+Recordings.swift:68`
  and `:148`.
- `wait-search-lens-sweeps-furrows`: replaces `ProgressView("Searching corrected transcripts...")`
  at `native/ScarecrowMac/Views/ScarecrowRecordingLibraryView.swift:61`; the search field it
  belongs to starts at `:53`.
- `wait-save-record-settles-into-tray`: replaces `ProgressView("Saving recording details...")`
  in the metadata editor, `native/ScarecrowMac/Views/ScarecrowMacContentView.swift:357`, and
  `ProgressView("Saving durable changes...")` at
  `native/ScarecrowMac/Views/ScarecrowRecordingDetailView.swift:59`.
- `wait-generate-grain-gathers-into-lines`: replaces `ProgressView("Generating revised summary...")`
  at `native/ScarecrowMac/Views/ScarecrowMacContentView+Transcript.swift:562`.
- `wait-verify-check-over-record`: replaces `ProgressView("Verifying stored requests...")`
  at `native/ScarecrowMac/Views/ScarecrowSummaryRequestView.swift:19`, and
  `ProgressView("Verifying preview...")` at
  `native/ScarecrowMac/Views/ScarecrowRecordingDetailView.swift:217`.
- `wait-compact-pared-down-wheat`: fills the inline busy slots. Primary host: the annotation
  mutation progress row, `native/ScarecrowMac/Views/ScarecrowMacContentView+Annotations.swift:381-388`
  (small `ProgressView` beside `model.annotationMutationLabel`); matching slots exist at
  `native/ScarecrowMac/Views/ScarecrowVoicesView.swift:31` and
  `native/ScarecrowMac/Views/ScarecrowVoiceReviewView.swift:26`.

## How to implement

The UI stack is SwiftUI on macOS, deployment target 14.2
(`native/ScarecrowMVP.xcodeproj/project.pbxproj:137`). Views live in
`native/ScarecrowMac/Views`; shared tokens live in
`native/ScarecrowShared/ScarecrowDesign.swift`. Add the motif assets to
`native/ScarecrowMac/Assets.xcassets`.

### Static, single ink

All static elements and every settled animated frame except `wait-search-lens-sweeps-furrows` and
`wait-save-record-settles-into-tray` (see Static, multicolor) are one ink (`#daa520`). Import the
matching `assets/<id>-<size>-template.svg` (black ink on transparent) with Preserve Vector Data
and Render As Template Image, as the existing BrandMark imageset does
(`native/ScarecrowMac/Assets.xcassets/BrandMark.imageset/Contents.json:19-21`). Tint with
`Color.scarecrowAccent` (`native/ScarecrowShared/ScarecrowDesign.swift:271-275`, hex `#daa520`
at `native/ScarecrowShared/ScarecrowDesign.swift:69`), or with `Color.scarecrowTextPrimary`
(`native/ScarecrowShared/ScarecrowDesign.swift:251-255`) where the glyph replaces chrome that
used the button foreground. Never hardcode a hex value in a view.

### Static, multicolor

`wait-search-lens-sweeps-furrows` and `wait-save-record-settles-into-tray` have no template file
(`"template": {}`). Either draw one SwiftUI `Shape`/`Path` per `colors[]` layer, or import the
`-dark.svg` and render Original (colors baked in). Every layer maps exactly to a token:

| layers | hex | token |
|--------|-----|-------|
| furrows, scanner (wait-search); item, tray-body, tray-lip (wait-save) | `#daa520` | `Color.scarecrowAccent` (`native/ScarecrowShared/ScarecrowDesign.swift:271-275`) |
| hit (wait-search); settle-ticks (wait-save) | `#e8c84a` | `Color.scarecrowAccentStrong` (`native/ScarecrowShared/ScarecrowDesign.swift:276-280`, hex `#e8c84a` at `native/ScarecrowShared/ScarecrowDesign.swift:70`) |

No layer needs a new token; flag any future layer with no matching token rather than inventing one.

### Animated

All animated elements are indeterminate activity only: never bind one to a fraction, a
percentage or `ProgressView(value:)`, and keep the existing text label beside it.

All six animated elements are `drivenBy: "js"` with `seekSeed: 0`, so the gallery seek time
equals the cycle time and `sampleTimesMs` is directly usable. `sampleTimesMs` is the audit
sample set merged with the design-contract times, limited to one cycle; times past `cycleMs`
only repeat the loop. Implement a pure function `state(atMilliseconds:)` from `motion.phases`
and `cycleMs`, then drive it with `TimelineView(.animation)` in the view. Existing precedent for
time-driven views is `TimelineView(.periodic(from: Date(), by: 1))` at
`native/ScarecrowMac/Views/ScarecrowLiveSummaryPanel.swift:200`. macOS 14.2 also has
`KeyframeAnimator`, but the phase tables are explicit times, so the pure function keeps every
`sampleTimesMs` state testable and freezable for reduce motion.

- `loading-wheat-growth`: cycle 5840 ms. Growing 0-2880 ms (eight offshoots bottom to top,
  360 ms each, scale 0 to 1 about each anchor), holding 2880-3600 ms, resetting 3600-5840 ms
  (reverse order, 280 ms each). The contract pins grain count 8, growth order 1-8, reset order
  8-1, the step times, and the stem path `M32 57 C31 43 32 29 32 8`.
- `wait-search-lens-sweeps-furrows`: cycle 4800 ms. Enter 0-300, row 1 300-1300 (x 21 to 43 at
  y 17), turn 1 1300-1700, row 2 1700-2700 (x 43 to 21 at y 32), turn 2 2700-3100, row 3
  3100-4100 (x 21 to 43 at y 47), exit 4100-4500, rest 4500-4800. Rows y 17/32/47 and x limits
  21/43 are in `contract.wait`.
- `wait-save-record-settles-into-tray`: cycle 2800 ms. Fall 0-850 (ease-in), settle 850-1250
  (small bounce with settle ticks), rest 1250-2300, release 2300-2800 (ease-in, record fades).
  Resting offset `restY` is 24.
- `wait-generate-grain-gathers-into-lines`: cycle 7200 ms. Four lines phase-shifted by
  0/1500/3000/4500 ms; each line gathers over 1500 ms with a 150 ms kernel stagger (700 ms per
  kernel), holds, dissolves 5400-6100 (kernels drift up and shrink), blank 6100-7200. Design
  constraint: at no time are all four lines complete.
- `wait-verify-check-over-record`: cycle 2400 ms. Idle 0-300, trace 300-1000 (ease-in-out),
  stamp 1000-1250 (scale 1 to 1.12 to 1), hold 1250-1700, erase 1700-2200 (ease-in-out, erased
  from the start), idle 2200-2400.
- `wait-compact-pared-down-wheat`: cycle 2000 ms. Grow pair 1, pair 2, pair 3 and the tip at
  260 ms each from 0 to 1040 (ease-out), hold 1040-1500, clear tip and pairs in reverse at
  90 ms each 1500-1860 (ease-in), rest 1860-2000. The 16 px form thins strokes to a 1.2 px
  minimum; use the 16 px asset rather than scaling another size down.

Caveat: in every wait element, `contract.motionContract` repeats the loading-wheat contract
(grain count, stem path); it does not apply there. Use `motion.phases` or `contract.wait`.

No element carries `notExportedAsSvg`; every size ships an SVG, so no HTML/CSS reproduction from
measurements is required.

### Reduced motion, sizes and accessibility

- Reduced motion: read `@Environment(\.accessibilityReduceMotion)` (existing use at
  `native/ScarecrowiOS/ScarecrowiOSContentView.swift:33`) and draw the settled asset
  `assets/<id>-<size>-dark.svg` statically. It is the documented reduced frame (wait-search
  parks the lens at centre (32, 32); wait-save rests the record at y offset 24).
- Sizes: every size is its own markup (`markup: "own markup"` for all sizes). Use the 20 px
  asset for small or inline placements, and never scale the 64 px asset down. `wait-compact`
  additionally ships 16 px for the tightest inline slot.
- standalone images: all sizes record `outsideViewBox: false`, so no overflow padding is needed
  when an SVG is used as a standalone image. The padding in the frames PNGs is contact-strip
  formatting only.
- Accessibility: use each element's `a11yLabel` (for example "Wheat offshoots grow one at a
  time", "Saving: a record settles into an open tray") as the accessibility label when the mark
  carries the state. When adjacent visible text already names the state, mark the image
  decorative with `.accessibilityHidden(true)`, as the sidebar and card glyphs do today.

## Acceptance checks

Native tests are XCTest. Mac tests live in `native/ScarecrowMacTests`; run the headless lane
with `python3 scripts/native_mvp_gate.py mac`. Render checks follow the existing pattern:
`NSHostingView`, dark appearance (`.darkAqua`), layout, bitmap, as in
`native/ScarecrowMacTests/ScarecrowRecordingRenderTests.swift:197-225` and
`native/ScarecrowMacTests/ScarecrowVoicesRenderTests.swift:9-19`.

For each element:

- render every size it ships (20 and 64; also 16 for `wait-compact`) in dark on the app
  background and assert the mark renders foreground pixels (the existing render pattern fails on
  an empty bitmap). Use `frames/<id>-dark.png` as the human reference for shape and state.
- reduced motion: re-render with `accessibilityReduceMotion` set to true and assert the element
  matches the settled asset for that size.
- accessibility: mount the host and assert the `a11yLabel` value, following the mounted
  accessibility traversal at
  `native/ScarecrowMacTests/ScarecrowRecordingRenderTests.swift:166` or the direct
  `accessibilityLabel()` assertions at
  `native/ScarecrowMacTests/ScarecrowCaptureRenderTests.swift:178`.
- animated elements: freeze `state(atMilliseconds:)` at a few `sampleTimesMs` and check the
  drawn state against the matching cell in `frames/<id>-dark.png`. Suggested sets:
  `loading-wheat-growth` 0, 1440, 2880, 3600, 5839; `wait-search` 0, 300, 1300, 2700, 4100,
  4799; `wait-save` 0, 850, 1250, 2300, 2799; `wait-generate` 0, 1500, 3000, 5400, 6800, 7199;
  `wait-verify` 0, 300, 1000, 1700, 2200, 2399; `wait-compact` 0, 260, 1040, 1500, 1860, 1999.
- tokens: a color mapped to a token stays covered by the value assertions in
  `native/ScarecrowSharedTests/ScarecrowSharedTests.swift:9-22`.

`verify.json` records the exported-SVG-against-live-element match: settled assets match within
2 channel levels; the compositor-transform exceptions (Gradus, WWPIS, Pantry, Argus) are not Scarecrow elements.

Screen-seizing verification (XCUITest via `native/ScarecrowMacUITests`,
`python3 scripts/native_mvp_gate.py mac-ui`, or screen capture) is a release-milestone step
only, never per change (the repository `README.md:897-910`).

## Asset inventory

One line per element, full relative paths:

```
loading-wheat-growth: assets/loading-wheat-growth-20-dark.svg assets/loading-wheat-growth-64-dark.svg assets/loading-wheat-growth-20-template.svg assets/loading-wheat-growth-64-template.svg frames/loading-wheat-growth-dark.png
recordings-hat-over-open-inbox: assets/recordings-hat-over-open-inbox-20-dark.svg assets/recordings-hat-over-open-inbox-64-dark.svg assets/recordings-hat-over-open-inbox-20-template.svg assets/recordings-hat-over-open-inbox-64-template.svg frames/recordings-hat-over-open-inbox-dark.png
capture-hat-topped-microphone: assets/capture-hat-topped-microphone-20-dark.svg assets/capture-hat-topped-microphone-64-dark.svg assets/capture-hat-topped-microphone-20-template.svg assets/capture-hat-topped-microphone-64-template.svg frames/capture-hat-topped-microphone-dark.png
refresh-continuous-circular-arrow: assets/refresh-continuous-circular-arrow-20-dark.svg assets/refresh-continuous-circular-arrow-64-dark.svg assets/refresh-continuous-circular-arrow-20-template.svg assets/refresh-continuous-circular-arrow-64-template.svg frames/refresh-continuous-circular-arrow-dark.png
wait-search-lens-sweeps-furrows: assets/wait-search-lens-sweeps-furrows-20-dark.svg assets/wait-search-lens-sweeps-furrows-64-dark.svg frames/wait-search-lens-sweeps-furrows-dark.png
wait-save-record-settles-into-tray: assets/wait-save-record-settles-into-tray-20-dark.svg assets/wait-save-record-settles-into-tray-64-dark.svg frames/wait-save-record-settles-into-tray-dark.png
wait-generate-grain-gathers-into-lines: assets/wait-generate-grain-gathers-into-lines-20-dark.svg assets/wait-generate-grain-gathers-into-lines-64-dark.svg assets/wait-generate-grain-gathers-into-lines-20-template.svg assets/wait-generate-grain-gathers-into-lines-64-template.svg frames/wait-generate-grain-gathers-into-lines-dark.png
wait-verify-check-over-record: assets/wait-verify-check-over-record-20-dark.svg assets/wait-verify-check-over-record-64-dark.svg assets/wait-verify-check-over-record-20-template.svg assets/wait-verify-check-over-record-64-template.svg frames/wait-verify-check-over-record-dark.png
wait-compact-pared-down-wheat: assets/wait-compact-pared-down-wheat-16-dark.svg assets/wait-compact-pared-down-wheat-20-dark.svg assets/wait-compact-pared-down-wheat-64-dark.svg assets/wait-compact-pared-down-wheat-16-template.svg assets/wait-compact-pared-down-wheat-20-template.svg assets/wait-compact-pared-down-wheat-64-template.svg frames/wait-compact-pared-down-wheat-dark.png
```

`wait-search-lens-sweeps-furrows` and `wait-save-record-settles-into-tray` ship no template file (multicolor).
