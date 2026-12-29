var epoch = String(Date.now());
var serial = 0;
function report(window, browser) {
    var active = window && !window.deleted && window.pid > 0;
    try {
        callDBus("io.github.Wetoshkin.WaySwitch", "/io/github/Wetoshkin/WaySwitch",
                 "io.github.Wetoshkin.WaySwitch.Daemon",
                 browser ? "ConfirmBrowserWindow" : "ReportActiveWindow",
                 epoch, String(++serial), active ? String(window.pid) : "0",
                 active ? String(window.resourceClass || "") : "");
    } catch (_) {
        // The daemon may be offline until the next activation.
    }
}
var timer = new QTimer();
timer.interval = 300;
function confirmBrowser() {
    var w = workspace.activeWindow;
    if (!w || !w.active || !w.normalWindow || w.deleted ||
        !/^(chromium|google-chrome|google-chrome-stable)$/.test(w.resourceClass)) {
        timer.stop();
        return;
    }
    report(w, true);
    if (!timer.active) timer.start();
}
function activated(w) {
    report(w, false);
    confirmBrowser();
}
timer.timeout.connect(confirmBrowser);
workspace.windowActivated.connect(activated);
activated(workspace.activeWindow);
