#!/usr/bin/env bash
# Builds FocusBlock-<arch>.AppImage from focusblock.py (keep both files in the same folder).
#
#   chmod +x build-appimage.sh
#   ./build-appimage.sh
#
# Needs internet once, to download appimagetool. Output: ./FocusBlock-<arch>.AppImage
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

ARCH="${ARCH:-$(uname -m)}"
APPDIR="build/FocusBlock.AppDir"

[ -f focusblock.py ] || { echo "focusblock.py not found next to this script" >&2; exit 1; }

rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/share/focusblock"
cp focusblock.py "$APPDIR/usr/share/focusblock/focusblock.py"

# --- launcher -------------------------------------------------------------
cat > "$APPDIR/AppRun" <<'EOF'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"

if ! python3 -c "import gi; gi.require_version('Gtk', '4.0')" >/dev/null 2>&1; then
  msg="FocusBlock needs Python 3, PyGObject and GTK 4 installed on your system.

Debian/Ubuntu: sudo apt install python3-gi gir1.2-gtk-4.0 policykit-1
Fedora:        sudo dnf install python3-gobject gtk4 polkit
Arch:          sudo pacman -S python-gobject gtk4 polkit"
  echo "$msg" >&2
  command -v notify-send >/dev/null 2>&1 && notify-send "FocusBlock" "$msg"
  exit 1
fi

exec python3 "$HERE/usr/share/focusblock/focusblock.py" "$@"
EOF
chmod +x "$APPDIR/AppRun"

# --- desktop entry (name matches the GTK application id) ------------------
cat > "$APPDIR/io.github.focusblock.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=FocusBlock
Comment=Block distracting apps and websites
Exec=focusblock
Icon=focusblock
Categories=Utility;GTK;
Terminal=false
StartupNotify=true
EOF

# --- icon -----------------------------------------------------------------
cat > "$APPDIR/focusblock.svg" <<'EOF'
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">
  <rect width="256" height="256" rx="56" fill="#1f2937"/>
  <path d="M128 40 56 68v56c0 44 30 76 72 92 42-16 72-48 72-92V68z" fill="#3b82f6"/>
  <circle cx="128" cy="124" r="34" fill="none" stroke="#fff" stroke-width="12"/>
  <path d="M104 148l48-48" stroke="#fff" stroke-width="12" stroke-linecap="round"/>
</svg>
EOF

# AppImages need a PNG icon: convert with whichever tool is installed
# (Arch: sudo pacman -S librsvg). Without one, the SVG is used (works, but warns).
SVG="$APPDIR/focusblock.svg"; PNG="$APPDIR/focusblock.png"
{ command -v rsvg-convert >/dev/null 2>&1 && rsvg-convert -w 256 -h 256 "$SVG" -o "$PNG" 2>/dev/null; } \
  || { command -v inkscape >/dev/null 2>&1 && inkscape "$SVG" -w 256 -h 256 -o "$PNG" >/dev/null 2>&1; } \
  || { command -v magick >/dev/null 2>&1 && magick -background none "$SVG" -resize 256x256 "$PNG" 2>/dev/null; } \
  || { command -v convert >/dev/null 2>&1 && convert -background none "$SVG" -resize 256x256 "$PNG" 2>/dev/null; } \
  || true
[ -s "$PNG" ] || rm -f "$PNG"
if [ -f "$APPDIR/focusblock.png" ]; then
  rm -f "$APPDIR/.DirIcon"          # appimagetool makes it from the PNG
else
  cp "$APPDIR/focusblock.svg" "$APPDIR/.DirIcon"
  echo "Note: no SVG->PNG converter found (install librsvg); using the SVG icon."
fi

# Everything must be readable by the user who runs the AppImage (files inside
# are root-owned, so a 0600 focusblock.py would give "Permission denied").
chmod -R a+rX "$APPDIR"

echo "AppDir ready: $APPDIR"

# --- package --------------------------------------------------------------
TOOL="build/appimagetool"
if [ ! -x "$TOOL" ]; then
  echo "Downloading appimagetool ($ARCH)…"
  curl -fL -o "$TOOL" \
    "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-${ARCH}.AppImage"
  chmod +x "$TOOL"
fi

# APPIMAGE_EXTRACT_AND_RUN lets this work even without FUSE installed
ARCH="$ARCH" APPIMAGE_EXTRACT_AND_RUN=1 "$TOOL" "$APPDIR" "FocusBlock-${ARCH}.AppImage"
chmod +x "FocusBlock-${ARCH}.AppImage"

echo
echo "Done: $(pwd)/FocusBlock-${ARCH}.AppImage"
