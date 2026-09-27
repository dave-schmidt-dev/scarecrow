#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
source_mark="$repo_root/design/brand/scarecrow-mark.svg"
app_icon="$repo_root/design/brand/scarecrow-app-icon.png"
ios_catalog="$repo_root/native/ScarecrowiOS/Assets.xcassets"
mac_catalog="$repo_root/native/ScarecrowMac/Assets.xcassets"
brand_tmp=''
cleanup() {
  [[ -z "$brand_tmp" ]] || rm -rf -- "$brand_tmp"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
brand_tmp="$(mktemp -d "${TMPDIR:-/tmp}/scarecrow-brand.XXXXXX")"

command -v magick >/dev/null || { echo "ImageMagick is required" >&2; exit 1; }
test -f "$app_icon" || { echo "Approved app-icon master is missing" >&2; exit 1; }

sed 's/#1a1913/#d2b48c/g; s/#f5ede0/#1a1511/g' "$source_mark" > "$brand_tmp/mark-dark.svg"
sed 's/#1a1913/#303030/g; s/#f5ede0/#e6e6e6/g' "$source_mark" > "$brand_tmp/mark-tinted.svg"

cp "$source_mark" "$mac_catalog/BrandMark.imageset/scarecrow-mark.svg"
cp "$brand_tmp/mark-dark.svg" "$mac_catalog/BrandMark.imageset/scarecrow-mark-dark.svg"
cp "$source_mark" "$repo_root/assets/scarecrow-icon.svg"

magick "$app_icon" -resize '1024x1024^' -gravity center -extent 1024x1024 \
  -strip -define png:exclude-chunk=date,time "$brand_tmp/app-master.png"
cp "$brand_tmp/app-master.png" "$ios_catalog/AppIcon.appiconset/AppIcon.png"
cp "$brand_tmp/app-master.png" "$ios_catalog/AppIcon.appiconset/AppIcon-dark.png"
magick "$brand_tmp/app-master.png" -colorspace Gray -contrast-stretch 1%x1% \
  -strip -define png:exclude-chunk=date,time "$ios_catalog/AppIcon.appiconset/AppIcon-tinted.png"

magick "$brand_tmp/app-master.png" -resize 824x824 \
  \( -size 824x824 xc:none -fill white -draw 'roundrectangle 0,0 823,823 185,185' \) \
  -alpha off -compose CopyOpacity -composite "$brand_tmp/mac-rounded.png"
magick -size 1024x1024 xc:none "$brand_tmp/mac-rounded.png" -gravity center \
  -compose over -composite "$brand_tmp/mac-master.png"
for size in 16 32 64 128 256 512 1024; do
  magick "$brand_tmp/mac-master.png" -resize "${size}x${size}" -strip -define png:exclude-chunk=date,time "$brand_tmp/mac-${size}.png"
done
cp "$brand_tmp/mac-16.png" "$mac_catalog/AppIcon.appiconset/icon_16x16.png"
cp "$brand_tmp/mac-32.png" "$mac_catalog/AppIcon.appiconset/icon_16x16@2x.png"
cp "$brand_tmp/mac-32.png" "$mac_catalog/AppIcon.appiconset/icon_32x32.png"
cp "$brand_tmp/mac-64.png" "$mac_catalog/AppIcon.appiconset/icon_32x32@2x.png"
cp "$brand_tmp/mac-128.png" "$mac_catalog/AppIcon.appiconset/icon_128x128.png"
cp "$brand_tmp/mac-256.png" "$mac_catalog/AppIcon.appiconset/icon_128x128@2x.png"
cp "$brand_tmp/mac-256.png" "$mac_catalog/AppIcon.appiconset/icon_256x256.png"
cp "$brand_tmp/mac-512.png" "$mac_catalog/AppIcon.appiconset/icon_256x256@2x.png"
cp "$brand_tmp/mac-512.png" "$mac_catalog/AppIcon.appiconset/icon_512x512.png"
cp "$brand_tmp/mac-1024.png" "$mac_catalog/AppIcon.appiconset/icon_512x512@2x.png"

echo "Generated Scarecrow brand assets" >&2
