import assert from "node:assert/strict";
import test from "node:test";

import { wireHandoff } from "../background.js";
import { requestChoices } from "../popup.js";

const CODE = "0".repeat(32);
const HOST_NAME = "tools.skyte.video_downloader";
const NOW = 1_000;

function event() {
    const listeners = new Set();
    return {
        addListener: listener => listeners.add(listener),
        removeListener: listener => listeners.delete(listener),
        clear: () => listeners.clear(),
        emit: (...args) => Promise.all(Array.from(listeners, listener => listener(...args))),
    };
}

function fixture(allowed = true) {
    let time = NOW;
    let grant = allowed;
    let pending = {};
    let beforeSearch;
    let send = async () => ({ status: "received" });
    const selected = {
        id: 7, state: "in_progress", filename: "C:\\Downloads\\Größe.mp4",
        danger: "safe", exists: false, url: "https://example.test/clip.mp4?token=sample",
    };
    const unrelated = { ...selected, id: 8, filename: "C:\\Downloads\\unrelated.webm" };
    const items = new Map([[selected.id, selected], [unrelated.id, unrelated]]);
    const messages = [];
    const alarms = new Map();
    const api = {
        alarms: {
            create: async (name, alarm) => alarms.set(name, alarm),
            clear: async name => alarms.delete(name),
            onAlarm: event(),
        },
        storage: {
            session: {
                get: async key => ({ [key]: structuredClone(pending[key]) }),
                set: async fields => Object.assign(pending, structuredClone(fields)),
                remove: async key => delete pending[key],
            },
        },
        permissions: {
            request: async () => grant,
            contains: async () => grant,
            onAdded: event(),
            onRemoved: event(),
        },
        runtime: {
            id: "skyte-extension",
            onMessage: event(),
            sendMessage: message => new Promise(resolve => {
                api.runtime.onMessage.emit(message, { id: api.runtime.id }, resolve);
            }),
            sendNativeMessage: async (host, message) => {
                messages.push({ host, message });
                return send();
            },
        },
    };
    const downloads = {
        onChanged: event(),
        onErased: event(),
        search: async query => {
            beforeSearch?.(query);
            const matching = query.id === undefined ? [...items.values()] : [items.get(query.id)].filter(Boolean);
            return structuredClone(matching);
        },
    };
    Object.defineProperty(api, "downloads", { get: () => grant ? downloads : undefined });
    wireHandoff(api, () => time);

    return {
        api, selected, unrelated, messages, items, alarms,
        arm: (id = selected.id) => api.runtime.sendMessage({ action: "arm", id, code: CODE }),
        status: () => api.runtime.sendMessage({ action: "status" }),
        retry: () => api.runtime.sendMessage({ action: "retry" }),
        cancel: () => api.runtime.sendMessage({ action: "cancel" }),
        change: async (item, state) => {
            item.state = state;
            item.exists = state === "complete";
            await downloads.onChanged.emit({ id: item.id, state: { current: state } });
        },
        allow: async () => {
            grant = true;
            await api.permissions.onAdded.emit({ permissions: ["downloads"] });
        },
        advance: ms => { time += ms; },
        sendWith: callback => { send = callback; },
        beforeSearch: callback => { beforeSearch = callback; },
        restart: ({ browser = false } = {}) => {
            for (const listener of [
                api.runtime.onMessage, api.permissions.onAdded, api.permissions.onRemoved, api.alarms.onAlarm,
                downloads.onChanged, downloads.onErased,
            ]) {
                listener.clear();
            }
            if (browser) {
                pending = {};
            }
            wireHandoff(api, () => time);
        },
    };
}

test("downloads permission is optional and the popup lists only safe video basenames", async () => {
    const f = fixture(false);
    assert.deepEqual(await requestChoices(f.api), { status: "denied" });
    assert.deepEqual(await f.status(), { status: "idle" });
    await f.allow();
    f.items.set(9, { ...f.selected, id: 9, filename: "C:\\Downloads\\unfinished.mp4.crdownload" });
    f.items.set(10, { ...f.selected, id: 10, danger: "dangerous" });
    const response = await requestChoices(f.api);
    assert.deepEqual(response.items, [
        { id: 7, name: "Größe.mp4", state: "in_progress" },
        { id: 8, name: "unrelated.webm", state: "in_progress" },
    ]);
    assert.deepEqual(f.messages, []);
});

test("only the chosen completed item yields one envelope, even with repeated events", async () => {
    const f = fixture();
    assert.deepEqual(await f.arm(), { status: "waiting" });
    await f.change(f.unrelated, "complete");
    assert.deepEqual(f.messages, []);
    await Promise.all([f.change(f.selected, "complete"), f.change(f.selected, "complete")]);
    assert.deepEqual(f.messages, [{
        host: HOST_NAME,
        message: { version: 1, code: CODE, path: f.selected.filename },
    }]);
    assert.deepEqual(await f.status(), { status: "idle" });
    assert.equal(f.alarms.size, 0);
});

test("completion racing with selection is delivered during arming", async () => {
    const f = fixture();
    let searches = 0;
    f.beforeSearch(query => {
        if (query.id === f.selected.id && ++searches === 2) {
            f.selected.state = "complete";
            f.selected.exists = true;
        }
    });
    assert.deepEqual(await f.arm(), { status: "received" });
    assert.equal(f.messages.length, 1);
});

test("interruption, cancellation, and expiry clear pending selections", async () => {
    const f = fixture();
    await f.arm();
    await f.change(f.selected, "interrupted");
    assert.deepEqual(await f.status(), { status: "idle" });
    await f.change(f.selected, "in_progress");
    await f.arm();
    await f.cancel();
    await f.change(f.selected, "complete");
    assert.deepEqual(f.messages, []);
    await f.change(f.selected, "in_progress");
    await f.arm();
    f.advance(60 * 60 * 1000);
    await f.api.alarms.onAlarm.emit({ name: "pendingDownload" });
    assert.deepEqual(await f.status(), { status: "idle" });
    assert.equal(f.alarms.size, 0);
});

test("a failed acknowledgement needs explicit retry of the same download after worker restart", async () => {
    const f = fixture();
    await f.arm();
    f.sendWith(async () => { throw new Error("Native host stopped before acknowledgement"); });
    await f.change(f.selected, "complete");
    f.restart();
    await f.change(f.selected, "complete");
    assert.deepEqual(await f.arm(f.unrelated.id), { status: "retry" });
    assert.equal(f.messages.length, 1);
    f.sendWith(async () => ({ status: "received" }));
    assert.deepEqual(await f.retry(), { status: "received" });
    assert.deepEqual(f.messages[1], f.messages[0]);
    assert.deepEqual(await f.status(), { status: "idle" });
});

test("a browser restart requires a new pairing and completed unsafe files cannot be sent", async () => {
    const f = fixture();
    await f.arm();
    f.restart({ browser: true });
    await f.change(f.selected, "complete");
    assert.deepEqual(await f.status(), { status: "idle" });
    f.selected.danger = "accepted";
    assert.deepEqual(await f.arm(), { status: "unavailable" });
    f.selected.danger = "safe";
    f.selected.exists = false;
    assert.deepEqual(await f.arm(), { status: "unavailable" });
    assert.deepEqual(f.messages, []);
});
