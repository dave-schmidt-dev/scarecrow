"""Guard against enabling llama-cpp-python's pickle-backed prompt cache.

OSV flags ``diskcache`` 5.6.3 (``PYSEC-2026-2447`` / ``GHSA-w8v5-vhqr-4h9v``:
unsafe pickle loading, no fixed upstream release). It reaches ``uv.lock`` only
transitively through ``llama-cpp-python`` (``llama_cpp/llama.py`` imports
``llama_cache``). Scarecrow uses ``llama_cpp.Llama`` and ``LlamaGrammar`` only
and never instantiates or attaches a prompt cache, so no cache file is ever
written or read. This test fails if any Python module under ``scarecrow/``
references prompt-cache APIs or imports ``diskcache``.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = ROOT / "scarecrow"

_FORBIDDEN_SYMBOLS = frozenset(
    {
        "LlamaDiskCache",
        "LlamaRAMCache",
        "LlamaCache",
        "llama_cache",
    }
)


def _call_name(func: ast.expr) -> str | None:
    """Return the leaf callable name for ``name(...)`` or ``pkg.name(...)``."""
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_diskcache_module(module_name: str | None) -> bool:
    """Return True when ``module_name`` is ``diskcache`` or a submodule of it."""
    return bool(module_name) and module_name.split(".")[0] == "diskcache"


def _has_llama_cache_segment(module_name: str | None) -> bool:
    """Return True when ``module_name`` contains a ``llama_cache`` segment."""
    return bool(module_name) and "llama_cache" in module_name.split(".")


def scan_source(source: str, *, label: str = "<string>") -> list[str]:
    """Scan Python ``source`` for llama-cpp prompt-cache usage or ``diskcache``.

    Args:
        source: Python source text to inspect.
        label: File path or synthetic label included in violation reports.

    Returns:
        Sorted ``"<label>:<line>: <reason>"`` findings; empty when clean.
    """
    try:
        tree = ast.parse(source, filename=label)
    except SyntaxError as exc:
        lineno = exc.lineno or 1
        return [f"{label}:{lineno}: syntax error while scanning ({exc.msg})"]

    called_attr_ids: set[int] = set()
    findings: set[tuple[int, str]] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func_name = _call_name(node.func)
            if func_name == "set_cache":
                if isinstance(node.func, ast.Attribute):
                    called_attr_ids.add(id(node.func))
                findings.add((node.lineno, "references set_cache("))
            elif (
                func_name in {"__import__", "import_module"}
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                target = node.args[0].value
                if _is_diskcache_module(target):
                    findings.add((node.lineno, "imports diskcache"))
                if _has_llama_cache_segment(target):
                    findings.add((node.lineno, "references llama_cache"))
            elif (
                func_name == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                attr = node.args[1].value
                if attr == "set_cache":
                    findings.add((node.lineno, "references set_cache("))
                elif attr in _FORBIDDEN_SYMBOLS:
                    findings.add((node.lineno, f"references {attr}"))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_diskcache_module(alias.name):
                    findings.add((node.lineno, "imports diskcache"))
                if _has_llama_cache_segment(alias.name):
                    findings.add((node.lineno, "references llama_cache"))
        elif isinstance(node, ast.ImportFrom):
            if _is_diskcache_module(node.module):
                findings.add((node.lineno, "imports diskcache"))
            if _has_llama_cache_segment(node.module):
                findings.add((node.lineno, "references llama_cache"))
            for alias in node.names:
                if alias.name == "diskcache":
                    findings.add((node.lineno, "imports diskcache"))
                elif alias.name in _FORBIDDEN_SYMBOLS:
                    findings.add((node.lineno, f"references {alias.name}"))
        elif isinstance(node, ast.Name):
            if node.id in _FORBIDDEN_SYMBOLS:
                findings.add((node.lineno, f"references {node.id}"))
        elif isinstance(node, ast.Attribute):
            if node.attr in _FORBIDDEN_SYMBOLS:
                findings.add((node.lineno, f"references {node.attr}"))
            elif node.attr == "set_cache" and id(node) not in called_attr_ids:
                findings.add((node.lineno, "references set_cache("))

    return [f"{label}:{lineno}: {reason}" for lineno, reason in sorted(findings)]


def test_scarecrow_never_enables_llama_prompt_cache_or_imports_diskcache() -> None:
    """Every ``scarecrow/**/*.py`` file stays free of prompt-cache and diskcache use."""
    py_files = sorted(PACKAGE_DIR.rglob("*.py"))
    assert py_files, f"Expected Python files under {PACKAGE_DIR}"

    violations: list[str] = []
    for path in py_files:
        rel = path.relative_to(ROOT).as_posix()
        violations.extend(scan_source(path.read_text(encoding="utf-8"), label=rel))

    assert not violations, (
        "Forbidden llama-cpp prompt-cache or diskcache usage detected "
        "(PYSEC-2026-2447 / GHSA-w8v5-vhqr-4h9v):\n" + "\n".join(violations)
    )


def test_scanner_flags_synthetic_offending_snippet() -> None:
    """Self-test: ``scan_source`` flags every guarded symbol and import with line."""
    clean_snippet = "\n".join(
        [
            "from llama_cpp import Llama, LlamaGrammar",
            "",
            "def build(path: str) -> Llama:",
            "    grammar = LlamaGrammar.from_string('root ::= \"ok\"')",
            "    _ = grammar",
            "    return Llama(model_path=path, verbose=False)",
        ]
    )
    assert scan_source(clean_snippet, label="clean.py") == []

    offending_snippet = "\n".join(
        [
            "import diskcache",
            "from diskcache.core import Cache",
            "from llama_cpp import LlamaDiskCache, LlamaRAMCache, LlamaCache",
            "from llama_cpp import llama_cache",
            "",
            "def attach(llm):",
            "    cache = llama_cache.LlamaDiskCache()",
            "    llm.set_cache(cache)",
            "    set_cache(cache)",
            "    return Cache",
        ]
    )
    findings = scan_source(offending_snippet, label="synthetic.py")

    expected = [
        "synthetic.py:1: imports diskcache",
        "synthetic.py:2: imports diskcache",
        "synthetic.py:3: references LlamaCache",
        "synthetic.py:3: references LlamaDiskCache",
        "synthetic.py:3: references LlamaRAMCache",
        "synthetic.py:4: references llama_cache",
        "synthetic.py:7: references LlamaDiskCache",
        "synthetic.py:7: references llama_cache",
        "synthetic.py:8: references set_cache(",
        "synthetic.py:9: references set_cache(",
    ]
    assert findings == expected
