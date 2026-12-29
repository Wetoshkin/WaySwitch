const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname,
    '../extension/wayswitch@wetoshkin.github.io/extension.js'), 'utf8')
    .replace(/^import .*;\r?\n/gm, '')
    .replace('export default class WaySwitchExtension', 'class WaySwitchExtension');
const context = vm.createContext({
    Extension: class {},
    global: {display: {focus_window: null}},
    Main: {modalCount: 0, inputMethod: null},
    GLib: {get_monotonic_time: () => 1000000},
});
vm.runInContext(source + '\nthis.extension = new WaySwitchExtension();', context);
assert.deepEqual(Array.from(context.extension.GetFocusedApp()), []);
context.global.display.focus_window = {
    get_wm_class: () => 'jetbrains-idea',
    get_gtk_application_id: () => null,
    get_sandboxed_app_id: () => null,
    get_title: () => { throw Error('Window titles must not be read'); },
};
assert.deepEqual(Array.from(context.extension.GetFocusedApp()), ['jetbrains-idea']);
context.global.display.focus_window.get_gtk_application_id = () => 'jetbrains-idea';
context.global.display.focus_window.get_sandboxed_app_id = () => 'com.jetbrains.IntelliJ-IDEA';
assert.deepEqual(Array.from(context.extension.GetFocusedApp()),
    ['jetbrains-idea', 'com.jetbrains.IntelliJ-IDEA']);

assert.equal(typeof context.extension.GetFocusedContext, 'function');
assert.equal(context.extension.GetVersion(), 5);
const plainContext = () => JSON.parse(JSON.stringify(context.extension.GetFocusedContext()));
context.global.display.focus_window.get_pid = () => 1234;
assert.deepEqual(plainContext(), [
    ['jetbrains-idea', 'com.jetbrains.IntelliJ-IDEA'], false, false, 0, 0, 1234,
]);
context.Main.inputMethod = {
    currentFocus: {}, content_purpose: 8, content_hints: 128,
    get surrounding_text() { throw Error('Surrounding text must not be read'); },
    getSurroundingText() { throw Error('Surrounding text must not be read'); },
};
assert.deepEqual(plainContext(), [
    ['jetbrains-idea', 'com.jetbrains.IntelliJ-IDEA'], false, true, 8, 128, 1234,
]);
context.Main.inputMethod.currentFocus = null;
Object.defineProperty(context.Main.inputMethod, 'content_purpose', {
    get() { throw Error('Cached purpose without IME focus must not be read'); },
    configurable: true,
});
context.Main.modalCount = 1;
assert.deepEqual(plainContext(), [
    ['jetbrains-idea', 'com.jetbrains.IntelliJ-IDEA'], true, false, 0, 0, 1234,
]);
context.Main.inputMethod = {currentFocus: {}, content_purpose: -1, content_hints: 0};
context.Main.modalCount = 0;
context.global.display.focus_window.get_pid = () => -1;
assert.deepEqual(plainContext(), [
    ['jetbrains-idea', 'com.jetbrains.IntelliJ-IDEA'], false, false, 0, 0, 0,
]);
context.global.display.focus_window = null;
context.Main.inputMethod = null;
assert.deepEqual(plainContext(), [[], false, false, 0, 0, 0]);

assert.equal(typeof context.extension._watchFocusedContext, 'function');
const subscriptions = [];
const disconnected = [];
const signals = [];
const emitter = () => ({
    connect(signal, callback) {
        const id = subscriptions.length + 1;
        subscriptions.push({signal, callback, id});
        return id;
    },
    disconnect(id) { disconnected.push(id); },
});
context.global.display = emitter();
context.global.stage = emitter();
context.Main.inputMethod = emitter();
context.extension._dbus = {
    emit_signal(name, args) { signals.push([name, args]); },
    unexport() {},
};
context.extension._watchFocusedContext();
assert.deepEqual(subscriptions.map(item => item.signal), [
    'notify::focus-window', 'notify::key-focus',
    'notify::content-purpose', 'notify::content-hints',
]);
for (const item of subscriptions)
    item.callback(new Proxy({}, {get() { throw Error('Event payload must not be read'); }}));
assert.deepEqual(signals, Array.from({length: 4}, () => ['FocusedContextChanged', null]));
context.extension.disable();
assert.deepEqual(disconnected, [1, 2, 3, 4]);
assert.equal(context.extension._focusSignals.length, 0);
assert.match(vm.runInContext('IFACE_XML', context), /<signal name="FocusedContextChanged"\s*\/>/);

const keyEvents = [];
const inputEvents = [];
context.Clutter = {KEY_BackSpace: 65288, unicode_to_keysym: value => value,
    get_default_backend: () => ({get_default_seat: () => ({
        get_keymap: () => ({get_caps_lock_state: () => false}),
    })})};
context.GLib.unichar_tolower = ch => ch.toLowerCase();
context.extension._tap = keyval => keyEvents.push(keyval);
context.extension._daemon = ':test-daemon';
context.Main.inputMethod = {
    currentFocus: {}, content_purpose: 0, content_hints: 0,
    commit(text) { inputEvents.push(['commit', text]); },
    forward_key(keyval, code, state, time, pressed) {
        if (pressed) inputEvents.push(['key', keyval, code]);
    },
    delete_surrounding() { throw Error('Cached IME cursor must not be used'); },
    getSurroundingText() { throw Error('Surrounding text must not be read'); },
};
const invoke = (method, ...args) => {
    const result = {};
    context.extension[method](args, {
        get_sender: () => ':test-daemon',
        return_value: value => { result.reply = value; },
        return_dbus_error: (name, message) => { result.error = [name, message]; },
    });
    return result;
};
// The main loop may deliver WaitLayout before the expired timer runs.
let now = 1000000;
let expire;
context.GLib.get_monotonic_time = () => now;
context.GLib.timeout_add = (_priority, _ms, callback) => { expire = callback; return 1; };
context.GLib.Source = {remove() { expire = null; }};
context.GLib.Variant = class {
    constructor(_type, [value]) { this.value = value; }
};
context.global.display.focus_window = {};
const src = {type: 'xkb', xkbId: 'ru', activate() {}};
context.extension._ism = {
    inputSources: [src], currentSource: src, keyboardManager: {currentLayout: {id: 'ru'}},
};
const wait = id => invoke('WaitLayoutAsync', id).reply.value;
assert.equal(invoke('BeginLayoutAsync', 0, 1).reply, null);
now += 1499999;
assert.equal(wait(1), true);
assert.equal(wait(1), false);
assert.equal(invoke('BeginLayoutAsync', 0, 2).reply, null);
now += 1500000;
assert.equal(wait(2), false);
assert.equal(expire, null);
assert.equal(invoke('BeginLayoutAsync', 0, 3).reply, null);
now += 1600000;
expire();
assert.equal(wait(3), false);
assert.equal(invoke('BeginLayoutAsync', 0, 4).reply, null);
assert.equal(invoke('BeginLayoutAsync', 0, 5).reply, null);
assert.equal(invoke('CancelLayoutAsync', 4).reply, null);
assert.equal(wait(4), false);
assert.equal(wait(5), true);
assert.equal(invoke('BeginLayoutAsync', 0, 6).reply, null);
context.global.display.focus_window = {};
assert.equal(wait(6), false);

assert.equal(invoke('TypeTextAsync', 'привет').reply, null);
assert.deepEqual(inputEvents, []);
assert.deepEqual(keyEvents, Array.from('привет', ch => ch.codePointAt(0)));
inputEvents.length = 0;
keyEvents.length = 0;
assert.equal(invoke('BackspaceAsync', 3).reply, null);
assert.deepEqual(inputEvents, []);
assert.deepEqual(keyEvents, [65288, 65288, 65288]);
inputEvents.length = 0;
keyEvents.length = 0;
context.Main.inputMethod.currentFocus = null;
assert.equal(invoke('TypeTextAsync', 'x').reply, null);
assert.equal(invoke('BackspaceAsync', 1).reply, null);
assert.deepEqual(keyEvents, [120, 65288]);
context.Main.inputMethod.currentFocus = {};
context.Main.inputMethod.content_purpose = 8;
keyEvents.length = 0;
assert.equal(invoke('TypeTextAsync', 'x').reply, null);
assert.deepEqual(inputEvents, []);
assert.deepEqual(keyEvents, [120]);
context.Main.modalCount = 1;
keyEvents.length = 0;
assert.equal(invoke('TypeTextAsync', 'x').error?.[0], 'org.freedesktop.DBus.Error.AccessDenied');
assert.deepEqual(keyEvents, []);
