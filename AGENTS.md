# Scarecrow - Agent Instructions

Scarecrow uses a native macOS client with a Python recording runtime and resident speech-stack transcription. The public Python CLI is maintenance-only (`reprocess` and `speakers`); the retired Textual recorder is not a production entry point.

## Key conventions
- **Test runner**: Never run `pytest` directly. Use `bash scripts/run_test_suite.sh`. See README.md for why.
- **Package management**: `uv sync` only. Never `pip install`. Broken venv: `rm -rf .venv && uv sync`.
- **Editable install**: `uv sync` installs `scarecrow` editable — source edits take effect immediately, no reinstall or rebuild needed.
- **Screen-seizing verification**: XCUITest (`native_mvp_gate.py mac-ui`), real-HID UI automation, and screen capture run only at a major milestone (release, owner-qualification install, walkthrough). Never per phase, commit, or push; use the headless lanes instead. See README "Milestone verification".
- **Swift literal pins**: Changing `native/ScarecrowMac` literals must also run the Python source-contract tests: `SCARECROW_TEST_FILES="$(ls tests/test_native_mvp_contract*.py tests/test_mac_capture_layout_contract.py | paste -sd, -)" bash scripts/run_test_suite.sh`.
- **File size**: Files: 500-line target, 800 hard ceiling; split at a clean seam, never strip docstrings or comments to fit.
- **Tasks / roadmap**: See `TASKS.md` for open items and work in progress.

## Development
See the **Development** section in `README.md` for complete build, test, lint, and commit workflows.
