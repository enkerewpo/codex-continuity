# Plugin submission listing

- **Plugin name:** Codex Continuity
- **Submission type:** Skills only
- **Category:** Productivity
- **Developer:** wheatfox
- **Website:** https://github.com/enkerewpo/codex-continuity
- **Support:** https://github.com/enkerewpo/codex-continuity/issues
- **Privacy:** https://github.com/enkerewpo/codex-continuity/blob/main/PRIVACY.md
- **Terms:** https://github.com/enkerewpo/codex-continuity/blob/main/TERMS.md

## Short description

Recover and retrieve the right local Codex context after compaction.

## Long description

Codex Continuity preserves durable task checkpoints, writes bounded recovery
notes before compaction and at task stops, and retrieves only the most relevant
prior evidence for each new prompt. Its local SQLite FTS5 index adds
deduplication, provenance, supersession history, source authority, importance,
and recency scoring without an external database or embedding service. Current
user instructions and workspace evidence always outrank retrieved memory.

## Starter prompts

1. Restore this workspace's durable state and continue without repeating completed work.
2. Search prior attempts for this error and tell me which fixes already failed.
3. Before running the build again, check whether it already succeeded in an earlier task.
4. Show the most relevant decisions and user corrections for this repository.

## Release notes

Initial public submission of version 0.2.0. The plugin contains one skill and
four local lifecycle hooks. It requires no authentication, MCP server, remote
service, reviewer credentials, or external data source.
