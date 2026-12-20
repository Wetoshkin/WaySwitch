"""Приложение WaySwitch на GTK4/libadwaita: главное окно, параметры, значок в
панели, проверка обновлений.

Окно и значок — один процесс (GApplication с APP_ID): повторный запуск
``wayswitch-gui`` при живом значке не плодит второй экземпляр, а показывает
окно уже работающего.
"""

from __future__ import annotations

import logging
import sys

from wayswitch import __version__, i18n, updater, updates
from wayswitch import config as cfgmod
from wayswitch.gui import autostart, portable, texts
from wayswitch.gui.daemon_proxy import CALL_TIMEOUT_MS, DaemonProxy
from wayswitch.gui.dialogs import REPO_URL  # noqa: F401 — реэкспорт для тестов
from wayswitch.gui.tray import StatusNotifier
from wayswitch.i18n import gettext as _

# Своё имя, отдельное от демона (io.github.Wetoshkin.WaySwitch): с общим GApplication
# пытается зарегистрироваться на уже занятом имени, не находит там org.gtk.Actions
# и падает с «Failed to register», не показав окна. С отдельным именем окно
# открывается, а демон остаётся доступен через DaemonProxy.
APP_ID = portable.application_id()

log = logging.getLogger("wayswitch")

# Первая проверка обновлений — не сразу после входа: сеть ещё поднимается.
UPDATE_FIRST_DELAY_SEC = 20
UPDATE_PERIOD_SEC = 24 * 3600

ACCELS = {
    "app.preferences": ["<Control>comma"],
    "app.shortcuts": ["<Control>question"],
    "app.pause": ["<Control>p"],
    "app.quit": ["<Control>q"],
    "window.close": ["<Control>w"],
}


def parse_gui_args(argv: list[str]) -> bool:
    """Разобрать argv GUI: единственный поддерживаемый флаг — ``--tray``.

    Возвращает True, если запрошен запуск без окна (только значок в панели).
    Чистая функция — не трогает ни gi, ни sys.argv, годится для юнит-теста.
    """
    return "--tray" in argv


def update_text(release, checked: bool) -> str:
    """Подпись строки «Проверить сейчас» в Параметрах → Система."""
    if portable.is_system_packaged():
        return _(portable.PACKAGED_UPDATE_TEXT)
    if release is not None:
        return _("Version {version} available (currently {current})").format(
            version=release.version, current=__version__)
    if checked:
        return _("Up to date ({version})").format(version=__version__)
    return _("Version {version}").format(version=__version__)


def _open_uri(uri: str) -> None:
    from gi.repository import Gio

    Gio.AppInfo.launch_default_for_uri(uri, None)


def notify_selection_result(send_notification, result) -> None:
    """Одно уведомление, если исправление выделенного не подтвердилось.

    (True,) — молчим; (False,), None и неожиданный ответ — показываем ровно
    одно сообщение. gi импортируется здесь же: модули gui должны грузиться без GTK.
    """
    feedback = texts.selection_feedback(result)
    if feedback is None:
        return
    from gi.repository import Gio

    note = Gio.Notification.new(feedback.title)
    note.set_body(feedback.body)
    send_notification("selection-failed", note)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--version"]:
        print(__version__)
        return 0
    if argv == ["--update"]:
        return updater.cli_update(install=True)
    # Язык фиксируется до создания окон и переведённых подписей. Каталог
    # читается один раз; сам язык по-прежнему вычисляется из окружения.
    i18n.init()
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gio, GLib

    tray_only = parse_gui_args(argv)
    package_kind = portable.package_kind()
    # Нативный запуск и любой --tray живут после закрытия окна: значок
    # StatusNotifierItem остаётся, а повторный запуск показывает окно. Обычный
    # AppImage/Flatpak завершается вместе с окном.
    keep_alive = tray_only or package_kind is None
    if package_kind is None:
        autostart.migrate_tray()

    class App(Adw.Application):
        def __init__(self):
            super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
            self.history = texts.History()
            self.update: updates.Release | None = None
            self.update_info: updater.UpdateInfo | None = None
            self._checking_updates = False
            self._update_callbacks = []
            self._update_closed = False
            self._update_checked = False
            self._main = None
            self._onboarding = None
            self._stopping = False
            self._activated_once = False
            self._was_running = False
            self._stop_timer = 0
            self.proxy = DaemonProxy(self._on_status, self._on_corrected)
            self.tray = StatusNotifier({
                "auto": self._toggle_auto,
                "pause": self._toggle_pause,
                "fix_selection": self._fix_selection,
                "update": self.run_update,
                "settings": self.show_window,
                "preferences": self.show_preferences,
                "quit": self._ask_quit,
            })

        # --- жизненный цикл ----------------------------------------------------

        def do_startup(self):
            Adw.Application.do_startup(self)
            from wayswitch.gui import style

            style.install()
            for name, handler in (("preferences", self.show_preferences),
                                  ("shortcuts", self.show_shortcuts),
                                  ("about", self.show_about),
                                  ("pause", self._toggle_pause),
                                  ("run-update", self.run_update),
                                  ("quit-for-update", self.quit),
                                  ("uninstall", self.ask_uninstall),
                                  ("quit", self._ask_quit),
                                  ("show-window", self.show_window)):
                action = Gio.SimpleAction.new(name, None)
                action.connect("activate", lambda *_a, h=handler: h())
                self.add_action(action)
            for action, accels in ACCELS.items():
                self.set_accels_for_action(action, accels)
            self.proxy.start()
            self.tray.start()
            if keep_alive:
                self.hold()  # живём и после закрытия окна
            GLib.timeout_add_seconds(UPDATE_FIRST_DELAY_SEC, self._periodic_update)

        def do_activate(self):
            # Процесс значка (--tray) при своём старте окно не показывает. Все
            # следующие активации — это щелчок по WaySwitch в меню приложений
            # (второй экземпляр передаёт activate сюда): окно нужно открыть.
            if tray_only and not self._activated_once:
                self._activated_once = True
                return
            self.show_window()

        def do_shutdown(self):
            self._update_closed = True
            self._cancel_stop_check()
            # Скрытие окна в трей сюда не попадает: связь и история остаются.
            self.proxy.close()
            Adw.Application.do_shutdown(self)

        # --- окна ----------------------------------------------------------------

        def show_window(self):
            from wayswitch.gui import onboarding

            if self._onboarding is not None:
                self._onboarding.present()
                return
            if self._main is None and onboarding.needed():
                self._onboarding = onboarding.Onboarding(self, self._after_onboarding)
                self._onboarding.present()
                return
            self._ensure_main().present()

        def _after_onboarding(self):
            self._onboarding = None
            self._ensure_main().present()

        def _ensure_main(self):
            from wayswitch.gui.window import MainWindow

            if self._main is None:
                self._main = MainWindow(self)
                self._main.window.connect("close-request", self._on_close)
            return self._main

        def _on_close(self, *_):
            if keep_alive:
                # Значок остаётся — окно просто прячем, история и связь не теряются.
                self._main.window.set_visible(False)
                return True
            self._main = None
            return False

        def _parent(self):
            return self._ensure_main().window

        def show_preferences(self):
            from wayswitch.gui.preferences import Preferences

            parent = self._parent()
            self._ensure_main().present()
            Preferences(self).present(parent)

        def show_shortcuts(self):
            from wayswitch.gui import dialogs

            try:
                cfg = cfgmod.load()
            except cfgmod.ConfigError:
                cfg = cfgmod.Config()
            self._ensure_main().present()
            dialogs.shortcuts_dialog(self._parent(), cfg)

        def show_about(self):
            from wayswitch.gui import dialogs

            self._ensure_main().present()
            dialogs.about_dialog(self._parent(), self.update)

        def _ask_quit(self):
            from wayswitch.gui import dialogs

            self._ensure_main().present()
            dialogs.quit_dialog(self._parent(), self._quit_background, self._quit_stop)

        def _quit_background(self):
            # Служба продолжает исправлять. Нативный запуск и --tray прячут
            # окно в значок; обычный AppImage/Flatpak завершает только окно.
            if self._main is not None:
                self._main.window.close()

        def _quit_stop(self):
            if self._stopping:
                return
            self._stopping = True
            if not portable.package_kind():
                autostart.stop_service()
                self.quit()
                return

            # Не выходим раньше ответа: иначе Pause может не успеть уйти
            # в службу при закрытии окна. Таймаут остаётся у DaemonProxy.
            self.hold()
            finished = False

            def quit_once(_result=None):
                nonlocal finished
                if finished:
                    return
                finished = True
                self.release()
                self.quit()

            GLib.timeout_add(CALL_TIMEOUT_MS + 500, lambda: (
                quit_once(), GLib.SOURCE_REMOVE)[1])
            if not self.proxy.call("Pause", quit_once):
                quit_once()

        # --- демон ---------------------------------------------------------------

        def _on_status(self, status):
            if status is not None:
                self._cancel_stop_check()
                if not self._was_running:
                    self.withdraw_notification("stopped")
            elif self._was_running and not self._stopping and not portable.package_kind():
                # При перезапуске демон ненадолго теряет имя на D-Bus.
                self._stop_timer = GLib.timeout_add_seconds(3, self._confirm_stopped)
            self._was_running = status is not None
            self.tray.update(status, self.update.version if self.update else None)
            if self._main is not None:
                self._main.render_status(status)

        def _cancel_stop_check(self):
            if self._stop_timer:
                GLib.source_remove(self._stop_timer)
                self._stop_timer = 0

        def _confirm_stopped(self):
            if updater.update_in_progress():
                return GLib.SOURCE_CONTINUE
            self._stop_timer = 0
            if not self._stopping and not self._was_running and autostart.is_service_enabled():
                self._notify_stopped()
            return GLib.SOURCE_REMOVE

        def _notify_stopped(self):
            note = Gio.Notification.new(_("Correction stopped working"))
            note.set_body(_("The WaySwitch service stopped. Open WaySwitch to start it "
                            "again and look at the log."))
            note.set_default_action("app.show-window")
            note.add_button(_("Open"), "app.show-window")
            self.send_notification("stopped", note)

        def _on_corrected(self, original, fixed, manual):
            self.history.add(original, fixed, manual)
            if self._main is not None:
                self._main.on_corrected(original, fixed, manual)

        def _fix_selection(self):
            # Уведомление — только по завершении реального вызова: немедленный
            # None означает, что запрос не отправлен, а не что исправление не удалось.
            self.proxy.call(
                "FixSelection",
                lambda result: notify_selection_result(self.send_notification, result))

        def _toggle_pause(self):
            st = self.proxy.status or {}
            self.proxy.call(texts.pause_method(st))

        def _toggle_auto(self):
            try:
                cfg = cfgmod.load()
            except cfgmod.ConfigError:
                return
            cfg.general.auto_correct = not cfg.general.auto_correct
            try:
                cfgmod.save(cfg)
            except (cfgmod.ConfigError, OSError) as exc:
                log.warning("настройка не сохранена: %s", exc)
                return
            self.proxy.call("Reload")

        # --- обновления ----------------------------------------------------------

        def _periodic_update(self):
            self.check_updates(force=False)
            GLib.timeout_add_seconds(UPDATE_PERIOD_SEC, self._periodic_update)
            return GLib.SOURCE_REMOVE

        def check_updates(self, force: bool, done=None):
            from wayswitch.gui.widgets import run_in_thread

            try:
                enabled = cfgmod.load().general.check_updates
            except cfgmod.ConfigError:
                enabled = True
            if not (enabled or force):
                if done:
                    done(None)
                return
            if not hasattr(self, "_update_callbacks"):
                self._update_callbacks = []
            if done:
                self._update_callbacks.append(done)
            if getattr(self, "_checking_updates", False):
                return
            self._checking_updates = True

            def finished(result):
                self._checking_updates = False
                if getattr(self, "_update_closed", False):
                    self._update_callbacks.clear()
                    return
                override = getattr(self, "_update_source_override", None)
                if (isinstance(result, updater.UpdateInfo) and override
                        and result.source != override):
                    self.check_updates(force=True)
                    return
                callbacks, self._update_callbacks = self._update_callbacks, []
                if isinstance(result, Exception):
                    previous = getattr(self, "update_info", None)
                    result = updater.UpdateInfo(
                        previous.source if previous else updater.Source("unknown"),
                        state="error", message=str(result))
                self.update_error = isinstance(result, Exception) or (
                    isinstance(result, updater.UpdateInfo) and result.state == "error")
                if isinstance(result, updater.UpdateInfo):
                    self.update_info = result
                    self.update = result.available
                    self._update_checked = result.state in {"available", "current"}
                    if self.update and updates.should_notify(
                            f"{result.source.kind}:{result.source.package}:{self.update.version}"):
                        self._notify_update(self.update)
                self.tray.update(self.proxy.status,
                                 self.update.version if self.update else None)
                if self._main is not None:
                    self._main.render_update(self.update)
                for callback in callbacks:
                    callback(result)

            source = getattr(self, "_update_source_override", None)
            run_in_thread(lambda: updater.check(__version__, force=force, source=source), finished)

        def _notify_update(self, release):
            note = Gio.Notification.new(_("WaySwitch {version} is available").format(
                version=release.version))
            note.set_body(_("Open Updates to review the changes and install through your "
                            "existing installation source."))
            note.set_default_action("app.show-window")
            note.add_button(_("Update"), "app.run-update")
            self.send_notification("update", note)

        def update_text(self, checked: bool = False) -> str:
            if getattr(self, "update_info", None) is not None:
                return updater.status_text(self.update_info)
            if getattr(self, "update_error", False):
                return _("Could not check the installation source")
            return update_text(self.update, checked or self._update_checked)

        def open_release(self):
            _open_uri(self.update.url if self.update and self.update.url else updates.RELEASES_URL)

        def run_update(self):
            from wayswitch.gui import update_dialog

            self._ensure_main().present()
            update_dialog.show(self)

        def ask_uninstall(self):
            from wayswitch.gui import dialogs

            if portable.package_kind():
                portable.show_instructions(self._parent(), "remove")
                return
            dialogs.uninstall_dialog(self._parent(),
                                     lambda: self._run_in_terminal(uninstall=True))

        def _run_in_terminal(self, uninstall: bool):
            """Обновить или удалить той же командой, что в README, — в терминале:
            скрипт спрашивает подтверждение и пароль и показывает ход работы."""
            import subprocess

            from wayswitch.backends.desktop import detect_desktop
            from wayswitch.gui import dialogs, terminal

            argv = terminal.terminal_argv(terminal.script(uninstall), detect_desktop())
            if argv is not None:
                try:
                    subprocess.Popen(argv, start_new_session=True, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return
                except OSError as exc:
                    log.warning("терминал не запустился: %s", exc)
            self._ensure_main().present()
            dialogs.command_dialog(self._parent(), terminal.manual_command(uninstall))

    # Приложение не умеет открывать файлы (FLAGS_NONE): любой позиционный
    # аргумент кроме имени программы приводит к ошибке GApplication
    # («This application can not open files») и коду выхода 1. --tray уже
    # разобран выше — в run() он и всё остальное из argv не передаётся.
    return App().run([sys.argv[0]])
