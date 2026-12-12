"""Tests for lib/tstack/routine.py (daemon alias, defaults, WAL checkpoint, backup, probes, heartbeat)."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Dict, List

import pytest

from tstack import cli, config, db, routine


def test_daemon_defaults_and_validation(tstack_env: Dict[str, Path]) -> None:
    values = config.load()
    r = routine.settings(values)
    assert r["morning_restart"] is False
    assert routine.morning_clock_value(r) == ""
    assert routine.context_ceilings(values) == (80.0, 85.0)
    assert r["check_every_minutes"] == 10
    assert r["pilot_log"] is False
    assert routine.validate(values) == []

    # Invalid morning_restart format caught by validate().
    bad = json.loads(json.dumps(values))
    bad["routine"]["morning_restart"] = "99:99"
    assert any("morning_restart" in msg for msg in routine.validate(bad))


def test_legacy_context_restart_percent_honored(tstack_env: Dict[str, Path], tmp_path: Path) -> None:
    # Partial dict with only legacy context_restart_percent -> (60.0, 85.0).
    assert routine.context_ceilings({"routine": {"context_restart_percent": 60}}) == (60.0, 85.0)
    # Explicit restart_at wins over context_restart_percent.
    assert routine.context_ceilings({"routine": {"context_restart_percent": 60, "restart_at": 75}}) == (75.0, 85.0)

    # Full config.load() from disk with only legacy context_restart_percent set.
    legacy_cfg = tmp_path / "legacy-config.json"
    legacy_cfg.write_text(json.dumps({"routine": {"context_restart_percent": 60}}) + "\n", encoding="utf-8")
    loaded = config.load(legacy_cfg)
    assert routine.context_ceilings(loaded) == (60.0, 85.0)

    # Full config.load() when both are present -> restart_at wins.
    both_cfg = tmp_path / "both-config.json"
    both_cfg.write_text(
        json.dumps({"routine": {"context_restart_percent": 60, "restart_at": 72}}) + "\n",
        encoding="utf-8",
    )
    assert routine.context_ceilings(config.load(both_cfg)) == (72.0, 85.0)


def test_heartbeat_and_wal_checkpoint(tstack_env: Dict[str, Path]) -> None:
    data_dir = tstack_env["data_dir"]
    db.sync_from_files(data_dir)
    hb = routine.write_heartbeat(root_dir=data_dir, pid=9876, ts="2026-12-11T14:00:00+00:00")
    assert hb is not None
    assert db.query_kv_meta("daemon_heartbeat", root_dir=data_dir) == "2026-12-11T14:00:00+00:00"
    assert db.query_kv_meta("daemon_pid", root_dir=data_dir) == "9876"

    res = routine.hourly_db_maintenance(root_dir=data_dir)
    assert res["swarm_db"] is not None
    assert res["swarm_db"]["busy"] == 0


def test_nightly_backup_rotates_and_skips_prune_on_corruption(tstack_env: Dict[str, Path], tmp_path: Path) -> None:
    data_dir = tstack_env["data_dir"]
    db.sync_from_files(data_dir)
    bdir = tmp_path / "backups"
    bdir.mkdir()

    # Seed 8 old backups so keep=7 prunes the oldest 2 (including today's new backup).
    for day in range(1, 9):
        (bdir / f"swarm-2026120{day}.db").write_bytes(b"placeholder")

    state: Dict[str, object] = {}
    now = datetime(2026, 12, 11, 3, 15, 0)
    assert routine.nightly_due(state, now, backup_time="03:00") is True
    res = routine.nightly_db_backup_and_verify(state, now, root_dir=data_dir, backup_dir=bdir, keep=7)
    assert res is not None
    assert res["integrity_ok"] is True
    assert (bdir / "swarm-20261211.db").is_file()
    remaining = sorted(p.name for p in bdir.glob("swarm-*.db"))
    assert len(remaining) == 7
    assert "swarm-20261201.db" not in remaining

    # Second call same day is not due.
    assert routine.nightly_due(state, now, backup_time="03:00") is False

    # Simulate integrity_check failure -> writes .corrupt.db and SKIPS pruning good backups!
    corrupt_dir = tmp_path / "backups-corrupt"
    corrupt_dir.mkdir()
    for day in range(1, 9):
        (corrupt_dir / f"swarm-2026120{day}.db").write_bytes(b"good-backup")

    fake_db = tmp_path / "corrupt-swarm.db"
    conn = sqlite3.connect(str(fake_db))
    conn.execute("CREATE TABLE t (x TEXT);")
    conn.commit()
    conn.close()

    # Monkeypatch sqlite3.connect only via a tiny wrapper? Easier: corrupt a real SQLite page cleanly.
    # Actually create a DB with a unique index and flip a byte in the table page so integrity_check fails
    # while sqlite3.connect + backup still open or fail cleanly; even better, test with a mock connect?
    # Let's corrupt a secondary index page in SQLite so PRAGMA integrity_check fails reliably!
    idx_db = tmp_path / "idx-corrupt.db"
    c = sqlite3.connect(str(idx_db))
    c.execute("PRAGMA page_size = 4096;")
    c.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT);")
    c.execute("CREATE INDEX idx_val ON items(val);")
    for i in range(200):
        c.execute("INSERT INTO items VALUES (?, ?)", (i, f"value-{i:04d}-" + ("a" * 40)))
    c.commit()
    c.close()

    raw = bytearray(idx_db.read_bytes())
    # Corrupt payload bytes inside the last page (index leaf page) while keeping page header intact.
    raw[-50:] = b"\xff" * 50
    idx_db.write_bytes(bytes(raw))

    state2: Dict[str, object] = {}
    res2 = routine.nightly_db_backup_and_verify(
        state2, datetime(2026, 12, 12, 3, 5, 0),
        db_file=idx_db, backup_dir=corrupt_dir, keep=3,
    )
    assert res2 is not None
    assert res2["integrity_ok"] is False
    assert res2["alert"] is not None
    assert res2["pruned"] == []
    # All 8 pre-existing good backups must STILL exist (pruning skipped on corruption).
    good_backups = sorted(p.name for p in corrupt_dir.glob("swarm-2026120*.db"))
    assert len(good_backups) == 8


def test_nightly_backup_unreadable_garbage_db_alerts_and_preserves(tmp_path: Path) -> None:
    """Badly corrupted (non-SQLite garbage) swarm.db still produces .corrupt.db, alert, and sets last_nightly_date."""
    garbage_db = tmp_path / "swarm.db"
    garbage_db.write_bytes(b"NOT_A_SQLITE_DATABASE_" + os.urandom(256))

    bdir = tmp_path / "backups-garbage"
    bdir.mkdir()
    for day in range(1, 5):
        (bdir / f"swarm-2026120{day}.db").write_bytes(b"good-backup")

    now = datetime(2026, 12, 13, 3, 10, 0)
    state: Dict[str, object] = {}
    assert routine.nightly_due(state, now, backup_time="03:00") is True

    res = routine.nightly_db_backup_and_verify(state, now, db_file=garbage_db, backup_dir=bdir, keep=2)
    assert res is not None
    assert res["integrity_ok"] is False
    assert res["alert"] and "integrity_check failed" in res["alert"]
    assert res["pruned"] == []
    corrupt_copy = bdir / "swarm-20261213.corrupt.db"
    assert corrupt_copy.is_file()
    assert corrupt_copy.read_bytes() == garbage_db.read_bytes()
    # Existing good backups untouched (pruning skipped on corruption).
    assert len(list(bdir.glob("swarm-2026120*.db"))) == 4
    # Will not retry silently every pass on the same day.
    assert routine.nightly_due(state, now, backup_time="03:00") is False


def test_probe_gpu_leases_only_checks_run_leases_and_dedupes(tstack_env: Dict[str, Path]) -> None:
    data_dir = tstack_env["data_dir"]
    # Seed 3 GPU leases directly in swarm.db:
    # - GPU 0: `run` lease with dead PID (should be flagged).
    # - GPU 1: `reserve` lease with dead PID (must be ignored).
    # - GPU 2: `run` lease with alive PID (current process, must be ignored).
    conn = db.connect(data_dir)
    with conn:
        db.upsert_gpu_lease_row(conn, {
            "gpu_id": 0, "task_id": "t-run", "owner": "backend", "pid": 99999999,
            "host": "local-box", "reserved_at": "2026-12-11T10:00:00+00:00",
            "updated_at": "2026-12-11T10:00:00+00:00", "note": "run python train.py",
        })
        db.upsert_gpu_lease_row(conn, {
            "gpu_id": 1, "task_id": "t-res", "owner": "backend", "pid": 99999998,
            "host": "local-box", "reserved_at": "2026-12-11T10:00:00+00:00",
            "updated_at": "2026-12-11T10:00:00+00:00", "note": "reserve for notebook",
        })
        db.upsert_gpu_lease_row(conn, {
            "gpu_id": 2, "task_id": "t-live", "owner": "backend", "pid": os.getpid(),
            "host": "local-box", "reserved_at": "2026-12-11T10:00:00+00:00",
            "updated_at": "2026-12-11T10:00:00+00:00", "note": "run eval.py",
        })
    conn.close()

    state: Dict[str, object] = {}
    stale1 = routine.probe_gpu_leases(state, root_dir=data_dir, hostname="local-box")
    assert [s["gpu_id"] for s in stale1] == [0]

    # Second pass deduplicates the same stale lease.
    stale2 = routine.probe_gpu_leases(state, root_dir=data_dir, hostname="local-box")
    assert stale2 == []

    events = db.query_events(kind="lease.stale", root_dir=data_dir)
    assert len(events) == 1


def test_transcript_outage_monitor_detects_and_dedupes(tstack_env: Dict[str, Path], tmp_path: Path) -> None:
    data_dir = tstack_env["data_dir"]
    db.sync_from_files(data_dir)
    tx = tmp_path / "backend-session.jsonl"
    tx.write_text(
        json.dumps({"type": "assistant", "message": {"content": "working"}}) + "\n"
        + json.dumps({"type": "turn_ended", "error": "Authentication error: OAuth token expired"}) + "\n",
        encoding="utf-8",
    )

    alerts: List[str] = []
    state: Dict[str, object] = {}
    values = config.load()
    hits1 = routine.check_manager_transcripts(
        state, values, live_names=["backend"],
        transcript_finder=lambda name: tx if name == "backend" else None,
        root_dir=data_dir, alert_fn=alerts.append,
    )
    assert len(hits1) == 1
    assert hits1[0]["kind"] == "authentication_error"
    assert len(alerts) == 1

    # Second check same outage wave -> deduped (0 new events, 0 duplicate alerts).
    hits2 = routine.check_manager_transcripts(
        state, values, live_names=["backend"],
        transcript_finder=lambda name: tx if name == "backend" else None,
        root_dir=data_dir, alert_fn=alerts.append,
    )
    assert hits2 == []
    assert len(alerts) == 1


def test_daemon_alias_help(tstack_env: Dict[str, Path]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["daemon", "--help"])
    assert exc.value.code == 0


def test_routine_evolve_strictly_opt_in_by_default(
    tstack_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """When self-evolve.json is missing, disabled, or SWARM_SELF_EVOLVE=0, daemon never runs watchdog/schedules."""
    from tstack import evolve

    data_dir = tstack_env["data_dir"]
    monkeypatch.delenv("SWARM_SELF_EVOLVE", raising=False)
    monkeypatch.setattr(routine.herdr, "agents", lambda: [])
    monkeypatch.setattr(routine.herdr, "screen", lambda name: "")
    monkeypatch.setattr(routine, "notices", lambda s, v, o: None)
    monkeypatch.setattr(routine, "hourly_memory_sync", lambda v: None)

    wd_calls: List[int] = []
    sched_calls: List[int] = []
    monkeypatch.setattr(evolve, "check_wedged_workers", lambda *a, **k: wd_calls.append(1) or [])
    monkeypatch.setattr(evolve, "check_self_evolve_schedules", lambda *a, **k: sched_calls.append(1) or [])

    t0 = datetime(2026, 12, 11, 10, 0, 0).astimezone()

    # 1. Missing self-evolve.json -> inactive
    state: Dict[str, object] = {}
    routine.one_pass(state, force_check=True, force_hourly=True, now=t0, now_ts=t0.timestamp())
    assert wd_calls == []
    assert sched_calls == []

    # 2. self-evolve.json with enabled: false -> inactive
    cfg_path = data_dir / "self-evolve.json"
    cfg_path.write_text(json.dumps({"schema_version": 1, "enabled": False, "schedules": []}), encoding="utf-8")
    routine.one_pass(state, force_check=True, force_hourly=True, now=t0, now_ts=t0.timestamp())
    assert wd_calls == []
    assert sched_calls == []

    # 3. enabled: true but SWARM_SELF_EVOLVE=0 -> inactive
    cfg_path.write_text(json.dumps({"schema_version": 1, "enabled": True, "schedules": []}), encoding="utf-8")
    monkeypatch.setenv("SWARM_SELF_EVOLVE", "0")
    routine.one_pass(state, force_check=True, force_hourly=True, now=t0, now_ts=t0.timestamp())
    assert wd_calls == []
    assert sched_calls == []

    # 4. enabled: true without kill switch -> both watchdog and schedules run
    monkeypatch.delenv("SWARM_SELF_EVOLVE", raising=False)
    routine.one_pass(state, force_check=True, force_hourly=True, now=t0, now_ts=t0.timestamp())
    assert len(wd_calls) == 1
    assert len(sched_calls) == 1


def test_routine_merges_cli_trigger_state_and_avoids_duplicate_wake(
    tstack_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opus polish fix #2: daemon and CLI share routine-state.json and merge schedule state cleanly."""
    from datetime import timedelta
    from tstack import evolve

    data_dir = tstack_env["data_dir"]
    monkeypatch.delenv("SWARM_SELF_EVOLVE", raising=False)
    cfg_path = data_dir / "self-evolve.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "enabled": True,
                "env_override": "SWARM_SELF_EVOLVE",
                "max_concurrent_workers": 2,
                "schedules": [
                    {
                        "id": "weekly",
                        "owner": "overall",
                        "cadence_days": 7,
                        "prompt": "Run weekly audit.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(routine.herdr, "agents", lambda: [])
    monkeypatch.setattr(evolve.herdr, "agents", lambda: [])
    monkeypatch.setattr(routine.herdr, "screen", lambda name: "")
    monkeypatch.setattr(routine, "notices", lambda s, v, o: None)
    monkeypatch.setattr(routine, "hourly_memory_sync", lambda v: None)
    monkeypatch.setattr(evolve, "check_wedged_workers", lambda *a, **k: [])

    wakes_sent: List[tuple] = []
    monkeypatch.setattr(
        evolve, "send_background", lambda owner, msg, **kw: wakes_sent.append((owner, msg)) or True
    )

    t0 = datetime(2026, 12, 1, 10, 0, 0).astimezone()
    t_manual = t0 + timedelta(days=6, hours=20)
    t_tick_after_manual = t_manual + timedelta(minutes=1)
    t_after_7d = t0 + timedelta(days=7, minutes=5)

    # 1. Baseline hourly pass seeds `weekly` at t0 and saves to routine-state.json.
    in_mem_state: Dict[str, object] = {}
    routine.one_pass(in_mem_state, force_hourly=True, now=t0, now_ts=t0.timestamp())
    routine.save_state(in_mem_state)
    assert wakes_sent == []

    # 2. Operator runs CLI `swarm evolve trigger weekly` at t0 + 6d20h.
    trig = evolve.trigger_schedule("weekly", now=t_manual, root_dir=data_dir)
    assert trig["sent"] is True
    assert len(wakes_sent) == 1

    # 3. Regular 60s daemon tick with stale in-memory state must merge disk state and NOT clobber manual trigger!
    in_mem_state["last_check"] = t_tick_after_manual.timestamp()
    in_mem_state["last_hourly"] = t_tick_after_manual.timestamp()
    routine.one_pass(in_mem_state, now=t_tick_after_manual, now_ts=t_tick_after_manual.timestamp())
    routine.save_state(in_mem_state)

    expected_iso = t_manual.isoformat(timespec="seconds")
    persisted = json.loads(routine.state_path().read_text(encoding="utf-8"))
    assert persisted["self_evolve_schedules"]["weekly"]["last_run"] == expected_iso
    assert persisted["self_evolve_schedules"]["weekly"]["last_trigger"] == "manual"

    # 4. Hourly pass at t0 + 7d5m must NOT send a duplicate wake!
    routine.one_pass(in_mem_state, force_hourly=True, now=t_after_7d, now_ts=t_after_7d.timestamp())
    routine.save_state(in_mem_state)
    assert len(wakes_sent) == 1
    final_state = json.loads(routine.state_path().read_text(encoding="utf-8"))
    assert final_state["self_evolve_schedules"]["weekly"]["last_run"] == expected_iso
    assert final_state["self_evolve_schedules"]["weekly"]["last_trigger"] == "manual"


def test_routine_merges_cli_watchdog_alert_and_still_prunes_done_panes(
    tstack_env: Dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opus polish fix #2: daemon merges CLI watchdog alerts and still prunes completed panes cleanly."""
    from datetime import timedelta
    from tstack import evolve

    data_dir = tstack_env["data_dir"]
    monkeypatch.delenv("SWARM_SELF_EVOLVE", raising=False)
    (data_dir / "self-evolve.json").write_text(
        json.dumps({"schema_version": 1, "enabled": True, "schedules": []}),
        encoding="utf-8",
    )

    claude_dir = tmp_path / "claude"
    tx = claude_dir / "proj" / "sess-wd.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text(
        json.dumps({"type": "agent-name", "agentName": "backend-w5"}) + "\n"
        + json.dumps({"type": "user", "message": {"content": "turn"}}) + "\n",
        encoding="utf-8",
    )
    # Point config memory.claude_transcripts_dir to tmp claude_dir via monkeypatch.
    orig_find = evolve.find_worker_transcript
    monkeypatch.setattr(
        evolve,
        "find_worker_transcript",
        lambda pane_id, **kw: orig_find(pane_id, **{**kw, "claude_dir": claude_dir}),
    )

    agents = [
        {
            "name": "backend-w5",
            "pane_id": "w5:p2",
            "agent": "claude",
            "agent_status": "working",
            "state_change_seq": 10,
        }
    ]

    monkeypatch.setattr(routine.herdr, "agents", lambda: agents)
    monkeypatch.setattr(evolve.herdr, "agents", lambda: agents)
    monkeypatch.setattr(evolve.herdr, "call", lambda *a, **k: {"process_info": {"foreground_processes": []}})
    monkeypatch.setattr(routine.herdr, "screen", lambda name: "frozen")
    monkeypatch.setattr(evolve.herdr, "screen", lambda target: "frozen")
    monkeypatch.setattr(routine, "notices", lambda s, v, o: None)
    monkeypatch.setattr(routine, "hourly_memory_sync", lambda v: None)

    alerts_sent: List[tuple] = []
    monkeypatch.setattr(
        evolve, "send_background", lambda owner, msg, **kw: alerts_sent.append((owner, msg)) or True
    )

    t0 = 1_800_000_000.0
    dt0 = datetime.fromtimestamp(t0).astimezone()
    in_mem_state: Dict[str, object] = {}

    # 1. Daemon observes worker at t0.
    routine.one_pass(in_mem_state, force_check=True, now=dt0, now_ts=t0)
    routine.save_state(in_mem_state)
    assert alerts_sent == []

    # 2. CLI `watchdog --alert` runs at t0 + 30m -> sends 1 alert and updates disk state.
    cli_state = evolve.load_state(routine.state_path())
    cli_report = evolve.inspect_wedged_workers(
        cli_state, now_ts=t0 + 1800, root_dir=data_dir, dry_run=False
    )
    evolve.save_state(cli_state, routine.state_path())
    assert len(cli_report["alerts"]) == 1
    assert len(alerts_sent) == 1

    # 3. Non-check daemon tick at t0 + 31m preserves CLI's alerted_seq/alerted_at.
    in_mem_state["last_check"] = t0 + 1860
    in_mem_state["last_hourly"] = t0 + 1860
    routine.one_pass(in_mem_state, now=dt0 + timedelta(minutes=31), now_ts=t0 + 1860)
    routine.save_state(in_mem_state)
    mid_state = json.loads(routine.state_path().read_text(encoding="utf-8"))
    assert mid_state["watchdog_panes"]["w5:p2"]["alerted_seq"] == 10
    assert mid_state["watchdog_panes"]["w5:p2"]["alerted_at"] == pytest.approx(t0 + 1800)

    # 4. Watchdog check tick at t0 + 40m dedupes (0 duplicate alerts).
    routine.one_pass(in_mem_state, force_check=True, now=dt0 + timedelta(minutes=40), now_ts=t0 + 2400)
    routine.save_state(in_mem_state)
    assert len(alerts_sent) == 1

    # 5. Pane leaves `working` -> pruned cleanly without resurrecting from disk.
    agents[0]["agent_status"] = "done"
    routine.one_pass(in_mem_state, force_check=True, now=dt0 + timedelta(minutes=45), now_ts=t0 + 2700)
    routine.save_state(in_mem_state)
    final_state = json.loads(routine.state_path().read_text(encoding="utf-8"))
    assert final_state["watchdog_panes"] == {}
