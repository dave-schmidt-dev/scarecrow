# Scarecrow - Agent Instructions

Scarecrow uses a native macOS client with a Python recording runtime and resident speech-stack transcription. The public Python CLI is maintenance-only (`reprocess` and `speakers`); the retired Textual recorder is not a production entry point.

## Key conventions
- **Test runner**: Never run `pytest` directly. Use `bash scripts/run_test_suite.sh`. See README.md for why.
- **Package management**: `uv sync` only. Never `pip install`. Broken venv: `rm -rf .venv && uv sync`.
- **Editable install**: `uv sync` installs `scarecrow` editable — source edits take effect immediately, no reinstall or rebuild needed.
- **Tasks / roadmap**: See `TASKS.md` for open items and work in progress.

## Development
See the **Development** section in `README.md` for complete build, test, lint, and commit workflows.
