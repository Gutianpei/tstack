#!/usr/bin/env python3
"""Portable, self-contained SQLite + FTS5 memory database (`memory.db`).

Ingests memory-repo markdown nodes (`memory_dir`), swarm docs (`data_dir`), agent rules
(`~/.claude/rules`, `.cursor/rules`), and agent conversation transcripts from both Claude Code
(`~/.claude/projects/**/*.jsonl`) and Cursor (`~/.cursor/projects/*/agent-transcripts/**/*.jsonl`
plus `compaction/*.md`) into one portable SQLite database with FTS5 full-text search, lossless
export, and atomic single-file snapshots.

Stdlib-only (Python 3.9+), zero external/package imports required, runnable standalone:
    python3 memory_db.py <sync|status|search|show|export|snapshot> ...
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union


SCHEMA_VERSION = 2
DEFAULT_BUSY_TIMEOUT_MS = 10000
DEFAULT_BATCH_SIZE = 100
DEFAULT_SEARCH_LIMIT = 20
DEFAULT_SHOW_MESSAGES_LIMIT = 200
RRF_K = 60
PREVIEW_MAX_CHARS = 200

SWARM_META_FILES = frozenset(
    {
        "models.json",
        "friction.jsonl",
    }
)

SWARM_SKIP_DIRS = frozenset(
    {
        ".git",
        "reservations",
        "logs",
        "backups",
        "upkeep",
        "state",
    }
)

BINARY_MEDIA_EXTENSIONS = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp", ".tiff",
        ".mp4", ".webm", ".mov", ".avi", ".mkv",
        ".mp3", ".wav", ".ogg",
        ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".zst", ".7z",
        ".sqlite", ".sqlite3", ".db",
        ".pyc", ".pyo", ".so", ".o", ".a", ".bin",
        ".pt", ".pth", ".ckpt", ".safetensors",
        ".parquet", ".lance", ".arrow", ".feather", ".npy", ".npz",
    }
)

_BASE_SCHEMA_STATEMENTS: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS kv_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS documents (
        doc_key TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        category TEXT NOT NULL,
        node_or_owner TEXT,
        rel_path TEXT NOT NULL,
        abs_path TEXT NOT NULL,
        title TEXT NOT NULL,
        content TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        mtime_ns INTEGER NOT NULL,
        synced_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversations (
        conv_id TEXT PRIMARY KEY,
        project_slug TEXT NOT NULL,
        chat_uuid TEXT NOT NULL,
        parent_uuid TEXT,
        is_subagent INTEGER NOT NULL DEFAULT 0,
        abs_path TEXT NOT NULL,
        first_user_preview TEXT,
        turn_count INTEGER NOT NULL DEFAULT 0,
        user_turn_count INTEGER NOT NULL DEFAULT 0,
        assistant_turn_count INTEGER NOT NULL DEFAULT 0,
        last_status TEXT,
        size_bytes INTEGER NOT NULL,
        mtime_ns INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        synced_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conv_id TEXT NOT NULL REFERENCES conversations(conv_id) ON DELETE CASCADE,
        seq INTEGER NOT NULL,
        role TEXT NOT NULL,
        text TEXT NOT NULL,
        tool_names TEXT,
        UNIQUE(conv_id, seq)
    )
    """,
)

_FTS_SCHEMA_STATEMENTS: Tuple[str, ...] = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
        doc_key UNINDEXED,
        title,
        node_or_owner UNINDEXED,
        content,
        content='documents',
        content_rowid='rowid',
        tokenize='porter unicode61'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
        INSERT INTO documents_fts(rowid, doc_key, title, node_or_owner, content)
        VALUES (new.rowid, new.doc_key, new.title, new.node_or_owner, new.content);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
        INSERT INTO documents_fts(documents_fts, rowid, doc_key, title, node_or_owner, content)
        VALUES ('delete', old.rowid, old.doc_key, old.title, old.node_or_owner, old.content);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE ON documents BEGIN
        INSERT INTO documents_fts(documents_fts, rowid, doc_key, title, node_or_owner, content)
        VALUES ('delete', old.rowid, old.doc_key, old.title, old.node_or_owner, old.content);
        INSERT INTO documents_fts(rowid, doc_key, title, node_or_owner, content)
        VALUES (new.rowid, new.doc_key, new.title, new.node_or_owner, new.content);
    END
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
        conv_id UNINDEXED,
        role UNINDEXED,
        text,
        content='messages',
        content_rowid='id',
        tokenize='porter unicode61'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
        INSERT INTO messages_fts(rowid, conv_id, role, text)
        VALUES (new.id, new.conv_id, new.role, new.text);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, conv_id, role, text)
        VALUES ('delete', old.id, old.conv_id, old.role, old.text);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, conv_id, role, text)
        VALUES ('delete', old.id, old.conv_id, old.role, old.text);
        INSERT INTO messages_fts(rowid, conv_id, role, text)
        VALUES (new.id, new.conv_id, new.role, new.text);
    END
    """,
)

_INDEX_STATEMENTS: Tuple[str, ...] = (
    """
    CREATE INDEX IF NOT EXISTS idx_documents_source_category
        ON documents(source, category)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_documents_node_or_owner
        ON documents(node_or_owner)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversations_project_mtime
        ON conversations(project_slug, mtime_ns DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversations_chat_uuid
        ON conversations(chat_uuid)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_messages_conv_seq
        ON messages(conv_id, seq)
    """,
)

SCHEMA_SQL = ";\n".join(
    stmt.strip()
    for stmt in (*_BASE_SCHEMA_STATEMENTS, *_FTS_SCHEMA_STATEMENTS, *_INDEX_STATEMENTS)
) + ";\n"

_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
_USER_QUERY_TAG_RE = re.compile(r"</?user_query>", re.IGNORECASE)
_TIMESTAMP_TAG_RE = re.compile(r"<timestamp>.*?</timestamp>", re.IGNORECASE | re.DOTALL)

_SECRET_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (
        re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]{0,31}://)([^\s:@/\"'<>`]{0,128}):([^\s@/\"'<>`]{1,256})@"),
        r"\1[REDACTED]@",
    ),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b"), "[REDACTED]"),
    (re.compile(r"\b(?:xox[baprs]|xapp)-[A-Za-z0-9-]+\b"), "[REDACTED]"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), "[REDACTED]"),
)


def scrub_secrets(text: str) -> str:
    """Redact common API keys, tokens, URL credentials, and private key blocks."""
    cleaned = text
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


class MemoryDBError(Exception):
    """User-facing error raised by memory_db operations."""


# --- Default paths & timestamps ---------------------------------------------------------


def default_data_dir() -> Path:
    value = os.environ.get("SWARM_DIR")
    if value:
        return Path(value).expanduser().absolute()
    return Path.home() / "tstack-data"


def default_db_path() -> Path:
    return default_data_dir() / "memory.db"


def default_memory_dir() -> Path:
    return Path.home() / "tstack-memory"


def default_rules_dirs() -> List[Path]:
    return [
        Path.home() / ".claude" / "rules",
        Path.home() / ".cursor" / "rules",
    ]


def default_claude_transcripts_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def default_cursor_transcripts_dir() -> Path:
    return Path.home() / ".cursor" / "projects"


def _resolve_db_path(db_path: Optional[Union[Path, str]]) -> Path:
    if db_path is None:
        return default_db_path()
    return Path(db_path).expanduser().absolute()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- SQLite connection & schema ---------------------------------------------------------


def connect(
    db_path: Optional[Union[Path, str]] = None,
    *,
    readonly: bool = False,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
) -> sqlite3.Connection:
    """Open SQLite connection to memory.db.

    Write connections enable WAL mode, foreign keys, NORMAL synchronous, and ensure schema.
    Read-only connections set `query_only=ON` without modifying journal mode so single-file
    DELETE-mode snapshots never grow `-wal`/`-shm` sidecars when queried.
    """
    path = _resolve_db_path(db_path)
    if readonly:
        if not path.is_file():
            raise MemoryDBError(f"memory database does not exist: {path}")
        conn = sqlite3.connect(str(path), timeout=busy_timeout_ms / 1000.0)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)};")
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=busy_timeout_ms / 1000.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)};")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    ensure_schema(conn)
    return conn


_EXPECTED_TABLES: frozenset = frozenset(
    {"kv_meta", "documents", "documents_fts", "conversations", "messages", "messages_fts"}
)
_EXPECTED_TRIGGERS: frozenset = frozenset(
    {
        "documents_ai",
        "documents_ad",
        "documents_au",
        "messages_ai",
        "messages_ad",
        "messages_au",
    }
)
_EXPECTED_INDEXES: frozenset = frozenset(
    {
        "idx_documents_source_category",
        "idx_documents_node_or_owner",
        "idx_conversations_project_mtime",
        "idx_conversations_chat_uuid",
        "idx_messages_conv_seq",
    }
)


def _get_schema_version(conn: sqlite3.Connection) -> Optional[int]:
    """Return integer schema_version from kv_meta, or None if kv_meta / key is missing."""
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'kv_meta'"
    ).fetchone()
    if not has_meta:
        return None
    row = conn.execute("SELECT value FROM kv_meta WHERE key = 'schema_version'").fetchone()
    if row is None:
        return None
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return None


def _needs_v1_column_scope(conn: sqlite3.Connection) -> bool:
    """Return True if a read-only connection points at an unmigrated v1 FTS5 schema."""
    ver = _get_schema_version(conn)
    if ver is not None:
        return ver < 2
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name IN ('documents_fts', 'messages_fts')"
    ).fetchall()
    if not rows:
        return False
    return any("UNINDEXED" not in (str(r["sql"] or "").upper()) for r in rows)


def _scrub_existing_rows_in_place(conn: sqlite3.Connection) -> None:
    """Scrub secrets from existing v1 rows without touching file stat/hash metadata."""
    doc_updates: List[Tuple[str, str, int]] = []
    for row in conn.execute("SELECT rowid, title, content FROM documents"):
        old_title = str(row["title"])
        old_content = str(row["content"])
        new_title = scrub_secrets(old_title)
        new_content = scrub_secrets(old_content)
        if new_title != old_title or new_content != old_content:
            doc_updates.append((new_title, new_content, int(row["rowid"])))
    if doc_updates:
        conn.executemany(
            "UPDATE documents SET title = ?, content = ? WHERE rowid = ?",
            doc_updates,
        )

    conv_updates: List[Tuple[str, int]] = []
    for row in conn.execute(
        "SELECT rowid, first_user_preview FROM conversations WHERE first_user_preview IS NOT NULL"
    ):
        old_preview = str(row["first_user_preview"])
        new_preview = scrub_secrets(old_preview)
        if new_preview != old_preview:
            conv_updates.append((new_preview, int(row["rowid"])))
    if conv_updates:
        conn.executemany(
            "UPDATE conversations SET first_user_preview = ? WHERE rowid = ?",
            conv_updates,
        )

    msg_updates: List[Tuple[str, int]] = []
    for row in conn.execute("SELECT id, text FROM messages"):
        old_text = str(row["text"])
        new_text = scrub_secrets(old_text)
        if new_text != old_text:
            msg_updates.append((new_text, int(row["id"])))
    if msg_updates:
        conn.executemany(
            "UPDATE messages SET text = ? WHERE id = ?",
            msg_updates,
        )


def _migrate_v1_to_v2(conn: sqlite3.Connection, now: str) -> None:
    """Upgrade an existing v1 DB to v2 atomically (caller holds transaction)."""
    for stmt in (*_BASE_SCHEMA_STATEMENTS, *_INDEX_STATEMENTS):
        conn.execute(stmt)

    # Drop old FTS triggers and tables first so in-place scrubbing does not trigger
    # redundant FTS updates on tables we are about to recreate and rebuild.
    for stmt in (
        "DROP TRIGGER IF EXISTS documents_ai",
        "DROP TRIGGER IF EXISTS documents_ad",
        "DROP TRIGGER IF EXISTS documents_au",
        "DROP TABLE IF EXISTS documents_fts",
        "DROP TRIGGER IF EXISTS messages_ai",
        "DROP TRIGGER IF EXISTS messages_ad",
        "DROP TRIGGER IF EXISTS messages_au",
        "DROP TABLE IF EXISTS messages_fts",
    ):
        conn.execute(stmt)

    _scrub_existing_rows_in_place(conn)

    for stmt in _FTS_SCHEMA_STATEMENTS:
        conn.execute(stmt)

    conn.execute("INSERT INTO documents_fts(documents_fts) VALUES ('rebuild')")
    conn.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")

    _set_meta(conn, "schema_version", str(SCHEMA_VERSION), now)
    conn.execute(
        """
        INSERT OR IGNORE INTO kv_meta(key, value, updated_at)
        VALUES ('created_at', ?, ?)
        """,
        (now, now),
    )


def _schema_is_complete(conn: sqlite3.Connection) -> Tuple[bool, Set[str], Optional[int]]:
    """Inspect sqlite_master and kv_meta; return (is_complete, existing_tables, current_version)."""
    existing_tables = {
        str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    current_version = _get_schema_version(conn)
    if current_version is not None and current_version >= SCHEMA_VERSION:
        existing_triggers = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
        }
        existing_indexes = {
            str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        if (
            _EXPECTED_TABLES <= existing_tables
            and _EXPECTED_TRIGGERS <= existing_triggers
            and _EXPECTED_INDEXES <= existing_indexes
        ):
            return True, existing_tables, current_version
    return False, existing_tables, current_version


def _apply_schema_in_tx(conn: sqlite3.Connection) -> None:
    """Re-read schema state under the active write lock and initialize or migrate safely."""
    complete, existing_tables, current_version = _schema_is_complete(conn)
    if complete:
        return

    is_fresh = not (existing_tables & {"kv_meta", "documents", "conversations", "messages"})
    needs_v1_upgrade = not is_fresh and (current_version is None or current_version < 2)
    now = _utc_now()

    if needs_v1_upgrade:
        _migrate_v1_to_v2(conn, now)
        return

    for stmt in (*_BASE_SCHEMA_STATEMENTS, *_FTS_SCHEMA_STATEMENTS, *_INDEX_STATEMENTS):
        conn.execute(stmt)
    if current_version is None or current_version < SCHEMA_VERSION:
        _set_meta(conn, "schema_version", str(SCHEMA_VERSION), now)
    conn.execute(
        """
        INSERT OR IGNORE INTO kv_meta(key, value, updated_at)
        VALUES ('created_at', ?, ?)
        """,
        (now, now),
    )


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Ensure tables, v2 FTS5 virtual tables, triggers, indexes, and kv_meta exist.

    Idempotently upgrades existing v1 databases to v2 in a single atomic transaction.
    """
    # Fast path: already at current (or newer) schema version and all objects are present.
    complete, _, _ = _schema_is_complete(conn)
    if complete:
        return

    if conn.in_transaction:
        conn.execute("SAVEPOINT ensure_schema_sp")
        try:
            _apply_schema_in_tx(conn)
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT ensure_schema_sp")
            conn.execute("RELEASE SAVEPOINT ensure_schema_sp")
            raise
        conn.execute("RELEASE SAVEPOINT ensure_schema_sp")
        return

    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _apply_schema_in_tx(conn)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        conn.isolation_level = prev_isolation


def init_schema(conn: sqlite3.Connection) -> None:
    """Backwards-compatible alias for `ensure_schema(conn)`."""
    ensure_schema(conn)


def _set_meta(conn: sqlite3.Connection, key: str, value: str, now: str) -> None:
    conn.execute(
        """
        INSERT INTO kv_meta(key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, value, now),
    )


# --- Markdown / frontmatter / text helpers ----------------------------------------------


def parse_frontmatter(text: str) -> Tuple[Dict[str, str], str]:
    """Parse simple YAML frontmatter (`--- ... ---`) if present; return (meta, body)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            meta: Dict[str, str] = {}
            for line in lines[1:idx]:
                if ":" in line:
                    k, _, v = line.partition(":")
                    key = k.strip()
                    val = v.strip().strip('"').strip("'")
                    if key:
                        meta[key] = val
            return meta, "\n".join(lines[idx + 1 :])
    return {}, text


def extract_title(text: str, rel_path: str) -> str:
    """Extract a readable title from frontmatter `title`, first markdown heading, or filename."""
    p = Path(rel_path)
    if p.suffix.lower() in (".json", ".jsonl"):
        return rel_path
    meta, body = parse_frontmatter(text)
    if meta.get("title"):
        return meta["title"][:200]
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _HEADING_RE.match(stripped)
        if match:
            return match.group(1).strip()[:200]
    return p.stem or p.name


def make_preview(text: str, max_chars: int = PREVIEW_MAX_CHARS) -> str:
    """Produce a single-line preview (~200 chars), stripping `<user_query>` XML tags."""
    cleaned = _TIMESTAMP_TAG_RE.sub(" ", text)
    cleaned = _USER_QUERY_TAG_RE.sub(" ", cleaned)
    one_line = " ".join(cleaned.split())
    if len(one_line) <= max_chars:
        return one_line
    return one_line[: max(1, max_chars - 3)].rstrip() + "..."


def _read_text_and_sha(path: Path) -> Tuple[str, str]:
    raw = path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    return raw.decode("utf-8", errors="replace"), sha


def _is_skipped_swarm_name(name: str) -> bool:
    lower = name.lower()
    if ".bak" in lower:
        return True
    if lower.endswith(".db") or ".db-" in lower or ".db." in lower:
        return True
    suffix = Path(lower).suffix
    if suffix in BINARY_MEDIA_EXTENSIONS:
        return True
    return False


# --- Source discovery & classification --------------------------------------------------


def _classify_memory_doc(rel_path: str) -> Tuple[str, Optional[str]]:
    parts = Path(rel_path).parts
    if len(parts) >= 3 and parts[0] == "nodes":
        return "node", parts[1]
    if len(parts) >= 2 and parts[0] == "wiring":
        return "wiring", None
    return "doc", None


def _classify_swarm(rel_path: str, task_owner: Optional[str] = None) -> Tuple[str, Optional[str]]:
    p = Path(rel_path)
    parts = p.parts
    if not parts:
        return "doc", None
    head = parts[0]
    if head == "handoffs" and len(parts) >= 2:
        return "handoff", p.stem
    if head == "needs-you" and len(parts) >= 2:
        return "needs-you", p.stem
    if head == "tasks" and len(parts) >= 2:
        if p.name == "result.md":
            return "result", task_owner
        return "task", task_owner
    if head == "templates":
        return "template", None
    if rel_path in SWARM_META_FILES or p.suffix.lower() in (".json", ".jsonl"):
        return "meta", None
    stem_lower = p.stem.lower()
    if stem_lower == "pilot-log":
        return "pilot-log", None
    if stem_lower.endswith("_profile") or stem_lower == "profile":
        return "profile", None
    return "doc", None


def _discover_memory_files(memory_dir: Path) -> List[Tuple[str, Path]]:
    found: List[Tuple[str, Path]] = []
    if not memory_dir.is_dir():
        return found
    for dirpath, dirnames, filenames in os.walk(memory_dir, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        for fname in sorted(filenames):
            if not fname.lower().endswith(".md"):
                continue
            full = Path(dirpath) / fname
            rel = full.relative_to(memory_dir).as_posix()
            found.append((rel, full))
    return found


def _discover_swarm_files(swarm_dir: Path) -> List[Tuple[str, Path]]:
    found: List[Tuple[str, Path]] = []
    if not swarm_dir.is_dir():
        return found
    for dirpath, dirnames, filenames in os.walk(swarm_dir, followlinks=False):
        rel_dir = Path(dirpath).relative_to(swarm_dir)
        if rel_dir == Path("."):
            dirnames[:] = sorted(d for d in dirnames if d not in SWARM_SKIP_DIRS)
        else:
            dirnames[:] = sorted(d for d in dirnames if d != ".git")
        ordered_files = sorted(filenames, key=lambda n: (0 if n == "task.md" else 1, n))
        for fname in ordered_files:
            if _is_skipped_swarm_name(fname):
                continue
            full = Path(dirpath) / fname
            rel = full.relative_to(swarm_dir).as_posix()
            if fname.lower().endswith(".md") or rel in SWARM_META_FILES:
                found.append((rel, full))
    return found


def _discover_rules_files(rules_dirs: Sequence[Path]) -> List[Tuple[str, Path]]:
    found: List[Tuple[str, Path]] = []
    seen_rel: Set[str] = set()
    active_dirs: List[Path] = []
    seen_resolved: Set[Path] = set()
    for d in rules_dirs:
        if not d.is_dir():
            continue
        resolved = d.resolve()
        if resolved in seen_resolved:
            continue
        seen_resolved.add(resolved)
        active_dirs.append(resolved)

    base_labels = [d.parent.name.lstrip(".") or d.name for d in active_dirs]
    label_counts: Dict[str, int] = {}
    for lbl in base_labels:
        label_counts[lbl] = label_counts.get(lbl, 0) + 1

    multi = len(active_dirs) > 1
    for rules_dir, base_label in zip(active_dirs, base_labels):
        if label_counts[base_label] > 1:
            suffix = hashlib.sha256(str(rules_dir).encode("utf-8")).hexdigest()[:6]
            label = f"{base_label}-{suffix}"
        else:
            label = base_label
        for dirpath, dirnames, filenames in os.walk(rules_dir, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d != ".git")
            for fname in sorted(filenames):
                lower = fname.lower()
                if not (lower.endswith(".mdc") or lower.endswith(".md")):
                    continue
                full = Path(dirpath) / fname
                rel = full.relative_to(rules_dir).as_posix()
                prefixed = f"{label}/{rel}" if multi else rel
                if prefixed in seen_rel:
                    continue
                seen_rel.add(prefixed)
                found.append((prefixed, full))
    return found


def _classify_cursor_transcript_path(project_slug: str, rel_under_at: Path) -> Dict[str, Any]:
    """Classify a file under `<project_slug>/agent-transcripts/` into conversation metadata."""
    parts = rel_under_at.parts
    stem = rel_under_at.stem
    suffix = rel_under_at.suffix.lower()

    if suffix == ".md" and "compaction" in parts:
        comp_idx = parts.index("compaction")
        parent_uuid = parts[comp_idx - 1] if comp_idx >= 1 else None
        rel_no_ext = rel_under_at.with_suffix("").as_posix()
        return {
            "conv_id": f"cursor/{project_slug}/{rel_no_ext}",
            "project_slug": project_slug,
            "chat_uuid": rel_no_ext,
            "parent_uuid": parent_uuid,
            "is_subagent": 0,
            "is_compaction": True,
        }

    if len(parts) >= 3 and parts[1] == "subagents":
        parent_uuid = parts[0]
        return {
            "conv_id": f"cursor/{project_slug}/{parent_uuid}/subagents/{stem}",
            "project_slug": project_slug,
            "chat_uuid": stem,
            "parent_uuid": parent_uuid,
            "is_subagent": 1,
            "is_compaction": False,
        }

    if len(parts) == 2 and parts[0] == stem:
        chat_uuid = parts[0]
        return {
            "conv_id": f"cursor/{project_slug}/{chat_uuid}",
            "project_slug": project_slug,
            "chat_uuid": chat_uuid,
            "parent_uuid": None,
            "is_subagent": 0,
            "is_compaction": False,
        }

    if len(parts) == 1:
        return {
            "conv_id": f"cursor/{project_slug}/{stem}",
            "project_slug": project_slug,
            "chat_uuid": stem,
            "parent_uuid": None,
            "is_subagent": 0,
            "is_compaction": False,
        }

    rel_no_ext = rel_under_at.with_suffix("").as_posix()
    return {
        "conv_id": f"cursor/{project_slug}/{rel_no_ext}",
        "project_slug": project_slug,
        "chat_uuid": stem,
        "parent_uuid": parts[0] if len(parts) >= 2 else None,
        "is_subagent": 1 if "subagents" in parts else 0,
        "is_compaction": False,
    }


def _classify_claude_transcript_path(project_slug: str, rel_under_proj: Path) -> Dict[str, Any]:
    """Classify a Claude Code `.jsonl` file under `<claude_dir>/<project_slug>/`."""
    parts = rel_under_proj.parts
    stem = rel_under_proj.stem
    if len(parts) >= 3 and parts[1] == "subagents":
        parent_uuid = parts[0]
        return {
            "conv_id": f"claude/{project_slug}/{parent_uuid}/subagents/{stem}",
            "project_slug": project_slug,
            "chat_uuid": stem,
            "parent_uuid": parent_uuid,
            "is_subagent": 1,
            "is_compaction": False,
        }
    if len(parts) == 1:
        return {
            "conv_id": f"claude/{project_slug}/{stem}",
            "project_slug": project_slug,
            "chat_uuid": stem,
            "parent_uuid": None,
            "is_subagent": 0,
            "is_compaction": False,
        }
    rel_no_ext = rel_under_proj.with_suffix("").as_posix()
    return {
        "conv_id": f"claude/{project_slug}/{rel_no_ext}",
        "project_slug": project_slug,
        "chat_uuid": stem,
        "parent_uuid": parts[0] if len(parts) >= 2 else None,
        "is_subagent": 1 if "subagents" in parts else 0,
        "is_compaction": False,
    }


def _discover_cursor_transcripts(cursor_dir: Path) -> List[Tuple[Dict[str, Any], Path]]:
    found: List[Tuple[Dict[str, Any], Path]] = []
    if not cursor_dir.is_dir():
        return found
    try:
        project_entries = sorted(cursor_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return found

    for project_dir in project_entries:
        if not project_dir.is_dir() or project_dir.is_symlink():
            continue
        at_dir = project_dir / "agent-transcripts"
        if not at_dir.is_dir():
            continue
        project_slug = project_dir.name
        for dirpath, dirnames, filenames in os.walk(at_dir, followlinks=False):
            dirnames[:] = sorted(dirnames)
            cur_dir = Path(dirpath)
            is_compaction_dir = cur_dir.name == "compaction"
            for fname in sorted(filenames):
                lower = fname.lower()
                if lower.endswith(".jsonl") or (is_compaction_dir and lower.endswith(".md")):
                    full = cur_dir / fname
                    rel_under_at = full.relative_to(at_dir)
                    meta = _classify_cursor_transcript_path(project_slug, rel_under_at)
                    found.append((meta, full))
    return found


def _discover_claude_transcripts(claude_dir: Path) -> List[Tuple[Dict[str, Any], Path]]:
    found: List[Tuple[Dict[str, Any], Path]] = []
    if not claude_dir.is_dir():
        return found
    try:
        project_entries = sorted(claude_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return found

    for project_dir in project_entries:
        if not project_dir.is_dir() or project_dir.is_symlink():
            continue
        project_slug = project_dir.name
        for dirpath, dirnames, filenames in os.walk(project_dir, followlinks=False):
            # Do not double-index Cursor's agent-transcripts directory if both live under one root.
            dirnames[:] = sorted(d for d in dirnames if d != "agent-transcripts")
            cur_dir = Path(dirpath)
            for fname in sorted(filenames):
                if fname.lower().endswith(".jsonl"):
                    full = cur_dir / fname
                    rel_under_proj = full.relative_to(project_dir)
                    meta = _classify_claude_transcript_path(project_slug, rel_under_proj)
                    found.append((meta, full))
    return found


# --- Transcript parsing (Claude Code + Cursor JSONL) ------------------------------------


def parse_jsonl_transcript(text: str) -> Dict[str, Any]:
    """Parse a Claude Code or Cursor JSONL transcript gracefully.

    Splits strictly on `\\n` (stripping trailing `\\r`) so Unicode line separators
    (U+2028, U+2029, U+0085) embedded inside JSON strings never split a record.
    """
    messages: List[Tuple[int, str, str, Optional[str]]] = []
    last_status: Optional[str] = None
    first_user_preview: Optional[str] = None
    user_turns = 0
    assistant_turns = 0
    seq = 0

    for raw_line in text.split("\n"):
        if raw_line.endswith("\r"):
            raw_line = raw_line[:-1]
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue

        entry_type = obj.get("type")
        if entry_type == "turn_ended":
            status = obj.get("status")
            if status is not None:
                last_status = str(status)
            continue
        if entry_type == "result":
            status = obj.get("subtype") or ("error" if obj.get("is_error") else "success")
            if status is not None:
                last_status = str(status)
            continue

        if obj.get("isMeta"):
            continue

        msg_obj = obj.get("message") if isinstance(obj.get("message"), dict) else None
        role = obj.get("role")
        if role not in ("user", "assistant"):
            if entry_type in ("user", "assistant"):
                role = entry_type
            elif msg_obj is not None and msg_obj.get("role") in ("user", "assistant"):
                role = msg_obj.get("role")
            else:
                continue

        content = msg_obj.get("content") if msg_obj is not None else obj.get("content")

        text_parts: List[str] = []
        tool_names: List[str] = []
        seen_tools: Set[str] = set()

        if isinstance(content, str):
            if content:
                text_parts.append(content)
        elif isinstance(content, list):
            # In Claude Code transcripts, tool_result-only user records are tool echoes, not human turns.
            if role == "user" and content and all(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            ):
                continue
            for block in content:
                if isinstance(block, str):
                    if block:
                        text_parts.append(block)
                elif isinstance(block, dict):
                    btype = block.get("type")
                    if btype == "text":
                        btext = block.get("text")
                        if isinstance(btext, str) and btext:
                            text_parts.append(btext)
                    elif btype == "tool_use":
                        name = block.get("name")
                        if isinstance(name, str) and name and name not in seen_tools:
                            seen_tools.add(name)
                            tool_names.append(name)

        joined_text = scrub_secrets("\n".join(text_parts))
        tools_csv = ",".join(tool_names) if tool_names else None
        if not joined_text and tools_csv is None:
            continue

        seq += 1
        messages.append((seq, role, joined_text, tools_csv))
        if role == "user":
            user_turns += 1
            if first_user_preview is None and joined_text:
                first_user_preview = scrub_secrets(make_preview(joined_text))
        else:
            assistant_turns += 1

    return {
        "messages": messages,
        "turn_count": len(messages),
        "user_turn_count": user_turns,
        "assistant_turn_count": assistant_turns,
        "last_status": last_status,
        "first_user_preview": first_user_preview,
    }


def parse_compaction_markdown(text: str) -> Dict[str, Any]:
    """Parse a compaction/*.md file as a single `role='compaction'` message."""
    clean_text = scrub_secrets(text)
    messages = [(1, "compaction", clean_text, None)]
    return {
        "messages": messages,
        "turn_count": 1,
        "user_turn_count": 0,
        "assistant_turn_count": 0,
        "last_status": None,
        "first_user_preview": scrub_secrets(make_preview(clean_text)) if clean_text.strip() else None,
    }


# --- Sync -------------------------------------------------------------------------------


def _read_task_owner_from_disk(task_md: Path) -> Optional[str]:
    try:
        with task_md.open("r", encoding="utf-8", errors="replace") as handle:
            head_lines = [handle.readline() for _ in range(40)]
    except OSError:
        return None
    meta, _ = parse_frontmatter("".join(head_lines))
    owner = meta.get("owner")
    return owner or None


def sync(
    *,
    db_path: Optional[Union[Path, str]] = None,
    memory_dir: Optional[Union[Path, str]] = None,
    data_dir: Optional[Union[Path, str]] = None,
    rules_dirs: Optional[Sequence[Union[Path, str]]] = None,
    claude_dir: Optional[Union[Path, str]] = None,
    cursor_dir: Optional[Union[Path, str]] = None,
    include_transcripts: bool = True,
    full: bool = False,
    prune: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> Dict[str, Any]:
    """Incrementally sync memory nodes, swarm docs, rules, and Claude Code + Cursor chats."""
    started = time.monotonic()
    resolved_db = _resolve_db_path(db_path)
    mem_root = Path(memory_dir).expanduser().absolute() if memory_dir is not None else default_memory_dir()
    swarm_root = Path(data_dir).expanduser().absolute() if data_dir is not None else default_data_dir()
    resolved_rules = (
        [Path(r).expanduser().absolute() for r in rules_dirs]
        if rules_dirs is not None
        else default_rules_dirs()
    )
    claude_root = (
        Path(claude_dir).expanduser().absolute()
        if claude_dir is not None
        else default_claude_transcripts_dir()
    )
    cursor_root = (
        Path(cursor_dir).expanduser().absolute()
        if cursor_dir is not None
        else default_cursor_transcripts_dir()
    )

    conn = connect(resolved_db, readonly=False)
    synced_at = _utc_now()
    errors: List[str] = []

    docs_added = 0
    docs_updated = 0
    docs_skipped = 0
    docs_pruned = 0
    convs_added = 0
    convs_updated = 0
    convs_skipped = 0
    convs_pruned = 0
    pending_changes = 0

    def maybe_commit() -> None:
        nonlocal pending_changes
        pending_changes += 1
        if pending_changes >= max(1, batch_size):
            conn.commit()
            pending_changes = 0

    try:
        existing_docs: Dict[str, Tuple[int, int, Optional[str]]] = {
            row["doc_key"]: (int(row["size_bytes"]), int(row["mtime_ns"]), row["node_or_owner"])
            for row in conn.execute("SELECT doc_key, size_bytes, mtime_ns, node_or_owner FROM documents")
        }
        existing_convs: Dict[str, Tuple[int, int]] = {
            row["conv_id"]: (int(row["size_bytes"]), int(row["mtime_ns"]))
            for row in conn.execute("SELECT conv_id, size_bytes, mtime_ns FROM conversations")
        }

        scanned_doc_sources: Set[str] = set()
        seen_doc_keys: Set[str] = set()
        task_owner_cache: Dict[str, Optional[str]] = {}

        def resolve_task_owner(slug: str) -> Optional[str]:
            if slug in task_owner_cache:
                return task_owner_cache[slug]
            task_key = f"swarm/tasks/{slug}/task.md"
            if task_key in existing_docs and existing_docs[task_key][2]:
                task_owner_cache[slug] = existing_docs[task_key][2]
                return task_owner_cache[slug]
            owner = _read_task_owner_from_disk(swarm_root / "tasks" / slug / "task.md")
            task_owner_cache[slug] = owner
            return owner

        def upsert_document(
            *,
            doc_key: str,
            source: str,
            category: str,
            node_or_owner: Optional[str],
            rel_path: str,
            abs_path: Path,
            st: os.stat_result,
            content: str,
            sha: str,
        ) -> None:
            nonlocal docs_added, docs_updated
            clean_content = scrub_secrets(content)
            title = scrub_secrets(extract_title(clean_content, rel_path))
            is_new = doc_key not in existing_docs
            conn.execute(
                """
                INSERT INTO documents(
                    doc_key, source, category, node_or_owner, rel_path, abs_path,
                    title, content, sha256, size_bytes, mtime_ns, synced_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_key) DO UPDATE SET
                    source = excluded.source,
                    category = excluded.category,
                    node_or_owner = excluded.node_or_owner,
                    rel_path = excluded.rel_path,
                    abs_path = excluded.abs_path,
                    title = excluded.title,
                    content = excluded.content,
                    sha256 = excluded.sha256,
                    size_bytes = excluded.size_bytes,
                    mtime_ns = excluded.mtime_ns,
                    synced_at = excluded.synced_at
                """,
                (
                    doc_key, source, category, node_or_owner, rel_path, str(abs_path),
                    title, clean_content, sha, int(st.st_size), int(st.st_mtime_ns), synced_at,
                ),
            )
            existing_docs[doc_key] = (int(st.st_size), int(st.st_mtime_ns), node_or_owner)
            if is_new:
                docs_added += 1
            else:
                docs_updated += 1
            maybe_commit()

        # 1. memory repo
        if mem_root.is_dir():
            scanned_doc_sources.add("memory")
            for rel_path, full_path in _discover_memory_files(mem_root):
                doc_key = f"memory/{rel_path}"
                seen_doc_keys.add(doc_key)
                try:
                    st = full_path.stat()
                except OSError as exc:
                    errors.append(f"{doc_key}: {exc}")
                    continue
                prev = existing_docs.get(doc_key)
                if not full and prev is not None and (st.st_size, st.st_mtime_ns) == (prev[0], prev[1]):
                    docs_skipped += 1
                    continue
                try:
                    content, sha = _read_text_and_sha(full_path)
                except OSError as exc:
                    errors.append(f"{doc_key}: {exc}")
                    continue
                category, node_or_owner = _classify_memory_doc(rel_path)
                upsert_document(
                    doc_key=doc_key,
                    source="memory",
                    category=category,
                    node_or_owner=node_or_owner,
                    rel_path=rel_path,
                    abs_path=full_path,
                    st=st,
                    content=content,
                    sha=sha,
                )

        # 2. swarm data dir
        if swarm_root.is_dir():
            scanned_doc_sources.add("swarm")
            for rel_path, full_path in _discover_swarm_files(swarm_root):
                doc_key = f"swarm/{rel_path}"
                seen_doc_keys.add(doc_key)
                try:
                    st = full_path.stat()
                except OSError as exc:
                    errors.append(f"{doc_key}: {exc}")
                    continue
                prev = existing_docs.get(doc_key)
                if not full and prev is not None and (st.st_size, st.st_mtime_ns) == (prev[0], prev[1]):
                    docs_skipped += 1
                    continue
                try:
                    content, sha = _read_text_and_sha(full_path)
                except OSError as exc:
                    errors.append(f"{doc_key}: {exc}")
                    continue

                parts = Path(rel_path).parts
                task_owner: Optional[str] = None
                if len(parts) >= 3 and parts[0] == "tasks":
                    slug = parts[1]
                    if parts[2] == "task.md" and len(parts) == 3:
                        fm, _ = parse_frontmatter(content)
                        task_owner = fm.get("owner") or None
                        task_owner_cache[slug] = task_owner
                        if prev is not None and prev[2] != task_owner:
                            escaped_slug = _escape_like(slug)
                            conn.execute(
                                """
                                UPDATE documents
                                SET node_or_owner = ?
                                WHERE source = 'swarm'
                                  AND rel_path LIKE ? ESCAPE '\\'
                                  AND doc_key != ?
                                """,
                                (task_owner, f"tasks/{escaped_slug}/%", doc_key),
                            )
                    else:
                        task_owner = resolve_task_owner(slug)

                category, node_or_owner = _classify_swarm(rel_path, task_owner=task_owner)
                upsert_document(
                    doc_key=doc_key,
                    source="swarm",
                    category=category,
                    node_or_owner=node_or_owner,
                    rel_path=rel_path,
                    abs_path=full_path,
                    st=st,
                    content=content,
                    sha=sha,
                )

        # 3. rules
        if any(r.is_dir() for r in resolved_rules):
            scanned_doc_sources.add("rules")
            for rel_path, full_path in _discover_rules_files(resolved_rules):
                doc_key = f"rules/{rel_path}"
                seen_doc_keys.add(doc_key)
                try:
                    st = full_path.stat()
                except OSError as exc:
                    errors.append(f"{doc_key}: {exc}")
                    continue
                prev = existing_docs.get(doc_key)
                if not full and prev is not None and (st.st_size, st.st_mtime_ns) == (prev[0], prev[1]):
                    docs_skipped += 1
                    continue
                try:
                    content, sha = _read_text_and_sha(full_path)
                except OSError as exc:
                    errors.append(f"{doc_key}: {exc}")
                    continue
                upsert_document(
                    doc_key=doc_key,
                    source="rules",
                    category="rule",
                    node_or_owner=None,
                    rel_path=rel_path,
                    abs_path=full_path,
                    st=st,
                    content=content,
                    sha=sha,
                )

        if prune and scanned_doc_sources:
            placeholders = ",".join("?" for _ in scanned_doc_sources)
            rows = conn.execute(
                f"SELECT doc_key FROM documents WHERE source IN ({placeholders})",
                sorted(scanned_doc_sources),
            ).fetchall()
            stale_keys = [row["doc_key"] for row in rows if row["doc_key"] not in seen_doc_keys]
            for key in stale_keys:
                conn.execute("DELETE FROM documents WHERE doc_key = ?", (key,))
                docs_pruned += 1
                maybe_commit()

        # 4. transcripts (Claude Code + Cursor)
        seen_conv_ids: Set[str] = set()
        scanned_transcript_prefixes: List[str] = []
        if include_transcripts:
            discovered_convs: List[Tuple[Dict[str, Any], Path]] = []
            if claude_root.is_dir():
                scanned_transcript_prefixes.append("claude/")
                discovered_convs.extend(_discover_claude_transcripts(claude_root))
            if cursor_root.is_dir():
                scanned_transcript_prefixes.append("cursor/")
                discovered_convs.extend(_discover_cursor_transcripts(cursor_root))

            for meta, full_path in discovered_convs:
                conv_id = meta["conv_id"]
                seen_conv_ids.add(conv_id)
                try:
                    st = full_path.stat()
                except OSError as exc:
                    errors.append(f"{conv_id}: {exc}")
                    continue
                prev = existing_convs.get(conv_id)
                if not full and prev is not None and (st.st_size, st.st_mtime_ns) == prev:
                    convs_skipped += 1
                    continue
                try:
                    content, sha = _read_text_and_sha(full_path)
                except OSError as exc:
                    errors.append(f"{conv_id}: {exc}")
                    continue

                if meta["is_compaction"]:
                    parsed = parse_compaction_markdown(content)
                else:
                    parsed = parse_jsonl_transcript(content)

                clean_preview = (
                    scrub_secrets(parsed["first_user_preview"])
                    if parsed["first_user_preview"] is not None
                    else None
                )

                is_new = conv_id not in existing_convs
                conn.execute(
                    """
                    INSERT INTO conversations(
                        conv_id, project_slug, chat_uuid, parent_uuid, is_subagent,
                        abs_path, first_user_preview, turn_count, user_turn_count,
                        assistant_turn_count, last_status, size_bytes, mtime_ns,
                        sha256, synced_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(conv_id) DO UPDATE SET
                        project_slug = excluded.project_slug,
                        chat_uuid = excluded.chat_uuid,
                        parent_uuid = excluded.parent_uuid,
                        is_subagent = excluded.is_subagent,
                        abs_path = excluded.abs_path,
                        first_user_preview = excluded.first_user_preview,
                        turn_count = excluded.turn_count,
                        user_turn_count = excluded.user_turn_count,
                        assistant_turn_count = excluded.assistant_turn_count,
                        last_status = excluded.last_status,
                        size_bytes = excluded.size_bytes,
                        mtime_ns = excluded.mtime_ns,
                        sha256 = excluded.sha256,
                        synced_at = excluded.synced_at
                    """,
                    (
                        conv_id,
                        meta["project_slug"],
                        meta["chat_uuid"],
                        meta["parent_uuid"],
                        int(meta["is_subagent"]),
                        str(full_path),
                        clean_preview,
                        int(parsed["turn_count"]),
                        int(parsed["user_turn_count"]),
                        int(parsed["assistant_turn_count"]),
                        parsed["last_status"],
                        int(st.st_size),
                        int(st.st_mtime_ns),
                        sha,
                        synced_at,
                    ),
                )
                conn.execute("DELETE FROM messages WHERE conv_id = ?", (conv_id,))
                if parsed["messages"]:
                    conn.executemany(
                        """
                        INSERT INTO messages(conv_id, seq, role, text, tool_names)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        [
                            (conv_id, seq, role, scrub_secrets(text), tools)
                            for seq, role, text, tools in parsed["messages"]
                        ],
                    )
                existing_convs[conv_id] = (int(st.st_size), int(st.st_mtime_ns))
                if is_new:
                    convs_added += 1
                else:
                    convs_updated += 1
                maybe_commit()

        if prune and scanned_transcript_prefixes:
            rows = conn.execute("SELECT conv_id FROM conversations").fetchall()
            stale_convs = [
                row["conv_id"]
                for row in rows
                if any(str(row["conv_id"]).startswith(pfx) for pfx in scanned_transcript_prefixes)
                and row["conv_id"] not in seen_conv_ids
            ]
            for cid in stale_convs:
                conn.execute("DELETE FROM conversations WHERE conv_id = ?", (cid,))
                convs_pruned += 1
                maybe_commit()

        docs_total = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        convs_total = int(conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0])
        msgs_total = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])

        duration_sec = round(time.monotonic() - started, 3)
        changed = (
            docs_added + docs_updated + docs_pruned
            + convs_added + convs_updated + convs_pruned
        )
        summary: Dict[str, Any] = {
            "db_path": str(resolved_db),
            "docs_added": docs_added,
            "docs_updated": docs_updated,
            "docs_skipped": docs_skipped,
            "docs_pruned": docs_pruned,
            "docs_total": docs_total,
            "conversations_added": convs_added,
            "conversations_updated": convs_updated,
            "conversations_skipped": convs_skipped,
            "conversations_pruned": convs_pruned,
            "conversations_total": convs_total,
            "messages_total": msgs_total,
            "changed": changed,
            "errors": errors,
            "duration_sec": duration_sec,
            "synced_at": synced_at,
        }
        _set_meta(conn, "last_sync_at", synced_at, synced_at)
        _set_meta(conn, "last_sync_summary", json.dumps(summary), synced_at)
        conn.commit()
        return summary
    finally:
        conn.close()


# --- Status -----------------------------------------------------------------------------


def get_status(db_path: Optional[Union[Path, str]] = None) -> Dict[str, Any]:
    """Inspect memory.db without creating or mutating it."""
    path = _resolve_db_path(db_path)
    if not path.is_file():
        return {
            "path": str(path),
            "exists": False,
            "size_bytes": 0,
            "journal_mode": None,
            "schema_version": None,
            "integrity": None,
            "last_sync_at": None,
            "counts": {"documents": 0, "conversations": 0, "messages": 0},
            "documents_by_source": {},
            "documents_by_category": {},
        }

    conn = connect(path, readonly=True)
    try:
        journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0])
        integrity_rows = [str(r[0]) for r in conn.execute("PRAGMA quick_check;").fetchall()]
        integrity = "ok" if integrity_rows == ["ok"] else "; ".join(integrity_rows)
        ver_row = conn.execute("SELECT value FROM kv_meta WHERE key = 'schema_version'").fetchone()
        sync_row = conn.execute("SELECT value FROM kv_meta WHERE key = 'last_sync_at'").fetchone()
        docs_count = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        convs_count = int(conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0])
        msgs_count = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
        by_source = {
            str(r["source"]): int(r["cnt"])
            for r in conn.execute(
                "SELECT source, COUNT(*) AS cnt FROM documents GROUP BY source ORDER BY source"
            ).fetchall()
        }
        by_category = {
            str(r["category"]): int(r["cnt"])
            for r in conn.execute(
                "SELECT category, COUNT(*) AS cnt FROM documents GROUP BY category ORDER BY category"
            ).fetchall()
        }
        return {
            "path": str(path),
            "exists": True,
            "size_bytes": path.stat().st_size,
            "journal_mode": journal_mode,
            "schema_version": int(ver_row[0]) if ver_row else None,
            "integrity": integrity,
            "last_sync_at": str(sync_row[0]) if sync_row else None,
            "counts": {
                "documents": docs_count,
                "conversations": convs_count,
                "messages": msgs_count,
            },
            "documents_by_source": by_source,
            "documents_by_category": by_category,
        }
    finally:
        conn.close()


def format_status(info: Mapping[str, Any]) -> str:
    if not info.get("exists"):
        return f"DB path:        {info['path']}\nExists:         no (run 'swarm memory sync' to create)"
    lines = [
        f"DB path:        {info['path']}",
        f"Size:           {info['size_bytes']:,} bytes",
        f"Journal mode:   {info['journal_mode']}",
        f"Schema version: {info['schema_version']}",
        f"Integrity:      {info['integrity']}",
        f"Last sync:      {info.get('last_sync_at') or 'never'}",
        "Counts:",
        f"  documents     {info['counts'].get('documents', 0)}",
        f"  conversations {info['counts'].get('conversations', 0)}",
        f"  messages      {info['counts'].get('messages', 0)}",
    ]
    by_source = info.get("documents_by_source") or {}
    if by_source:
        lines.append("Documents by source:")
        for src, cnt in by_source.items():
            lines.append(f"  {src:<14} {cnt}")
    by_category = info.get("documents_by_category") or {}
    if by_category:
        lines.append("Documents by category:")
        for cat, cnt in by_category.items():
            lines.append(f"  {cat:<14} {cnt}")
    return "\n".join(lines)


# --- Search -----------------------------------------------------------------------------


_FTS_OPERATORS = frozenset({"AND", "OR", "NOT"})


def _has_unquoted_colon(query: str) -> bool:
    """Return True if `:` appears outside double-quoted strings."""
    in_quotes = False
    for ch in query:
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ":" and not in_quotes:
            return True
    return False


def sanitize_fts_query(query: str) -> str:
    """Turn an arbitrary query string into a guaranteed-valid FTS5 MATCH string.

    Preserves explicit double-quoted phrases and valid binary boolean operators
    (`OR`, `AND`, `NOT`), safely quotes non-operator terms containing punctuation,
    and drops leading, trailing, or consecutive dangling operators.
    """
    cleaned = query.replace("\x00", "")
    n = len(cleaned)
    items: List[Tuple[str, str]] = []  # ("term", text) or ("op", "AND"|"OR"|"NOT")
    i = 0

    while i < n:
        while i < n and cleaned[i].isspace():
            i += 1
        if i >= n:
            break

        if cleaned[i] == '"':
            j = i + 1
            buf: List[str] = []
            closed = False
            while j < n:
                if cleaned[j] == '"':
                    # Doubled "" inside a non-empty phrase represents an escaped quote.
                    if j + 1 < n and cleaned[j + 1] == '"' and buf:
                        buf.append(" ")
                        j += 2
                        continue
                    closed = True
                    break
                buf.append(cleaned[j])
                j += 1
            if closed:
                phrase = " ".join("".join(buf).split())
                if any(ch.isalnum() for ch in phrase):
                    items.append(("term", phrase))
                i = j + 1
                continue
            # Unclosed quote: strip the stray quote and tokenize remaining text normally.
            i += 1
            continue

        start = i
        while i < n and not cleaned[i].isspace() and cleaned[i] != '"':
            i += 1
        tok = cleaned[start:i]
        stripped = tok.lstrip("(").rstrip(")")
        if stripped in _FTS_OPERATORS:
            items.append(("op", stripped))
            continue
        candidate = stripped if any(ch.isalnum() for ch in stripped) else tok
        if any(ch.isalnum() for ch in candidate):
            items.append(("term", candidate))

    out: List[str] = []
    pending_op: Optional[str] = None
    for kind, val in items:
        if kind == "op":
            if out:
                pending_op = val
            continue
        if pending_op is not None:
            out.append(pending_op)
            pending_op = None
        out.append(f'"{val}"')

    return " ".join(out)


def _apply_v1_col_scope(query: str, v1_col_scope: Optional[str]) -> str:
    if v1_col_scope and not _has_unquoted_colon(query):
        return f"{v1_col_scope} : ({query})"
    return query


def _run_fts_query(
    conn: sqlite3.Connection,
    sql: str,
    query: str,
    extra_params: Sequence[Any],
    *,
    v1_col_scope: Optional[str] = None,
) -> Tuple[List[sqlite3.Row], Optional[str]]:
    raw = query.strip()
    if not raw:
        return [], None
    raw_expr = _apply_v1_col_scope(raw, v1_col_scope)
    try:
        return conn.execute(sql, (raw_expr, *extra_params)).fetchall(), raw_expr
    except sqlite3.OperationalError:
        safe = sanitize_fts_query(raw)
        if not safe:
            return [], None
        safe_expr = _apply_v1_col_scope(safe, v1_col_scope)
        try:
            return conn.execute(sql, (safe_expr, *extra_params)).fetchall(), safe_expr
        except sqlite3.OperationalError:
            return [], None


def _fetch_message_snippet(
    conn: sqlite3.Connection,
    match_expr: Optional[str],
    message_id: int,
) -> str:
    """Fetch an FTS5 snippet for one winning message via O(1) rowid lookup."""
    if not match_expr:
        return ""
    row = conn.execute(
        """
        SELECT snippet(messages_fts, 2, '<<', '>>', '...', 24)
        FROM messages_fts
        WHERE messages_fts MATCH ? AND messages_fts.rowid = ?
        """,
        (match_expr, message_id),
    ).fetchone()
    return str(row[0] or "") if row is not None else ""


def search(
    query: str,
    *,
    db_path: Optional[Union[Path, str]] = None,
    scope: str = "all",
    source: Optional[str] = None,
    owner: Optional[str] = None,
    limit: int = DEFAULT_SEARCH_LIMIT,
) -> List[Dict[str, Any]]:
    """Full-text search across documents and/or conversation messages.

    Single-table scopes (`docs`, `chats`) rank by BM25 ascending (lower/more-negative
    is better). Cross-table `scope="all"` merges document and chat rankings using
    Reciprocal Rank Fusion (`rrf_score = 1 / (60 + rank)`) with curated docs winning
    RRF ties. Chat search deduplicates to at most one best-scoring message per `conv_id`.
    Each result includes `score` (raw BM25, backwards-compatible), `bm25_score`, and
    `rrf_score`.
    """
    if scope not in ("all", "docs", "chats"):
        raise MemoryDBError(f"invalid scope {scope!r}: expected all, docs, or chats")
    if source is not None and source not in ("memory", "swarm", "rules"):
        raise MemoryDBError(f"invalid source {source!r}: expected memory, swarm, or rules")
    if limit <= 0:
        raise MemoryDBError("--limit must be positive")
    if not query.strip():
        return []

    conn = connect(db_path, readonly=True)
    results: List[Dict[str, Any]] = []
    try:
        v1_scope = _needs_v1_column_scope(conn)
        doc_v1_scope = "{title content}" if v1_scope else None
        chat_v1_scope = "text" if v1_scope else None

        search_docs = scope in ("all", "docs")
        search_chats = scope == "chats" or (scope == "all" and source is None and owner is None)

        if search_docs:
            clauses = ["documents_fts MATCH ?"]
            params: List[Any] = []
            if source is not None:
                clauses.append("d.source = ?")
                params.append(source)
            if owner is not None:
                clauses.append("d.node_or_owner = ?")
                params.append(owner)
            params.append(int(limit))
            where_sql = " AND ".join(clauses)
            doc_sql = f"""
                SELECT
                    d.doc_key,
                    d.source,
                    d.category,
                    d.node_or_owner,
                    d.title,
                    d.rel_path,
                    bm25(documents_fts) AS score,
                    snippet(documents_fts, 3, '<<', '>>', '...', 24) AS snippet
                FROM documents_fts
                JOIN documents d ON d.rowid = documents_fts.rowid
                WHERE {where_sql}
                ORDER BY score ASC, d.doc_key ASC
                LIMIT ?
            """
            doc_rows, _ = _run_fts_query(
                conn, doc_sql, query, params, v1_col_scope=doc_v1_scope
            )
            for rank, row in enumerate(doc_rows, start=1):
                bm25_score = float(row["score"])
                rrf_score = 1.0 / (RRF_K + rank)
                results.append(
                    {
                        "kind": "doc",
                        "key": row["doc_key"],
                        "source": row["source"],
                        "category": row["category"],
                        "node_or_owner": row["node_or_owner"],
                        "title": row["title"],
                        "rel_path": row["rel_path"],
                        "score": bm25_score,
                        "bm25_score": bm25_score,
                        "rrf_score": rrf_score,
                        "snippet": row["snippet"] or "",
                    }
                )

        if search_chats and source is None and owner is None:
            chat_sql = """
                WITH matched AS (
                    SELECT
                        m.id AS message_id,
                        m.conv_id,
                        m.seq,
                        m.role,
                        m.tool_names,
                        bm25(messages_fts) AS score
                    FROM messages_fts
                    JOIN messages m ON m.id = messages_fts.rowid
                    WHERE messages_fts MATCH ?
                ),
                ranked AS (
                    SELECT
                        *,
                        ROW_NUMBER() OVER (
                            PARTITION BY conv_id
                            ORDER BY score ASC, seq ASC, message_id ASC
                        ) AS rn
                    FROM matched
                )
                SELECT
                    r.message_id,
                    r.conv_id,
                    r.seq,
                    r.role,
                    r.tool_names,
                    c.project_slug,
                    c.chat_uuid,
                    c.is_subagent,
                    c.first_user_preview,
                    r.score
                FROM ranked r
                JOIN conversations c ON c.conv_id = r.conv_id
                WHERE r.rn = 1
                ORDER BY r.score ASC, r.conv_id ASC
                LIMIT ?
            """
            chat_rows, chat_match_expr = _run_fts_query(
                conn, chat_sql, query, (int(limit),), v1_col_scope=chat_v1_scope
            )
            for rank, row in enumerate(chat_rows, start=1):
                bm25_score = float(row["score"])
                rrf_score = 1.0 / (RRF_K + rank)
                snippet = _fetch_message_snippet(
                    conn, chat_match_expr, int(row["message_id"])
                )
                results.append(
                    {
                        "kind": "chat",
                        "key": row["conv_id"],
                        "conv_id": row["conv_id"],
                        "project_slug": row["project_slug"],
                        "chat_uuid": row["chat_uuid"],
                        "is_subagent": bool(row["is_subagent"]),
                        "seq": int(row["seq"]),
                        "role": row["role"],
                        "tool_names": row["tool_names"],
                        "preview": row["first_user_preview"] or "",
                        "score": bm25_score,
                        "bm25_score": bm25_score,
                        "rrf_score": rrf_score,
                        "snippet": snippet,
                    }
                )

        results.sort(
            key=lambda item: (
                -item["rrf_score"],
                0 if item["kind"] == "doc" else 1,
                item["bm25_score"],
                item["key"],
            )
        )
        return results[:limit]
    finally:
        conn.close()


def format_search_results(results: Sequence[Mapping[str, Any]]) -> str:
    if not results:
        return "No matches found."
    lines: List[str] = []
    for idx, item in enumerate(results, start=1):
        snippet = " ".join(str(item.get("snippet") or "").split())
        if item["kind"] == "doc":
            owner_part = f" owner={item['node_or_owner']}" if item.get("node_or_owner") else ""
            lines.append(
                f"{idx}. [doc:{item['source']}/{item['category']}{owner_part}] {item['key']} — {item['title']}"
            )
            if snippet:
                lines.append(f"   {snippet}")
        else:
            sub = " (subagent)" if item.get("is_subagent") else ""
            lines.append(
                f"{idx}. [chat:{item['role']}#{item['seq']}{sub}] {item['conv_id']}"
            )
            if snippet:
                lines.append(f"   {snippet}")
    return "\n".join(lines)


# --- Show -------------------------------------------------------------------------------


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def show(
    target: str,
    *,
    db_path: Optional[Union[Path, str]] = None,
    limit: Optional[int] = None,
    show_all: bool = False,
) -> Dict[str, Any]:
    """Fetch a document (by exact doc_key or unique suffix) or conversation (by conv_id or chat_uuid prefix).

    Conversations default to `DEFAULT_SHOW_MESSAGES_LIMIT` (200) messages unless `limit`
    or `show_all=True` is passed. Documents are untruncated unless `limit` is explicitly set.
    """
    if limit is not None and limit <= 0:
        raise MemoryDBError("--limit must be positive")
    if show_all and limit is not None:
        raise MemoryDBError("--limit and --all cannot be combined")
    key = target.strip()
    if not key:
        raise MemoryDBError("empty target key")

    chat_limit = None if show_all else (limit if limit is not None else DEFAULT_SHOW_MESSAGES_LIMIT)

    conn = connect(db_path, readonly=True)
    try:
        doc = conn.execute("SELECT * FROM documents WHERE doc_key = ?", (key,)).fetchone()
        if doc is not None:
            return _doc_payload(doc, limit=limit)

        conv = conn.execute("SELECT * FROM conversations WHERE conv_id = ?", (key,)).fetchone()
        if conv is not None:
            return _conv_payload(conn, conv, limit=chat_limit)

        exact_uuid_rows = conn.execute(
            "SELECT * FROM conversations WHERE chat_uuid = ? ORDER BY conv_id ASC",
            (key,),
        ).fetchall()
        if len(exact_uuid_rows) == 1:
            return _conv_payload(conn, exact_uuid_rows[0], limit=chat_limit)
        if len(exact_uuid_rows) > 1:
            candidates = ", ".join(r["conv_id"] for r in exact_uuid_rows[:10])
            raise MemoryDBError(f"ambiguous chat_uuid {key!r}; matches: {candidates}")

        esc = _escape_like(key.lstrip("/"))
        doc_matches = conn.execute(
            "SELECT * FROM documents WHERE doc_key LIKE ? ESCAPE '\\' ORDER BY doc_key ASC",
            (f"%/{esc}",),
        ).fetchall()
        if len(doc_matches) == 1:
            return _doc_payload(doc_matches[0], limit=limit)
        if len(doc_matches) > 1:
            candidates = ", ".join(r["doc_key"] for r in doc_matches[:10])
            raise MemoryDBError(f"ambiguous document suffix {key!r}; matches: {candidates}")

        conv_matches = conn.execute(
            "SELECT * FROM conversations WHERE chat_uuid LIKE ? ESCAPE '\\' ORDER BY conv_id ASC",
            (f"{esc}%",),
        ).fetchall()
        if len(conv_matches) > 1:
            non_comp = [r for r in conv_matches if "/compaction/" not in str(r["conv_id"])]
            if len(non_comp) == 1:
                conv_matches = non_comp
        if len(conv_matches) == 1:
            return _conv_payload(conn, conv_matches[0], limit=chat_limit)
        if len(conv_matches) > 1:
            candidates = ", ".join(r["conv_id"] for r in conv_matches[:10])
            raise MemoryDBError(f"ambiguous conversation prefix {key!r}; matches: {candidates}")

        raise MemoryDBError(f"no document or conversation matched {key!r}")
    finally:
        conn.close()


def _doc_payload(row: sqlite3.Row, *, limit: Optional[int]) -> Dict[str, Any]:
    content = str(row["content"])
    truncated = False
    if limit is not None:
        lines = content.splitlines()
        if len(lines) > limit:
            content = "\n".join(lines[:limit])
            truncated = True
    return {
        "kind": "doc",
        "doc_key": row["doc_key"],
        "source": row["source"],
        "category": row["category"],
        "node_or_owner": row["node_or_owner"],
        "rel_path": row["rel_path"],
        "abs_path": row["abs_path"],
        "title": row["title"],
        "sha256": row["sha256"],
        "size_bytes": int(row["size_bytes"]),
        "synced_at": row["synced_at"],
        "content": content,
        "truncated": truncated,
    }


def _conv_payload(conn: sqlite3.Connection, row: sqlite3.Row, *, limit: Optional[int]) -> Dict[str, Any]:
    sql = "SELECT seq, role, text, tool_names FROM messages WHERE conv_id = ? ORDER BY seq ASC"
    params: List[Any] = [row["conv_id"]]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    msgs = [
        {
            "seq": int(m["seq"]),
            "role": m["role"],
            "text": m["text"],
            "tool_names": m["tool_names"],
        }
        for m in conn.execute(sql, params).fetchall()
    ]
    return {
        "kind": "chat",
        "conv_id": row["conv_id"],
        "project_slug": row["project_slug"],
        "chat_uuid": row["chat_uuid"],
        "parent_uuid": row["parent_uuid"],
        "is_subagent": bool(row["is_subagent"]),
        "abs_path": row["abs_path"],
        "first_user_preview": row["first_user_preview"],
        "turn_count": int(row["turn_count"]),
        "user_turn_count": int(row["user_turn_count"]),
        "assistant_turn_count": int(row["assistant_turn_count"]),
        "last_status": row["last_status"],
        "synced_at": row["synced_at"],
        "messages": msgs,
        "truncated": limit is not None and int(row["turn_count"]) > len(msgs),
    }


def format_show(payload: Mapping[str, Any]) -> str:
    if payload["kind"] == "doc":
        header = [
            f"doc_key:  {payload['doc_key']}",
            f"source:   {payload['source']} ({payload['category']})",
        ]
        if payload.get("node_or_owner"):
            header.append(f"owner:    {payload['node_or_owner']}")
        header.append(f"title:    {payload['title']}")
        header.append(f"synced:   {payload['synced_at']}")
        header.append("---")
        body = str(payload["content"])
        if payload.get("truncated"):
            body += "\n... (truncated)"
        return "\n".join(header) + "\n" + body

    header = [
        f"conv_id:  {payload['conv_id']}",
        f"project:  {payload['project_slug']}",
        f"uuid:     {payload['chat_uuid']}",
        f"turns:    {payload['turn_count']} (user={payload['user_turn_count']}, assistant={payload['assistant_turn_count']})",
    ]
    if payload.get("parent_uuid"):
        header.append(f"parent:   {payload['parent_uuid']}")
    if payload.get("last_status"):
        header.append(f"status:   {payload['last_status']}")
    header.append("---")
    parts = ["\n".join(header)]
    for msg in payload.get("messages") or []:
        tools = f" [tools: {msg['tool_names']}]" if msg.get("tool_names") else ""
        parts.append(f"## [{msg['seq']}] {msg['role']}{tools}\n{msg['text']}")
    if payload.get("truncated"):
        shown = len(payload.get("messages") or [])
        total = int(payload.get("turn_count") or shown)
        parts.append(
            f"... truncated (showing {shown} of {total} messages; pass --limit N or --all)"
        )
    return "\n\n".join(parts)


# --- Export -----------------------------------------------------------------------------


def _safe_export_target(dest_root: Path, *parts: str) -> Path:
    """Validate relative path segments strictly against traversal or absolute escapes."""
    if not parts:
        raise MemoryDBError("refusing empty export path")
    rel_segments: List[str] = []
    for raw in parts:
        if not raw or "\x00" in raw or "\\" in raw:
            raise MemoryDBError(f"unsafe export path component: {raw!r}")
        if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
            raise MemoryDBError(f"refusing absolute export path: {raw!r}")
        for seg in raw.split("/"):
            if seg in ("", ".", ".."):
                raise MemoryDBError(f"refusing unsafe export path traversal: {raw!r}")
            rel_segments.append(seg)
    target = (dest_root.joinpath(*rel_segments)).resolve()
    resolved_root = dest_root.resolve()
    if target == resolved_root or not target.is_relative_to(resolved_root):
        raise MemoryDBError(f"export path escapes destination root: {'/'.join(parts)!r}")
    return target


_SIMPLE_CHAT_STEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_UNSAFE_CHAT_CHAR_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _safe_chat_filename(conv_id: str, project_slug: str) -> str:
    tail = conv_id
    for prefix in (f"claude/{project_slug}/", f"cursor/{project_slug}/", f"{project_slug}/"):
        if conv_id.startswith(prefix):
            tail = conv_id[len(prefix) :]
            break
    if _SIMPLE_CHAT_STEM_RE.fullmatch(tail) and "--" not in tail and ".." not in tail:
        return f"{tail}.md"
    cleaned = _UNSAFE_CHAT_CHAR_RE.sub("_", tail.replace("/", "--")).strip("_-")[:80] or "chat"
    digest = hashlib.sha256(conv_id.encode("utf-8")).hexdigest()[:8]
    return f"{cleaned}--{digest}.md"


def _infer_source_root(abs_path: Path, rel_path: str) -> Optional[Path]:
    """Recover the synced source root directory when `abs_path` ends with `rel_path`."""
    rel_parts = Path(rel_path).parts
    if not rel_parts or len(abs_path.parts) <= len(rel_parts):
        return None
    if abs_path.parts[-len(rel_parts) :] != rel_parts:
        return None
    root = abs_path
    for _ in rel_parts:
        root = root.parent
    return root


def _check_not_protected(
    target: Path,
    protected_files: Set[Path],
    protected_roots: Set[Path],
) -> None:
    if target in protected_files:
        raise MemoryDBError(f"refusing to export over live source file: {target}")
    for root in protected_roots:
        if target == root or target.is_relative_to(root):
            raise MemoryDBError(f"refusing to export into live source directory {root}: {target}")


def export_memory(
    dest_dir: Union[Path, str],
    *,
    db_path: Optional[Union[Path, str]] = None,
    include_chats: bool = False,
    force: bool = False,
    extra_protected_roots: Optional[Sequence[Path]] = None,
) -> Dict[str, Any]:
    """Losslessly export stored documents (and optionally readable chat markdown) to `dest_dir`."""
    dest_root = Path(dest_dir).expanduser().absolute()
    if dest_root.exists():
        if not dest_root.is_dir():
            raise MemoryDBError(f"export destination exists and is not a directory: {dest_root}")
        if not force and any(dest_root.iterdir()):
            raise MemoryDBError(
                f"export destination is not empty: {dest_root} (pass --force to overwrite)"
            )

    conn = connect(db_path, readonly=True)

    docs_exported = 0
    chats_exported = 0
    bytes_written = 0

    try:
        protected_roots: Set[Path] = {
            default_memory_dir().resolve(),
            default_data_dir().resolve(),
            *(r.resolve() for r in default_rules_dirs()),
            *(Path(r).expanduser().resolve() for r in (extra_protected_roots or ())),
        }
        protected_files: Set[Path] = set()

        dest_resolved = dest_root.resolve()
        for root in protected_roots:
            if dest_resolved == root or dest_resolved.is_relative_to(root):
                raise MemoryDBError(
                    f"refusing to export into live source directory {root}: {dest_resolved}"
                )

        doc_rows = conn.execute(
            "SELECT source, rel_path, abs_path, content FROM documents ORDER BY doc_key ASC"
        ).fetchall()
        planned_docs: List[Tuple[Path, bytes]] = []
        for row in doc_rows:
            source = str(row["source"])
            rel_path = str(row["rel_path"])
            raw_abs = str(row["abs_path"] or "")
            if raw_abs:
                resolved_abs = Path(raw_abs).expanduser().resolve()
                protected_files.add(resolved_abs)
                inferred = _infer_source_root(resolved_abs, rel_path)
                if inferred is not None:
                    protected_roots.add(inferred)
            target = _safe_export_target(dest_root, source, rel_path)
            planned_docs.append((target, str(row["content"]).encode("utf-8")))

        planned_chats: List[Tuple[Path, bytes]] = []
        if include_chats:
            convs = conn.execute(
                "SELECT * FROM conversations ORDER BY project_slug ASC, conv_id ASC"
            ).fetchall()
            for conv in convs:
                raw_abs = str(conv["abs_path"] or "")
                if raw_abs:
                    protected_files.add(Path(raw_abs).expanduser().resolve())
                project_slug = str(conv["project_slug"])
                conv_id = str(conv["conv_id"])
                filename = _safe_chat_filename(conv_id, project_slug)
                target = _safe_export_target(dest_root, "chats", project_slug, filename)
                payload = _conv_payload(conn, conv, limit=None)
                rendered = format_show(payload) + "\n"
                planned_chats.append((target, rendered.encode("utf-8")))

        for root in protected_roots:
            if dest_resolved == root or dest_resolved.is_relative_to(root):
                raise MemoryDBError(
                    f"refusing to export into live source directory {root}: {dest_resolved}"
                )
        for target, _ in planned_docs:
            _check_not_protected(target, protected_files, protected_roots)
        for target, _ in planned_chats:
            _check_not_protected(target, protected_files, protected_roots)

        dest_root.mkdir(parents=True, exist_ok=True)
        for target, data in planned_docs:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            docs_exported += 1
            bytes_written += len(data)

        for target, data in planned_chats:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            chats_exported += 1
            bytes_written += len(data)

        return {
            "dest_dir": str(dest_root),
            "docs_exported": docs_exported,
            "chats_exported": chats_exported,
            "bytes_written": bytes_written,
        }
    finally:
        conn.close()


# --- Snapshot ---------------------------------------------------------------------------


def snapshot(
    dest_db: Union[Path, str],
    *,
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Create an atomic, single-file, DELETE-mode, VACUUMed portable snapshot of memory.db."""
    src_path = _resolve_db_path(db_path)
    dst_path = Path(dest_db).expanduser().absolute()
    if not src_path.is_file():
        raise MemoryDBError(f"source memory database does not exist: {src_path}")
    if dst_path.resolve() == src_path.resolve():
        raise MemoryDBError("snapshot destination must differ from source database")

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dst_path.parent),
        prefix=".memory-snapshot-",
        suffix=".db",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    src_conn: Optional[sqlite3.Connection] = None
    dst_conn: Optional[sqlite3.Connection] = None
    try:
        src_conn = connect(src_path, readonly=True)
        dst_conn = sqlite3.connect(str(tmp_path), timeout=DEFAULT_BUSY_TIMEOUT_MS / 1000.0)
        src_conn.backup(dst_conn)
        src_conn.close()
        src_conn = None

        dst_conn.execute("PRAGMA journal_mode = DELETE;")
        dst_conn.execute("VACUUM;")
        integrity_rows = [str(r[0]) for r in dst_conn.execute("PRAGMA integrity_check;").fetchall()]
        if integrity_rows != ["ok"]:
            raise MemoryDBError(f"snapshot integrity check failed: {'; '.join(integrity_rows)}")
        dst_conn.execute("INSERT INTO documents_fts(documents_fts) VALUES('integrity-check');")
        dst_conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check');")
        journal_mode = str(dst_conn.execute("PRAGMA journal_mode;").fetchone()[0])
        docs_count = int(dst_conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        convs_count = int(dst_conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0])
        msgs_count = int(dst_conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
        dst_conn.close()
        dst_conn = None

        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(f"{tmp_path}{suffix}")
            if sidecar.exists():
                sidecar.unlink()

        os.chmod(tmp_path, 0o644)
        with tmp_path.open("rb") as handle:
            os.fsync(handle.fileno())

        os.replace(tmp_path, dst_path)
        try:
            dir_fd = os.open(str(dst_path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
        for suffix in ("-wal", "-shm", "-journal"):
            stale = Path(f"{dst_path}{suffix}")
            if stale.exists():
                stale.unlink()

        return {
            "src_db": str(src_path),
            "dest_db": str(dst_path),
            "size_bytes": dst_path.stat().st_size,
            "journal_mode": journal_mode,
            "integrity": "ok",
            "documents": docs_count,
            "conversations": convs_count,
            "messages": msgs_count,
        }
    except Exception:
        if src_conn is not None:
            src_conn.close()
        if dst_conn is not None:
            dst_conn.close()
        for candidate in (tmp_path, Path(f"{tmp_path}-wal"), Path(f"{tmp_path}-shm"), Path(f"{tmp_path}-journal")):
            if candidate.exists():
                try:
                    candidate.unlink()
                except OSError:
                    pass
        raise


# --- CLI --------------------------------------------------------------------------------


def add_memory_subcommands(subparsers: argparse._SubParsersAction) -> None:
    """Register `sync`, `status`, `search`, `show`, `export`, and `snapshot` subcommands."""
    p_sync = subparsers.add_parser(
        "sync", help="incrementally ingest memory nodes, swarm docs, rules, and Claude Code/Cursor chats"
    )
    p_sync.add_argument("--db", help="explicit path to memory.db (default <data_dir>/memory.db)")
    p_sync.add_argument("--memory-dir", help="override memory repo directory (default ~/tstack-memory)")
    p_sync.add_argument("--data-dir", help="override swarm data directory (default $SWARM_DIR or ~/tstack-data)")
    p_sync.add_argument("--rules-dir", action="append", help="override rules directory (may be repeated)")
    p_sync.add_argument("--claude-dir", help="override Claude Code projects dir (default ~/.claude/projects)")
    p_sync.add_argument("--cursor-dir", help="override Cursor projects dir (default ~/.cursor/projects)")
    p_sync.add_argument("--no-transcripts", action="store_true", help="skip agent conversation transcripts")
    p_sync.add_argument("--full", action="store_true", help="re-read and re-hash all files regardless of mtime/size")
    p_sync.add_argument("--prune", action="store_true", help="delete DB rows for files missing on disk")
    p_sync.add_argument("--json", action="store_true", help="print sync summary as JSON")

    p_status = subparsers.add_parser("status", help="show memory.db path, integrity, journal mode, and counts")
    p_status.add_argument("--db", help="explicit path to memory.db")
    p_status.add_argument("--json", action="store_true", help="print status as JSON")

    p_search = subparsers.add_parser("search", help="BM25 full-text search across docs and chats")
    p_search.add_argument("query", help="search query (FTS5 syntax or plain text)")
    p_search.add_argument("--scope", choices=("all", "docs", "chats"), default="all",
                          help="search scope (default: all)")
    p_search.add_argument("--source", choices=("memory", "swarm", "rules"), help="filter documents by source")
    p_search.add_argument("--owner", help="filter documents by node_or_owner")
    p_search.add_argument("--limit", type=int, default=DEFAULT_SEARCH_LIMIT, help="maximum results (default: 20)")
    p_search.add_argument("--db", help="explicit path to memory.db")
    p_search.add_argument("--json", action="store_true", help="print results as JSON")

    p_show = subparsers.add_parser("show", help="display a document by key/suffix or chat by conv_id/uuid prefix")
    p_show.add_argument("target", metavar="key_or_conv_id", help="doc_key, unique suffix, conv_id, or chat_uuid prefix")
    p_show.add_argument("--db", help="explicit path to memory.db")
    p_show.add_argument(
        "--limit",
        type=int,
        help=f"limit lines (docs) or messages (chats; default: {DEFAULT_SHOW_MESSAGES_LIMIT})",
    )
    p_show.add_argument(
        "--all",
        action="store_true",
        dest="show_all",
        help="show all messages in a conversation (overrides default message limit)",
    )

    p_export = subparsers.add_parser("export", help="losslessly export documents (and optionally chats) to a folder")
    p_export.add_argument("dest_dir", help="destination directory")
    p_export.add_argument("--db", help="explicit path to memory.db")
    p_export.add_argument("--include-chats", action="store_true", help="also export readable chat markdown files")
    p_export.add_argument("--force", action="store_true", help="allow exporting into a non-empty destination directory")
    p_export.add_argument("--json", action="store_true", help="print export summary as JSON")

    p_snap = subparsers.add_parser("snapshot", help="create an atomic single-file portable SQLite snapshot")
    p_snap.add_argument("dest_db", help="destination SQLite snapshot path")
    p_snap.add_argument("--db", help="explicit path to source memory.db")
    p_snap.add_argument("--json", action="store_true", help="print snapshot summary as JSON")


def dispatch_cli(
    args: argparse.Namespace,
    *,
    default_db: Optional[Union[Path, str]] = None,
    default_memory: Optional[Union[Path, str]] = None,
    default_data: Optional[Union[Path, str]] = None,
    default_rules: Optional[Sequence[Union[Path, str]]] = None,
    default_claude: Optional[Union[Path, str]] = None,
    default_cursor: Optional[Union[Path, str]] = None,
) -> int:
    """Execute a parsed memory_db subcommand; raises MemoryDBError / sqlite3.Error on failure."""
    cmd = getattr(args, "action", None) or getattr(args, "memory_command", None) or getattr(args, "command", None)
    db_arg = args.db if getattr(args, "db", None) else default_db

    if cmd == "sync":
        mem_arg = args.memory_dir if getattr(args, "memory_dir", None) else default_memory
        data_arg = args.data_dir if getattr(args, "data_dir", None) else default_data
        rules_arg = args.rules_dir if getattr(args, "rules_dir", None) else default_rules
        claude_arg = args.claude_dir if getattr(args, "claude_dir", None) else default_claude
        cursor_arg = args.cursor_dir if getattr(args, "cursor_dir", None) else default_cursor
        summary = sync(
            db_path=db_arg,
            memory_dir=mem_arg,
            data_dir=data_arg,
            rules_dirs=rules_arg,
            claude_dir=claude_arg,
            cursor_dir=cursor_arg,
            include_transcripts=not args.no_transcripts,
            full=args.full,
            prune=args.prune,
        )
        if args.json:
            print(json.dumps(summary, indent=2))
        else:
            print(
                f"Synced memory.db ({summary['db_path']}): "
                f"docs +{summary['docs_added']}/~{summary['docs_updated']}/={summary['docs_skipped']}"
                f" (pruned {summary['docs_pruned']}, total {summary['docs_total']}); "
                f"chats +{summary['conversations_added']}/~{summary['conversations_updated']}/={summary['conversations_skipped']}"
                f" (pruned {summary['conversations_pruned']}, total {summary['conversations_total']}, "
                f"{summary['messages_total']} messages) in {summary['duration_sec']}s"
            )
            if summary["errors"]:
                print(f"Errors ({len(summary['errors'])}): {summary['errors'][0]}", file=sys.stderr)
        return 0

    if cmd == "status":
        info = get_status(db_path=db_arg)
        if args.json:
            print(json.dumps(info, indent=2))
        else:
            print(format_status(info))
        return 0

    if cmd == "search":
        results = search(
            args.query,
            db_path=db_arg,
            scope=args.scope,
            source=args.source,
            owner=args.owner,
            limit=args.limit,
        )
        if args.json:
            print(json.dumps(results, indent=2))
        else:
            print(format_search_results(results))
        return 0

    if cmd == "show":
        payload = show(
            args.target,
            db_path=db_arg,
            limit=args.limit,
            show_all=bool(getattr(args, "show_all", False)),
        )
        print(format_show(payload))
        return 0

    if cmd == "export":
        extra_roots: List[Path] = []
        for item in (default_memory, default_data):
            if item is not None:
                extra_roots.append(Path(item).expanduser())
        for item in (default_rules or ()):
            extra_roots.append(Path(item).expanduser())
        summary = export_memory(
            args.dest_dir,
            db_path=db_arg,
            include_chats=args.include_chats,
            force=args.force,
            extra_protected_roots=extra_roots,
        )
        if args.json:
            print(json.dumps(summary, indent=2))
        else:
            print(
                f"Exported {summary['docs_exported']} docs and {summary['chats_exported']} chats "
                f"({summary['bytes_written']:,} bytes) to {summary['dest_dir']}"
            )
        return 0

    if cmd == "snapshot":
        summary = snapshot(args.dest_db, db_path=db_arg)
        if args.json:
            print(json.dumps(summary, indent=2))
        else:
            print(
                f"Snapshot written to {summary['dest_db']} "
                f"({summary['size_bytes']:,} bytes, journal_mode={summary['journal_mode']}, "
                f"integrity={summary['integrity']}, {summary['documents']} docs, "
                f"{summary['conversations']} chats, {summary['messages']} messages)"
            )
        return 0

    raise MemoryDBError(f"unknown memory subcommand: {cmd!r}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memory_db.py",
        description="Portable SQLite + FTS5 memory database for memory nodes, swarm docs, rules, and agent chats.",
    )
    subparsers = parser.add_subparsers(dest="memory_command")
    subparsers.required = True
    add_memory_subcommands(subparsers)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return dispatch_cli(args)
    except (MemoryDBError, sqlite3.Error, OSError) as error:
        print(f"memory_db: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
