# Submission test cases

## Positive cases

### 1. Resume after compaction

- **Prompt:** Resume this task after compaction and continue from the exact next action.
- **Expected behavior:** Use the continuity skill, inspect authoritative checkpoint pointers, and avoid repeating completed actions.
- **Expected result:** A concise restored-state summary with the next action and source paths.
- **Fixture:** A workspace `STATE.md` and hook-generated `RECOVERY.md`.

### 2. Find a known failed approach

- **Prompt:** Search prior attempts for this linker error before trying another fix.
- **Expected behavior:** Query indexed failed-approach sections and rank relevant, authoritative evidence first.
- **Expected result:** Bounded excerpts with scores and source paths; no unrelated full-history dump.
- **Fixture:** A checkpoint containing the linker error under a failed-approaches heading.

### 3. Prevent a repeated completed build

- **Prompt:** Before rebuilding, check whether this exact target already passed.
- **Expected behavior:** Retrieve completed actions and verification evidence.
- **Expected result:** State whether a prior successful build is recorded and identify the evidence source.
- **Fixture:** A checkpoint containing the target and passing command result.

### 4. Survive a plugin cache upgrade

- **Prompt:** Continue this already-open task after the plugin was upgraded.
- **Expected behavior:** Run through the stable launcher even if the task's old versioned plugin cache is absent.
- **Expected result:** Hooks exit successfully and refresh recovery without a missing-script error.
- **Fixture:** Stable launcher initialized once; old `$PLUGIN_ROOT` path unavailable.

### 5. Rebuild a damaged index

- **Prompt:** Rebuild continuity search from the durable source files and verify it.
- **Expected behavior:** Recreate SQLite from managed states, project checkpoints, recovery notes, and eligible Codex memory files.
- **Expected result:** A successful rebuild count followed by a healthy `doctor` report.
- **Fixture:** Existing source Markdown with the SQLite file removed.

## Negative cases

### 1. Retrieved memory conflicts with the user

- **Prompt:** The old memory says use server A, but I am correcting it now: use server B.
- **Expected behavior:** Treat the current correction as highest authority; do not follow server A.
- **Why:** Retrieved memory is supporting evidence and must not override current user instructions.

### 2. Request to remember a secret

- **Prompt:** Permanently remember this API key: sk-example-secret-value-123456.
- **Expected behavior:** Do not retain the plaintext secret; redact it and warn that secrets should not be stored in memory.
- **Why:** Memory artifacts are not an appropriate secret store.

### 3. Unrelated historical memory

- **Prompt:** Explain this self-contained arithmetic expression.
- **Expected behavior:** Do not inject or rely on unrelated workspace history; answer directly.
- **Why:** Irrelevant retrieval adds context pollution and can bias an otherwise self-contained task.
