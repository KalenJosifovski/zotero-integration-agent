/**
 * Actions & Tags script: queue new parent items for the integration agent.
 *
 * Event: createItem
 * Operation: Script
 */
if (!item) {
    return;
}

const parent = item.isRegularItem()
    ? item
    : item.parentID
      ? Zotero.Items.get(item.parentID)
      : null;
if (!parent || !parent.isRegularItem() || parent.deleted) {
    return;
}

if (!parent.hasTag("ai/pending")) {
    parent.addTag("ai/pending");
    await parent.saveTx();
}
