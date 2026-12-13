# WaySwitch for COSMIC Panel / WaySwitch для панели COSMIC

The applet shows WaySwitch status and the active layout. Click it to pause
or resume correction or open WaySwitch settings. The applet uses the session
D-Bus for status and correction controls. It requires COSMIC Panel, Python 3,
PyGObject and GTK 4.12 or later. Install the WaySwitch daemon separately.

Апплет показывает состояние WaySwitch и активную раскладку. По нажатию
можно приостановить или возобновить исправление и открыть настройки
WaySwitch. Для статуса и управления апплет использует сессионную шину
D-Bus. Нужны COSMIC Panel, Python 3, PyGObject и GTK 4.12 или новее.
Демон WaySwitch устанавливается отдельно.

## Debian / Ubuntu

Download the separate DEB from GitHub Releases or build it from source.
Скачайте отдельный пакет из выпуска или соберите его из исходников.

```sh
sudo apt install ./wayswitch-cosmic-applet_*_all.deb
```

To build from source, run these commands from the repository root.
Соберите и установите отдельный пакет из корня репозитория.

```sh
bash tools/build_cosmic_deb.sh
sudo apt install ./dist/cosmic/wayswitch-cosmic-applet_*_all.deb
```

Add **WaySwitch** in **COSMIC Settings → Desktop → Panel → Applets**.
To uninstall, remove it from the panel, then run
`sudo apt remove wayswitch-cosmic-applet`.

Добавьте **WaySwitch** в **Настройки COSMIC → Рабочий стол → Панель →
Апплеты**. Для удаления уберите апплет из панели и выполните
`sudo apt remove wayswitch-cosmic-applet`.
