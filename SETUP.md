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

## 2. Automatic queueing

The bridge queues every newly added regular item in your personal library with
`status/to-read` and `ai/pending`, including items that arrive through Zotero
sync. It preserves an existing `status/*` tag, and ignores attachments, notes,
annotations, and items that already have an `ai/*` workflow tag. Disable the old
`zotero-integration-agent` rule in **Actions & Tags** after installing this bridge
version.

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

## 4. Verify one batch manually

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
   - the source Zotero item has one `ai/pending`, `ai/retry`, `ai/processed`,
     `ai/review`, `ai/failed`, `ai/handed-off`, or `ai/needs-fulltext`
     tag, a human-controlled `status/*` tag (initially `status/to-read`), and
     any approved canonical subject tags;
   - unless the item is `ai/needs-fulltext`, Zotero has one child note with the
     **AI Literature Note** pointer.

`ai/review` means the note was made but the suggested subject tags were not
applied. Add or adjust tags manually; requeuing is unnecessary because the
Zotero agent will not rewrite an existing note.
`ai/failed` means the worker kept a concise diagnostic in `state.sqlite`; check
`agent.log`, fix the cause, then requeue.
`ai/retry` means an OMP deadline will be retried automatically, first after 15
minutes and then after 45 minutes. It becomes `ai/failed` only after the second
retry also reaches its deadline.
`ai/handed-off` means a requeued item already had its Markdown handoff note, so
the worker left it untouched.
`ai/needs-fulltext` means automatic retrieval did not provide a local PDF or a
substantive extracted snapshot. No Markdown or Zotero pointer note was created;
adding a PDF or snapshot attachment automatically returns the parent to
`ai/pending`.

The worker leaves a new item as `ai/pending` for 10 minutes to allow automatic
PDF retrieval to finish. If Zotero reports a locally stored PDF or snapshot
that has not downloaded yet, it instead waits for up to 24 hours. It creates a
note from a local PDF, or from an extracted snapshot-text cache with at least
200 non-whitespace characters when the Zotero item is web-native. Journal-like
items require a local PDF. It does not use raw snapshot HTML or the live URL as
an automatic fallback. Each item-analysis job has a 15-minute total OMP budget.

## 5. Enable the persistent worker

After the manual test passes, install the user LaunchAgent:

```zsh
launchctl bootout "gui/$(id -u)" \
  ~/Library/LaunchAgents/com.kalen.zotero-integration-agent.plist 2>/dev/null || true
cp launchd/com.kalen.zotero-integration-agent.plist \
  ~/Library/LaunchAgents/com.kalen.zotero-integration-agent.plist
launchctl bootstrap "gui/$(id -u)" \
  ~/Library/LaunchAgents/com.kalen.zotero-integration-agent.plist
```

It starts one worker at login and restarts it only if it exits unexpectedly. The
worker runs up to five OMP analyses concurrently, drains ready backlogs in
batches, and checks Zotero again only every 10 minutes while idle. To disable it
later:

```zsh
launchctl bootout "gui/$(id -u)" \
  ~/Library/LaunchAgents/com.kalen.zotero-integration-agent.plist
```

## Requeue upgraded web snapshots

After installing a bridge version that supports the web-native snapshot policy,
review then apply the one-time migration for existing `ai/needs-fulltext` items:

```zsh
pixi run intake-requeue-eligible-needs --dry-run
pixi run intake-requeue-eligible-needs
```

It requeues only eligible `webpage`, `blogPost`, `forumPost`,
`encyclopediaArticle`, and `newspaperArticle` snapshots with at least 200
non-whitespace extracted characters. Journal-like items still require a local
PDF.

The plist is deliberately not installed automatically: activating a login
agent and installing a Zotero extension are user-level system changes.
