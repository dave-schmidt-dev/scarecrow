#!/usr/bin/env python3
"""Benchmark summarizer backends (GGUF vs MLX) on a real transcript.

Runs each (backend, model) combination against the same transcript.jsonl,
measures wall time and RSS memory, checks structural quality of the output,
and prints a comparison table.

Usage:
    uv run python benchmarks/bench_summarizer.py <transcript.jsonl>
    uv run python benchmarks/bench_summarizer.py <transcript.jsonl> --backends gguf,mlx
    uv run python benchmarks/bench_summarizer.py <transcript.jsonl> --kv-bits 4
    uv run python benchmarks/bench_summarizer.py <transcript.jsonl> --kv-bits 4,8
    uv run python benchmarks/bench_summarizer.py t1.jsonl t2.jsonl --kv-bits 4,8
    uv run python benchmarks/bench_summarizer.py <transcript.jsonl> \
        --output-dir /tmp/bench
"""

from __future__ import annotations

import argparse  # noqa: F401
import datetime  # noqa: F401
import re  # noqa: F401
import shutil  # noqa: F401
import sys
import tempfile  # noqa: F401
import threading  # noqa: F401
import time  # noqa: F401
from dataclasses import dataclass, field  # noqa: F401
from pathlib import Path

import psutil  # noqa: F401

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from scarecrow import config as _config_module  # noqa: E402, F401
from scarecrow.summarizer import (  # noqa: E402
    _MODEL_PATTERNS,  # noqa: F401
    _discover_gguf,  # noqa: F401
    summarize_session,  # noqa: F401
)

# isort: off
from _bench_summarizer.resources import ResourceSnapshot as ResourceSnapshot  # noqa: E402
from _bench_summarizer.resources import ResourceMonitor as ResourceMonitor  # noqa: E402
from _bench_summarizer.resources import peak_rss_mb as peak_rss_mb  # noqa: E402
from _bench_summarizer.quality import _REQUIRED_SECTIONS as _REQUIRED_SECTIONS  # noqa: E402
from _bench_summarizer.quality import check_structure as check_structure  # noqa: E402
from _bench_summarizer.quality import _FOOTER_RE as _FOOTER_RE  # noqa: E402
from _bench_summarizer.quality import parse_footer as parse_footer  # noqa: E402
from _bench_summarizer.quality import _lcs_length as _lcs_length  # noqa: E402
from _bench_summarizer.quality import rouge_l as rouge_l  # noqa: E402
from _bench_summarizer.quality import _ACTION_ITEM_RE as _ACTION_ITEM_RE  # noqa: E402
from _bench_summarizer.quality import _extract_action_items as _extract_action_items  # noqa: E402
from _bench_summarizer.quality import _compare_quality as _compare_quality  # noqa: E402
from _bench_summarizer.run_specs import RunSpec as RunSpec  # noqa: E402
from _bench_summarizer.run_specs import _build_run_specs as _build_run_specs  # noqa: E402
from _bench_summarizer.runner import RunResult as RunResult  # noqa: E402
from _bench_summarizer.runner import _run_one as _run_one  # noqa: E402
from _bench_summarizer.reporting import _print_table as _print_table  # noqa: E402
from _bench_summarizer.reporting import _write_report as _write_report  # noqa: E402
from _bench_summarizer.cli import _detect_backends as _detect_backends  # noqa: E402
from _bench_summarizer.cli import main as main  # noqa: E402
# isort: on

__all__ = [
    "_ACTION_ITEM_RE",
    "_FOOTER_RE",
    "_REQUIRED_SECTIONS",
    "ResourceMonitor",
    "ResourceSnapshot",
    "RunResult",
    "RunSpec",
    "_build_run_specs",
    "_compare_quality",
    "_detect_backends",
    "_extract_action_items",
    "_lcs_length",
    "_print_table",
    "_run_one",
    "_write_report",
    "check_structure",
    "main",
    "parse_footer",
    "peak_rss_mb",
    "rouge_l",
]


if __name__ == "__main__":
    main()
