"""
Brand-asset catalog completeness and the signed arm64 bridge-launcher argv contract.
"""

import json
import os
import re
import struct
import subprocess
from pathlib import Path

from tests._native_mvp_contract_support import PROJECT, ROOT

NATIVE_BRIDGE_LAUNCHER = ROOT / "scripts" / "native_bridge_launch.sh"


BRAND_SOURCE = ROOT / "design" / "brand" / "scarecrow-mark.svg"
BRAND_APP_ICON = ROOT / "design" / "brand" / "scarecrow-app-icon.png"
BRAND_WORDMARK = ROOT / "design" / "brand" / "scarecrow-wordmark.svg"
BRAND_GENERATOR = ROOT / "scripts" / "generate_brand_assets.sh"
README_BRAND_ICON = ROOT / "assets" / "scarecrow-icon.svg"
IOS_ASSETS = ROOT / "native" / "ScarecrowiOS" / "Assets.xcassets"
MAC_ASSETS = ROOT / "native" / "ScarecrowMac" / "Assets.xcassets"
IOS_APP_ICON = IOS_ASSETS / "AppIcon.appiconset" / "AppIcon.png"
MAC_APP_ICON_RESIZES = {
    "icon_16x16.png": 16,
    "icon_16x16@2x.png": 32,
    "icon_32x32.png": 32,
    "icon_32x32@2x.png": 64,
    "icon_128x128.png": 128,
    "icon_128x128@2x.png": 256,
    "icon_256x256.png": 256,
    "icon_256x256@2x.png": 512,
    "icon_512x512.png": 512,
    "icon_512x512@2x.png": 1024,
}


def png_dimensions(path: Path) -> tuple[int, int]:
    """Return PNG pixel dimensions without adding an image-library dependency."""
    data = path.read_bytes()[:24]
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"Not a PNG: {path}"
    assert data[12:16] == b"IHDR", f"Missing PNG IHDR: {path}"
    return struct.unpack(">II", data[16:24])


def png_color_type(path: Path) -> int:
    """Return the PNG IHDR color type; 4 and 6 carry an alpha channel."""
    data = path.read_bytes()[:26]
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"Not a PNG: {path}"
    return data[25]


def deterministic_icon_resize(source: Path, size: int) -> bytes:
    """Return the canonical ImageMagick PNG resize for a Mac app-icon slot."""
    result = subprocess.run(
        [
            "magick",
            str(source),
            "-resize",
            f"{size}x{size}",
            "-strip",
            "-define",
            "png:exclude-chunk=date,time",
            "png:-",
        ],
        check=True,
        capture_output=True,
    )
    return result.stdout


def deterministic_launcher_icon(source: Path) -> bytes:
    """Return the canonical 1024px launcher master derived from the PNG source."""
    result = subprocess.run(
        [
            "magick",
            str(source),
            "-resize",
            "1024x1024^",
            "-gravity",
            "center",
            "-extent",
            "1024x1024",
            "-strip",
            "-define",
            "png:exclude-chunk=date,time",
            "png:-",
        ],
        check=True,
        capture_output=True,
    )
    return result.stdout


def deterministic_mac_icon_master(source: Path, directory: Path) -> Path:
    """Build the rounded 824px icon centered on the Mac catalog's 1024px canvas."""
    rounded = directory / "mac-rounded.png"
    master = directory / "mac-master.png"
    subprocess.run(
        [
            "magick",
            str(source),
            "-resize",
            "824x824",
            "(",
            "-size",
            "824x824",
            "xc:none",
            "-fill",
            "white",
            "-draw",
            "roundrectangle 0,0 823,823 185,185",
            ")",
            "-alpha",
            "off",
            "-compose",
            "CopyOpacity",
            "-composite",
            str(rounded),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "magick",
            "-size",
            "1024x1024",
            "xc:none",
            str(rounded),
            "-gravity",
            "center",
            "-compose",
            "over",
            "-composite",
            str(master),
        ],
        check=True,
        capture_output=True,
    )
    return master


def png_alpha_at(path: Path, x: int, y: int) -> float:
    """Return one pixel's normalized alpha using the required asset tool."""
    result = subprocess.run(
        ["magick", str(path), "-format", f"%[fx:p{{{x},{y}}}.a]", "info:"],
        check=True,
        capture_output=True,
        text=True,
    )
    return float(result.stdout)


def png_rgb_at(path: Path, x: int, y: int) -> tuple[int, int, int]:
    """Return a decoded RGB pixel from an opaque PNG."""
    result = subprocess.run(
        ["magick", str(path), "-format", f"%[pixel:p{{{x},{y}}}]", "info:"],
        check=True,
        capture_output=True,
        text=True,
    )
    match = re.fullmatch(r"s?rgb\((\d+),(\d+),(\d+)\)", result.stdout)
    assert match is not None, f"Unexpected RGB pixel representation: {result.stdout}"
    return tuple(int(component) for component in match.groups())


def test_native_brand_assets_are_owned_and_catalog_complete(tmp_path: Path) -> None:
    """Both clients must compile the approved launcher art and owned UI mark."""
    source = BRAND_SOURCE.read_text()
    wordmark = BRAND_WORDMARK.read_text()
    assert "<image" not in source, "The SVG master must not embed a raster crop."
    banned_fragments = (
        "<filter",
        "<linearGradient",
        "<radialGradient",
        "<pattern",
        "data:image/",
    )
    for banned in banned_fragments:
        assert banned not in source
    assert "wheat sprig" in source
    assert png_dimensions(BRAND_APP_ICON)[0] >= 1024
    assert png_dimensions(BRAND_APP_ICON)[0] == png_dimensions(BRAND_APP_ICON)[1]
    assert 'viewBox="0 0 2000 420"' in wordmark
    assert "font-family=\"'Bodoni 72', Didot, serif\"" in wordmark
    assert 'letter-spacing="32"' in wordmark
    assert BRAND_GENERATOR.stat().st_mode & 0o111
    assert README_BRAND_ICON.read_text() == source

    project = PROJECT.read_text()
    assert project.count("ASSETCATALOG_COMPILER_APPICON_NAME = AppIcon") == 4

    ios_icon_set = IOS_ASSETS / "AppIcon.appiconset"
    ios_contents = json.loads((ios_icon_set / "Contents.json").read_text())
    ios_files = {image["filename"] for image in ios_contents["images"]}
    assert ios_files == {"AppIcon.png", "AppIcon-dark.png", "AppIcon-tinted.png"}
    for filename in ios_files:
        icon = ios_icon_set / filename
        assert png_dimensions(icon) == (1024, 1024)
        assert png_color_type(icon) not in {4, 6}, f"iOS app icon has alpha: {filename}"
        payload = icon.read_bytes()
        assert b"tIME" not in payload and b"date:" not in payload
    launcher_icon = ios_icon_set / "AppIcon.png"
    assert launcher_icon.read_bytes() == deterministic_launcher_icon(BRAND_APP_ICON)
    dark_launcher = ios_icon_set / "AppIcon-dark.png"
    assert dark_launcher.read_bytes() == launcher_icon.read_bytes()
    launcher_field = png_rgb_at(launcher_icon, 8, 8)
    charcoal = (0x17, 0x19, 0x1C)
    assert all(
        abs(actual - expected) <= 8
        for actual, expected in zip(launcher_field, charcoal, strict=True)
    )

    mac_icon_set = MAC_ASSETS / "AppIcon.appiconset"
    mac_contents = json.loads((mac_icon_set / "Contents.json").read_text())
    assert {image["filename"] for image in mac_contents["images"]} == set(
        MAC_APP_ICON_RESIZES
    )
    mac_master = deterministic_mac_icon_master(IOS_APP_ICON, tmp_path)
    for image in mac_contents["images"]:
        point_size = int(image["size"].split("x", maxsplit=1)[0])
        scale = int(image["scale"].removesuffix("x"))
        expected = point_size * scale
        icon = mac_icon_set / image["filename"]
        assert png_dimensions(icon) == (expected, expected)
        assert expected == MAC_APP_ICON_RESIZES[image["filename"]]
        assert png_alpha_at(icon, 0, 0) == 0.0, (
            f"Mac app icon lost rounded inset: {image['filename']}"
        )
        assert png_alpha_at(icon, expected // 2, expected // 2) == 1.0
        assert icon.read_bytes() == deterministic_icon_resize(mac_master, expected)
        payload = icon.read_bytes()
        assert b"tIME" not in payload and b"date:" not in payload

    assert not (IOS_ASSETS / "BrandMark.imageset").exists()
    brand_set = MAC_ASSETS / "BrandMark.imageset"
    contents = json.loads((brand_set / "Contents.json").read_text())
    assert contents["properties"]["preserves-vector-representation"] is True
    assert (brand_set / "scarecrow-mark.svg").read_text() == source
    dark_mark = (brand_set / "scarecrow-mark-dark.svg").read_text()
    assert "#d2b48c" in dark_mark
    assert "#17191c" in dark_mark
    assert "#1a1511" not in dark_mark

    generator = BRAND_GENERATOR.read_text()
    assert 'app_icon="$repo_root/design/brand/scarecrow-app-icon.png"' in generator
    assert 'cp "$brand_tmp/app-master.png"' in generator
    assert "mac-small-master" not in generator
    assert generator.count("-strip") >= 3
    assert "for size in 16 32 64 128 256 512 1024" in generator


def test_native_bridge_launcher_uses_system_signed_arm64_transport() -> None:
    """The repository launcher must force the native bridge through arm64 Python."""
    launcher = NATIVE_BRIDGE_LAUNCHER.read_text()
    for exact in (
        'exec /usr/bin/arch -arm64 "$PYTHON" -m scarecrow.native_bridge "$@"',
        'exec /usr/bin/arch -arm64 "$PYTHON" -m scarecrow.native_bridge '
        '--socket "$SOCKET_PATH" "$@"',
    ):
        assert exact in launcher


def _launcher_argv(*args: str) -> list[str]:
    """Return the argv the launcher would exec, without executing anything.

    ``exec`` is replaced by ``printf`` so the script's own resolution logic is
    what is measured — a test that re-implemented the branch here would pass
    against a launcher that had none.
    """
    # ``exec`` would replace this shell; printing and exiting keeps the
    # script's own branch selection intact while making argv observable.
    # The trailing exit matters: without it the first branch prints and then
    # falls through to the second, which is exactly the duplicate this test
    # exists to detect.
    source = re.sub(
        r"^(\s*)exec (/usr/bin/arch.*)$",
        r"\1printf '%s\\n' \2; exit 0",
        NATIVE_BRIDGE_LAUNCHER.read_text(),
        flags=re.M,
    )
    # Written beside the real launcher: the script resolves ROOT from its own
    # path and refuses to run outside the repository venv, so a copy in the
    # system temp directory would exit 78 before reaching the argv branch.
    script = NATIVE_BRIDGE_LAUNCHER.with_name(
        f".native_bridge_launch_argv_{os.getpid()}.sh"
    )
    try:
        script.write_text(source, encoding="utf-8")
        result = subprocess.run(
            ["bash", str(script), *args],
            capture_output=True,
            text=True,
            check=True,
            env={
                **os.environ,
                "SCARECROW_BRIDGE_SOCKET": "/tmp/scarecrow-test-default.sock",
            },
        )
    finally:
        script.unlink(missing_ok=True)
    return result.stdout.split()


def test_launcher_supplies_the_default_socket_when_none_is_given() -> None:
    argv = _launcher_argv()
    assert argv.count("--socket") == 1
    assert argv[argv.index("--socket") + 1] == "/tmp/scarecrow-test-default.sock"


def test_launcher_passes_one_explicit_socket_through_unduplicated() -> None:
    """The Mac client launches this wrapper with its own --socket.

    The wrapper used to append its default as well, so the bridge received the
    flag twice and bound whichever argparse resolved last — the endpoint the
    client polled and the one the bridge created could then differ.
    """
    argv = _launcher_argv("--socket", "/tmp/scarecrow-client.sock")
    assert argv.count("--socket") == 1
    assert argv[argv.index("--socket") + 1] == "/tmp/scarecrow-client.sock"
    assert "/tmp/scarecrow-test-default.sock" not in argv

    joined = _launcher_argv("--socket=/tmp/scarecrow-joined.sock")
    assert joined.count("--socket") == 0
    assert "--socket=/tmp/scarecrow-joined.sock" in joined
    assert "/tmp/scarecrow-test-default.sock" not in joined
