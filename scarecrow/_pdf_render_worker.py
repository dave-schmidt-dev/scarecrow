"""Subprocess-isolated WeasyPrint PDF render worker.

Runs as ``python -m scarecrow._pdf_render_worker <html_path> <pdf_path>``.
``pdf_report.render_pdf`` invokes this as a subprocess (with a hard timeout)
so a pathological/slow WeasyPrint render can't block the parent process's
exit, and a crashed or killed render can't corrupt in-process
WeasyPrint/Pango/GLib state for the rest of the session.

Exit code 0 on success; non-zero on any failure (WeasyPrint unavailable,
render exception). Never retries — a single best-effort render per invocation.
"""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path

if sys.platform != "darwin":
    # Cap address space so a pathological render (malformed/huge HTML, runaway
    # layout) fails fast with a MemoryError instead of paging the host to a
    # crawl. This guard is Linux-only by design: on macOS, getrlimit(RLIMIT_AS)
    # already reports infinity and setrlimit raises ValueError if you try to
    # lower it, so this is a documented no-op there — the subprocess timeout +
    # kill in pdf_report.render_pdf is the macOS resource guard instead.
    import resource

    _AS_LIMIT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
    with contextlib.suppress(ValueError, OSError):
        # best-effort — a denied/unsupported limit must not block the render
        resource.setrlimit(resource.RLIMIT_AS, (_AS_LIMIT_BYTES, _AS_LIMIT_BYTES))


def main(argv: list[str]) -> int:
    """Render argv[0] (HTML path) to argv[1] (PDF path). Returns an exit code."""
    if len(argv) != 2:
        print(
            "usage: python -m scarecrow._pdf_render_worker <html_path> <pdf_path>",
            file=sys.stderr,
        )
        return 2

    html_path, pdf_path = argv

    try:
        from weasyprint import HTML
    except Exception as exc:
        print(f"weasyprint unavailable: {exc}", file=sys.stderr)
        return 1

    try:
        HTML(filename=html_path, base_url=str(Path(html_path).parent)).write_pdf(
            target=pdf_path
        )
    except Exception as exc:
        print(f"PDF render failed: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
