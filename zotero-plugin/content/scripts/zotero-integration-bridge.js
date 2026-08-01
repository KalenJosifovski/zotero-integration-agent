/* Local HTTP bridge. The Python worker is the only caller. */

const BRIDGE_PREFIX = "/zotero-integration/v1";
const TOKEN_PREF = "extensions.zoteroIntegrationBridge.bridgeToken";
const POINTER_MARKER = "<!-- zotero-integration-agent -->";
const CONNECTOR_SETTLE_DELAY_MS = 3000;

var ZoteroIntegrationBridge = {
    endpoints: [],
    notifierId: null,
    pendingTimers: new Map(),

    async startup() {
        this.register("/setup", ["POST"], this.setup.bind(this));
        this.register("/pending", ["POST"], this.pending.bind(this));
        this.register("/apply", ["POST"], this.apply.bind(this));
        this.notifierId = Zotero.Notifier.registerObserver(
            {
                notify: async (event, type, ids) => {
                    if (type !== "item") {
                        return;
                    }
                    if (event === "add") {
                        this.scheduleNewItems(ids);
                        this.scheduleNeedsFulltextParents(ids);
                    } else if (event === "modify") {
                        this.reschedulePendingItems(ids);
                        this.scheduleNeedsFulltextParents(ids);
                    }
                },
            },
            ["item"],
            "zotero-integration-bridge",
        );
        Zotero.debug("[Zotero Integration Bridge] Started");
    },

    async shutdown() {
        if (this.notifierId !== null) {
            Zotero.Notifier.unregisterObserver(this.notifierId);
            this.notifierId = null;
        }
        for (const timer of this.pendingTimers.values()) {
            clearTimeout(timer);
        }
        this.pendingTimers.clear();
        for (const path of this.endpoints) {
            delete Zotero.Server.Endpoints[path];
        }
        this.endpoints = [];
    },

    scheduleNewItems(ids) {
        for (const item of this.queueableItems(ids)) {
            this.scheduleItem(item.id);
        }
    },

    reschedulePendingItems(ids) {
        for (const id of ids) {
            if (this.pendingTimers.has(id)) {
                this.scheduleItem(id);
            }
        }
    },

    scheduleNeedsFulltextParents(ids) {
        for (const attachment of Zotero.Items.get(ids)) {
            const isFullTextAttachment = attachment
                && attachment.isAttachment()
                && ["application/pdf", "text/html"].includes(attachment.attachmentContentType);
            if (!isFullTextAttachment || !attachment.parentItemID) {
                continue;
            }
            const parent = Zotero.Items.get(attachment.parentItemID);
            if (
                parent
                && parent.isRegularItem()
                && parent.getTags().some((entry) => entry.tag === "ai/needs-fulltext")
            ) {
                this.scheduleNeedsFulltextRequeue(parent.id);
            }
        }
    },

    scheduleNeedsFulltextRequeue(id) {
        const existingTimer = this.pendingTimers.get(id);
        if (existingTimer) {
            clearTimeout(existingTimer);
        }
        const timer = setTimeout(() => {
            this.pendingTimers.delete(id);
            void this.requeueNeedsFulltextItem(id).catch((error) => Zotero.logError(error));
        }, CONNECTOR_SETTLE_DELAY_MS);
        this.pendingTimers.set(id, timer);
    },

    async requeueNeedsFulltextItem(id) {
        const item = Zotero.Items.get(id);
        if (
            !item
            || !item.isRegularItem()
            || item.deleted
            || !item.getTags().some((entry) => entry.tag === "ai/needs-fulltext")
        ) {
            return;
        }
        item.removeTag("ai/needs-fulltext");
        item.addTag("ai/pending", 0);
        await item.saveTx();
        Zotero.debug(`[Zotero Integration Bridge] Requeued ${item.key} after attachment update`);
    },

    queueableItems(ids) {
        const userLibraryId = Zotero.Libraries.userLibraryID;
        return Zotero.Items.get(ids).filter(
            (item) =>
                item
                && item.isRegularItem()
                && !item.deleted
                && item.libraryID === userLibraryId
                && !item.getTags().some((entry) => entry.tag.startsWith("ai/")),
        );
    },

    scheduleItem(id) {
        const existingTimer = this.pendingTimers.get(id);
        if (existingTimer) {
            clearTimeout(existingTimer);
        }
        const timer = setTimeout(() => {
            this.pendingTimers.delete(id);
            void this.queueSettledItem(id).catch((error) => Zotero.logError(error));
        }, CONNECTOR_SETTLE_DELAY_MS);
        this.pendingTimers.set(id, timer);
    },

    async queueSettledItem(id) {
        const item = Zotero.Items.get(id);
        if (!this.queueableItems([id]).length) {
            return;
        }
        if (!item.getTags().some((entry) => entry.tag.startsWith("status/"))) {
            item.addTag("status/to-read", 0);
        }
        item.addTag("ai/pending", 0);
        await item.saveTx();
        Zotero.debug(`[Zotero Integration Bridge] Queued item ${item.key} for analysis`);
    },

    register(suffix, methods, handler) {
        const path = `${BRIDGE_PREFIX}${suffix}`;
        const Endpoint = function () {};
        Endpoint.prototype = {
            supportedMethods: methods,
            init(data, sendResponseCallback) {
                Promise.resolve(handler(data))
                    .then((payload) => sendResponseCallback(200, "application/json", JSON.stringify(payload)))
                    .catch((error) => {
                        Zotero.logError(error);
                        const status = error.status || 400;
                        sendResponseCallback(
                            status,
                            "application/json",
                            JSON.stringify({ error: error.message }),
                        );
                    });
            },
        };
        Zotero.Server.Endpoints[path] = Endpoint;
        this.endpoints.push(path);
    },

    async setup(data) {
        const request = parseRequest(data);
        const existing = Zotero.Prefs.get(TOKEN_PREF);
        if (existing && existing !== request.token) {
            throw httpError(409, "Bridge token is already configured");
        }
        Zotero.Prefs.set(TOKEN_PREF, requireString(request, "token"));
        return { ok: true };
    },

    async pending(data) {
        const request = parseRequest(data);
        this.authorize(request);
        const search = new Zotero.Search();
        search.libraryID = Zotero.Libraries.userLibraryID;
        search.addCondition("tag", "is", "ai/pending");
        const ids = await search.search();
        const limit = Math.max(1, Math.min(Number(request.limit) || 1, 25));
        const items = ids
            .map((id) => Zotero.Items.get(id))
            .filter((item) => item && item.isRegularItem() && !item.deleted)
            .sort((left, right) => left.dateAdded.localeCompare(right.dateAdded))
            .slice(0, limit);
        return { items: await Promise.all(items.map((item) => serialiseItem(item))) };
    },

    async apply(data) {
        const request = parseRequest(data);
        this.authorize(request);
        const item = Zotero.Items.getByLibraryAndKey(
            Number(request.library_id),
            requireString(request, "item_key"),
        );
        if (!item || !item.isRegularItem() || item.deleted) {
            throw httpError(404, "Regular Zotero item was not found");
        }
        const subjectTags = requireStringArray(request, "subject_tags");
        const workflowTag = requireString(request, "workflow_tag");
        if (!workflowTag.startsWith("ai/")) {
            throw httpError(400, "workflow_tag must be an ai/* tag");
        }
        const pointerHtml = request.pointer_html === undefined
            ? null
            : requireString(request, "pointer_html");

        await Zotero.DB.executeTransaction(async () => {
            const existingTags = item.getTags().map((entry) => entry.tag);
            for (const tag of existingTags.filter((tag) => tag.startsWith("ai/"))) {
                item.removeTag(tag);
            }
            for (const tag of subjectTags) {
                if (!existingTags.includes(tag)) {
                    item.addTag(tag, 0);
                }
            }
            item.addTag(workflowTag, 0);
            await item.save();
            if (pointerHtml !== null) {
                await updatePointerNote(item, pointerHtml);
            }
        });
        return { ok: true };
    },

    authorize(request) {
        const token = Zotero.Prefs.get(TOKEN_PREF);
        if (!token || request.token !== token) {
            throw httpError(401, "Invalid bridge token");
        }
    },
};

async function serialiseItem(item) {
    const attachments = await Promise.all(
        item.getAttachments().map(async (id) => {
            const attachment = Zotero.Items.get(id);
            return {
                item_key: attachment.key,
                content_type: attachment.attachmentContentType || "",
                path: (await attachment.getFilePathAsync()) || "",
                requires_local_file: String(
                    attachment.attachmentLinkMode
                    !== Zotero.Attachments.LINK_MODE_LINKED_URL,
                ),
            };
        }),
    );
    const fields = {};
    for (const field of ["abstractNote", "publicationTitle", "date", "DOI", "url"]) {
        fields[field] = item.getField(field) || "";
    }
    return {
        library_id: item.libraryID,
        item_key: item.key,
        title: item.getField("title") || "Untitled",
        creators: item.getCreators().map((creator) => ({
            first_name: creator.firstName || "",
            last_name: creator.lastName || "",
            name: creator.name || "",
        })),
        fields,
        tags: item.getTags().map((entry) => entry.tag),
        attachments,
    };
}

async function updatePointerNote(parentItem, pointerHtml) {
    const notes = parentItem.getNotes().map((id) => Zotero.Items.get(id));
    const existing = notes.find((note) => note.getNote().includes(POINTER_MARKER));
    if (existing) {
        existing.setNote(pointerHtml);
        await existing.save();
        return;
    }
    const note = new Zotero.Item("note");
    note.parentID = parentItem.id;
    note.setNote(pointerHtml);
    await note.save();
}

function parseRequest(data) {
    if (!data) {
        return {};
    }
    if (typeof data === "object") {
        const body = data.data ?? data.body ?? data.postData;
        if (typeof body === "string") {
            return parseRequest(body);
        }
        return data;
    }
    const text = String(data);
    try {
        return JSON.parse(text);
    } catch (_error) {
        return Object.fromEntries(new URLSearchParams(text));
    }
}

function requireString(request, key) {
    const value = request[key];
    if (typeof value !== "string" || !value.trim()) {
        throw httpError(400, `${key} must be a non-empty string`);
    }
    return value.trim();
}

function requireStringArray(request, key) {
    const value = request[key];
    if (!Array.isArray(value) || !value.every((entry) => typeof entry === "string" && entry.trim())) {
        throw httpError(400, `${key} must be a list of strings`);
    }
    return value.map((entry) => entry.trim());
}

function httpError(status, message) {
    const error = new Error(message);
    error.status = status;
    return error;
}
