# Architecture and data ownership

The core accepts normalized source records. It has no Chrome, X, React, or Draft.js dependency. Adapters translate provider data at ingestion; the CLI dispatches to them. Skills perform semantic curation through commands, never by changing provider facts.

## Authoritative data

- `archive.toml`: instance title and network policy.
- `raw/archive.json`: schema-versioned current records, collection entries, assets, taxonomy, labels, and synthesis.
- `raw/evidence/`: immutable provider observations, retained separately from the current normalized snapshot.
- `raw/sync-state.json`: authoritative unfinished scan baselines, pending collection decisions, and attempt rotation; included in source backups. `.archive/sync/` holds per-run reports and resumable capture checkpoints.
- `media/`: archived bytes. Each asset has a URL identity and verified byte digest. These files require backups.

Entries identify collection decisions. Records identify source content and can be members of several entries. Captured thread/context records are not additional user likes. New adapter entry IDs are namespaced; migrated IDs remain stable so old synthesis citations survive.

A source observation may be incomplete. Never replace complete content with a known truncated preview, or treat absence on a later page as proof of deletion. Older observations must not roll back newer known content. Preserve unexplained differences and gaps rather than inventing facts.

## Persistence

Writers use a single-host advisory file lock. A source update is one temporary file plus atomic replace; source parsing and its expected hash use the same bytes. External edits are checked before committing. Advisory locking does not serialize editors or other machines; cloud-folder multi-host writing is unsupported.

Capture observations are saved before later navigation. Checkpoints carry file hashes. Interrupted scans can replay the already observed scroll prefix to reconstruct X's virtualized DOM, then continue under page/time/scroll budgets. Observed coverage is not a guarantee of platform completeness.

## Publication

Mutating commands publish one validated SQLite file via atomic replacement. It includes the source digest. During a write or after a failed index update, `loom search` can query the last committed JSON snapshot through the same SQLite schema in memory. The archive JSON remains authoritative. The read-only record search script warns when the published file is behind.

`catalog` computes visibility at query time. `daily_entries` includes uncategorized, active, pinned and grace-period entries. `daily_records` requires a member, context or direct quotation relationship with a visible entry. A manual hide takes priority over a pin. Expiration uses the last review or publication date. Short-lived entries leave the daily view at 31 days. Tactical entries are flagged at 91 and leave at 105. Hiding or aging never deletes evidence.

The Markdown renderer uses the same views. Mixed or historical citations go to history with links to the correct page. A manifest stores the next time boundary, verified file stamps and generated files. Missing media use placeholders. Ordinary files are installed individually with the manifest last. A subsequent build repairs an interrupted publication. The full media check always verifies file contents.

Local overlays survive source imports. Missing labels and the content-change flag on labeled entries drive incremental curation. Collection-only changes never request a new judgement. The host retains numbered input versions and raw responses. The engine protects existing labels, accepts independent valid items and emits before/after receipts under one writer lock. Automatic summaries cite their owning entry in the renderer. Explicit cross-topic edits still require an atomic validated `curate` request.

## Extension

Add another source adapter producing normalized blocks and evidence. Core blocks are markdown, image, video, quote, and divider. Media and textual formats coexist in a record. Do not add speculative plugin registries or parallel models without a concrete source requirement.

The synthetic demo exercises a non-X source without browser access. Source adapters and browser transport can evolve independently of local knowledge bases.

## Incremental collection discovery

Discovery verifies account, route, and explicit viewer actions. A known overlap is a bounded observation. Reposts resolve to the original post. An observed entry can acquire a second relationship using verified list evidence without another detail request. The daily CLI scans both heads and retains uncompleted recent work in the existing attempt ledger. It leaves historical anchors untouched. `sync-x --history` enables bounded historical discovery, using the original historical baselines. On an interrupted daily run the original time and entry caps still apply. The engine resolves a pending import from its recorded before and after digests and stops on a conflict.

## Reference scope

Capture and ingestion share one reference-scope calculation: author-thread and required parent-context nodes are roots; their explicit quotes, repost targets, and used article TWEET entities are direct references. References inside those referenced records remain links. Reports and entries preserve `reference_depth: 1` and `excluded_reference_edges`. This boundary avoids unbounded traversal into unrelated topics. Missing direct references remain explicit gaps; out-of-scope edges do not imply failed capture. Existing evidence and previously stored deeper records are retained.


## Evidence reuse and retries

A stale selected observation cannot replace the entry's latest membership, context, coverage or scope. Associated records may still merge by their own observation timestamps and identity/relationship checks. `ignored_stale` refers to the selected entry decision; `merged_records` reports useful record updates. Imported evidence does not automatically clear an older entry's gaps.

Sync records consecutive incomplete attempts and pause reasons in existing attempt state. Temporary failures retry next run. Three consecutive incomplete attempts, authentication failure or extraction errors pause a source for explicit review. Retry scheduling uses the committed entry coverage. An exhausted page queue with a remaining import gap is paused for review. A browser-wide outage leaves per-post retry counts intact for work requiring pages and allows ready checkpoints to be imported offline. A daily resume first finishes its interrupted detail, then prefers fresh discoveries. Explicit history resume can unlock items associated with that history run. There are no calendar delays or code-fingerprint unlocks. Cumulative scroll budgets remain intact.

## Reviewed removal

Cleanup preview shows entry identities, reasons, shared dependencies, explicit note/synthesis replacements and unresolved validation errors. After human confirmation the host applies the same request. There is no approval token, preview-time whole-archive hash or plan equality check. Apply calculates removal from current dependencies under the writer lock, validates references and saves an operation snapshot. The host rechecks the relevant content and text repairs before executing; unrelated archive edits do not invalidate the request.

Removal is limited to selected entries and their dependency closure that no retained record or entry needs. Unrelated orphan records are not opportunistically collected. Shared quote/reply/member/context records and shared media metadata survive. Physical media, immutable evidence and an operation snapshot remain; this is active-archive removal, not secure erasure. A subsequent build publishes the new view.

Optional `deleted_entries` in the source snapshot records entry/source identities, reason and time. X discovery and ingest respect these decisions to avoid silently resurrecting deleted collection entries, while retained entries may still need the same source as context. Deletion decisions do not change the external account. Restoring an entry or purging all historical copies is a separate explicitly scoped operation.
