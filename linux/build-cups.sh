#!/bin/sh
# Build upstream's CUPS filter (cups/rastertotspl.c) and a Linux PPD into linux/build/.
# Needs: build-essential, libcups2-dev, libcupsimage2-dev.
#
#   Y_DPI  vertical resolution of the PPD's default page (default 200). A 4x6 label
#          is then 6 * Y_DPI rows, at the printer's 8 rows/mm: 200 -> 1200 rows =
#          150 mm, which fits the ~151 mm this RW403B can actually print (see the
#          README's Calibration section). This is a fit-to-label setting, not a
#          feed correction: over Bluetooth the feed is exact (ble_feed_scale 1.0).
#          Upstream's Makefile takes it as FEED_SCALE = 203 / Y_DPI.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=$(dirname "$here")
out="$here/build"
Y_DPI=${Y_DPI:-200}
case "$Y_DPI" in
  '' | *[!0-9]*) echo "error: Y_DPI must be a whole number of dots per inch (got '$Y_DPI')" >&2; exit 1 ;;
esac
# Upstream's Makefile accepts FEED_SCALE 0.90..1.10, i.e. Y_DPI 185..225.
if [ "$Y_DPI" -lt 185 ] || [ "$Y_DPI" -gt 225 ]; then
  echo "error: Y_DPI must be 185..225 (got $Y_DPI)" >&2; exit 1
fi
scale=$(awk -v y="$Y_DPI" 'BEGIN { printf "%.6f", 203 / y }')
mkdir -p "$out"

${CC:-gcc} -O2 -g -Wall -Wextra -Wno-deprecated-declarations \
  -o "$out/rastertotspl" "$root/cups/rastertotspl.c" -lcups -lcupsimage -lm

make -s -C "$root/cups" ppd FEED_SCALE="$scale" PPD_OUT="$out/munbyn-rw403b.ppd"
# Upstream's PPD points at the macOS filter path; on Linux the filter lives in
# CUPS's own filter directory, so name it bare. And label the resolution for
# what it is here: a fit to the printable length, not a feed correction.
sed -i \
  -e 's|^\(\*cupsFilter: *"application/vnd.cups-raster 0 \).*"|\1rastertotspl"|' \
  -e "s|^\(\*Resolution 203x[0-9]*dpi/203 dpi\), feed-corrected ([0-9.]*):|\1, fit to label:|" \
  "$out/munbyn-rw403b.ppd"
grep -q '^\*cupsFilter: *"application/vnd.cups-raster 0 rastertotspl"' "$out/munbyn-rw403b.ppd"
grep -q "^\*DefaultResolution: 203x${Y_DPI}dpi" "$out/munbyn-rw403b.ppd"
echo "built: $out/rastertotspl $out/munbyn-rw403b.ppd (default 203x${Y_DPI} dpi)"
