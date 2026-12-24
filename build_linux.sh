#!/bin/sh
# Builds the Linux downloads into dist/: an AppImage and a .tar.gz of the same program.
# Needs PyInstaller, and appimagetool on PATH or in $APPIMAGETOOL.
# Set $APPIMAGE_RUNTIME to a type2-runtime file to build without downloading one.
set -eu
cd "$(dirname "$0")"
PYTHON=${PYTHON:-python3}
NAME=GTA6ModManager
ARCH=$(uname -m)

rm -rf build "dist/$NAME" "dist/$NAME-linux.tar.gz" "dist/$NAME-$ARCH.AppImage"
"$PYTHON" build_files.py build
"$PYTHON" -m PyInstaller --noconfirm --log-level WARN --onedir --windowed --name "$NAME" \
    --distpath dist --workpath build --specpath build gta6_mod_manager.pyw
# These belong to the system's own libxcb, which isn't bundled. Copies from the build machine
# would only make the app need a newer Linux.
(cd "dist/$NAME/_internal" && rm -f libXau.so.* libXdmcp.so.* libbsd.so.* libmd.so.*)
cp -r build/7zip build/tkdnd "dist/$NAME/_internal/"
cp README.md LICENSE "dist/$NAME/"
tar -C dist --owner=0 --group=0 -czf "dist/$NAME-linux.tar.gz" "$NAME"

APPDIR=build/AppDir
mkdir -p "$APPDIR/usr/lib"
cp -a "dist/$NAME" "$APPDIR/usr/lib/$NAME"
ln -s "usr/lib/$NAME/$NAME" "$APPDIR/AppRun"
cat > "$APPDIR/gta6-mod-manager.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=GTA 6 Mod Manager
Comment=Install and update GTA 6 mods from GitHub
Exec=GTA6ModManager
Icon=gta6-mod-manager
Terminal=false
Categories=Game;
StartupWMClass=Gta6-mod-manager
EOF
cp build/icon.png "$APPDIR/gta6-mod-manager.png"
ln -s gta6-mod-manager.png "$APPDIR/.DirIcon"
ARCH=$ARCH "${APPIMAGETOOL:-appimagetool}" --no-appstream \
    ${APPIMAGE_RUNTIME:+--runtime-file "$APPIMAGE_RUNTIME"} "$APPDIR" "dist/$NAME-$ARCH.AppImage"
