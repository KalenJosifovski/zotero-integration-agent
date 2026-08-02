/** Regression tests for the local Zotero bridge source-eligibility hook. */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const bridgeSource = readFileSync(
    new URL("../zotero-plugin/content/scripts/zotero-integration-bridge.js", import.meta.url),
    "utf8",
);

function loadBridge(itemType, cacheText) {
    const tags = ["ai/needs-fulltext"];
    let saved = false;
    const attachment = {
        attachmentContentType: "text/html",
        isAttachment: () => true,
        parentItemID: 1,
        getFilePathAsync: async () => "/tmp/snapshot.html",
    };
    const parent = {
        deleted: false,
        id: 1,
        itemType,
        isRegularItem: () => true,
        getAttachments: () => [2],
        getTags: () => tags.map((tag) => ({ tag })),
        removeTag: (tag) => tags.splice(tags.indexOf(tag), 1),
        addTag: (tag) => tags.push(tag),
        saveTx: async () => {
            saved = true;
        },
    };
    const context = {
        Zotero: {
            File: { getContentsAsync: async () => cacheText },
            Items: { get: (id) => (id === 1 ? parent : attachment) },
            debug: () => {},
        },
        clearTimeout,
        setTimeout,
    };
    vm.runInNewContext(bridgeSource, context);
    return { bridge: context.ZoteroIntegrationBridge, saved: () => saved, tags };
}

test("journal snapshot modifications do not requeue needs-fulltext parents", async () => {
    const loaded = loadBridge("journalArticle", "x".repeat(1_000));

    await loaded.bridge.requeueNeedsFulltextItem(1);

    assert.deepEqual(loaded.tags, ["ai/needs-fulltext"]);
    assert.equal(loaded.saved(), false);
});

test("usable web-native snapshots requeue needs-fulltext parents", async () => {
    const loaded = loadBridge("webpage", "x".repeat(200));

    await loaded.bridge.requeueNeedsFulltextItem(1);

    assert.deepEqual(loaded.tags, ["ai/pending"]);
    assert.equal(loaded.saved(), true);
});
