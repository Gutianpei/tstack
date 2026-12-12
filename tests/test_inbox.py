"""Tests for lib/tstack/inbox.py (swarm inbox TUI/plain views, Just finished ack, swarm go)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List

import pytest

from tstack import cli, db, inbox
from tstack.util import SwarmError


def _fake_herdr_runner(agents: List[dict], workspaces: List[dict]):
    calls: List[List[str]] = []

    def _run(args: List[str]) -> dict:
        calls.append(list(args))
        if args[:2] == ["agent", "list"]:
            return {"agents": agents}
        if args[:2] == ["workspace", "list"]:
            return {"workspaces": workspaces}
        if args[:2] == ["pane", "list"]:
            return {"panes": []}
        return {}

    return _run, calls


def _write_finished_task(data_dir: Path, task_id: str, owner: str, updated: str, result_body: str) -> None:
    folder = data_dir / "tasks" / task_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "task.md").write_text(
        f"---\nid: {task_id}\ntitle: Finished {task_id}\nstatus: done\nowner: {owner}\n"
        f"created: {updated}\nupdated: {updated}\nwaiting_since:\nsource: pane\ngpus:\nports:\n---\n",
        encoding="utf-8",
    )
    (folder / "result.md").write_text(result_body, encoding="utf-8")


def test_inbox_plain_views_heartbeat_and_result_snippet(tstack_env: Dict[str, Path]) -> None:
    data_dir = tstack_env["data_dir"]
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    recent = (datetime.now().astimezone() - timedelta(minutes=10)).isoformat(timespec="seconds")

    # Add open needs-you file, finished task with large result.md (> 32 KB), and daemon heartbeat.
    ny_dir = data_dir / "needs-you"
    ny_dir.mkdir(parents=True, exist_ok=True)
    (ny_dir / "pick-color.md").write_text(
        "# Needs you: pick theme color\n\nOwner: backend\nQuestion: Dark or light?\nRecommend: Dark\n",
        encoding="utf-8",
    )
    large_result = "## Summary\n\nImplemented streaming sync and 100% tests pass.\n\n" + ("x" * 50000)
    _write_finished_task(data_dir, "2026-12-11-sync-job", "backend", recent, large_result)
    db.sync_from_files(data_dir)
    db.set_kv_meta({"daemon_heartbeat": now}, root_dir=data_dir)

    runner, _ = _fake_herdr_runner(
        agents=[{"name": "backend", "pane_id": "p-1", "workspace_id": "ws-1", "agent_status": "idle"}],
        workspaces=[{"workspace_id": "ws-1", "label": "backend"}],
    )
    data = inbox.load_inbox_data(root_dir=data_dir, sync=False, herdr_runner=runner)
    assert data.daemon_heartbeat == now
    assert len(data.needs_you) == 1
    assert len(data.just_finished) == 1

    # Snippet extraction must be bounded (<= 32 KB read) and truncated cleanly.
    snippet = inbox._read_result_snippet(str(data_dir / "tasks" / "2026-12-11-sync-job" / "task.md"))
    assert "Implemented streaming sync" in snippet
    assert len(snippet) <= 243

    ctrl = inbox.InboxController(data)
    text_v1 = ctrl.render_plain(view=1)
    assert "daemon:" in text_v1
    assert "JUST FINISHED" in text_v1
    assert "2026-12-11-sync-job" in text_v1
    assert "Implemented streaming sync" in text_v1

    text_v2 = ctrl.render_plain(view=2)
    assert "backend" in text_v2
    text_v3 = ctrl.render_plain(view=3)
    assert "GPUs" in text_v3


def test_inbox_controller_keys_ack_and_focus(tstack_env: Dict[str, Path]) -> None:
    data_dir = tstack_env["data_dir"]
    recent = (datetime.now().astimezone() - timedelta(minutes=5)).isoformat(timespec="seconds")
    _write_finished_task(data_dir, "2026-12-11-job-a", "backend", recent, "## Summary\n\nJob A done.\n")
    _write_finished_task(data_dir, "2026-12-11-job-b", "backend", recent, "## Summary\n\nJob B done.\n")
    db.sync_from_files(data_dir)

    runner, _ = _fake_herdr_runner([], [])
    data = inbox.load_inbox_data(root_dir=data_dir, sync=False, herdr_runner=runner)
    ctrl = inbox.InboxController(data)

    # First selectable row in tab 0 is a just_finished task (since no open needs-you).
    action, arg = ctrl.handle_key(ord("a"))
    assert action == "ack"
    assert arg in ("2026-12-11-job-a", "2026-12-11-job-b")

    action_all, _ = ctrl.handle_key(ord("A"))
    assert action_all == "ack_all"

    action_focus, focus_target = ctrl.handle_key(ord("g"))
    assert action_focus == "focus"
    assert focus_target == "backend"

    # Tab switching works.
    ctrl.handle_key(ord("2"))
    assert ctrl.active_tab == 1
    ctrl.handle_key(ord("3"))
    assert ctrl.active_tab == 2
    assert ctrl.handle_key(ord("q")) == ("quit", None)


def test_swarm_go_resolution_alias_and_focus(tstack_env: Dict[str, Path]) -> None:
    runner, calls = _fake_herdr_runner(
        agents=[
            {"name": "overall", "pane_id": "p-ov", "workspace_id": "ws-ov", "agent_status": "idle"},
            {"name": "backend", "pane_id": "p-be", "workspace_id": "ws-be", "agent_status": "working"},
        ],
        workspaces=[
            {"workspace_id": "ws-ov", "label": "overall"},
            {"workspace_id": "ws-be", "label": "backend"},
        ],
    )
    # Alias from config (`be` -> `backend`).
    res = inbox.focus_target("be", print_only=True, runner=runner)
    assert res.pane_id == "p-be"
    assert res.workspace_id == "ws-be"
    assert res.name == "backend"
    assert res.commands[0][:2] == ["workspace", "focus"]
    assert not any(c[:2] == ["pane", "focus"] for c in calls)

    # Execute focus runs every resolved herdr focus command.
    res_live = inbox.focus_target("back", print_only=False, runner=runner)
    assert res_live.pane_id == "p-be"
    assert any(c[:2] == ["workspace", "focus"] for c in calls)
    for expected_cmd in res_live.commands:
        assert expected_cmd in calls

    # Unknown target raises SwarmError cleanly.
    with pytest.raises(SwarmError):
        inbox.focus_target("does-not-exist", print_only=True, runner=runner)


def test_cli_inbox_plain_smoke(tstack_env: Dict[str, Path], capsys: pytest.CaptureFixture[str],
                               monkeypatch: pytest.MonkeyPatch) -> None:
    runner, _ = _fake_herdr_runner([], [])
    monkeypatch.setattr(inbox, "_default_herdr_runner", lambda args: runner(args))
    assert cli.main(["inbox", "--plain", "--view", "1"]) == 0
    out = capsys.readouterr().out
    assert "Swarm Inbox" in out
