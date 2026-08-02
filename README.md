# Zotero Integration Agent

Local, bounded-concurrency processing for Zotero items tagged `ai/pending`.

This project is deliberately separate from `~/zotero-migration`. The migration
project is historical provenance and is not imported, modified, or used as a
runtime dependency.

## Boundaries

- Zotero remains the canonical owner of bibliographic data, attachments, notes,
  tags, transactions, and sync.
- This agent owns one-time OMP requests, Markdown creation, the initial
  Obsidian note location, local processing state, and validation before a
  result reaches Zotero. Once it creates a Markdown note, that note belongs to
  the separate Wiki Agent.
- The Zotero plugin will only read a validated result envelope and apply the
  requested Zotero-side changes. It will not validate prose content or Obsidian
  paths.

## Controlled vocabulary

`config/tag-vocabulary.json` is the live agent's canonical tag registry. It was
copied from taxonomy version 1.4 in `~/zotero-migration/taxonomy.yaml` on
2026-07-30.

The bridge assigns `status/to-read` only when it first queues a newly added
item. It otherwise preserves all user-controlled `status/*` tags. The agent
may assign canonical subject tags and `ai/*` workflow tags, but does not copy
status tags into the Markdown note or change a status after initial queueing.

OMP proposes subject tags for each pending item. The worker only validates that
the proposed tags and workflow state belong to this controlled vocabulary.

## Initial result contract

The worker keeps no per-item JSON files. It validates OMP output in memory and
stores only small retry/path records in one SQLite database. The contract ensures
that:

- all subject tags exist in the controlled vocabulary;
- facet and total tag limits are respected;
- only `ai/*` workflow tags are agent-assignable;
- Markdown frontmatter identifies the same Zotero parent item as the result;
- generated Markdown contains the fixed literature-note section structure.

The validator intentionally does not assess the truth, quality, or placement of
note content. Those are owned by the integration agent's processing policy.

## One-way handoff

The agent creates a literature note only when no Markdown filename ending in
`--ZOTEROITEMKEY.md` exists. It never opens, edits, moves, or deletes an
existing Markdown note. Requeued items with an existing note are marked
`ai/handed-off`, logged, and skipped without an OMP request.

## Setup order

1. Install the bundled Zotero bridge plugin from `zotero-plugin/`.
2. Disable any old Actions & Tags rule that adds `ai/pending`; the bridge owns
   this handoff directly.
3. Run `pixi run intake-init` to create the small local support directory and
   register the bridge token.
4. Run `pixi run intake-once` to process one source-gated batch manually.
5. Install the bundled LaunchAgent after manual verification.

See [SETUP.md](SETUP.md) for the precise activation and verification steps.

The bridge queues newly added regular items itself, including items that arrive
through Zotero sync. Browser Connector saves may update an item several times,
so the bridge waits until an item's updates have been quiet for three seconds
before adding `status/to-read` and `ai/pending`. This prevents Connector
metadata or attachment updates from overwriting the workflow tags. The worker
waits briefly for PDF acquisition and up to 24 hours for a declared local
attachment. It creates a literature note only from a local PDF or substantive
extracted snapshot text from a web-native Zotero item; journal-like records
require a local PDF. Otherwise it marks the item `ai/needs-fulltext`. OMP
deadlines enter `ai/retry` twice before becoming terminal `ai/failed`.
One persistent local worker drains ready backlogs with at most five concurrent
OMP analyses, while keeping Zotero, Obsidian, and SQLite updates serial.
The packaged bridge supports Zotero 8–10, including the installed Zotero 9.0.6
on this Mac.

## Add-on updates

The bridge uses Zotero's add-on update feed. To check immediately, open
**Tools → Plugins**, open the gear menu, and choose **Check for Updates**.
Install the offered bridge update and restart Zotero. No manual XPI download is
needed for later releases.
