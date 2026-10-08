"""Scarecrow Python sources that static tests scan, whatever their file layout.

A module is named by its repository path without ``.py``: ``"scarecrow/app"``,
``"tests/test_startup"``. Unsplit, it is one file (``scarecrow/app.py``). Split, it is
either a package (``scarecrow/app/__init__.py`` and its submodules) or, for a test file,
topic files ``tests/test_startup_<topic>.py`` plus an optional
``tests/_startup_support.py``. Every reader returns the whole module in either layout,
so a check written against the single file keeps covering every line after a split. A
module with no files raises ``FileNotFoundError``; no reader returns part of a module.

This is the Python counterpart of ``tests/mac_source.py``.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def module_files(module: str) -> list[Path]:
    """Every file of ``module`` in path order: the single file, or the split's files."""
    single = ROOT / f"{module}.py"
    if single.is_file():
        return [single]
    package = ROOT / module
    if (package / "__init__.py").is_file():
        return sorted(package.rglob("*.py"))
    folder, name = package.parent, package.name
    topics = sorted(folder.glob(f"{name}_*.py")) if name.startswith("test_") else []
    if topics:
        support = folder / f"_{name.removeprefix('test_')}_support.py"
        return [*topics, support] if support.is_file() else topics
    raise FileNotFoundError(f"no source files for {module}")


def module_text(module: str) -> str:
    """The module's source as one text, its files joined in path order."""
    return "\n".join(path.read_text(encoding="utf-8") for path in module_files(module))


def _is_type_checking_imports(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.If)
        and "TYPE_CHECKING" in ast.unparse(node.test)
        and not node.orelse
        and all(isinstance(stmt, (ast.Import, ast.ImportFrom)) for stmt in node.body)
    )


def code_line_count(module: str) -> int:
    """Lines of ``module`` without the boilerplate a split repeats in every file.

    Import statements, ``if TYPE_CHECKING:`` import blocks and module docstrings are not
    counted, so a size budget measures the same code whether the module is one file or a
    package whose every file carries its own imports and docstring.
    """
    total = 0
    for path in module_files(module):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        skipped = 0
        for index, node in enumerate(tree.body):
            docstring = (
                index == 0
                and isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            )
            if (
                docstring
                or isinstance(node, (ast.Import, ast.ImportFrom))
                or _is_type_checking_imports(node)
            ):
                skipped += (node.end_lineno or node.lineno) - node.lineno + 1
        total += len(text.splitlines()) - skipped
    return total


def module_trees(module: str) -> list[tuple[Path, ast.Module]]:
    """One parsed tree per file of ``module``, in path order."""
    return [
        (path, ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        for path in module_files(module)
    ]


def module_tree(module: str) -> ast.Module:
    """One tree holding every file's top-level statements, in path order."""
    body = [node for _, tree in module_trees(module) for node in tree.body]
    return ast.Module(body=body, type_ignores=[])


def function_sources(module: str, name: str) -> list[str]:
    """The source of every function or method named ``name`` in ``module``."""
    found: list[str] = []
    for path, tree in module_trees(module):
        text = path.read_text(encoding="utf-8")
        found += [
            ast.get_source_segment(text, node) or ""
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name == name
        ]
    return found


def class_defs(module: str, name: str) -> list[ast.ClassDef]:
    """``class <name>`` first, then every base class that ``module`` itself defines.

    A split moves methods of a large class into mixin classes that the class then
    inherits, so its original body is the class plus those bases, found recursively.
    Bases from other modules (Textual's ``App``, another module's mixin) are left out.
    Raises ``AssertionError`` unless each class is defined once at top level.
    """
    classes: dict[str, list[ast.ClassDef]] = {}
    for _, tree in module_trees(module):
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                classes.setdefault(node.name, []).append(node)
    found: list[ast.ClassDef] = []
    queue = [name]
    while queue:
        nodes = classes.get(queue[0], [])
        if len(nodes) != 1:
            raise AssertionError(
                f"{module} defines class {queue[0]} {len(nodes)} times"
            )
        queue.pop(0)
        if nodes[0] in found:
            continue
        found.append(nodes[0])
        queue += [
            base.id
            for base in nodes[0].bases
            if isinstance(base, ast.Name) and base.id in classes
        ]
    return found


def class_methods(
    module: str, name: str
) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Return inherited methods and direct local ``Class.method`` aliases."""
    methods = [
        item
        for node in class_defs(module, name)
        for item in node.body
        if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    # Native composition also assigns Class.method directly on the owner.
    # Those methods are real owner entry points even without mixin inheritance.
    classes = {
        node.name: node
        for node in module_tree(module).body
        if isinstance(node, ast.ClassDef)
    }
    for node in class_defs(module, name):
        for item in node.body:
            if not isinstance(item, ast.Assign):
                continue
            value = item.value
            if not (
                isinstance(value, ast.Attribute)
                and isinstance(value.value, ast.Name)
                and value.value.id in classes
            ):
                continue
            methods.extend(
                method
                for method in classes[value.value.id].body
                if isinstance(method, ast.FunctionDef | ast.AsyncFunctionDef)
                and method.name == value.attr
                and not any(
                    ast.dump(existing, include_attributes=False)
                    == ast.dump(method, include_attributes=False)
                    for existing in methods
                )
            )
    return methods
