autowatch = 1;
inlets = 1;
outlets = 1;

var BRIDGE_SESSION_PREFIX = "livemcp-session-";
var OBJECT_ATTR_ALLOWLIST = {
    "annotation": true,
    "hint": true,
    "text": true,
};
var BOX_ATTR_ALLOWLIST = {
    "background": true,
    "bgcolor": true,
    "border": true,
    "fontface": true,
    "fontname": true,
    "fontsize": true,
    "hidden": true,
    "ignoreclick": true,
    "patching_rect": true,
    "presentation": true,
    "presentation_rect": true,
    "rounded": true,
    "textcolor": true,
    "varname": true,
};
var DISALLOWED_CREATE_CLASSES = {
    "js": true,
    "jsui": true,
    "mxj": true,
    "node.script": true,
    "shell": true,
    "v8": true,
    "v8ui": true,
};
var CAPABILITIES = {
    "selected_device": true,
    "patcher_read": true,
    "patcher_write": true,
    "window_control": true,
    "save": true,
};

var bridgeIds = [];
var boxesById = Object.create(null);
var boxesByName = Object.create(null);
var bridgeIdPrefix = "bridge_anon_" + Date.now().toString(36) + Math.random().toString(36).slice(2) + "_";
var reservedNames = Object.create(null);
var nextBridgeId = 1;

function bang() {
    initializeBridge();
}

function anything() {
    // The runtime only responds to bridge_request messages from node.script.
}

function bridge_request_json(payloadText) {
    var request;
    var response;

    try {
        request = JSON.parse(String(payloadText || "{}"));
        response = handleRequest(request);
    } catch (err) {
        response = errorEnvelope(
            request && request.id ? request.id : null,
            err.code || "max/bridge-runtime-failure",
            err.message,
            err.details || {}
        );
    }

    outlet(0, "bridge_response_json", JSON.stringify(response));
}

function initializeBridge() {
    refreshBridgeIds();
}

// openinpresentation controls the next open, not the current editor view.
// Returns null when Max does not report the current view.
function currentPresentationMode() {
    var value = safePatcherAttr("presentation");
    if (value instanceof Array && value.length === 1) {
        value = value[0];
    }
    if (value === null || value === undefined) {
        return null;
    }
    return toBoolean(value);
}

function handleRequest(request) {
    var command = String(request.command || "");
    var params = request.params || {};
    var requestId = request.id || null;

    // Reconciliation can itself take time on a large patcher.
    var deadline = request.deadline_ms === undefined ? Infinity : request.deadline_ms;
    if (Date.now() < deadline) {
        initializeBridge();
    }
    if (Date.now() >= deadline) {
        return errorEnvelope(requestId, "max/request-expired", "Max request expired.",
            { "may_have_completed": false });
    }

    if (command === "find_device_session") {
        return okEnvelope(requestId, findDeviceSession(params));
    }
    if (command === "show_editor") {
        return okEnvelope(requestId, showEditor(params));
    }
    if (command === "get_current_patcher") {
        return okEnvelope(requestId, getCurrentPatcher(params));
    }
    if (command === "list_boxes") {
        return okEnvelope(requestId, listBoxesResult(params));
    }
    if (command === "list_named_boxes") {
        return okEnvelope(requestId, listNamedBoxesResult(params));
    }
    if (command === "get_box_attrs") {
        return okEnvelope(requestId, getBoxAttrs(params));
    }
    if (command === "set_box_attrs") {
        return okEnvelope(requestId, setBoxAttrs(params));
    }
    if (command === "create_box") {
        return okEnvelope(requestId, createBox(params));
    }
    if (command === "connect_boxes") {
        return okEnvelope(requestId, connectBoxes(params));
    }
    if (command === "disconnect_boxes") {
        return okEnvelope(requestId, disconnectBoxes(params));
    }
    if (command === "delete_box") {
        return okEnvelope(requestId, deleteBox(params));
    }
    if (command === "set_presentation_rect") {
        return okEnvelope(requestId, setPresentationRect(params));
    }
    if (command === "set_presentation_mode") {
        return okEnvelope(requestId, setPresentationMode(params));
    }
    if (command === "save_device") {
        return okEnvelope(requestId, saveDevice(params));
    }

    return errorEnvelope(
        requestId,
        "max/unknown-command",
        "Unsupported bridge command.",
        { "command": command }
    );
}

function findDeviceSession(params, requireSelected) {
    var info = selectedDeviceInfo();
    var requestedSession = params.bridge_session_id;
    var requestedFingerprint = params.device_fingerprint || null;
    var sessionId;

    if (!info.this_device || !info.this_device.is_m4l) {
        throw bridgeError(
            "max/not-max-device",
            "This device is not running as a Max for Live device.",
            {
                "this_device": info.this_device,
                "selected_device": info.selected_device
            }
        );
    }
    if (requireSelected && !info.selected_device_is_this_device) {
        throw bridgeError(
            "max/device-mismatch",
            "The bridge device is no longer selected in Live.",
            { "this_device": info.this_device, "selected_device": info.selected_device }
        );
    }
    sessionId = bridgeSessionId(info.this_device);
    if (requestedSession && String(requestedSession) !== sessionId) {
        throw bridgeError(
            "max/device-mismatch",
            "bridge_session_id does not match the active selected bridge device.",
            {
                "expected_bridge_session_id": sessionId,
                "received_bridge_session_id": requestedSession
            }
        );
    }
    if (requestedFingerprint && !fingerprintsMatch(info.this_device, requestedFingerprint)) {
        throw bridgeError(
            "max/device-mismatch",
            "Requested device does not match the active bridge device.",
            {
                "expected_device_fingerprint": info.this_device,
                "received_device_fingerprint": requestedFingerprint,
                "selected_device": info.selected_device
            }
        );
    }

    return {
        "bridge_session_id": sessionId,
        "device_fingerprint": info.this_device,
        "capabilities": cloneObject(CAPABILITIES)
    };
}

function showEditor(params) {
    var session = validateActiveSession(params);
    trySelectThisDevice();
    try {
        this.patcher.message("front");
    } catch (_err) {
        // Some patchers rely on wind.visible instead.
    }
    try {
        if (this.patcher.wind) {
            this.patcher.wind.visible = 1;
        }
    } catch (_windErr) {
        // Ignore visibility setter failures.
    }
    return {
        "bridge_session_id": session.bridge_session_id,
        "opened": true,
        "selected_device": session.device_fingerprint
    };
}

function getCurrentPatcher(params) {
    var session = findDeviceSession(params);
    var mode = currentPresentationMode();
    return {
        "bridge_session_id": session.bridge_session_id,
        "selected_device": session.device_fingerprint,
        "name": safeValue(this.patcher.name),
        "filepath": safeValue(this.patcher.filepath),
        "dirty": safeBooleanPatcherAttr("dirty"),
        "locked": safeBooleanPatcherAttr("bglocked"),
        "window_visible": safeWindowVisible(),
        "presentation_mode": mode === null ? safeBooleanPatcherAttr("openinpresentation") : mode,
        "box_count": bridgeIds.length,
        "patchline_count": listPatchlines().length,
        "capabilities": cloneObject(CAPABILITIES)
    };
}

function listBoxesResult(params) {
    var session = findDeviceSession(params);
    return {
        "bridge_session_id": session.bridge_session_id,
        "boxes": listBoxes()
    };
}

function listNamedBoxesResult(params) {
    var session = findDeviceSession(params);
    return {
        "bridge_session_id": session.bridge_session_id,
        "boxes": listBoxes(true)
    };
}

function getBoxAttrs(params) {
    var session = findDeviceSession(params);
    var entry = resolveRequiredBox(params.box_id);
    var obj = entry.obj;
    return {
        "bridge_session_id": session.bridge_session_id,
        "box_id": reportedBoxId(entry),
        "object_attrs": collectAttrs(obj, false),
        "box_attrs": collectAttrs(obj, true)
    };
}

function validateBoxAttrs(objectAttrs, boxAttrs) {
    var key;
    for (key in objectAttrs) {
        if (Object.prototype.hasOwnProperty.call(objectAttrs, key) &&
                !Object.prototype.hasOwnProperty.call(OBJECT_ATTR_ALLOWLIST, key)) {
            throw bridgeError(
                "max/unsupported-attr",
                "Unsupported object attribute.",
                { "attr": key }
            );
        }
    }
    for (key in boxAttrs) {
        if (!Object.prototype.hasOwnProperty.call(boxAttrs, key)) {
            continue;
        }
        if (!Object.prototype.hasOwnProperty.call(BOX_ATTR_ALLOWLIST, key)) {
            throw bridgeError(
                "max/unsupported-attr",
                "Unsupported box attribute.",
                { "attr": key }
            );
        }
        validateAttrValue(key, boxAttrs[key]);
    }
}

function applyBoxAttrs(obj, objectAttrs, boxAttrs) {
    var key;
    for (key in objectAttrs) {
        if (Object.prototype.hasOwnProperty.call(objectAttrs, key)) {
            setObjectAttr(obj, key, objectAttrs[key]);
        }
    }
    for (key in boxAttrs) {
        if (Object.prototype.hasOwnProperty.call(boxAttrs, key)) {
            obj.setboxattr(key, boxAttrs[key]);
        }
    }
}

function setBoxAttrs(params) {
    var session = validateActiveSession(params);
    var objectAttrs = params.object_attrs || {};
    var boxAttrs = params.box_attrs || {};
    var entry = resolveRequiredBox(params.box_id);
    var obj = entry.obj;

    validateBoxAttrs(objectAttrs, boxAttrs);
    applyBoxAttrs(obj, objectAttrs, boxAttrs);
    if (Object.prototype.hasOwnProperty.call(boxAttrs, "varname")) {
        indexBoxName(entry);
    }
    markDirty();
    return {
        "bridge_session_id": session.bridge_session_id,
        "box_id": reportedBoxId(entry),
        "object_attrs": collectAttrs(obj, false),
        "box_attrs": collectAttrs(obj, true)
    };
}

function createBox(params) {
    var session = validateActiveSession(params);
    var classname = requireString(params.classname, "classname");
    var left = requireNumber(params.left, "left");
    var top = requireNumber(params.top, "top");
    var args = params.args || [];
    var objectAttrs = params.object_attrs || {};
    var boxAttrs = params.box_attrs || {};
    var createArgs;
    var obj;

    if (DISALLOWED_CREATE_CLASSES[classname]) {
        throw bridgeError(
            "max/patcher-not-editable",
            "Creating this class is not allowed through the bridge.",
            { "classname": classname }
        );
    }
    if (!(args instanceof Array)) {
        throw bridgeError("max/invalid-params", "args must be an array.", {});
    }

    validateBoxAttrs(objectAttrs, boxAttrs);
    createArgs = [left, top, classname].concat(args);
    obj = this.patcher.newdefault.apply(this.patcher, createArgs);
    if (!obj) {
        throw bridgeError("max/patcher-not-editable", "Could not create box.", {});
    }
    try {
        applyBoxAttrs(obj, objectAttrs, boxAttrs);
    } catch (err) {
        try {
            this.patcher.remove(obj);
        } catch (_removeError) {
            throw bridgeError(
                "max/patcher-not-editable",
                "Could not finish or remove the new box. Inspect the patcher before retrying.",
                { "may_have_completed": true, "reason": err.message }
            );
        }
        throw err;
    }

    markDirty();
    return {
        "bridge_session_id": session.bridge_session_id,
        "box": boxSummary(registerBox(obj, null))
    };
}

function connectBoxes(params) {
    var session = validateActiveSession(params);
    var fromBox = resolveRequiredBox(params.from_box_id);
    var toBox = resolveRequiredBox(params.to_box_id);
    var outlet = requireInt(params.outlet, "outlet");
    var inlet = requireInt(params.inlet, "inlet");
    var hidden = !!params.hidden;

    if (hidden) {
        this.patcher.hiddenconnect(fromBox.obj, outlet, toBox.obj, inlet);
    } else {
        this.patcher.connect(fromBox.obj, outlet, toBox.obj, inlet);
    }

    markDirty();
    return {
        "bridge_session_id": session.bridge_session_id,
        "created": true,
        "patchline": {
            "from_box_id": reportedBoxId(fromBox),
            "outlet": outlet,
            "to_box_id": reportedBoxId(toBox),
            "inlet": inlet,
            "hidden": hidden
        }
    };
}

function disconnectBoxes(params) {
    var session = validateActiveSession(params);
    var fromBox = resolveRequiredBox(params.from_box_id);
    var toBox = resolveRequiredBox(params.to_box_id);
    var outlet = requireInt(params.outlet, "outlet");
    var inlet = requireInt(params.inlet, "inlet");

    this.patcher.disconnect(fromBox.obj, outlet, toBox.obj, inlet);
    markDirty();
    return {
        "bridge_session_id": session.bridge_session_id,
        "deleted": true,
        "patchline": {
            "from_box_id": reportedBoxId(fromBox),
            "outlet": outlet,
            "to_box_id": reportedBoxId(toBox),
            "inlet": inlet
        }
    };
}

function deleteBox(params) {
    var session = validateActiveSession(params);
    var entry = resolveRequiredBox(params.box_id);
    var obj = entry.obj;
    var boxId = reportedBoxId(entry);
    try {
        this.patcher.remove(obj);
    } catch (_err) {
        try {
            obj.remove();
        } catch (_innerErr) {
            throw bridgeError(
                "max/patcher-not-editable",
                "Could not remove box from patcher.",
                { "box_id": boxId }
            );
        }
    }
    removeStoredBoxId(entry);
    markDirty();
    return {
        "bridge_session_id": session.bridge_session_id,
        "deleted": true,
        "box_id": boxId
    };
}

function setPresentationRect(params) {
    var session = validateActiveSession(params);
    var entry = resolveRequiredBox(params.box_id);
    var obj = entry.obj;
    var presentationRect = params.presentation_rect;
    validateAttrValue("presentation_rect", presentationRect);
    obj.setboxattr("presentation", 1);
    obj.setboxattr("presentation_rect", presentationRect);
    markDirty();
    return {
        "bridge_session_id": session.bridge_session_id,
        "box_id": reportedBoxId(entry),
        "presentation_rect": normalizeValue(presentationRect)
    };
}

function setPresentationMode(params) {
    var session = validateActiveSession(params);
    var current = currentPresentationMode();
    var enabled;
    var observed;

    if (params.enabled !== undefined && params.enabled !== null) {
        enabled = !!params.enabled;
    } else if (current !== null) {
        enabled = !current;
    } else {
        throw bridgeError(
            "max/unsupported-attr",
            "Cannot read the current presentation mode. Pass enabled explicitly.",
            {}
        );
    }
    try {
        this.patcher.message("presentation", enabled ? 1 : 0);
    } catch (_err) {
        // The check below reports a view that did not change.
    }
    observed = currentPresentationMode();
    if (observed !== null && observed !== enabled) {
        throw bridgeError(
            "max/patcher-not-editable",
            "Max did not confirm the requested presentation mode.",
            { "requested": enabled, "observed": observed }
        );
    }
    try {
        this.patcher.setattr("openinpresentation", enabled ? 1 : 0);
    } catch (_setErr) {
        // Some Max versions do not expose this setter.
    }

    return {
        "bridge_session_id": session.bridge_session_id,
        "presentation_mode": enabled
    };
}

function saveDevice(params) {
    var session = validateActiveSession(params);
    if (!safeValue(this.patcher.filepath)) {
        throw bridgeError(
            "max/save-requires-path",
            "Device has no current file path and cannot be saved non-interactively.",
            {}
        );
    }
    this.patcher.message("write");
    return {
        "bridge_session_id": session.bridge_session_id,
        "saved": true,
        "filepath": safeValue(this.patcher.filepath)
    };
}

function listBoxes(namedOnly) {
    var boxes = [];
    var i;
    for (i = 0; i < bridgeIds.length; i++) {
        if (!namedOnly || bridgeIds[i].name) {
            boxes.push(boxSummary(bridgeIds[i]));
        }
    }
    return boxes;
}

function listPatchlines() {
    var lines = [];
    var seen = {};
    var i;
    for (i = 0; i < bridgeIds.length; i++) {
        collectPatchlinesFromObject(bridgeIds[i], lines, seen);
    }
    return lines;
}

function boxSummary(entry) {
    var obj = entry.obj;
    return {
        "box_id": reportedBoxId(entry),
        "maxclass": safeValue(obj.maxclass),
        "varname": entry.name,
        "boxtext": readBoxText(obj),
        "rect": readRect(obj, "patching_rect"),
        "presentation_rect": readRect(obj, "presentation_rect"),
        "hidden": toBoolean(safeBoxAttr(obj, "hidden")),
        "background": toBoolean(safeBoxAttr(obj, "background"))
    };
}

function collectPatchlinesFromObject(entry, lines, seen) {
    var fromId = reportedBoxId(entry);
    var toId;
    var target;
    var outputs;
    var i;
    var connection;
    var dst;
    var key;
    try {
        outputs = entry.obj.patchcords.outputs || [];
    } catch (_err) {
        outputs = [];
    }
    for (i = 0; i < outputs.length; i++) {
        connection = outputs[i];
        dst = connection.dstobject;
        if (!dst) {
            continue;
        }
        // A patch cord may expose another wrapper for its destination.
        target = storedBox(dst, boxesById) || boxesByName[safeBoxAttr(dst, "varname")];
        toId = target ? reportedBoxId(target) : newBridgeId();
        key = [
            fromId,
            toInt(connection.outlet),
            toId,
            toInt(connection.inlet)
        ].join(":");
        if (seen[key]) {
            continue;
        }
        seen[key] = true;
        lines.push({
            "from_box_id": fromId,
            "outlet": toInt(connection.outlet),
            "to_box_id": toId,
            "inlet": toInt(connection.inlet)
        });
    }
}

function selectedDeviceInfo() {
    var thisDevice = resolveDeviceFingerprint(liveApi("this_device"));
    var selectedDevice = resolveDeviceFingerprint(liveApi("live_set view selected_track view selected_device"));
    return {
        "this_device": thisDevice,
        "selected_device": selectedDevice,
        "selected_device_is_this_device": fingerprintsMatch(thisDevice, selectedDevice)
    };
}

function resolveDeviceFingerprint(api) {
    var path;
    var trackInfo;
    var className;
    var apiType;
    if (!api || !api.id || String(api.id) === "0") {
        return null;
    }
    path = normalizeLivePath(safeValue(api.path));
    trackInfo = parseTrackScope(path);
    className = liveGet(api, "class_name");
    apiType = safeValue(api.type);
    return {
        "device_id": api.id,
        "live_path": path,
        "track_scope": trackInfo.track_scope,
        "track_index": trackInfo.track_index,
        "track_name": trackNameForPath(trackInfo.track_path),
        "device_index": trackInfo.device_index,
        "device_name": liveGet(api, "name"),
        "class_name": className || apiType,
        "device_type": apiType,
        "is_m4l": isM4LDevice(apiType, className)
    };
}

function parseTrackScope(path) {
    var value = String(path || "");
    var match;
    if (!value) {
        return {
            "track_scope": null,
            "track_index": null,
            "track_path": null,
            "device_index": null
        };
    }
    match = value.match(/^live_set tracks (\d+) devices (\d+)$/);
    if (match) {
        return {
            "track_scope": "track",
            "track_index": toInt(match[1]),
            "track_path": "live_set tracks " + match[1],
            "device_index": toInt(match[2])
        };
    }
    match = value.match(/^live_set return_tracks (\d+) devices (\d+)$/);
    if (match) {
        return {
            "track_scope": "return",
            "track_index": toInt(match[1]),
            "track_path": "live_set return_tracks " + match[1],
            "device_index": toInt(match[2])
        };
    }
    match = value.match(/^live_set master_track devices (\d+)$/);
    if (match) {
        return {
            "track_scope": "master",
            "track_index": null,
            "track_path": "live_set master_track",
            "device_index": toInt(match[1])
        };
    }
    return {
        "track_scope": "unknown",
        "track_index": null,
        "track_path": null,
        "device_index": null
    };
}

function trackNameForPath(trackPath) {
    var api;
    if (!trackPath) {
        return null;
    }
    api = liveApi(trackPath);
    return liveGet(api, "name");
}

function isM4LDevice(apiType, className) {
    var typeValue = String(apiType || "");
    var classValue = String(className || "");
    return typeValue === "MaxDevice" || /^MxDevice/.test(typeValue) || /^MxDevice/.test(classValue);
}

function bridgeSessionId(deviceFingerprint) {
    var deviceId = deviceFingerprint && deviceFingerprint.device_id;
    if (deviceId) {
        return BRIDGE_SESSION_PREFIX + deviceId;
    }
    return BRIDGE_SESSION_PREFIX + "unknown";
}

function validateActiveSession(params) {
    return findDeviceSession(params || {}, true);
}

function fingerprintsMatch(left, right) {
    if (!left || !right) {
        return false;
    }
    if (left.device_id && right.device_id) {
        return String(left.device_id) === String(right.device_id);
    }
    if (left.live_path && right.live_path) {
        return String(left.live_path) === String(right.live_path);
    }
    return false;
}

function resolveRequiredBox(boxId) {
    var value = requireString(boxId, "box_id");
    var entry = resolveBoxEntry(value);
    if (!entry) {
        throw bridgeError("max/box-not-found", "Unknown box id.", { "box_id": value });
    }
    return entry;
}

function reportedBoxId(entry) {
    var name = entry.name;
    if (name && boxesByName[name] === entry && (!boxesById[name] || boxesById[name] === entry)) {
        return name;
    }
    return entry.id;
}

function newBridgeId() {
    var id = bridgeIdPrefix + nextBridgeId++;
    while (reservedNames[id]) {
        id = bridgeIdPrefix + nextBridgeId++;
    }
    return id;
}

function indexBoxName(entry) {
    var name = safeBoxAttr(entry.obj, "varname");
    if (entry.name === name) {
        return;
    }
    if (entry.name && boxesByName[entry.name] === entry) {
        delete boxesByName[entry.name];
    }
    entry.name = name;
    if (name) {
        // Only names in this session's generated range can collide. The counter
        // remembers retired IDs without retaining deleted boxes or their names.
        if (typeof name === "string" && name.indexOf(bridgeIdPrefix) === 0) {
            var suffix = name.slice(bridgeIdPrefix.length);
            if (/^[1-9][0-9]*$/.test(suffix)) {
                if (Number(suffix) >= nextBridgeId) {
                    reservedNames[name] = true;
                } else if (!reservedNames[name] && name !== entry.id) {
                    boxesByName[name] = null;
                    return;
                }
            }
        }
        boxesByName[name] = boxesByName[name] === undefined ? entry : null;
    }
}

// Wrapper identity is only a hint for carrying private IDs across requests.
function storedBox(obj, index) {
    var entry;
    try {
        entry = index[obj._livemcpBridgeId];
    } catch (_err) {
        return null;
    }
    return entry && entry.obj === obj ? entry : null;
}

function registerBox(obj, id) {
    var entry;
    if (!id) {
        id = newBridgeId();
        try {
            obj._livemcpBridgeId = id;
        } catch (_err) {
            // The request's index also works with read-only wrappers.
        }
    }
    entry = { "id": id, "obj": obj, "index": bridgeIds.length };
    bridgeIds.push(entry);
    boxesById[id] = entry;
    indexBoxName(entry);
    return entry;
}

function refreshBridgeIds() {
    var previous = boxesById;
    var obj = this.patcher.firstobject;
    var entry;
    bridgeIds = [];
    boxesById = Object.create(null);
    boxesByName = Object.create(null);
    while (obj) {
        entry = storedBox(obj, previous);
        registerBox(obj, entry ? entry.id : null);
        obj = obj.nextobject;
    }
}

function resolveBoxEntry(boxId) {
    var entry = boxesById[boxId];
    var alias = boxesByName[boxId];
    if (alias === null || (entry && alias && entry !== alias)) {
        throw bridgeError("max/ambiguous-box", "Ambiguous box name. Rename the box in Max.",
            { "box_id": boxId });
    }
    return entry || alias || null;
}

function resolveBox(boxId) {
    var entry = resolveBoxEntry(boxId);
    return entry ? entry.obj : null;
}

function removeStoredBoxId(entry) {
    var last = bridgeIds.pop();
    if (last !== entry) {
        last.index = entry.index;
        bridgeIds[last.index] = last;
    }
    delete boxesById[entry.id];
    if (entry.name && boxesByName[entry.name] === entry) {
        delete boxesByName[entry.name];
    }
}

function setObjectAttr(obj, name, value) {
    if (name === "text") {
        try {
            obj.setattr(name, value);
            return;
        } catch (_err) {
            try {
                obj.message("text", value);
                return;
            } catch (_innerErr) {
                throw bridgeError(
                    "max/unsupported-attr",
                    "Could not set object text through the bridge.",
                    { "attr": name }
                );
            }
        }
    }
    try {
        obj.setattr(name, value);
    } catch (_setErr) {
        throw bridgeError(
            "max/unsupported-attr",
            "Could not set object attribute through the bridge.",
            { "attr": name }
        );
    }
}

function collectAttrs(obj, boxAttrs) {
    var getter = boxAttrs ? "getboxattr" : "getattr";
    var nameGetter = boxAttrs ? "getboxattrnames" : "getattrnames";
    var result = {};
    var names;
    var i;
    var value;

    try {
        names = obj[nameGetter]();
    } catch (_err) {
        names = [];
    }

    for (i = 0; i < names.length; i++) {
        try {
            value = normalizeValue(obj[getter](names[i]));
        } catch (_innerErr) {
            continue;
        }
        if (value !== null && value !== undefined) {
            result[names[i]] = value;
        }
    }

    return result;
}

function readBoxText(obj) {
    if (obj.boxtext !== undefined && obj.boxtext !== null) {
        return safeValue(obj.boxtext);
    }
    try {
        return safeValue(obj.getattr("text"));
    } catch (_err) {
        return null;
    }
}

function readRect(obj, attrName) {
    var rect = safeBoxAttr(obj, attrName);
    if (rect === null || rect === undefined) {
        return null;
    }
    return normalizeValue(rect);
}

function safePatcherAttr(name) {
    try {
        return normalizeValue(this.patcher.getattr(name));
    } catch (_err) {
        return null;
    }
}

function safeBooleanPatcherAttr(name) {
    var value = safePatcherAttr(name);
    if (value === null || value === undefined) {
        return false;
    }
    return toBoolean(value);
}

function safeWindowVisible() {
    try {
        if (this.patcher.wind) {
            return toBoolean(this.patcher.wind.visible);
        }
    } catch (_err) {
        // Ignore missing window access.
    }
    return false;
}

function safeBoxAttr(obj, name) {
    try {
        return normalizeValue(obj.getboxattr(name));
    } catch (_err) {
        return null;
    }
}

function normalizeValue(value) {
    var i;
    var copy;
    if (value === undefined || value === null) {
        return null;
    }
    if (typeof value === "number" || typeof value === "string" || typeof value === "boolean") {
        return value;
    }
    if (value instanceof Array) {
        copy = [];
        for (i = 0; i < value.length; i++) {
            copy.push(normalizeValue(value[i]));
        }
        return copy;
    }
    if (typeof value.length === "number") {
        copy = [];
        for (i = 0; i < value.length; i++) {
            copy.push(normalizeValue(value[i]));
        }
        return copy;
    }
    return safeValue(String(value));
}

function normalizeLivePath(value) {
    var text = safeValue(value);
    if (typeof text === "string" && text.length >= 2 && text.charAt(0) === "\"" && text.charAt(text.length - 1) === "\"") {
        return text.substring(1, text.length - 1);
    }
    return text;
}

function cloneObject(source) {
    return JSON.parse(JSON.stringify(source));
}

function safeValue(value) {
    if (value === undefined || value === null) {
        return null;
    }
    return value;
}

function toInt(value) {
    var parsed = parseInt(value, 10);
    if (isNaN(parsed)) {
        return 0;
    }
    return parsed;
}

function toBoolean(value) {
    if (value === true || value === 1 || value === "1") {
        return true;
    }
    return false;
}

function requireString(value, name) {
    if (typeof value !== "string" || value.length === 0) {
        throw bridgeError("max/invalid-params", name + " must be a non-empty string.", {});
    }
    return value;
}

function requireNumber(value, name) {
    var parsed = Number(value);
    if (isNaN(parsed)) {
        throw bridgeError("max/invalid-params", name + " must be numeric.", {});
    }
    return parsed;
}

function requireInt(value, name) {
    var parsed = parseInt(value, 10);
    if (isNaN(parsed)) {
        throw bridgeError("max/invalid-params", name + " must be an integer.", {});
    }
    return parsed;
}

function validateAttrValue(name, value) {
    if (name === "patching_rect" || name === "presentation_rect") {
        if (!(value instanceof Array) || value.length !== 4) {
            throw bridgeError(
                "max/invalid-params",
                name + " must be a four-element array.",
                { "attr": name }
            );
        }
    }
}

function markDirty() {
    try {
        this.patcher.message("dirty");
    } catch (_err) {
        // Ignore patchers that do not expose this message.
    }
}

function liveApi(path) {
    try {
        return new LiveAPI(path);
    } catch (_err) {
        return null;
    }
}

function liveGet(api, propertyName) {
    var raw;
    if (!api) {
        return null;
    }
    try {
        raw = api.get(propertyName);
    } catch (_err) {
        return null;
    }
    if (raw instanceof Array && raw.length > 0) {
        if (raw[0] === propertyName) {
            if (raw.length === 2) {
                return normalizeValue(raw[1]);
            }
            return normalizeValue(raw.slice(1));
        }
        if (raw.length === 1) {
            return normalizeValue(raw[0]);
        }
        return normalizeValue(raw);
    }
    return normalizeValue(raw);
}

function trySelectThisDevice() {
    var thisDevice = liveApi("this_device");
    var liveSetView = liveApi("live_set view");
    if (!thisDevice || !liveSetView || !thisDevice.id) {
        return false;
    }
    try {
        liveSetView.call("select_device", "id " + thisDevice.id);
        return true;
    } catch (_err) {
        return false;
    }
}

function okEnvelope(id, result) {
    return {
        "id": id,
        "status": "success",
        "result": result || {}
    };
}

function errorEnvelope(id, code, message, details) {
    return {
        "id": id,
        "status": "error",
        "error": {
            "code": code,
            "message": message,
            "details": details || {}
        }
    };
}

function bridgeError(code, message, details) {
    var err = new Error(message);
    err.code = code;
    err.details = details || {};
    return err;
}
