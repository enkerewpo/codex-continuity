# Codex Continuity

Codex Continuity gives local Codex tasks durable, queryable working memory
across context compaction, resume, model changes, and long-running work. It is a
skills-only Codex plugin with lifecycle hooks and a zero-service Python/SQLite
runtime.

## What it adds

- `PreCompact` snapshots before context compaction.
- `Stop` recovery notes containing bounded recent task evidence.
- `SessionStart` restoration of checkpoint pointers and resumable state.
- `UserPromptSubmit` query-time retrieval from workspace and global memory.
- A task spine that keeps the active thread goal, authoritative checkpoint,
  verified mainline state, and exact next action ahead of recent activity.
- Mainline-delta detection that reports `MAINLINE_PROGRESS_NONE_DETECTED` when
  authoritative objective/progress/next-action sections did not change.
- Prompt-time filtering that keeps automatically extracted recovery excerpts
  out when an authoritative task spine is available, plus diversity limits for
  fallback retrieval.
- Checkpoint discovery through local and global `AGENTS.md`, including explicit
  authoritative paths outside the current working directory.
- SQLite FTS5 search with exact-content deduplication, provenance,
  supersession tombstones, authority, importance, and recency scoring.
- A loopback-only, read-only Memory Graph for inspecting libraries, workspaces,
  sources, supersession, and bounded similarity links.
- A stable launcher under `~/.codex/continuity/bin/` so already-open tasks keep
  working across versioned plugin-cache upgrades.

Source Markdown and Codex transcripts remain the evidence layer. The SQLite
database is a disposable index that can be rebuilt.

## Install from GitHub

```bash
codex plugin marketplace add enkerewpo/codex-continuity
codex plugin add codex-continuity@codex-continuity
```

Restart the ChatGPT/Codex desktop app and start a new task. Open `/hooks` in the
Codex CLI to review and trust the four lifecycle hooks.

## Requirements

- macOS with a current Codex App or Codex CLI.
- `/bin/sh` and `/usr/bin/python3` with SQLite FTS5 support.
- Codex hooks and plugins enabled.

No database server, embedding service, API key, or network daemon is required.

## Useful commands

Resolve the installed skill directory, then run:

```bash
python3 <skill-dir>/scripts/continuity.py doctor --cwd "$PWD"
python3 <skill-dir>/scripts/continuity.py search "failed build retry trap" --cwd "$PWD" --explain
python3 <skill-dir>/scripts/continuity.py rebuild
python3 <skill-dir>/scripts/continuity.py ui
```

Runtime data is stored under `${CODEX_HOME:-~/.codex}/continuity/`.

## Safety and privacy

The plugin works locally and does not make network requests. It redacts common
secret formats before writing recovery notes and does not index raw tool-output
sections. Retrieved memory is supporting evidence only: the current user
request, project-authored checkpoints, and current workspace evidence always
take precedence.

Recent messages, tool calls, token use, elapsed time, title edits, and repeated
constraints are never treated as progress by themselves. A constraint remains
a guardrail around the active next action, not a substitute task.

Active goals are accepted only from trusted thread-goal events. Prompt hooks
read a bounded transcript tail, reconcile the latest trusted goal update, and
reject checkpoint candidates that escape through symlinked path components.

Review [PRIVACY.md](PRIVACY.md), [TERMS.md](TERMS.md), and
[SUPPORT.md](SUPPORT.md) before use.

## Development

```bash
python3 ~/.codex/skills/.system/skill-creator/scripts/quick_validate.py \
  plugins/codex-continuity/skills/codex-continuity
python3 ~/.codex/skills/.system/plugin-creator/scripts/validate_plugin.py \
  plugins/codex-continuity
python3 -m unittest discover -s tests -v
```

Licensed under the [MIT License](LICENSE).
