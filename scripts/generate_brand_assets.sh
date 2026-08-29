#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
source_mark="$repo_root/design/brand/scarecrow-mark.svg"
small_mark="$repo_root/design/brand/scarecrow-mark-small.svg"
ios_catalog="$repo_root/native/ScarecrowiOS/Assets.xcassets"
mac_catalog="$repo_root/native/ScarecrowMac/Assets.xcassets"
brand_tmp="$(mktemp -d "${TMPDIR:-/tmp}/scarecrow-brand.XXXXXX")"
trap 'rm -rf "$brand_tmp"' EXIT

command -v magick >/dev/null || { echo "ImageMagick is required" >&2; exit 1; }

sed 's/#1a1913/#d2b48c/g; s/#f5ede0/#1a1511/g' "$source_mark" > "$brand_tmp/mark-dark.svg"
sed 's/#1a1913/#303030/g; s/#f5ede0/#e6e6e6/g' "$source_mark" > "$brand_tmp/mark-tinted.svg"

cp "$source_mark" "$mac_catalog/BrandMark.imageset/scarecrow-mark.svg"
cp "$brand_tmp/mark-dark.svg" "$mac_catalog/BrandMark.imageset/scarecrow-mark-dark.svg"
cp "$source_mark" "$repo_root/assets/scarecrow-icon.svg"

magick -background none "$source_mark" -resize 760x760 "$brand_tmp/mark-light.png"
magick -background none "$brand_tmp/mark-dark.svg" -resize 760x760 "$brand_tmp/mark-dark.png"
magick -background none "$brand_tmp/mark-tinted.svg" -resize 760x760 "$brand_tmp/mark-tinted.png"
magick -background none "$small_mark" -resize 700x700 "$brand_tmp/mark-small.png"

magick -size 1024x1024 xc:'#f5ede0' "$brand_tmp/mark-light.png" -gravity center -geometry +0-36 -compose over -composite -strip -define png:exclude-chunk=date,time "$ios_catalog/AppIcon.appiconset/AppIcon.png"
magick -size 1024x1024 xc:'#1a1511' "$brand_tmp/mark-dark.png" -gravity center -geometry +0-36 -compose over -composite -strip -define png:exclude-chunk=date,time "$ios_catalog/AppIcon.appiconset/AppIcon-dark.png"
magick -size 1024x1024 xc:'#e6e6e6' "$brand_tmp/mark-tinted.png" -gravity center -geometry +0-36 -compose over -composite -strip -define png:exclude-chunk=date,time "$ios_catalog/AppIcon.appiconset/AppIcon-tinted.png"

magick -size 1024x1024 xc:none -fill '#1a1511' -draw 'roundrectangle 100,100 924,924 185,185' "$brand_tmp/mark-dark.png" -gravity center -geometry +0-36 -compose over -composite "$brand_tmp/mac-master.png"
magick -size 1024x1024 xc:none -fill '#1a1511' -draw 'roundrectangle 100,100 924,924 185,185' "$brand_tmp/mark-small.png" -gravity center -geometry +0-18 -compose over -composite "$brand_tmp/mac-small-master.png"
for size in 16 32 64 128 256 512 1024; do
  magick "$brand_tmp/mac-master.png" -resize "${size}x${size}" -strip -define png:exclude-chunk=date,time "$brand_tmp/mac-${size}.png"
done
magick "$brand_tmp/mac-small-master.png" -resize 16x16 -strip -define png:exclude-chunk=date,time "$brand_tmp/mac-small-16.png"
magick "$brand_tmp/mac-small-master.png" -resize 32x32 -strip -define png:exclude-chunk=date,time "$brand_tmp/mac-small-32.png"
cp "$brand_tmp/mac-small-16.png" "$mac_catalog/AppIcon.appiconset/icon_16x16.png"
cp "$brand_tmp/mac-small-32.png" "$mac_catalog/AppIcon.appiconset/icon_16x16@2x.png"
cp "$brand_tmp/mac-small-32.png" "$mac_catalog/AppIcon.appiconset/icon_32x32.png"
cp "$brand_tmp/mac-64.png" "$mac_catalog/AppIcon.appiconset/icon_32x32@2x.png"
cp "$brand_tmp/mac-128.png" "$mac_catalog/AppIcon.appiconset/icon_128x128.png"
cp "$brand_tmp/mac-256.png" "$mac_catalog/AppIcon.appiconset/icon_128x128@2x.png"
cp "$brand_tmp/mac-256.png" "$mac_catalog/AppIcon.appiconset/icon_256x256.png"
cp "$brand_tmp/mac-512.png" "$mac_catalog/AppIcon.appiconset/icon_256x256@2x.png"
cp "$brand_tmp/mac-512.png" "$mac_catalog/AppIcon.appiconset/icon_512x512.png"
cp "$brand_tmp/mac-1024.png" "$mac_catalog/AppIcon.appiconset/icon_512x512@2x.png"

echo "Generated Scarecrow brand assets" >&2
