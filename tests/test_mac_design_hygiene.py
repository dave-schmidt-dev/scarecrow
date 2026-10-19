"""Keep every Mac Swift source on the accepted button and spacing tokens."""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MAC_ROOT = ROOT / "native" / "ScarecrowMac"
SPACING = re.compile(
    r"\b(?:spacing|horizontalSpacing|verticalSpacing)\s*:\s*([+-]?\s*(?:"
    r"0[xX][0-9a-fA-F_]+(?:\.[0-9a-fA-F_]+)?(?:[pP][+-]?[0-9_]+)?"
    r"|0[bB][01_]+|0[oO][0-7_]+"
    r"|[0-9][0-9_]*(?:\.[0-9_]+)?(?:[eE][+-]?[0-9_]+)?))\b"
)
PROMINENT = re.compile(r"\.\s*borderedProminent\b|\bBorderedProminentButtonStyle\b")
STRING_START = re.compile(r'(#*)("""|")')


def swift_code(source: str) -> str:
    """Mask nested Swift comments while preserving strings and line numbers."""
    result = list(source)
    index = 0
    while index < len(source):
        start = index
        if source.startswith("//", index):
            end = source.find("\n", index)
            index = len(source) if end < 0 else end
        elif source.startswith("/*", index):
            depth = 1
            index += 2
            while index < len(source) and depth:
                if source.startswith("/*", index):
                    depth += 1
                    index += 2
                elif source.startswith("*/", index):
                    depth -= 1
                    index += 2
                else:
                    index += 1
        elif match := STRING_START.match(source, index):
            hashes, quote = match.groups()
            index = match.end()
            while index < len(source):
                if source.startswith("\\" + hashes, index):
                    index += len(hashes) + 2
                elif source.startswith(quote + hashes, index):
                    index += len(quote + hashes)
                    break
                else:
                    index += 1
            continue
        else:
            index += 1
            continue
        result[start:index] = [
            "\n" if char == "\n" else " " for char in source[start:index]
        ]
    return "".join(result)


def nonzero_literal(literal: str) -> bool:
    """Recognize Swift decimal and radix literals without treating zero as drift."""
    number = re.sub(r"[\s_]", "", literal).lower()
    unsigned = number.lstrip("+-")
    if unsigned.startswith("0x"):
        return any(char not in "0." for char in unsigned[2:].split("p")[0])
    if unsigned.startswith(("0b", "0o")):
        return int(number, 0) != 0
    return Decimal(number) != 0


def design_violations(root: Path) -> list[str]:
    """Scan all nested Swift files, including newly added views without a list."""
    files = sorted(root.rglob("*.swift"))
    assert files, f"No Swift sources found under {root}"
    violations = []
    for path in files:
        code = swift_code(path.read_text(encoding="utf-8"))
        matches = list(PROMINENT.finditer(code))
        matches.extend(
            match for match in SPACING.finditer(code) if nonzero_literal(match[1])
        )
        for match in sorted(matches, key=lambda item: item.start()):
            line = code.count("\n", 0, match.start()) + 1
            violations.append(f"{path.relative_to(root)}:{line}: {match[0]}")
    return violations


def test_mac_sources_use_design_tokens() -> None:
    assert not (violations := design_violations(MAC_ROOT)), "\n".join(violations)


@pytest.mark.parametrize(
    "code",
    [
        "VStack(spacing: 6) {}",
        "HStack(spacing:\n -2.5) {}",
        "LazyVGrid(columns: [], spacing: +1e1) {}",
        "VStack(spacing: 0x6) {}",
        "VStack(spacing: 0b110) {}",
        "VStack(spacing: 0o6) {}",
        'Button("Save") {}.buttonStyle(.borderedProminent)',
        'Button("Save") {}.buttonStyle(BorderedProminentButtonStyle())',
        "Grid(horizontalSpacing: 8) {}",
        "Grid(verticalSpacing:\n -2.5) {}",
        "Grid(horizontalSpacing: 0x6) {}",
    ],
)
def test_scan_rejects_drift_in_new_nested_views(tmp_path: Path, code: str) -> None:
    view = tmp_path / "Views" / "New" / "NewView.swift"
    view.parent.mkdir(parents=True)
    view.write_text(code, encoding="utf-8")
    violations = design_violations(tmp_path)
    assert len(violations) == 1
    assert violations[0].startswith("Views/New/NewView.swift:1:")


def test_scan_allows_tokens_zero_and_ignores_comments(tmp_path: Path) -> None:
    source = '''
    // VStack(spacing: 6) {}.buttonStyle(.borderedProminent)
    /* spacing: 6 /* nested */ .borderedProminent */
    let url = "https://example.invalid" // spacing: 6
    let help = #"https://example.invalid /* text */"# // spacing: 6
    let example = """https://example.invalid /* text */""" // spacing: 6
    VStack(spacing: 0) {}
    HStack(spacing: 0.0) {}
    HStack(spacing: -0e2) {}
    HStack(spacing: 0x0) {}
    HStack(spacing: ScarecrowDesign.Spacing.s) {}
    Grid(horizontalSpacing: 0, verticalSpacing: 0.0) {}
    Grid(horizontalSpacing: ScarecrowDesign.Spacing.s) {}
    '''
    (tmp_path / "View.swift").write_text(source, encoding="utf-8")
    assert design_violations(tmp_path) == []


def test_scan_reports_code_after_nested_comments_and_strings(tmp_path: Path) -> None:
    (tmp_path / "View.swift").write_text(
        '/* outer /* nested */ end */\nlet url = "https://example.invalid"\n'
        "VStack(spacing: 6) {}.buttonStyle(.borderedProminent)\n",
        encoding="utf-8",
    )
    assert design_violations(tmp_path) == [
        "View.swift:3: spacing: 6",
        "View.swift:3: .borderedProminent",
    ]


def test_scan_reports_each_grid_spacing_axis(tmp_path: Path) -> None:
    (tmp_path / "View.swift").write_text(
        "Grid(horizontalSpacing: 8, verticalSpacing: 6) {}\n", encoding="utf-8"
    )
    assert design_violations(tmp_path) == [
        "View.swift:1: horizontalSpacing: 8",
        "View.swift:1: verticalSpacing: 6",
    ]


def test_dead_destinations_are_removed_from_shared_enum_and_mac_shell() -> None:
    for relative in (
        "native/ScarecrowShared/ScarecrowDesign.swift",
        "native/ScarecrowMac/Views/ScarecrowMacContentView.swift",
    ):
        source = swift_code((ROOT / relative).read_text(encoding="utf-8"))
        assert not re.search(r"\bcase\s+(?:inputs|connections)\b", source), relative
        assert not re.search(r"\.(?:inputs|connections)\b", source), relative


# Section-font text that is a message or a name, not a section title.
SECTION_FONT_NON_HEADERS = (
    'Text("No transcript yet")',
    "Text(viewModel.turn.speakerName)",
)


def test_mac_section_titles_carry_the_header_trait() -> None:
    """Every section-font title is a VoiceOver heading (audit round 2 section A)."""
    missing: list[str] = []
    for path in sorted(MAC_ROOT.rglob("*.swift")):
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines):
            if "ScarecrowFont.section" not in line:
                continue
            context = "\n".join(lines[max(0, number - 1) : number + 1])
            if any(name in context for name in SECTION_FONT_NON_HEADERS):
                continue
            if not any(".isHeader" in later for later in lines[number : number + 6]):
                missing.append(f"{path.relative_to(ROOT)}:{number + 1}")
    assert not missing, f"Section titles without .isHeader: {missing}"
