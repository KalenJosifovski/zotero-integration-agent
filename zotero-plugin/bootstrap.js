/* Bootstrap Zotero Integration Bridge using the Zotero 9 extension layout. */

var chromeHandle;
var ZoteroIntegrationBridge;

function install(data, reason) {}

async function startup({ rootURI }, reason) {
    const addonStartup = Components.classes[
        "@mozilla.org/addons/addon-manager-startup;1"
    ].getService(Components.interfaces.amIAddonManagerStartup);
    chromeHandle = addonStartup.registerChrome(
        Services.io.newURI(rootURI + "manifest.json"),
        [["content", "zotero-integration-bridge", rootURI + "content/"]],
    );

    const context = { Components, Services, URLSearchParams, Zotero };
    Services.scriptloader.loadSubScript(
        rootURI + "content/scripts/zotero-integration-bridge.js",
        context,
    );
    ZoteroIntegrationBridge = context.ZoteroIntegrationBridge;
    await ZoteroIntegrationBridge.startup();
}

async function shutdown(data, reason) {
    if (reason === APP_SHUTDOWN) {
        return;
    }
    await ZoteroIntegrationBridge?.shutdown();
    ZoteroIntegrationBridge = undefined;
    if (chromeHandle) {
        chromeHandle.destruct();
        chromeHandle = null;
    }
}

function uninstall(data, reason) {}
