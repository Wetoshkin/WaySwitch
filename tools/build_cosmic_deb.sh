#!/bin/bash
# Build the optional COSMIC Panel applet without staging the daemon.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
name=wayswitch-cosmic-applet
version="$(sed -nE 's/^version = "([^"]+)"/\1/p' pyproject.toml)"
test -n "$version"
version="$(python3 tools/debversion.py "$version")"

stage="$(mktemp -d "${TMPDIR:-/tmp}/$name.XXXXXXXX")"
trap 'rm -rf -- "$stage"' EXIT
chmod 755 "$stage"
doc="$stage/usr/share/doc/$name"
desktop=io.github.Wetoshkin.WaySwitch.CosmicApplet.desktop
install -Dm755 "packaging/cosmic/$name" "$stage/usr/bin/$name"
install -Dm644 "packaging/cosmic/$desktop" "$stage/usr/share/applications/$desktop"
install -Dm644 packaging/cosmic/README.md "$doc/README.md"
install -Dm644 LICENSE "$doc/copyright"

mkdir "$stage/DEBIAN"
cat > "$stage/DEBIAN/control" <<EOF
Package: $name
Version: $version
Section: utils
Priority: optional
Architecture: all
Maintainer: Wetoshkin <12889519+Wetoshkin@users.noreply.github.com>
Depends: python3, python3-gi, gir1.2-gtk-4.0 (>= 4.12)
Suggests: wayswitch, cosmic-panel
Homepage: https://github.com/Wetoshkin/WaySwitch
Description: WaySwitch status and controls for COSMIC Panel
 An optional applet that displays WaySwitch status and controls correction
 through the user's session D-Bus. The WaySwitch daemon is installed separately.
EOF

mkdir -p dist/cosmic
dpkg-deb --build --root-owner-group "$stage" "dist/cosmic/${name}_${version}_all.deb"
