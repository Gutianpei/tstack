"""Tests for lib/tstack/db.py (swarm.db SQLite WAL store, seen state, read-only swarm sql)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict

import pytest

from tstack import cli, db, tasks


def _write_task_file(data_dir: Path, task_id: str, owner: str, status: str,
                     *, updated: str, title: str = "Demo task", question: str = "",
                     recommend: str = "", result_text: str = "") -> Path:
    folder = data_dir / "tasks" / task_id
    folder.mkdir(parents=True, exist_ok=True)
    q_block = f"Question: {question}\nRecommend: {recommend}" if question else "None."
    task_md = (
        f"---\n"
        f"id: {task_id}\n"
        f"title: {title}\n"
        f"status: {status}\n"
        f"owner: {owner}\n"
        f"created: {updated}\n"
        f"updated: {updated}\n"
        f"waiting_since: {updated if status == 'waiting-on-you' else ''}\n"
        f"source: pane\n"
        f"gpus:\n"
        f"ports:\n"
        f"---\n\n"
        f"## Request\n\n> test\n\n"
        f"## Question for user\n\n"
        f"{q_block}\n"
    )
    (folder / "task.md").write_text(task_md, encoding="utf-8")
    if result_text:
        (folder / "result.md").write_text(result_text, encoding="utf-8")
    return folder


def test_sync_from_files_and_status(tstack_env: Dict[str, Path]) -> None:
    data_dir = tstack_env["data_dir"]
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    _write_task_file(data_dir, "2026-12-10-build-api", "backend", "running", updated=now)
    _write_task_file(
        data_dir,
        "2026-12-10-ask-schema",
        "backend",
        "waiting-on-you",
        updated=now,
        question="Keep v1 column?",
        recommend="Yes, deprecate in v2",
    )

    ny_dir = data_dir / "needs-you"
    ny_dir.mkdir(parents=True, exist_ok=True)
    (ny_dir / "deploy-gate.md").write_text(
        "# Needs you: approve deploy\n\nOwner: backend\nQuestion: Ready to tag?\n",
        encoding="utf-8",
    )

    res_dir = data_dir / "reservations"
    res_dir.mkdir(parents=True, exist_ok=True)
    (res_dir / "gpu-0.json").write_text(
        json.dumps({"gpu": 0, "task": "2026-12-10-build-api", "owner": "backend",
                    "pid": 12345, "host": "test-host", "note": "run train.py"}),
        encoding="utf-8",
    )

    (data_dir / "friction.jsonl").write_text(
        json.dumps({"ts": now, "source": "backend", "kind": "harness", "note": "slow startup"}) + "\n",
        encoding="utf-8",
    )

    counts = db.sync_from_files(data_dir)
    assert counts["tasks"] == 2
    assert counts["needs_you"] >= 1
    assert counts["gpu_leases"] == 1
    assert counts["friction_added"] == 1

    status = db.get_status(data_dir)
    assert status["schema_version"] == 1
    assert status["journal_mode"].lower() == "wal"
    assert status["integrity"] == "ok"
    assert status["counts"]["tasks"] == 2
    assert status["counts"]["gpu_leases"] == 1
    assert status["counts"]["friction"] == 1


def test_just_finished_seen_and_reopened_resurfaces(tstack_env: Dict[str, Path]) -> None:
    data_dir = tstack_env["data_dir"]
    t0 = (datetime.now().astimezone() - timedelta(hours=2)).isoformat(timespec="seconds")
    t1 = (datetime.now().astimezone() - timedelta(minutes=5)).isoformat(timespec="seconds")
    old = (datetime.now().astimezone() - timedelta(hours=72)).isoformat(timespec="seconds")

    _write_task_file(data_dir, "2026-12-11-recent-done", "backend", "done", updated=t0,
                     result_text="Summary: all checks passed.\n")
    _write_task_file(data_dir, "2026-12-08-old-done", "backend", "done", updated=old)
    db.sync_from_files(data_dir)

    unseen = db.query_just_finished(data_dir, hours=48.0)
    assert [row["id"] for row in unseen] == ["2026-12-11-recent-done"]

    # Mark seen -> disappears from unseen list.
    marked = db.mark_tasks_seen(["2026-12-11-recent-done"], root_dir=data_dir, seen_at=t0)
    assert marked == 1
    assert db.query_just_finished(data_dir, hours=48.0) == []

    # Task updated later (reopened and finished again) -> re-surfaces because seen_at < updated_at.
    _write_task_file(data_dir, "2026-12-11-recent-done", "backend", "done", updated=t1,
                     result_text="Summary: follow-up fix merged.\n")
    db.sync_from_files(data_dir)
    resurfaced = db.query_just_finished(data_dir, hours=48.0)
    assert [row["id"] for row in resurfaced] == ["2026-12-11-recent-done"]


def test_kv_meta_roundtrip(tstack_env: Dict[str, Path]) -> None:
    data_dir = tstack_env["data_dir"]
    db.set_kv_meta({"daemon_heartbeat": "2026-12-11T12:34:56+00:00", "daemon_pid": "42"}, root_dir=data_dir)
    assert db.query_kv_meta("daemon_heartbeat", root_dir=data_dir) == "2026-12-11T12:34:56+00:00"
    assert db.query_kv_meta("daemon_pid", root_dir=data_dir) == "42"
    assert db.query_kv_meta("missing_key", root_dir=data_dir) is None


def test_readonly_sql_allows_select_and_blocks_mutations(tstack_env: Dict[str, Path], tmp_path: Path) -> None:
    data_dir = tstack_env["data_dir"]
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    _write_task_file(data_dir, "2026-12-11-read-test", "backend", "open", updated=now)
    db.sync_from_files(data_dir)

    cols, rows = db.run_readonly_sql("SELECT id, owner, status FROM tasks", root_dir=data_dir)
    assert cols == ["id", "owner", "status"]
    assert rows == [("2026-12-11-read-test", "backend", "open")]

    evil_queries = [
        "DELETE FROM tasks",
        "UPDATE tasks SET status = 'dropped'",
        "INSERT INTO kv_meta (key, value, updated_at) VALUES ('x', 'y', 'z')",
        "DROP TABLE tasks",
        f"ATTACH DATABASE '{tmp_path / 'evil.db'}' AS evil",
        f"VACUUM INTO '{tmp_path / 'dump.db'}'",
        "PRAGMA writable_schema = ON",
        "SELECT 1; DELETE FROM tasks",
    ]
    for query in evil_queries:
        with pytest.raises((sqlite3.Error, sqlite3.Warning, ValueError)):
            db.run_readonly_sql(query, root_dir=data_dir)


def test_readonly_sql_timeout(tstack_env: Dict[str, Path]) -> None:
    data_dir = tstack_env["data_dir"]
    db.sync_from_files(data_dir)
    heavy = (
        "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM cnt WHERE x < 20000000) "
        "SELECT sum(x) FROM cnt"
    )
    with pytest.raises((TimeoutError, sqlite3.OperationalError)):
        db.run_readonly_sql(heavy, root_dir=data_dir, timeout_sec=0.02)


def test_cli_db_and_sql_commands(tstack_env: Dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["init"]) == 0
    assert cli.main(["new", "alpha", "--owner", "backend", "--title", "Alpha", "--request", "Do alpha"]) == 0
    capsys.readouterr()

    assert cli.main(["db", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["counts"]["tasks"] == 1

    assert cli.main(["sql", "--json", "SELECT owner, status FROM tasks"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows == [{"owner": "backend", "status": "open"}]

    # Write attempt via CLI returns exit code 2 (SwarmError).
    assert cli.main(["sql", "DELETE FROM tasks"]) == 2
    capsys.readouterr()
