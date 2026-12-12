"""Unified SQLite WAL mirror and event store for the swarm (`<data_dir>/swarm.db`).

    swarm db sync [--db PATH] [--json]
    swarm db status [--db PATH] [--json]
    swarm db events [--limit N] [--kind K] [--db PATH] [--json]
    swarm db seen [TASK_ID ...] [--all] [--hours H] [--db PATH] [--json]
    swarm sql "<SELECT ...>" [--db PATH] [--json] [--timeout S] [--limit N]

Stdlib only (Python 3.9+). Mirrors flat files (`tasks/*/task.md`, `needs-you/*.md`,
`reservations/gpu-*.json`, `friction.jsonl`) idempotently without breaking flat-file workflows.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

from . import config, gpu, tasks
from .util import SwarmError, now_stamp

SCHEMA_VERSION = 1
DEFAULT_BUSY_TIMEOUT_MS = 5000

TABLES: Tuple[str, ...] = (
    "kv_meta",
    "tasks",
    "task_seen",
    "gpu_leases",
    "port_leases",
    "needs_you",
    "friction",
    "events",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS kv_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    owner TEXT NOT NULL,
    created_at TEXT,
    updated_at TEXT,
    waiting_since TEXT,
    source TEXT,
    gpus TEXT,
    ports TEXT,
    verdict TEXT,
    task_path TEXT
);

CREATE TABLE IF NOT EXISTS task_seen (
    task_id TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gpu_leases (
    gpu_id INTEGER PRIMARY KEY,
    task_id TEXT,
    owner TEXT,
    pid INTEGER,
    host TEXT,
    reserved_at TEXT,
    updated_at TEXT,
    note TEXT
);

CREATE TABLE IF NOT EXISTS port_leases (
    port INTEGER PRIMARY KEY,
    service TEXT NOT NULL,
    owner TEXT,
    task_id TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS needs_you (
    manager TEXT NOT NULL,
    item_index INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT,
    url TEXT,
    has_media INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT,
    PRIMARY KEY (manager, item_index)
);

CREATE TABLE IF NOT EXISTS friction (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    unique_hash TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    actor TEXT,
    target TEXT,
    summary TEXT NOT NULL,
    details_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_owner ON tasks(owner);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind);
CREATE INDEX IF NOT EXISTS idx_friction_ts ON friction(ts);
"""

# --- Needs-You markdown parsing regexes -------------------------------------------------

_FENCE_RE = re.compile(r"^(\s*)(```|~~~)(.*)$")
_ITEM_START_RE = re.compile(r"^(?:#{2,4}\s+)?(\d+)\.\s+(.*)$")
_SETTLED_HEADING_RE = re.compile(
    r"^#{2,6}\s+(?:settled|answered|dropped|closed|resolved)\b",
    re.IGNORECASE,
)
_SETTLED_PARAGRAPH_RE = re.compile(
    r"^(?:settled|answered|dropped)\b(?:[\s:\d(]|$)",
    re.IGNORECASE,
)
_STILL_OPEN_RE = re.compile(
    r"^(?:#{2,6}\s+)?still\s+open\b",
    re.IGNORECASE,
)
_CLOSED_PHRASE_RE = re.compile(
    r"^(?:"
    r"nothing\s+needs\s+you(?:\s+right\s+now)?"
    r"|nothing\s+(?:currently\s+)?waiting\s+on\s+you(?:\s+right\s+now)?"
    r"|no\s+open\s+(?:decisions?|items?)(?:\s+(?:currently\s+)?waiting\s+on\s+you)?(?:\s+right\s+now)?"
    r"|no\s+(?:decisions?|items?)\s+(?:currently\s+)?waiting\s+on\s+you(?:\s+right\s+now)?"
    r"|nothing\s+open"
    r"|all\s+clear"
    r"|\(?empty(?:\)|\b)"
    r"|none"
    r")\s*(?:[.!(:\u2014\u2013-]|$)",
    re.IGNORECASE,
)
_AGE_RE = re.compile(
    r"\(([^()]*(?:\bopen\s+since\b|\badded\b)[^()]*)\)",
    re.IGNORECASE,
)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)\x00]+\)")
_LOCAL_MEDIA_RE = re.compile(
    r"(?:~/|\.\./|\./|/(?:[A-Za-z0-9._-]+/)+)[A-Za-z0-9._/\-]+\.(?:png|jpg|jpeg|webp|gif|svg|mp4|webm)\b",
    re.IGNORECASE,
)
_HTTP_URL_RE = re.compile(r"https?://[^\s<>)\]`\"'\x00]+")
_VISUAL_URL_RE = re.compile(
    r"https?://(?:\S+\.(?:png|jpg|jpeg|webp|gif|svg|mp4|webm)\b|\S+/(?:compare|media|m/)\S*)",
    re.IGNORECASE,
)


def swarm_root(root_dir: Optional[Union[Path, str]] = None) -> Path:
    """Return the swarm data root: explicit root_dir, else config.data_dir()."""
    if root_dir is not None:
        return Path(root_dir).expanduser().absolute()
    return config.data_dir(config.load(required=False)).absolute()


def db_path(
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
) -> Path:
    """Return the SQLite database path."""
    if db_file is not None:
        return Path(db_file).expanduser().absolute()
    return swarm_root(root_dir) / "swarm.db"


def _schema_is_current(conn: sqlite3.Connection) -> bool:
    """Return True if all expected tables exist and `kv_meta.schema_version` matches."""
    try:
        row = conn.execute("SELECT value FROM kv_meta WHERE key = 'schema_version'").fetchone()
    except sqlite3.OperationalError:
        return False
    if row is None or str(row[0]) != str(SCHEMA_VERSION):
        return False
    existing = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    return all(table in existing for table in TABLES)


def connect(
    root_dir: Optional[Union[Path, str]] = None,
    *,
    db_file: Optional[Union[Path, str]] = None,
    busy_timeout_ms: Optional[int] = None,
) -> sqlite3.Connection:
    """Open `swarm.db` with WAL, NORMAL sync, busy_timeout=5000, foreign_keys=ON, and schema ensured.

    When the database already uses WAL and has the current schema version, no write statements
    are executed during connect so WAL readers never block behind writers.
    """
    timeout_ms = DEFAULT_BUSY_TIMEOUT_MS if busy_timeout_ms is None else int(busy_timeout_ms)
    path = db_path(root_dir, db_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.exists()
    conn = sqlite3.connect(str(path), timeout=max(timeout_ms / 1000.0, 0.05))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout={timeout_ms};")
        mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
        if not mode_row or str(mode_row[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        if not _schema_is_current(conn):
            ensure_schema(conn)
        if not existed and path.exists():
            try:
                os.chmod(path, 0o644)
            except OSError:
                pass
    except BaseException:
        conn.close()
        raise
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create all tables and indexes if absent and record `schema_version` in `kv_meta`."""
    conn.executescript(SCHEMA_SQL)
    row = conn.execute("SELECT value FROM kv_meta WHERE key = 'schema_version'").fetchone()
    if row is None or str(row[0]) != str(SCHEMA_VERSION):
        conn.execute(
            """
            INSERT INTO kv_meta(key, value, updated_at)
            VALUES ('schema_version', ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            WHERE kv_meta.value != excluded.value
            """,
            (str(SCHEMA_VERSION), now_stamp()),
        )
        conn.commit()


# --- Friction helpers -------------------------------------------------------------------


def friction_hash(ts: str, source: str, kind: str, message: str) -> str:
    """Return a deterministic SHA-256 hash for deduplicating friction entries."""
    payload = f"{ts}\0{source}\0{kind}\0{message}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


# --- Needs-You markdown parsing ---------------------------------------------------------


def _strip_outer_emphasis(line: str) -> str:
    s = line.strip()
    for delim in ("**", "__", "*", "_"):
        if len(s) > 2 * len(delim) and s.startswith(delim) and s.endswith(delim):
            inner = s[len(delim) : -len(delim)]
            if delim not in inner and inner.strip():
                return inner.strip()
    return s


def _split_trailing_settled(lines: List[str]) -> Tuple[List[str], List[str]]:
    in_fence = False
    fence_char = ""
    for idx, line in enumerate(lines):
        fm = _FENCE_RE.match(line)
        if fm:
            if not in_fence:
                in_fence = True
                fence_char = fm.group(2)
            elif fm.group(2) == fence_char and not fm.group(3).strip():
                in_fence = False
            continue
        if in_fence:
            continue
        if _SETTLED_HEADING_RE.match(line) or _SETTLED_PARAGRAPH_RE.match(line):
            return lines[:idx], lines[idx:]
    return lines, []


def _split_active_and_settled(body_lines: List[str]) -> Tuple[List[str], List[str]]:
    first_idx = 0
    while first_idx < len(body_lines) and not body_lines[first_idx].strip():
        first_idx += 1
    if first_idx >= len(body_lines):
        return [], []

    if _SETTLED_PARAGRAPH_RE.match(body_lines[first_idx]) or _SETTLED_HEADING_RE.match(
        body_lines[first_idx]
    ):
        in_fence = False
        fence_char = ""
        for idx in range(first_idx + 1, len(body_lines)):
            line = body_lines[idx]
            fm = _FENCE_RE.match(line)
            if fm:
                if not in_fence:
                    in_fence = True
                    fence_char = fm.group(2)
                elif fm.group(2) == fence_char and not fm.group(3).strip():
                    in_fence = False
                continue
            if not in_fence and _STILL_OPEN_RE.match(line):
                settled_prefix = body_lines[first_idx:idx]
                rest_active, rest_settled = _split_trailing_settled(body_lines[idx:])
                combined_settled = settled_prefix + (["", *rest_settled] if rest_settled else [])
                return rest_active, combined_settled
        return [], body_lines[first_idx:]

    return _split_trailing_settled(body_lines[first_idx:])


def _has_numbered_items(lines: List[str]) -> bool:
    in_fence = False
    fence_char = ""
    for line in lines:
        fm = _FENCE_RE.match(line)
        if fm:
            if not in_fence:
                in_fence = True
                fence_char = fm.group(2)
            elif fm.group(2) == fence_char and not fm.group(3).strip():
                in_fence = False
            continue
        if not in_fence and _ITEM_START_RE.match(line):
            return True
    return False


def _clean_item_title(first_line: str) -> Tuple[str, Optional[str]]:
    line = first_line.strip()
    bold_lead = re.match(
        r"^\*\*(.+?)\*\*(?:\s*\(([^()]+)\))?(?:\s*[.:]\s+(.+))?$",
        line,
    )
    if bold_lead and bold_lead.group(3):
        title = bold_lead.group(1).strip()
        paren = bold_lead.group(2)
        trailing = bold_lead.group(3).strip()
        if paren and not re.search(r"\b(?:open\s+since|added)\b", paren, re.IGNORECASE):
            title = f"{title} ({paren.strip()})"
        return title, trailing

    age_match = _AGE_RE.search(line)
    if age_match:
        line = (line[: age_match.start()] + line[age_match.end() :]).strip()
        line = re.sub(r"\s{2,}", " ", line).strip()

    if line.startswith("**") and line.endswith("**") and line.count("**") == 2:
        line = line[2:-2].strip()
    elif line.startswith("__") and line.endswith("__") and line.count("__") == 2:
        line = line[2:-2].strip()
    return line, None


def _strip_trailing_url_punct(url: str) -> str:
    cleaned = url
    while cleaned and cleaned[-1] in ".,;:!?'\"":
        cleaned = cleaned[:-1]
    while cleaned.endswith(")") and cleaned.count("(") < cleaned.count(")"):
        cleaned = cleaned[:-1]
    return cleaned


def _extract_item_url_and_media(raw_markdown: str, manager: str) -> Tuple[Optional[str], int]:
    """Return `(primary_url, has_media)` for one needs-you item."""
    url_match = _HTTP_URL_RE.search(raw_markdown)
    primary_url = _strip_trailing_url_punct(url_match.group(0)) if url_match else None

    has_media = bool(
        _MD_IMAGE_RE.search(raw_markdown)
        or _LOCAL_MEDIA_RE.search(raw_markdown)
        or _VISUAL_URL_RE.search(raw_markdown)
        or "```" in raw_markdown
        or "~~~" in raw_markdown
    )
    if has_media and not primary_url:
        base_url = os.environ.get("NEEDS_YOU_BASE_URL", "").strip().rstrip("/")
        if base_url:
            primary_url = f"{base_url}/m/{manager}"
    return primary_url, 1 if has_media else 0


def parse_needs_you_file(path: Path) -> List[Dict[str, Any]]:
    """Parse one `needs-you/<manager>.md` file into open item dicts for `needs_you` table."""
    if not path.is_file():
        return []
    manager = path.stem
    try:
        stat = path.stat()
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if not raw_text.strip():
        return []

    updated_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).astimezone().isoformat(
        timespec="seconds"
    )
    lines = raw_text.splitlines()
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx < len(lines) and lines[idx].startswith("# "):
        idx += 1

    active_lines, _ = _split_active_and_settled(lines[idx:])
    active_text = "\n".join(active_lines).strip()
    if not active_text:
        return []

    first_active = _strip_outer_emphasis(active_text.splitlines()[0])
    if _CLOSED_PHRASE_RE.match(first_active) and not _has_numbered_items(active_lines):
        return []

    raw_items: List[Tuple[int, str, List[str], List[str]]] = []
    cur_num: Optional[int] = None
    cur_first: Optional[str] = None
    cur_body: List[str] = []
    cur_raw: List[str] = []
    in_fence = False
    fence_char = ""

    for line in active_lines:
        fm = _FENCE_RE.match(line)
        if fm:
            if not in_fence:
                in_fence = True
                fence_char = fm.group(2)
            elif fm.group(2) == fence_char and not fm.group(3).strip():
                in_fence = False
            if cur_first is not None:
                cur_body.append(line)
                cur_raw.append(line)
            continue

        if not in_fence:
            im = _ITEM_START_RE.match(line)
            if im:
                if cur_first is not None and cur_num is not None:
                    raw_items.append((cur_num, cur_first, cur_body, cur_raw))
                cur_num = int(im.group(1))
                cur_first = im.group(2)
                cur_body = []
                cur_raw = [line]
                continue

        if cur_first is not None:
            cur_body.append(line)
            cur_raw.append(line)

    if cur_first is not None and cur_num is not None:
        raw_items.append((cur_num, cur_first, cur_body, cur_raw))

    parsed: List[Dict[str, Any]] = []
    seen_indexes: Set[int] = set()
    for item_num, first_line, body_lines, raw_lines in raw_items:
        item_index = item_num
        while item_index in seen_indexes:
            item_index += 1
        seen_indexes.add(item_index)

        title, trailing = _clean_item_title(first_line)
        body_parts = ([trailing] if trailing else []) + body_lines
        body = "\n".join(body_parts).strip()
        raw_md = "\n".join(raw_lines).strip()
        url, has_media = _extract_item_url_and_media(raw_md, manager)
        parsed.append(
            {
                "manager": manager,
                "item_index": item_index,
                "title": title or f"Open item {item_index}",
                "body": body,
                "url": url,
                "has_media": has_media,
                "updated_at": updated_at,
            }
        )

    if not parsed:
        non_header = [
            line.strip()
            for line in active_lines
            if line.strip() and not line.strip().startswith("#") and not line.strip().lower().startswith("updated ")
        ]
        if non_header and not all(_CLOSED_PHRASE_RE.match(_strip_outer_emphasis(line)) for line in non_header):
            first = " ".join(non_header[0].split())
            url, has_media = _extract_item_url_and_media(active_text, manager)
            parsed.append(
                {
                    "manager": manager,
                    "item_index": 1,
                    "title": first[:160],
                    "body": active_text,
                    "url": url,
                    "has_media": has_media,
                    "updated_at": updated_at,
                }
            )
    return parsed


# --- Row mutation helpers ---------------------------------------------------------------


def record_event(
    conn: sqlite3.Connection,
    kind: str,
    summary: str,
    *,
    actor: Optional[str] = None,
    target: Optional[str] = None,
    details: Optional[Mapping[str, Any]] = None,
    ts: Optional[str] = None,
) -> int:
    """Insert one row into `events` (caller commits or uses a transaction)."""
    cursor = conn.execute(
        """
        INSERT INTO events(ts, kind, actor, target, summary, details_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            ts or now_stamp(),
            kind,
            actor,
            target,
            summary,
            json.dumps(details, sort_keys=True) if details is not None else None,
        ),
    )
    return int(cursor.lastrowid or 0)


def upsert_task_row(conn: sqlite3.Connection, row: Mapping[str, Any]) -> None:
    """Upsert one task dictionary into `tasks`."""
    conn.execute(
        """
        INSERT INTO tasks(
            id, title, status, owner, created_at, updated_at,
            waiting_since, source, gpus, ports, verdict, task_path
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            title = excluded.title,
            status = excluded.status,
            owner = excluded.owner,
            created_at = excluded.created_at,
            updated_at = excluded.updated_at,
            waiting_since = excluded.waiting_since,
            source = excluded.source,
            gpus = excluded.gpus,
            ports = excluded.ports,
            verdict = excluded.verdict,
            task_path = excluded.task_path
        """,
        (
            str(row["id"]),
            str(row.get("title") or ""),
            str(row.get("status") or ""),
            str(row.get("owner") or ""),
            row.get("created_at") or "",
            row.get("updated_at") or "",
            row.get("waiting_since") or None,
            row.get("source") or "",
            row.get("gpus") or "",
            row.get("ports") or "",
            row.get("verdict") or "",
            row.get("task_path") or "",
        ),
    )


def upsert_gpu_lease_row(conn: sqlite3.Connection, row: Mapping[str, Any]) -> None:
    """Upsert one GPU lease dictionary into `gpu_leases`."""
    conn.execute(
        """
        INSERT INTO gpu_leases(gpu_id, task_id, owner, pid, host, reserved_at, updated_at, note)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(gpu_id) DO UPDATE SET
            task_id = excluded.task_id,
            owner = excluded.owner,
            pid = excluded.pid,
            host = excluded.host,
            reserved_at = excluded.reserved_at,
            updated_at = excluded.updated_at,
            note = excluded.note
        """,
        (
            int(row["gpu_id"]),
            row.get("task_id"),
            row.get("owner"),
            int(row["pid"]) if row.get("pid") is not None else None,
            row.get("host") or socket.gethostname(),
            row.get("reserved_at"),
            row.get("updated_at") or now_stamp(),
            row.get("note") or "",
        ),
    )


def delete_gpu_leases(conn: sqlite3.Connection, gpu_ids: Sequence[int]) -> None:
    """Remove specified GPU IDs from `gpu_leases`."""
    for gpu_id in gpu_ids:
        conn.execute("DELETE FROM gpu_leases WHERE gpu_id = ?", (int(gpu_id),))


def upsert_port_lease(
    port: int,
    service: str,
    *,
    owner: Optional[str] = None,
    task_id: Optional[str] = None,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
) -> None:
    """Upsert a port lease into `port_leases`."""
    conn = connect(root_dir, db_file=db_file)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO port_leases(port, service, owner, task_id, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(port) DO UPDATE SET
                    service = excluded.service,
                    owner = excluded.owner,
                    task_id = excluded.task_id,
                    updated_at = excluded.updated_at
                """,
                (int(port), service, owner, task_id, now_stamp()),
            )
    finally:
        conn.close()


def insert_friction_row(
    conn: sqlite3.Connection,
    *,
    ts: str,
    source: str,
    kind: str,
    message: str,
) -> bool:
    """Insert one friction row idempotently via `unique_hash`. Returns True if inserted."""
    digest = friction_hash(ts, source, kind, message)
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO friction(ts, source, kind, message, unique_hash)
        VALUES (?, ?, ?, ?, ?)
        """,
        (ts, source, kind, message, digest),
    )
    return cursor.rowcount > 0


# --- Flat-file -> SQLite conversion helpers ---------------------------------------------


def _task_to_row(task: tasks.Task) -> Dict[str, Any]:
    return {
        "id": task.id,
        "title": task.title,
        "status": task.status,
        "owner": task.owner,
        "created_at": task.meta.get("created") or "",
        "updated_at": task.meta.get("updated") or "",
        "waiting_since": task.meta.get("waiting_since") or None,
        "source": task.meta.get("source") or "",
        "gpus": task.meta.get("gpus") or "",
        "ports": task.meta.get("ports") or "",
        "verdict": tasks.last_verdict(task),
        "task_path": str(task.folder),
    }


def _gpu_note(data: Mapping[str, Any]) -> str:
    kind = str(data.get("kind") or "reserve")
    parts = [kind]
    if kind == "run" and data.get("command"):
        parts.append(str(data["command"])[:120])
    elif data.get("expires"):
        parts.append(f"until {data['expires']}")
    if data.get("pane"):
        parts.append(f"pane={data['pane']}")
    return " ".join(parts)


def _load_active_gpu_leases(base: Path) -> List[Dict[str, Any]]:
    """Read active GPU reservations from `<base>/reservations/gpu-*.json`."""
    leases_by_gpu: Dict[int, Dict[str, Any]] = {}
    hostname = socket.gethostname()
    now = now_stamp()

    res_dir = base / "reservations"
    if res_dir.is_dir():
        for path in sorted(res_dir.glob("gpu-*.json")):
            index = gpu.as_int(path.stem.split("-", 1)[1])
            if index is None:
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            kind = str(data.get("kind") or "")
            if kind == "run":
                if not gpu.lock_held(res_dir / f"gpu-{index}.lock"):
                    continue
            else:
                if gpu.expired(data):
                    continue
            pid_val = data.get("pid")
            leases_by_gpu[index] = {
                "gpu_id": index,
                "task_id": data.get("task") or None,
                "owner": data.get("owner") or None,
                "pid": int(pid_val) if isinstance(pid_val, int) and not isinstance(pid_val, bool)
                       else gpu.as_int(str(pid_val or "")),
                "host": str(data.get("host") or hostname),
                "reserved_at": data.get("created") or None,
                "updated_at": now,
                "note": _gpu_note(data),
            }

    return [leases_by_gpu[idx] for idx in sorted(leases_by_gpu)]


def sync_from_files(
    root_dir: Optional[Union[Path, str]] = None,
    *,
    db_file: Optional[Union[Path, str]] = None,
    record_sync_event: bool = False,
    actor: str = "swarm",
) -> Dict[str, int]:
    """Idempotently backfill and mirror flat files under `root_dir` into `swarm.db` in one transaction."""
    base = swarm_root(root_dir)
    loaded_tasks = tasks.load_tasks(base)
    task_rows = [_task_to_row(task) for task in loaded_tasks]

    needs_you_rows: List[Dict[str, Any]] = []
    needs_you_dir = base / "needs-you"
    if needs_you_dir.is_dir():
        for md_file in sorted(needs_you_dir.glob("*.md")):
            needs_you_rows.extend(parse_needs_you_file(md_file))

    gpu_rows = _load_active_gpu_leases(base)
    friction_entries = tasks.read_friction(base)

    conn = connect(base, db_file=db_file)
    try:
        with conn:
            # 1. Tasks
            live_task_ids = {row["id"] for row in task_rows}
            for row in task_rows:
                upsert_task_row(conn, row)
            existing_task_ids = {r[0] for r in conn.execute("SELECT id FROM tasks").fetchall()}
            removed_tasks = existing_task_ids - live_task_ids
            for task_id in removed_tasks:
                conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))

            # 2. Needs-You
            live_ny_keys: Set[Tuple[str, int]] = set()
            for item in needs_you_rows:
                live_ny_keys.add((item["manager"], int(item["item_index"])))
                conn.execute(
                    """
                    INSERT INTO needs_you(manager, item_index, title, body, url, has_media, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(manager, item_index) DO UPDATE SET
                        title = excluded.title,
                        body = excluded.body,
                        url = excluded.url,
                        has_media = excluded.has_media,
                        updated_at = excluded.updated_at
                    """,
                    (
                        item["manager"],
                        int(item["item_index"]),
                        item["title"],
                        item["body"],
                        item["url"],
                        int(item["has_media"]),
                        item["updated_at"],
                    ),
                )
            existing_ny_keys = {
                (r[0], int(r[1])) for r in conn.execute("SELECT manager, item_index FROM needs_you").fetchall()
            }
            removed_ny = existing_ny_keys - live_ny_keys
            for manager, item_index in removed_ny:
                conn.execute(
                    "DELETE FROM needs_you WHERE manager = ? AND item_index = ?",
                    (manager, item_index),
                )

            # 3. GPU leases
            live_gpu_ids = {int(row["gpu_id"]) for row in gpu_rows}
            for row in gpu_rows:
                upsert_gpu_lease_row(conn, row)
            existing_gpu_ids = {int(r[0]) for r in conn.execute("SELECT gpu_id FROM gpu_leases").fetchall()}
            removed_gpus = existing_gpu_ids - live_gpu_ids
            if removed_gpus:
                delete_gpu_leases(conn, sorted(removed_gpus))

            # 4. Friction
            friction_added = 0
            for entry in friction_entries:
                if insert_friction_row(
                    conn,
                    ts=entry["ts"],
                    source=entry["source"],
                    kind=entry["kind"],
                    message=entry["message"],
                ):
                    friction_added += 1

            now = now_stamp()
            conn.execute(
                """
                INSERT INTO kv_meta(key, value, updated_at)
                VALUES ('last_sync_at', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (now, now),
            )

            friction_total = int(conn.execute("SELECT COUNT(*) FROM friction").fetchone()[0])
            counts = {
                "tasks": len(task_rows),
                "tasks_removed": len(removed_tasks),
                "needs_you": len(needs_you_rows),
                "needs_you_removed": len(removed_ny),
                "gpu_leases": len(gpu_rows),
                "gpu_leases_removed": len(removed_gpus),
                "friction_added": friction_added,
                "friction_total": friction_total,
            }
            if record_sync_event:
                record_event(
                    conn,
                    "db.sync",
                    (
                        f"synced {counts['tasks']} tasks, {counts['needs_you']} needs-you, "
                        f"{counts['gpu_leases']} gpu leases, +{counts['friction_added']} friction"
                    ),
                    actor=actor,
                    target="swarm.db",
                    details=counts,
                    ts=now,
                )
        return counts
    finally:
        conn.close()


# --- Dual-write mirror helpers ----------------------------------------------------------


def mirror_task(
    task: tasks.Task,
    *,
    event_kind: str,
    actor: str,
    summary: str,
    details: Optional[Mapping[str, Any]] = None,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
) -> None:
    """Mirror a single task mutation into `swarm.db` and record an event."""
    row = _task_to_row(task)
    conn = connect(root_dir, db_file=db_file)
    try:
        with conn:
            upsert_task_row(conn, row)
            record_event(
                conn,
                event_kind,
                summary,
                actor=actor,
                target=task.id,
                details=details,
            )
    finally:
        conn.close()


def mirror_gpu_reserve(
    task: tasks.Task,
    gpu_ids: Sequence[int],
    *,
    by: str,
    kind: str,
    pid: Optional[int],
    expires: Optional[str] = None,
    command: Optional[str] = None,
    pane: Optional[str] = None,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
) -> None:
    """Mirror GPU reservation/run claims and updated task metadata into `swarm.db`."""
    now = now_stamp()
    hostname = socket.gethostname()
    note = _gpu_note({"kind": kind, "expires": expires, "command": command, "pane": pane})
    conn = connect(root_dir, db_file=db_file)
    try:
        with conn:
            upsert_task_row(conn, _task_to_row(task))
            for gpu_id in gpu_ids:
                upsert_gpu_lease_row(
                    conn,
                    {
                        "gpu_id": int(gpu_id),
                        "task_id": task.id,
                        "owner": task.owner,
                        "pid": pid,
                        "host": hostname,
                        "reserved_at": now,
                        "updated_at": now,
                        "note": note,
                    },
                )
            gpu_list = ",".join(str(g) for g in gpu_ids)
            event_kind = "gpu.run_start" if kind == "run" else "gpu.reserve"
            record_event(
                conn,
                event_kind,
                f"{event_kind} GPUs {gpu_list} for {task.id}",
                actor=by,
                target=task.id,
                details={"gpus": list(gpu_ids), "kind": kind, "expires": expires},
                ts=now,
            )
    finally:
        conn.close()


def mirror_gpu_release(
    task: Optional[tasks.Task],
    gpu_ids: Sequence[int],
    *,
    by: str,
    event_kind: str = "gpu.release",
    restored: Optional[Mapping[int, Mapping[str, Any]]] = None,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
) -> None:
    """Mirror GPU release (or run end with restored reserve leases) into `swarm.db`."""
    now = now_stamp()
    hostname = socket.gethostname()
    restored_map = restored or {}
    conn = connect(root_dir, db_file=db_file)
    try:
        with conn:
            if task is not None:
                upsert_task_row(conn, _task_to_row(task))
            to_delete: List[int] = []
            for gpu_id in gpu_ids:
                kept = restored_map.get(gpu_id)
                if kept and not gpu.expired(dict(kept)):
                    upsert_gpu_lease_row(
                        conn,
                        {
                            "gpu_id": int(gpu_id),
                            "task_id": kept.get("task"),
                            "owner": kept.get("owner"),
                            "pid": kept.get("pid"),
                            "host": str(kept.get("host") or hostname),
                            "reserved_at": kept.get("created"),
                            "updated_at": now,
                            "note": _gpu_note(kept),
                        },
                    )
                else:
                    to_delete.append(int(gpu_id))
            if to_delete:
                delete_gpu_leases(conn, to_delete)
            gpu_list = ",".join(str(g) for g in gpu_ids)
            target = task.id if task is not None else gpu_list
            record_event(
                conn,
                event_kind,
                f"{event_kind} GPUs {gpu_list} for {target}",
                actor=by,
                target=target,
                details={"gpus": list(gpu_ids)},
                ts=now,
            )
    finally:
        conn.close()


def mirror_friction(
    record: Mapping[str, str],
    *,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
) -> None:
    """Mirror a newly appended friction entry into `swarm.db` and log an event."""
    ts = str(record.get("ts") or now_stamp())
    source = str(record.get("source") or "unknown")
    kind = str(record.get("kind") or "other")
    message = str(record.get("message") or "")
    conn = connect(root_dir, db_file=db_file)
    try:
        with conn:
            insert_friction_row(conn, ts=ts, source=source, kind=kind, message=message)
            record_event(
                conn,
                "friction.add",
                f"friction ({kind}, {source}): {message[:120]}",
                actor=source,
                target=kind,
                details={"kind": kind, "source": source},
                ts=ts,
            )
    finally:
        conn.close()


# --- Query / inspection helpers ---------------------------------------------------------


def get_status(
    root_dir: Optional[Union[Path, str]] = None,
    *,
    db_file: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Return DB path, WAL journal mode, schema version, integrity check, and table counts."""
    path = db_path(root_dir, db_file)
    conn = connect(root_dir, db_file=db_file)
    try:
        journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0])
        busy_timeout = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
        integrity_rows = [str(r[0]) for r in conn.execute("PRAGMA quick_check;").fetchall()]
        integrity = "ok" if integrity_rows == ["ok"] else "; ".join(integrity_rows)
        ver_row = conn.execute("SELECT value FROM kv_meta WHERE key = 'schema_version'").fetchone()
        sync_row = conn.execute("SELECT value FROM kv_meta WHERE key = 'last_sync_at'").fetchone()
        counts = {
            table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in TABLES
        }
        return {
            "path": str(path),
            "exists": path.is_file(),
            "size_bytes": path.stat().st_size if path.is_file() else 0,
            "journal_mode": journal_mode,
            "busy_timeout_ms": busy_timeout,
            "schema_version": int(ver_row[0]) if ver_row else None,
            "last_sync_at": str(sync_row[0]) if sync_row else None,
            "integrity": integrity,
            "counts": counts,
        }
    finally:
        conn.close()


def query_events(
    *,
    limit: int = 20,
    kind: Optional[str] = None,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
) -> List[Dict[str, Any]]:
    """Return the most recent events (newest first)."""
    if limit <= 0:
        return []
    conn = connect(root_dir, db_file=db_file)
    try:
        if kind:
            rows = conn.execute(
                """
                SELECT id, ts, kind, actor, target, summary, details_json
                FROM events
                WHERE kind = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (kind, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, ts, kind, actor, target, summary, details_json
                FROM events
                ORDER BY id DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def query_needs_you(
    root_dir: Optional[Union[Path, str]] = None,
    *,
    db_file: Optional[Union[Path, str]] = None,
) -> List[Dict[str, Any]]:
    conn = connect(root_dir, db_file=db_file)
    try:
        rows = conn.execute(
            """
            SELECT manager, item_index, title, body, url, has_media, updated_at
            FROM needs_you
            ORDER BY manager ASC, item_index ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def query_tasks(
    *,
    statuses: Optional[Sequence[str]] = None,
    owner: Optional[str] = None,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
) -> List[Dict[str, Any]]:
    conn = connect(root_dir, db_file=db_file)
    try:
        clauses: List[str] = []
        params: List[Any] = []
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        if owner:
            clauses.append("owner = ?")
            params.append(owner)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"""
            SELECT id, title, status, owner, created_at, updated_at,
                   waiting_since, source, gpus, ports, verdict, task_path
            FROM tasks
            {where}
            ORDER BY
                CASE status
                    WHEN 'waiting-on-you' THEN 0
                    WHEN 'running' THEN 1
                    WHEN 'open' THEN 2
                    WHEN 'done' THEN 3
                    ELSE 4
                END,
                updated_at DESC,
                id ASC
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def query_gpu_leases(
    root_dir: Optional[Union[Path, str]] = None,
    *,
    db_file: Optional[Union[Path, str]] = None,
) -> List[Dict[str, Any]]:
    conn = connect(root_dir, db_file=db_file)
    try:
        rows = conn.execute(
            """
            SELECT gpu_id, task_id, owner, pid, host, reserved_at, updated_at, note
            FROM gpu_leases
            ORDER BY gpu_id ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def query_friction(
    *,
    limit: int = 20,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
) -> List[Dict[str, Any]]:
    if limit <= 0:
        return []
    conn = connect(root_dir, db_file=db_file)
    try:
        rows = conn.execute(
            """
            SELECT id, ts, source, kind, message
            FROM friction
            ORDER BY ts DESC, id DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


_ISO_TZ_COMPACT_RE = re.compile(r"([+-]\d{2})(\d{2})$")
_ISO_FRAC_RE = re.compile(r"(\d{2}:\d{2}:\d{2})\.(\d+)(?=$|[+-]\d{2}:\d{2}$)")


def parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp (including `Z` and fractional seconds) into a tz-aware datetime."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    else:
        text = _ISO_TZ_COMPACT_RE.sub(r"\1:\2", text)
    text = _ISO_FRAC_RE.sub(
        lambda m: f"{m.group(1)}.{m.group(2)[:6].ljust(6, '0')}",
        text,
    )
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.astimezone()


def query_just_finished(
    root_dir: Optional[Union[Path, str]] = None,
    *,
    db_file: Optional[Union[Path, str]] = None,
    hours: float = 48,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Return unseen `done`/`dropped` tasks updated within the last `hours`, newest first.

    A task previously marked seen reappears if its `updated_at` is newer than its `seen_at`
    (for example when reopened and finished again).
    """
    if hours <= 0 or limit <= 0:
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=float(hours))
    conn = connect(root_dir, db_file=db_file)
    try:
        rows = conn.execute(
            """
            SELECT t.id, t.title, t.status, t.owner, t.created_at, t.updated_at,
                   t.waiting_since, t.source, t.gpus, t.ports, t.verdict, t.task_path,
                   s.seen_at
            FROM tasks t
            LEFT JOIN task_seen s ON s.task_id = t.id
            WHERE t.status IN ('done', 'dropped')
            """
        ).fetchall()
    finally:
        conn.close()

    matched: List[Tuple[datetime, Dict[str, Any]]] = []
    for row in rows:
        item = dict(row)
        seen_at_raw = item.pop("seen_at", None)
        dt = parse_iso_dt(item.get("updated_at"))
        if dt is None:
            continue
        dt_utc = dt.astimezone(timezone.utc)
        if dt_utc < cutoff:
            continue
        if seen_at_raw is not None:
            seen_dt = parse_iso_dt(seen_at_raw)
            if seen_dt is None or seen_dt.astimezone(timezone.utc) >= dt_utc:
                continue
        matched.append((dt_utc, item))

    matched.sort(key=lambda pair: (pair[0], str(pair[1].get("id") or "")), reverse=True)
    return [item for _, item in matched[: int(limit)]]


def find_missing_task_ids(
    task_ids: Iterable[str],
    root_dir: Optional[Union[Path, str]] = None,
    *,
    db_file: Optional[Union[Path, str]] = None,
) -> List[str]:
    """Return task IDs from `task_ids` not present in the `tasks` table."""
    cleaned = list(dict.fromkeys(str(tid or "").strip() for tid in task_ids if str(tid or "").strip()))
    if not cleaned:
        return []
    conn = connect(root_dir, db_file=db_file)
    try:
        placeholders = ",".join("?" for _ in cleaned)
        rows = conn.execute(
            f"SELECT id FROM tasks WHERE id IN ({placeholders})",
            cleaned,
        ).fetchall()
        existing = {str(r[0]) for r in rows}
        return [tid for tid in cleaned if tid not in existing]
    finally:
        conn.close()


def mark_tasks_seen(
    task_ids: Iterable[str],
    root_dir: Optional[Union[Path, str]] = None,
    *,
    db_file: Optional[Union[Path, str]] = None,
    seen_at: Optional[str] = None,
) -> int:
    """Persist seen acknowledgements for `task_ids` in `task_seen`. Returns count marked."""
    cleaned: List[str] = []
    seen_set: Set[str] = set()
    for raw_id in task_ids:
        tid = str(raw_id or "").strip()
        if tid and tid not in seen_set:
            seen_set.add(tid)
            cleaned.append(tid)
    if not cleaned:
        return 0
    stamp = seen_at or now_stamp()
    conn = connect(root_dir, db_file=db_file)
    try:
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO task_seen(task_id, seen_at) VALUES (?, ?)",
                [(tid, stamp) for tid in cleaned],
            )
        return len(cleaned)
    finally:
        conn.close()


def mark_task_seen(
    task_id: str,
    root_dir: Optional[Union[Path, str]] = None,
    *,
    db_file: Optional[Union[Path, str]] = None,
) -> int:
    """Persist a seen acknowledgement for a single `task_id` in `task_seen`."""
    return mark_tasks_seen([task_id], root_dir=root_dir, db_file=db_file)


def query_kv_meta(
    key: str,
    root_dir: Optional[Union[Path, str]] = None,
    *,
    db_file: Optional[Union[Path, str]] = None,
) -> Optional[str]:
    """Read a single value from `kv_meta` without blocking WAL writers."""
    conn = connect(root_dir, db_file=db_file)
    try:
        row = conn.execute("SELECT value FROM kv_meta WHERE key = ?", (str(key),)).fetchone()
        return str(row[0]) if row is not None else None
    finally:
        conn.close()


def set_kv_meta(
    items: Mapping[str, str],
    root_dir: Optional[Union[Path, str]] = None,
    *,
    db_file: Optional[Union[Path, str]] = None,
    ts: Optional[str] = None,
) -> None:
    """Upsert one or more keys into `kv_meta`."""
    stamp = ts or now_stamp()
    conn = connect(root_dir, db_file=db_file)
    try:
        with conn:
            for key, value in items.items():
                conn.execute(
                    """
                    INSERT INTO kv_meta(key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (str(key), str(value), stamp),
                )
    finally:
        conn.close()


# --- Read-only SQL ----------------------------------------------------------------------


_READONLY_SQL_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        getattr(sqlite3, "SQLITE_RECURSIVE", 33),
    }
)
_READONLY_PRAGMAS_WITH_ARG = frozenset(
    {"table_info", "table_xinfo", "index_list", "index_info", "foreign_key_list"}
)
_READONLY_PRAGMAS_NO_ARG = frozenset(
    {
        "database_list",
        "compile_options",
        "schema_version",
        "user_version",
        "journal_mode",
        "page_count",
        "page_size",
        "quick_check",
        "integrity_check",
    }
)


def _readonly_sql_authorizer(
    action: int,
    arg1: Optional[str],
    arg2: Optional[str],
    dbname: Optional[str],
    source: Optional[str],
) -> int:
    """Allow only read-only SQLite actions (blocks ATTACH, VACUUM INTO, and all writes)."""
    if action in _READONLY_SQL_ACTIONS:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and arg1:
        pragma_name = arg1.lower()
        if pragma_name in _READONLY_PRAGMAS_WITH_ARG:
            return sqlite3.SQLITE_OK
        if pragma_name in _READONLY_PRAGMAS_NO_ARG and arg2 is None:
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def run_readonly_sql(
    query: str,
    root_dir: Optional[Union[Path, str]] = None,
    *,
    db_file: Optional[Union[Path, str]] = None,
    timeout_sec: float = 5.0,
    max_rows: int = 500,
) -> Tuple[List[str], List[Tuple[Any, ...]]]:
    """Execute one read-only SQL statement against `swarm.db` with authorizer and timeout guards."""
    sql = str(query or "").strip()
    if not sql:
        raise ValueError("SQL query must not be empty")
    if timeout_sec <= 0:
        raise ValueError("timeout_sec must be positive")
    if max_rows <= 0:
        raise ValueError("max_rows must be positive")

    path = db_path(root_dir, db_file)
    if not path.is_file():
        raise FileNotFoundError(f"swarm.db not found: {path}")

    uri = f"{path.as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=min(float(timeout_sec), 5.0))
    timed_out = False
    try:
        conn.execute(f"PRAGMA busy_timeout={int(min(float(timeout_sec), 5.0) * 1000)};")
        conn.execute("PRAGMA query_only=ON;")
        conn.set_authorizer(_readonly_sql_authorizer)
        deadline = time.monotonic() + float(timeout_sec)

        def _progress() -> int:
            nonlocal timed_out
            if time.monotonic() >= deadline:
                timed_out = True
                return 1
            return 0

        conn.set_progress_handler(_progress, 1000)
        try:
            cursor = conn.execute(sql)
            columns = [str(desc[0]) for desc in (cursor.description or [])]
            rows = [tuple(row) for row in cursor.fetchmany(int(max_rows))]
            return columns, rows
        except sqlite3.OperationalError:
            if timed_out:
                raise TimeoutError(f"SQL query exceeded {timeout_sec:g}s timeout") from None
            raise
    finally:
        try:
            conn.set_authorizer(None)
            conn.set_progress_handler(None, 0)
        except sqlite3.Error:
            pass
        conn.close()


def format_sql_table(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """Format `(columns, rows)` from `run_readonly_sql` as an aligned plain-text table."""
    if not columns:
        return "(0 rows)"
    str_rows = [
        [
            "NULL" if val is None else str(val).replace("\r", " ").replace("\n", "\\n")
            for val in row
        ]
        for row in rows
    ]
    widths = [len(col) for col in columns]
    for row in str_rows:
        for idx, cell in enumerate(row):
            if idx < len(widths):
                widths[idx] = max(widths[idx], len(cell))
    header = " | ".join(col.ljust(widths[i]) for i, col in enumerate(columns))
    sep = "-+-".join("-" * widths[i] for i in range(len(columns)))
    lines = [header, sep]
    if not str_rows:
        lines.append("(0 rows)")
    else:
        for row in str_rows:
            lines.append(" | ".join(row[i].ljust(widths[i]) for i in range(len(columns))))
    return "\n".join(lines)


def format_status(status: Mapping[str, Any]) -> str:
    """Format `get_status()` output cleanly for `swarm db status`."""
    lines = [
        f"DB path:        {status['path']}",
        f"Journal mode:   {status['journal_mode']} (busy_timeout={status['busy_timeout_ms']}ms)",
        f"Schema version: {status['schema_version']}",
        f"Integrity:      {status['integrity']}",
        f"Last sync:      {status.get('last_sync_at') or 'never'}",
        f"Size:           {status.get('size_bytes', 0)} bytes",
        "Row counts:",
    ]
    for table in TABLES:
        lines.append(f"  {table:<14} {status['counts'].get(table, 0)}")
    return "\n".join(lines)


def format_events(events: Sequence[Mapping[str, Any]]) -> str:
    """Format recent events for `swarm db events`."""
    if not events:
        return "No events recorded."
    lines = []
    for ev in events:
        actor = ev.get("actor") or "-"
        target = ev.get("target") or "-"
        lines.append(
            f"#{ev['id']} [{ev['ts']}] {ev['kind']} ({actor} -> {target}) {ev['summary']}"
        )
    return "\n".join(lines)


def _unique_column_names(columns: Sequence[str]) -> List[str]:
    counts: Dict[str, int] = {}
    out: List[str] = []
    for col in columns:
        counts[col] = counts.get(col, 0) + 1
        out.append(col if counts[col] == 1 else f"{col}_{counts[col]}")
    return out


# --- CLI commands -----------------------------------------------------------------------


def cmd_db_sync(args: argparse.Namespace) -> int:
    try:
        counts = sync_from_files(swarm_root(), db_file=args.db, record_sync_event=True)
    except sqlite3.Error as error:
        raise SwarmError(f"swarm.db sync failed: {error}") from None
    if args.json:
        print(json.dumps(counts, indent=2))
        return 0
    print(
        f"Synced swarm.db: {counts['tasks']} tasks ({counts['tasks_removed']} removed), "
        f"{counts['needs_you']} needs-you ({counts['needs_you_removed']} removed), "
        f"{counts['gpu_leases']} gpu leases ({counts['gpu_leases_removed']} removed), "
        f"{counts['friction_total']} friction (+{counts['friction_added']} new)"
    )
    return 0


def cmd_db_status(args: argparse.Namespace) -> int:
    try:
        info = get_status(swarm_root(), db_file=args.db)
    except sqlite3.Error as error:
        raise SwarmError(f"swarm.db status failed: {error}") from None
    if args.json:
        print(json.dumps(info, indent=2))
        return 0
    print(format_status(info))
    return 0


def cmd_db_events(args: argparse.Namespace) -> int:
    if args.limit <= 0:
        raise SwarmError("--limit must be positive")
    try:
        events = query_events(limit=args.limit, kind=args.kind, root_dir=swarm_root(), db_file=args.db)
    except sqlite3.Error as error:
        raise SwarmError(f"swarm.db events failed: {error}") from None
    if args.json:
        print(json.dumps(events, indent=2))
        return 0
    print(format_events(events))
    return 0


def cmd_db_seen(args: argparse.Namespace) -> int:
    if not args.all and not args.task_ids:
        raise SwarmError("pass one or more task IDs or --all")
    if args.hours <= 0:
        raise SwarmError("--hours must be positive")
    explicit_ids = list(dict.fromkeys(str(i).strip() for i in args.task_ids if str(i).strip()))
    ids: List[str] = list(explicit_ids)
    try:
        if explicit_ids:
            missing = find_missing_task_ids(explicit_ids, root_dir=swarm_root(), db_file=args.db)
            if missing:
                raise SwarmError(f"unknown task ID(s): {', '.join(missing)}")
        if args.all:
            unseen = query_just_finished(
                swarm_root(),
                db_file=args.db,
                hours=args.hours,
                limit=500,
            )
            ids.extend(str(item["id"]) for item in unseen if item.get("id"))
        marked_ids = list(dict.fromkeys(str(i).strip() for i in ids if str(i).strip()))
        count = mark_tasks_seen(marked_ids, root_dir=swarm_root(), db_file=args.db)
    except sqlite3.Error as error:
        raise SwarmError(f"swarm.db seen failed: {error}") from None
    if args.json:
        print(json.dumps({"marked": count, "task_ids": marked_ids}, indent=2))
        return 0
    if count == 0:
        print("No unseen finished tasks to mark seen.")
    else:
        noun = "task" if count == 1 else "tasks"
        print(f"Marked {count} finished {noun} seen.")
    return 0


def cmd_sql(args: argparse.Namespace) -> int:
    if args.timeout <= 0:
        raise SwarmError("--timeout must be positive")
    if args.limit <= 0:
        raise SwarmError("--limit must be positive")
    try:
        columns, rows = run_readonly_sql(
            args.query,
            root_dir=swarm_root(),
            db_file=args.db,
            timeout_sec=args.timeout,
            max_rows=args.limit,
        )
    except (sqlite3.Error, sqlite3.Warning, TimeoutError, ValueError, OSError) as error:
        raise SwarmError(f"swarm sql failed: {error}") from None
    if args.json:
        unique_cols = _unique_column_names(columns)
        payload = [dict(zip(unique_cols, row)) for row in rows]
        print(json.dumps(payload, indent=2, default=str))
        return 0
    print(format_sql_table(columns, rows))
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("db", help="inspect or sync the SQLite WAL store (swarm.db)",
                       description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    db_sub = p.add_subparsers(dest="db_command", metavar="<action>")
    db_sub.required = True

    s = db_sub.add_parser("sync", help="idempotently backfill/mirror flat files into swarm.db")
    s.add_argument("--db", help="explicit path to swarm.db (default <data_dir>/swarm.db)")
    s.add_argument("--json", action="store_true", help="print sync counts as JSON")
    s.set_defaults(run=cmd_db_sync)

    s = db_sub.add_parser("status", help="show DB path, WAL mode, schema version, integrity, and row counts")
    s.add_argument("--db", help="explicit path to swarm.db (default <data_dir>/swarm.db)")
    s.add_argument("--json", action="store_true", help="print status as JSON")
    s.set_defaults(run=cmd_db_status)

    s = db_sub.add_parser("events", help="show recent events recorded in swarm.db")
    s.add_argument("--db", help="explicit path to swarm.db (default <data_dir>/swarm.db)")
    s.add_argument("--limit", type=int, default=20, help="maximum number of events (default 20)")
    s.add_argument("--kind", help="filter events by exact kind")
    s.add_argument("--json", action="store_true", help="print events as JSON")
    s.set_defaults(run=cmd_db_events)

    s = db_sub.add_parser("seen", help="mark finished tasks as seen in swarm.db")
    s.add_argument("task_ids", nargs="*", metavar="TASK_ID", help="task ID(s) to mark as seen")
    s.add_argument("--all", action="store_true", help="mark all currently unseen Just finished tasks as seen")
    s.add_argument("--hours", type=float, default=48.0, help="lookback window in hours for --all (default 48)")
    s.add_argument("--db", help="explicit path to swarm.db (default <data_dir>/swarm.db)")
    s.add_argument("--json", action="store_true", help="print result as JSON")
    s.set_defaults(run=cmd_db_seen)

    q = sub.add_parser("sql", help="run a read-only SQL query against swarm.db (5s timeout)")
    q.add_argument("query", help="read-only SQL statement (for example SELECT ...)")
    q.add_argument("--db", help="explicit path to swarm.db (default <data_dir>/swarm.db)")
    q.add_argument("--json", action="store_true", help="print rows as JSON objects")
    q.add_argument("--timeout", type=float, default=5.0, help="query timeout in seconds (default 5.0)")
    q.add_argument("--limit", type=int, default=500, help="maximum number of rows to return (default 500)")
    q.set_defaults(run=cmd_sql)
