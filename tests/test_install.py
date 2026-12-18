"""Tests for install.sh (--dry-run and idempotent isolated install) and CLI help smoke checks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_install_dry_run_exits_zero(tmp_path: Path) -> None:
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "TSTACK_CONFIG": str(tmp_path / "config.json"),
        "HERDR_CONFIG_PATH": str(tmp_path / "herdr.toml"),
    }
    proc = subprocess.run(
        ["bash", str(REPO_ROOT / "install.sh"), "--dry-run"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Dry run: nothing written." in proc.stdout
    assert not (tmp_path / "config.json").exists()


def test_install_idempotent_isolated(tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    herdr_cfg = tmp_path / "herdr.toml"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "TSTACK_CONFIG": str(cfg),
        "HERDR_CONFIG_PATH": str(herdr_cfg),
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    for run_idx in range(2):
        proc = subprocess.run(
            ["bash", str(REPO_ROOT / "install.sh")],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"run {run_idx + 1} failed: {proc.stderr}\n{proc.stdout}"

    assert cfg.is_file()
    raw = json.loads(cfg.read_text(encoding="utf-8"))
    assert raw["routine"]["morning_restart"] is False
    assert raw["routine"]["restart_at"] == 80

    # herdr.toml has the `swarm inbox` popup binding exactly once after two runs.
    toml_text = herdr_cfg.read_text(encoding="utf-8")
    assert toml_text.count('command = "swarm inbox"') == 1
    assert 'key = "prefix+i"' in toml_text

    # self-evolve-codebase skill installed idempotently with tstack skill marker.
    skill_path = tmp_path / ".claude" / "skills" / "self-evolve-codebase" / "SKILL.md"
    assert skill_path.is_file()
    skill_text = skill_path.read_text(encoding="utf-8")
    assert "<!-- tstack skill -->" in skill_text
    assert "self-evolve-codebase" in skill_text
    assert "paired A/B benchmark check" in skill_text


def test_bin_swarm_help_entrypoints() -> None:
    bin_swarm = REPO_ROOT / "bin" / "swarm"
    for argv in (["--help"], ["db", "--help"], ["sql", "--help"], ["inbox", "--help"],
                 ["go", "--help"], ["memory", "--help"], ["daemon", "--help"],
                 ["evolve", "--help"], ["evolve", "digest", "--help"], ["evolve", "status", "--help"],
                 ["evolve", "watchdog", "--help"], ["evolve", "trigger", "--help"],
                 ["models", "--help"], ["models", "catalog", "--help"], ["models", "check", "--help"],
                 ["models", "switch", "--help"], ["models", "stats", "--help"], ["models", "log-miss", "--help"],
                 ["model-switch", "--help"],
                 ["brief", "--help"], ["friction", "--help"], ["metrics", "--help"]):
        proc = subprocess.run(
            [sys.executable, str(bin_swarm), *argv],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{argv} failed: {proc.stderr}"
