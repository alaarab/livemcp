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

function selectedBridge(patcher) {
    const runtime = loadBridge(patcher);
    runtime.selectedDeviceInfo = () => ({
        this_device: { device_id: 1, is_m4l: true },
        selected_device_is_this_device: true
    });
    return runtime;
}

function box(name) {
    return {
        name,
        getboxattr(key) { return key === "varname" ? this.name : null; }
    };
}

test("a reused name deletes only its current box and cords", () => {
    const first = box("gain"), second = box(""), sink = box("out");
    first.nextobject = second;
    second.nextobject = sink;
    const cords = [[first, sink], [second, sink]];
    const runtime = selectedBridge({
        firstobject: first,
        remove(obj) {
            assert.equal(obj, second);
            first.nextobject = sink;
            cords.splice(cords.findIndex(([source]) => source === obj), 1);
        }
    });
    const list = () => runtime.handleRequest({ command: "list_boxes" }).result.boxes;
    const initial = list();
    const ids = runtime.bridgeIds.map(entry => entry.id);
    assert.deepEqual(Array.from(initial, item => item.box_id), ["gain", ids[1], "out"]);
    first.name = "";
    second.name = "gain";
    assert.deepEqual(Array.from(list(), item => item.box_id), [ids[0], "gain", "out"]);
    assert.deepEqual(runtime.bridgeIds.map(entry => entry.id), ids);
    assert.equal(runtime.resolveBox(ids[0]), first);
    assert.equal(runtime.resolveBox(ids[1]), second);
    runtime.handleRequest({ command: "delete_box", params: { box_id: "gain" } });
    assert.deepEqual(cords, [[first, sink]]);
    assert.equal(list()[0].box_id, ids[0]);
    assert.equal(runtime.resolveBox(ids[1]), null);
});

test("unique names survive fresh Max wrappers for listing, editing and deletion", () => {
    const attrs = { varname: "gain", hidden: 0 };
    let removed = false;
    let visits = 0;
    const runtime = selectedBridge({
        get firstobject() {
            visits++;
            if (removed) return null;
            return {
                getboxattr: key => attrs[key],
                setboxattr(key, value) { attrs[key] = value; }
            };
        },
        remove(obj) {
            assert.equal(obj.getboxattr("varname"), "level");
            removed = true;
        }
    });
    const request = (command, params) => runtime.handleRequest({ command, params }).result;
    assert.equal(request("list_boxes").boxes[0].box_id, "gain");
    assert.equal(request("list_named_boxes").boxes[0].box_id, "gain");
    assert.equal(request("set_box_attrs", {
        box_id: "gain", box_attrs: { hidden: 1, varname: "level" }
    }).box_id, "level");
    assert.equal(attrs.hidden, 1);
    assert.equal(runtime.resolveBox("gain"), null);
    assert.equal(request("delete_box", { box_id: "level" }).deleted, true);
    assert.equal(request("list_boxes").boxes.length, 0);
    assert.equal(visits, 5);
});

test("duplicate names expose private IDs that survive a later unique name", () => {
    const first = box("gain"), second = box("gain");
    first.nextobject = second;
    const runtime = selectedBridge({ firstobject: first });
    const list = () => runtime.handleRequest({ command: "list_named_boxes" }).result.boxes;
    const [a, b] = list().map(item => item.box_id);
    assert.notEqual(a, b);
    assert.notEqual(a, "gain");
    assert.notEqual(b, "gain");
    assert.throws(() => runtime.resolveBox("gain"), error => error.code === "max/ambiguous-box");
    second.name = "level";
    assert.deepEqual(Array.from(list(), item => item.box_id), ["gain", "level"]);
    assert.equal(runtime.resolveBox(a), first);
    assert.equal(runtime.resolveBox(b), second);
    assert.equal(runtime.handleRequest({
        command: "get_box_attrs", params: { box_id: b }
    }).result.box_id, "level");
});

test("wrappers that reject or ignore private properties still list exactly once", () => {
    let removed = false;
    const runtime = selectedBridge({
        get firstobject() {
            const named = Object.freeze(box("gain"));
            const anonymous = box("");
            Object.defineProperty(anonymous, "_livemcpBridgeId", {
                get() { throw new Error("cannot read"); },
                set() { throw new Error("cannot write"); }
            });
            anonymous.nextobject = removed ? null : named;
            return anonymous;
        },
        remove(obj) {
            assert.equal(obj.name, "gain");
            removed = true;
        }
    });
    const listed = runtime.handleRequest({ command: "list_boxes" }).result.boxes;
    assert.equal(listed.length, 2);
    assert.match(listed[0].box_id, /^bridge_anon_/);
    assert.equal(runtime.resolveBox(listed[0].box_id).name, "");
    assert.equal(listed[1].box_id, "gain");
    assert.equal(runtime.bridgeIds.length, 2);
    runtime.handleRequest({ command: "delete_box", params: { box_id: "gain" } });
    assert.ok(removed);
    assert.equal(runtime.bridgeIds.length, 1);
    assert.equal(runtime.resolveBox("gain"), null);
});

test("duplicate names and aliases colliding with private IDs fail closed", () => {
    const first = box(""), second = box("");
    first.nextobject = second;
    const runtime = selectedBridge({ firstobject: first });
    const id = runtime.handleRequest({ command: "list_boxes" }).result.boxes[0].box_id;
    for (const alias of ["same", id]) {
        first.name = alias === id ? "" : alias;
        second.name = alias;
        assert.throws(() => runtime.handleRequest({
            command: "delete_box", params: { box_id: alias }
        }), error => error.code === "max/ambiguous-box");
    }
});

test("private IDs cannot take over old names or be reused as names after deletion", () => {
    const first = box("bridge_anon_2");
    const patcher = { firstobject: first, remove: () => assert.fail("deleted the wrong box") };
    const runtime = selectedBridge(patcher);
    const list = () => runtime.handleRequest({ command: "list_boxes" }).result.boxes;
    const original = list()[0].box_id;
    assert.equal(original, "bridge_anon_2");
    first.name = "level";
    first.nextobject = box("gain");
    const remove = id => runtime.handleRequest({ command: "delete_box", params: { box_id: id } });
    assert.throws(() => remove(original), error => error.code === "max/box-not-found");

    first.nextobject.name = "";
    const privateId = list()[1].box_id;
    assert.match(privateId, /^bridge_anon_.+_\d+$/);
    const futureId = privateId.replace(/\d+$/, n => String(Number(n) + 1));
    first.name = futureId;
    assert.equal(list()[0].box_id, futureId);
    first.name = "level";
    first.nextobject = box("");
    assert.notEqual(list()[1].box_id, futureId);
    assert.throws(() => remove(futureId), error => error.code === "max/box-not-found");
    first.nextobject.name = privateId;
    assert.notEqual(list()[1].box_id, privateId);
    assert.throws(() => remove(privateId), error => error.code === "max/ambiguous-box");

    const other = selectedBridge({ firstobject: box("") });
    const otherId = other.handleRequest({ command: "list_boxes" }).result.boxes[0].box_id;
    assert.notEqual(otherId.replace(/\d+$/, ""), privateId.replace(/\d+$/, ""));
});

test("manual deletions leave only live IDs and one traversal per connection", () => {
    const first = box("in");
    const patcher = { firstobject: first, connect() {} };
    const runtime = selectedBridge(patcher);
    for (let i = 0; i < 2000; i++) {
        first.nextobject = box("out");
        runtime.handleRequest({ command: "list_boxes" });
        assert.equal(runtime.bridgeIds.length, 2);
    }
    let visits = 0;
    let head = first.nextobject;
    for (let i = 0; i < 1000; i++) {
        const next = head;
        head = box("");
        Object.defineProperty(head, "nextobject", { get() { visits++; return next; } });
    }
    first.nextobject = head;
    // Count registry reads during the traversal, independent of machine speed.
    let reads = 0;
    const register = runtime.registerBox;
    runtime.registerBox = (obj, id) => {
        if (obj === first) {
            runtime.bridgeIds = new Proxy(runtime.bridgeIds, {
                get(target, key) { reads++; return target[key]; }
            });
        }
        return register(obj, id);
    };
    runtime.handleRequest({ command: "connect_boxes", params: {
        from_box_id: "in", to_box_id: "out", outlet: 0, inlet: 0
    } });
    assert.equal(visits, 1000);
    assert.equal(runtime.bridgeIds.length, 1002);
    assert.ok(reads < 10 * runtime.bridgeIds.length, "registry reads should scale with live boxes");
});

test("expired runtime edits never reach the patcher", () => {
    const runtime = selectedBridge({});
    let creations = 0;
    runtime.createBox = () => { creations++; };
    const response = runtime.handleRequest({ id: 7, command: "create_box", deadline_ms: 1 });
    assert.equal(creations, 0);
    assert.equal(response.error.code, "max/request-expired");
    assert.equal(response.error.details.may_have_completed, false);
});

test("Node forwards the edit deadline and ignores a late success after timeout", async () => {
    const replies = [], requests = [], handlers = {};
    const socket = { write: text => replies.push(JSON.parse(text)) };
    const maxApi = {
        addHandler(name, handler) { handlers[name] = handler; },
        outlet(name, text) { requests.push(JSON.parse(text)); }
    };
    let expire, delay;
    const server = {
        require: name => name === "max-api" ? maxApi : {
            createServer: () => ({ on() {}, listen() {} })
        },
        setTimeout(fn, ms) { expire = fn; delay = ms; },
        clearTimeout() {},
        Date: { now: () => 1000 }
    };
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../max_bridge/device_server.js"), "utf8"),
        server, { timeout: 1000 });
    const payload = { id: 5, protocol_version: 1, type: "create_box", deadline_ms: 6000 };
    await server.handleSocketMessage(JSON.stringify(payload), socket);
    assert.equal(requests[0].deadline_ms, 6000);
    assert.equal(delay, 5000);
    expire();
    const secondReplies = [];
    const secondSocket = { write: text => secondReplies.push(JSON.parse(text)) };
    await server.handleSocketMessage(JSON.stringify(payload), secondSocket);
    assert.equal(requests.length, 2);
    handlers.bridge_response_json(JSON.stringify({ id: requests[0].id, status: "success" }));
    assert.deepEqual(secondReplies, []);
    handlers.bridge_response_json(JSON.stringify({
        id: requests[1].id, status: "success", result: { box_id: "second" }
    }));
    assert.deepEqual(secondReplies, [{ id: 5, status: "success", result: { box_id: "second" } }]);
    assert.equal(replies.length, 1);
    assert.equal(replies[0].error.details.may_have_completed, true);
    payload.deadline_ms = 999;
    await server.handleSocketMessage(JSON.stringify(payload), socket);
    assert.equal(requests.length, 2);
    assert.equal(replies[1].error.details.may_have_completed, false);
});
