# Installation and verification

This guide activates the implementation without changing `~/zotero-migration`.
Keep Zotero open while the worker runs: the bridge is intentionally a
loopback-only Zotero plugin, rather than a direct database writer.

## 1. Install the Zotero bridge

1. In Zotero, open **Tools → Plugins**.
2. Click the cog menu, choose **Install Add-on From File…**, and select
   `dist/zotero-integration-bridge.xpi` from this project.
3. Restart Zotero when prompted.
4. In **Settings → Advanced**, ensure **Allow other applications on this
   computer to communicate with Zotero** is enabled. This starts Zotero's local
   connector server on `127.0.0.1:23119`; the bridge adds its own private path
   and bearer token on that server.

The bridge is not reachable from the network. It accepts calls only through
Zotero's localhost connector server and requires a random token stored with
mode `0600` in the agent support directory. Its update manifest is hosted as a
GitHub release asset solely because Zotero 9 requires an HTTPS update URL.

## 2. Configure automatic queueing

In **Tools → Actions & Tags**, create an enabled action:

- Event: `createItem`
- Operation: `Script`
- Script: paste [`actions-and-tags/create-item.js`](actions-and-tags/create-item.js)

This adds `ai/pending` to a newly created regular item, or to the regular parent
when the event is an attachment. It does not alter subject or `status/*` tags.

## 3. Register the worker

From this project directory, run:

```zsh
pixi run intake-init
```

This creates only:

- `~/Library/Application Support/zotero-integration-agent/bridge-token`
- `~/Library/Application Support/zotero-integration-agent/state.sqlite`
- a rotated `agent.log` (up to 5 MB total) once processing starts.

It registers the token with the running Zotero bridge. If you need to replace a
lost token, reinstall the bridge, then repeat this step.

## 4. Verify one item manually

1. Add a test item in Zotero (or apply `ai/pending` to an existing non-critical
   item).
2. Run:

   ```zsh
   pixi run intake-once
   ```

3. Confirm the result:

   - a canonical Markdown note exists in `~/LLM_wiki/wiki/01_Literature/` and
     ends in `--ZOTEROITEMKEY.md`;
   - its frontmatter contains the matching `zotero_key` and `zotero_uri`;
   - the source Zotero item has one `ai/processed`, `ai/review`, or `ai/failed`
     tag, plus any approved canonical subject tags;
   - Zotero has one child note with the **AI Literature Note** pointer.

`ai/review` means the note was made but the suggested subject tags were not
applied. Add or adjust tags manually, then requeue by applying `ai/pending`.
`ai/failed` means the worker kept a concise diagnostic in `state.sqlite`; check
`agent.log`, fix the cause, then requeue.

## 5. Enable the scheduled worker

After the manual test passes, install the user LaunchAgent:

```zsh
cp launchd/com.kalen.zotero-integration-agent.plist \
  ~/Library/LaunchAgents/com.kalen.zotero-integration-agent.plist
launchctl bootstrap "gui/$(id -u)" \
  ~/Library/LaunchAgents/com.kalen.zotero-integration-agent.plist
```

It runs once at login and every 10 minutes thereafter, processing at most one
pending item each time. To disable it later:

```zsh
launchctl bootout "gui/$(id -u)" \
  ~/Library/LaunchAgents/com.kalen.zotero-integration-agent.plist
```

The plist is deliberately not installed automatically: activating a login
agent and installing a Zotero extension are user-level system changes.
