"""Shared pytest fixtures for tstack unit and integration tests."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Dict

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
LIB_DIR = REPO_ROOT / "lib"
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))


@pytest.fixture()
def tstack_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    """Isolated TSTACK_CONFIG, memory_dir, data_dir, workspace, and bin_dir."""
    workspace = tmp_path / "work"
    memory_dir = tmp_path / "memory"
    data_dir = tmp_path / "data"
    bin_dir = tmp_path / "bin"
    cfg_file = tmp_path / "config.json"
    herdr_cfg = tmp_path / "herdr-config.toml"

    workspace.mkdir(parents=True, exist_ok=True)
    (memory_dir / "nodes" / "backend").mkdir(parents=True, exist_ok=True)
    (memory_dir / "nodes" / "overall").mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)

    cfg = {
        "user": "tester",
        "workspace": str(workspace),
        "memory_dir": str(memory_dir),
        "data_dir": str(data_dir),
        "bin_dir": str(bin_dir),
        "swarm": {
            "overall": "overall",
            "managers": {
                "overall": {"role": "overall", "node": "overall", "cwd": str(workspace)},
                "backend": {"role": "domain", "node": "backend", "cwd": str(workspace)},
            },
        },
        "inbox": {
            "just_finished_hours": 48.0,
            "aliases": {"be": "backend"},
        },
    }
    cfg_file.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    monkeypatch.setenv("TSTACK_CONFIG", str(cfg_file))
    monkeypatch.setenv("SWARM_DIR", str(data_dir))
    monkeypatch.setenv("HERDR_CONFIG_PATH", str(herdr_cfg))

    return {
        "root": tmp_path,
        "workspace": workspace,
        "memory_dir": memory_dir,
        "data_dir": data_dir,
        "bin_dir": bin_dir,
        "config": cfg_file,
        "herdr_config": herdr_cfg,
    }
