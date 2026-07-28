#!/usr/bin/env python3
"""Durable checkpoints plus local, explainable retrieval for Codex."""

from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import math
import mmap
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import urllib.parse
import webbrowser
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


MAX_STATE_CHARS = 16_000
MAX_RECOVERY_CHARS = 24_000
MAX_MESSAGE_CHARS = 4_000
MAX_TOOL_CHARS = 1_400
MAX_INJECT_CHARS = 4_800
MAX_TASK_SPINE_CHARS = 3_000
MAX_SPINE_SECTION_CHARS = 1_200
MAX_TRANSCRIPT_TAIL_BYTES = 8 * 1024 * 1024
SCHEMA_VERSION = 2
SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]+")
CJK_RUN = re.compile(r"[\u3400-\u9fff]+")
WORD = re.compile(r"[A-Za-z0-9_./:-]{3,}")
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
ABSOLUTE_MARKDOWN_PATH = re.compile(r"(?P<path>/[^\s`'\"<>{}\[\]()]+\.md)")
BACKTICK_MARKDOWN_PATH = re.compile(r"`(?P<path>/[^`\n]+\.md)`")
CHECKPOINT_BASENAMES = {
    "CONTINUITY.md",
    "CURRENT_RESEARCH_STATE.md",
    "PROJECT_STATE.md",
    "STATE.md",
}
INTERNAL_MESSAGE_PREFIXES = (
    "<codex_internal_context",
    "<recommended_plugins>",
    "# AGENTS.md instructions",
    "<environment_context>",
)
ROLE_PATTERNS = {
    "objective": (
        "objective and done criteria",
        "single current question",
        "current question",
        "current objective",
        "active thread goal",
        "core question",
        "authoritative novelty claim",
        "目标",
        "核心问题",
    ),
    "progress": (
        "current verified state",
        "stable evidence",
        "verification evidence",
        "verified progress",
        "current interpretation",
        "当前进展",
        "验证证据",
    ),
    "next_action": (
        "pending work and exact next action",
        "next research gate",
        "most important direct work",
        "exact next action",
        "next action",
        "下一步",
        "待办",
    ),
    "constraint": (
        "scope and safety boundaries",
        "decisions and user corrections",
        "user constraints and decisions",
        "do not",
        "must not",
        "禁止",
        "不要",
        "不能",
        "绝对不",
        "用户纠正",
    ),
    "drift": (
        "failed approaches and traps",
        "failed approaches",
        "falsified or unsupported",
        "do not retry",
        "mainline progress = none",
        "偏离",
        "跑偏",
        "失败",
        "陷阱",
    ),
}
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

GRAPH_STOPWORDS = {
    "about", "after", "again", "also", "assistant", "before", "being", "codex",
    "continuity", "could", "current", "from", "generated", "have", "into", "memory",
    "message", "messages", "note", "recent", "recovery", "should", "state", "task",
    "that", "their", "there", "these", "this", "tool", "tools", "user", "using",
    "what", "when", "where", "which", "with", "workspace", "would",
}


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
        "task_spine": directory / "task_spine.json",
        "transcript_context": directory / "transcript_context.json",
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


def instruction_files(root: Path, cwd: Path) -> list[Path]:
    candidates: list[Path] = []

    def add(path: Path) -> None:
        lexical = path.expanduser().absolute()
        if lexical.is_symlink():
            return
        if lexical.is_file() and lexical not in candidates:
            candidates.append(lexical)

    add(codex_home() / "AGENTS.md")
    for parent in (cwd, *cwd.parents):
        add(parent / "AGENTS.md")
        if parent == root:
            break
    add(root / "AGENTS.md")
    return candidates


def checkpoint_paths_from_instructions(root: Path, cwd: Path) -> list[Path]:
    return [record["path"] for record in checkpoint_candidate_records(root, cwd) if record["explicit"]]


def checkpoint_candidate_records(root: Path, cwd: Path) -> list[dict[str, Any]]:
    records: dict[Path, dict[str, Any]] = {}

    def has_symlink_below(anchor: Path, path: Path) -> bool:
        lexical_anchor = anchor.expanduser().absolute()
        lexical_path = path.expanduser().absolute()
        try:
            relative = lexical_path.relative_to(lexical_anchor)
        except ValueError:
            return True
        current = lexical_anchor
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                return True
        return False

    def add(
        path: Path,
        *,
        authority: int,
        source: str,
        explicit: bool,
        symlink_anchor: Path,
    ) -> None:
        raw = path.expanduser().absolute()
        if has_symlink_below(symlink_anchor, raw):
            return
        try:
            resolved = raw.resolve()
        except OSError:
            return
        if resolved.name not in CHECKPOINT_BASENAMES or not resolved.is_file():
            return
        current = records.get(resolved)
        candidate = {
            "path": resolved,
            "authority": authority,
            "source": source,
            "explicit": explicit,
        }
        if current is None or authority > int(current["authority"]):
            records[resolved] = candidate

    names = (
        Path(".codex/CONTINUITY.md"),
        Path("PROJECT_STATE.md"),
        Path("CURRENT_RESEARCH_STATE.md"),
        Path("docs/CURRENT_RESEARCH_STATE.md"),
    )
    for parent in (root, cwd):
        for name in names:
            add(
                parent / name,
                authority=100,
                source=f"workspace:{parent}",
                explicit=False,
                symlink_anchor=parent,
            )

    for instructions in instruction_files(root, cwd):
        try:
            text = instructions.read_text(encoding="utf-8", errors="replace")[:128_000]
        except OSError:
            continue
        matches = [
            *BACKTICK_MARKDOWN_PATH.finditer(text),
            *ABSOLUTE_MARKDOWN_PATH.finditer(text),
        ]
        for match in matches:
            raw = match.group("path").rstrip(".,;:")
            path = Path(raw).expanduser()
            if path.name not in CHECKPOINT_BASENAMES:
                continue
            try:
                common_anchor = Path(
                    os.path.commonpath(
                        [
                            str(instructions.parent.expanduser().absolute()),
                            str(path.parent.expanduser().absolute()),
                        ]
                    )
                )
            except ValueError:
                continue
            add(
                path,
                authority=120,
                source=f"instructions:{instructions}",
                explicit=True,
                symlink_anchor=common_anchor,
            )
    return sorted(
        records.values(),
        key=lambda item: (-int(item["authority"]), str(item["path"])),
    )


def project_checkpoint_candidates(root: Path, cwd: Path) -> list[Path]:
    return [record["path"] for record in checkpoint_candidate_records(root, cwd)]


def safe_session_id(value: Any) -> str:
    cleaned = SAFE_ID.sub("-", str(value or "unknown-session")).strip("-.")
    return cleaned[:160] or "unknown-session"


def text_from_message(payload: dict[str, Any]) -> str:
    pieces: list[str] = []
    for item in payload.get("content") or []:
        if not isinstance(item, dict) or item.get("type") not in {"input_text", "output_text", "text"}:
            continue
        value = item.get("text")
        if isinstance(value, str) and not value.lstrip().startswith(INTERNAL_MESSAGE_PREFIXES):
            pieces.append(value)
    return "\n".join(pieces)


def stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return repr(value)


def _normalized_message_key(role: str, text: str) -> str:
    normalized = re.sub(r"\s+", " ", text).strip().lower()
    return hashlib.sha256(f"{role}:{normalized}".encode()).hexdigest()


def _goal_from_payload(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    goal = payload.get("goal")
    if not isinstance(goal, dict):
        return None
    objective = goal.get("objective")
    status = goal.get("status")
    if not isinstance(objective, str) or not objective.strip():
        return None
    return {
        "objective": bounded(objective, 2_400),
        "status": str(status or "unknown"),
        "thread_id": goal.get("threadId"),
        "updated_at": goal.get("updatedAt"),
    }


def _trusted_goal_update(item: Any) -> tuple[bool, dict[str, Any] | None]:
    if not isinstance(item, dict) or item.get("type") != "event_msg":
        return False, None
    payload = item.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "thread_goal_updated":
        return False, None
    if payload.get("goal") is None:
        return True, None
    parsed = _goal_from_payload(payload)
    return (True, parsed) if parsed is not None else (False, None)


def latest_trusted_goal_update(
    transcript: Path,
) -> tuple[bool, dict[str, Any] | None]:
    """Find the latest trusted goal event without JSON-decoding the whole rollout."""
    marker = b'"thread_goal_updated"'
    try:
        with transcript.open("rb") as handle:
            if transcript.stat().st_size == 0:
                return False, None
            with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
                end = len(mapped)
                while end > 0:
                    index = mapped.rfind(marker, 0, end)
                    if index < 0:
                        return False, None
                    line_start = mapped.rfind(b"\n", 0, index) + 1
                    line_end = mapped.find(b"\n", index)
                    if line_end < 0:
                        line_end = len(mapped)
                    try:
                        item = json.loads(
                            mapped[line_start:line_end].decode("utf-8", errors="replace")
                        )
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        end = index
                        continue
                    seen, goal = _trusted_goal_update(item)
                    if seen:
                        return True, goal
                    end = index
    except (OSError, ValueError):
        return False, None
    return False, None


def transcript_lines(
    transcript: Path,
    *,
    max_bytes: int | None = None,
) -> Iterable[str]:
    with transcript.open("rb") as handle:
        if max_bytes is not None:
            size = transcript.stat().st_size
            start = max(0, size - max_bytes)
            if start:
                handle.seek(start)
                handle.readline()
        for raw in handle:
            yield raw.decode("utf-8", errors="replace")


def extract_recovery_context(
    transcript: Path,
    *,
    max_bytes: int | None = None,
    fallback_goal: dict[str, Any] | None = None,
    recover_missing_goal: bool = False,
) -> dict[str, Any]:
    messages: deque[tuple[str, str]] = deque(maxlen=8)
    tools: deque[str] = deque(maxlen=18)
    recent_message_keys: deque[str] = deque(maxlen=8)
    active_goal: dict[str, Any] | None = dict(fallback_goal) if fallback_goal else None
    trusted_goal_event_seen = False
    if not transcript.is_file():
        return {"messages": [], "tools": [], "active_goal": active_goal}
    try:
        for raw in transcript_lines(transcript, max_bytes=max_bytes):
            try:
                item = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if item.get("type") == "event_msg":
                seen, parsed_goal = _trusted_goal_update(item)
                if seen:
                    trusted_goal_event_seen = True
                    active_goal = parsed_goal
                continue
            if item.get("type") != "response_item":
                continue
            payload = item.get("payload") or {}
            payload_type = payload.get("type")
            if payload_type == "message" and payload.get("role") in {"user", "assistant"}:
                text = text_from_message(payload)
                if text:
                    bounded_text = bounded(text, MAX_MESSAGE_CHARS)
                    key = _normalized_message_key(payload["role"], bounded_text)
                    if key not in recent_message_keys:
                        messages.append((payload["role"], bounded_text))
                        recent_message_keys.append(key)
            elif payload_type in {"custom_tool_call", "function_call"}:
                name = payload.get("name") or "tool"
                tool_input = payload.get("input", payload.get("arguments", ""))
                tools.append(f"CALL {name}: {bounded(stringify(tool_input), MAX_TOOL_CHARS)}")
            elif payload_type in {"custom_tool_call_output", "function_call_output"}:
                output = payload.get("output", "")
                tools.append(f"RESULT: {bounded(stringify(output), MAX_TOOL_CHARS)}")
    except OSError:
        pass
    if recover_missing_goal and not trusted_goal_event_seen:
        seen, parsed_goal = latest_trusted_goal_update(transcript)
        if seen:
            active_goal = parsed_goal
    return {
        "messages": list(messages),
        "tools": list(tools),
        "active_goal": active_goal,
    }


def cached_transcript_goal(
    paths: dict[str, Path | str],
    transcript: Path,
) -> dict[str, Any] | None:
    try:
        payload = json.loads(Path(paths["transcript_context"]).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    resolved = str(transcript.resolve())
    entry: dict[str, Any] | None = None
    transcripts = payload.get("transcripts")
    if isinstance(transcripts, dict):
        candidate = transcripts.get(hashlib.sha256(resolved.encode()).hexdigest()[:24])
        if isinstance(candidate, dict) and candidate.get("transcript") == resolved:
            entry = candidate
    elif payload.get("transcript") == resolved:
        entry = payload
    if entry is None:
        return None
    try:
        stat = transcript.stat()
    except OSError:
        return None
    if int(entry.get("inode", -1)) != stat.st_ino or stat.st_size < int(entry.get("size", 0)):
        return None
    goal = entry.get("active_goal")
    return goal if isinstance(goal, dict) else None


def write_transcript_context_cache(
    paths: dict[str, Path | str],
    transcript: Path,
    context: dict[str, Any],
) -> None:
    try:
        stat = transcript.stat()
    except OSError:
        return
    cache_path = Path(paths["transcript_context"])
    try:
        existing = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        existing = {}
    transcripts = existing.get("transcripts")
    if not isinstance(transcripts, dict):
        transcripts = {}
    resolved = str(transcript.resolve())
    key = hashlib.sha256(resolved.encode()).hexdigest()[:24]
    transcripts[key] = {
        "updated_at": utc_now(),
        "transcript": resolved,
        "inode": stat.st_ino,
        "size": stat.st_size,
        "active_goal": context.get("active_goal"),
    }
    if len(transcripts) > 32:
        newest = sorted(
            transcripts.items(),
            key=lambda item: str((item[1] or {}).get("updated_at", "")),
            reverse=True,
        )[:32]
        transcripts = dict(newest)
    atomic_write(
        cache_path,
        json.dumps(
            {
                "schema_version": 2,
                "updated_at": utc_now(),
                "transcripts": transcripts,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )


def extract_recovery(transcript: Path) -> tuple[list[tuple[str, str]], list[str]]:
    context = extract_recovery_context(transcript)
    return context["messages"], context["tools"]


def write_recovery(event: dict[str, Any]) -> tuple[Path | None, Path | None]:
    transcript_value = event.get("transcript_path")
    if not transcript_value:
        return None, None
    transcript = Path(str(transcript_value)).expanduser()
    cwd = Path(event.get("cwd") or os.getcwd()).expanduser().resolve()
    paths = ensure_workspace(cwd)
    sid = safe_session_id(event.get("session_id"))
    session_dir = base_dir() / "sessions" / sid
    recovery_context = extract_recovery_context(
        transcript,
        max_bytes=MAX_TRANSCRIPT_TAIL_BYTES,
        fallback_goal=cached_transcript_goal(paths, transcript),
        recover_missing_goal=True,
    )
    write_transcript_context_cache(paths, transcript, recovery_context)
    messages = recovery_context["messages"]
    tools = recovery_context["tools"]
    spine = build_task_spine(cwd, active_goal=recovery_context["active_goal"])
    delta = update_task_spine_snapshot(paths, spine)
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
        format_task_spine(spine, delta=delta, limit=MAX_TASK_SPINE_CHARS),
        "",
        "## Recent conversation activity (not progress by itself)",
        "",
    ]
    if messages:
        for role, text in messages:
            lines.extend([f"### {role}", "", text, ""])
    else:
        lines.extend(["- No parseable recent messages.", ""])
    lines.extend(["## Recent tool activity (not progress by itself)", ""])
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


def memory_role(title: str, content: str = "") -> str:
    haystack = f"{title}\n{content[:900]}".lower()
    for role in ("objective", "next_action", "progress", "constraint", "drift"):
        if any(pattern in haystack for pattern in ROLE_PATTERNS[role]):
            return role
    return "support"


def _checkpoint_role_score(title: str, role: str) -> int:
    lowered = title.lower()
    patterns = ROLE_PATTERNS[role]
    for index, pattern in enumerate(patterns):
        if pattern in lowered:
            return 100 - index
    return 0


def _front_next_action(text: str) -> str | None:
    first_h2 = re.search(r"^##\s+", text, flags=re.MULTILINE)
    preamble = text[: first_h2.start()] if first_h2 else text
    paragraphs = [
        re.sub(r"\s+", " ", paragraph).strip()
        for paragraph in re.split(r"\n\s*\n", preamble)
        if paragraph.strip()
    ]
    best: tuple[int, int, str] | None = None
    for index, paragraph in enumerate(paragraphs[:80]):
        lowered = paragraph.lower()
        score = 0
        if "exact next action" in lowered or "精确下一步" in paragraph:
            score = 120
        elif "next action" in lowered or "下一步" in paragraph:
            score = 110
        elif "currently implementing" in lowered or "正在实现" in paragraph:
            score = 100
        elif "before any" in lowered and any(
            term in lowered for term in ("must", "freeze", "review", "verify")
        ):
            score = 90
        elif "pending" in lowered and any(
            term in lowered for term in ("manifest", "review", "execution", "experiment")
        ):
            score = 75
        if score <= 0:
            continue
        candidate = (score, -index, bounded(paragraph, MAX_SPINE_SECTION_CHARS))
        if best is None or candidate[:2] > best[:2]:
            best = candidate
    return best[2] if best else None


def checkpoint_sections(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    chunks = markdown_chunks(text)
    selected: dict[str, tuple[int, str]] = {}
    if chunks:
        first_title, first_content = chunks[0]
        if " > " not in first_title and "current" in first_title.lower() and (
            "state" in first_title.lower() or "status" in first_title.lower()
        ):
            selected["progress"] = (
                120,
                redact(first_content[:MAX_SPINE_SECTION_CHARS].strip()),
            )
        front_next = _front_next_action(text)
        if front_next:
            selected["next_action"] = (120, front_next)
    for title, content in chunks:
        for role in ("objective", "progress", "next_action", "constraint", "drift"):
            score = _checkpoint_role_score(title, role)
            if score <= 0:
                continue
            previous = selected.get(role)
            if previous is None or score > previous[0]:
                selected[role] = (score, bounded(content, MAX_SPINE_SECTION_CHARS))
    if "progress" not in selected and chunks:
        title, content = chunks[0]
        if "state" in title.lower() or "status" in title.lower():
            selected["progress"] = (1, bounded(content, MAX_SPINE_SECTION_CHARS))
    return {role: content for role, (_score, content) in selected.items()}


def relevance_terms(text: str) -> set[str]:
    terms = {
        token.strip("./:-_").lower()
        for token in WORD.findall(text)
        if len(token.strip("./:-_")) >= 3
    }
    terms = {
        token
        for token in terms
        if token not in GRAPH_STOPWORDS
        and token not in {"research", "project", "status", "checkpoint", "work"}
        and not token.isdigit()
    }
    terms.update(cjk_terms(text))
    return terms


def select_checkpoint_decision(
    cwd: str | Path,
    context: str = "",
) -> dict[str, Any]:
    paths = workspace_paths(cwd)
    root = Path(paths["root"])
    resolved_cwd = Path(cwd).expanduser().resolve()
    records = checkpoint_candidate_records(root, resolved_cwd)
    if not records:
        state = Path(paths["state"])
        return {
            "path": state if state.is_file() else None,
            "source": "managed_state",
            "authority": 80,
            "ambiguous": [],
        }
    context_terms = relevance_terms(context)
    ranked: list[dict[str, Any]] = []
    for record in records:
        candidate = Path(record["path"])
        try:
            preview = candidate.read_text(encoding="utf-8", errors="replace")[:6_000]
        except OSError:
            continue
        candidate_terms = relevance_terms(f"{candidate}\n{preview}")
        overlap = len(context_terms & candidate_terms)
        local = int(root in candidate.parents or resolved_cwd in candidate.parents)
        eligible = bool(overlap) if context_terms else bool(local and not record["explicit"])
        ranked.append(
            {
                **record,
                "overlap": overlap,
                "local": local,
                "eligible": eligible,
            }
        )
    eligible_records = [record for record in ranked if record["eligible"]]
    if eligible_records:
        eligible_records.sort(
            key=lambda item: (
                -int(item["authority"]),
                -int(item["overlap"]),
                -int(item["local"]),
                str(item["path"]),
            )
        )
        selected = eligible_records[0]
        ambiguity = [
            str(record["path"])
            for record in eligible_records[1:]
            if int(record["authority"]) == int(selected["authority"])
        ]
        return {
            "path": Path(selected["path"]),
            "source": selected["source"],
            "authority": selected["authority"],
            "ambiguous": ambiguity,
        }
    state = Path(paths["state"])
    return {
        "path": state if state.is_file() else None,
        "source": "managed_state",
        "authority": 80,
        "ambiguous": [],
    }


def select_checkpoint(cwd: str | Path, context: str = "") -> Path | None:
    return select_checkpoint_decision(cwd, context)["path"]


def build_task_spine(
    cwd: str | Path,
    *,
    active_goal: dict[str, Any] | None = None,
    query: str = "",
) -> dict[str, Any]:
    objective = str((active_goal or {}).get("objective") or "").strip()
    selection = select_checkpoint_decision(cwd, f"{objective}\n{query}")
    checkpoint = selection["path"]
    sections = checkpoint_sections(checkpoint) if checkpoint else {}
    if objective:
        sections["objective"] = bounded(objective, MAX_SPINE_SECTION_CHARS)
    digest = None
    if checkpoint:
        try:
            digest = hashlib.sha256(checkpoint.read_bytes()).hexdigest()
        except OSError:
            digest = None
    return {
        "active_goal": active_goal,
        "checkpoint": str(checkpoint) if checkpoint else None,
        "checkpoint_sha256": digest,
        "checkpoint_source": selection["source"],
        "checkpoint_authority": selection["authority"],
        "checkpoint_ambiguity": selection["ambiguous"],
        "sections": sections,
    }


def _spine_section_hashes(spine: dict[str, Any]) -> dict[str, str]:
    return {
        role: hashlib.sha256(content.encode()).hexdigest()
        for role, content in sorted((spine.get("sections") or {}).items())
        if role in {"objective", "progress", "next_action"} and isinstance(content, str)
    }


def _task_spine_identity(spine: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    goal = spine.get("active_goal") or {}
    objective = str(goal.get("objective") or (spine.get("sections") or {}).get("objective") or "")
    identity = {
        "thread_id": str(goal.get("thread_id") or ""),
        "objective_sha256": hashlib.sha256(objective.encode()).hexdigest(),
        "checkpoint": str(spine.get("checkpoint") or ""),
    }
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()[:24], identity


def update_task_spine_snapshot(
    paths: dict[str, Path | str],
    spine: dict[str, Any],
) -> dict[str, Any]:
    snapshot_path = Path(paths["task_spine"])
    current_hashes = _spine_section_hashes(spine)
    baseline_key, identity = _task_spine_identity(spine)
    try:
        payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        payload = {}
    baselines = payload.get("baselines")
    if not isinstance(baselines, dict):
        baselines = {}
    previous = baselines.get(baseline_key)
    if not isinstance(previous, dict):
        previous = None
    if not current_hashes:
        status = "UNKNOWN_NO_AUTHORITATIVE_SPINE"
        changed_roles: list[str] = []
    elif previous is None:
        status = "BASELINE_CREATED_PROGRESS_UNVERIFIED"
        changed_roles = sorted(current_hashes)
    else:
        previous_hashes = previous.get("section_sha256") or {}
        changed_roles = sorted(
            role
            for role in set(previous_hashes) | set(current_hashes)
            if previous_hashes.get(role) != current_hashes.get(role)
        )
        status = (
            "CANDIDATE_MAINLINE_DELTA_REQUIRES_EVIDENCE_REVIEW"
            if changed_roles
            else "MAINLINE_PROGRESS_NONE_DETECTED"
        )
    baselines[baseline_key] = {
        "updated_at": utc_now(),
        "identity": identity,
        "checkpoint_sha256": spine.get("checkpoint_sha256"),
        "checkpoint_source": spine.get("checkpoint_source"),
        "checkpoint_authority": spine.get("checkpoint_authority"),
        "checkpoint_ambiguity": spine.get("checkpoint_ambiguity") or [],
        "section_sha256": current_hashes,
    }
    if len(baselines) > 64:
        newest = sorted(
            baselines.items(),
            key=lambda item: str((item[1] or {}).get("updated_at", "")),
            reverse=True,
        )[:64]
        baselines = dict(newest)
    atomic_write(
        snapshot_path,
        json.dumps(
            {
                "schema_version": 2,
                "updated_at": utc_now(),
                "latest_baseline_key": baseline_key,
                "baselines": baselines,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    return {
        "status": status,
        "changed_roles": changed_roles,
        "baseline_key": baseline_key,
        "baseline_created": previous is None,
    }


def _prefix_bounded(value: str, limit: int) -> str:
    text = redact(value.strip())
    if len(text) <= limit:
        return text
    marker = "\n... <section truncated> ..."
    if limit <= len(marker):
        return marker[:limit]
    return text[: limit - len(marker)].rstrip() + marker


def format_task_spine(
    spine: dict[str, Any],
    *,
    delta: dict[str, Any] | None = None,
    limit: int = MAX_TASK_SPINE_CHARS,
) -> str:
    sections = spine.get("sections") or {}
    header = [
        "## Active task spine",
        "",
        f"Authoritative checkpoint: `{spine.get('checkpoint') or 'not resolved'}`",
        f"Checkpoint source: `{spine.get('checkpoint_source') or 'unknown'}`",
        f"Checkpoint authority: `{spine.get('checkpoint_authority', 'unknown')}`",
    ]
    ambiguity = spine.get("checkpoint_ambiguity") or []
    ambiguity_text = _prefix_bounded(
        ", ".join(f"`{item}`" for item in ambiguity),
        320,
    )
    header.append(
        "Checkpoint ambiguity: "
        + ("none" if not ambiguity else ambiguity_text)
    )
    goal = spine.get("active_goal") or {}
    if goal:
        header.append(f"Goal status: `{goal.get('status', 'unknown')}`")
    labels = {
        "objective": "Objective and current milestone",
        "progress": "Verified mainline state",
        "next_action": "Exact next action",
    }
    audit: list[str] = []
    if delta:
        changed = ", ".join(delta.get("changed_roles") or []) or "none"
        audit = [
            "",
            "### Mainline progress audit",
            "",
            f"- Status: `{delta.get('status', 'UNKNOWN')}`",
            f"- Changed authoritative sections: `{changed}`",
            f"- Baseline key: `{delta.get('baseline_key', 'unknown')}`",
        ]
    guardrail = [
        "",
        "Recent messages, tool calls, token use, elapsed time, title edits, and",
        "constraint restatements are activity, not mainline progress by themselves.",
        "A negative constraint is a guardrail; do not turn it into the next task.",
    ]
    section_shell: list[str] = []
    for role in ("objective", "progress", "next_action"):
        section_shell.extend(["", f"### {labels[role]}", "", ""])
    fixed = "\n".join([*header, *section_shell, *audit, *guardrail])
    remaining = max(0, limit - len(fixed))
    weights = {"objective": 0.28, "progress": 0.42, "next_action": 0.30}
    budgets = {
        role: max(1, int(remaining * weights[role]))
        for role in ("objective", "progress", "next_action")
    }
    contents = {
        role: _prefix_bounded(
            str(sections.get(role) or "- Not resolved from the authoritative checkpoint."),
            budgets[role],
        )
        for role in ("objective", "progress", "next_action")
    }
    lines = list(header)
    for role in ("objective", "progress", "next_action"):
        lines.extend(["", f"### {labels[role]}", "", contents[role]])
    lines.extend(audit)
    lines.extend(guardrail)
    rendered = "\n".join(lines)
    if len(rendered) > limit:
        overflow = len(rendered) - limit
        for role in ("progress", "objective", "next_action"):
            if overflow <= 0:
                break
            current = contents[role]
            reducible = max(0, len(current) - 48)
            reduction = min(overflow, reducible)
            if reduction:
                contents[role] = _prefix_bounded(current, len(current) - reduction)
                overflow -= reduction
        lines = list(header)
        for role in ("objective", "progress", "next_action"):
            lines.extend(["", f"### {labels[role]}", "", contents[role]])
        lines.extend(audit)
        lines.extend(guardrail)
        rendered = "\n".join(lines)
    return rendered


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
        if kind in {"recovery", "precompact"} and (
            "tool calls and results" in title.lower()
            or "recent tool activity" in title.lower()
        ):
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


def diversify_memory_results(
    results: list[dict[str, Any]],
    limit: int,
) -> list[dict[str, Any]]:
    if not results:
        return []
    selected: list[dict[str, Any]] = []
    selected_ids: set[int] = set()
    source_counts: Counter[str] = Counter()
    negative_count = 0
    negative_limit = max(1, min(2, limit // 3))

    def can_add(item: dict[str, Any]) -> bool:
        nonlocal negative_count
        role = item.get("role") or "support"
        if role in {"constraint", "drift"} and negative_count >= negative_limit:
            return False
        source = str(item.get("source") or "")
        if source_counts[source] >= 2:
            return False
        return True

    def add(item: dict[str, Any]) -> bool:
        nonlocal negative_count
        if int(item["id"]) in selected_ids or not can_add(item):
            return False
        selected.append(item)
        selected_ids.add(int(item["id"]))
        source_counts[str(item.get("source") or "")] += 1
        if item.get("role") in {"constraint", "drift"}:
            negative_count += 1
        return True

    for role in ("objective", "next_action", "progress"):
        candidate = next((item for item in results if item.get("role") == role), None)
        if candidate is not None:
            add(candidate)
        if len(selected) >= limit:
            return selected[:limit]
    for item in results:
        add(item)
        if len(selected) >= limit:
            break
    return selected[:limit]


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
                "role": memory_role(str(row["title"]), str(row["content"])),
                "source": row["source_uri"],
                "observed_at": datetime.fromtimestamp(float(row["observed_at"]), timezone.utc).isoformat(),
            }
        )
    results.sort(key=lambda item: (-item["score"], -item["authority"], item["id"]))
    return diversify_memory_results(results, max(1, limit))


def format_retrieval_context(
    results: list[dict[str, Any]],
    task_spine: dict[str, Any] | None = None,
) -> str:
    if not results and not task_spine:
        return ""
    lines = [
        "Codex Continuity retrieved supporting evidence for this prompt.",
        "The current user request and current workspace evidence outrank every memory below.",
        "Do not repeat completed actions or failed approaches without checking their source.",
        "",
    ]
    if task_spine:
        selected_checkpoint = str(task_spine.get("checkpoint") or "")
        results = [
            item
            for item in results
            if item.get("kind") not in {"recovery", "precompact"}
            and not (
                item.get("kind") in {"managed_state", "project_checkpoint"}
                and str(item.get("source") or "") != selected_checkpoint
            )
        ]
        lines.extend(
            [
                format_task_spine(task_spine, limit=MAX_TASK_SPINE_CHARS),
            ]
        )
        if results:
            lines.extend(["", "## Retrieved supporting evidence", ""])
    for item in results:
        heading = (
            f"### {item['title']} [score={item['score']:.3f}; "
            f"kind={item['kind']}; role={item.get('role', 'support')}]"
        )
        source = f"Source: {item['source']}"
        current_length = len("\n".join(lines))
        structural_cost = len(heading) + len(source) + 4
        available = MAX_INJECT_CHARS - current_length - structural_cost
        if available < 80:
            break
        excerpt = _prefix_bounded(str(item["content"]), min(720, available))
        lines.extend([heading, excerpt, source, ""])
    return "\n".join(lines).rstrip()


def read_text(path: Path, limit: int) -> str:
    try:
        return bounded(path.read_text(encoding="utf-8", errors="replace"), limit)
    except OSError:
        return ""


def recovery_activity_excerpt(path: Path, limit: int = 3_000) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    selected: list[str] = []
    for title, content in markdown_chunks(text):
        lowered = title.lower()
        if (
            "recent conversation activity" in lowered
            or "recent user and assistant messages" in lowered
        ):
            selected.append(content)
    return bounded("\n\n".join(selected), limit) if selected else ""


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


def restore_text(
    cwd: str | Path,
    sid: str | None = None,
    full: bool = False,
    active_goal: dict[str, Any] | None = None,
) -> str:
    paths = workspace_paths(cwd)
    root = Path(paths["root"])
    candidates = project_checkpoint_candidates(root, Path(cwd).expanduser().resolve())
    recovery = latest_recovery(paths, sid)
    spine = build_task_spine(cwd, active_goal=active_goal)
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
                format_task_spine(spine, limit=MAX_TASK_SPINE_CHARS),
            ]
        )
        if recovery:
            lines.extend(
                [
                    "",
                    "## Bounded recent activity",
                    "",
                    "The excerpt below is activity context, not proof of progress and not a replacement for the task spine.",
                    "",
                    recovery_activity_excerpt(recovery),
                ]
            )
    return "\n".join(lines).strip() + "\n"


def prompt_from_event(
    event: dict[str, Any],
    recovery_context: dict[str, Any] | None = None,
) -> str:
    for key in ("prompt", "user_prompt", "content"):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return value
    transcript = event.get("transcript_path")
    if transcript:
        context = recovery_context or extract_recovery_context(Path(str(transcript)).expanduser())
        for role, text in reversed(context["messages"]):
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
        if event.get("transcript_path"):
            transcript = Path(str(event.get("transcript_path"))).expanduser()
            transcript_context = extract_recovery_context(
                transcript,
                max_bytes=MAX_TRANSCRIPT_TAIL_BYTES,
                fallback_goal=cached_transcript_goal(paths, transcript),
                recover_missing_goal=True,
            )
            write_transcript_context_cache(paths, transcript, transcript_context)
        else:
            transcript_context = {"active_goal": None}
        source = event.get("source") or "startup"
        detailed = source in {"resume", "clear", "compact"}
        context = restore_text(
            cwd,
            event.get("session_id"),
            full=detailed,
            active_goal=transcript_context.get("active_goal"),
        )
        if not detailed:
            context += "Use query-time continuity retrieval when prior work may matter; ignore unrelated state.\n"
        hook_output("SessionStart", context)
    elif name == "UserPromptSubmit":
        paths = workspace_paths(cwd)
        if event.get("transcript_path"):
            transcript = Path(str(event.get("transcript_path"))).expanduser()
            transcript_context = extract_recovery_context(
                transcript,
                max_bytes=MAX_TRANSCRIPT_TAIL_BYTES,
                fallback_goal=cached_transcript_goal(paths, transcript),
                recover_missing_goal=True,
            )
        else:
            transcript_context = {"messages": [], "active_goal": None}
        query = prompt_from_event(event, transcript_context)
        spine = build_task_spine(
            cwd,
            active_goal=transcript_context.get("active_goal"),
            query=query,
        )
        context = format_retrieval_context(
            search_memories(cwd, query, limit=6),
            task_spine=spine,
        )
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


def workspace_catalog() -> dict[str, dict[str, Any]]:
    catalog: dict[str, dict[str, Any]] = {
        "__global__": {
            "workspace_key": "__global__",
            "workspace_root": "Global Codex memory",
            "updated_at": None,
            "state_path": None,
        }
    }
    directory = base_dir() / "workspaces"
    if not directory.is_dir():
        return catalog
    for meta_path in sorted(directory.glob("*/workspace.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            key = str(meta["workspace_key"])
            root = str(meta["workspace_root"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        state_path = meta_path.with_name("STATE.md")
        catalog[key] = {
            "workspace_key": key,
            "workspace_root": root,
            "updated_at": meta.get("updated_at"),
            "state_path": str(state_path) if state_path.is_file() else None,
        }
    return catalog


def graph_terms(text: str) -> set[str]:
    sample = text[:2400].lower()
    terms = {
        token.strip("./:-_")
        for token in WORD.findall(sample)
        if len(token.strip("./:-_")) >= 4
    }
    terms = {
        token
        for token in terms
        if token not in GRAPH_STOPWORDS and not token.isdigit() and not token.startswith("http")
    }
    terms.update(term for term in cjk_terms(sample) if len(term) >= 2)
    return set(sorted(terms)[:90])


def similarity_edges(entries: list[dict[str, Any]], per_node: int = 2) -> list[dict[str, Any]]:
    if len(entries) < 2:
        return []
    tokens = {int(entry["id"]): graph_terms(f"{entry['title']}\n{entry['content']}") for entry in entries}
    postings: dict[str, list[int]] = defaultdict(list)
    for entry_id, terms in tokens.items():
        for term in terms:
            postings[term].append(entry_id)
    max_frequency = max(8, int(len(entries) * 0.08))
    shared: Counter[tuple[int, int]] = Counter()
    shared_terms: dict[tuple[int, int], list[str]] = defaultdict(list)
    for term, ids in postings.items():
        if len(ids) < 2 or len(ids) > max_frequency:
            continue
        ids = sorted(ids)
        for left_index, left in enumerate(ids):
            for right in ids[left_index + 1 :]:
                pair = (left, right)
                shared[pair] += 1
                if len(shared_terms[pair]) < 4:
                    shared_terms[pair].append(term)
    candidates: dict[int, list[tuple[float, int, list[str]]]] = defaultdict(list)
    for (left, right), overlap in shared.items():
        denominator = math.sqrt(max(1, len(tokens[left])) * max(1, len(tokens[right])))
        score = overlap / denominator
        if overlap < 2 or score < 0.12:
            continue
        candidates[left].append((score, right, shared_terms[(left, right)]))
        candidates[right].append((score, left, shared_terms[(left, right)]))
    selected: dict[tuple[int, int], tuple[float, list[str]]] = {}
    for entry_id, choices in candidates.items():
        for score, other, terms in sorted(choices, reverse=True)[:per_node]:
            pair = tuple(sorted((entry_id, other)))
            previous = selected.get(pair)
            if previous is None or score > previous[0]:
                selected[pair] = (score, terms)
    return [
        {
            "source": f"memory:{left}",
            "target": f"memory:{right}",
            "type": "similar",
            "weight": round(score, 3),
            "terms": terms,
        }
        for (left, right), (score, terms) in sorted(selected.items())
    ]


def graph_payload(include_history: bool = False, include_similarity: bool = True) -> dict[str, Any]:
    conn = connect_db(write=False)
    if conn is None:
        return {
            "generated_at": utc_now(),
            "stats": {"libraries": 2, "active_memories": 0, "historical_memories": 0},
            "libraries": [],
            "workspaces": [],
            "nodes": [],
            "edges": [],
        }
    try:
        where = "" if include_history else "WHERE tombstoned=0"
        rows = conn.execute(
            f"""SELECT id,workspace_key,canonical_key,kind,title,content,authority,importance,
                       observed_at,updated_at,source_uri,session_id,turn_id,supersedes_id,tombstoned
                FROM memory_entries {where} ORDER BY observed_at DESC,id DESC"""
        ).fetchall()
        entries = [dict(row) for row in rows]
        selected_ids = {int(entry["id"]) for entry in entries}
        source_rows = conn.execute(
            "SELECT entry_id,workspace_key,canonical_key,source_uri,observed_at FROM memory_sources"
        ).fetchall()
        source_links = [dict(row) for row in source_rows if int(row["entry_id"]) in selected_ids]
        totals = conn.execute(
            """SELECT count(*) AS total,
                      sum(CASE WHEN tombstoned=0 THEN 1 ELSE 0 END) AS active,
                      sum(CASE WHEN tombstoned=1 THEN 1 ELSE 0 END) AS historical
               FROM memory_entries"""
        ).fetchone()
    finally:
        conn.close()

    catalog = workspace_catalog()
    workspace_counts: Counter[str] = Counter(str(entry["workspace_key"]) for entry in entries)
    kind_counts: Counter[str] = Counter(str(entry["kind"]) for entry in entries)
    built_in_count = sum(
        count for kind, count in kind_counts.items() if kind.startswith("codex_memory_")
    )
    continuity_count = len(entries) - built_in_count
    memories_dir = codex_home() / "memories"
    built_in_files = sum(1 for path in memories_dir.rglob("*") if path.is_file()) if memories_dir.is_dir() else 0
    libraries = [
        {
            "id": "library:continuity",
            "label": "Continuity Index",
            "path": str(db_path()),
            "entries": continuity_count,
            "description": "Workspace checkpoints, bounded recoveries, pre-compaction snapshots, and manual memories.",
        },
        {
            "id": "library:codex",
            "label": "Codex Built-in Memory",
            "path": str(memories_dir),
            "entries": built_in_count,
            "files": built_in_files,
            "description": "Codex memory registry and condensed memory summary indexed read-only by Continuity.",
        },
    ]
    nodes: list[dict[str, Any]] = [
        {**library, "type": "library", "radius": 20 + min(18, math.sqrt(max(1, library["entries"]))) / 2}
        for library in libraries
    ]
    edges: list[dict[str, Any]] = []
    workspaces: list[dict[str, Any]] = []
    all_workspace_keys = sorted(set(catalog) | set(workspace_counts))
    for key in all_workspace_keys:
        item = catalog.get(
            key,
            {
                "workspace_key": key,
                "workspace_root": f"Unknown workspace ({key})",
                "updated_at": None,
                "state_path": None,
            },
        )
        count = int(workspace_counts.get(key, 0))
        label = "Global Codex memory" if key == "__global__" else Path(item["workspace_root"]).name or item["workspace_root"]
        workspace = {**item, "label": label, "entries": count}
        workspaces.append(workspace)
        nodes.append(
            {
                "id": f"workspace:{key}",
                "type": "workspace",
                "label": label,
                "path": item["workspace_root"],
                "entries": count,
                "updated_at": item.get("updated_at"),
                "state_path": item.get("state_path"),
                "radius": 13 + min(12, math.sqrt(max(1, count)) / 2),
            }
        )
        library_id = "library:codex" if key == "__global__" else "library:continuity"
        edges.append(
            {
                "source": library_id,
                "target": f"workspace:{key}",
                "type": "contains",
                "weight": max(0.25, math.log1p(count)),
            }
        )

    for entry in entries:
        entry_id = int(entry["id"])
        observed = datetime.fromtimestamp(float(entry["observed_at"]), timezone.utc).isoformat()
        updated = datetime.fromtimestamp(float(entry["updated_at"]), timezone.utc).isoformat()
        nodes.append(
            {
                "id": f"memory:{entry_id}",
                "memory_id": entry_id,
                "type": "memory",
                "label": str(entry["title"]),
                "kind": str(entry["kind"]),
                "workspace_key": str(entry["workspace_key"]),
                "content": bounded(str(entry["content"]), 8000),
                "authority": float(entry["authority"]),
                "importance": float(entry["importance"]),
                "observed_at": observed,
                "updated_at": updated,
                "source_uri": str(entry["source_uri"]),
                "session_id": entry["session_id"],
                "turn_id": entry["turn_id"],
                "supersedes_id": entry["supersedes_id"],
                "tombstoned": bool(entry["tombstoned"]),
                "radius": 4.5 + min(6.5, float(entry["importance"]) / 24),
            }
        )
        edges.append(
            {
                "source": f"workspace:{entry['workspace_key']}",
                "target": f"memory:{entry_id}",
                "type": "contains",
                "weight": 0.55,
            }
        )
        supersedes_id = entry["supersedes_id"]
        if supersedes_id is not None and int(supersedes_id) in selected_ids:
            edges.append(
                {
                    "source": f"memory:{entry_id}",
                    "target": f"memory:{int(supersedes_id)}",
                    "type": "supersedes",
                    "weight": 1.0,
                }
            )

    source_nodes: dict[str, dict[str, Any]] = {}
    for link in source_links:
        uri = str(link["source_uri"])
        source_id = "source:" + hashlib.sha256(uri.encode()).hexdigest()[:16]
        if source_id not in source_nodes:
            path = Path(uri)
            source_nodes[source_id] = {
                "id": source_id,
                "type": "source",
                "label": path.name or uri,
                "path": uri,
                "radius": 6.5,
            }
        edges.append(
            {
                "source": source_id,
                "target": f"memory:{int(link['entry_id'])}",
                "type": "derived_from",
                "weight": 0.35,
            }
        )
    nodes.extend(source_nodes.values())
    if include_similarity and not include_history:
        edges.extend(similarity_edges(entries))

    return {
        "generated_at": utc_now(),
        "stats": {
            "libraries": len(libraries),
            "managed_workspaces": len([key for key in catalog if key != "__global__"]),
            "indexed_scopes": len([key for key, count in workspace_counts.items() if count > 0]),
            "active_memories": int(totals["active"] or 0),
            "historical_memories": int(totals["historical"] or 0),
            "shown_memories": len(entries),
            "source_files": len(source_nodes),
            "source_links": len(source_links),
            "similarity_edges": sum(1 for edge in edges if edge["type"] == "similar"),
        },
        "kind_counts": dict(sorted(kind_counts.items(), key=lambda item: (-item[1], item[0]))),
        "libraries": libraries,
        "workspaces": workspaces,
        "nodes": nodes,
        "edges": edges,
    }


def memory_ui_asset() -> Path | None:
    candidates = [
        Path(__file__).resolve().parent.parent / "assets" / "memory-graph.html",
        base_dir() / "ui" / "memory-graph.html",
        Path(__file__).resolve().with_name("memory-graph.html"),
    ]
    return next((path for path in candidates if path.is_file()), None)


def write_graph(args: argparse.Namespace) -> int:
    payload = graph_payload(args.history, not args.no_similarity)
    output = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.output:
        atomic_write(Path(args.output).expanduser(), output + "\n")
        print(args.output)
    else:
        print(output)
    return 0


def serve_memory_ui(args: argparse.Namespace) -> int:
    asset = memory_ui_asset()
    if asset is None:
        print("memory-graph.html is missing from the plugin assets directory", file=sys.stderr)
        return 2
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        print("Memory Graph only binds to a loopback address.", file=sys.stderr)
        return 2
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/api/graph":
                query = urllib.parse.parse_qs(parsed.query)
                history = query.get("history", ["0"])[0] == "1"
                similarity = query.get("similarity", ["1"])[0] != "0"
                payload = json.dumps(graph_payload(history, similarity), ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if parsed.path in {"/", "/index.html"}:
                html = asset.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if parsed.path == "/api/health":
                payload = json.dumps({"ok": True, "database": str(db_path())}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if parsed.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            self.send_error(404)

        def log_message(self, _format: str, *_args: Any) -> None:
            return

    try:
        server = http.server.ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as error:
        if args.port == 0:
            raise
        print(f"Port {args.port} is unavailable ({error}); choosing a free local port.", file=sys.stderr)
        server = http.server.ThreadingHTTPServer((args.host, 0), Handler)
    url = f"http://{args.host}:{server.server_address[1]}/"
    print(f"Codex Continuity Memory Graph: {url}", flush=True)
    print("Press Ctrl-C to stop. The server is loopback-only and read-only.", flush=True)
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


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
    graph_p = sub.add_parser("graph", help="Export the read-only memory graph as JSON")
    graph_p.add_argument("--history", action="store_true", help="Include tombstoned historical revisions")
    graph_p.add_argument("--no-similarity", action="store_true", help="Omit inferred shared-concept edges")
    graph_p.add_argument("--output", help="Write JSON to this path instead of stdout")
    ui_p = sub.add_parser("ui", help="Serve the local read-only Memory Graph UI")
    ui_p.add_argument("--host", default="127.0.0.1")
    ui_p.add_argument("--port", type=int, default=8767)
    ui_p.add_argument("--no-open", action="store_true", help="Do not open the default browser")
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
    elif args.command == "graph":
        return write_graph(args)
    elif args.command == "ui":
        return serve_memory_ui(args)
    elif args.command == "rebuild":
        print(rebuild())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
