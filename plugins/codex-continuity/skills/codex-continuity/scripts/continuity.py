#!/usr/bin/env python3
"""Durable checkpoints plus local, explainable retrieval for Codex."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


MAX_STATE_CHARS = 16_000
MAX_RECOVERY_CHARS = 24_000
MAX_MESSAGE_CHARS = 4_000
MAX_TOOL_CHARS = 1_400
MAX_INJECT_CHARS = 4_800
SCHEMA_VERSION = 2
SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]+")
CJK_RUN = re.compile(r"[\u3400-\u9fff]+")
WORD = re.compile(r"[A-Za-z0-9_./:-]{3,}")
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
SECRET_PATTERNS = [
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "<redacted-openai-key>"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|authorization|password|passwd|secret|token)\b"
            r"(\s*[:=]\s*)([^\s,;\"']+)"
        ),
        r"\1\2<redacted>",
    ),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}"), "Bearer <redacted>"),
    (re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----[\s\S]*?-----END [A-Z ]+PRIVATE KEY-----"), "<redacted-private-key>"),
]


def now_ts() -> float:
    return datetime.now(timezone.utc).timestamp()


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()


def base_dir() -> Path:
    return codex_home() / "continuity"


def db_path() -> Path:
    return base_dir() / "memory-v2.sqlite3"


def redact(value: str) -> str:
    text = value
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def bounded(value: str, limit: int) -> str:
    value = redact(value.strip())
    if len(value) <= limit:
        return value
    keep = max(1, (limit - 80) // 2)
    removed = len(value) - keep * 2
    return f"{value[:keep]}\n... <{removed} chars omitted> ...\n{value[-keep:]}"


def workspace_root(cwd: str | Path) -> Path:
    resolved = Path(cwd).expanduser().resolve()
    try:
        result = subprocess.run(
            ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.stdout.strip():
            return Path(result.stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    for parent in (resolved, *resolved.parents):
        if (parent / ".codex").exists() or (parent / "AGENTS.md").is_file():
            return parent
    return resolved


def workspace_paths(cwd: str | Path) -> dict[str, Path | str]:
    root = workspace_root(cwd)
    key = hashlib.sha256(str(root).encode()).hexdigest()[:16]
    directory = base_dir() / "workspaces" / key
    return {
        "root": root,
        "key": key,
        "directory": directory,
        "state": directory / "STATE.md",
        "meta": directory / "workspace.json",
        "latest": directory / "latest_recovery.json",
    }


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def ensure_workspace(cwd: str | Path) -> dict[str, Path | str]:
    paths = workspace_paths(cwd)
    Path(paths["directory"]).mkdir(parents=True, exist_ok=True)
    atomic_write(
        Path(paths["meta"]),
        json.dumps(
            {
                "workspace_root": str(paths["root"]),
                "workspace_key": paths["key"],
                "updated_at": utc_now(),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    state = Path(paths["state"])
    if not state.exists():
        atomic_write(
            state,
            f"""# Codex Continuity State

Last updated: {utc_now()}
Workspace: `{paths['root']}`

## Objective and done criteria

- Not recorded yet.

## Scope and safety boundaries

- Not recorded yet.

## Authoritative sources

- Not recorded yet.

## Current verified state

- Not recorded yet.

## Completed actions - do not repeat

- None recorded.

## Failed approaches and traps - do not retry unchanged

- None recorded.

## Decisions and user corrections

- None recorded.

## Verification evidence

- None recorded.

## Pending work and exact next action

- Determine whether this checkpoint is relevant to the current request.
""",
        )
    return paths


def project_checkpoint_candidates(root: Path, cwd: Path) -> list[Path]:
    names = (
        Path(".codex/CONTINUITY.md"),
        Path("PROJECT_STATE.md"),
        Path("CURRENT_RESEARCH_STATE.md"),
        Path("docs/CURRENT_RESEARCH_STATE.md"),
    )
    candidates: list[Path] = []
    for parent in (root, cwd):
        for name in names:
            candidate = (parent / name).resolve()
            if candidate.is_file() and candidate not in candidates:
                candidates.append(candidate)
    return candidates


def safe_session_id(value: Any) -> str:
    cleaned = SAFE_ID.sub("-", str(value or "unknown-session")).strip("-.")
    return cleaned[:160] or "unknown-session"


def text_from_message(payload: dict[str, Any]) -> str:
    pieces: list[str] = []
    ignored = ("<recommended_plugins>", "# AGENTS.md instructions", "<environment_context>")
    for item in payload.get("content") or []:
        if not isinstance(item, dict) or item.get("type") not in {"input_text", "output_text", "text"}:
            continue
        value = item.get("text")
        if isinstance(value, str) and not value.lstrip().startswith(ignored):
            pieces.append(value)
    return "\n".join(pieces)


def stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return repr(value)


def extract_recovery(transcript: Path) -> tuple[list[tuple[str, str]], list[str]]:
    messages: deque[tuple[str, str]] = deque(maxlen=8)
    tools: deque[str] = deque(maxlen=18)
    if not transcript.is_file():
        return [], []
    try:
        with transcript.open("r", encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                try:
                    item = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if item.get("type") != "response_item":
                    continue
                payload = item.get("payload") or {}
                payload_type = payload.get("type")
                if payload_type == "message" and payload.get("role") in {"user", "assistant"}:
                    text = text_from_message(payload)
                    if text:
                        messages.append((payload["role"], bounded(text, MAX_MESSAGE_CHARS)))
                elif payload_type in {"custom_tool_call", "function_call"}:
                    name = payload.get("name") or "tool"
                    tool_input = payload.get("input", payload.get("arguments", ""))
                    tools.append(f"CALL {name}: {bounded(stringify(tool_input), MAX_TOOL_CHARS)}")
                elif payload_type in {"custom_tool_call_output", "function_call_output"}:
                    tools.append(f"RESULT: {bounded(stringify(payload.get('output', '')), MAX_TOOL_CHARS)}")
    except OSError:
        pass
    return list(messages), list(tools)


def write_recovery(event: dict[str, Any]) -> tuple[Path | None, Path | None]:
    transcript_value = event.get("transcript_path")
    if not transcript_value:
        return None, None
    transcript = Path(str(transcript_value)).expanduser()
    cwd = Path(event.get("cwd") or os.getcwd()).expanduser().resolve()
    paths = ensure_workspace(cwd)
    sid = safe_session_id(event.get("session_id"))
    session_dir = base_dir() / "sessions" / sid
    messages, tools = extract_recovery(transcript)
    lines = [
        "# Codex Recovery Note",
        "",
        f"Generated: {utc_now()}",
        f"Event: `{event.get('hook_event_name', 'unknown')}`",
        f"Workspace: `{paths['root']}`",
        f"Managed checkpoint: `{paths['state']}`",
        f"Transcript: `{transcript}`",
        "",
        "This is a bounded, automatically extracted aid. Verify it against the current",
        "workspace and the curated checkpoint before acting.",
        "",
        "## Recent user and assistant messages",
        "",
    ]
    if messages:
        for role, text in messages:
            lines.extend([f"### {role}", "", text, ""])
    else:
        lines.extend(["- No parseable recent messages.", ""])
    lines.extend(["## Recent tool calls and results", ""])
    if tools:
        for tool in tools:
            lines.extend(["```text", tool, "```", ""])
    else:
        lines.extend(["- No parseable recent tool activity.", ""])
    content = bounded("\n".join(lines), MAX_RECOVERY_CHARS) + "\n"
    recovery = session_dir / "RECOVERY.md"
    atomic_write(recovery, content)
    atomic_write(
        Path(paths["latest"]),
        json.dumps(
            {"session_id": sid, "recovery_path": str(recovery), "updated_at": utc_now()},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    snapshot = None
    if event.get("hook_event_name") == "PreCompact":
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        snapshot = session_dir / f"precompact-{stamp}.md"
        atomic_write(snapshot, content)
    return recovery, snapshot


def connect_db(write: bool = False) -> sqlite3.Connection | None:
    path = db_path()
    if not write and not path.is_file():
        return None
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=5)
        os.chmod(path, 0o600)
    else:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=3000")
    if write:
        conn.execute("PRAGMA journal_mode=WAL")
        init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS memory_entries(
          id INTEGER PRIMARY KEY,
          workspace_key TEXT NOT NULL,
          canonical_key TEXT NOT NULL,
          kind TEXT NOT NULL,
          title TEXT NOT NULL,
          content TEXT NOT NULL,
          content_hash TEXT NOT NULL,
          authority REAL NOT NULL,
          importance REAL NOT NULL,
          observed_at REAL NOT NULL,
          updated_at REAL NOT NULL,
          source_uri TEXT NOT NULL,
          session_id TEXT,
          turn_id TEXT,
          supersedes_id INTEGER,
          tombstoned INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_memory_scope ON memory_entries(workspace_key, tombstoned);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_active_hash
          ON memory_entries(workspace_key, content_hash) WHERE tombstoned = 0;
        CREATE TABLE IF NOT EXISTS memory_sources(
          entry_id INTEGER NOT NULL,
          workspace_key TEXT NOT NULL,
          canonical_key TEXT NOT NULL,
          source_uri TEXT NOT NULL,
          observed_at REAL NOT NULL,
          PRIMARY KEY(workspace_key, canonical_key),
          FOREIGN KEY(entry_id) REFERENCES memory_entries(id)
        );
        CREATE INDEX IF NOT EXISTS idx_sources_entry ON memory_sources(entry_id);
        CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(title, search_text, tokenize='unicode61');
        """
    )
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('schema_version',?)", (str(SCHEMA_VERSION),))
    conn.commit()


def cjk_terms(text: str) -> list[str]:
    terms: list[str] = []
    for run in CJK_RUN.findall(text):
        if len(run) <= 3:
            terms.append(run)
        else:
            terms.extend(run[i : i + 3] for i in range(len(run) - 2))
    return terms


def searchable_text(text: str) -> str:
    return f"{text}\n{' '.join(cjk_terms(text))}"


def markdown_chunks(text: str) -> list[tuple[str, str]]:
    hierarchy: list[str] = []
    title = "Document"
    body: list[str] = []
    chunks: list[tuple[str, str]] = []

    def flush() -> None:
        content = "\n".join(body).strip()
        if content and content not in {"- Not recorded yet.", "- None recorded."}:
            chunks.append((title, f"## {title}\n\n{content}"))

    for line in text.splitlines():
        match = HEADING.match(line)
        if not match:
            body.append(line)
            continue
        flush()
        level = len(match.group(1))
        heading = match.group(2).strip()
        hierarchy[:] = hierarchy[: level - 1]
        hierarchy.append(heading)
        title = " > ".join(hierarchy)
        body = []
    flush()
    return chunks


def importance_for(title: str) -> float:
    lowered = title.lower()
    if any(word in lowered for word in ("failed", "trap", "do not repeat", "失败", "坑", "纠正")):
        return 100.0
    if any(word in lowered for word in ("decision", "completed", "verified", "next action", "决定", "完成")):
        return 90.0
    return 60.0


def remove_source_mapping(conn: sqlite3.Connection, workspace_key: str, canonical_key: str) -> int | None:
    row = conn.execute(
        "SELECT entry_id FROM memory_sources WHERE workspace_key=? AND canonical_key=?",
        (workspace_key, canonical_key),
    ).fetchone()
    if not row:
        return None
    entry_id = int(row["entry_id"])
    conn.execute(
        "DELETE FROM memory_sources WHERE workspace_key=? AND canonical_key=?",
        (workspace_key, canonical_key),
    )
    remaining = conn.execute("SELECT 1 FROM memory_sources WHERE entry_id=? LIMIT 1", (entry_id,)).fetchone()
    if not remaining:
        conn.execute("UPDATE memory_entries SET tombstoned=1, updated_at=? WHERE id=?", (now_ts(), entry_id))
        conn.execute("DELETE FROM memory_fts WHERE rowid=?", (entry_id,))
    return entry_id


def upsert_chunk(
    conn: sqlite3.Connection,
    *,
    workspace_key: str,
    canonical_key: str,
    kind: str,
    title: str,
    content: str,
    authority: float,
    observed_at: float,
    source_uri: str,
    session_id: str | None = None,
    turn_id: str | None = None,
) -> int:
    content = redact(content.strip())
    digest = hashlib.sha256(content.encode()).hexdigest()
    old = conn.execute(
        """SELECT e.id,e.content_hash FROM memory_sources s
           JOIN memory_entries e ON e.id=s.entry_id
           WHERE s.workspace_key=? AND s.canonical_key=? AND e.tombstoned=0""",
        (workspace_key, canonical_key),
    ).fetchone()
    if old and old["content_hash"] == digest:
        conn.execute(
            "UPDATE memory_sources SET observed_at=?,source_uri=? WHERE workspace_key=? AND canonical_key=?",
            (observed_at, source_uri, workspace_key, canonical_key),
        )
        return int(old["id"])
    supersedes = remove_source_mapping(conn, workspace_key, canonical_key) if old else None
    duplicate = conn.execute(
        "SELECT id FROM memory_entries WHERE workspace_key=? AND content_hash=? AND tombstoned=0",
        (workspace_key, digest),
    ).fetchone()
    if duplicate:
        entry_id = int(duplicate["id"])
    else:
        cur = conn.execute(
            """INSERT INTO memory_entries(
                 workspace_key,canonical_key,kind,title,content,content_hash,authority,importance,
                 observed_at,updated_at,source_uri,session_id,turn_id,supersedes_id,tombstoned
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
            (
                workspace_key,
                canonical_key,
                kind,
                title,
                content,
                digest,
                authority,
                importance_for(title),
                observed_at,
                now_ts(),
                source_uri,
                session_id,
                turn_id,
                supersedes,
            ),
        )
        entry_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO memory_fts(rowid,title,search_text) VALUES(?,?,?)",
            (entry_id, title, searchable_text(content)),
        )
    conn.execute(
        """INSERT OR REPLACE INTO memory_sources(
             entry_id,workspace_key,canonical_key,source_uri,observed_at
           ) VALUES(?,?,?,?,?)""",
        (entry_id, workspace_key, canonical_key, source_uri, observed_at),
    )
    return entry_id


def ingest_file(
    conn: sqlite3.Connection,
    path: Path,
    workspace_key: str,
    kind: str,
    authority: float,
    session_id: str | None = None,
    turn_id: str | None = None,
) -> int:
    if not path.is_file():
        return 0
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        observed_at = path.stat().st_mtime
    except OSError:
        return 0
    source_uri = str(path.resolve())
    seen: set[str] = set()
    count = 0
    for title, content in markdown_chunks(text):
        if kind in {"recovery", "precompact"} and "tool calls and results" in title.lower():
            continue
        canonical = hashlib.sha256(f"{source_uri}#{title}".encode()).hexdigest()
        seen.add(canonical)
        upsert_chunk(
            conn,
            workspace_key=workspace_key,
            canonical_key=canonical,
            kind=kind,
            title=title,
            content=content,
            authority=authority,
            observed_at=observed_at,
            source_uri=source_uri,
            session_id=session_id,
            turn_id=turn_id,
        )
        count += 1
    stale = conn.execute(
        "SELECT canonical_key FROM memory_sources WHERE workspace_key=? AND source_uri=?",
        (workspace_key, source_uri),
    ).fetchall()
    for row in stale:
        if row["canonical_key"] not in seen:
            remove_source_mapping(conn, workspace_key, row["canonical_key"])
    return count


def runtime_sources(paths: dict[str, Path | str], cwd: Path, recovery: Path | None = None, snapshot: Path | None = None) -> list[tuple[Path, str, float, str]]:
    key = str(paths["key"])
    sources: list[tuple[Path, str, float, str]] = [(Path(paths["state"]), "managed_state", 80, key)]
    sources.extend((p, "project_checkpoint", 95, key) for p in project_checkpoint_candidates(Path(paths["root"]), cwd))
    if recovery:
        sources.append((recovery, "recovery", 45, key))
    if snapshot:
        sources.append((snapshot, "precompact", 50, key))
    memories = codex_home() / "memories"
    sources.extend(
        [
            (memories / "memory_summary.md", "codex_memory_summary", 65, "__global__"),
            (memories / "MEMORY.md", "codex_memory_registry", 60, "__global__"),
        ]
    )
    return sources


def ingest_runtime(paths: dict[str, Path | str], cwd: Path, recovery: Path | None = None, snapshot: Path | None = None, session_id: str | None = None, turn_id: str | None = None) -> int:
    conn = connect_db(write=True)
    assert conn is not None
    try:
        count = 0
        with conn:
            for path, kind, authority, scope in runtime_sources(paths, cwd, recovery, snapshot):
                count += ingest_file(conn, path, scope, kind, authority, session_id, turn_id)
        return count
    finally:
        conn.close()


def fts_query(text: str) -> str:
    tokens: list[str] = []
    for token in [*WORD.findall(text), *cjk_terms(text)]:
        token = token.strip().lower()
        if token and token not in tokens:
            tokens.append(token)
        if len(tokens) >= 28:
            break
    return " OR ".join(f'"{token.replace(chr(34), chr(34) * 2)}"' for token in tokens)


def half_life(kind: str) -> float:
    if kind == "recovery":
        return 30.0
    if kind == "precompact":
        return 90.0
    if kind.startswith("codex_memory"):
        return 730.0
    return 3650.0


def search_memories(cwd: str | Path, query: str, limit: int = 6, all_workspaces: bool = False) -> list[dict[str, Any]]:
    match = fts_query(redact(query))
    if not match:
        return []
    conn = connect_db(write=False)
    if conn is None:
        return []
    key = str(workspace_paths(cwd)["key"])
    try:
        if all_workspaces:
            scope_sql, params = "", [match]
        else:
            scope_sql, params = "AND e.workspace_key IN (?, '__global__')", [match, key]
        rows = conn.execute(
            f"""SELECT e.*, bm25(memory_fts, 2.0, 1.0) AS lexical_rank
                FROM memory_fts JOIN memory_entries e ON e.id=memory_fts.rowid
                WHERE memory_fts MATCH ? AND e.tombstoned=0 {scope_sql}
                ORDER BY lexical_rank ASC LIMIT 48""",
            params,
        ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()
    if not rows:
        return []
    strengths = [-float(row["lexical_rank"]) for row in rows]
    lo, hi = min(strengths), max(strengths)
    failure_query = bool(re.search(r"(?i)fail|error|retry|repeat|trap|失败|错误|重复|坑", query))
    results: list[dict[str, Any]] = []
    now = now_ts()
    for row, strength in zip(rows, strengths):
        text_score = 1.0 if hi == lo else (strength - lo) / (hi - lo)
        age_days = max(0.0, (now - float(row["observed_at"])) / 86400.0)
        freshness = 2 ** (-age_days / half_life(str(row["kind"])))
        authority = float(row["authority"]) / 100.0
        importance = float(row["importance"]) / 100.0
        score = 0.60 * text_score + 0.20 * authority + 0.10 * freshness + 0.10 * importance
        if failure_query and float(row["importance"]) >= 100:
            score += 0.08
        results.append(
            {
                "id": int(row["id"]),
                "score": round(score, 6),
                "text_score": round(text_score, 6),
                "authority": float(row["authority"]),
                "freshness": round(freshness, 6),
                "importance": float(row["importance"]),
                "kind": row["kind"],
                "title": row["title"],
                "content": row["content"],
                "source": row["source_uri"],
                "observed_at": datetime.fromtimestamp(float(row["observed_at"]), timezone.utc).isoformat(),
            }
        )
    results.sort(key=lambda item: (-item["score"], -item["authority"], item["id"]))
    return results[: max(1, limit)]


def format_retrieval_context(results: list[dict[str, Any]]) -> str:
    if not results:
        return ""
    lines = [
        "Codex Continuity retrieved supporting evidence for this prompt.",
        "The current user request and current workspace evidence outrank every memory below.",
        "Do not repeat completed actions or failed approaches without checking their source.",
        "",
    ]
    for item in results:
        excerpt = bounded(item["content"], 720)
        lines.extend(
            [
                f"### {item['title']} [score={item['score']:.3f}; kind={item['kind']}]",
                excerpt,
                f"Source: {item['source']}",
                "",
            ]
        )
        if len("\n".join(lines)) >= MAX_INJECT_CHARS:
            break
    return bounded("\n".join(lines), MAX_INJECT_CHARS)


def read_text(path: Path, limit: int) -> str:
    try:
        return bounded(path.read_text(encoding="utf-8", errors="replace"), limit)
    except OSError:
        return ""


def latest_recovery(paths: dict[str, Path | str], sid: str | None = None) -> Path | None:
    if sid:
        direct = base_dir() / "sessions" / safe_session_id(sid) / "RECOVERY.md"
        if direct.is_file():
            return direct
    try:
        data = json.loads(Path(paths["latest"]).read_text(encoding="utf-8"))
        candidate = Path(data.get("recovery_path", ""))
        return candidate if candidate.is_file() else None
    except (OSError, ValueError, TypeError):
        return None


def restore_text(cwd: str | Path, sid: str | None = None, full: bool = False) -> str:
    paths = workspace_paths(cwd)
    root = Path(paths["root"])
    candidates = project_checkpoint_candidates(root, Path(cwd).expanduser().resolve())
    recovery = latest_recovery(paths, sid)
    lines = [
        "Codex Continuity is active.",
        f"Workspace root: {root}",
        f"Managed checkpoint: {paths['state']}",
    ]
    lines.extend(["Project checkpoint candidates:", *(f"- {p}" for p in candidates)] if candidates else ["Project checkpoint candidates: none detected"])
    if recovery:
        lines.append(f"Latest bounded recovery note: {recovery}")
    if full:
        lines.extend(
            [
                "",
                "Treat the current user request as highest authority. Reconcile durable state with current files before acting.",
                "",
                "## Managed checkpoint",
                read_text(Path(paths["state"]), MAX_STATE_CHARS),
            ]
        )
        if recovery:
            lines.extend(["", "## Bounded recovery note", read_text(recovery, MAX_RECOVERY_CHARS)])
    return "\n".join(lines).strip() + "\n"


def prompt_from_event(event: dict[str, Any]) -> str:
    for key in ("prompt", "user_prompt", "content"):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return value
    transcript = event.get("transcript_path")
    if transcript:
        messages, _ = extract_recovery(Path(str(transcript)).expanduser())
        for role, text in reversed(messages):
            if role == "user":
                return text
    return ""


def hook_output(event_name: str, context: str) -> None:
    json.dump(
        {
            "continue": True,
            "hookSpecificOutput": {"hookEventName": event_name, "additionalContext": context},
        },
        sys.stdout,
        ensure_ascii=False,
    )
    sys.stdout.write("\n")


def run_hook() -> int:
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, OSError):
        return 0
    name = event.get("hook_event_name")
    cwd = Path(event.get("cwd") or os.getcwd()).expanduser().resolve()
    if name in {"PreCompact", "Stop"}:
        recovery, snapshot = write_recovery(event)
        paths = ensure_workspace(cwd)
        ingest_runtime(paths, cwd, recovery, snapshot, safe_session_id(event.get("session_id")), event.get("turn_id"))
    elif name == "SessionStart":
        paths = ensure_workspace(cwd)
        ingest_runtime(paths, cwd, latest_recovery(paths, event.get("session_id")), session_id=safe_session_id(event.get("session_id")))
        source = event.get("source") or "startup"
        detailed = source in {"resume", "clear", "compact"}
        context = restore_text(cwd, event.get("session_id"), full=detailed)
        if not detailed:
            context += "Use query-time continuity retrieval when prior work may matter; ignore unrelated state.\n"
        hook_output("SessionStart", context)
    elif name == "UserPromptSubmit":
        query = prompt_from_event(event)
        context = format_retrieval_context(search_memories(cwd, query, limit=6))
        if context:
            hook_output("UserPromptSubmit", context)
    return 0


def doctor(cwd: str | Path) -> dict[str, Any]:
    paths = workspace_paths(cwd)
    recovery = latest_recovery(paths)
    db = db_path()
    indexed = 0
    conn = connect_db(write=False)
    if conn is not None:
        try:
            indexed = int(conn.execute("SELECT count(*) FROM memory_entries WHERE tombstoned=0").fetchone()[0])
        except sqlite3.Error:
            indexed = -1
        finally:
            conn.close()
    return {
        "schema_version": SCHEMA_VERSION,
        "workspace_root": str(paths["root"]),
        "workspace_key": paths["key"],
        "state_path": str(paths["state"]),
        "state_exists": Path(paths["state"]).is_file(),
        "latest_recovery": str(recovery) if recovery else None,
        "database": str(db),
        "database_exists": db.is_file(),
        "active_index_entries": indexed,
        "project_checkpoint_candidates": [str(p) for p in project_checkpoint_candidates(Path(paths["root"]), Path(cwd).expanduser().resolve())],
    }


def rebuild() -> int:
    path = db_path()
    for suffix in ("", "-wal", "-shm"):
        try:
            Path(str(path) + suffix).unlink()
        except FileNotFoundError:
            pass
    conn = connect_db(write=True)
    assert conn is not None
    count = 0
    try:
        with conn:
            workspaces = base_dir() / "workspaces"
            for meta_path in workspaces.glob("*/workspace.json") if workspaces.is_dir() else []:
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    root = Path(meta["workspace_root"])
                    paths = workspace_paths(root)
                except (OSError, ValueError, KeyError):
                    continue
                for source, kind, authority, scope in runtime_sources(paths, root, latest_recovery(paths)):
                    count += ingest_file(conn, source, scope, kind, authority)
            for recovery in (base_dir() / "sessions").glob("*/precompact-*.md") if (base_dir() / "sessions").is_dir() else []:
                text = read_text(recovery, 2000)
                workspace_match = re.search(r"Workspace: `([^`]+)`", text)
                if workspace_match:
                    scope = str(workspace_paths(workspace_match.group(1))["key"])
                    count += ingest_file(conn, recovery, scope, "precompact", 50)
    finally:
        conn.close()
    return count


def remember(args: argparse.Namespace) -> int:
    paths = ensure_workspace(args.cwd)
    conn = connect_db(write=True)
    assert conn is not None
    try:
        with conn:
            entry_id = upsert_chunk(
                conn,
                workspace_key="__global__" if args.global_scope else str(paths["key"]),
                canonical_key=args.key or hashlib.sha256(f"manual:{args.text}".encode()).hexdigest(),
                kind=args.kind,
                title=args.title,
                content=args.text,
                authority=args.authority,
                observed_at=now_ts(),
                source_uri=args.source or "manual://codex-continuity",
            )
        print(entry_id)
    finally:
        conn.close()
    return 0


def forget(entry_id: int) -> int:
    conn = connect_db(write=True)
    assert conn is not None
    try:
        with conn:
            conn.execute("DELETE FROM memory_sources WHERE entry_id=?", (entry_id,))
            conn.execute("UPDATE memory_entries SET tombstoned=1,updated_at=? WHERE id=?", (now_ts(), entry_id))
            conn.execute("DELETE FROM memory_fts WHERE rowid=?", (entry_id,))
    finally:
        conn.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("hook", help="Handle a Codex lifecycle event from stdin")
    for name in ("ensure", "restore", "doctor", "ingest"):
        command = sub.add_parser(name)
        command.add_argument("--cwd", default=os.getcwd())
    sub.choices["restore"].add_argument("--session-id")
    sub.choices["restore"].add_argument("--full", action="store_true")
    search = sub.add_parser("search")
    search.add_argument("query")
    search.add_argument("--cwd", default=os.getcwd())
    search.add_argument("--limit", type=int, default=6)
    search.add_argument("--json", action="store_true")
    search.add_argument("--explain", action="store_true")
    search.add_argument("--all-workspaces", action="store_true")
    remember_p = sub.add_parser("remember")
    remember_p.add_argument("text")
    remember_p.add_argument("--cwd", default=os.getcwd())
    remember_p.add_argument("--title", default="Manual memory")
    remember_p.add_argument("--kind", default="manual")
    remember_p.add_argument("--source")
    remember_p.add_argument("--key")
    remember_p.add_argument("--authority", type=float, default=95)
    remember_p.add_argument("--global", dest="global_scope", action="store_true")
    forget_p = sub.add_parser("forget")
    forget_p.add_argument("id", type=int)
    sub.add_parser("rebuild")
    args = parser.parse_args()
    if args.command == "hook":
        return run_hook()
    if args.command == "ensure":
        print(ensure_workspace(args.cwd)["state"])
    elif args.command == "restore":
        print(restore_text(args.cwd, args.session_id, args.full), end="")
    elif args.command == "doctor":
        print(json.dumps(doctor(args.cwd), ensure_ascii=False, indent=2))
    elif args.command == "ingest":
        paths = ensure_workspace(args.cwd)
        print(ingest_runtime(paths, Path(args.cwd).expanduser().resolve(), latest_recovery(paths)))
    elif args.command == "search":
        results = search_memories(args.cwd, args.query, args.limit, args.all_workspaces)
        if args.json:
            print(json.dumps(results, ensure_ascii=False, indent=2))
        else:
            for item in results:
                score = f" score={item['score']:.3f}" if args.explain else ""
                print(f"[{item['id']}] {item['title']} ({item['kind']}{score})\n{bounded(item['content'], 600)}\nSource: {item['source']}\n")
    elif args.command == "remember":
        return remember(args)
    elif args.command == "forget":
        return forget(args.id)
    elif args.command == "rebuild":
        print(rebuild())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
