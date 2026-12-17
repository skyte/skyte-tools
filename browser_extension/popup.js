export async function requestChoices(api) {
    if (!await api.permissions.request({ permissions: ["downloads"] })) {
        return { status: "denied" };
    }
    return api.runtime.sendMessage({ action: "list" });
}

function bindPopup(api, document) {
    const choose = document.querySelector("#choose");
    const selection = document.querySelector("#selection");
    const code = document.querySelector("#code");
    const file = document.querySelector("#file");
    const retry = document.querySelector("#retry");
    const cancel = document.querySelector("#cancel");
    const status = document.querySelector("#status");
    const messages = {
        waiting: "Waiting for the selected download to finish.",
        retry: "Check Skyte for the file offer before retrying or pairing again.",
        denied: "Download access was declined. You can import the finished file in Skyte.",
        received: "Review the file and destination in Skyte.",
        unavailable: "The download or Skyte is unavailable. You can import the finished file in Skyte.",
        expired: "Create a new pairing code in Skyte.",
        invalid: "Check the pairing code and selected download.",
    };

    function render(result) {
        const pending = result.status === "waiting" || result.status === "retry";
        retry.hidden = result.status !== "retry";
        cancel.hidden = !pending;
        choose.hidden = pending;
        selection.hidden = true;
        code.value = "";
        status.textContent = messages[result.status] ?? "";
        status.hidden = !status.textContent;
    }

    async function update(button, operation) {
        button.disabled = true;
        try {
            const result = await operation();
            render(result);
            if (result.items) {
                const placeholder = new Option("Select a download", "");
                file.replaceChildren(placeholder);
                for (const item of result.items) {
                    const label = item.state === "in_progress" ? item.name + " (downloading)" : item.name;
                    file.add(new Option(label, String(item.id)));
                }
                selection.hidden = !result.items.length;
                if (selection.hidden) {
                    status.textContent = "No recent MP4 or WebM downloads.";
                    status.hidden = false;
                } else {
                    code.focus();
                }
            }
        } catch {
            render({ status: "unavailable" });
        } finally {
            button.disabled = false;
        }
    }

    async function refresh() {
        try {
            render(await api.runtime.sendMessage({ action: "status" }));
        } catch {
            render({ status: "unavailable" });
        }
    }

    choose.addEventListener("click", () => update(choose, () => requestChoices(api)));
    selection.addEventListener("submit", event => {
        event.preventDefault();
        update(document.querySelector("#send"), () => api.runtime.sendMessage({
            action: "arm", code: code.value, id: Number(file.value),
        }));
    });
    retry.addEventListener("click", () => update(retry, () => api.runtime.sendMessage({ action: "retry" })));
    cancel.addEventListener("click", () => update(cancel, () => api.runtime.sendMessage({ action: "cancel" })));
    api.storage.onChanged.addListener((changes, area) => {
        if (area === "session" && changes.pendingDownload) {
            refresh();
        }
    });
    refresh();
}

if (globalThis.document) {
    bindPopup(chrome, document);
}
