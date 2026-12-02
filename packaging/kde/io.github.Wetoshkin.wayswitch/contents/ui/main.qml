// Виджет WaySwitch для системного лотка KDE Plasma 6.
//
// Состояние берёт у службы командой `wayswitch status --json` (раз в 15 с,
// а при открытом окне виджета — раз в 2 с), управляет командами
// `wayswitch toggle` и `gui`. Последнее слово исправляет жест: щелчок по
// виджету уводит фокус и сбрасывает набранное слово. Так виджет
// не зависит от D-Bus-модулей QML и работает в любой Plasma 6.
// Щелчок — открыть, средний щелчок — пауза.
//
// Подписи переведены через KI18n. Домен `wayswitch` — тот же каталог, что у
// Python GUI: при установке .mo кладётся в стандартный share/locale.

import QtQuick
import QtQuick.Layouts
import org.kde.plasma.plasmoid
import org.kde.plasma.core as PlasmaCore
import org.kde.plasma.components as PlasmaComponents3
import org.kde.plasma.extras as PlasmaExtras
import org.kde.plasma.plasma5support as P5Support
import org.kde.kirigami as Kirigami

PlasmoidItem {
    id: root

    // null — служба не отвечает
    property var status: null
    readonly property bool running: status !== null
    readonly property bool paused: running && status.paused === true
    readonly property string layoutName: !running ? "" :
        status.layout === "ru" ? i18nd("wayswitch", "Russian")
        : status.layout === "latin" ? i18nd("wayswitch", "English")
        : i18nd("wayswitch", "unknown")
    readonly property int fixedTotal: running ? (status.corrections_total || 0) + (status.manual_total || 0) : 0

    readonly property string stateTitle: !running ? i18nd("wayswitch", "WaySwitch is not running")
        : paused ? i18nd("wayswitch", "Paused")
        : status.active ? i18nd("wayswitch", "Correction is on")
        : i18nd("wayswitch", "Manual only")
    readonly property string stateText: !running ? i18nd("wayswitch", "Words are not being corrected right now.")
        : paused ? i18nd("wayswitch", "Words are not corrected")
        : i18nd("wayswitch", "Layout: %1", layoutName)

    Plasmoid.icon: (running && !paused) ? "io.github.Wetoshkin.WaySwitch-kde-symbolic"
                                        : "io.github.Wetoshkin.WaySwitch-paused-kde-symbolic"
    Plasmoid.status: PlasmaCore.Types.ActiveStatus
    toolTipMainText: "WaySwitch"
    toolTipSubText: stateTitle + (running ? "\n" + stateText : "")

    P5Support.DataSource {
        id: shell
        engine: "executable"
        connectedSources: []
        onNewData: (source, data) => {
            if (source === root.statusCommand) {
                let parsed = null
                if (data["exit code"] === 0) {
                    try { parsed = JSON.parse(data["stdout"]) } catch (e) { parsed = null }
                }
                root.status = parsed
            }
            disconnectSource(source)
        }
        function run(command) { connectSource(command) }
    }

    readonly property string statusCommand: "wayswitch status --json"

    function refresh() { shell.run(statusCommand) }
    function command(name) {
        shell.run("wayswitch " + name)
        refreshSoon.restart()
    }

    Timer {
        interval: root.expanded ? 2000 : 15000
        running: true; repeat: true; triggeredOnStart: true
        onTriggered: root.refresh()
    }
    Timer { id: refreshSoon; interval: 300; onTriggered: root.refresh() }

    compactRepresentation: MouseArea {
        acceptedButtons: Qt.LeftButton | Qt.MiddleButton
        hoverEnabled: true
        onClicked: mouse => {
            if (mouse.button === Qt.MiddleButton) {
                root.command("toggle")
            } else {
                root.expanded = !root.expanded
            }
        }
        Kirigami.Icon {
            anchors.fill: parent
            source: Plasmoid.icon
            active: parent.containsMouse
        }
    }

    fullRepresentation: PlasmaExtras.Representation {
        Layout.minimumWidth: Kirigami.Units.gridUnit * 18
        Layout.minimumHeight: Kirigami.Units.gridUnit * 12
        collapseMarginsHint: true

        header: PlasmaExtras.PlasmoidHeading {
            RowLayout {
                anchors.fill: parent
                PlasmaExtras.Heading {
                    Layout.fillWidth: true
                    level: 1
                    text: "WaySwitch"
                }
                PlasmaComponents3.ToolButton {
                    icon.name: "configure"
                    display: PlasmaComponents3.AbstractButton.IconOnly
                    text: i18nd("wayswitch", "Settings")
                    onClicked: root.command("gui")
                    PlasmaComponents3.ToolTip.text: text
                    PlasmaComponents3.ToolTip.visible: hovered
                }
            }
        }

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: Kirigami.Units.largeSpacing
            spacing: Kirigami.Units.largeSpacing

            RowLayout {
                Layout.fillWidth: true
                spacing: Kirigami.Units.largeSpacing
                Kirigami.Icon {
                    source: "io.github.Wetoshkin.WaySwitch"
                    Layout.preferredWidth: Kirigami.Units.iconSizes.large
                    Layout.preferredHeight: Kirigami.Units.iconSizes.large
                }
                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: 0
                    PlasmaExtras.Heading {
                        level: 3
                        text: root.stateTitle
                        Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                    }
                    PlasmaComponents3.Label {
                        text: root.stateText
                        opacity: 0.7
                        Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                    }
                }
                PlasmaComponents3.Switch {
                    id: pauseSwitch
                    visible: root.running
                    checked: root.running && !root.paused
                    onToggled: {
                        root.command("toggle")
                        // Щелчок разрывает привязку checked — возвращаем её, чтобы
                        // переключатель следил за паузой, поставленной горячей клавишей.
                        checked = Qt.binding(() => root.running && !root.paused)
                    }
                    Accessible.name: i18nd("wayswitch", "Correction is on")
                }
            }

            PlasmaComponents3.Button {
                Layout.fillWidth: true
                visible: !root.running
                icon.name: "media-playback-start"
                text: i18nd("wayswitch", "Start")
                onClicked: shell.run("systemctl --user start wayswitch")
            }

            Item { Layout.fillHeight: true }

            PlasmaComponents3.Label {
                Layout.fillWidth: true
                visible: root.running
                opacity: 0.7
                text: i18nd("wayswitch", "This session: %1 automatic, %2 manual",
                            root.running ? (root.status.corrections_total || 0) : 0,
                            root.running ? (root.status.manual_total || 0) : 0)
            }
        }
    }
}
