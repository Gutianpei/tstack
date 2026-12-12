"""Unit and CLI tests for lib/tstack/evolve.py (`swarm evolve`)."""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from tstack import cli, config, db, evolve, tasks

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_fake_proc_stat(
    proc_root: Path,
    pid: int,
    *,
    comm: str = "claude (main)",
    utime: int = 0,
    stime: int = 0,
    cutime: int = 0,
    cstime: int = 0,
    starttime: int = 12345,
) -> None:
    """Create a synthetic Linux `/proc/<pid>/stat` entry."""
    pid_dir = proc_root / str(pid)
    pid_dir.mkdir(parents=True, exist_ok=True)
    fields = [
        "R",
        "1",
        str(pid),
        str(pid),
        "0",
        str(pid),
        "0",
        "0",
        "0",
        "0",
        "0",
        str(utime),
        str(stime),
        str(cutime),
        str(cstime),
        "20",
        "0",
        "4",
        "0",
        str(starttime),
    ]
    (pid_dir / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n", encoding="utf-8")


# --- 1. Example config & strict opt-in --------------------------------------


def test_example_config_is_opt_in_and_valid() -> None:
    example_path = REPO_ROOT / "self-evolve.example.json"
    assert example_path.is_file()
    cfg = evolve.load_config(example_path)
    assert cfg["exists"] is True
    assert cfg["error"] is None
    assert cfg["enabled"] is False
    assert evolve.is_enabled(cfg, env={}) is False
    assert len(cfg["schedules"]) >= 1


def test_is_active_strictly_opt_in(tstack_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tstack_env["data_dir"]
    monkeypatch.delenv("SWARM_SELF_EVOLVE", raising=False)
    # Missing file -> inactive
    assert evolve.is_active(root_dir=data_dir) is False

    cfg_path = data_dir / "self-evolve.json"
    cfg_path.write_text(json.dumps({"schema_version": 1, "enabled": False, "schedules": []}), encoding="utf-8")
    assert evolve.is_active(root_dir=data_dir) is False

    cfg_path.write_text(json.dumps({"schema_version": 1, "enabled": True, "schedules": []}), encoding="utf-8")
    assert evolve.is_active(root_dir=data_dir) is True
    assert evolve.is_active(root_dir=data_dir, env={"SWARM_SELF_EVOLVE": "0"}) is False
    assert evolve.is_active(root_dir=data_dir, env={"SWARM_SELF_EVOLVE": "false"}) is False
    assert evolve.is_active(root_dir=data_dir, env={"SWARM_SELF_EVOLVE": "off"}) is False

    # Corrupt JSON -> fail-open inactive
    cfg_path.write_text("{not valid json", encoding="utf-8")
    assert evolve.is_active(root_dir=data_dir) is False


def test_strict_bool_parsing_string_false_never_enables(
    tstack_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """String 'false' in top-level enabled, schedule enabled, or run_immediately must never be truthy."""
    data_dir = tstack_env["data_dir"]
    db_file = data_dir / "swarm.db"
    db.connect(data_dir, db_file=db_file).close()
    monkeypatch.delenv("SWARM_SELF_EVOLVE", raising=False)

    # 1. Top-level "enabled": "false" / "0" / "no" / "off" / garbage -> disabled!
    cfg_path = data_dir / "self-evolve.json"
    for falsy in ("false", "FALSE", "0", "no", "off", "maybe", ""):
        cfg_path.write_text(
            json.dumps({"schema_version": 1, "enabled": falsy, "schedules": []}),
            encoding="utf-8",
        )
        loaded = evolve.load_config(cfg_path)
        assert loaded["enabled"] is False, f"expected False for {falsy!r}"
        assert evolve.is_enabled(loaded, env={}) is False
        assert evolve.is_active(cfg_path, env={}) is False
        assert evolve.is_enabled({"enabled": falsy}, env={}) is False

    # Valid truthy strings work as expected.
    for truthy in (True, "true", "TRUE", "1", "yes", "on"):
        cfg_path.write_text(
            json.dumps({"schema_version": 1, "enabled": truthy, "schedules": []}),
            encoding="utf-8",
        )
        assert evolve.is_active(cfg_path, env={}) is True

    # 2. Schedule-level "enabled": "false" and "run_immediately": "false"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "enabled": True,
                "schedules": [
                    {
                        "id": "disabled-by-string",
                        "owner": "overall",
                        "cadence_days": 1,
                        "enabled": "false",
                        "run_immediately": True,
                        "prompt": "Should not run.",
                    },
                    {
                        "id": "no-immediate-by-string",
                        "owner": "overall",
                        "cadence_days": 7,
                        "enabled": "true",
                        "run_immediately": "false",
                        "prompt": "Should baseline only.",
                    },
                    {
                        "id": "immediate-by-string",
                        "owner": "backend",
                        "cadence_days": 7,
                        "run_immediately": "yes",
                        "prompt": "Should wake immediately.",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(evolve.herdr, "agents", lambda: [])
    sent: List[Tuple[str, str]] = []
    monkeypatch.setattr(
        evolve, "send_background", lambda owner, msg, **kw: sent.append((owner, msg)) or True
    )

    # Check build_status() parses schedule booleans strictly before any run.
    st = evolve.build_status(config_path=cfg_path, root_dir=data_dir, env={})
    by_id = {s["id"]: s for s in st["schedules"]}
    assert by_id["disabled-by-string"]["enabled"] is False
    assert by_id["disabled-by-string"]["next_due"] == "disabled"
    assert by_id["no-immediate-by-string"]["enabled"] is True
    assert by_id["no-immediate-by-string"]["run_immediately"] is False
    assert by_id["no-immediate-by-string"]["next_due"] == "pending baseline"
    assert by_id["immediate-by-string"]["run_immediately"] is True
    assert by_id["immediate-by-string"]["next_due"] == "immediate"

    # Check check_self_evolve_schedules() skips disabled-by-string and baselines no-immediate-by-string.
    state: Dict[str, Any] = {}
    now0 = dt.datetime(2026, 12, 11, 10, 0, 0).astimezone()
    wakes = evolve.check_self_evolve_schedules(
        state, now=now0, config_path=cfg_path, root_dir=data_dir, db_file=db_file, env={}
    )
    assert [w["schedule_id"] for w in wakes] == ["immediate-by-string"]
    assert "disabled-by-string" not in state["self_evolve_schedules"]
    assert state["self_evolve_schedules"]["no-immediate-by-string"]["last_trigger"] == "baseline"
    assert state["self_evolve_schedules"]["immediate-by-string"]["last_trigger"] == "scheduled"
    assert len(sent) == 1 and sent[0][0] == "backend"


# --- 2. Transcript lookup (Claude Code & Cursor) ----------------------------


def test_find_worker_transcript_supports_claude_and_cursor(tmp_path: Path) -> None:
    claude_dir = tmp_path / "claude-projects"
    proj_c = claude_dir / "-home-user-work-app"
    proj_c.mkdir(parents=True)
    claude_tx = proj_c / "sess-abc.jsonl"
    claude_tx.write_text(
        json.dumps({"type": "custom-title", "customTitle": "backend-w1"}) + "\n"
        + json.dumps({"type": "assistant", "message": {"content": "working"}}) + "\n",
        encoding="utf-8",
    )

    found_claude = evolve.find_worker_transcript(
        "w1:p2",
        name="backend-w1",
        agent_kind="claude",
        claude_dir=claude_dir,
        cursor_dir=tmp_path / "missing-cursor",
    )
    assert found_claude == claude_tx

    # Cursor transcript lookup via --resume argv and via /proc/<pid>/fd symlink.
    cursor_dir = tmp_path / "cursor-projects"
    tx_dir = cursor_dir / "home-user-work" / "agent-transcripts" / "chat-999"
    tx_dir.mkdir(parents=True)
    cursor_tx = tx_dir / "chat-999.jsonl"
    cursor_tx.write_text('{"role": "user"}\n', encoding="utf-8")

    found_cursor_argv = evolve.find_worker_transcript(
        "w1:p3",
        name="backend-w2",
        agent_kind="cursor",
        process_info={
            "foreground_processes": [{"pid": 123, "argv": ["cursor-agent", "--resume", "chat-999"]}]
        },
        claude_dir=claude_dir,
        cursor_dir=cursor_dir,
    )
    assert found_cursor_argv == cursor_tx

    # Synthetic /proc/<pid>/fd symlink pointing to Cursor store.db
    proc_root = tmp_path / "proc"
    fd_dir = proc_root / "4321" / "fd"
    fd_dir.mkdir(parents=True)
    fake_store = tmp_path / ".cursor" / "chats" / "abcd" / "chat-999" / "store.db"
    fake_store.parent.mkdir(parents=True)
    fake_store.write_bytes(b"")
    os.symlink(str(fake_store), str(fd_dir / "7"))

    found_cursor_fd = evolve.find_worker_transcript(
        "w1:p4",
        name="backend-w3",
        agent_kind="cursor",
        pid=4321,
        claude_dir=claude_dir,
        cursor_dir=cursor_dir,
        proc_root=proc_root,
    )
    assert found_cursor_fd == cursor_tx


# --- 3. Watchdog unit tests -------------------------------------------------


def test_watchdog_flat_transcript_and_screen_alerts_once_with_dedupe_and_realert(
    tstack_env: Dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tstack_env["data_dir"]
    db_file = data_dir / "swarm.db"
    db.connect(data_dir, db_file=db_file).close()

    claude_dir = tmp_path / "claude"
    proj = claude_dir / "proj-a"
    proj.mkdir(parents=True)
    transcript = proj / "sess-1.jsonl"
    transcript.write_text(
        json.dumps({"type": "agent-name", "agentName": "backend-w7"}) + "\n"
        + json.dumps({"type": "user", "message": {"content": "run"}}) + "\n",
        encoding="utf-8",
    )

    proc_root = tmp_path / "proc"
    _write_fake_proc_stat(proc_root, 4001, utime=100, stime=0, starttime=55)

    agents = [
        {
            "name": "backend-w7",
            "pane_id": "w1:p2",
            "agent": "claude",
            "agent_status": "working",
            "state_change_seq": 42,
        },
        # Manager pane must be ignored by watchdog even when working.
        {
            "name": "overall",
            "pane_id": "w1:p1",
            "agent": "claude",
            "agent_status": "working",
            "state_change_seq": 99,
        },
    ]

    screens = iter(
        [
            "\u280b Thinking... 1m 05s\nContext 20%",
            "\u2819 Thinking... 11m 05s\nContext 20%",
            "\u2839 Thinking... 31m 05s\nContext 20%",
            "\u2838 Thinking... 41m 05s\nContext 20%",
            "\u283c Thinking... 91m 05s\nContext 20%",
        ]
    )

    monkeypatch.setattr(evolve.herdr, "agents", lambda: agents)
    monkeypatch.setattr(
        evolve.herdr,
        "call",
        lambda *args, **kwargs: (
            {
                "process_info": {
                    "foreground_process_group_id": 4001,
                    "foreground_processes": [{"pid": 4001, "argv": ["/usr/local/bin/claude", "-n", "backend-w7"]}],
                }
            }
            if args[:2] == ("pane", "process-info")
            else {}
        ),
    )
    monkeypatch.setattr(evolve.herdr, "screen", lambda target: next(screens))

    subprocess_calls: List[List[str]] = []

    def fake_run(cmd: List[str], **kwargs: Any) -> Any:
        subprocess_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="queued\n", stderr="")

    monkeypatch.setattr(evolve.subprocess, "run", fake_run)
    monkeypatch.setattr(
        os, "kill", lambda *a, **k: (_ for _ in ()).throw(AssertionError("auto-kill forbidden"))
    )

    state: Dict[str, Any] = {}
    t0 = 1_700_000_000.0

    # Pass 1 (t=0): baseline observation -> no alert.
    assert (
        evolve.check_wedged_workers(
            state, now_ts=t0, root_dir=data_dir, db_file=db_file, proc_root=proc_root, claude_dir=claude_dir
        )
        == []
    )
    assert "w1:p1" not in state["watchdog_panes"]
    assert "w1:p2" in state["watchdog_panes"]

    # Pass 2 (t=10m): flat 10m < 30m -> no alert.
    assert (
        evolve.check_wedged_workers(
            state, now_ts=t0 + 600, root_dir=data_dir, db_file=db_file, proc_root=proc_root, claude_dir=claude_dir
        )
        == []
    )

    # Pass 3 (t=30m): flat 30m >= 30m -> alerts ONCE via `swarm say --background` to owning manager `backend`.
    alerts = evolve.check_wedged_workers(
        state, now_ts=t0 + 1800, root_dir=data_dir, db_file=db_file, proc_root=proc_root, claude_dir=claude_dir
    )
    assert len(alerts) == 1
    assert alerts[0]["owner"] == "backend"
    assert alerts[0]["worker"] == "backend-w7"
    assert alerts[0]["sent"] is True
    assert len(subprocess_calls) == 1
    assert "say" in subprocess_calls[0]
    assert "--background" in subprocess_calls[0]
    assert "backend" in subprocess_calls[0]
    assert not any(Path(c[0]).name in ("kill", "pkill", "killall", "tmux") for c in subprocess_calls)

    # Pass 4 (t=40m): same (pane_id, state_change_seq), <60m since alert -> deduped.
    assert (
        evolve.check_wedged_workers(
            state, now_ts=t0 + 2400, root_dir=data_dir, db_file=db_file, proc_root=proc_root, claude_dir=claude_dir
        )
        == []
    )
    assert len(subprocess_calls) == 1

    # Pass 5 (t=90m, 60m after first alert): still wedged -> re-alerts once.
    realerts = evolve.check_wedged_workers(
        state, now_ts=t0 + 1800 + 3600, root_dir=data_dir, db_file=db_file, proc_root=proc_root, claude_dir=claude_dir
    )
    assert len(realerts) == 1
    assert len(subprocess_calls) == 2

    events = db.query_events(kind="worker.wedged", root_dir=data_dir, db_file=db_file)
    assert len(events) == 2


def test_watchdog_high_cpu_alerts_at_20m_and_ignores_child_pytest(
    tstack_env: Dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tstack_env["data_dir"]
    db_file = data_dir / "swarm.db"
    db.connect(data_dir, db_file=db_file).close()

    cursor_dir = tmp_path / "cursor"
    for cid in ("high", "pytest"):
        tx = cursor_dir / "proj" / "agent-transcripts" / cid / f"{cid}.jsonl"
        tx.parent.mkdir(parents=True)
        tx.write_text("turn\n", encoding="utf-8")

    proc_root = tmp_path / "proc"
    clk = float(os.sysconf("SC_CLK_TCK"))
    _write_fake_proc_stat(proc_root, 5001, comm="cursor-agent", utime=0, stime=0, starttime=10)
    _write_fake_proc_stat(proc_root, 5002, comm="cursor-agent", utime=0, stime=0, cutime=0, starttime=20)
    _write_fake_proc_stat(proc_root, 5003, comm="pytest", utime=0, stime=0, starttime=30)

    agents = [
        {"name": "backend-w3", "pane_id": "w2:p1", "agent": "cursor", "agent_status": "working", "state_change_seq": 7, "chat_id": "high"},
        {"name": "backend-w4", "pane_id": "w2:p2", "agent": "cursor", "agent_status": "working", "state_change_seq": 8, "chat_id": "pytest"},
    ]

    def fake_call(*args: str, **kwargs: Any) -> Dict[str, Any]:
        if args[:2] == ("pane", "process-info"):
            pane = args[3]
            if pane == "w2:p1":
                return {
                    "process_info": {
                        "foreground_process_group_id": 5001,
                        "foreground_processes": [{"pid": 5001, "argv": ["/bin/cursor-agent"]}],
                    }
                }
            return {
                "process_info": {
                    "foreground_process_group_id": 5002,
                    "foreground_processes": [
                        {"pid": 5003, "argv": ["/usr/bin/pytest", "-q"]},
                        {"pid": 5002, "argv": ["/bin/cursor-agent"]},
                    ],
                }
            }
        return {}

    monkeypatch.setattr(evolve.herdr, "agents", lambda: agents)
    monkeypatch.setattr(evolve.herdr, "call", fake_call)
    tick_counter = [0]
    monkeypatch.setattr(evolve.herdr, "screen", lambda target: f"output frame {tick_counter[0]} for {target}")

    sent_msgs: List[Tuple[str, str]] = []
    monkeypatch.setattr(
        evolve, "send_background", lambda owner, msg, **kw: sent_msgs.append((owner, msg)) or True
    )

    state: Dict[str, Any] = {}
    t0 = 2_000_000.0

    assert (
        evolve.check_wedged_workers(
            state, now_ts=t0, root_dir=data_dir, db_file=db_file, proc_root=proc_root, cursor_dir=cursor_dir
        )
        == []
    )

    tick_counter[0] += 1
    _write_fake_proc_stat(proc_root, 5001, comm="cursor-agent", utime=int(570 * clk), stime=0, starttime=10)
    _write_fake_proc_stat(proc_root, 5002, comm="cursor-agent", utime=int(30 * clk), stime=0, cutime=int(600 * clk), starttime=20)
    _write_fake_proc_stat(proc_root, 5003, comm="pytest", utime=int(600 * clk), stime=0, starttime=30)
    assert (
        evolve.check_wedged_workers(
            state, now_ts=t0 + 600, root_dir=data_dir, db_file=db_file, proc_root=proc_root, cursor_dir=cursor_dir
        )
        == []
    )
    assert state["watchdog_panes"]["w2:p1"]["cpu_pct"] == pytest.approx(95.0, abs=0.5)
    assert state["watchdog_panes"]["w2:p2"]["cpu_pct"] == pytest.approx(5.0, abs=0.5)

    tick_counter[0] += 1
    _write_fake_proc_stat(proc_root, 5001, comm="cursor-agent", utime=int(1140 * clk), stime=0, starttime=10)
    _write_fake_proc_stat(proc_root, 5002, comm="cursor-agent", utime=int(60 * clk), stime=0, cutime=int(1200 * clk), starttime=20)
    _write_fake_proc_stat(proc_root, 5003, comm="pytest", utime=int(1200 * clk), stime=0, starttime=30)
    alerts = evolve.check_wedged_workers(
        state, now_ts=t0 + 1200, root_dir=data_dir, db_file=db_file, proc_root=proc_root, cursor_dir=cursor_dir
    )
    assert len(alerts) == 1
    assert alerts[0]["pane_id"] == "w2:p1"
    assert alerts[0]["owner"] == "backend"
    assert state["watchdog_panes"]["w2:p2"]["wedged"] is False
    assert len(sent_msgs) == 1


def test_watchdog_macos_ps_fallback_growing_tx_seq_reset_and_pruning(
    tstack_env: Dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tstack_env["data_dir"]
    db_file = data_dir / "swarm.db"
    db.connect(data_dir, db_file=db_file).close()

    cursor_dir = tmp_path / "cursor"
    tx = cursor_dir / "proj" / "agent-transcripts" / "grow" / "grow.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text("line 1\n", encoding="utf-8")

    absent_proc = tmp_path / "no-proc-macos"
    agents = [
        {"name": "scratch", "pane_id": "w3:p1", "agent": "cursor", "agent_status": "working", "state_change_seq": 1, "chat_id": "grow"},
    ]

    monkeypatch.setattr(evolve.herdr, "agents", lambda: agents)
    monkeypatch.setattr(
        evolve.herdr,
        "call",
        lambda *args, **kwargs: (
            {"process_info": {"foreground_processes": [{"pid": 6001, "argv": ["agent"]}]}}
            if args[:2] == ("pane", "process-info")
            else {}
        ),
    )
    monkeypatch.setattr(evolve.herdr, "screen", lambda target: "same screen")

    ps_calls: List[List[str]] = []

    def fake_run(cmd: List[str], **kwargs: Any) -> Any:
        ps_calls.append(list(cmd))
        if cmd[0] == "ps":
            return subprocess.CompletedProcess(cmd, 0, stdout=" 98.4\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="queued\n", stderr="")

    monkeypatch.setattr(evolve.subprocess, "run", fake_run)

    state: Dict[str, Any] = {}
    t0 = 3_000_000.0

    # Pass 1 (t=0): 98.4% CPU via ps fallback.
    assert (
        evolve.check_wedged_workers(
            state, now_ts=t0, root_dir=data_dir, db_file=db_file, proc_root=absent_proc, cursor_dir=cursor_dir
        )
        == []
    )
    assert any(c[:3] == ["ps", "-o", "pcpu="] for c in ps_calls)

    # Pass 2 (t=25m): transcript GREW -> must NOT alert even though CPU stayed 98.4%!
    tx.write_text("line 1\nline 2 growing progress\n", encoding="utf-8")
    assert (
        evolve.check_wedged_workers(
            state, now_ts=t0 + 1500, root_dir=data_dir, db_file=db_file, proc_root=absent_proc, cursor_dir=cursor_dir
        )
        == []
    )
    assert state["watchdog_panes"]["w3:p1"]["wedged"] is False

    # Pass 3 (t=45m, 20m after last growth): alerts overall (no -w<n> suffix).
    alerts = evolve.check_wedged_workers(
        state, now_ts=t0 + 1500 + 1200, root_dir=data_dir, db_file=db_file, proc_root=absent_proc, cursor_dir=cursor_dir
    )
    assert len(alerts) == 1
    assert alerts[0]["owner"] == "overall"
    assert state["watchdog_panes"]["w3:p1"]["alerted_seq"] == 1

    # Pass 4: state_change_seq resets to 2 -> clears prior alert and timers.
    agents[0]["state_change_seq"] = 2
    assert (
        evolve.check_wedged_workers(
            state, now_ts=t0 + 3000, root_dir=data_dir, db_file=db_file, proc_root=absent_proc, cursor_dir=cursor_dir
        )
        == []
    )
    assert state["watchdog_panes"]["w3:p1"]["alerted_seq"] is None
    assert state["watchdog_panes"]["w3:p1"]["alerted_at"] is None

    # Pass 5: pane becomes done -> pruned from state.
    agents[0]["agent_status"] = "done"
    assert (
        evolve.check_wedged_workers(
            state, now_ts=t0 + 3600, root_dir=data_dir, db_file=db_file, proc_root=absent_proc, cursor_dir=cursor_dir
        )
        == []
    )
    assert state["watchdog_panes"] == {}


def test_workspace_label_owner_validated_against_configured_managers_and_backoff(
    tstack_env: Dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opus polish fix #1: non-manager workspace labels fall back to overall, configured manager labels match."""
    data_dir = tstack_env["data_dir"]
    db_file = data_dir / "swarm.db"
    db.connect(data_dir, db_file=db_file).close()

    # Configured managers in tstack_env are {"overall", "backend"}.
    assert (
        evolve.infer_worker_owner(
            "", workspace_id="w1", workspace_labels={"w1": "backend"}, terminal_title="Some Task"
        )
        == "backend"
    )
    # Non-manager workspace label MUST NOT be used as owner -> falls back to overall!
    assert (
        evolve.infer_worker_owner(
            "", workspace_id="w2", workspace_labels={"w2": "random-scratch-ws"}, terminal_title="Some Task"
        )
        == "overall"
    )
    # Non-manager workspace label still allows terminal_title `<mgr>-w<n>` fallback for configured managers.
    assert (
        evolve.infer_worker_owner(
            "", workspace_id="w2", workspace_labels={"w2": "random-scratch-ws"}, terminal_title="backend-w12: pytest"
        )
        == "backend"
    )
    # Non-manager `<prefix>-w<n>` worker name and terminal title prefix MUST fall back to overall!
    assert evolve.infer_worker_owner("scratch-w1") == "overall"
    assert (
        evolve.infer_worker_owner(
            "", workspace_id="w2", workspace_labels={"w2": "random-scratch-ws"}, terminal_title="scratch-w1: pytest"
        )
        == "overall"
    )
    assert evolve.infer_worker_owner("backend-w1") == "backend"

    # End-to-end failed alert backoff test.
    cursor_dir = tmp_path / "cursor"
    tx = cursor_dir / "proj" / "agent-transcripts" / "u1" / "u1.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text("turn\n", encoding="utf-8")

    agents = [
        {
            "name": "",
            "pane_id": "w7:p9",
            "workspace_id": "w7",
            "agent": "cursor",
            "agent_status": "working",
            "state_change_seq": 3,
            "terminal_title": "Some Task",
            "chat_id": "u1",
        },
        {
            "name": "",
            "pane_id": "w8:p9",
            "workspace_id": "w8",
            "agent": "cursor",
            "agent_status": "working",
            "state_change_seq": 4,
            "terminal_title": "Unrelated Title",
            "chat_id": "u1",
        },
    ]

    monkeypatch.setattr(evolve.herdr, "agents", lambda: agents)
    monkeypatch.setattr(
        evolve.herdr,
        "call",
        lambda *args, **kwargs: (
            {"workspaces": [{"workspace_id": "w7", "label": "backend"}, {"workspace_id": "w8", "label": "scratch-ws"}]}
            if args[:2] == ("workspace", "list")
            else {"process_info": {"foreground_processes": []}}
        ),
    )
    monkeypatch.setattr(evolve.herdr, "screen", lambda target: "frozen screen")

    send_attempts: List[str] = []
    monkeypatch.setattr(
        evolve, "send_background", lambda owner, msg, **kw: send_attempts.append(owner) or False
    )

    state: Dict[str, Any] = {}
    t0 = 4_000_000.0
    assert (
        evolve.check_wedged_workers(state, now_ts=t0, root_dir=data_dir, db_file=db_file, cursor_dir=cursor_dir)
        == []
    )
    assert state["watchdog_panes"]["w7:p9"]["owner"] == "backend"
    assert state["watchdog_panes"]["w8:p9"]["owner"] == "overall"

    alerts1 = evolve.check_wedged_workers(
        state, now_ts=t0 + 1800, root_dir=data_dir, db_file=db_file, cursor_dir=cursor_dir
    )
    assert len(alerts1) == 2
    assert sorted(send_attempts) == ["backend", "overall"]
    assert all(a["sent"] is False for a in alerts1)
    assert state["watchdog_panes"]["w7:p9"]["alerted_at"] == pytest.approx(t0 + 1800)

    # 10m later: backed off! Zero extra send attempts.
    assert (
        evolve.check_wedged_workers(
            state, now_ts=t0 + 2400, root_dir=data_dir, db_file=db_file, cursor_dir=cursor_dir
        )
        == []
    )
    assert len(send_attempts) == 2

    # 60m after failure: retries once.
    alerts2 = evolve.check_wedged_workers(
        state, now_ts=t0 + 1800 + 3600, root_dir=data_dir, db_file=db_file, cursor_dir=cursor_dir
    )
    assert len(alerts2) == 2
    assert len(send_attempts) == 4


def test_proc_stat_pid_reuse_guard(tmp_path: Path) -> None:
    proc_root = tmp_path / "proc"
    clk = float(os.sysconf("SC_CLK_TCK"))
    _write_fake_proc_stat(proc_root, 7777, comm="claude (v2)", utime=int(10 * clk), stime=0, starttime=100)
    res1 = evolve.measure_process_cpu(7777, None, 1000.0, proc_root=proc_root)
    assert res1["cpu_pct"] is None and res1["method"] == "proc"

    # Reused PID with new starttime must NOT compute a bogus delta.
    _write_fake_proc_stat(proc_root, 7777, comm="claude (v2)", utime=int(500 * clk), stime=0, starttime=999)
    res2 = evolve.measure_process_cpu(7777, res1["sample"], 1600.0, proc_root=proc_root)
    assert res2["cpu_pct"] is None and res2["sample"]["starttime"] == 999


# --- 4. self-evolve.json scheduled wakes tests ------------------------------


def test_schedules_kill_switches_baseline_cadence_and_concurrency_cap(
    tstack_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tstack_env["data_dir"]
    db_file = data_dir / "swarm.db"
    db.connect(data_dir, db_file=db_file).close()

    cfg_path = data_dir / "self-evolve.json"
    cfg = {
        "schema_version": 1,
        "enabled": True,
        "env_override": "SWARM_SELF_EVOLVE",
        "max_concurrent_workers": 2,
        "max_needs_you_per_cycle": 2,
        "schedules": [
            {
                "id": "weekly-audit",
                "owner": "overall",
                "cadence_days": 7,
                "prompt": "Run weekly audit.",
            },
            {
                "id": "immediate-job",
                "owner": "backend",
                "cadence_days": 14,
                "run_immediately": True,
                "prompt": "Run immediate audit.",
            },
            {
                "id": "second-due",
                "owner": "backend",
                "cadence_days": 3,
                "prompt": "Run second audit.",
            },
        ],
    }
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    active_agents: List[Dict[str, Any]] = []
    monkeypatch.setattr(evolve.herdr, "agents", lambda: active_agents)

    sent: List[Tuple[str, str]] = []
    monkeypatch.setattr(
        evolve, "send_background", lambda owner, msg, **kw: sent.append((owner, msg)) or True
    )

    now0 = dt.datetime(2026, 12, 1, 10, 0, 0).astimezone()

    # 1. Env kill switch
    state: Dict[str, Any] = {}
    for falsy in ("0", "false", "FALSE", "No", "off"):
        assert (
            evolve.check_self_evolve_schedules(
                state, now=now0, config_path=cfg_path, root_dir=data_dir, db_file=db_file, env={"SWARM_SELF_EVOLVE": falsy}
            )
            == []
        )
    assert sent == []
    assert state == {}

    # 2. Config enabled: false
    cfg_path.write_text(json.dumps(dict(cfg, enabled=False)), encoding="utf-8")
    assert (
        evolve.check_self_evolve_schedules(
            state, now=now0, config_path=cfg_path, root_dir=data_dir, db_file=db_file, env={}
        )
        == []
    )
    assert sent == []

    # 3. Restore enabled: true -> first boot seeds baseline except run_immediately
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    wakes1 = evolve.check_self_evolve_schedules(
        state, now=now0, config_path=cfg_path, root_dir=data_dir, db_file=db_file, env={}
    )
    assert [w["schedule_id"] for w in wakes1] == ["immediate-job"]
    assert len(sent) == 1 and sent[0][0] == "backend" and "Run immediate audit." in sent[0][1]
    assert state["self_evolve_schedules"]["weekly-audit"]["last_trigger"] == "baseline"
    assert state["self_evolve_schedules"]["second-due"]["last_trigger"] == "baseline"
    assert state["self_evolve_schedules"]["immediate-job"]["last_trigger"] == "scheduled"

    # 4. 2 days later -> nothing due
    assert (
        evolve.check_self_evolve_schedules(
            state, now=now0 + dt.timedelta(days=2), config_path=cfg_path, root_dir=data_dir, db_file=db_file, env={}
        )
        == []
    )

    # 5. 8 days later with 1 active self-evolve worker -> cap=2 allows only 1 wake
    active_agents.extend(
        [
            {
                "name": "backend-w1",
                "pane_id": "w1:p2",
                "agent_status": "working",
                "tokens": {"task": "2026-12-09-self-evolve-audit"},
            },
            {
                "name": "backend-w0",
                "pane_id": "w1:p3",
                "agent_status": "done",
                "tokens": {"task": "self-evolve-old"},
            },
        ]
    )
    now_8d = now0 + dt.timedelta(days=8)
    wakes2 = evolve.check_self_evolve_schedules(
        state, now=now_8d, config_path=cfg_path, root_dir=data_dir, db_file=db_file, env={}
    )
    assert [w["schedule_id"] for w in wakes2] == ["weekly-audit"]
    assert state["self_evolve_schedules"]["second-due"]["last_trigger"] == "baseline"

    # Once active worker finishes, next pass wakes second-due
    active_agents[0]["agent_status"] = "done"
    wakes3 = evolve.check_self_evolve_schedules(
        state, now=now_8d + dt.timedelta(hours=1), config_path=cfg_path, root_dir=data_dir, db_file=db_file, env={}
    )
    assert [w["schedule_id"] for w in wakes3] == ["second-due"]

    events = db.query_events(kind="evolve.wake", root_dir=data_dir, db_file=db_file)
    assert len(events) == 3


# --- 5. CLI tests: digest, status, watchdog, trigger ------------------------


def test_evolve_digest_cli_budgets_shims_and_corrupt_db_fail_open(
    tstack_env: Dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tstack_env["data_dir"]
    now = dt.datetime.now().astimezone()
    recent_iso = (now - dt.timedelta(days=1)).isoformat(timespec="seconds")
    old_iso = (now - dt.timedelta(days=35)).isoformat(timespec="seconds")

    db_file = data_dir / "swarm.db"
    conn = db.connect(data_dir, db_file=db_file)
    with conn:
        db.upsert_task_row(
            conn,
            {
                "id": "2026-12-10-task-a",
                "title": "Task A",
                "status": "done",
                "owner": "overall",
                "created_at": recent_iso,
                "updated_at": recent_iso,
            },
        )
        db.upsert_task_row(
            conn,
            {
                "id": "2026-12-10-task-b",
                "title": "Task B",
                "status": "running",
                "owner": "backend",
                "created_at": recent_iso,
                "updated_at": recent_iso,
            },
        )
        for i in range(3):
            db.insert_friction_row(
                conn,
                ts=(now - dt.timedelta(hours=i + 1)).isoformat(timespec="seconds"),
                source="overall",
                kind="tool",
                message=f"worker stall high cpu loop on overall-w{i + 1} pid {1000 + i}",
            )
        db.insert_friction_row(
            conn,
            ts=recent_iso,
            source="backend",
            kind="other",
            message="unrelated flaky network timeout in remote test",
        )
        db.record_event(conn, "worker.wedged", "overall-w1 wedged", actor="routine", target="overall-w1", ts=recent_iso)
        db.record_event(conn, "evolve.wake", "weekly wake", actor="routine", target="overall", ts=recent_iso)
        db.record_event(conn, "lease.stale", "gpu 0 stale", actor="routine", target="gpu-0", ts=recent_iso)
    conn.close()

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "manager-shell-guard.log").write_text(
        "\n".join(
            [
                f"{old_iso}\toverall\t[shim:30d:wait>30s] sleep 60 waits more than 30 s\tsleep 60",
                f"{recent_iso}\toverall\t[shim:30d:wait>30s] sleep 60 waits more than 30 s\tsleep 60",
                f"{recent_iso}\toverall\t[shim:30d:fresh-shim] custom test shim\tcmd1",
                f"{recent_iso}\tunnamed\ttmux kill-server kills every tmux session\ttmux kill-server",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    (rules_dir / "a.mdc").write_text("---\nalwaysApply: true\n---\n" + ("x" * 5000), encoding="utf-8")
    (rules_dir / "b.md").write_text("# Always-on Claude rule\n" + ("y" * 4000), encoding="utf-8")
    (rules_dir / "opt.mdc").write_text("---\nalwaysApply: false\n---\n" + ("z" * 9000), encoding="utf-8")

    swarm_md = data_dir / "SWARM.md"
    swarm_md.write_text("# Swarm\n" + ("s" * 200), encoding="utf-8")

    repo_dir = tmp_path / "sample-repo"
    repo_dir.mkdir()
    (repo_dir / "AGENTS.md").write_text("a" * 250, encoding="utf-8")
    cfg_path = data_dir / "self-evolve.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "enabled": True,
                "schedules": [
                    {
                        "id": "repo-audit",
                        "owner": "overall",
                        "cadence_days": 14,
                        "repo_path": str(repo_dir),
                        "doc_files": ["AGENTS.md"],
                        "doc_budget_bytes": 100,
                        "prompt": "Audit repo.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # 1. Markdown output via `cli.main(["evolve", "digest", ...])`
    rc = cli.main(
        [
            "evolve",
            "digest",
            "--days",
            "7",
            "--log-dir",
            str(log_dir),
            "--rules-dir",
            str(rules_dir),
            "--swarm-md",
            str(swarm_md),
            "--config",
            str(cfg_path),
            "--db",
            str(db_file),
        ]
    )
    assert rc == 0
    md = capsys.readouterr().out
    assert "# Swarm Self-Evolution Digest (last 7 days)" in md
    assert "**3x**" in md
    assert "OVER BUDGET" in md
    assert "`shim:30d:wait>30s`" in md

    # 2. JSON output + --owner filter
    rc = cli.main(
        [
            "evolve",
            "digest",
            "--days",
            "7",
            "--owner",
            "overall",
            "--log-dir",
            str(log_dir),
            "--rules-dir",
            str(rules_dir),
            "--swarm-md",
            str(swarm_md),
            "--config",
            str(cfg_path),
            "--db",
            str(db_file),
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["data_source"] == "swarm.db"
    assert payload["tasks"]["total"] == 1
    assert payload["friction"]["total"] == 3
    assert payload["friction"]["clusters"][0]["count"] == 3
    assert payload["events"]["by_kind"]["worker.wedged"] == 1
    assert payload["events"]["by_kind"]["evolve.wake"] == 1
    assert payload["budgets"]["rules"]["over_budget"] is True
    assert payload["budgets"]["rules"]["always_applied_bytes"] < 10000
    assert payload["budgets"]["swarm_md"]["over_budget"] is False
    assert payload["budgets"]["schedule_docs"][0]["over_budget"] is True

    shim_map = {s["tag"]: s for s in payload["shell_guard"]["shims"]}
    assert shim_map["shim:30d:wait>30s"]["expiry_candidate"] is True
    assert shim_map["shim:30d:fresh-shim"]["expiry_candidate"] is False

    # 3. Corrupt swarm.db fails open to flat files
    db_file.write_bytes(b"NOT A VALID SQLITE FILE")
    (data_dir / "friction.jsonl").write_text(
        json.dumps({"ts": recent_iso, "source": "overall", "kind": "other", "message": "flat fallback"}) + "\n",
        encoding="utf-8",
    )
    rc = cli.main(
        [
            "evolve",
            "digest",
            "--days",
            "7",
            "--log-dir",
            str(log_dir),
            "--rules-dir",
            str(rules_dir),
            "--swarm-md",
            str(swarm_md),
            "--config",
            str(cfg_path),
            "--db",
            str(db_file),
            "--json",
        ]
    )
    assert rc == 0
    fallback = json.loads(capsys.readouterr().out)
    assert fallback["data_source"] == "flat-files"
    assert fallback["db_error"] is not None
    assert fallback["friction"]["total"] == 1


def test_evolve_status_watchdog_and_trigger_cli(
    tstack_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tstack_env["data_dir"]
    db_file = data_dir / "swarm.db"
    db.connect(data_dir, db_file=db_file).close()

    cfg_path = data_dir / "self-evolve.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "enabled": True,
                "env_override": "SWARM_SELF_EVOLVE",
                "max_concurrent_workers": 2,
                "max_needs_you_per_cycle": 2,
                "schedules": [
                    {
                        "id": "weekly-friction",
                        "owner": "overall",
                        "cadence_days": 7,
                        "prompt": "Review weekly friction.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Default shared state file is `<data_dir>/routine-state.json`.
    state_path = evolve.default_state_path()
    assert state_path == (data_dir / "routine-state.json").absolute()
    state_path.write_text(
        json.dumps(
            {
                "watchdog_panes": {
                    "w9:p1": {
                        "pane_id": "w9:p1",
                        "name": "overall-w9",
                        "owner": "overall",
                        "cpu_pct": 99.1,
                        "wedged": True,
                        "wedge_reason": "flat transcript and screen for 35m",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.delenv("SWARM_SELF_EVOLVE", raising=False)
    rc = cli.main(["evolve", "status", "--json"])
    assert rc == 0
    st = json.loads(capsys.readouterr().out)
    assert st["effective_enabled"] is True
    assert st["schedules"][0]["next_due"] == "pending baseline"
    assert st["watchdog"]["wedged_count"] == 1

    monkeypatch.setenv("SWARM_SELF_EVOLVE", "0")
    rc = cli.main(["evolve", "status"])
    assert rc == 0
    st_text = capsys.readouterr().out
    assert "Status (disabled)" in st_text
    assert "SWARM_SELF_EVOLVE=0" in st_text
    assert "WEDGED" in st_text
    monkeypatch.delenv("SWARM_SELF_EVOLVE", raising=False)

    # Default `swarm evolve watchdog` is dry-run and does not touch shared state.
    monkeypatch.setattr(evolve.herdr, "agents", lambda: [])
    rc = cli.main(["evolve", "watchdog", "--json"])
    assert rc == 0
    wd = json.loads(capsys.readouterr().out)
    assert wd["dry_run"] is True
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert "w9:p1" in persisted["watchdog_panes"]

    # `swarm evolve trigger` --dry-run and live trigger + unknown schedule exit 2.
    sent: List[Tuple[str, str]] = []
    monkeypatch.setattr(
        evolve, "send_background", lambda owner, msg, **kw: sent.append((owner, msg)) or True
    )

    rc = cli.main(["evolve", "trigger", "weekly-friction", "--dry-run"])
    assert rc == 0
    assert "[dry-run] triggered weekly-friction -> overall" in capsys.readouterr().out
    assert sent == []

    rc = cli.main(["evolve", "trigger", "weekly-friction", "--json"])
    assert rc == 0
    trig = json.loads(capsys.readouterr().out)
    assert trig["sent"] is True
    assert len(sent) == 1 and sent[0][0] == "overall"
    persisted_after = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted_after["self_evolve_schedules"]["weekly-friction"]["last_trigger"] == "manual"
    events = db.query_events(kind="evolve.wake", root_dir=data_dir, db_file=db_file)
    assert len(events) == 1 and events[0]["actor"] == "cli"

    rc = cli.main(["evolve", "trigger", "does-not-exist"])
    assert rc == 2
    assert "unknown schedule" in capsys.readouterr().err
