# Release notes

## 0.2.0 - Initial public release

- Adds structured pre-compaction snapshots and bounded stop-time recovery.
- Adds query-time SQLite FTS5 retrieval for App, CLI, and IDE tasks.
- Adds exact deduplication, provenance, supersession tombstones, authority,
  importance, and recency scoring.
- Adds a portable stable launcher that survives versioned cache replacement for
  already-open tasks.
- Includes local redaction, index rebuilding, manual remember/forget, search,
  ingest, restore, and doctor commands.
