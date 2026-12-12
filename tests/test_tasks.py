"""Tests for tasks.py (slugify, brief, friction, metrics), messaging.py (coalesced say), and agent/herdr startup."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List

import pytest

from tstack import agent, cli, config, db, herdr, messaging, tasks


def test_slugify_strips_repeated_leading_dates() -> None:
    assert tasks.slugify("2026-12-11-2026-12-11-fix-parser") == "fix-parser"
    assert tasks.slugify("2026-12-10-single-date") == "single-date"
    assert tasks.slugify("Hello World! #42") == "hello-world-42"


def test_brief_bounded_and_includes_handoff_and_tasks(tstack_env: Dict[str, Path]) -> None:
    data_dir = tstack_env["data_dir"]
    assert cli.main(["init"]) == 0
    assert cli.main(["new", "fix-cache", "--owner", "backend", "--title", "Fix cache", "--request", "Cache bug"]) == 0
    (data_dir / "handoffs" / "backend.md").write_text(
        "# Backend handoff\n\nLive state: running migration.\n" + ("details " * 2000),
        encoding="utf-8",
    )
    ny_dir = data_dir / "needs-you"
    ny_dir.mkdir(parents=True, exist_ok=True)
    (ny_dir / "approve.md").write_text("# Approve schema\n\nOwner: backend\n", encoding="utf-8")

    brief = tasks.build_brief("backend", max_bytes=1024, root_dir=data_dir)
    assert len(brief.encode("utf-8")) <= 1024
    assert "# Swarm brief: backend" in brief
    assert "- Open: 1" in brief
    assert "Backend handoff" in brief


def test_friction_scrubs_secrets_and_mirrors_to_db(tstack_env: Dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    data_dir = tstack_env["data_dir"]
    assert cli.main(["init"]) == 0
    # Construct synthetic tokens dynamically so test source itself contains no real-looking token literals.
    fake_sk = "sk-" + "a" * 24
    fake_xoxb = "xoxb-" + "123456-789012-abcdef"
    fake_xapp = "xapp-" + "1-A123-456789-xyz"
    fake_aiza = "AIza" + "B" * 24
    fake_glpat = "glpat-" + "C" * 20
    secret_msg = f"Failed auth with {fake_sk}, {fake_xoxb}, {fake_xapp}, {fake_aiza}, {fake_glpat}; keep sk-learn and task-sk-thing"
    secret_src = f"agent-{fake_sk}"
    assert cli.main(["friction", secret_msg, "--source", secret_src, "--kind", "auth"]) == 0
    capsys.readouterr()

    jsonl = (data_dir / "friction.jsonl").read_text(encoding="utf-8")
    for token in (fake_sk, fake_xoxb, fake_xapp, fake_aiza, fake_glpat):
        assert token not in jsonl
    assert "[REDACTED]" in jsonl
    # Non-secret `sk-` words must NOT be over-redacted.
    assert "sk-learn" in jsonl
    assert "task-sk-thing" in jsonl

    rows = db.query_friction(root_dir=data_dir)
    assert len(rows) == 1
    assert rows[0]["kind"] == "auth"
    assert fake_sk not in rows[0]["source"]
    assert "[REDACTED]" in rows[0]["source"]

    assert cli.main(["friction", "--list"]) == 0
    listed = capsys.readouterr().out
    assert "agent-[REDACTED]" in listed


def test_metrics_report_deterministic(tstack_env: Dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["init"]) == 0
    assert cli.main(["new", "metric-one", "--owner", "backend", "--title", "Metric one", "--request", "Check"]) == 0
    assert cli.main(["friction", "minor hiccup", "--source", "backend", "--kind", "tool"]) == 0
    capsys.readouterr()

    assert cli.main(["metrics", "--days", "7"]) == 0
    out = capsys.readouterr().out
    assert "# Swarm metrics" in out
    assert "backend" in out
    assert "tool" in out


def test_coalesced_say_formatting_and_delivery(tstack_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    single = messaging.format_coalesced(["overall: hello"])
    assert single == "overall: hello"

    multi = messaging.format_coalesced([
        "overall: first note",
        "backend: second note",
    ])
    assert "2 queued messages" in multi
    assert "overall: first note" in multi
    assert "backend: second note" in multi

    sent: List[str] = []
    monkeypatch.setattr(herdr, "agent_named", lambda name: {"name": name, "agent_status": "idle"})
    monkeypatch.setattr(herdr, "screen", lambda name: "stable screen")
    monkeypatch.setattr(herdr, "call", lambda *args, **kw: sent.append(args[3]) if args[:2] == ("agent", "prompt") else {})
    monkeypatch.setattr(messaging.time, "sleep", lambda _s: None)

    ok = messaging.say("backend", "overall: ping", wait_minutes=0.1, urgent=True)
    assert ok is True
    assert sent == ["overall: ping"]
    assert (tstack_env["data_dir"] / "logs" / "say.log").is_file()


def test_promptless_two_step_start_agent(tstack_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    values = config.load()
    argv_no_prompt = agent.start_args("backend", "opus", prompt=None, values=values)
    assert argv_no_prompt[:2] == ["--model", "opus"]
    assert "boot prompt" not in argv_no_prompt

    calls: List[tuple] = []

    def fake_call(*args: str, timeout: int = 30) -> dict:
        calls.append(args)
        if args[:2] == ("agent", "start"):
            return {"agent_id": "ag-1"}
        if args[:2] == ("agent", "list"):
            return {"agents": [{"name": "backend", "pane_id": "p-1", "agent_status": "idle"}]}
        return {}

    monkeypatch.setattr(herdr, "call", fake_call)
    monkeypatch.setattr(herdr, "wait_free_shell", lambda pane: True)
    herdr.start_agent("backend", "p-1", "opus", "boot prompt")

    start_calls = [c for c in calls if c[:2] == ("agent", "start")]
    prompt_calls = [c for c in calls if c[:2] == ("agent", "prompt")]
    assert len(start_calls) == 1
    assert "boot prompt" not in start_calls[0]
    assert len(prompt_calls) == 1
    assert prompt_calls[0][2] == "backend"
    assert prompt_calls[0][3] == "boot prompt"
