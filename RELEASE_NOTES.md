# Release notes

## 0.4.0 - Task-spine and mainline-drift guard

- Preserves the active thread goal independently of the bounded recent-message
  tail and accepts goal state only from trusted `thread_goal_updated` events;
  tool outputs cannot replace it.
- Bounds prompt-time transcript parsing to the latest 8 MiB, uses a reverse
  trusted-event lookup when an older goal is not cached, and keeps separate
  caches for concurrent transcripts.
- Resolves authoritative checkpoint paths named by local or global
  `AGENTS.md`, including checkpoints outside the current working directory;
  explicit pointers outrank heuristic local candidates and checkpoint-looking
  symlinks are rejected.
- Restores a task spine containing the objective, verified mainline state, and
  exact next action before any recent activity or retrieved memory.
- Adds checkpoint-section fingerprints and reports
  `MAINLINE_PROGRESS_NONE_DETECTED` when activity changed no authoritative
  objective/progress/next-action evidence. Baselines are isolated by thread,
  goal, and checkpoint so task switches cannot appear as progress.
- Labels recent messages, tool calls, title edits, elapsed time, and token use
  as activity rather than progress.
- Keeps automatically extracted recovery/pre-compaction excerpts out of
  prompt-time retrieval when an authoritative task spine is available.
- Adds 17 executable regressions covering goal poisoning, stale-cache
  clearing, external checkpoint authority and symlink escape, task-isolated
  baselines, bounded large-transcript recovery, concurrent caches, structural
  truncation, retrieval filtering, and a subprocess hook contract.

## 0.3.0 - Local Memory Graph

- Adds a loopback-only, read-only Memory Graph and JSON graph export.
- Shows memory libraries, workspaces, sources, supersession history, and
  bounded similarity edges while keeping source Markdown authoritative.

## 0.2.0 - Initial public release

- Adds structured pre-compaction snapshots and bounded stop-time recovery.
- Adds query-time SQLite FTS5 retrieval for App, CLI, and IDE tasks.
- Adds exact deduplication, provenance, supersession tombstones, authority,
  importance, and recency scoring.
- Adds a portable stable launcher that survives versioned cache replacement for
  already-open tasks.
- Includes local redaction, index rebuilding, manual remember/forget, search,
  ingest, restore, and doctor commands.
