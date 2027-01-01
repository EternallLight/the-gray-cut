#!/bin/bash
# Assemble "The Gray Cut.app" from the SwiftPM build — proper Dock/Finder name,
# pinnable icon, double-click launch. Bundles a relocatable CPython interpreter +
# the frozen deps + graycut wheel under Resources/engine, so EngineClient runs the
# engine from inside the .app (no repo, no uv).
set -euo pipefail
cd "$(dirname "$0")/.."
REPO="$PWD"
APP="dist/The Gray Cut.app"
NAME="The Gray Cut"
VERSION="$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml)"
BUILD="$(git rev-list --count HEAD)"
# The oldest macOS that mlx and torch support.
MACOS=14.0

swift build --package-path app -c release

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp app/.build/release/thegraycut "$APP/Contents/MacOS/thegraycut"
strip -S "$APP/Contents/MacOS/thegraycut"
cp -R app/.build/release/thegraycut_thegraycut.bundle "$APP/Contents/Resources/"
cp -R src/graycut/templates "$APP/Contents/Resources/templates"

# ---- bundled engine: relocatable CPython + frozen site-packages -------------
# python-build-standalone via uv (relocatable by construction); deps from the
# lock (reproducible); graycut installed as a built wheel (NOT editable — the
# dev venv's editable .pth would point back into the repo).
ENGINE="$APP/Contents/Resources/engine"
mkdir -p "$ENGINE"

export UV_PYTHON_PREFERENCE=only-managed
uv python install 3.12
PYROOT="$(dirname "$(dirname "$(realpath "$(uv python find --system 3.12)")")")"
# -c preserves symlinks (bin/python3 -> python3.12) instead of duplicating binaries
ditto "$PYROOT" "$ENGINE/python"
PYBIN="$REPO/$ENGINE/python/bin/python3.12"   # absolute: the runtime proof runs from a foreign cwd

uv export --frozen --no-dev --no-emit-project -o "$ENGINE/requirements.lock.txt"
rm -rf dist/wheels && uv build --wheel -o dist/wheels   # clean: the install glob below must match ONE wheel
# --break-system-packages: the bundled interpreter is a uv-managed copy, so it
# ships an EXTERNALLY-MANAGED marker; installing into OUR private copy is intended.
MACOSX_DEPLOYMENT_TARGET="$MACOS" uv pip install --python "$PYBIN" --python-platform aarch64-apple-darwin \
  --break-system-packages --no-deps -r "$ENGINE/requirements.lock.txt"
uv pip install --python "$PYBIN" --break-system-packages --no-deps dist/wheels/graycut-*.whl

SITE="$ENGINE/python/lib/python3.12/site-packages"
# The engine runs the user's own claude, never this 200 MB copy.
rm -r "$SITE/claude_agent_sdk/_bundled"
# These hold paths of the build Mac.
find "$ENGINE/python/bin" -mindepth 1 ! -name 'python*' -delete
rm "$SITE"/graycut-*.dist-info/direct_url.json
sed -i '' "s|$PYROOT|/install|g" "$ENGINE/python/lib/python3.12/_sysconfigdata__darwin_darwin.py"
# Python must not write into the app later, that breaks the signature.
"$PYBIN" -B -m compileall -q -f -j 0 -s "$REPO/$ENGINE/" --invalidation-mode unchecked-hash "$REPO/$ENGINE/python/lib/python3.12"
install_name_tool -id @rpath/libpython3.12.dylib "$ENGINE/python/lib/libpython3.12.dylib"
# ------------------------------------------------------------------------------

# the Remotion starter that "Set Up Motion Graphics" copies
rsync -a --exclude node_modules --exclude out --exclude __pycache__ --exclude .DS_Store remotion-starter "$APP/Contents/Resources/"

# icon.png -> icon.icns
ICONSET="$(mktemp -d)/icon.iconset"
mkdir -p "$ICONSET"
for s in 16 32 128 256 512; do
  sips -z $s $s assets/icon.png --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  sips -z $((s*2)) $((s*2)) assets/icon.png --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$APP/Contents/Resources/icon.icns"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>CFBundleName</key><string>${NAME}</string>
	<key>CFBundleDisplayName</key><string>${NAME}</string>
	<key>CFBundleExecutable</key><string>thegraycut</string>
	<key>CFBundleIdentifier</key><string>com.eternalllight.thegraycut</string>
	<key>CFBundleVersion</key><string>${BUILD}</string>
	<key>CFBundleShortVersionString</key><string>${VERSION}</string>
	<key>CFBundlePackageType</key><string>APPL</string>
	<key>CFBundleIconFile</key><string>icon</string>
	<key>NSHighResolutionCapable</key><true/>
	<key>LSMinimumSystemVersion</key><string>${MACOS}</string>
</dict>
</plist>
PLIST

# uv-downloaded files can carry com.apple.quarantine; strip so the
# local app launches its bundled binaries without Gatekeeper friction
xattr -cr "$APP" || true

IDENTITY="${CODESIGN_IDENTITY:--}"
MACHO="$(find "$ENGINE" -type f -exec file --mime-type {} + \
  | sed -n '/ (for architecture /d; s/: *application\/x-mach-binary$//p')"
tr '\n' '\0' <<< "$MACHO" | xargs -0 otool -arch arm64 -l | awk -v max="$MACOS" '
  /^[^ ].*:$/ { file = $0 }
  $1 == "cmd" { cmd = $2 }
  (cmd == "LC_BUILD_VERSION" && $1 == "minos" || cmd == "LC_VERSION_MIN_MACOSX" && $1 == "version") && $2 + 0 > max + 0 {
    print file, "needs macOS", $2; bad = 1
  }
  END { exit bad }'
tr '\n' '\0' <<< "$MACHO" | xargs -0 codesign --force --sign "$IDENTITY"
codesign --force --sign "$IDENTITY" "$APP"

# prove relocatability AND the runtime stack from a foreign cwd. A plain import
# proves neither: mlx must actually EVALUATE an op (Metal kernels load lazily) and
# Silero's VAD model must LOAD from package data (exercises the torch runtime).
# Both verified to work offline. Whisper decode itself is not run here — the model
# weights are deliberately not bundled; see the optional cold-ASR smoke.
(cd /tmp && "$PYBIN" -c "
import mlx.core as mx
assert (mx.arange(3) + 1).sum().item() == 6
from silero_vad import load_silero_vad
load_silero_vad()
import graycut, mlx_whisper, opentimelineio, rapidfuzz
print('bundled engine runtime ok')
")
codesign --verify --deep --strict "$APP"

echo "engine: $(du -sh "$ENGINE" | cut -f1)  app total: $(du -sh "$APP" | cut -f1)"
echo "built: $APP  (launch: open \"$APP\")"
