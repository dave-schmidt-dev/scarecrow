"""Layout-agnostic source readers (tests/python_source.py) fail closed."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests import python_source


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(python_source, "ROOT", tmp_path)
    return tmp_path


def test_single_file_is_the_whole_module(root: Path) -> None:
    _write(root, "scarecrow/mod.py", "A = 1\n")
    assert python_source.module_files("scarecrow/mod") == [root / "scarecrow/mod.py"]
    assert python_source.module_text("scarecrow/mod") == "A = 1\n"


def test_package_reads_every_submodule_in_path_order(root: Path) -> None:
    _write(root, "scarecrow/mod/__init__.py", "from .b import B\n")
    _write(root, "scarecrow/mod/b.py", "B = 2\n")
    _write(root, "scarecrow/mod/a.py", "A = 1\n")
    files = python_source.module_files("scarecrow/mod")
    assert [path.name for path in files] == ["__init__.py", "a.py", "b.py"]
    text = python_source.module_text("scarecrow/mod")
    assert "A = 1" in text and "B = 2" in text
    names = [
        node.targets[0].id
        for node in python_source.module_tree("scarecrow/mod").body
        if isinstance(node, ast.Assign)
    ]
    assert names == ["A", "B"]


def test_split_test_file_reads_topics_and_support(root: Path) -> None:
    _write(root, "tests/test_thing_one.py", "def test_one(): ...\n")
    _write(root, "tests/test_thing_two.py", "def test_two(): ...\n")
    _write(root, "tests/_thing_support.py", "HELPER = 1\n")
    files = python_source.module_files("tests/test_thing")
    assert [path.name for path in files] == [
        "test_thing_one.py",
        "test_thing_two.py",
        "_thing_support.py",
    ]


def test_code_line_count_ignores_per_file_boilerplate(root: Path) -> None:
    body = "def f() -> int:\n    return 1\n"
    _write(root, "scarecrow/one.py", '"""Doc."""\n\nimport os\n\n' + body)
    _write(root, "scarecrow/two/__init__.py", '"""Doc."""\n\nfrom .a import f\n')
    _write(
        root,
        "scarecrow/two/a.py",
        '"""Part."""\n\nfrom typing import TYPE_CHECKING\n\n'
        "if TYPE_CHECKING:\n    import os\n\n" + body,
    )
    assert python_source.code_line_count("scarecrow/one") == 4
    assert python_source.code_line_count("scarecrow/two") == 1 + 5
    _write(root, "scarecrow/three.py", "if TYPE_CHECKING:\n    X = 1\n")
    assert python_source.code_line_count("scarecrow/three") == 2


def test_missing_module_raises(root: Path) -> None:
    with pytest.raises(FileNotFoundError):
        python_source.module_text("scarecrow/absent")
    with pytest.raises(FileNotFoundError):
        python_source.module_text("tests/test_absent")


def test_class_defs_follow_local_mixins_only(root: Path) -> None:
    _write(root, "scarecrow/mod/__init__.py", "from .core import Big\n")
    _write(
        root,
        "scarecrow/mod/mixins.py",
        "class _Rest:\n    def rest(self): ...\n\n\n"
        "class _Part(_Rest):\n    def part(self): ...\n",
    )
    _write(
        root,
        "scarecrow/mod/core.py",
        "from textual.app import App\n\n\n"
        "class Big(_Part, App):\n    def own(self): ...\n",
    )
    names = [node.name for node in python_source.class_defs("scarecrow/mod", "Big")]
    assert names == ["Big", "_Part", "_Rest"]
    methods = python_source.class_methods("scarecrow/mod", "Big")
    assert sorted(method.name for method in methods) == ["own", "part", "rest"]


def test_class_defs_reject_missing_or_duplicate_classes(root: Path) -> None:
    _write(root, "scarecrow/mod/__init__.py", "")
    _write(root, "scarecrow/mod/a.py", "class Twice: ...\n")
    _write(root, "scarecrow/mod/b.py", "class Twice: ...\n")
    with pytest.raises(AssertionError):
        python_source.class_defs("scarecrow/mod", "Twice")
    with pytest.raises(AssertionError):
        python_source.class_defs("scarecrow/mod", "Absent")


def test_function_sources_find_every_definition(root: Path) -> None:
    _write(root, "scarecrow/mod/__init__.py", "")
    _write(
        root, "scarecrow/mod/a.py", "class A:\n    def go(self):\n        return 1\n"
    )
    _write(root, "scarecrow/mod/b.py", "def go():\n    return 2\n")
    sources = python_source.function_sources("scarecrow/mod", "go")
    assert len(sources) == 2
    assert "return 1" in sources[0] and "return 2" in sources[1]
