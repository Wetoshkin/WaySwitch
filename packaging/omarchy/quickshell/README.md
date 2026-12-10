# WaySwitch для Omarchy 4 / WaySwitch for Omarchy 4

Виджет показывает RU/EN и состояние паузы. Левый клик переключает паузу,
правый открывает настройки. WaySwitch должен быть установлен нативно и
поддерживать `wayswitch waybar --no-flash`.

The widget shows RU/EN and the pause state. Left-click toggles pause and
right-click opens preferences. Install WaySwitch natively with support for
`wayswitch waybar --no-flash`.

Из корня исходников / From the repository root:

```sh
plugin="$HOME/.config/omarchy/plugins/io.github.wetoshkin.wayswitch"
install -Dm644 packaging/omarchy/quickshell/manifest.json "$plugin/manifest.json"
install -Dm644 packaging/omarchy/quickshell/BarWidget.qml "$plugin/BarWidget.qml"
omarchy-shell shell rescanPlugins
omarchy plugin enable io.github.wetoshkin.wayswitch --section right
```

Удаление / Removal:

```sh
omarchy plugin disable io.github.wetoshkin.wayswitch
plugin="$HOME/.config/omarchy/plugins/io.github.wetoshkin.wayswitch"
rm -- "$plugin/manifest.json" "$plugin/BarWidget.qml"
rmdir -- "$plugin"
omarchy-shell shell rescanPlugins
```

Виджет работает от имени пользователя. Состояние приходит по D-Bus через
команду WaySwitch, которая не подписывается на события с исправленными словами.

The widget runs as the session user. It reads D-Bus status through the
WaySwitch CLI, which skips signals that contain corrected words.
