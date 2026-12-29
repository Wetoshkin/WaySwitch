#!/usr/bin/env bash
# Проверка только в отдельной GNOME Shell, без доступа к устройствам ввода.
set -euo pipefail
umask 077
root=$(cd "$(dirname "$0")/.." && pwd)
case "${1:-gtk}" in
    gtk|qt) desktop=GNOME ;;
    kwin-gtk|kwin-qt) desktop=KDE ;;
    *) echo "usage: bash tests/wayland_live.sh [gtk|qt|kwin-gtk|kwin-qt]"; exit 2 ;;
esac
home=$(mktemp -d "${TMPDIR:-/tmp}/wayswitch-live.XXXXXXXX")
trap 'for i in {1..30}; do ! mountpoint -q "$home/run/doc" && break; sleep .1; done
      rm -rf --one-file-system -- "$home"' EXIT
mkdir -p "$home"/{run,config,cache,state,tmp,share/gnome-shell/extensions}
cp -r "$root"/extension/wayswitch@wetoshkin.github.io "$home/share/gnome-shell/extensions/"
cd "$home"
timeout -k 5 90 env -i HOME="$home" XDG_RUNTIME_DIR="$home/run" XDG_CONFIG_HOME="$home/config" \
    XDG_DATA_HOME="$home/share" XDG_STATE_HOME="$home/state" XDG_CACHE_HOME="$home/cache" \
    TMPDIR="$home/tmp" PATH=/usr/bin:/bin USER="$(id -un)" LOGNAME="$(id -un)" LANG=C.UTF-8 \
    SHELL=/bin/bash XDG_SESSION_TYPE=wayland XDG_CURRENT_DESKTOP="$desktop" GSETTINGS_BACKEND=keyfile \
    GDK_BACKEND=wayland GTK_A11Y=atspi GSK_RENDERER=cairo LIBGL_ALWAYS_SOFTWARE=1 \
    QT_QPA_PLATFORM=wayland QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 PYTHONPATH="$root" \
    PYTHONDONTWRITEBYTECODE=1 dbus-run-session -- bash -seu -- "${1:-gtk}" <<'SESSION'
if [[ $XDG_CURRENT_DESKTOP == KDE ]]; then
    cc -Wall -Werror -fPIC -shared "$PYTHONPATH/tests/wayland_keyboard.c" \
        $(pkg-config --libs --cflags libei-1.0) -o keyboard.so
    printf '[Layout]\nUse=true\nLayoutList=us,ru\nVariantList=,\n' > config/kxkbrc
    name=org.kde.KWin
    kwin_wayland --virtual --width 1280 --height 800 --socket ws-test --no-kactivities >shell.log 2>&1 &
else
name=io.github.Wetoshkin.WaySwitch.Shell
# Закрываем стартовый обзор внутри тестовой оболочки.
mkdir share/gnome-shell/extensions/field-test@local
cat >share/gnome-shell/extensions/field-test@local/metadata.json <<'EOF'
{"uuid":"field-test@local","name":"Field test","description":"Test only","shell-version":["46","47","48","49","50","51"]}
EOF
cat >share/gnome-shell/extensions/field-test@local/extension.js <<'EOF'
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import GLib from 'gi://GLib';
export default class FieldTest extends Extension {
    enable() {
        this.timer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 900, () => {
            Main.overview.hide();
            this.timer = null;
            return GLib.SOURCE_REMOVE;
        });
    }
    disable() { if (this.timer) GLib.Source.remove(this.timer); }
}
EOF
gsettings set org.gnome.desktop.input-sources sources "[('xkb', 'us'), ('xkb', 'ru')]"
gsettings set org.gnome.shell enabled-extensions "['wayswitch@wetoshkin.github.io','field-test@local']"
gsettings set org.gnome.shell welcome-dialog-last-shown-version '99.0'
gsettings set org.gnome.desktop.interface enable-animations false
gsettings set org.gnome.desktop.interface toolkit-accessibility true
gnome-shell --headless --wayland --no-x11 --virtual-monitor 1280x800 --wayland-display ws-test >shell.log 2>&1 &
fi
shell=$!
trap 'kill "$shell" 2>/dev/null || true; wait "$shell" || true' EXIT
gdbus wait --session -t 20 "$name" || { tail -20 shell.log; exit 1; }
export WAYLAND_DISPLAY=ws-test
dbus-update-activation-environment WAYLAND_DISPLAY
sleep 2
python3 "$PYTHONPATH/tests/wayland_live.py" "${1#kwin-}" "$shell"
SESSION
