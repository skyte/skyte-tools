const HOST_NAME = "tools.skyte.video_downloader";
const PENDING_KEY = "pendingDownload";
const INVITATION_MS = 60 * 60 * 1000;
const SAFE_DOWNLOADS = new Set(["safe", "allowlistedByPolicy", "deepScannedSafe"]);

function isVideoDownload(item) {
    return item && SAFE_DOWNLOADS.has(item.danger)
        && (item.state === "in_progress" || (item.state === "complete" && item.exists))
        && /^[a-z]:[\\/][^:*?"<>|\u0000-\u001f\u007f]+\.(?:mp4|webm)$/i.test(item.filename);
}

export function wireHandoff(api, now = Date.now) {
    const storage = api.storage.session;
    let tail = Promise.resolve();
    let downloadEvents;

    function serial(work) {
        const operation = tail.then(work);
        tail = operation.catch(() => {});
        return operation;
    }

    async function clear() {
        await storage.remove(PENDING_KEY);
        await api.alarms.clear(PENDING_KEY);
    }

    async function current() {
        const pending = (await storage.get(PENDING_KEY))[PENDING_KEY];
        if (pending && pending.expiresAt <= now()) {
            await clear();
            return undefined;
        }
        return pending;
    }

    function state(pending) {
        return { status: pending ? (pending.retry ? "retry" : "waiting") : "idle" };
    }

    async function tryDelivery(pending, explicitRetry = false) {
        if (pending.retry && !explicitRetry) {
            return state(pending);
        }
        const [item] = await api.downloads.search({ id: pending.id });
        if (!isVideoDownload(item) || item.id !== pending.id) {
            await clear();
            return { status: "unavailable" };
        }
        if (item.state !== "complete") {
            return state(pending);
        }
        if (pending.expiresAt <= now()) {
            await clear();
            return { status: "expired" };
        }
        // A service worker restart during native messaging leaves an explicit retry.
        await storage.set({ [PENDING_KEY]: { ...pending, retry: true } });
        try {
            const response = await api.runtime.sendNativeMessage(HOST_NAME, {
                version: 1,
                code: pending.code,
                path: item.filename,
            });
            if (response?.status === "received") {
                await clear();
                return { status: "received" };
            }
        } catch {
            // The desktop may have accepted the offer before the connection closed.
        }
        return { status: "retry" };
    }

    async function onDownloadChanged(delta) {
        const pending = await current();
        if (!pending || delta.id !== pending.id) {
            return;
        }
        if (delta.state?.current === "interrupted") {
            await clear();
        } else if (delta.state?.current === "complete") {
            await tryDelivery(pending);
        }
    }

    function reportUpdateFailure() {
        console.error("Could not update the selected download.");
    }

    const changed = delta => serial(() => onDownloadChanged(delta)).catch(reportUpdateFailure);
    const erased = id => serial(async () => {
        if ((await current())?.id === id) {
            await clear();
        }
    }).catch(reportUpdateFailure);

    function listenForDownloads() {
        if (downloadEvents || !api.downloads?.onChanged) {
            return;
        }
        downloadEvents = api.downloads;
        downloadEvents.onChanged.addListener(changed);
        downloadEvents.onErased.addListener(erased);
    }

    async function handle(message) {
        const pending = await current();
        if (message?.action === "status") {
            return state(pending);
        }
        if (message?.action === "cancel") {
            await clear();
            return { status: "idle" };
        }
        if (!await api.permissions.contains({ permissions: ["downloads"] })) {
            return { status: "denied" };
        }
        listenForDownloads();
        if (message?.action === "list") {
            const recent = await api.downloads.search({ orderBy: ["-startTime"], limit: 75 });
            return { items: recent.filter(isVideoDownload).slice(0, 20).map(item => ({
                id: item.id,
                name: item.filename.split(/[\\/]/).at(-1),
                state: item.state,
            })) };
        }
        if (message?.action === "retry") {
            return pending ? tryDelivery(pending, true) : { status: "expired" };
        }
        if (message?.action !== "arm" || !Number.isSafeInteger(message.id) || message.id < 0
            || typeof message.code !== "string" || !/^[a-f0-9]{32}$/.test(message.code)) {
            return { status: "invalid" };
        }
        if (pending) {
            return state(pending);
        }
        const [item] = await api.downloads.search({ id: message.id });
        if (!isVideoDownload(item) || item.id !== message.id) {
            return { status: "unavailable" };
        }
        const selection = { id: item.id, code: message.code, expiresAt: now() + INVITATION_MS, retry: false };
        await api.alarms.create(PENDING_KEY, { when: selection.expiresAt });
        await storage.set({ [PENDING_KEY]: selection });
        return tryDelivery(selection);
    }

    api.runtime.onMessage.addListener((message, sender, reply) => {
        if (sender.id !== api.runtime.id) {
            return false;
        }
        serial(() => handle(message)).then(reply, () => reply({ status: "unavailable" }));
        return true;
    });
    api.alarms.onAlarm.addListener(alarm => {
        if (alarm.name === PENDING_KEY) {
            return serial(current).catch(reportUpdateFailure);
        }
    });
    api.permissions.onAdded.addListener(listenForDownloads);
    api.permissions.onRemoved.addListener(({ permissions }) => {
        if (permissions?.includes("downloads")) {
            downloadEvents?.onChanged.removeListener(changed);
            downloadEvents?.onErased.removeListener(erased);
            downloadEvents = undefined;
            return serial(clear).catch(reportUpdateFailure);
        }
    });
    listenForDownloads();
}

if (globalThis.chrome?.runtime?.id) {
    wireHandoff(chrome);
}
