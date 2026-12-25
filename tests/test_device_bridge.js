const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function loadBridge(patcher) {
    const runtime = { patcher };
    const script = fs.readFileSync(path.join(__dirname, "../max_bridge/device_bridge.js"), "utf8");
    vm.runInNewContext(script, runtime, { timeout: 1000 });
    return runtime;
}

test("a stale selection cannot save or edit the previous bridge device", () => {
    const writes = [];
    const runtime = loadBridge({ filepath: "probe.amxd", message: name => writes.push(name) });
    let selected = 1;
    runtime.LiveAPI = function (location) {
        this.id = location === "this_device" ? 1 : selected;
        this.type = "MaxDevice";
    };
    const session = runtime.findDeviceSession({});
    runtime.saveDevice(session);
    selected = 2;
    for (const command of [
        "show_editor", "set_box_attrs", "create_box", "connect_boxes", "disconnect_boxes",
        "delete_box", "set_presentation_rect", "set_presentation_mode", "save_device"
    ]) {
        assert.throws(() => runtime.handleRequest({command, params: session}),
            error => error.code === "max/device-mismatch");
    }
    assert.deepEqual(writes, ["write"]);
});

test("failed creation leaves no extra patcher object", () => {
    const objects = [];
    let creations = 0;
    const runtime = loadBridge({
        newdefault() {
            creations++;
            const obj = {
                setboxattr() { throw new Error("attribute rejected"); }
            };
            objects.push(obj);
            return obj;
        },
        remove(obj) {
            assert.equal(objects.pop(), obj);
        }
    });
    runtime.selectedDeviceInfo = () => ({
        this_device: { device_id: 1, is_m4l: true },
        selected_device_is_this_device: true
    });
    const params = { classname: "message", left: 1, top: 1, box_attrs: { invalid: 1 } };
    assert.throws(() => runtime.createBox(params), error => error.code === "max/unsupported-attr");
    assert.equal(creations, 0);
    params.box_attrs = { hidden: 1 };
    assert.throws(() => runtime.createBox(params), /attribute rejected/);
    assert.equal(creations, 1);
    assert.deepEqual(objects, []);
    assert.equal(runtime.bridgeIds.length, 0);
});

test("presentation mode follows the current view and the summary stays cheap", () => {
    let mode = 0;
    const patcher = {
        firstobject: { nextobject: { nextobject: null } },
        getattr: name => name === "presentation" ? mode : name === "openinpresentation" ? 1 : null,
        message(name, value) {
            assert.equal(name, "presentation");
            mode = value;
        },
        setattr() {}
    };
    const runtime = loadBridge(patcher);
    runtime.selectedDeviceInfo = () => ({
        this_device: { device_id: 1, is_m4l: true },
        selected_device_is_this_device: true
    });
    // A slow full enumeration must not block the listing preflight.
    runtime.boxSummary = () => { throw new Error("unexpected full enumeration"); };
    const summary = runtime.handleRequest({ command: "get_current_patcher" }).result;
    assert.equal(summary.box_count, 2);
    assert.equal(summary.presentation_mode, false);

    const toggle = (params = {}) => runtime.handleRequest(
        { command: "set_presentation_mode", params }
    ).result.presentation_mode;
    assert.equal(toggle(), true);
    assert.equal(toggle(), false);
    mode = 1; // Manual change in the editor.
    assert.equal(toggle(), false);
    assert.equal(toggle({ enabled: true }), true);
    assert.equal(toggle({ enabled: true }), true);
    patcher.message = () => {};
    assert.throws(() => toggle(), error => error.code === "max/patcher-not-editable");
    // Without a readable view, only an explicit request can be honoured.
    mode = null;
    assert.throws(() => toggle(), error => error.code === "max/unsupported-attr");
    assert.equal(toggle({ enabled: false }), false);
});
