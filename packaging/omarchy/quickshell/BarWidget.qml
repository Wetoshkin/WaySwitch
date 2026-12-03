import QtQuick
import Quickshell.Io
import qs.Ui

BarWidget {
    id: root

    readonly property string offlineMessage: Qt.locale().name.startsWith("ru")
        ? "WaySwitch не запущен" : "WaySwitch is not running"
    property string layoutText: "··"
    property string stateText: "off"
    property string tooltipText: offlineMessage

    implicitWidth: vertical ? barSize : layoutLabel.implicitWidth + 12
    implicitHeight: barSize

    function clearStatus() {
        layoutText = "··"
        stateText = "off"
        tooltipText = offlineMessage
    }

    function readStatus(line) {
        let state
        try {
            state = JSON.parse(line)
        } catch (error) {
            return
        }
        if (!state || !["on", "paused", "off"].includes(state.class))
            return
        stateText = state.class
        layoutText = ["RU", "EN"].includes(state.text) ? state.text : "··"
        tooltipText = typeof state.tooltip === "string" ? state.tooltip : offlineMessage
    }

    Process {
        command: ["wayswitch", "waybar", "--no-flash"]
        running: true
        stdout: SplitParser {
            onRead: line => root.readStatus(line)
        }
        onExited: root.clearStatus()
    }

    Text {
        id: layoutLabel
        anchors.centerIn: parent
        text: root.layoutText
        textFormat: Text.PlainText
        color: root.bar ? root.bar.foreground : "white"
        opacity: root.stateText === "on" ? 1 : 0.55
        font.family: root.bar ? root.bar.fontFamily : ""
        font.pixelSize: 12
    }

    MouseArea {
        anchors.fill: parent
        hoverEnabled: true
        acceptedButtons: Qt.LeftButton | Qt.RightButton
        cursorShape: Qt.PointingHandCursor
        onEntered: if (root.bar) root.bar.showTooltip(root, root.tooltipText)
        onExited: if (root.bar) root.bar.hideTooltip(root)
        onClicked: mouse => {
            if (!root.bar)
                return
            if (mouse.button === Qt.RightButton)
                root.bar.run("wayswitch gui")
            else if (root.stateText !== "off")
                root.bar.run("wayswitch toggle")
        }
    }
}
