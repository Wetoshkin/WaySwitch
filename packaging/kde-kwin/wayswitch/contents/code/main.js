var epoch = String(Date.now());
var serial = 0;
function report(window) {
    var active = window && !window.deleted && window.pid > 0;
    try {
        callDBus("io.github.Wetoshkin.WaySwitch", "/io/github/Wetoshkin/WaySwitch",
                 "io.github.Wetoshkin.WaySwitch.Daemon", "ReportActiveWindow",
                 epoch, String(++serial), active ? String(window.pid) : "0",
                 active ? String(window.resourceClass || "") : "");
    } catch (_) {
        // The daemon may be offline until the next activation.
    }
}
workspace.windowActivated.connect(report);
report(workspace.activeWindow);
