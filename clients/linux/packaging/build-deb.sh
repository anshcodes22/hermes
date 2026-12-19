#!/usr/bin/env bash
# Build hermes_<version>_amd64.deb: installs the HERMES desktop app (hovering
# logo + sideways Settings/Exit drawer + first-run Setup Wizard + voice-only
# control) with an application menu shortcut, Desktop shortcut, and icons.
#
# Output: .scratch/deb/hermes_<version>_amd64.deb
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../../.." && pwd)
VERSION=$(python3 -c 'import tomllib; print(tomllib.load(open("'"$ROOT"'/pyproject.toml", "rb"))["project"]["version"])')
OUT="$ROOT/.scratch/deb"
PKG="$OUT/hermes_${VERSION}_amd64"

rm -rf "$PKG"
mkdir -p \
  "$PKG/DEBIAN" \
  "$PKG/usr/bin" \
  "$PKG/usr/lib/hermes" \
  "$PKG/usr/share/applications" \
  "$PKG/usr/share/icons/hicolor/256x256/apps" \
  "$PKG/usr/share/icons/hicolor/scalable/apps"

# Copy Python package (no __pycache__)
cp -R "$ROOT/src/hermes" "$PKG/usr/lib/hermes/hermes"
find "$PKG/usr/lib/hermes" -name '__pycache__' -type d -prune -exec rm -rf {} +

# Launcher binary
cat > "$PKG/usr/bin/hermes-desktop" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="/usr/lib/hermes${PYTHONPATH:+:$PYTHONPATH}"
if [ -n "${DISPLAY:-}" ] && [ -z "${GDK_BACKEND:-}" ]; then
  export GDK_BACKEND="x11"
fi
exec python3 -m hermes.cli desktop "$@"
EOF
chmod 0755 "$PKG/usr/bin/hermes-desktop"

# Application menu entry & icons
cat > "$PKG/usr/share/applications/hermes.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=HERMES
Comment=HERMES voice desktop agent
Exec=/usr/bin/hermes-desktop
Icon=hermes
Terminal=false
Categories=Utility;
StartupNotify=true
EOF
chmod 0644 "$PKG/usr/share/applications/hermes.desktop"

install -m 0644 "$ROOT/assets/hermes-icon-transparent.png" "$PKG/usr/share/icons/hicolor/256x256/apps/hermes.png"
install -m 0644 "$ROOT/clients/linux/packaging/hermes.svg" "$PKG/usr/share/icons/hicolor/scalable/apps/hermes.svg"

# DEBIAN/control
cat > "$PKG/DEBIAN/control" <<EOF
Package: hermes
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: amd64
Maintainer: anshcodes22 <anshcodes22@users.noreply.github.com>
Depends: python3 (>= 3.11), python3-gi, gir1.2-gtk-3.0, gir1.2-webkit2-4.1, pipewire-bin | pulseaudio-utils | alsa-utils
Recommends: xdotool
Description: HERMES voice-first desktop agent
 Floating hovering HERMES logo with sideways Settings/Exit drawer,
 first-run Setup Wizard (API key + Tier selector, default Tier 2),
 and voice-only command control.
EOF

# DEBIAN/postinst: refresh caches, add Desktop shortcut, and launch setup for desktop user
cat > "$PKG/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q /usr/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q /usr/share/icons/hicolor || true
fi

if [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != "root" ]; then
  USER_HOME=$(getent passwd "$SUDO_USER" | cut -d: -f6 || true)
  if [ -n "$USER_HOME" ] && [ -d "$USER_HOME/Desktop" ]; then
    cp /usr/share/applications/hermes.desktop "$USER_HOME/Desktop/HERMES.desktop"
    chown "$SUDO_USER:$SUDO_USER" "$USER_HOME/Desktop/HERMES.desktop" || true
    chmod 0755 "$USER_HOME/Desktop/HERMES.desktop" || true
    if command -v gio >/dev/null 2>&1; then
      su - "$SUDO_USER" -c "gio set '$USER_HOME/Desktop/HERMES.desktop' metadata::trusted true" >/dev/null 2>&1 || true
    fi
  fi
  echo "HERMES installed! Click the HERMES icon on your Desktop or run 'hermes-desktop' to launch Setup."
fi
EOF
chmod 0755 "$PKG/DEBIAN/postinst"

DEB_PATH="$OUT/hermes_${VERSION}_amd64.deb"
dpkg-deb --build --root-owner-group "$PKG" "$DEB_PATH"
sha256sum "$DEB_PATH"
echo "Built $DEB_PATH"
