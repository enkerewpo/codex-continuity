# Privacy Policy

Effective date: July 16, 2026

Codex Continuity is a local, skills-only Codex plugin maintained by wheatfox.

## Data processed

The plugin may read local Codex lifecycle event fields, workspace checkpoint
files, generated Codex memory files, and the local task transcript path supplied
by Codex. It creates bounded recovery notes and a local SQLite search index.

## Storage

Plugin-generated data is stored locally under
`${CODEX_HOME:-~/.codex}/continuity/`. The plugin does not operate a remote
service and does not transmit plugin-generated memory or telemetry to the
maintainer or another third party.

Codex and OpenAI may separately process task data according to their own terms
and privacy policies; this plugin does not change those product-level flows.

## Secrets

The plugin applies best-effort redaction for common API key, bearer token,
password, secret, and private-key patterns. Automated redaction is not a
guarantee. Do not intentionally store secrets in checkpoints or memory.

## Control and deletion

Users can inspect, rebuild, or delete the local continuity directory at any
time. Individual indexed entries can be tombstoned with the bundled `forget`
command. Removing the plugin stops future hook processing but does not
automatically delete local continuity files.

## Contact

For privacy questions, open an issue at
https://github.com/enkerewpo/codex-continuity/issues.
