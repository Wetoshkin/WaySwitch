# COSMIC Panel status prototype / Прототип индикатора COSMIC

The applet displays WaySwitch status and the active layout in COSMIC Panel.
It was tested with COSMIC Panel 1.11 on Ubuntu and the WaySwitch 1.2.7 daemon.
The prototype requires Python 3, PyGObject and GTK 4.12 or later. It uses the panel's
standard Wayland connection and the WaySwitch session D-Bus status interface.
This installation is optional and independent of the daemon.

Апплет показывает состояние WaySwitch и активную раскладку в панели COSMIC.
Прототип проверен с COSMIC Panel 1.11 на Ubuntu и демоном WaySwitch 1.2.7.
Нужны Python 3, PyGObject и GTK 4.12 или новее. Апплет использует обычное подключение
панели к Wayland и интерфейс статуса WaySwitch на сессионной шине D-Bus.
Он устанавливается отдельно от демона.

## Install / Установка

From the repository root, install the executable and desktop entry.
Из корня репозитория установите исполняемый файл и запись приложения.

```sh
sudo install -Dm755 packaging/cosmic/wayswitch-cosmic-applet /usr/local/bin/wayswitch-cosmic-applet
sudo install -Dm644 packaging/cosmic/io.github.Wetoshkin.WaySwitch.CosmicApplet.desktop \
  /usr/local/share/applications/io.github.Wetoshkin.WaySwitch.CosmicApplet.desktop
```

Add **WaySwitch Status** in **COSMIC Settings → Desktop → Panel → Applets**.
To remove it, first remove the applet in Settings, then delete the two
installed files.

Добавьте **Статус WaySwitch** в **Настройки COSMIC → Рабочий стол → Панель →
Апплеты**. Для удаления сначала уберите апплет из панели в настройках, затем
удалите два установленных файла.
