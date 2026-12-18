"""Unit and CLI tests for lib/tstack/models.py (catalog, discovery, telemetry, bounded self-switch)."""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

from tstack import cli, config, db, herdr, managers, models, routine, tasks


def _write_discover_script(path: Path, output_text: str, exit_code: int = 0) -> List[str]:
    """Write a small portable Python script that prints `output_text` and exits with `exit_code`."""
    script = (
        "import sys\n"
        f"sys.stdout.write({output_text!r})\n"
        f"sys.exit({int(exit_code)})\n"
    )
    path.write_text(script, encoding="utf-8")
    return [sys.executable, str(path)]


# --- 1. Defaults, overrides, and registry integrity -------------------------


def test_defaults_respect_agent_config_without_writing_file(tstack_env: Dict[str, Path]) -> None:
    data_dir = tstack_env["data_dir"]
    cfg = config.load()
    cfg["agent"]["manager_model"] = "custom-mgr"
    cfg["agent"]["worker_model"] = "custom-wrk"

    data, path, exists = models.load_models(cfg, root_dir=data_dir)
    assert exists is False
    assert path == data_dir / "models.json"
    assert not path.exists()
    assert data["manager"]["default"] == "custom-mgr"
    assert data["manager"]["allowed"] == ["custom-mgr", "custom-wrk"]
    assert data["code"]["default"] == "custom-wrk"
    assert data["code"]["hard"] == "custom-mgr"
    assert data["code"]["fast"] == "haiku"
    assert "custom-mgr" in data["catalog"]
    assert "custom-wrk" in data["catalog"]
    assert "opus" in data["catalog"]
    assert "sonnet" in data["catalog"]
    assert "haiku" in data["catalog"]


def test_existing_models_json_overrides_and_never_overwritten(
    tstack_env: Dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tstack_env["data_dir"]
    mpath = data_dir / "models.json"
    custom = {
        "schema_version": 1,
        "manager": {
            "default": "opus",
            "allowed": ["opus", "sonnet"],
            "per_manager": {"backend": "sonnet"},
            "self_switch_cooldown_hours": 12,
            "allow_restricted_self_switch": False,
            "context_ceilings": {
                "default": {"restart_at": 78, "early_restart_at": 84},
                "per_model": {"sonnet": {"restart_at": 70, "early_restart_at": 75}},
                "per_manager": {"overall": {"restart_at": 82, "early_restart_at": 88}},
            },
        },
        "code": {"default": "sonnet", "hard": "opus", "fast": "haiku"},
        "write": "sonnet",
        "review": "opus",
        "research": ["opus"],
        "catalog": {
            "opus": {"role": "manager", "cost": "high", "strengths": "Deep design", "caveats": "", "restricted": False},
            "sonnet": {"role": "worker", "cost": "medium", "strengths": "Fast coding", "caveats": "", "restricted": False},
        },
        "not_used": [],
        "discover_cmd": [],
    }
    raw_text = json.dumps(custom, indent=2) + "\n"
    mpath.write_text(raw_text, encoding="utf-8")

    cfg = config.load()
    assert models.manager_model_for(cfg, "backend", root_dir=data_dir) == "sonnet"
    assert models.manager_model_for(cfg, "overall", root_dir=data_dir) == "opus"
    assert models.worker_model_for(cfg, tier="default", root_dir=data_dir) == "sonnet"
    assert models.worker_model_for(cfg, tier="hard", root_dir=data_dir) == "opus"
    assert models.worker_model_for(cfg, tier="fast", root_dir=data_dir) == "haiku"

    # Context ceilings precedence: per_manager > per_model > default.
    assert models.context_ceilings_for(cfg, "overall", root_dir=data_dir) == (82.0, 88.0)
    assert models.context_ceilings_for(cfg, "backend", root_dir=data_dir) == (70.0, 75.0)
    assert models.context_ceilings_for(cfg, "unknown", root_dir=data_dir) == (78.0, 84.0)

    # Read CLI commands never mutate existing models.json.
    assert cli.main(["models"]) == 0
    assert cli.main(["models", "--json"]) == 0
    assert cli.main(["models", "catalog", "--compact"]) == 0
    assert cli.main(["models", "catalog", "--json"]) == 0
    capsys.readouterr()
    assert mpath.read_text(encoding="utf-8") == raw_text


# --- 2. swarm brief integration & size budget -------------------------------


def test_brief_injects_model_catalog_within_budget(tstack_env: Dict[str, Path]) -> None:
    data_dir = tstack_env["data_dir"]
    assert cli.main(["init"]) == 0
    (data_dir / "handoffs" / "backend.md").write_text(
        "# Backend handoff\n\nLive state: indexing.\n" + ("notes " * 400),
        encoding="utf-8",
    )

    brief_full = tasks.build_brief("backend", root_dir=data_dir, max_bytes=8192)
    assert len(brief_full.encode("utf-8")) <= 8192
    assert "## Model catalog" in brief_full
    assert "`opus`" in brief_full
    assert "`sonnet`" in brief_full
    assert "Routing:" in brief_full
    assert "Backend handoff" in brief_full

    brief_tight = tasks.build_brief("backend", root_dir=data_dir, max_bytes=1024)
    assert len(brief_tight.encode("utf-8")) <= 1024
    assert "## Model catalog" in brief_tight
    assert "Backend handoff" in brief_tight


# --- 3. Parsing & pluggable CLI discovery (`swarm models check`) ------------


def test_parse_discovered_models_formats_and_family_grouping() -> None:
    # Line format with labels and restricted marker.
    text = (
        "Available models\n"
        "auto - Auto\n"
        "claude-opus-4-6-high - Claude Opus 4.6 High\n"
        "claude-opus-4-6-medium - Claude Opus 4.6 Medium\n"
        "claude-sonnet-4-6 - Claude Sonnet 4.6\n"
        "preview-x-max - Preview X Max (restricted)\n"
        "Tip: pass --model\n"
    )
    entries = models.parse_discovered_models(text)
    slugs = [e["slug"] for e in entries]
    assert slugs == [
        "claude-opus-4-6-high",
        "claude-opus-4-6-medium",
        "claude-sonnet-4-6",
        "preview-x-max",
    ]
    grouped = models.group_by_family(entries)
    assert sorted(grouped.keys()) == ["claude-opus-4-6", "claude-sonnet-4-6", "preview-x"]
    assert grouped["claude-opus-4-6"]["slugs"] == ["claude-opus-4-6-high", "claude-opus-4-6-medium"]
    assert grouped["preview-x"]["restricted"] is True

    # JSON format.
    json_out = json.dumps(
        {
            "models": [
                {"id": "opus", "label": "Opus"},
                {"slug": "sonnet-fast", "description": "Sonnet Fast"},
                {"name": "exp-alpha", "restricted": True},
            ]
        }
    )
    json_entries = models.parse_discovered_models(json_out)
    assert [e["slug"] for e in json_entries] == ["opus", "sonnet-fast", "exp-alpha"]
    assert json_entries[2]["restricted"] is True

    # Plain one-slug-per-line format.
    plain_entries = models.parse_discovered_models("# comment\nopus\nsonnet\nhaiku\n")
    assert [e["slug"] for e in plain_entries] == ["opus", "sonnet", "haiku"]


def test_models_check_unconfigured_graceful(
    tstack_env: Dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tstack_env["data_dir"]
    assert cli.main(["models", "check", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["configured"] is False
    assert payload["needs_you_updated"] is False
    assert not (data_dir / "swarm.db").exists()
    assert not (data_dir / "needs-you" / "overall.md").exists()

    assert cli.main(["models", "check"]) == 0
    out = capsys.readouterr().out
    assert "not configured" in out.lower()


def test_models_check_discovery_needs_you_sections_and_protections(
    tstack_env: Dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tstack_env["data_dir"]
    script = tmp_path / "discover.py"
    initial_out = (
        "claude-opus-4-6 - Claude Opus 4.6\n"
        "claude-sonnet-4-6 - Claude Sonnet 4.6\n"
        "claude-haiku-4-5 - Claude Haiku 4.5\n"
        "codex-5 - Codex 5\n"
    )
    cmd = _write_discover_script(script, initial_out)

    # Configure discover_cmd in models.json.
    reg = models.default_models_data(config.load())
    reg["discover_cmd"] = cmd
    models.save_models_atomic(reg, data_dir / "models.json")

    # 1. Dry-run before baseline -> does not write swarm.db.
    assert cli.main(["models", "check", "--dry-run", "--json"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["configured"] is True
    assert dry["dry_run"] is True
    assert dry["would_seed_baseline"] is True
    assert dry["total_families"] == 4
    assert not (data_dir / "swarm.db").exists()

    # 2. Real first check seeds baseline.
    assert cli.main(["models", "check", "--json"]) == 0
    seed = json.loads(capsys.readouterr().out)
    assert seed["baseline_seeded"] is True
    assert seed["total_families"] == 4
    assert models.last_check_date(root_dir=data_dir) is not None

    # 3. Empty/failed parse must fail and NEVER clobber saved snapshot.
    prev_snapshot = db.query_kv_meta(models.CLI_SNAPSHOT_KEY, root_dir=data_dir)
    _write_discover_script(script, "Available models\nTip: empty\n")
    assert cli.main(["models", "check"]) == 2
    capsys.readouterr()
    assert db.query_kv_meta(models.CLI_SNAPSHOT_KEY, root_dir=data_dir) == prev_snapshot

    # 4. Shrink >50% (1 family vs 4) must refuse without --allow-shrink.
    _write_discover_script(script, "claude-opus-4-6 - Claude Opus 4.6\n")
    assert cli.main(["models", "check"]) == 2
    capsys.readouterr()
    assert db.query_kv_meta(models.CLI_SNAPSHOT_KEY, root_dir=data_dir) == prev_snapshot

    # 5. Prepare needs-you/overall.md with an active item + ## Done section.
    ny_path = data_dir / "needs-you" / "overall.md"
    ny_path.parent.mkdir(parents=True, exist_ok=True)
    ny_path.write_text(
        "# Needs you (overall)\n\n"
        "## 1. Existing decision\n\n"
        "- Choose branch name.\n\n"
        "## Done\n\n"
        "- Old settled item.\n",
        encoding="utf-8",
    )

    # 6. New model family appears -> dry-run previews without editing needs-you or snapshot.
    updated_out = initial_out + "claude-opus-5-0 - Claude Opus 5.0 (restricted)\n"
    _write_discover_script(script, updated_out)
    assert cli.main(["models", "check", "--dry-run", "--json"]) == 0
    dry_diff = json.loads(capsys.readouterr().out)
    assert dry_diff["new_families"] == ["claude-opus-5-0"]
    assert dry_diff["needs_you_updated"] is False
    assert "claude-opus-5-0" not in ny_path.read_text(encoding="utf-8")

    # 7. Real run appends numbered item #2 BEFORE ## Done and records model.discovery event.
    assert cli.main(["models", "check", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["new_families"] == ["claude-opus-5-0"]
    assert res["needs_you_updated"] is True

    ny_text = ny_path.read_text(encoding="utf-8")
    idx_item1 = ny_text.index("## 1. Existing decision")
    idx_item2 = ny_text.index("## 2. New CLI model family: `claude-opus-5-0`")
    idx_done = ny_text.index("## Done")
    assert idx_item1 < idx_item2 < idx_done
    assert "**(restricted)**" in ny_text

    events = db.query_events(kind="model.discovery", root_dir=data_dir)
    assert len(events) == 1
    assert "claude-opus-5-0" in events[0]["summary"]

    # 8. Deduplication: calling append_discovery_needs_you again for same family is a no-op.
    updated, added = models.append_discovery_needs_you(
        data_dir,
        [{"family": "claude-opus-5-0", "sample_label": "Claude Opus 5.0", "slugs": ["claude-opus-5-0"]}],
    )
    assert updated is False
    assert added == []


def test_needs_you_settled_first_and_trailing_settled_layouts(tmp_path: Path) -> None:
    ny_path = tmp_path / "needs-you" / "overall.md"
    ny_path.parent.mkdir(parents=True, exist_ok=True)
    ny_path.write_text(
        "# Needs you\n\n"
        "## Settled\n\n"
        "- Old answered item.\n\n"
        "## Still open\n\n"
        "## 1. Keep cache?\n\n"
        "- Yes or no.\n",
        encoding="utf-8",
    )
    updated, added = models.append_discovery_needs_you(
        tmp_path,
        [{"family": "model-next", "sample_label": "Model Next", "slugs": ["model-next"]}],
        now=dt.datetime(2026, 12, 17, 9, 0, 0).astimezone(),
    )
    assert updated is True
    assert added == ["model-next"]
    text = ny_path.read_text(encoding="utf-8")
    assert text.index("## Settled") < text.index("## Still open") < text.index("## 2. New CLI model family: `model-next`")


# --- 4. Daily daemon hook & routine status ----------------------------------


def test_daily_models_check_idempotent_and_shown_in_routine_status(
    tstack_env: Dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tstack_env["data_dir"]
    script = tmp_path / "daily-discover.py"
    call_log = tmp_path / "calls.txt"
    script.write_text(
        "import pathlib, sys\n"
        f"with open({str(call_log)!r}, 'a', encoding='utf-8') as f: f.write('call\\n')\n"
        "sys.stdout.write('opus - Opus\\nsonnet - Sonnet\\n')\n",
        encoding="utf-8",
    )

    # Configure via config.json `models.discover_cmd`.
    raw_cfg = json.loads(tstack_env["config"].read_text(encoding="utf-8"))
    raw_cfg["models"] = {"discover_cmd": [sys.executable, str(script)]}
    tstack_env["config"].write_text(json.dumps(raw_cfg, indent=2) + "\n", encoding="utf-8")

    monkeypatch.setattr(routine.herdr, "agents", lambda: [])
    monkeypatch.setattr(routine.herdr, "screen", lambda name: "")
    monkeypatch.setattr(routine, "notices", lambda s, v, o: None)
    monkeypatch.setattr(routine, "hourly_memory_sync", lambda v: None)

    day1 = dt.datetime(2026, 12, 17, 10, 0, 0).astimezone()
    day1_later = dt.datetime(2026, 12, 17, 12, 0, 0).astimezone()
    day2 = dt.datetime(2026, 12, 18, 10, 0, 0).astimezone()

    state: Dict[str, Any] = {}
    lines1 = routine.one_pass(state, force_hourly=True, now=day1, now_ts=day1.timestamp())
    assert any("models check:" in line for line in lines1)
    assert len(call_log.read_text(encoding="utf-8").splitlines()) == 1

    # Second hourly pass same day -> skipped (already checked today).
    lines2 = routine.one_pass(state, force_hourly=True, now=day1_later, now_ts=day1_later.timestamp())
    assert not any("models check:" in line for line in lines2)
    assert len(call_log.read_text(encoding="utf-8").splitlines()) == 1

    # Next calendar day -> runs once again.
    lines3 = routine.one_pass(state, force_hourly=True, now=day2, now_ts=day2.timestamp())
    assert any("models check:" in line for line in lines3)
    assert len(call_log.read_text(encoding="utf-8").splitlines()) == 2

    # `swarm routine status` displays `Last model check:`.
    assert cli.main(["routine", "status"]) == 0
    status_out = capsys.readouterr().out
    assert "Last model check: 2026-12-18" in status_out


# --- 5. Bounded manager self-switch (`swarm models switch` / `model-switch`) -


def test_manager_self_switch_policy_cooldown_and_persistence(
    tstack_env: Dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tstack_env["data_dir"]
    mpath = data_dir / "models.json"
    reg = models.default_models_data(config.load())
    reg["manager"]["allowed"] = ["opus", "sonnet", "restricted-preview"]
    reg["catalog"]["restricted-preview"] = {
        "role": "experimental",
        "cost": "high",
        "strengths": "Preview",
        "caveats": "Restricted",
        "restricted": True,
    }
    models.save_models_atomic(reg, mpath)

    # 1. Unknown manager rejected.
    with pytest.raises(models.SwarmModelsError, match="unknown manager"):
        models.switch_manager_model("ghost", "sonnet", reason="test", root_dir=data_dir)

    # 2. Disallowed model rejected.
    with pytest.raises(models.SwarmModelsError, match="not in manager.allowed"):
        models.switch_manager_model("backend", "haiku", reason="cheaper", root_dir=data_dir)

    # 3. Restricted model rejected when allow_restricted_self_switch is false.
    with pytest.raises(models.SwarmModelsError, match="marked restricted"):
        models.switch_manager_model("backend", "restricted-preview", reason="try", root_dir=data_dir)

    # 4. Dry-run succeeds without modifying models.json or swarm.db.
    assert cli.main(["model-switch", "backend", "sonnet", "--reason", "faster triage", "--dry-run", "--json"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["dry_run"] is True
    assert dry["new_model"] == "sonnet"
    assert models.manager_model_for(config.load(), "backend", root_dir=data_dir) == "opus"

    # 5. Real switch via top-level `model-switch` alias persists atomically and logs event.
    t0 = dt.datetime(2026, 12, 17, 10, 0, 0).astimezone()
    res = models.switch_manager_model(
        "backend", "sonnet", reason="routine triage sprint", root_dir=data_dir, now=t0
    )
    assert res["old_model"] == "opus"
    assert res["new_model"] == "sonnet"
    assert models.manager_model_for(config.load(), "backend", root_dir=data_dir) == "sonnet"
    assert managers._manager_model("backend", config.load()) == "sonnet"

    # 6. Immediate second switch blocked by 24h cooldown.
    t_soon = t0 + dt.timedelta(hours=2)
    with pytest.raises(models.SwarmModelsError, match="cooldown active"):
        models.switch_manager_model(
            "backend", "opus", reason="hard refactor", root_dir=data_dir, now=t_soon
        )

    # 7. `--force` bypasses cooldown.
    forced = models.switch_manager_model(
        "backend", "opus", reason="urgent architecture review", force=True, root_dir=data_dir, now=t_soon
    )
    assert forced["forced"] is True
    assert models.manager_model_for(config.load(), "backend", root_dir=data_dir) == "opus"

    # 8. After cooldown expires (25h later), normal switch via `swarm models switch` succeeds.
    t_after = t_soon + dt.timedelta(hours=25)
    after = models.switch_manager_model(
        "backend", "sonnet", reason="back to routine", root_dir=data_dir, now=t_after
    )
    assert after["new_model"] == "sonnet"

    events = db.query_events(kind="model.manager_switch", root_dir=data_dir)
    assert len(events) == 3


# --- 6. Telemetry: worker start, log-miss, and stats ------------------------


def test_worker_start_telemetry_and_log_miss_stats(
    tstack_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tstack_env["data_dir"]
    assert cli.main(["init"]) == 0
    assert cli.main(["new", "parse-fix", "--owner", "backend", "--title", "Fix parser", "--request", "Fix it"]) == 0
    capsys.readouterr()

    started: List[tuple] = []
    monkeypatch.setattr(herdr, "agents", lambda: [])
    monkeypatch.setattr(herdr, "workspace_named", lambda name: {"workspace_id": "ws-1"})
    monkeypatch.setattr(herdr, "tab_named", lambda ws, label: {"tab_id": "tab-1"})
    monkeypatch.setattr(herdr, "tab_panes", lambda ws, tid: [{"pane_id": "w1:p1", "agent": None}])
    monkeypatch.setattr(herdr, "free_shell", lambda pane: True)
    monkeypatch.setattr(herdr, "run_in_pane", lambda pane, cmd: None)
    monkeypatch.setattr(herdr, "start_agent", lambda w, p, m, pr: started.append((w, p, m)))
    monkeypatch.setattr(herdr, "call", lambda *a, **k: {})
    monkeypatch.setattr(managers, "spawn_waiter", lambda w, m, t: None)

    assert cli.main([
        "start-worker", "backend", "--task", "parse-fix", "--model", "sonnet", "--reason", "routine bugfix"
    ]) == 0
    capsys.readouterr()
    assert started == [("backend-w1", "w1:p1", "sonnet")]

    # Log a worker miss with escalation.
    assert cli.main([
        "models", "log-miss",
        "--model", "sonnet",
        "--task", "parse-fix",
        "--reason", "missed edge case in recursive grammar",
        "--manager", "backend",
        "--escalated-to", "opus",
        "--json",
    ]) == 0
    miss_payload = json.loads(capsys.readouterr().out)
    assert miss_payload["kind"] == "model.worker_miss"
    assert miss_payload["escalated_to"] == "opus"

    # Also record an old event outside the 7-day window to verify date filtering.
    old_ts = (dt.datetime.now().astimezone() - dt.timedelta(days=45)).isoformat(timespec="seconds")
    models.record_worker_start(model="haiku", worker="backend-w99", manager="backend", root_dir=data_dir, ts=old_ts)

    assert cli.main(["models", "stats", "--days", "7", "--json"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["total_starts"] == 1
    assert stats["total_misses"] == 1
    assert stats["by_model"]["sonnet"]["starts"] == 1
    assert stats["by_model"]["sonnet"]["misses"] == 1
    assert stats["by_model"]["sonnet"]["miss_rate"] == 1.0
    assert stats["by_model"]["sonnet"]["escalations"] == {"opus": 1}
    assert "haiku" not in stats["by_model"]

    assert cli.main(["models", "stats", "--days", "7"]) == 0
    rendered = capsys.readouterr().out
    assert "# Model telemetry (last 7 days)" in rendered
    assert "`sonnet`" in rendered
    assert "100.0%" in rendered


def test_models_config_validator(tstack_env: Dict[str, Path]) -> None:
    cfg = config.load()
    assert models.validate(cfg) == []
    cfg["models"] = {"discover_cmd": "not-a-list"}
    assert any("discover_cmd" in msg for msg in models.validate(cfg))
    cfg["models"] = {"discover_cmd": ["ok", ""]}
    assert any("discover_cmd" in msg for msg in models.validate(cfg))
    cfg["models"] = {"discover_cmd": ["my-cli", "--list-models"]}
    assert models.validate(cfg) == []


def test_switch_bootstraps_missing_models_json_and_respects_no_self_switch(
    tstack_env: Dict[str, Path],
) -> None:
    data_dir = tstack_env["data_dir"]
    mpath = data_dir / "models.json"
    assert not mpath.exists()

    # Switching when models.json does not exist writes a minimal override file only.
    res = models.switch_manager_model("backend", "sonnet", reason="bootstrap test", root_dir=data_dir)
    assert res["new_model"] == "sonnet"
    assert res["changed"] is True
    assert mpath.is_file()
    saved = json.loads(mpath.read_text(encoding="utf-8"))
    assert saved == {"manager": {"per_manager": {"backend": "sonnet"}}}

    # `no_self_switch: true` blocks switching unless `allow_restricted_self_switch: true`.
    custom = models.default_models_data(config.load())
    custom["manager"]["per_manager"]["backend"] = "sonnet"
    custom["manager"]["allowed"].append("preview-guarded")
    custom["catalog"]["preview-guarded"] = {
        "role": "preview",
        "cost": "high",
        "strengths": "Guarded",
        "caveats": "",
        "no_self_switch": True,
    }
    models.save_models_atomic(custom, mpath)

    with pytest.raises(models.SwarmModelsError, match="marked restricted"):
        models.switch_manager_model(
            "backend", "preview-guarded", reason="test", force=True, root_dir=data_dir
        )

    custom["manager"]["allow_restricted_self_switch"] = True
    models.save_models_atomic(custom, mpath)
    allowed_res = models.switch_manager_model(
        "backend", "preview-guarded", reason="explicitly enabled", force=True, root_dir=data_dir
    )
    assert allowed_res["new_model"] == "preview-guarded"
    assert allowed_res["changed"] is True


def test_ensure_manager_and_restart_use_per_manager_model(
    tstack_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tstack_env["data_dir"]
    models.switch_manager_model("backend", "sonnet", reason="use sonnet", root_dir=data_dir)

    started: List[tuple] = []
    monkeypatch.setattr(herdr, "workspace_named", lambda name: {"workspace_id": "ws-b"})
    monkeypatch.setattr(herdr, "tab_named", lambda ws, label: {"tab_id": f"tab-{label}"})
    monkeypatch.setattr(herdr, "tab_panes", lambda ws, tid: [{"pane_id": "p-mgr", "agent": None}])
    monkeypatch.setattr(herdr, "free_shell", lambda pane: True)
    monkeypatch.setattr(herdr, "agent_named", lambda name: None)
    monkeypatch.setattr(herdr, "start_agent", lambda n, p, m, pr: started.append((n, p, m)))

    managers.ensure_manager("backend", config.load())
    assert started == [("backend", "p-mgr", "sonnet")]

    # Restart also uses switched model.
    started.clear()
    monkeypatch.setattr(herdr, "agent_named", lambda name: {"name": name, "pane_id": "p-mgr", "agent_status": "idle"})
    monkeypatch.setattr(herdr, "call", lambda *a, **k: {})
    monkeypatch.setattr(herdr, "prompt", lambda name, text: None)
    monkeypatch.setattr(herdr, "wait_free_shell", lambda pane, timeout=60: True)
    monkeypatch.setattr(managers.time, "sleep", lambda _s: None)

    assert cli.main(["restart", "backend", "--handoff-written"]) == 0
    assert started == [("backend", "p-mgr", "sonnet")]


def test_start_worker_telemetry_is_fail_open(
    tstack_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["init"]) == 0
    assert cli.main(["new", "fail-open", "--owner", "backend", "--title", "Fail open", "--request", "Test"]) == 0
    capsys.readouterr()

    monkeypatch.setattr(herdr, "agents", lambda: [])
    monkeypatch.setattr(herdr, "workspace_named", lambda name: {"workspace_id": "ws-1"})
    monkeypatch.setattr(herdr, "tab_named", lambda ws, label: {"tab_id": "tab-1"})
    monkeypatch.setattr(herdr, "tab_panes", lambda ws, tid: [{"pane_id": "w1:p1", "agent": None}])
    monkeypatch.setattr(herdr, "free_shell", lambda pane: True)
    monkeypatch.setattr(herdr, "run_in_pane", lambda pane, cmd: None)
    monkeypatch.setattr(herdr, "start_agent", lambda w, p, m, pr: None)
    monkeypatch.setattr(herdr, "call", lambda *a, **k: {})
    monkeypatch.setattr(managers, "spawn_waiter", lambda w, m, t: None)
    monkeypatch.setattr(models, "record_worker_start", lambda **kw: (_ for _ in ()).throw(RuntimeError("db locked")))

    assert cli.main(["start-worker", "backend", "--task", "fail-open", "--reason", "test"]) == 0
    captured = capsys.readouterr()
    assert "warning: worker start telemetry failed" in captured.err
    assert "Started backend-w1" in captured.out


def test_needs_you_replaces_closed_placeholder_before_settled(tmp_path: Path) -> None:
    ny_path = tmp_path / "needs-you" / "overall.md"
    ny_path.parent.mkdir(parents=True, exist_ok=True)
    ny_path.write_text(
        "# Needs you (overall)\n\n"
        "Nothing needs you right now.\n\n"
        "## Settled\n\n"
        "- Previous item.\n",
        encoding="utf-8",
    )
    updated, added = models.append_discovery_needs_you(
        tmp_path,
        [{"family": "fresh-model", "sample_label": "Fresh Model", "slugs": ["fresh-model"]}],
    )
    assert updated is True
    assert added == ["fresh-model"]
    text = ny_path.read_text(encoding="utf-8")
    assert "Nothing needs you right now." not in text
    assert text.index("## 1. New CLI model family: `fresh-model`") < text.index("## Settled")


# --- 7. Regression tests: minimal switch, partial models.json, tight brief, nits -


def test_first_switch_does_not_freeze_live_config_settings(
    tstack_env: Dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tstack_env["data_dir"]
    mpath = data_dir / "models.json"
    assert not mpath.exists()

    # First switch with no prior models.json writes ONLY manager.per_manager override.
    assert cli.main(["model-switch", "backend", "sonnet", "--reason", "test", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["changed"] is True
    assert payload["new_model"] == "sonnet"
    assert json.loads(mpath.read_text(encoding="utf-8")) == {
        "manager": {"per_manager": {"backend": "sonnet"}}
    }

    # Edit config.json after the first switch; un-overridden settings must stay live.
    discover_script = tmp_path / "live-discover.py"
    discover_cmd = _write_discover_script(discover_script, "opus - Opus\nsonnet - Sonnet\n")
    raw_cfg = json.loads(tstack_env["config"].read_text(encoding="utf-8"))
    raw_cfg["agent"] = {"manager_model": "custom-mgr", "worker_model": "custom-wrk"}
    raw_cfg["routine"] = {"restart_at": 72, "early_restart_at": 79}
    raw_cfg["models"] = {"discover_cmd": discover_cmd}
    tstack_env["config"].write_text(json.dumps(raw_cfg, indent=2) + "\n", encoding="utf-8")

    live_cfg = config.load()
    assert models.manager_model_for(live_cfg, "backend", root_dir=data_dir) == "sonnet"
    assert models.manager_model_for(live_cfg, "overall", root_dir=data_dir) == "custom-mgr"
    assert models.worker_model_for(live_cfg, tier="default", root_dir=data_dir) == "custom-wrk"
    assert models.worker_model_for(live_cfg, tier="hard", root_dir=data_dir) == "custom-mgr"
    assert models.worker_model_for(live_cfg, tier="fast", root_dir=data_dir) == "haiku"
    assert models.context_ceilings_for(live_cfg, "overall", root_dir=data_dir) is None
    assert models.context_ceilings_for(live_cfg, "backend", root_dir=data_dir) is None
    assert routine.manager_context_ceilings("overall", live_cfg) == (72.0, 79.0)
    assert routine.manager_context_ceilings("backend", live_cfg) == (72.0, 79.0)
    assert models.resolve_discover_cmd(live_cfg, root_dir=data_dir) == discover_cmd


def test_partial_models_json_with_only_discover_cmd_supports_catalog_and_switch(
    tstack_env: Dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tstack_env["data_dir"]
    mpath = data_dir / "models.json"
    discover_cmd = _write_discover_script(tmp_path / "d.py", "opus - Opus\nsonnet - Sonnet\n")
    mpath.write_text(json.dumps({"discover_cmd": discover_cmd}, indent=2) + "\n", encoding="utf-8")

    # Catalog inherits defaults cleanly when models.json only sets discover_cmd.
    assert cli.main(["models", "catalog"]) == 0
    cat_out = capsys.readouterr().out
    assert "`opus`" in cat_out
    assert "`sonnet`" in cat_out
    assert "No catalog entries found." not in cat_out

    assert cli.main(["models", "catalog", "--compact"]) == 0
    compact_out = capsys.readouterr().out
    assert "`opus`" in compact_out
    assert "Routing:" in compact_out

    # Self-switch inherits manager.allowed from live config and keeps models.json minimal.
    assert cli.main(["model-switch", "backend", "sonnet", "--reason", "partial file", "--json"]) == 0
    sw = json.loads(capsys.readouterr().out)
    assert sw["changed"] is True
    assert sw["new_model"] == "sonnet"
    persisted = json.loads(mpath.read_text(encoding="utf-8"))
    assert persisted == {
        "discover_cmd": discover_cmd,
        "manager": {"per_manager": {"backend": "sonnet"}},
    }


def test_brief_tight_budgets_preserve_handoff_and_standard_includes_catalog(
    tstack_env: Dict[str, Path],
) -> None:
    data_dir = tstack_env["data_dir"]
    assert cli.main(["init"]) == 0
    (data_dir / "handoffs" / "backend.md").write_text(
        "# Backend handoff\n\nLive state: indexing shards.\n" + ("details " * 400),
        encoding="utf-8",
    )

    brief_400 = tasks.build_brief("backend", root_dir=data_dir, max_bytes=400)
    assert len(brief_400.encode("utf-8")) <= 400
    assert "## Handoff" in brief_400
    assert "Backend handoff" in brief_400
    assert "## Model catalog" not in brief_400

    brief_512 = tasks.build_brief("backend", root_dir=data_dir, max_bytes=512)
    assert len(brief_512.encode("utf-8")) <= 512
    assert "## Handoff" in brief_512
    assert "Backend handoff" in brief_512
    assert "Live state: indexing shards." in brief_512
    assert "## Model catalog" not in brief_512

    brief_8192 = tasks.build_brief("backend", root_dir=data_dir, max_bytes=8192)
    assert len(brief_8192.encode("utf-8")) <= 8192
    assert "## Model catalog" in brief_8192
    assert "## Handoff" in brief_8192
    assert "Backend handoff" in brief_8192


def test_switch_noop_skips_write_event_and_cooldown(
    tstack_env: Dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tstack_env["data_dir"]
    mpath = data_dir / "models.json"
    t0 = dt.datetime(2026, 12, 17, 10, 0, 0).astimezone()

    # Backend already resolves to default `opus` -> no-op, no file write, no event, no cooldown.
    noop = models.switch_manager_model(
        "backend", "opus", reason="confirm opus", root_dir=data_dir, now=t0
    )
    assert noop["changed"] is False
    assert noop["old_model"] == "opus"
    assert noop["new_model"] == "opus"
    assert not mpath.exists()
    assert not (data_dir / "swarm.db").exists()

    # Immediate real switch succeeds because the no-op did not start a 24h cooldown.
    real = models.switch_manager_model(
        "backend", "sonnet", reason="triage sprint", root_dir=data_dir, now=t0 + dt.timedelta(minutes=5)
    )
    assert real["changed"] is True
    assert len(db.query_events(kind="model.manager_switch", root_dir=data_dir)) == 1

    # Repeating the active model during cooldown is still a clean no-op with no extra event.
    assert cli.main(["model-switch", "backend", "sonnet", "--reason", "stay on sonnet", "--json"]) == 0
    repeat = json.loads(capsys.readouterr().out)
    assert repeat["changed"] is False
    assert len(db.query_events(kind="model.manager_switch", root_dir=data_dir)) == 1


def test_needs_you_numbering_avoids_collision_with_settled_headings(tmp_path: Path) -> None:
    ny_path = tmp_path / "needs-you" / "overall.md"
    ny_path.parent.mkdir(parents=True, exist_ok=True)
    ny_path.write_text(
        "# Needs you (overall)\n\n"
        "## 1. Active question\n\n"
        "- Pick option A or B.\n\n"
        "## Settled\n\n"
        "## 2. Settled earlier\n\n"
        "- Already decided.\n\n"
        "## 5. Older settled decision\n\n"
        "- Closed.\n",
        encoding="utf-8",
    )
    updated, added = models.append_discovery_needs_you(
        tmp_path,
        [{"family": "new-fam", "sample_label": "New Fam", "slugs": ["new-fam"]}],
        now=dt.datetime(2026, 12, 17, 12, 0, 0).astimezone(),
    )
    assert updated is True
    assert added == ["new-fam"]
    text = ny_path.read_text(encoding="utf-8")
    assert "## 6. New CLI model family: `new-fam`" in text
    assert text.index("## 1. Active question") < text.index("## 6. New CLI model family: `new-fam`") < text.index("## Settled")


def test_needs_you_numbering_respects_plain_numbered_items(tmp_path: Path) -> None:
    ny_path = tmp_path / "needs-you" / "overall.md"
    ny_path.parent.mkdir(parents=True, exist_ok=True)
    ny_path.write_text(
        "# Needs you (overall)\n\n"
        "1. Approve the deploy plan?\n"
        "2. Pick a dataset split.\n",
        encoding="utf-8",
    )
    updated, added = models.append_discovery_needs_you(
        tmp_path,
        [{"family": "plain-fam", "sample_label": "Plain Fam", "slugs": ["plain-fam"]}],
        now=dt.datetime(2026, 12, 17, 12, 0, 0).astimezone(),
    )
    assert updated is True
    assert added == ["plain-fam"]
    text = ny_path.read_text(encoding="utf-8")
    assert "## 3. New CLI model family: `plain-fam`" in text
    parsed = db.parse_needs_you_file(ny_path)
    assert [item["item_index"] for item in parsed] == [1, 2, 3]


def test_brief_does_not_call_query_model_stats(
    tstack_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tstack_env["data_dir"]
    assert cli.main(["init"]) == 0
    (data_dir / "handoffs" / "backend.md").write_text("# Backend handoff\n\nReady.\n", encoding="utf-8")

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("swarm brief must not scan swarm.db via query_model_stats")

    monkeypatch.setattr(models, "query_model_stats", _boom)
    brief = tasks.build_brief("backend", root_dir=data_dir, max_bytes=8192)
    assert "## Model catalog" in brief
    assert "Backend handoff" in brief

