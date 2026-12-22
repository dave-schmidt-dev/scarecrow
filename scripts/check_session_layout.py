"""Static audit that per-recording state names go through session_layout.

The scanner parses Python source with ``ast`` and reports every place that
names a per-recording state file without going through
``scarecrow.session_layout``: state-name literals (rule a), layout ``.name``
uses and state-name aliases (rule b), ``.parent`` comparisons against the
session directory (rule c), and ``session / "name"`` joins whose right side
is neither a known state name nor a recording-root name (rule d). A trailing
``# layout-ok: <reason>`` comment exempts a line when the reason starts with
``fd:``, ``inside:``, ``key:``, ``name:``, ``root:`` or ``text:`` and the
reason fits its line (``root:`` marks a recording-root content name built at
run time, such as capture audio by stem, and is valid only on a rule (d) join).
"""

from __future__ import annotations

import argparse
import ast
import io
import re
import sys
import tokenize
from pathlib import Path

from scarecrow import session_layout as layout

DEFAULT_PATHS = ("scarecrow", "scripts")
LAYOUT_MODULE_NAME = "session_layout"
PLACEHOLDER = "?"
VALID_REASON_PREFIXES = ("fd:", "inside:", "key:", "name:", "root:", "text:")

# Recording-root names rule (d) accepts without a table entry: the shared
# content files, the phone-import inputs, the report and export directories,
# the rename lock, legacy outputs that never move, and the root markers.
_ROOT_EXACT_NAMES = (
    "transcript.jsonl",
    "summary.md",
    "reports",
    "exports",
    "attachments",
    "phone_import.json",
    "iphone_events.jsonl",
    "transaction.lock",
    "legacy_derivatives",
    "legacy-provenance.json",
    "summary.html",
    "summary.print.html",
    "summary.pdf",
    "summary.generated.md",
    ".active",
    ".active.claim.lock",
    ".discarded",
    ".resume",
    ".incomplete",
    ".scarecrow-trash-action.json",
)
_CAPTURE_AUDIO_RE = re.compile(
    r"audio(?:_sys)?(?:_seg[?0-9]+)?\.(?:wav|flac|opus|m4a|mp3)(?:\.[^/]*)?"
)
_LAYOUT_OK_RE = re.compile(r"#\s*layout-ok:\s*(.+?)\s*$")
_PARENT_COMPARE_NAMES = frozenset({"recording", "session", "session_dir"})


def _layout_constant_names() -> dict[str, str]:
    """Map every StateFile-valued attribute of the layout module to its name."""
    constants = {}
    for attr in dir(layout):
        value = getattr(layout, attr)
        if isinstance(value, layout.StateFile):
            constants[attr] = value.name
    return constants


LAYOUT_CONSTANTS = _layout_constant_names()
_STATE_NAMES = frozenset(item.name for item in layout.ALL_STATE_FILES)
_STATE_FAMILIES = tuple(layout.STATE_FILE_FAMILIES)


def _comments(text: str) -> dict[int, str]:
    """Map line numbers to their real ``#`` comment text (never string content)."""
    found = {}
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT:
                found[token.start[0]] = token.string
    except (tokenize.TokenError, IndentationError):
        return found
    return found


class _Source:
    """One Python file's parsed tree and source lines."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            text = path.read_text(encoding="utf-8")
            self.lines = text.splitlines()
            self.comments = _comments(text)
            self.tree: ast.Module | None = ast.parse(text, filename=str(path))
        except (SyntaxError, ValueError) as exc:
            self.lines = []
            self.comments = {}
            self.tree = None
            self.error_line = getattr(exc, "lineno", None) or 1
            self.error_message = f"unparseable source: {exc}"


def _collect_files(paths) -> list[Path]:
    """Return every Python file under the given paths, sorted and unique."""
    files: set[Path] = set()
    for raw in paths:
        given = Path(raw)
        if given.is_dir():
            files.update(given.rglob("*.py"))
        elif given.is_file() and given.suffix == ".py":
            files.add(given)
    return sorted(files)


def _load_sources(paths) -> dict[Path, _Source]:
    """Parse every auditable file; the layout module is the table itself."""
    sources = {}
    for path in _collect_files(paths):
        if path.name == "session_layout.py":
            continue
        sources[path] = _Source(path)
    return sources


def _module_names(path: Path) -> set[str]:
    """Return the stem and dotted module names a file answers to."""
    if path.name == "__init__.py":
        leaf = path.parent.name
        base = path.parent.parent
    else:
        leaf = path.stem
        base = path.parent
    parts = [leaf]
    while (base / "__init__.py").is_file():
        parts.append(base.name)
        base = base.parent
    return {leaf, ".".join(reversed(parts))}


def _package_parts(path: Path) -> list[str]:
    """Return the dotted package parts containing the file, if any."""
    parts = []
    base = path.parent
    while (base / "__init__.py").is_file():
        parts.append(base.name)
        base = base.parent
    parts.reverse()
    return parts


def _is_layout_module(dotted: str) -> bool:
    """Return True when a dotted module name refers to the layout module."""
    return dotted == LAYOUT_MODULE_NAME or dotted.endswith("." + LAYOUT_MODULE_NAME)


def _import_target(node: ast.ImportFrom, package_parts: list[str]) -> str:
    """Resolve an ImportFrom module to an absolute dotted name."""
    if not node.level:
        return node.module or ""
    base = package_parts[: len(package_parts) - (node.level - 1)]
    parts = [*base, node.module] if node.module else list(base)
    return ".".join(parts)


def _resolve_expr(node, bindings, modules):
    """Resolve a name or module attribute chain to a binding, or None."""
    if isinstance(node, ast.Name):
        return bindings.get(node.id)
    if isinstance(node, ast.Attribute):
        base = _resolve_expr(node.value, bindings, modules)
        if base is None or base[0] != "module":
            return None
        if _is_layout_module(base[1]):
            if node.attr in LAYOUT_CONSTANTS:
                return ("const", node.attr)
            return None
        return modules.get(base[1], {}).get(node.attr)
    return None


def _assigned_binding(value, bindings, modules):
    """Return the binding a module-level assignment creates, or None."""
    if isinstance(value, ast.Attribute) and value.attr == "name":
        base = _resolve_expr(value.value, bindings, modules)
        if base is not None and base[0] == "const":
            return ("name", LAYOUT_CONSTANTS[base[1]])
    return _resolve_expr(value, bindings, modules)


def _file_bindings(tree, modules, package_parts) -> dict:
    """Return the name bindings one file establishes for its own scope."""
    bindings = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    bindings[alias.asname] = ("module", alias.name)
                else:
                    top = alias.name.split(".")[0]
                    bindings[top] = ("module", top)
        elif isinstance(node, ast.ImportFrom):
            target = _import_target(node, package_parts)
            for alias in node.names:
                bound = alias.asname or alias.name
                if _is_layout_module(target):
                    if alias.name in LAYOUT_CONSTANTS:
                        bindings[bound] = ("const", alias.name)
                elif _is_layout_module(f"{target}.{alias.name}"):
                    bindings[bound] = ("module", f"{target}.{alias.name}")
                else:
                    exported = modules.get(target, {})
                    if alias.name in exported:
                        bindings[bound] = exported[alias.name]
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        resolved = _assigned_binding(node.value, bindings, modules)
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            if resolved is None:
                bindings.pop(target.id, None)
            else:
                bindings[target.id] = resolved
    return bindings


def _build_bindings(sources) -> dict:
    """Resolve name bindings across every file until they stop changing."""
    bindings = {path: {} for path in sources}
    for _ in range(8):
        modules = {}
        for path, file_bindings in bindings.items():
            for name in _module_names(path):
                modules[name] = file_bindings
        changed = False
        for path, source in sources.items():
            updated = _file_bindings(source.tree, modules, _package_parts(path))
            if updated != bindings[path]:
                bindings[path] = updated
                changed = True
        if not changed:
            break
    return bindings


def _name_alias_definitions(tree, bindings, modules) -> set[int]:
    """Return value nodes of module-level state-name alias definitions."""
    exempt = set()
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        value = node.value
        if not isinstance(value, ast.Attribute) or value.attr != "name":
            continue
        base = _resolve_expr(value.value, bindings, modules)
        if base is not None and base[0] == "const":
            exempt.add(id(value))
    return exempt


def _docstring_ids(tree) -> set[int]:
    """Return the Constant node ids used as docstrings."""
    ids = set()
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        if node.body and isinstance(node.body[0], ast.Expr):
            value = node.body[0].value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                ids.add(id(value))
    return ids


def _literal_kind(text: str):
    """Return the rule-(a) kind of a string literal, or None."""
    if text in _STATE_NAMES:
        return "state name"
    for name in _STATE_NAMES:
        if text.startswith(name + "."):
            return "state sibling"
    for family in _STATE_FAMILIES:
        if text.startswith(family):
            return "state family"
    return None


def _has_rule_a_literal(node) -> bool:
    """Return True when any string literal under node triggers rule (a)."""
    for child in ast.walk(node):
        if (
            isinstance(child, ast.Constant)
            and isinstance(child.value, str)
            and _literal_kind(child.value) is not None
        ):
            return True
    return False


def _string_template(node):
    """Return a string template with ? for non-literal parts, or None."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            parts.append(
                value.value if isinstance(value, ast.Constant) else PLACEHOLDER
            )
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _string_template(node.left)
        right = _string_template(node.right)
        if left is None and right is None:
            return None
        return (left if left is not None else PLACEHOLDER) + (
            right if right is not None else PLACEHOLDER
        )
    return None


def _is_root_name(template: str) -> bool:
    """Return True when a join's right side names recording-root content."""
    for name in _ROOT_EXACT_NAMES:
        if template == name or template.startswith(name + "."):
            return True
    return _CAPTURE_AUDIO_RE.fullmatch(template) is not None


def _last_identifier(node):
    """Return the rightmost identifier in an expression, or None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        for argument in reversed(node.args):
            found = _last_identifier(argument)
            if found is not None:
                return found
        return _last_identifier(node.func)
    if isinstance(node, ast.BinOp):
        return _last_identifier(node.right) or _last_identifier(node.left)
    if isinstance(node, ast.Subscript):
        return _last_identifier(node.slice) or _last_identifier(node.value)
    if isinstance(node, ast.Starred):
        return _last_identifier(node.value)
    if isinstance(node, ast.Await):
        return _last_identifier(node.value)
    return None


def _final_identifier(node):
    """Return the final identifier of a name or attribute, or None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _is_parent_access(node) -> bool:
    """Return True when an operand is a .parent attribute access."""
    return isinstance(node, ast.Attribute) and node.attr == "parent"


def _parent_compare_violation(node):
    """Return the rule-(c) message for a layout-dependent comparison."""
    if len(node.ops) != 1 or not isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
        return None
    left, right = node.left, node.comparators[0]
    if _is_parent_access(left) and _final_identifier(right) in _PARENT_COMPARE_NAMES:
        return f"rule c: .parent compared with {_final_identifier(right)}"
    if _is_parent_access(right) and _final_identifier(left) in _PARENT_COMPARE_NAMES:
        return f"rule c: .parent compared with {_final_identifier(left)}"
    return None


def _join_violation(node):
    """Return the rule-(d) message for a path join, or None."""
    left = _last_identifier(node.left)
    if left is None:
        return None
    lowered = left.lower()
    if "recordings" in lowered or (
        "session" not in lowered and "recording" not in lowered
    ):
        return None
    template = _string_template(node.right)
    if template is None:
        return None
    if _has_rule_a_literal(node.right) or _is_root_name(template):
        return None
    return f"rule d: per-recording join {template!r} is not a state or root name"


def _pending_violations(tree, bindings, modules) -> list:
    """Return raw (start, end, rule, message) violations before exemptions."""
    docstrings = _docstring_ids(tree)
    exempt = _name_alias_definitions(tree, bindings, modules)
    pending = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in docstrings:
                continue
            kind = _literal_kind(node.value)
            if kind is not None:
                message = f"rule a: {kind} literal {node.value!r}"
                pending.append((node.lineno, node.end_lineno, "a", message))
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            message = _join_violation(node)
            if message is not None:
                pending.append((node.lineno, node.end_lineno, "d", message))
        elif isinstance(node, ast.Attribute) and node.attr == "name":
            if id(node) in exempt:
                continue
            base = _resolve_expr(node.value, bindings, modules)
            if base is not None and base[0] == "const":
                message = (
                    f"rule b: layout .name of {base[1]} used outside its definition"
                )
                pending.append((node.lineno, node.end_lineno, "b", message))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            binding = bindings.get(node.id)
            if binding is not None and binding[0] == "name":
                message = (
                    f"rule b: state-name alias {node.id!r} used outside its definition"
                )
                pending.append((node.lineno, node.end_lineno, "b", message))
        elif isinstance(node, ast.Compare):
            message = _parent_compare_violation(node)
            if message is not None:
                pending.append((node.lineno, node.end_lineno, "c", message))
    return pending


def _exempt(start, end, layout_ok, lines, d_lines) -> bool:
    """Return True when a fitting layout-ok comment covers the line span."""
    for number in range(start, min(end, len(lines)) + 1):
        prefix = layout_ok.get(number)
        if prefix is None:
            continue
        text = lines[number - 1]
        if prefix == "fd:" and "dir_fd" not in text:
            continue
        if prefix == "name:" and ".name" not in text and ".parts" not in text:
            continue
        if prefix in ("inside:", "key:", "text:") and number in d_lines:
            continue
        if prefix == "root:" and number not in d_lines:
            continue
        return True
    return False


def _scan_source(source, bindings, modules):
    """Return per-file (line, message) violations and layout-ok sites."""
    records = []
    audited = []
    layout_ok = {}
    for number, comment in sorted(source.comments.items()):
        match = _LAYOUT_OK_RE.search(comment)
        if match is None:
            continue
        reason = match.group(1)
        prefix = next(
            (valid for valid in VALID_REASON_PREFIXES if reason.startswith(valid)),
            None,
        )
        layout_ok[number] = prefix
        audited.append((prefix or "(invalid)", number, reason))
        if prefix is None:
            records.append((number, f"invalid layout-ok reason {reason!r}"))
    if source.tree is None:
        records.append((source.error_line, source.error_message))
        records.sort()
        return records, audited
    pending = _pending_violations(source.tree, bindings, modules)
    d_lines = {start for start, _, rule, _ in pending if rule == "d"}
    for start, end, _rule, message in pending:
        if _exempt(start, end, layout_ok, source.lines, d_lines):
            continue
        records.append((start, message))
    records.sort()
    return records, audited


def _scan(paths):
    """Return sorted (file, line, message) records and audited sites."""
    sources = _load_sources(paths)
    parsed = {
        path: source for path, source in sources.items() if source.tree is not None
    }
    bindings = _build_bindings(parsed)
    modules = {}
    for path, file_bindings in bindings.items():
        for name in _module_names(path):
            modules[name] = file_bindings
    records = []
    audited = []
    for path, source in sources.items():
        file_records, file_audited = _scan_source(
            source, bindings.get(path, {}), modules
        )
        records.extend((str(path), line, message) for line, message in file_records)
        audited.extend(
            (prefix, str(path), number, reason)
            for prefix, number, reason in file_audited
        )
    records.sort()
    return records, audited


def violations(paths) -> list[str]:
    """Return every layout violation under paths as file:line: message."""
    records, _ = _scan(paths)
    return [f"{file}:{line}: {message}" for file, line, message in records]


def audited_sites(paths) -> list[str]:
    """Return every layout-ok site grouped by reason prefix."""
    _, audited = _scan(paths)
    groups: dict[str, list[str]] = {}
    for prefix, file, number, reason in audited:
        groups.setdefault(prefix, []).append(f"{file}:{number}: {reason}")
    lines = []
    for prefix in sorted(groups):
        lines.append(prefix)
        lines.extend(f"  {site}" for site in sorted(groups[prefix]))
    return lines


def main(argv=None) -> int:
    """Run the layout audit from the command line."""
    parser = argparse.ArgumentParser(
        description="Report per-recording state names that bypass session_layout."
    )
    parser.add_argument(
        "paths", nargs="*", default=list(DEFAULT_PATHS), help="files or directories"
    )
    parser.add_argument(
        "--list-audited",
        action="store_true",
        help="print every layout-ok site grouped by reason prefix",
    )
    args = parser.parse_args(argv)
    if args.list_audited:
        for line in audited_sites(args.paths):
            print(line)
        return 0
    found = violations(args.paths)
    for line in found:
        print(line)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
