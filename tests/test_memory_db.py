"""Tests for lib/tstack/memory_db.py (standalone CLI, Claude+Cursor chats, FTS5, snapshot, export)."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List

import pytest

from tstack import cli, memory_db

REPO_ROOT = Path(__file__).resolve().parent.parent


def _seed_sources(tmp_path: Path) -> Dict[str, Path]:
    mem_dir = tmp_path / "memory"
    data_dir = tmp_path / "data"
    rules_dir = tmp_path / "rules"
    claude_dir = tmp_path / "claude-projects"
    cursor_dir = tmp_path / "cursor-projects"

    (mem_dir / "nodes" / "alpha").mkdir(parents=True)
    (mem_dir / "nodes" / "alpha" / "AGENT.md").write_text(
        "# Alpha\n\nUses flow matching checkpoints and fast Lance loaders.\n", encoding="utf-8"
    )
    (mem_dir / "nodes" / "alpha" / "journal.md").write_text(
        "## 2026-12-10\nFixed streaming batcher stall.\n", encoding="utf-8"
    )

    (data_dir / "handoffs").mkdir(parents=True)
    (data_dir / "handoffs" / "alpha.md").write_text(
        "# Alpha handoff\n\nNext: ship v0.2.0.\n", encoding="utf-8"
    )

    rules_dir.mkdir(parents=True)
    (rules_dir / "plain.md").write_text("# Plain rules\nAnswer first.\n", encoding="utf-8")

    # Claude Code JSONL transcript including U+2028 / U+2029 / U+0085 inside JSON strings!
    cproj = claude_dir / "-work-alpha"
    cproj.mkdir(parents=True)
    claude_lines = [
        json.dumps({"type": "custom-title", "customTitle": "alpha"}),
        json.dumps({
            "type": "user",
            "timestamp": "2026-12-11T10:00:00Z",
            "message": {"role": "user", "content": "Check line\u2028separator\u2029and\u0085nel"},
        }),
        json.dumps({
            "type": "assistant",
            "timestamp": "2026-12-11T10:01:00Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Confirmed unicode separators intact."}]},
        }),
    ]
    (cproj / "sess-1.jsonl").write_text("\n".join(claude_lines) + "\n", encoding="utf-8")

    # Cursor agent transcript JSONL + compaction markdown.
    cur_tx = cursor_dir / "proj-beta" / "agent-transcripts" / "uuid-123"
    cur_tx.mkdir(parents=True)
    cursor_lines = [
        json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "Inspect cursor indexing"}]}}),
        json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "Cursor transcript indexed cleanly."}]}}),
    ]
    (cur_tx / "uuid-123.jsonl").write_text("\n".join(cursor_lines) + "\n", encoding="utf-8")
    (cur_tx / "compaction").mkdir(parents=True)
    (cur_tx / "compaction" / "summary.md").write_text("Compacted cursor context note.\n", encoding="utf-8")

    return {
        "db": tmp_path / "memory.db",
        "memory_dir": mem_dir,
        "data_dir": data_dir,
        "rules_dir": rules_dir,
        "claude_dir": claude_dir,
        "cursor_dir": cursor_dir,
    }


def test_sync_incremental_search_show_and_keep_deleted(tmp_path: Path) -> None:
    s = _seed_sources(tmp_path)
    summary1 = memory_db.sync(
        db_path=s["db"],
        memory_dir=s["memory_dir"],
        data_dir=s["data_dir"],
        rules_dirs=[s["rules_dir"]],
        claude_dir=s["claude_dir"],
        cursor_dir=s["cursor_dir"],
    )
    assert summary1["docs_added"] >= 4
    # 3 conversations: 1 Claude JSONL + 1 Cursor JSONL + 1 Cursor compaction markdown.
    assert summary1["conversations_added"] == 3
    assert summary1["messages_total"] >= 4
    assert not summary1["errors"]

    # Incremental second sync skips unchanged files.
    summary2 = memory_db.sync(
        db_path=s["db"],
        memory_dir=s["memory_dir"],
        data_dir=s["data_dir"],
        rules_dirs=[s["rules_dir"]],
        claude_dir=s["claude_dir"],
        cursor_dir=s["cursor_dir"],
    )
    assert summary2["docs_added"] == 0
    assert summary2["docs_updated"] == 0
    assert summary2["conversations_added"] == 0
    assert summary2["conversations_updated"] == 0

    # FTS5 search finds docs, Claude chats (with U+2028 intact), and Cursor chats.
    doc_hits = memory_db.search("checkpoint", db_path=s["db"], scope="docs")
    assert any("AGENT.md" in h["key"] for h in doc_hits)

    claude_hits = memory_db.search("unicode separators", db_path=s["db"], scope="chats")
    assert len(claude_hits) == 1

    cursor_hits = memory_db.search("Cursor transcript indexed", db_path=s["db"], scope="chats")
    assert len(cursor_hits) == 1

    # Dangling FTS operators / symbols fall back safely instead of raising OperationalError.
    safe_hits = memory_db.search("AND checkpoint OR NOT", db_path=s["db"], scope="all")
    assert isinstance(safe_hits, list)
    assert any("AGENT.md" in h.get("key", "") for h in safe_hits)
    sym_hits = memory_db.search("foo:bar (unclosed AND", db_path=s["db"], scope="all")
    assert isinstance(sym_hits, list)

    # Show works on both doc key and conversation id.
    shown_doc = memory_db.show("memory/nodes/alpha/AGENT.md", db_path=s["db"])
    assert shown_doc["kind"] == "doc"
    assert "flow matching" in shown_doc["content"]

    shown_chat = memory_db.show(claude_hits[0]["key"], db_path=s["db"])
    assert shown_chat["kind"] == "chat"
    assert any("\u2028" in m["text"] for m in shown_chat["messages"])

    # Deleting a source file preserves it by default; --prune removes it.
    (s["memory_dir"] / "nodes" / "alpha" / "journal.md").unlink()
    s_keep = memory_db.sync(
        db_path=s["db"], memory_dir=s["memory_dir"], data_dir=s["data_dir"],
        rules_dirs=[s["rules_dir"]], claude_dir=s["claude_dir"], cursor_dir=s["cursor_dir"],
        prune=False,
    )
    assert s_keep["docs_pruned"] == 0
    assert memory_db.show("memory/nodes/alpha/journal.md", db_path=s["db"])["kind"] == "doc"

    s_prune = memory_db.sync(
        db_path=s["db"], memory_dir=s["memory_dir"], data_dir=s["data_dir"],
        rules_dirs=[s["rules_dir"]], claude_dir=s["claude_dir"], cursor_dir=s["cursor_dir"],
        prune=True,
    )
    assert s_prune["docs_pruned"] == 1


def test_snapshot_single_file_and_export_guards(tmp_path: Path) -> None:
    s = _seed_sources(tmp_path)
    memory_db.sync(
        db_path=s["db"], memory_dir=s["memory_dir"], data_dir=s["data_dir"],
        rules_dirs=[s["rules_dir"]], claude_dir=s["claude_dir"], cursor_dir=s["cursor_dir"],
    )

    # Snapshot produces an atomic DELETE-mode single-file DB with zero sidecars.
    snap_path = tmp_path / "portable" / "memory-snap.db"
    snap = memory_db.snapshot(snap_path, db_path=s["db"])
    assert snap["journal_mode"].lower() == "delete"
    assert snap["integrity"] == "ok"
    assert snap_path.is_file()
    assert not Path(str(snap_path) + "-wal").exists()
    assert not Path(str(snap_path) + "-shm").exists()
    # Snapshot is immediately searchable.
    assert len(memory_db.search("checkpoint", db_path=snap_path)) >= 1

    # Export refuses overlapping live source directories.
    with pytest.raises(memory_db.MemoryDBError):
        memory_db.export_memory(s["memory_dir"], db_path=s["db"], force=True)
    with pytest.raises(memory_db.MemoryDBError):
        memory_db.export_memory(s["memory_dir"] / "sub", db_path=s["db"], force=True)

    # Export refuses non-empty destination without --force.
    non_empty = tmp_path / "non-empty"
    non_empty.mkdir()
    (non_empty / "existing.txt").write_text("keep me", encoding="utf-8")
    with pytest.raises(memory_db.MemoryDBError):
        memory_db.export_memory(non_empty, db_path=s["db"], force=False)

    # Clean export writes docs and optional chats.
    export_dir = tmp_path / "export-out"
    exp = memory_db.export_memory(export_dir, db_path=s["db"], include_chats=True)
    assert exp["docs_exported"] >= 4
    assert exp["chats_exported"] == 3
    assert (export_dir / "memory" / "nodes" / "alpha" / "AGENT.md").is_file()
    assert (export_dir / "chats").is_dir()


def test_same_named_rules_across_multiple_cursor_dirs_do_not_collide(tmp_path: Path) -> None:
    """Two different `.cursor/rules/style.mdc` directories get distinct keys and skip cleanly on second sync."""
    dir_a = tmp_path / "home" / ".cursor" / "rules"
    dir_b = tmp_path / "workspace" / ".cursor" / "rules"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)
    (dir_a / "style.mdc").write_text("# Global style rule\nAlpha rule.\n", encoding="utf-8")
    (dir_b / "style.mdc").write_text("# Workspace style rule\nBeta rule.\n", encoding="utf-8")

    db_path = tmp_path / "rules-test.db"
    s1 = memory_db.sync(
        db_path=db_path,
        memory_dir=tmp_path / "no-memory",
        data_dir=tmp_path / "no-data",
        rules_dirs=[dir_a, dir_b],
        include_transcripts=False,
    )
    assert s1["docs_added"] == 2
    assert s1["docs_total"] == 2

    s2 = memory_db.sync(
        db_path=db_path,
        memory_dir=tmp_path / "no-memory",
        data_dir=tmp_path / "no-data",
        rules_dirs=[dir_a, dir_b],
        include_transcripts=False,
    )
    assert s2["docs_added"] == 0
    assert s2["docs_updated"] == 0
    assert s2["docs_skipped"] == 2
    assert s2["docs_total"] == 2


def test_standalone_memory_db_zero_package_imports(tmp_path: Path) -> None:
    """Copy memory_db.py into an empty temp directory and run it with zero package imports."""
    isolated = tmp_path / "empty-dir"
    isolated.mkdir()
    standalone = isolated / "memory_db.py"
    shutil.copy2(REPO_ROOT / "lib" / "tstack" / "memory_db.py", standalone)

    env = {"PATH": "/usr/bin:/bin", "HOME": str(isolated)}
    proc = subprocess.run(
        [sys.executable, str(standalone), "--help"],
        cwd=str(isolated),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "snapshot" in proc.stdout
    assert "search" in proc.stdout


def test_v2_schema_unindexed_metadata_columns_not_matched_by_search(tmp_path: Path) -> None:
    mem_dir = tmp_path / "memory"
    (mem_dir / "nodes" / "zowner_meta").mkdir(parents=True)
    (mem_dir / "nodes" / "zowner_meta" / "AGENT.md").write_text(
        "# Actual Title\n\nBody mentions sapphire_payload only.\n",
        encoding="utf-8",
    )

    cursor_dir = tmp_path / "cursor-projects"
    chat_uuid = "abcdef01-2345-6789-abcd-ef0123456789"
    chat_dir = cursor_dir / "zproj_meta" / "agent-transcripts" / chat_uuid
    chat_dir.mkdir(parents=True)
    (chat_dir / f"{chat_uuid}.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"role": "user", "message": {"content": "hello emerald_payload"}}),
                json.dumps({"role": "assistant", "message": {"content": "reply topaz_payload"}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    db = tmp_path / "memory.db"
    memory_db.sync(
        db_path=db,
        memory_dir=mem_dir,
        data_dir=tmp_path / "no-data",
        rules_dirs=[],
        claude_dir=tmp_path / "no-claude",
        cursor_dir=cursor_dir,
    )

    conn = memory_db.connect(db, readonly=True)
    try:
        assert memory_db._get_schema_version(conn) == 2
        doc_fts_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'documents_fts'"
        ).fetchone()[0]
        assert "doc_key UNINDEXED" in doc_fts_sql
        assert "node_or_owner UNINDEXED" in doc_fts_sql

        msg_fts_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'messages_fts'"
        ).fetchone()[0]
        assert "conv_id UNINDEXED" in msg_fts_sql
        assert "role UNINDEXED" in msg_fts_sql
    finally:
        conn.close()

    # Metadata columns (doc_key, node_or_owner, conv_id, role) must NOT match FTS queries.
    assert memory_db.search("zowner_meta", db_path=db) == []
    assert memory_db.search("memory", db_path=db, scope="docs") == []
    assert memory_db.search("zproj_meta", db_path=db) == []
    assert memory_db.search("abcdef01", db_path=db) == []
    assert memory_db.search("assistant", db_path=db, scope="chats") == []
    assert memory_db.search("user", db_path=db, scope="chats") == []

    # Indexed columns (title, content, text) DO match with preserved snippet column indices.
    doc_hits = memory_db.search("sapphire_payload", db_path=db, scope="docs")
    assert len(doc_hits) == 1
    assert "<<sapphire_payload>>" in doc_hits[0]["snippet"]
    assert len(memory_db.search("Actual Title", db_path=db, scope="docs")) == 1

    chat_hits = memory_db.search("topaz_payload", db_path=db, scope="chats")
    assert len(chat_hits) == 1
    assert "<<topaz_payload>>" in chat_hits[0]["snippet"]


def _create_v1_db(db_path: Path) -> sqlite3.Connection:
    """Create a genuine v1 schema database (metadata columns indexed, schema_version=1)."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE kv_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE documents (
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
        );
        CREATE VIRTUAL TABLE documents_fts USING fts5(
            doc_key,
            title,
            node_or_owner,
            content,
            content='documents',
            content_rowid='rowid',
            tokenize='porter unicode61'
        );
        CREATE TRIGGER documents_ai AFTER INSERT ON documents BEGIN
            INSERT INTO documents_fts(rowid, doc_key, title, node_or_owner, content)
            VALUES (new.rowid, new.doc_key, new.title, new.node_or_owner, new.content);
        END;
        CREATE TRIGGER documents_ad AFTER DELETE ON documents BEGIN
            INSERT INTO documents_fts(documents_fts, rowid, doc_key, title, node_or_owner, content)
            VALUES ('delete', old.rowid, old.doc_key, old.title, old.node_or_owner, old.content);
        END;
        CREATE TRIGGER documents_au AFTER UPDATE ON documents BEGIN
            INSERT INTO documents_fts(documents_fts, rowid, doc_key, title, node_or_owner, content)
            VALUES ('delete', old.rowid, old.doc_key, old.title, old.node_or_owner, old.content);
            INSERT INTO documents_fts(rowid, doc_key, title, node_or_owner, content)
            VALUES (new.rowid, new.doc_key, new.title, new.node_or_owner, new.content);
        END;
        CREATE TABLE conversations (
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
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conv_id TEXT NOT NULL REFERENCES conversations(conv_id) ON DELETE CASCADE,
            seq INTEGER NOT NULL,
            role TEXT NOT NULL,
            text TEXT NOT NULL,
            tool_names TEXT,
            UNIQUE(conv_id, seq)
        );
        CREATE VIRTUAL TABLE messages_fts USING fts5(
            conv_id,
            role,
            text,
            content='messages',
            content_rowid='id',
            tokenize='porter unicode61'
        );
        CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
            INSERT INTO messages_fts(rowid, conv_id, role, text)
            VALUES (new.id, new.conv_id, new.role, new.text);
        END;
        CREATE TRIGGER messages_ad AFTER DELETE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, conv_id, role, text)
            VALUES ('delete', old.id, old.conv_id, old.role, old.text);
        END;
        CREATE TRIGGER messages_au AFTER UPDATE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, conv_id, role, text)
            VALUES ('delete', old.id, old.conv_id, old.role, old.text);
            INSERT INTO messages_fts(rowid, conv_id, role, text)
            VALUES (new.id, new.conv_id, new.role, new.text);
        END;
        INSERT INTO kv_meta VALUES ('schema_version', '1', '2026-12-01T00:00:00+00:00');
        INSERT INTO kv_meta VALUES ('created_at', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00');
        """
    )
    conn.commit()
    return conn


def test_v1_readonly_scoping_and_v1_to_v2_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Assemble synthetic secrets dynamically so test source has zero real-looking token literals.
    fake_ghp = "ghp_" + "v1secretToken99900011"
    fake_aws = "AKIA" + "IOSFODNN7EXAMPLE"
    fake_xoxb = "xoxb-" + "111-222-secret999"

    mem_dir = tmp_path / "memory"
    (mem_dir / "nodes" / "v1owner_only").mkdir(parents=True)
    secret_file = mem_dir / "nodes" / "v1owner_only" / "secret.md"
    clean_file = mem_dir / "nodes" / "v1owner_only" / "clean.md"
    secret_raw = f"# Key {fake_ghp}\n\nBody foo-bar with {fake_aws} and ruby_v1.\n"
    clean_raw = "# Clean Doc\n\nSafe body onyx_v1.\n"
    secret_file.write_text(secret_raw, encoding="utf-8")
    clean_file.write_text(clean_raw, encoding="utf-8")
    st_secret = secret_file.stat()
    st_clean = clean_file.stat()

    db = tmp_path / "v1.db"
    v1_conn = _create_v1_db(db)
    try:
        v1_conn.execute(
            """
            INSERT INTO documents VALUES (
                'memory/nodes/v1owner_only/secret.md', 'memory', 'node', 'v1owner_only',
                'nodes/v1owner_only/secret.md', ?, ?, ?,
                'sha_secret_orig', ?, ?, '2026-12-01T00:00:00+00:00'
            )
            """,
            (str(secret_file), f"Key {fake_ghp}", secret_raw, int(st_secret.st_size), int(st_secret.st_mtime_ns)),
        )
        v1_conn.execute(
            """
            INSERT INTO documents VALUES (
                'memory/nodes/v1owner_only/clean.md', 'memory', 'node', 'v1owner_only',
                'nodes/v1owner_only/clean.md', ?, 'Clean Doc', ?,
                'sha_clean_orig', ?, ?, '2026-12-01T00:00:00+00:00'
            )
            """,
            (str(clean_file), clean_raw, int(st_clean.st_size), int(st_clean.st_mtime_ns)),
        )
        v1_conn.execute(
            """
            INSERT INTO conversations VALUES (
                'cursor/v1proj_only/uuid-1', 'v1proj_only', 'uuid-1', NULL, 0, '/fake/chat.jsonl',
                'Using https://alice:superpass@db.example.com/app', 2, 1, 1, 'success',
                123, 456, 'sha_conv_orig', '2026-12-01T00:00:00+00:00'
            )
            """
        )
        v1_conn.execute(
            "INSERT INTO messages(conv_id, seq, role, text, tool_names) VALUES ('cursor/v1proj_only/uuid-1', 1, 'user', ?, NULL)",
            (f"Token {fake_xoxb} and garnet_v1",),
        )
        v1_conn.execute(
            "INSERT INTO messages(conv_id, seq, role, text, tool_names) VALUES ('cursor/v1proj_only/uuid-1', 2, 'assistant', ?, NULL)",
            ("Clean reply pearl_v1",),
        )
        v1_conn.commit()
    finally:
        v1_conn.close()

    # 1. Read-only queries against unmigrated v1 DB must not mutate it and must not match metadata columns.
    assert memory_db.get_status(db)["schema_version"] == 1
    assert memory_db.search("v1owner_only", db_path=db) == []
    assert memory_db.search("v1proj_only", db_path=db) == []
    assert memory_db.search("assistant", db_path=db, scope="chats") == []
    assert len(memory_db.search("ruby_v1", db_path=db, scope="docs")) == 1
    v1_chat_hits = memory_db.search("garnet_v1", db_path=db, scope="chats")
    assert len(v1_chat_hits) == 1
    assert "<<garnet_v1>>" in v1_chat_hits[0]["snippet"]
    # Punctuation + OR fallback on unmigrated v1 DB also stays scoped away from metadata.
    assert len(memory_db.search("foo-bar OR missing_xyz", db_path=db, scope="docs")) == 1
    # Explicit column filter still works on v1 DB.
    assert len(memory_db.search("title:Clean", db_path=db, scope="docs")) == 1
    assert memory_db.get_status(db)["schema_version"] == 1

    # 2. Failed migration rolls back atomically (DB stays intact at v1).
    real_scrub_in_place = memory_db._scrub_existing_rows_in_place

    def boom(_conn: sqlite3.Connection) -> None:
        raise RuntimeError("simulated mid-migration crash")

    monkeypatch.setattr(memory_db, "_scrub_existing_rows_in_place", boom)
    with pytest.raises(RuntimeError, match="simulated mid-migration crash"):
        memory_db.connect(db, readonly=False)
    monkeypatch.setattr(memory_db, "_scrub_existing_rows_in_place", real_scrub_in_place)
    assert memory_db.get_status(db)["schema_version"] == 1
    assert len(memory_db.search("ruby_v1", db_path=db, scope="docs")) == 1

    # 3. Successful write-connect upgrades v1 -> v2 in place.
    conn = memory_db.connect(db, readonly=False)
    try:
        assert memory_db._get_schema_version(conn) == 2
        conn.execute("INSERT INTO documents_fts(documents_fts) VALUES('integrity-check')")
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")

        # Secrets scrubbed in-place while sha256/size_bytes/mtime_ns stayed intact.
        sec_doc = conn.execute(
            "SELECT title, content, sha256, size_bytes, mtime_ns FROM documents WHERE doc_key = ?",
            ("memory/nodes/v1owner_only/secret.md",),
        ).fetchone()
        assert fake_ghp not in sec_doc["title"]
        assert "[REDACTED]" in sec_doc["title"]
        assert fake_aws not in sec_doc["content"]
        assert sec_doc["sha256"] == "sha_secret_orig"
        assert int(sec_doc["size_bytes"]) == int(st_secret.st_size)
        assert int(sec_doc["mtime_ns"]) == int(st_secret.st_mtime_ns)

        clean_doc = conn.execute(
            "SELECT title, content, sha256 FROM documents WHERE doc_key = ?",
            ("memory/nodes/v1owner_only/clean.md",),
        ).fetchone()
        assert clean_doc["content"] == clean_raw
        assert clean_doc["sha256"] == "sha_clean_orig"

        conv_row = conn.execute(
            "SELECT first_user_preview, sha256, size_bytes, mtime_ns FROM conversations WHERE conv_id = ?",
            ("cursor/v1proj_only/uuid-1",),
        ).fetchone()
        assert "superpass" not in conv_row["first_user_preview"]
        assert "https://[REDACTED]@db.example.com/app" in conv_row["first_user_preview"]
        assert conv_row["sha256"] == "sha_conv_orig"
        assert int(conv_row["size_bytes"]) == 123
        assert int(conv_row["mtime_ns"]) == 456

        msg1 = conn.execute(
            "SELECT text FROM messages WHERE conv_id = 'cursor/v1proj_only/uuid-1' AND seq = 1"
        ).fetchone()["text"]
        assert fake_xoxb not in msg1
        assert "[REDACTED]" in msg1

        # Re-running ensure_schema on v2 is an idempotent no-op.
        memory_db.ensure_schema(conn)
        assert memory_db._get_schema_version(conn) == 2
    finally:
        conn.close()

    # Scrubbed secrets are gone from rebuilt FTS indexes, and metadata columns remain unindexed.
    assert memory_db.search(fake_aws, db_path=db) == []
    assert memory_db.search(fake_ghp, db_path=db) == []
    assert memory_db.search(fake_xoxb, db_path=db) == []
    assert memory_db.search("v1owner_only", db_path=db) == []
    assert memory_db.search("v1proj_only", db_path=db) == []
    assert len(memory_db.search("ruby_v1", db_path=db)) == 1
    assert len(memory_db.search("garnet_v1", db_path=db)) == 1

    # Incremental sync after migration still skips unchanged files via preserved size/mtime.
    read_calls: List[Path] = []
    real_read = memory_db._read_text_and_sha
    monkeypatch.setattr(
        memory_db, "_read_text_and_sha", lambda p: (read_calls.append(p) or real_read(p))
    )
    sync_res = memory_db.sync(
        db_path=db,
        memory_dir=mem_dir,
        data_dir=tmp_path / "no-data",
        rules_dirs=[],
        include_transcripts=False,
    )
    assert sync_res["docs_skipped"] == 2
    assert sync_res["changed"] == 0
    assert read_calls == []


def test_v1_to_v2_migration_on_empty_v1_db_and_savepoint_path(tmp_path: Path) -> None:
    db = tmp_path / "empty_v1.db"
    v1_conn = _create_v1_db(db)
    v1_conn.close()

    # Exercise SAVEPOINT branch when caller already holds an open transaction.
    raw_conn = sqlite3.connect(str(db))
    raw_conn.row_factory = sqlite3.Row
    try:
        raw_conn.execute("INSERT INTO kv_meta VALUES ('caller_tx', '1', '2026-12-01T00:00:00+00:00')")
        assert raw_conn.in_transaction
        memory_db.ensure_schema(raw_conn)
        raw_conn.commit()
        assert memory_db._get_schema_version(raw_conn) == 2
        raw_conn.execute("INSERT INTO documents_fts(documents_fts) VALUES('integrity-check')")
        raw_conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
    finally:
        raw_conn.close()


def test_ensure_schema_does_not_downgrade_newer_schema_version(tmp_path: Path) -> None:
    db = tmp_path / "future_schema.db"
    conn = memory_db.connect(db)
    try:
        conn.execute("UPDATE kv_meta SET value = '99' WHERE key = 'schema_version'")
        conn.commit()

        # Fast path leaves schema_version=99 untouched.
        memory_db.ensure_schema(conn)
        assert memory_db._get_schema_version(conn) == 99

        # Even if a missing index forces ensure_schema into the write transaction,
        # schema_version must NOT be downgraded from 99 to SCHEMA_VERSION.
        conn.execute("DROP INDEX idx_messages_conv_seq")
        conn.commit()
        memory_db.ensure_schema(conn)
        assert memory_db._get_schema_version(conn) == 99
        indexes = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert "idx_messages_conv_seq" in indexes
    finally:
        conn.close()


def test_search_cross_table_rrf_interleaves_docs_and_chats_with_doc_tiebreak(tmp_path: Path) -> None:
    db = tmp_path / "rrf.db"
    conn = memory_db.connect(db)
    try:
        # Insert 3 matching docs (small table -> smaller-magnitude BM25 scores).
        for idx, reps in [(1, 5), (2, 2), (3, 1)]:
            body = " ".join(["rrf_needle"] * reps + ["padding"] * 10)
            conn.execute(
                """
                INSERT INTO documents VALUES (
                    ?, 'memory', 'doc', NULL, ?, '/fake/d', ?, ?, '0', 10, 1, '2026-12-10'
                )
                """,
                (f"memory/doc{idx}.md", f"doc{idx}.md", f"Doc {idx}", body),
            )

        # Insert 250 filler chat messages + 3 matching conversations so chat IDF/BM25
        # magnitude is much larger (more negative) than doc BM25.
        conn.execute(
            """
            INSERT INTO conversations VALUES (
                'cursor/p/filler', 'p', 'filler', NULL, 0, '', 'filler', 250, 250, 0, NULL, 10, 1, '0', '2026-12-10'
            )
            """
        )
        conn.executemany(
            "INSERT INTO messages(conv_id, seq, role, text, tool_names) VALUES ('cursor/p/filler', ?, 'user', ?, NULL)",
            [(i, f"unrelated background chatter number {i}") for i in range(1, 251)],
        )
        for idx, reps in [(1, 5), (2, 2), (3, 1)]:
            cid = f"cursor/p/chat{idx}"
            conn.execute(
                """
                INSERT INTO conversations VALUES (
                    ?, 'p', ?, NULL, 0, '', 'preview', 1, 1, 0, NULL, 10, 1, '0', '2026-12-10'
                )
                """,
                (cid, f"chat{idx}"),
            )
            text = " ".join(["rrf_needle"] * reps + ["padding"] * 10)
            conn.execute(
                "INSERT INTO messages(conv_id, seq, role, text, tool_names) VALUES (?, 1, 'user', ?, NULL)",
                (cid, text),
            )
        conn.commit()
    finally:
        conn.close()

    docs_only = memory_db.search("rrf_needle", db_path=db, scope="docs", limit=10)
    chats_only = memory_db.search("rrf_needle", db_path=db, scope="chats", limit=10)
    assert [r["key"] for r in docs_only] == ["memory/doc1.md", "memory/doc2.md", "memory/doc3.md"]
    assert [r["key"] for r in chats_only] == ["cursor/p/chat1", "cursor/p/chat2", "cursor/p/chat3"]
    # Confirm raw chat BM25 is indeed much more negative than raw doc BM25.
    assert chats_only[-1]["bm25_score"] < docs_only[0]["bm25_score"]

    # RRF merges fairly: curated doc wins each rank tie.
    merged = memory_db.search("rrf_needle", db_path=db, scope="all", limit=6)
    assert [(r["kind"], r["key"]) for r in merged] == [
        ("doc", "memory/doc1.md"),
        ("chat", "cursor/p/chat1"),
        ("doc", "memory/doc2.md"),
        ("chat", "cursor/p/chat2"),
        ("doc", "memory/doc3.md"),
        ("chat", "cursor/p/chat3"),
    ]
    assert merged[0]["rrf_score"] == pytest.approx(1.0 / 61)
    assert merged[1]["rrf_score"] == pytest.approx(1.0 / 61)
    assert merged[2]["rrf_score"] == pytest.approx(1.0 / 62)
    assert merged[0]["score"] == merged[0]["bm25_score"]


def test_search_deduplicates_single_conversation_across_many_matching_messages(tmp_path: Path) -> None:
    db = tmp_path / "dedup.db"
    conn = memory_db.connect(db)
    try:
        for cid, uuid_val, turns in [
            ("cursor/p/huge", "huge", 200),
            ("cursor/p/small", "small", 1),
            ("cursor/p/tied", "tied", 5),
        ]:
            conn.execute(
                """
                INSERT INTO conversations VALUES (
                    ?, 'p', ?, NULL, 0, '', 'prev', ?, ?, 0, NULL, 10, 1, '0', '2026-12-10'
                )
                """,
                (cid, uuid_val, turns, turns),
            )
        # Conversation `cursor/p/huge` has 200 matching messages, with seq=75 being strongest.
        huge_msgs = []
        for seq in range(1, 201):
            if seq == 75:
                txt = "dedup_zebra dedup_zebra dedup_zebra dedup_zebra best"
            else:
                txt = f"dedup_zebra routine turn {seq} with extra filler words"
            huge_msgs.append(("cursor/p/huge", seq, "user", txt, None))
        conn.executemany(
            "INSERT INTO messages(conv_id, seq, role, text, tool_names) VALUES (?, ?, ?, ?, ?)",
            huge_msgs,
        )
        # Conversation `cursor/p/small` has 1 matching message.
        conn.execute(
            "INSERT INTO messages(conv_id, seq, role, text, tool_names) VALUES ('cursor/p/small', 1, 'user', ?, NULL)",
            ("dedup_zebra single occurrence in distinct chat with filler words",),
        )
        # Conversation `cursor/p/tied` has 5 identical matching messages -> must pick lowest seq=1.
        conn.executemany(
            "INSERT INTO messages(conv_id, seq, role, text, tool_names) VALUES ('cursor/p/tied', ?, 'user', ?, NULL)",
            [(seq, "dedup_zebra identical tie message") for seq in range(1, 6)],
        )
        conn.commit()
    finally:
        conn.close()

    hits = memory_db.search("dedup_zebra", db_path=db, scope="chats", limit=3)
    assert len(hits) == 3
    by_conv = {h["conv_id"]: h for h in hits}
    assert set(by_conv) == {"cursor/p/huge", "cursor/p/small", "cursor/p/tied"}
    assert by_conv["cursor/p/huge"]["seq"] == 75
    assert "<<dedup_zebra>>" in by_conv["cursor/p/huge"]["snippet"]
    assert by_conv["cursor/p/tied"]["seq"] == 1

    # LIMIT applies AFTER deduplication: limit=2 returns 2 distinct conversations.
    top2 = memory_db.search("dedup_zebra", db_path=db, scope="chats", limit=2)
    assert len(top2) == 2
    assert len({h["conv_id"] for h in top2}) == 2


def test_chat_search_snippets_normal_fallback_and_v1_readonly(tmp_path: Path) -> None:
    # v2 DB: normal query + fallback-sanitized punctuation/OR query both populate <<...>> snippets.
    v2_db = tmp_path / "chat_snip_v2.db"
    conn = memory_db.connect(v2_db)
    try:
        conn.execute(
            """
            INSERT INTO conversations VALUES (
                'cursor/proj/c1', 'proj', 'c1', NULL, 0, '', 'prev', 2, 1, 1, 'success',
                10, 1, '0', '2026-12-10'
            )
            """
        )
        conn.execute(
            "INSERT INTO messages(conv_id, seq, role, text, tool_names) VALUES ('cursor/proj/c1', 1, 'user', ?, NULL)",
            ("Investigate alpha-beta/gamma pipeline crash with opal_normal_tok",),
        )
        conn.execute(
            "INSERT INTO messages(conv_id, seq, role, text, tool_names) VALUES ('cursor/proj/c1', 2, 'assistant', ?, NULL)",
            ("Unrelated follow-up message",),
        )
        conn.commit()
    finally:
        conn.close()

    normal_hits = memory_db.search("opal_normal_tok", db_path=v2_db, scope="chats")
    assert len(normal_hits) == 1
    assert "<<opal_normal_tok>>" in normal_hits[0]["snippet"]

    fallback_hits = memory_db.search(
        "alpha-beta/gamma OR missing_nonexistent_tok", db_path=v2_db, scope="chats"
    )
    assert len(fallback_hits) == 1
    assert "<<" in fallback_hits[0]["snippet"] and ">>" in fallback_hits[0]["snippet"]
    assert "alpha" in fallback_hits[0]["snippet"]

    # v1 DB (read-only): both normal and fallback-sanitized v1 column-scoped queries populate snippets.
    v1_db = tmp_path / "chat_snip_v1.db"
    v1_conn = _create_v1_db(v1_db)
    try:
        v1_conn.execute(
            """
            INSERT INTO conversations VALUES (
                'cursor/v1meta_proj/c1', 'v1meta_proj', 'c1', NULL, 0, '', 'prev', 1, 1, 0, 'success',
                10, 1, '0', '2026-12-10'
            )
            """
        )
        v1_conn.execute(
            "INSERT INTO messages(conv_id, seq, role, text, tool_names) VALUES ('cursor/v1meta_proj/c1', 1, 'user', ?, NULL)",
            ("Found foo-bar/baz issue alongside beryl_v1_tok",),
        )
        v1_conn.commit()
    finally:
        v1_conn.close()

    v1_normal = memory_db.search("beryl_v1_tok", db_path=v1_db, scope="chats")
    assert len(v1_normal) == 1
    assert "<<beryl_v1_tok>>" in v1_normal[0]["snippet"]

    v1_fallback = memory_db.search(
        "foo-bar/baz OR nonexistent_v1_tok", db_path=v1_db, scope="chats"
    )
    assert len(v1_fallback) == 1
    assert "<<" in v1_fallback[0]["snippet"] and ">>" in v1_fallback[0]["snippet"]
    assert "foo" in v1_fallback[0]["snippet"]
    assert memory_db.search("v1meta_proj", db_path=v1_db, scope="chats") == []
    assert memory_db.get_status(v1_db)["schema_version"] == 1


def test_sanitize_fts_query_preserves_or_phrases_and_handles_dangling_operators(tmp_path: Path) -> None:
    cases = [
        ("", ""),
        ("   ", ""),
        ("+++", ""),
        ('""', ""),
        ('"+++"', ""),
        ("OR", ""),
        ("AND NOT", ""),
        ("OR AND OR", ""),
        ("foo-bar", '"foo-bar"'),
        ("a/b.py", '"a/b.py"'),
        ("err:500", '"err:500"'),
        ("foo?", '"foo?"'),
        ('"exact phrase"', '"exact phrase"'),
        ('"exact phrase" OR foo-bar', '"exact phrase" OR "foo-bar"'),
        ("foo-bar OR a/b.py", '"foo-bar" OR "a/b.py"'),
        ("foo-bar AND err:500", '"foo-bar" AND "err:500"'),
        ("foo-bar NOT baz-qux", '"foo-bar" NOT "baz-qux"'),
        ("foo AND NOT bar", '"foo" NOT "bar"'),
        ("OR foo", '"foo"'),
        ("foo OR", '"foo"'),
        ("NOT foo", '"foo"'),
        ("foo NOT", '"foo"'),
        ("foo OR OR bar", '"foo" OR "bar"'),
        ("foo OR +++", '"foo"'),
        ("+++ OR bar", '"bar"'),
        ('"unclosed portable', '"unclosed" "portable"'),
        ('"unclosed OR bar', '"unclosed" OR "bar"'),
        ('"hello ""world"""', '"hello world"'),
        ('"OR" OR "AND"', '"OR" OR "AND"'),
        ("foo or bar", '"foo" "or" "bar"'),
        ("(foo-bar OR baz)", '"foo-bar" OR "baz"'),
        ("(OR foo)", '"foo"'),
    ]
    for raw, expected in cases:
        assert memory_db.sanitize_fts_query(raw) == expected, f"raw={raw!r}"

    mem_dir = tmp_path / "memory"
    (mem_dir / "nodes" / "infra").mkdir(parents=True)
    (mem_dir / "nodes" / "infra" / "journal.md").write_text(
        "# Infra\n\nObserved foo-bar pipeline latency spike.\n", encoding="utf-8"
    )
    data_dir = tmp_path / "data"
    (data_dir / "tasks" / "2026-12-10-alpha").mkdir(parents=True)
    (data_dir / "tasks" / "2026-12-10-alpha" / "brief.md").write_text(
        "# Brief\n\nExtra sibling note mentioning memory_db.py.\n", encoding="utf-8"
    )
    db = tmp_path / "fts.db"
    memory_db.sync(
        db_path=db,
        memory_dir=mem_dir,
        data_dir=data_dir,
        rules_dirs=[],
        include_transcripts=False,
    )

    # Every sanitized output executes cleanly in SQLite FTS5 without OperationalError.
    for raw, _ in cases:
        memory_db.search(raw, db_path=db)

    # End-to-end OR preservation when punctuation triggers fallback.
    or_hits = memory_db.search("foo-bar OR nonexistent_omega_999", db_path=db, scope="docs")
    assert any(h["key"] == "memory/nodes/infra/journal.md" for h in or_hits)

    both_or = memory_db.search("foo-bar OR memory_db.py", db_path=db, scope="docs")
    keys = {h["key"] for h in both_or}
    assert "memory/nodes/infra/journal.md" in keys
    assert "swarm/tasks/2026-12-10-alpha/brief.md" in keys

    phrase_or = memory_db.search(
        '"pipeline latency" OR "Extra sibling"', db_path=db, scope="docs"
    )
    phrase_keys = {h["key"] for h in phrase_or}
    assert "memory/nodes/infra/journal.md" in phrase_keys
    assert "swarm/tasks/2026-12-10-alpha/brief.md" in phrase_keys

    not_hits = memory_db.search("foo-bar NOT latency", db_path=db, scope="docs")
    assert not any(h["key"] == "memory/nodes/infra/journal.md" for h in not_hits)


def test_show_default_chat_limit_all_flag_and_doc_untruncated(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    long_doc_lines = [f"line {i}" for i in range(1, 251)]
    (mem_dir / "long.md").write_text("# Long Doc\n" + "\n".join(long_doc_lines) + "\n", encoding="utf-8")

    cursor_dir = tmp_path / "cursor-projects"
    chat_uuid = "33333333-4444-5555-6666-777777777777"
    chat_dir = cursor_dir / "proj-big" / "agent-transcripts" / chat_uuid
    chat_dir.mkdir(parents=True)
    jsonl_lines = [
        json.dumps({"role": "user" if i % 2 else "assistant", "message": {"content": f"msg number {i}"}})
        for i in range(1, 251)
    ]
    (chat_dir / f"{chat_uuid}.jsonl").write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")

    db = tmp_path / "show_limit.db"
    memory_db.sync(
        db_path=db,
        memory_dir=mem_dir,
        data_dir=tmp_path / "no-data",
        rules_dirs=[],
        claude_dir=tmp_path / "no-claude",
        cursor_dir=cursor_dir,
    )

    conv_id = f"cursor/proj-big/{chat_uuid}"
    # Default show() caps chats at DEFAULT_SHOW_MESSAGES_LIMIT (200).
    default_chat = memory_db.show(conv_id, db_path=db)
    assert len(default_chat["messages"]) == memory_db.DEFAULT_SHOW_MESSAGES_LIMIT == 200
    assert default_chat["turn_count"] == 250
    assert default_chat["truncated"] is True
    rendered = memory_db.format_show(default_chat)
    assert "showing 200 of 250 messages; pass --limit N or --all" in rendered

    # Explicit --limit overrides default.
    lim_chat = memory_db.show(conv_id, db_path=db, limit=15)
    assert len(lim_chat["messages"]) == 15
    assert lim_chat["truncated"] is True
    assert "showing 15 of 250 messages" in memory_db.format_show(lim_chat)

    # show_all=True fetches all messages without truncation.
    all_chat = memory_db.show(conv_id, db_path=db, show_all=True)
    assert len(all_chat["messages"]) == 250
    assert all_chat["truncated"] is False
    assert "truncated" not in memory_db.format_show(all_chat)

    # Combining limit and show_all raises MemoryDBError.
    with pytest.raises(memory_db.MemoryDBError, match="cannot be combined"):
        memory_db.show(conv_id, db_path=db, limit=10, show_all=True)

    # Documents stay untruncated by default unless --limit is passed.
    doc = memory_db.show("memory/long.md", db_path=db)
    assert doc["truncated"] is False
    assert "line 250" in doc["content"]
    doc_lim = memory_db.show("memory/long.md", db_path=db, limit=10)
    assert doc_lim["truncated"] is True
    assert len(doc_lim["content"].splitlines()) == 10

    # `swarm memory show` CLI flags via cli.main(): default truncates, --all prints message 250.
    assert cli.main(["memory", "show", conv_id, "--db", str(db)]) == 0
    cli_default = capsys.readouterr().out
    assert "showing 200 of 250 messages; pass --limit N or --all" in cli_default
    assert "msg number 250" not in cli_default

    assert cli.main(["memory", "show", conv_id, "--all", "--db", str(db)]) == 0
    cli_all = capsys.readouterr().out
    assert "msg number 250" in cli_all
    assert "pass --limit N or --all" not in cli_all

    # Standalone memory_db.main() CLI also supports --all.
    assert memory_db.main(["show", conv_id, "--all", "--db", str(db)]) == 0
    standalone_all = capsys.readouterr().out
    assert "msg number 250" in standalone_all
    assert "pass --limit N or --all" not in standalone_all

    # export_memory(include_chats=True) remains completely untruncated.
    exp_dir = tmp_path / "exp-big"
    memory_db.export_memory(exp_dir, db_path=db, include_chats=True)
    exported_chat = (exp_dir / "chats" / "proj-big" / f"{chat_uuid}.md").read_text(encoding="utf-8")
    assert "msg number 250" in exported_chat
    assert "pass --limit N or --all" not in exported_chat


def test_ingest_secret_scrubbing_docs_chats_export_and_snapshot(tmp_path: Path) -> None:
    # Assemble synthetic secrets dynamically so test source itself passes clean-room token scanners.
    tok_akia = "AKIA" + "IOSFODNN7EXAMPLE"
    tok_asia = "ASIA" + "1234567890ABCDEF"
    tok_xoxb = "xoxb-" + "123456-789012-abcdef"
    tok_xapp = "xapp-" + "1-A0123-456789-deadbeef"
    tok_ghp = "ghp_" + "1234567890abcdefXYZ99"
    tok_gho = "gho_" + "1234567890abcdefXYZ99"
    tok_ghu = "ghu_" + "1234567890abcdefXYZ99"
    tok_ghs = "ghs_" + "1234567890abcdefXYZ99"
    tok_ghr = "ghr_" + "1234567890abcdefXYZ99"
    tok_ghpat = "github_" + "pat_11ABCDEF_0123456789abcdef"
    tok_sk_ant = "sk-" + "ant-api03-secretvalue12345"
    tok_sk_proj = "sk-" + "proj-openaisecret987654321"
    tok_sk_plain = "sk-" + "1234567890abcdefghij"
    tok_jwt = "eyJhbGciOiJIUzI1NiJ9" + ".secret.sig"

    secret_samples = [
        ("aws_akia", f"key {tok_akia} here", tok_akia),
        ("aws_asia", f"temp {tok_asia} end", tok_asia),
        ("slack_xoxb", f"tok {tok_xoxb}", tok_xoxb),
        ("slack_xapp", f"app {tok_xapp}", tok_xapp),
        ("gh_ghp", tok_ghp, tok_ghp),
        ("gh_gho", tok_gho, tok_gho),
        ("gh_ghu", tok_ghu, tok_ghu),
        ("gh_ghs", tok_ghs, tok_ghs),
        ("gh_ghr", tok_ghr, tok_ghr),
        ("gh_pat", tok_ghpat, tok_ghpat),
        ("anthropic", tok_sk_ant, tok_sk_ant),
        ("openai", tok_sk_proj, tok_sk_proj),
        ("openai_plain", tok_sk_plain, tok_sk_plain),
        ("bearer", f'{{"Authorization": "Bearer {tok_jwt}"}}', tok_jwt),
        (
            "pem_block",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEAsecret\n-----END RSA PRIVATE KEY-----",
            "MIIEpAIBAAKCAQEAsecret",
        ),
        ("pem_hdr", "-----BEGIN OPENSSH PRIVATE KEY-----", "BEGIN OPENSSH PRIVATE KEY"),
        ("url_https", "https://alice:hunter2@example.com/org/repo", "hunter2"),
        ("url_pg", "postgres://admin:pgsecret99@db.example.com:5432/prod", "pgsecret99"),
        ("url_redis", "redis://:redissecret@cache.local:6379/0", "redissecret"),
    ]
    for label, text, raw_secret in secret_samples:
        scrubbed = memory_db.scrub_secrets(text)
        assert raw_secret not in scrubbed, f"{label} leaked {raw_secret!r} in {scrubbed!r}"
        assert memory_db.scrub_secrets(scrubbed) == scrubbed, f"{label} not idempotent"

    # Bearer inside JSON preserves surrounding quote for real 20+-char tokens.
    long_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    assert (
        memory_db.scrub_secrets(f'{{"auth": "Bearer {long_jwt}"}}')
        == '{"auth": "Bearer [REDACTED]"}'
    )
    # Non-secrets (including ordinary prose with bearer/sk- prefixes) remain completely intact.
    for safe_text in [
        "https://example.com/user@domain.com",
        "ssh://git@github.com/org/repo.git",
        "task-123 and disk-0 are fine",
        "The water bearer moves slowly across the frame.",
        "Use a bearer token for auth.",
        'f"Bearer {token}"',
        "sk-learn",
        "sk-1",
    ]:
        assert memory_db.scrub_secrets(safe_text) == safe_text

    # End-to-end ingest + export + snapshot verification across docs, Claude, Cursor, compaction.
    tok_title = "sk-" + "ant-api03-titleSecret99012345"
    tok_doc_xapp = "xapp-" + "1-A1-2-tok999888"
    tok_doc_jwt = "eyJhbGciOiJIUzI1NiJ9" + ".mySecretJwt42"
    tok_cur_xoxp = "xoxp-" + "999-888-secretkey"
    tok_cur_sk = "sk-" + "liveKey1234567890abcdef"
    tok_comp_asia = "ASIA" + "9876543210FEDCBA"
    tok_comp_pat = "github_" + "pat_99secret0123456789ab"
    tok_claude_ghr = "ghr_" + "claudeRefreshTok889900"

    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    (mem_dir / "leaks.md").write_text(
        f"# Incident {tok_title}\n\n"
        f"Found {tok_akia}, {tok_ghu}, {tok_doc_xapp}, "
        f"Bearer {tok_doc_jwt}, and https://bob:bobpass@git.example.com/repo.\n"
        "-----BEGIN EC PRIVATE KEY-----\nSUPERSECRETKEYBODY\n-----END EC PRIVATE KEY-----\n",
        encoding="utf-8",
    )

    claude_dir = tmp_path / "claude-projects"
    cproj = claude_dir / "-work-sec"
    cproj.mkdir(parents=True)
    (cproj / "csess.jsonl").write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": f"Claude token {tok_claude_ghr}"}})
        + "\n",
        encoding="utf-8",
    )

    cursor_dir = tmp_path / "cursor-projects"
    chat_uuid = "44444444-5555-6666-7777-888888888888"
    chat_dir = cursor_dir / "proj-sec" / "agent-transcripts" / chat_uuid
    (chat_dir / "compaction").mkdir(parents=True)
    # Place URL credential across the 200-char preview boundary to verify scrubbing runs before preview truncation.
    prefix = "x" * 185 + " "
    (chat_dir / f"{chat_uuid}.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "role": "user",
                        "message": {
                            "content": prefix + f"https://carol:carolpass@db.example.com/db and {tok_ghr}"
                        },
                    }
                ),
                json.dumps(
                    {
                        "role": "assistant",
                        "message": {
                            "content": f"Rotated {tok_cur_xoxp} and {tok_cur_sk}"
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (chat_dir / "compaction" / "seg0.md").write_text(
        f"Compacted summary had {tok_comp_asia} and {tok_comp_pat}.\n",
        encoding="utf-8",
    )

    db = tmp_path / "sec.db"
    memory_db.sync(
        db_path=db,
        memory_dir=mem_dir,
        data_dir=tmp_path / "no-data",
        rules_dirs=[],
        claude_dir=claude_dir,
        cursor_dir=cursor_dir,
    )

    leaked_tokens = [
        tok_title,
        tok_akia,
        tok_ghu,
        tok_doc_xapp,
        "mySecretJwt42",
        "bobpass",
        "SUPERSECRETKEYBODY",
        "carolpass",
        tok_ghr,
        tok_cur_xoxp,
        tok_cur_sk,
        tok_comp_asia,
        tok_comp_pat,
        tok_claude_ghr,
    ]
    doc = memory_db.show("memory/leaks.md", db_path=db)
    claude_conv = memory_db.show("claude/-work-sec/csess", db_path=db)
    conv = memory_db.show(f"cursor/proj-sec/{chat_uuid}", db_path=db)
    comp = memory_db.show(f"cursor/proj-sec/{chat_uuid}/compaction/seg0", db_path=db)
    combined_db_text = "\n".join(
        [
            doc["title"],
            doc["content"],
            claude_conv["first_user_preview"] or "",
            *(m["text"] for m in claude_conv["messages"]),
            conv["first_user_preview"] or "",
            *(m["text"] for m in conv["messages"]),
            comp["first_user_preview"] or "",
            *(m["text"] for m in comp["messages"]),
        ]
    )
    for tok in leaked_tokens:
        assert tok not in combined_db_text, f"secret {tok!r} leaked into DB"
        assert memory_db.search(tok, db_path=db) == [], f"secret {tok!r} searchable in FTS"

    # Export and snapshot work cleanly and contain zero raw secrets.
    exp_dir = tmp_path / "sec-export"
    exp_res = memory_db.export_memory(exp_dir, db_path=db, include_chats=True)
    assert exp_res["docs_exported"] == 1
    assert exp_res["chats_exported"] == 3
    exported_blob = "\n".join(
        p.read_text(encoding="utf-8") for p in exp_dir.rglob("*") if p.is_file()
    )
    for tok in leaked_tokens:
        assert tok not in exported_blob, f"secret {tok!r} leaked into export"

    snap_path = tmp_path / "sec-snap.db"
    snap_res = memory_db.snapshot(snap_path, db_path=db)
    assert snap_res["integrity"] == "ok"
    assert snap_res["documents"] == 1
    assert snap_res["conversations"] == 3
    assert memory_db.get_status(snap_path)["schema_version"] == 2


def test_scrub_secrets_url_regex_linear_runtime() -> None:
    adversarial = "http://" + "a:" * 20000
    started = time.monotonic()
    result = memory_db.scrub_secrets(adversarial)
    elapsed = time.monotonic() - started
    assert result == adversarial
    assert elapsed < 0.5, f"scrub_secrets took {elapsed:.3f}s on adversarial URL input"
