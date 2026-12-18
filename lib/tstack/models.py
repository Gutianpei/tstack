"""Capability-aware model catalog, pluggable CLI discovery, worker telemetry, and manager self-switch.

    swarm models [--json]
    swarm models catalog [--compact] [--days 30] [--json]
    swarm models check [--dry-run] [--json]
    swarm models switch <manager> <slug> --reason WHY [--dry-run] [--force] [--json]
    swarm model-switch  <manager> <slug> --reason WHY [--dry-run] [--force] [--json]
    swarm models stats [--days 30] [--json]
    swarm models log-miss --model SLUG --task ID --reason WHY [--manager MGR] [--escalated-to SLUG]

Python 3.9+ stdlib only. Uses `<data_dir>/models.json` (with clean defaults when absent)
and existing `<data_dir>/swarm.db` (`kv_meta` and `events`) without schema changes.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union

from . import agent, config, db, tasks
from .util import SwarmError

DEFAULT_MODELS_FILENAME = "models.json"
CLI_SNAPSHOT_KEY = "models.cli_snapshot"
LAST_CHECK_DATE_KEY = "models.last_check_date"
DEFAULT_COOLDOWN_HOURS = 24.0
DEFAULT_BRIEF_MAX_BYTES = 1200

_EFFORT_MODE_TOKENS: FrozenSet[str] = frozenset(
    {
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "none",
        "minimal",
        "fast",
        "thinking",
        "extra",
    }
)

_PARAM_SUFFIX_RE = re.compile(r"\[[^\]]*\]$")
_RESTRICTED_LABEL_RE = re.compile(
    r"\(\s*(?:restricted|no[-_\s]*self[-_\s]*switch)\s*\)",
    re.IGNORECASE,
)
_SLUG_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_SETTLED_HEADING_RE = re.compile(
    r"^#{2,6}\s+(?:settled|done|answered|dropped|closed|resolved)\b",
    re.IGNORECASE,
)
_SETTLED_PARAGRAPH_RE = re.compile(
    r"^(?:settled|done|answered|dropped)\b(?:[\s:\d(]|$)",
    re.IGNORECASE,
)
_NUMBERED_HEADING_RE = re.compile(r"^#{2,4}\s+(\d+)\.\s+")
_NO_MERGE_KEYS: FrozenSet[str] = frozenset({"catalog", "per_manager", "per_model"})


class SwarmModelsError(SwarmError):
    """User-facing error in model catalog, discovery, telemetry, or switch operations."""


# --- Atomic file I/O, locking, and registry loading -------------------------


@contextlib.contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive POSIX `fcntl.flock` lock on `lock_path` using a fresh FD."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _write_text_atomic(path: Path, text: str) -> None:
    """Write text to a temp file in the same directory, chmod 0644, and `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=str(path.parent),
        prefix=f".{path.name}.",
        delete=False,
    )
    try:
        with handle:
            handle.write(text)
        os.chmod(handle.name, 0o644)
        os.replace(handle.name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            Path(handle.name).unlink()
        raise


def _now_aware(now: Optional[dt.datetime] = None) -> dt.datetime:
    ref = now if now is not None else dt.datetime.now().astimezone()
    return ref if ref.tzinfo is not None else ref.astimezone()


def _load_cfg(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return cfg if cfg is not None else config.load(required=False)


def resolve_models_path(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    root_dir: Optional[Union[Path, str]] = None,
    models_file: Optional[Union[Path, str]] = None,
) -> Path:
    """Resolve `<data_dir>/models.json` unless overridden by `models_file` or `root_dir`."""
    if models_file is not None:
        return Path(models_file).expanduser().absolute()
    if root_dir is not None:
        return Path(root_dir).expanduser().absolute() / DEFAULT_MODELS_FILENAME
    return config.data_dir(_load_cfg(cfg)).absolute() / DEFAULT_MODELS_FILENAME


def default_models_data(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Build portable default model registry respecting `agent.manager_model` and `agent.worker_model`."""
    values = _load_cfg(cfg)
    agent_cfg = config.section("agent", values)
    routine_cfg = config.section("routine", values)
    models_cfg = config.section("models", values)

    mgr_model = str(agent_cfg.get("manager_model") or "opus").strip() or "opus"
    wrk_model = str(agent_cfg.get("worker_model") or "sonnet").strip() or "sonnet"
    fast_model = "haiku"

    allowed: List[str] = []
    for slug in (mgr_model, wrk_model):
        if slug and slug not in allowed:
            allowed.append(slug)

    raw_routine = values.get("routine") if isinstance(values.get("routine"), dict) else {}
    if "restart_at" in raw_routine and raw_routine["restart_at"] is not None:
        restart_raw = raw_routine["restart_at"]
    elif "context_restart_percent" in raw_routine and raw_routine["context_restart_percent"] is not None:
        restart_raw = raw_routine["context_restart_percent"]
    else:
        restart_raw = routine_cfg.get("restart_at", 80)
    restart_at: Union[int, float] = (
        restart_raw
        if isinstance(restart_raw, (int, float)) and not isinstance(restart_raw, bool)
        else 80
    )
    early_raw = routine_cfg.get("early_restart_at")
    early_at: Union[int, float] = (
        early_raw
        if isinstance(early_raw, (int, float)) and not isinstance(early_raw, bool)
        else 85
    )

    catalog: Dict[str, Dict[str, Any]] = {}
    base_entries: Dict[str, Dict[str, Any]] = {
        "opus": {
            "role": "manager / hard",
            "cost": "high",
            "strengths": "Architecture, hard debugging, multi-file design, code review",
            "caveats": "Higher cost and latency; reserve for complex work or retries",
            "restricted": False,
        },
        "sonnet": {
            "role": "worker / default",
            "cost": "medium",
            "strengths": "Everyday coding, tests, refactors, scripts, and docs",
            "caveats": "Escalate to manager model after a miss on hard reasoning",
            "restricted": False,
        },
        "haiku": {
            "role": "fast / lightweight",
            "cost": "low",
            "strengths": "Quick lookups, formatting, simple edits, and triage",
            "caveats": "Not for complex architecture or subtle concurrency fixes",
            "restricted": False,
        },
    }

    if mgr_model not in base_entries:
        catalog[mgr_model] = {
            "role": "manager / hard",
            "cost": "high",
            "strengths": "Configured default manager model for planning and hard tasks",
            "caveats": "",
            "restricted": False,
        }
    if wrk_model not in base_entries and wrk_model not in catalog:
        catalog[wrk_model] = {
            "role": "worker / default",
            "cost": "medium",
            "strengths": "Configured default worker model for routine tasks",
            "caveats": "",
            "restricted": False,
        }
    for slug, entry in base_entries.items():
        if slug not in catalog:
            catalog[slug] = copy.deepcopy(entry)

    raw_discover = models_cfg.get("discover_cmd")
    discover_cmd = (
        [str(tok) for tok in raw_discover if isinstance(tok, str) and tok.strip()]
        if isinstance(raw_discover, list)
        else []
    )

    return {
        "schema_version": 1,
        "manager": {
            "default": mgr_model,
            "allowed": allowed,
            "per_manager": {},
            "self_switch_cooldown_hours": int(DEFAULT_COOLDOWN_HOURS),
            "allow_restricted_self_switch": False,
            "context_ceilings": {
                "default": {
                    "restart_at": restart_at,
                    "early_restart_at": early_at,
                },
                "per_model": {},
                "per_manager": {},
            },
        },
        "code": {
            "default": wrk_model,
            "hard": mgr_model,
            "fast": fast_model,
        },
        "write": wrk_model,
        "review": mgr_model,
        "research": [mgr_model],
        "catalog": catalog,
        "not_used": [],
        "discover_cmd": discover_cmd,
    }


def _deep_merge_models(
    base: Mapping[str, Any], override: Mapping[str, Any]
) -> Dict[str, Any]:
    """Deep-merge partial `models.json` overrides over live `config.json`-derived defaults."""
    merged = copy.deepcopy(dict(base))
    for key, value in override.items():
        if (
            isinstance(value, Mapping)
            and isinstance(merged.get(key), dict)
            and key not in _NO_MERGE_KEYS
        ):
            merged[key] = _deep_merge_models(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _load_raw_models(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    root_dir: Optional[Union[Path, str]] = None,
    models_file: Optional[Union[Path, str]] = None,
) -> Tuple[Dict[str, Any], Path, bool]:
    """Read raw `models.json` from disk without merging defaults.

    Returns `(raw_data, path, exists_on_disk)`.
    """
    path = resolve_models_path(cfg, root_dir=root_dir, models_file=models_file)
    if not path.is_file():
        return {}, path, False
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SwarmModelsError(f"cannot read {path}: {exc}") from None
    if not isinstance(parsed, dict):
        raise SwarmModelsError(f"{path} must contain a JSON object")
    return parsed, path, True


def load_models(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    root_dir: Optional[Union[Path, str]] = None,
    models_file: Optional[Union[Path, str]] = None,
) -> Tuple[Dict[str, Any], Path, bool]:
    """Load `models.json` deep-merged over live `config.json` defaults, without writing to disk.

    Returns `(data, path, exists_on_disk)`.
    """
    values = _load_cfg(cfg)
    raw, path, exists = _load_raw_models(values, root_dir=root_dir, models_file=models_file)
    defaults = default_models_data(values)
    if not exists:
        return defaults, path, False
    return _deep_merge_models(defaults, raw), path, True


def save_models_atomic(data: Mapping[str, Any], path: Path) -> Path:
    """Atomically write `models.json` (temp file in same directory + `os.replace`)."""
    payload = json.dumps(dict(data), indent=2) + "\n"
    _write_text_atomic(path, payload)
    return path


def resolve_discover_cmd(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    data: Optional[Mapping[str, Any]] = None,
    root_dir: Optional[Union[Path, str]] = None,
    models_file: Optional[Union[Path, str]] = None,
) -> List[str]:
    """Resolve optional `discover_cmd` argv list from `models.json` first, then `config.json`."""
    values = _load_cfg(cfg)
    raw: Any = None
    if data is not None:
        raw = data.get("discover_cmd")
    else:
        path = resolve_models_path(values, root_dir=root_dir, models_file=models_file)
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded.get("discover_cmd")
            except (OSError, ValueError):
                raw = None
    if isinstance(raw, list):
        tokens = [str(item) for item in raw if isinstance(item, str) and item.strip()]
        if tokens:
            return tokens
    cfg_raw = config.section("models", values).get("discover_cmd")
    if isinstance(cfg_raw, list):
        tokens = [str(item) for item in cfg_raw if isinstance(item, str) and item.strip()]
        if tokens:
            return tokens
    return []


def manager_model_for(
    cfg: Optional[Dict[str, Any]],
    manager: str,
    *,
    root_dir: Optional[Union[Path, str]] = None,
    models_file: Optional[Union[Path, str]] = None,
) -> str:
    """Resolve active model for `manager` from `models.json`, falling back to `agent.manager_model`."""
    values = _load_cfg(cfg)
    fallback = agent.model_for("manager", values)
    path = resolve_models_path(values, root_dir=root_dir, models_file=models_file)
    if not path.is_file():
        return fallback
    try:
        data, _, _ = load_models(values, root_dir=root_dir, models_file=models_file)
    except SwarmModelsError:
        return fallback
    mgr_cfg = data.get("manager")
    if not isinstance(mgr_cfg, Mapping):
        return fallback
    per_mgr = mgr_cfg.get("per_manager")
    if isinstance(per_mgr, Mapping):
        specific = str(per_mgr.get(manager) or "").strip()
        if specific:
            return specific
    default_slug = str(mgr_cfg.get("default") or "").strip()
    return default_slug or fallback


def worker_model_for(
    cfg: Optional[Dict[str, Any]],
    *,
    tier: str = "default",
    root_dir: Optional[Union[Path, str]] = None,
    models_file: Optional[Union[Path, str]] = None,
) -> str:
    """Resolve worker model for `tier` (`default`, `hard`, `fast`) from `models.json` or `agent.worker_model`."""
    values = _load_cfg(cfg)
    fallback = agent.model_for("worker", values)
    path = resolve_models_path(values, root_dir=root_dir, models_file=models_file)
    if not path.is_file():
        return fallback
    try:
        data, _, _ = load_models(values, root_dir=root_dir, models_file=models_file)
    except SwarmModelsError:
        return fallback
    code_cfg = data.get("code")
    if isinstance(code_cfg, Mapping):
        chosen = str(code_cfg.get(tier) or code_cfg.get("default") or "").strip()
        if chosen:
            return chosen
    return fallback


def context_ceilings_for(
    cfg: Optional[Dict[str, Any]],
    manager: str,
    *,
    root_dir: Optional[Union[Path, str]] = None,
    models_file: Optional[Union[Path, str]] = None,
) -> Optional[Tuple[float, float]]:
    """Return `(restart_at, early_restart_at)` override from `models.json` if configured, else None."""
    values = _load_cfg(cfg)
    try:
        raw, _, exists = _load_raw_models(values, root_dir=root_dir, models_file=models_file)
    except SwarmModelsError:
        return None
    if not exists:
        return None
    mgr_cfg = raw.get("manager")
    if not isinstance(mgr_cfg, Mapping):
        return None
    ceilings = mgr_cfg.get("context_ceilings")
    if not isinstance(ceilings, Mapping):
        return None

    active_model = manager_model_for(values, manager, root_dir=root_dir, models_file=models_file)
    per_mgr = ceilings.get("per_manager") if isinstance(ceilings.get("per_manager"), Mapping) else {}
    per_model = ceilings.get("per_model") if isinstance(ceilings.get("per_model"), Mapping) else {}
    default_entry = ceilings.get("default") if isinstance(ceilings.get("default"), Mapping) else {}

    chosen: Optional[Mapping[str, Any]] = None
    for candidate in (per_mgr.get(manager), per_model.get(active_model), default_entry):
        if isinstance(candidate, Mapping) and (
            candidate.get("restart_at") is not None or candidate.get("early_restart_at") is not None
        ):
            chosen = candidate
            break
    if chosen is None:
        return None

    routine_cfg = config.section("routine", values)
    base_restart = float(routine_cfg.get("restart_at", 80) if routine_cfg.get("restart_at") is not None else 80)
    base_early = float(routine_cfg.get("early_restart_at", 85) if routine_cfg.get("early_restart_at") is not None else 85)

    r_raw = chosen.get("restart_at")
    e_raw = chosen.get("early_restart_at")
    restart_at = float(r_raw) if isinstance(r_raw, (int, float)) and not isinstance(r_raw, bool) else base_restart
    early_at = float(e_raw) if isinstance(e_raw, (int, float)) and not isinstance(e_raw, bool) else base_early
    if early_at > 0 and restart_at > 0 and early_at < restart_at:
        early_at = restart_at
    return restart_at, early_at


def _truncate_utf8(text: str, limit: int, suffix: str = "") -> str:
    """Truncate `text` so its UTF-8 byte length is strictly `<= limit`."""
    if limit <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    suffix_bytes = suffix.encode("utf-8")
    if limit <= len(suffix_bytes):
        return suffix_bytes[:limit].decode("utf-8", errors="ignore")
    keep = limit - len(suffix_bytes)
    cut = raw[:keep].decode("utf-8", errors="ignore")
    last_nl = cut.rfind("\n")
    if last_nl > len(cut) // 2:
        cut = cut[:last_nl]
    return cut.rstrip() + suffix


# --- Worker & miss telemetry (swarm.db events) ------------------------------


def record_worker_start(
    *,
    model: str,
    worker: str,
    pane: str = "",
    manager: str = "",
    task: str = "",
    reason: str = "",
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    ts: Optional[str] = None,
) -> int:
    """Record a `model.worker_start` event in `swarm.db`."""
    slug = str(model or "").strip()
    worker_name = str(worker or "").strip()
    actor = str(manager or "").strip() or "unknown"
    task_id = str(task or "").strip()
    pane_id = str(pane or "").strip()
    why = " ".join(str(reason or "").split())

    target = task_id or worker_name or slug
    summary = f"started {worker_name or 'worker'} on {slug}"
    if task_id:
        summary += f" for {task_id}"
    if why:
        summary += f" ({why[:120]})"

    details = {
        "model": slug,
        "worker": worker_name,
        "pane": pane_id,
        "task": task_id,
        "reason": why,
    }
    conn = db.connect(root_dir, db_file=db_file)
    try:
        with conn:
            return db.record_event(
                conn,
                "model.worker_start",
                summary,
                actor=actor,
                target=target,
                details=details,
                ts=ts,
            )
    finally:
        conn.close()


def record_worker_miss(
    *,
    model: str,
    task: str,
    reason: str,
    manager: str = "",
    escalated_to: str = "",
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    ts: Optional[str] = None,
) -> int:
    """Record a `model.worker_miss` event in `swarm.db`."""
    slug = str(model or "").strip()
    task_id = str(task or "").strip()
    why = " ".join(str(reason or "").split())
    actor = str(manager or os.environ.get("SWARM_AGENT") or "").strip() or "unknown"
    esc = str(escalated_to or "").strip()

    if not slug:
        raise SwarmModelsError("--model must not be empty")
    if not task_id:
        raise SwarmModelsError("--task must not be empty")
    if not why:
        raise SwarmModelsError("--reason must not be empty")

    summary = f"worker miss on {slug} for {task_id}: {why[:160]}"
    if esc:
        summary += f" (escalated to {esc})"
    details: Dict[str, Any] = {
        "model": slug,
        "task": task_id,
        "reason": why,
    }
    if esc:
        details["escalated_to"] = esc

    conn = db.connect(root_dir, db_file=db_file)
    try:
        with conn:
            return db.record_event(
                conn,
                "model.worker_miss",
                summary,
                actor=actor,
                target=task_id,
                details=details,
                ts=ts,
            )
    finally:
        conn.close()


def query_model_stats(
    *,
    days: int = 30,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    now: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """Aggregate worker starts, worker misses, miss rates, and manager switches over `days`."""
    if days <= 0:
        raise SwarmModelsError("--days must be positive")
    ref_now = _now_aware(now)
    cutoff_utc = (ref_now - dt.timedelta(days=int(days))).astimezone(dt.timezone.utc)

    empty: Dict[str, Any] = {
        "days": int(days),
        "total_starts": 0,
        "total_misses": 0,
        "total_switches": 0,
        "by_model": {},
        "switches": [],
    }
    path = db.db_path(root_dir, db_file)
    if not path.is_file():
        return empty

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = db.connect(root_dir, db_file=db_file)
        rows = conn.execute(
            """
            SELECT id, ts, kind, actor, target, summary, details_json
            FROM events
            WHERE kind IN ('model.worker_start', 'model.worker_miss', 'model.manager_switch')
            ORDER BY id DESC
            """
        ).fetchall()
    finally:
        if conn is not None:
            conn.close()

    by_model: Dict[str, Dict[str, Any]] = {}
    switches: List[Dict[str, Any]] = []
    total_starts = 0
    total_misses = 0

    for row in rows:
        ev_dt = db.parse_iso_dt(row["ts"])
        if ev_dt is None or ev_dt.astimezone(dt.timezone.utc) < cutoff_utc:
            continue
        details: Dict[str, Any] = {}
        raw_details = row["details_json"]
        if raw_details:
            try:
                parsed = json.loads(raw_details)
                if isinstance(parsed, dict):
                    details = parsed
            except ValueError:
                details = {}

        kind = str(row["kind"])
        if kind == "model.worker_start":
            slug = str(details.get("model") or "").strip() or "unknown"
            bucket = by_model.setdefault(
                slug, {"starts": 0, "misses": 0, "miss_rate": None, "escalations": {}}
            )
            bucket["starts"] += 1
            total_starts += 1
        elif kind == "model.worker_miss":
            slug = str(details.get("model") or "").strip() or "unknown"
            bucket = by_model.setdefault(
                slug, {"starts": 0, "misses": 0, "miss_rate": None, "escalations": {}}
            )
            bucket["misses"] += 1
            total_misses += 1
            esc = str(details.get("escalated_to") or "").strip()
            if esc:
                esc_map = bucket["escalations"]
                esc_map[esc] = int(esc_map.get(esc, 0)) + 1
        elif kind == "model.manager_switch":
            switches.append(
                {
                    "ts": str(row["ts"]),
                    "manager": str(row["target"] or row["actor"] or ""),
                    "old_model": str(details.get("old_model") or ""),
                    "new_model": str(details.get("new_model") or ""),
                    "reason": str(details.get("reason") or ""),
                    "forced": bool(details.get("forced")),
                }
            )

    for bucket in by_model.values():
        starts = int(bucket["starts"])
        misses = int(bucket["misses"])
        bucket["miss_rate"] = round(misses / starts, 4) if starts > 0 else None

    return {
        "days": int(days),
        "total_starts": total_starts,
        "total_misses": total_misses,
        "total_switches": len(switches),
        "by_model": dict(sorted(by_model.items())),
        "switches": switches,
    }


def _safe_query_model_stats(
    *,
    days: int = 30,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    now: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """Fail-open wrapper around `query_model_stats`."""
    try:
        return query_model_stats(days=days, root_dir=root_dir, db_file=db_file, now=now)
    except Exception:
        return {
            "days": int(days),
            "total_starts": 0,
            "total_misses": 0,
            "total_switches": 0,
            "by_model": {},
            "switches": [],
        }


def format_stats(stats: Mapping[str, Any]) -> str:
    """Format `query_model_stats()` output as readable Markdown."""
    days = stats.get("days", 30)
    lines = [
        f"# Model telemetry (last {days} days)",
        (
            f"- Worker starts: {stats.get('total_starts', 0)} | "
            f"Misses: {stats.get('total_misses', 0)} | "
            f"Manager switches: {stats.get('total_switches', 0)}"
        ),
        "",
    ]
    by_model = stats.get("by_model") or {}
    if by_model:
        lines.extend(
            [
                "| Model | Starts | Misses | Miss rate |",
                "| --- | ---: | ---: | ---: |",
            ]
        )
        for slug, row in sorted(by_model.items()):
            rate = row.get("miss_rate")
            rate_str = f"{rate * 100:.1f}%" if isinstance(rate, (int, float)) else "-"
            lines.append(
                f"| `{slug}` | {row.get('starts', 0)} | {row.get('misses', 0)} | {rate_str} |"
            )
    else:
        lines.append("No worker starts or model misses recorded in window.")

    switches = stats.get("switches") or []
    lines.extend(["", "## Manager switches"])
    if switches:
        for sw in switches:
            old_m = sw.get("old_model") or "default"
            new_m = sw.get("new_model") or "?"
            why = sw.get("reason") or "-"
            lines.append(
                f"- [{sw.get('ts', '')}] `{sw.get('manager', '')}`: `{old_m}` to `{new_m}` ({why})"
            )
    else:
        lines.append("No manager switches in window.")
    return "\n".join(lines)


# --- Catalog formatting & swarm brief section -------------------------------


def _escape_md_cell(text: Any) -> str:
    return " ".join(str(text or "").split()).replace("|", "\\|")


def _as_slug_list(value: Any) -> List[str]:
    if isinstance(value, str):
        cleaned = value.strip()
        return [cleaned] if cleaned else []
    if isinstance(value, (list, tuple)):
        out: List[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
        return out
    if isinstance(value, Mapping):
        out = []
        for item in value.values():
            for slug in _as_slug_list(item):
                if slug not in out:
                    out.append(slug)
        return out
    return []


def _entry_is_restricted(entry: Mapping[str, Any]) -> bool:
    return bool(entry.get("restricted") or entry.get("no_self_switch"))


def build_routing_rule(data: Mapping[str, Any]) -> str:
    """Derive compact routing summary dynamically from `models.json` routing keys."""
    parts: List[str] = []
    code = data.get("code") if isinstance(data.get("code"), Mapping) else {}
    default_code = _as_slug_list(code.get("default"))
    if default_code:
        parts.append(f"Routine: {' + '.join(default_code)}")
    hard_code = _as_slug_list(code.get("hard"))
    if hard_code:
        parts.append(f"Hard/retry: {' + '.join(hard_code)}")
    fast_code = _as_slug_list(code.get("fast"))
    if fast_code:
        parts.append(f"Fast: {' + '.join(fast_code)}")
    review = _as_slug_list(data.get("review"))
    if review:
        parts.append(f"Review: {' + '.join(review)}")
    research = _as_slug_list(data.get("research"))
    if research:
        parts.append(f"Research: {' + '.join(research)}")
    return " | ".join(parts)


def format_models_overview(
    data: Mapping[str, Any],
    path: Path,
    *,
    exists: bool,
    cfg: Optional[Dict[str, Any]] = None,
) -> str:
    """Format default `swarm models` summary showing active models and registry path."""
    mgr_cfg = data.get("manager") if isinstance(data.get("manager"), Mapping) else {}
    code_cfg = data.get("code") if isinstance(data.get("code"), Mapping) else {}
    per_mgr = mgr_cfg.get("per_manager") if isinstance(mgr_cfg.get("per_manager"), Mapping) else {}
    allowed = _as_slug_list(mgr_cfg.get("allowed"))
    discover_cmd = resolve_discover_cmd(cfg, data=data)

    source_note = "file" if exists else "defaults (models.json not created yet)"
    lines = [
        f"Registry: {path} ({source_note})",
        f"Manager default: {mgr_cfg.get('default') or '-'} (allowed: {', '.join(allowed) or 'none'})",
        (
            f"Code: default={code_cfg.get('default') or '-'}, "
            f"hard={code_cfg.get('hard') or '-'}, fast={code_cfg.get('fast') or '-'}"
        ),
        (
            f"Write: {data.get('write') or '-'} | Review: {', '.join(_as_slug_list(data.get('review'))) or '-'} | "
            f"Research: {', '.join(_as_slug_list(data.get('research'))) or '-'}"
        ),
        f"Discovery command: {' '.join(discover_cmd) if discover_cmd else 'not configured'}",
    ]
    if per_mgr:
        overrides = ", ".join(f"{k}={v}" for k, v in sorted(per_mgr.items()))
        lines.append(f"Manager overrides: {overrides}")
    routing = build_routing_rule(data)
    if routing:
        lines.append(f"Routing: {routing}")
    return "\n".join(lines)


def format_catalog(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    root_dir: Optional[Union[Path, str]] = None,
    models_file: Optional[Union[Path, str]] = None,
    compact: bool = False,
    days: int = 30,
    db_file: Optional[Union[Path, str]] = None,
    now: Optional[dt.datetime] = None,
) -> str:
    """Format `models.json['catalog']` with N-day worker starts/misses from `swarm.db`."""
    if days <= 0:
        raise SwarmModelsError("--days must be positive")
    data, _, _ = load_models(cfg, root_dir=root_dir, models_file=models_file)
    catalog = data.get("catalog")
    if not isinstance(catalog, dict) or not catalog:
        return "No catalog entries found."

    stats = _safe_query_model_stats(days=days, root_dir=root_dir, db_file=db_file, now=now)
    by_model = stats.get("by_model") or {}
    routing_rule = build_routing_rule(data)

    if compact:
        lines = [f"## Model catalog ({days}d telemetry)"]
        for slug, raw_entry in catalog.items():
            entry = raw_entry if isinstance(raw_entry, Mapping) else {}
            role = str(entry.get("role") or "-")
            cost = str(entry.get("cost") or "-")
            strengths = " ".join(str(entry.get("strengths") or "").split())
            tags: List[str] = []
            if _entry_is_restricted(entry):
                tags.append("[restricted]")
            mstats = by_model.get(slug) or {}
            starts = int(mstats.get("starts") or 0)
            misses = int(mstats.get("misses") or 0)
            if starts or misses:
                tags.append(f"[starts: {starts}, misses: {misses}]")
            tag_str = (" " + " ".join(tags)) if tags else ""
            lines.append(f"- `{slug}` ({role}, {cost}): {strengths}{tag_str}")
        if routing_rule:
            lines.append(f"Routing: {routing_rule}")
        return "\n".join(lines)

    lines = [
        f"# Model catalog ({days}d telemetry)",
        "",
        f"| Model | Role | Cost | Starts ({days}d) | Misses ({days}d) | Strengths | Caveats |",
        "| --- | --- | --- | ---: | ---: | --- | --- |",
    ]
    for slug, raw_entry in catalog.items():
        entry = raw_entry if isinstance(raw_entry, Mapping) else {}
        role = _escape_md_cell(entry.get("role") or "-")
        cost = _escape_md_cell(entry.get("cost") or "-")
        strengths = _escape_md_cell(entry.get("strengths") or "")
        caveats = _escape_md_cell(entry.get("caveats") or "")
        if _entry_is_restricted(entry):
            if "restricted" not in caveats.lower():
                caveats = f"restricted; {caveats}" if caveats else "restricted"
        mstats = by_model.get(slug) or {}
        starts = int(mstats.get("starts") or 0)
        misses = int(mstats.get("misses") or 0)
        lines.append(
            f"| `{slug}` | {role} | {cost} | {starts} | {misses} | {strengths} | {caveats or '-'} |"
        )

    if routing_rule:
        lines.extend(["", f"Routing: {routing_rule}"])
    return "\n".join(lines)


def _trim_chars(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3].rstrip(" ,;:-") + "..."


def format_brief_catalog(
    cfg: Optional[Dict[str, Any]] = None,
    max_bytes: int = DEFAULT_BRIEF_MAX_BYTES,
    *,
    root_dir: Optional[Union[Path, str]] = None,
    models_file: Optional[Union[Path, str]] = None,
    days: int = 30,
    db_file: Optional[Union[Path, str]] = None,
    now: Optional[dt.datetime] = None,
    include_telemetry: bool = False,
) -> str:
    """Return a compact, bounded (`<= max_bytes` UTF-8) `## Model catalog` block for `swarm brief`."""
    if max_bytes <= 0:
        return ""
    try:
        data, _, _ = load_models(cfg, root_dir=root_dir, models_file=models_file)
    except (SwarmModelsError, OSError, ValueError):
        return ""
    catalog = data.get("catalog")
    if not isinstance(catalog, dict) or not catalog:
        return ""

    by_model: Dict[str, Any] = {}
    if include_telemetry:
        stats = _safe_query_model_stats(days=days, root_dir=root_dir, db_file=db_file, now=now)
        by_model = stats.get("by_model") or {}
    routing_rule = build_routing_rule(data)

    entries: List[Tuple[str, str, str]] = []
    for slug, raw_entry in catalog.items():
        entry = raw_entry if isinstance(raw_entry, Mapping) else {}
        role = str(entry.get("role") or "-")
        cost = str(entry.get("cost") or "-")
        strengths = " ".join(str(entry.get("strengths") or "").split())
        tags: List[str] = []
        if _entry_is_restricted(entry):
            tags.append("[restricted]")
        misses = int((by_model.get(slug) or {}).get("misses") or 0)
        if misses > 0:
            tags.append(f"[misses: {misses}]")
        head = f"- `{slug}` ({role}, {cost}): "
        tail = (" " + " ".join(tags)) if tags else ""
        entries.append((head, strengths, tail))

    def _render(strength_limit: Optional[int]) -> str:
        lines = ["## Model catalog"]
        for head, strengths, tail in entries:
            body = strengths if strength_limit is None else _trim_chars(strengths, strength_limit)
            line = f"{head}{body}{tail}".rstrip()
            lines.append(line)
        if routing_rule:
            lines.append(f"Routing: {routing_rule}")
        return "\n".join(lines)

    rendered = _render(None)
    if len(rendered.encode("utf-8")) <= max_bytes:
        return rendered

    skeleton = _render(0)
    skeleton_bytes = len(skeleton.encode("utf-8"))
    if skeleton_bytes < max_bytes and entries:
        avail_per_entry = (max_bytes - skeleton_bytes) // len(entries)
        for limit in (avail_per_entry, max(avail_per_entry - 8, 12), 20, 12, 0):
            candidate = _render(max(limit, 0))
            if len(candidate.encode("utf-8")) <= max_bytes:
                return candidate

    return _truncate_utf8(rendered, max_bytes, "\n...")


# --- Pluggable CLI model parsing & discovery --------------------------------


def _parse_json_models(raw: Any) -> Optional[List[Dict[str, Any]]]:
    items: Any = None
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        for key in ("models", "data", "items"):
            if isinstance(raw.get(key), list):
                items = raw[key]
                break
    if items is None:
        return None

    seen: Set[str] = set()
    entries: List[Dict[str, Any]] = []
    for item in items:
        if isinstance(item, str):
            slug = item.strip()
            label = slug
            restricted = False
        elif isinstance(item, Mapping):
            slug = str(item.get("slug") or item.get("id") or item.get("name") or "").strip()
            label = str(item.get("label") or item.get("description") or slug).strip()
            restricted = bool(
                item.get("restricted")
                or item.get("no_self_switch")
                or _RESTRICTED_LABEL_RE.search(label)
            )
        else:
            continue
        if not slug or any(ch.isspace() for ch in slug) or slug.lower() == "auto":
            continue
        if slug in seen:
            continue
        seen.add(slug)
        entries.append({"slug": slug, "label": label, "restricted": restricted})
    return entries


def parse_discovered_models(text: str) -> List[Dict[str, Any]]:
    """Parse CLI discovery output (JSON, `slug - label` lines, or plain slugs) into entries."""
    stripped = str(text or "").strip()
    if not stripped:
        return []

    if stripped.startswith(("[", "{")):
        try:
            parsed_json = json.loads(stripped)
        except ValueError:
            parsed_json = None
        if parsed_json is not None:
            json_entries = _parse_json_models(parsed_json)
            if json_entries is not None:
                return json_entries

    seen: Set[str] = set()
    entries: List[Dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        lower = line.lower()
        if lower in ("available models", "models") or lower.startswith("tip:"):
            continue

        if " - " in line:
            slug, label = line.split(" - ", 1)
            slug = slug.strip()
            label = label.strip()
        elif _SLUG_TOKEN_RE.match(line):
            slug = line
            label = line
        else:
            continue

        if not slug or any(ch.isspace() for ch in slug) or slug.lower() == "auto":
            continue
        if slug in seen:
            continue
        seen.add(slug)
        entries.append(
            {
                "slug": slug,
                "label": label,
                "restricted": bool(_RESTRICTED_LABEL_RE.search(label)),
            }
        )
    return entries


def family_of(slug: str) -> str:
    """Strip trailing effort/mode tokens to map a model slug to its family ID."""
    cleaned = _PARAM_SUFFIX_RE.sub("", str(slug or "").strip().lower())
    if not cleaned:
        return ""
    tokens = [tok for tok in cleaned.split("-") if tok]
    while len(tokens) > 1 and tokens[-1] in _EFFORT_MODE_TOKENS:
        tokens.pop()
    return "-".join(tokens)


def group_by_family(entries: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Group parsed model entries into `family -> {slugs, restricted, sample_label}`."""
    grouped: Dict[str, List[Mapping[str, Any]]] = {}
    for entry in entries:
        slug = str(entry.get("slug") or "").strip()
        if not slug:
            continue
        fam = family_of(slug)
        if not fam:
            continue
        grouped.setdefault(fam, []).append(entry)

    snapshot: Dict[str, Dict[str, Any]] = {}
    for fam in sorted(grouped):
        items = grouped[fam]
        slugs = sorted({str(item["slug"]) for item in items})
        label_by_slug = {str(item["slug"]): str(item.get("label") or "") for item in items}
        snapshot[fam] = {
            "slugs": slugs,
            "restricted": any(bool(item.get("restricted")) for item in items),
            "sample_label": label_by_slug.get(slugs[0], ""),
        }
    return snapshot


def run_discover_cmd(cmd: Sequence[str], *, timeout: int = 30) -> str:
    """Run configured `discover_cmd` argv list (no shell) and return stdout."""
    argv = [str(part) for part in cmd if str(part).strip()]
    if not argv:
        raise SwarmModelsError("discover_cmd is empty")
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise SwarmModelsError(f"discover_cmd timed out after {timeout}s") from None
    except OSError as exc:
        raise SwarmModelsError(f"failed to run discover_cmd ({argv[0]}): {exc}") from None
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise SwarmModelsError(
            f"discover_cmd exited {proc.returncode}: {err[:200] or '(no output)'}"
        )
    return proc.stdout


def _strip_blank_edges(lines: Sequence[str]) -> List[str]:
    out = list(lines)
    while out and not out[0].strip():
        out.pop(0)
    while out and not out[-1].strip():
        out.pop()
    return out


def _split_trailing_settled(lines: List[str]) -> Tuple[List[str], List[str]]:
    in_fence = False
    fence_char = ""
    for idx, line in enumerate(lines):
        fm = db._FENCE_RE.match(line)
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


def _partition_needs_you_lines(
    lines: List[str],
) -> Tuple[List[str], List[str], List[str], List[str]]:
    """Split needs-you markdown into `(header, settled_prefix, active, trailing_settled)`.

    Handles both active-first (`...` then `## Settled`/`## Done`) and settled-first
    (`## Settled`/`## Done` then `## Still open`) layouts while ignoring fenced code blocks.
    """
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx < len(lines) and lines[idx].startswith("# "):
        header_lines = [lines[idx]]
        body_lines = lines[idx + 1 :]
    else:
        header_lines = []
        body_lines = list(lines)

    first_idx = 0
    while first_idx < len(body_lines) and not body_lines[first_idx].strip():
        first_idx += 1
    if first_idx >= len(body_lines):
        return header_lines, [], [], []

    if _SETTLED_PARAGRAPH_RE.match(body_lines[first_idx]) or _SETTLED_HEADING_RE.match(
        body_lines[first_idx]
    ):
        in_fence = False
        fence_char = ""
        for scan in range(first_idx + 1, len(body_lines)):
            line = body_lines[scan]
            fm = db._FENCE_RE.match(line)
            if fm:
                if not in_fence:
                    in_fence = True
                    fence_char = fm.group(2)
                elif fm.group(2) == fence_char and not fm.group(3).strip():
                    in_fence = False
                continue
            if not in_fence and db._STILL_OPEN_RE.match(line):
                settled_prefix = body_lines[first_idx:scan]
                rest_active, trailing_settled = _split_trailing_settled(body_lines[scan:])
                return header_lines, settled_prefix, rest_active, trailing_settled
        return header_lines, [], [], body_lines[first_idx:]

    active_lines, trailing_settled = _split_trailing_settled(body_lines[first_idx:])
    return header_lines, [], active_lines, trailing_settled


def _max_item_number(lines: Sequence[str]) -> int:
    max_num = 0
    in_fence = False
    fence_char = ""
    for line in lines:
        fm = db._FENCE_RE.match(line)
        if fm:
            if not in_fence:
                in_fence = True
                fence_char = fm.group(2)
            elif fm.group(2) == fence_char and not fm.group(3).strip():
                in_fence = False
            continue
        if not in_fence:
            match = db._ITEM_START_RE.match(line)
            if match:
                max_num = max(max_num, int(match.group(1)))
    return max_num


def _max_heading_number(lines: Sequence[str]) -> int:
    """Return the highest numbered `## N.` heading across the entire file (ignoring fences)."""
    max_num = 0
    in_fence = False
    fence_char = ""
    for line in lines:
        fm = db._FENCE_RE.match(line)
        if fm:
            if not in_fence:
                in_fence = True
                fence_char = fm.group(2)
            elif fm.group(2) == fence_char and not fm.group(3).strip():
                in_fence = False
            continue
        if not in_fence:
            match = _NUMBERED_HEADING_RE.match(line)
            if match:
                max_num = max(max_num, int(match.group(1)))
    return max_num


def _strip_closed_placeholder(active_lines: List[str]) -> List[str]:
    if _max_item_number(active_lines) > 0:
        return active_lines
    cleaned: List[str] = []
    for line in active_lines:
        stripped = db._strip_outer_emphasis(line)
        if stripped and db._CLOSED_PHRASE_RE.match(stripped):
            continue
        cleaned.append(line)
    return cleaned


def append_discovery_needs_you(
    root_dir: Union[Path, str],
    discovered: Sequence[Mapping[str, Any]],
    *,
    overall: str = "overall",
    now: Optional[dt.datetime] = None,
) -> Tuple[bool, List[str]]:
    """Append a deduplicated numbered discovery item to `<root>/needs-you/<overall>.md`.

    Holds an exclusive POSIX `flock`, preserves `## Settled` and `## Done` sections in
    both active-first and settled-first layouts, and writes atomically.
    """
    if not discovered:
        return False, []

    base = Path(root_dir).expanduser().absolute()
    ny_path = base / "needs-you" / f"{overall}.md"
    lock_path = ny_path.parent / f".{overall}.md.lock"
    with _file_lock(lock_path):
        existing = ny_path.read_text(encoding="utf-8", errors="replace") if ny_path.is_file() else ""
        lines = existing.splitlines()
        header_lines, settled_prefix, active_lines, trailing_settled = _partition_needs_you_lines(lines)
        active_text = "\n".join(active_lines)

        to_add: List[Mapping[str, Any]] = []
        for item in discovered:
            fam = str(item.get("family") or "").strip()
            if not fam:
                continue
            pattern = rf"(?<![A-Za-z0-9._-]){re.escape(fam)}(?![A-Za-z0-9._-])"
            if re.search(pattern, active_text):
                continue
            to_add.append(item)

        if not to_add:
            return False, []

        active_lines = _strip_blank_edges(_strip_closed_placeholder(active_lines))
        settled_prefix = _strip_blank_edges(settled_prefix)
        trailing_settled = _strip_blank_edges(trailing_settled)

        if not header_lines and not settled_prefix and not active_lines:
            header_lines = [f"# Needs you ({overall})"]

        next_num = _max_heading_number(lines) + 1
        date_str = _now_aware(now).date().isoformat()
        added_families = [str(item["family"]) for item in to_add]

        if len(added_families) == 1:
            heading = f"## {next_num}. New CLI model family: `{added_families[0]}` ({date_str})"
        else:
            fam_list = ", ".join(f"`{f}`" for f in added_families)
            heading = f"## {next_num}. New CLI model families: {fam_list} ({date_str})"

        item_lines = [heading, ""]
        for item in to_add:
            fam = str(item["family"])
            label = str(item.get("sample_label") or fam)
            slugs = item.get("slugs") or []
            slug_note = f"; slugs: {', '.join(slugs[:4])}" if slugs else ""
            restricted_flag = " **(restricted)**" if item.get("restricted") else ""
            item_lines.append(f"- `{fam}` ({label}{slug_note}){restricted_flag}")
        item_lines.append(
            "- Decide: add to `models.json` catalog or add to `not_used`."
        )

        out_parts: List[str] = []
        if header_lines:
            out_parts.append("\n".join(header_lines))
        if settled_prefix:
            out_parts.append("\n".join(settled_prefix))
        if active_lines:
            out_parts.append("\n".join(active_lines))
        out_parts.append("\n".join(item_lines))
        if trailing_settled:
            out_parts.append("\n".join(trailing_settled))

        new_text = "\n\n".join(out_parts).rstrip() + "\n"
        _write_text_atomic(ny_path, new_text)
        return True, added_families


def _upsert_kv(conn: sqlite3.Connection, key: str, value: str, stamp: str) -> None:
    conn.execute(
        """
        INSERT INTO kv_meta(key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value,
            updated_at = excluded.updated_at
        """,
        (key, value, stamp),
    )


def last_check_date(
    *,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
) -> Optional[str]:
    """Return `kv_meta['models.last_check_date']` if `swarm.db` exists and has it, else None."""
    path = db.db_path(root_dir, db_file)
    if not path.is_file():
        return None
    try:
        return db.query_kv_meta(LAST_CHECK_DATE_KEY, root_dir=root_dir, db_file=db_file)
    except Exception:
        return None


def discover_models(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    root_dir: Optional[Union[Path, str]] = None,
    models_file: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    dry_run: bool = False,
    write_needs_you: bool = True,
    allow_shrink: bool = False,
    list_models_fn: Optional[Callable[[], str]] = None,
    now: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """Run configured `discover_cmd`, diff families against `swarm.db` `kv_meta`, and update `needs-you`."""
    values = _load_cfg(cfg)
    ref_now = _now_aware(now)
    stamp = ref_now.isoformat(timespec="seconds")
    today_iso = ref_now.date().isoformat()

    cmd = resolve_discover_cmd(values, root_dir=root_dir, models_file=models_file)
    if list_models_fn is None and not cmd:
        return {
            "configured": False,
            "date": today_iso,
            "dry_run": bool(dry_run),
            "baseline_seeded": False,
            "total_families": 0,
            "new_families": [],
            "removed_families": [],
            "discovered": [],
            "needs_you_updated": False,
            "message": (
                "Model discovery is not configured. Set discover_cmd in models.json "
                "or models.discover_cmd in config.json."
            ),
        }

    raw_output = list_models_fn() if list_models_fn is not None else run_discover_cmd(cmd)
    entries = parse_discovered_models(raw_output)
    current_snapshot = group_by_family(entries)
    if not entries or not current_snapshot:
        raise SwarmModelsError("model discovery command returned 0 parseable models")

    if root_dir is not None:
        base_root = Path(root_dir).expanduser().absolute()
    elif db_file is not None:
        base_root = Path(db_file).expanduser().absolute().parent
    else:
        base_root = config.data_dir(values).absolute()

    db_target = db.db_path(base_root, db_file)
    raw_prev = ""
    if db_target.is_file():
        conn = db.connect(base_root, db_file=db_file)
        try:
            row = conn.execute(
                "SELECT value FROM kv_meta WHERE key = ?",
                (CLI_SNAPSHOT_KEY,),
            ).fetchone()
            raw_prev = str(row[0]) if row is not None and row[0] else ""
        finally:
            conn.close()

    if not raw_prev:
        if dry_run:
            return {
                "configured": True,
                "date": today_iso,
                "dry_run": True,
                "baseline_seeded": False,
                "would_seed_baseline": True,
                "total_families": len(current_snapshot),
                "new_families": [],
                "removed_families": [],
                "discovered": [],
                "needs_you_updated": False,
            }
        conn = db.connect(base_root, db_file=db_file)
        try:
            with conn:
                _upsert_kv(
                    conn,
                    CLI_SNAPSHOT_KEY,
                    json.dumps(current_snapshot, sort_keys=True),
                    stamp,
                )
                _upsert_kv(conn, LAST_CHECK_DATE_KEY, today_iso, stamp)
        finally:
            conn.close()
        return {
            "configured": True,
            "date": today_iso,
            "dry_run": False,
            "baseline_seeded": True,
            "total_families": len(current_snapshot),
            "new_families": [],
            "removed_families": [],
            "discovered": [],
            "needs_you_updated": False,
        }

    try:
        prev_snapshot = json.loads(raw_prev)
    except ValueError:
        prev_snapshot = {}
    if not isinstance(prev_snapshot, dict):
        prev_snapshot = {}

    if (
        not allow_shrink
        and len(prev_snapshot) >= 4
        and len(current_snapshot) * 2 < len(prev_snapshot)
    ):
        raise SwarmModelsError(
            f"model discovery returned {len(current_snapshot)} families "
            f"(down from {len(prev_snapshot)}, >50% drop); refusing to overwrite snapshot "
            "without --allow-shrink"
        )

    prev_families = set(prev_snapshot.keys())
    curr_families = set(current_snapshot.keys())
    new_families = sorted(curr_families - prev_families)
    removed_families = sorted(prev_families - curr_families)

    discovered = [
        {
            "family": fam,
            "slugs": list(current_snapshot[fam].get("slugs") or []),
            "restricted": bool(current_snapshot[fam].get("restricted")),
            "sample_label": str(current_snapshot[fam].get("sample_label") or fam),
        }
        for fam in new_families
    ]

    if dry_run:
        return {
            "configured": True,
            "date": today_iso,
            "dry_run": True,
            "baseline_seeded": False,
            "total_families": len(current_snapshot),
            "new_families": new_families,
            "removed_families": removed_families,
            "discovered": discovered,
            "needs_you_updated": False,
        }

    # Write needs-you BEFORE committing kv_meta/events so write errors retry cleanly.
    overall_mgr = str(config.section("swarm", values).get("overall") or "overall")
    needs_you_updated = False
    if write_needs_you and discovered:
        needs_you_updated, _ = append_discovery_needs_you(
            base_root,
            discovered,
            overall=overall_mgr,
            now=ref_now,
        )

    conn = db.connect(base_root, db_file=db_file)
    try:
        with conn:
            _upsert_kv(
                conn,
                CLI_SNAPSHOT_KEY,
                json.dumps(current_snapshot, sort_keys=True),
                stamp,
            )
            _upsert_kv(conn, LAST_CHECK_DATE_KEY, today_iso, stamp)
            if new_families:
                summary = (
                    f"discovered {len(new_families)} new model family(s): "
                    f"{', '.join(new_families)}"
                )
                db.record_event(
                    conn,
                    "model.discovery",
                    summary,
                    actor="swarm-models",
                    target="models.json",
                    details={
                        "new_families": new_families,
                        "removed_families": removed_families,
                        "discovered": discovered,
                    },
                    ts=stamp,
                )
    finally:
        conn.close()

    return {
        "configured": True,
        "date": today_iso,
        "dry_run": False,
        "baseline_seeded": False,
        "total_families": len(current_snapshot),
        "new_families": new_families,
        "removed_families": removed_families,
        "discovered": discovered,
        "needs_you_updated": needs_you_updated,
        "needs_you_file": f"needs-you/{overall_mgr}.md",
    }


def check_daily_models(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    root_dir: Optional[Union[Path, str]] = None,
    models_file: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    now: Optional[dt.datetime] = None,
    list_models_fn: Optional[Callable[[], str]] = None,
) -> Optional[Dict[str, Any]]:
    """Fail-open daily discovery hook for `routine.py`. Runs at most once per calendar day."""
    values = _load_cfg(cfg)
    if list_models_fn is None and not resolve_discover_cmd(
        values, root_dir=root_dir, models_file=models_file
    ):
        return None

    ref_now = _now_aware(now)
    today_iso = ref_now.date().isoformat()
    base = (
        Path(root_dir).expanduser().absolute()
        if root_dir is not None
        else config.data_dir(values).absolute()
    )
    if last_check_date(root_dir=base, db_file=db_file) == today_iso:
        return None

    try:
        return discover_models(
            values,
            root_dir=base,
            models_file=models_file,
            db_file=db_file,
            dry_run=False,
            write_needs_you=True,
            list_models_fn=list_models_fn,
            now=ref_now,
        )
    except Exception as exc:
        print(f"swarm models: daily discovery failed: {exc}", file=sys.stderr)
        return None


# --- Bounded manager self-switch --------------------------------------------


def _recent_manager_switch(
    manager: str,
    *,
    cooldown_hours: float,
    ref_now: dt.datetime,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
) -> Optional[Tuple[str, float]]:
    """Return `(last_ts, remaining_hours)` if `manager` switched within `cooldown_hours`, else None."""
    if cooldown_hours <= 0:
        return None
    path = db.db_path(root_dir, db_file)
    if not path.is_file():
        return None
    conn = db.connect(root_dir, db_file=db_file)
    try:
        row = conn.execute(
            """
            SELECT ts
            FROM events
            WHERE kind = 'model.manager_switch' AND target = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (manager,),
        ).fetchone()
    finally:
        conn.close()
    if row is None or not row["ts"]:
        return None
    last_dt = db.parse_iso_dt(str(row["ts"]))
    if last_dt is None:
        return None
    elapsed_s = (
        ref_now.astimezone(dt.timezone.utc) - last_dt.astimezone(dt.timezone.utc)
    ).total_seconds()
    cooldown_s = float(cooldown_hours) * 3600.0
    if elapsed_s < cooldown_s:
        remaining_h = max((cooldown_s - elapsed_s) / 3600.0, 0.0)
        return str(row["ts"]), remaining_h
    return None


def _snapshot_family_restricted(
    slug: str,
    *,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
) -> bool:
    path = db.db_path(root_dir, db_file)
    if not path.is_file():
        return False
    fam = family_of(slug)
    if not fam:
        return False
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = db.connect(root_dir, db_file=db_file)
        row = conn.execute(
            "SELECT value FROM kv_meta WHERE key = ?",
            (CLI_SNAPSHOT_KEY,),
        ).fetchone()
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            conn.close()
    if row is None or not row[0]:
        return False
    try:
        snapshot = json.loads(str(row[0]))
    except ValueError:
        return False
    if not isinstance(snapshot, Mapping):
        return False
    fam_info = snapshot.get(fam)
    if isinstance(fam_info, Mapping) and bool(fam_info.get("restricted")):
        return True
    slug_info = snapshot.get(slug)
    return isinstance(slug_info, Mapping) and bool(slug_info.get("restricted"))


def _validate_switch_under_data(
    mgr: str,
    new_slug: str,
    *,
    data: Mapping[str, Any],
    models_path: Path,
    force: bool,
    ref_now: dt.datetime,
    root_dir: Optional[Union[Path, str]],
    db_file: Optional[Union[Path, str]],
) -> Tuple[Dict[str, Any], str, bool]:
    manager_cfg = data.get("manager")
    if not isinstance(manager_cfg, dict):
        raise SwarmModelsError(f"{models_path} has no object 'manager' section")

    allowed = manager_cfg.get("allowed")
    if not isinstance(allowed, list) or new_slug not in allowed:
        allowed_str = (
            ", ".join(str(x) for x in allowed)
            if isinstance(allowed, list) and allowed
            else "(none)"
        )
        raise SwarmModelsError(
            f"model {new_slug!r} is not in manager.allowed ({allowed_str})"
        )

    catalog = data.get("catalog") if isinstance(data.get("catalog"), Mapping) else {}
    cat_entry = catalog.get(new_slug) if isinstance(catalog.get(new_slug), Mapping) else None
    if cat_entry is not None and ("restricted" in cat_entry or "no_self_switch" in cat_entry):
        is_restricted = _entry_is_restricted(cat_entry)
    else:
        is_restricted = _snapshot_family_restricted(
            new_slug, root_dir=root_dir, db_file=db_file
        )
    if is_restricted and not bool(manager_cfg.get("allow_restricted_self_switch")):
        raise SwarmModelsError(
            f"refusing self-switch to {new_slug!r}: model is marked restricted "
            "and manager.allow_restricted_self_switch is false"
        )

    per_manager = manager_cfg.get("per_manager") if isinstance(manager_cfg.get("per_manager"), Mapping) else {}
    old_model = str(per_manager.get(mgr) or manager_cfg.get("default") or "")
    if old_model == new_slug:
        return manager_cfg, old_model, True

    cooldown_raw = manager_cfg.get("self_switch_cooldown_hours", DEFAULT_COOLDOWN_HOURS)
    try:
        cooldown_hours = float(cooldown_raw)
    except (TypeError, ValueError):
        cooldown_hours = DEFAULT_COOLDOWN_HOURS

    if not force:
        recent = _recent_manager_switch(
            mgr,
            cooldown_hours=cooldown_hours,
            ref_now=ref_now,
            root_dir=root_dir,
            db_file=db_file,
        )
        if recent is not None:
            last_ts, remaining_h = recent
            raise SwarmModelsError(
                f"manager {mgr!r} switched at {last_ts}; {cooldown_hours:g}h cooldown active "
                f"({remaining_h:.1f}h remaining; pass --force to override)"
            )

    return manager_cfg, old_model, False


def switch_manager_model(
    manager: str,
    slug: str,
    *,
    reason: str,
    dry_run: bool = False,
    force: bool = False,
    cfg: Optional[Dict[str, Any]] = None,
    root_dir: Optional[Union[Path, str]] = None,
    models_file: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    now: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """Validate and apply a bounded manager model self-switch in `models.json` and `swarm.db`."""
    values = _load_cfg(cfg)
    mgr = str(manager or "").strip()
    new_slug = str(slug or "").strip()
    why = " ".join(str(reason or "").split())

    known = tasks.owners(values)
    if mgr not in known:
        raise SwarmModelsError(
            f"unknown manager {mgr!r}; valid managers: {', '.join(known)}"
        )
    if not why:
        raise SwarmModelsError("--reason must not be empty")
    if not new_slug:
        raise SwarmModelsError("model slug must not be empty")

    models_path = resolve_models_path(values, root_dir=root_dir, models_file=models_file)
    db_root = (
        Path(root_dir).expanduser().absolute()
        if root_dir is not None
        else config.data_dir(values).absolute()
    )
    ref_now = _now_aware(now)

    if dry_run:
        data, _, _ = load_models(values, root_dir=root_dir, models_file=models_file)
        _, old_model, _ = _validate_switch_under_data(
            mgr,
            new_slug,
            data=data,
            models_path=models_path,
            force=force,
            ref_now=ref_now,
            root_dir=db_root,
            db_file=db_file,
        )
        return {
            "manager": mgr,
            "old_model": old_model,
            "new_model": new_slug,
            "reason": why,
            "forced": bool(force),
            "dry_run": True,
            "changed": False,
            "models_file": str(models_path),
        }

    lock_path = models_path.parent / ".models.json.lock"
    with _file_lock(lock_path):
        raw, _, exists = _load_raw_models(values, root_dir=root_dir, models_file=models_file)
        defaults = default_models_data(values)
        merged = _deep_merge_models(defaults, raw) if exists else defaults
        _, old_model, is_noop = _validate_switch_under_data(
            mgr,
            new_slug,
            data=merged,
            models_path=models_path,
            force=force,
            ref_now=ref_now,
            root_dir=db_root,
            db_file=db_file,
        )
        if is_noop:
            return {
                "manager": mgr,
                "old_model": old_model,
                "new_model": new_slug,
                "reason": why,
                "forced": bool(force),
                "dry_run": False,
                "changed": False,
                "models_file": str(models_path),
            }

        raw_mgr_existing = raw.get("manager")
        if raw_mgr_existing is None:
            raw_mgr: Dict[str, Any] = {}
        elif isinstance(raw_mgr_existing, dict):
            raw_mgr = dict(raw_mgr_existing)
        else:
            raise SwarmModelsError(f"{models_path} has no object 'manager' section")

        raw_pm_existing = raw_mgr.get("per_manager")
        if raw_pm_existing is None:
            raw_per_manager: Dict[str, Any] = {}
        elif isinstance(raw_pm_existing, dict):
            raw_per_manager = dict(raw_pm_existing)
        else:
            raise SwarmModelsError(f"{models_path} has no object 'manager.per_manager' section")

        raw_per_manager[mgr] = new_slug
        raw_mgr["per_manager"] = raw_per_manager
        updated_raw = dict(raw)
        updated_raw["manager"] = raw_mgr
        save_models_atomic(updated_raw, models_path)

        stamp = ref_now.isoformat(timespec="seconds")
        conn = db.connect(db_root, db_file=db_file)
        try:
            with conn:
                db.record_event(
                    conn,
                    "model.manager_switch",
                    f"{mgr}: {old_model or 'default'} to {new_slug} ({why[:120]})",
                    actor=mgr,
                    target=mgr,
                    details={
                        "old_model": old_model,
                        "new_model": new_slug,
                        "reason": why,
                        "forced": bool(force),
                    },
                    ts=stamp,
                )
        finally:
            conn.close()

    return {
        "manager": mgr,
        "old_model": old_model,
        "new_model": new_slug,
        "reason": why,
        "forced": bool(force),
        "dry_run": False,
        "changed": True,
        "models_file": str(models_path),
    }


# --- Config validator -------------------------------------------------------


def validate(values: Dict[str, Any]) -> List[str]:
    problems: List[str] = []
    models_cfg = config.section("models", values)
    discover_cmd = models_cfg.get("discover_cmd")
    if discover_cmd is not None:
        if not isinstance(discover_cmd, list) or not all(
            isinstance(item, str) and item.strip() for item in discover_cmd
        ):
            problems.append("models.discover_cmd must be a list of non-empty strings")
    return problems


config.VALIDATORS.append(validate)


# --- CLI wiring -------------------------------------------------------------


def _format_check_result(result: Mapping[str, Any]) -> str:
    if not result.get("configured", True):
        return str(result.get("message") or "Model discovery is not configured.")
    prefix = "[dry-run] " if result.get("dry_run") else ""
    if result.get("would_seed_baseline"):
        return f"{prefix}Would seed baseline with {result.get('total_families', 0)} model family(s)."
    if result.get("baseline_seeded"):
        return f"Baseline seeded with {result.get('total_families', 0)} model family(s)."
    new_fams = result.get("new_families") or []
    removed = result.get("removed_families") or []
    lines = [
        f"{prefix}Checked {result.get('total_families', 0)} model family(s) on {result.get('date', '')}: "
        f"+{len(new_fams)} new, -{len(removed)} removed."
    ]
    for item in result.get("discovered") or []:
        restricted = " [restricted]" if item.get("restricted") else ""
        lines.append(f"  + {item['family']}{restricted} — {item.get('sample_label', '')}")
    for fam in removed:
        lines.append(f"  - {fam}")
    if result.get("needs_you_updated"):
        ny_rel = result.get("needs_you_file") or "needs-you/overall.md"
        lines.append(f"Updated {ny_rel} with new model family item.")
    return "\n".join(lines)


def cmd_models(args: argparse.Namespace) -> int:
    values = config.load(required=False)
    action = getattr(args, "models_command", None)
    models_file = getattr(args, "models_file", None)
    db_file = getattr(args, "db", None)
    as_json = bool(getattr(args, "json", False))

    if action is None:
        data, path, exists = load_models(values, models_file=models_file)
        if as_json:
            payload = {
                "path": str(path),
                "exists": exists,
                "models": data,
            }
            print(json.dumps(payload, indent=2))
        else:
            print(format_models_overview(data, path, exists=exists, cfg=values))
        return 0

    if action == "catalog":
        days = int(getattr(args, "days", 30))
        if as_json:
            if days <= 0:
                raise SwarmModelsError("--days must be positive")
            data, path, exists = load_models(values, models_file=models_file)
            stats = _safe_query_model_stats(days=days, db_file=db_file)
            payload = {
                "path": str(path),
                "exists": exists,
                "days": days,
                "routing_rule": build_routing_rule(data),
                "catalog": data.get("catalog") or {},
                "telemetry": stats.get("by_model") or {},
            }
            print(json.dumps(payload, indent=2))
        else:
            print(
                format_catalog(
                    values,
                    models_file=models_file,
                    compact=bool(getattr(args, "compact", False)),
                    days=days,
                    db_file=db_file,
                )
            )
        return 0

    if action == "check":
        result = discover_models(
            values,
            models_file=models_file,
            db_file=db_file,
            dry_run=bool(getattr(args, "dry_run", False)),
            write_needs_you=not bool(getattr(args, "no_needs_you", False)),
            allow_shrink=bool(getattr(args, "allow_shrink", False)),
        )
        if as_json:
            print(json.dumps(result, indent=2))
        else:
            print(_format_check_result(result))
        return 0

    if action == "switch":
        return cmd_model_switch(args)

    if action == "stats":
        stats = query_model_stats(days=int(getattr(args, "days", 30)), db_file=db_file)
        if as_json:
            print(json.dumps(stats, indent=2))
        else:
            print(format_stats(stats))
        return 0

    if action == "log-miss":
        event_id = record_worker_miss(
            model=args.model,
            task=args.task,
            reason=args.reason,
            manager=getattr(args, "manager", "") or "",
            escalated_to=getattr(args, "escalated_to", "") or "",
            db_file=db_file,
        )
        if as_json:
            print(
                json.dumps(
                    {
                        "event_id": event_id,
                        "kind": "model.worker_miss",
                        "model": args.model,
                        "task": args.task,
                        "reason": args.reason,
                        "manager": getattr(args, "manager", "") or "",
                        "escalated_to": getattr(args, "escalated_to", "") or "",
                    },
                    indent=2,
                )
            )
        else:
            print(
                f"Recorded model.worker_miss #{event_id} "
                f"({args.model}, task={args.task})"
            )
        return 0

    raise SwarmModelsError(f"unknown models subcommand: {action!r}")


def cmd_model_switch(args: argparse.Namespace) -> int:
    values = config.load(required=False)
    res = switch_manager_model(
        args.manager,
        args.slug,
        reason=args.reason,
        dry_run=bool(getattr(args, "dry_run", False)),
        force=bool(getattr(args, "force", False)),
        cfg=values,
        models_file=getattr(args, "models_file", None),
        db_file=getattr(args, "db", None),
    )
    if bool(getattr(args, "json", False)):
        print(json.dumps(res, indent=2))
        return 0
    old_m = res["old_model"] or "default"
    if res["dry_run"]:
        if res["old_model"] == res["new_model"]:
            print(f"[dry-run] No change: {res['manager']} already resolves to {res['new_model']}.")
        else:
            print(
                f"[dry-run] Would switch {res['manager']} model: {old_m} to {res['new_model']} "
                f"(reason: {res['reason']})."
            )
    elif not res.get("changed", True):
        print(
            f"No change: {res['manager']} already resolves to {res['new_model']} "
            "(models.json unchanged; no cooldown started)."
        )
    else:
        print(
            f"Switched {res['manager']} model: {old_m} to {res['new_model']} "
            f"(reason: {res['reason']}). Takes effect on {res['manager']}'s next restart "
            "(pane not restarted)."
        )
    return 0


def _add_switch_args(parser: argparse.ArgumentParser, *, inherit_parent: bool) -> None:
    parser.add_argument("manager", help="manager name")
    parser.add_argument("slug", help="target model slug (must be in manager.allowed)")
    parser.add_argument("--reason", required=True, help="why the manager is switching models")
    parser.add_argument("--dry-run", action="store_true", help="validate and preview without writing")
    parser.add_argument("--force", action="store_true", help="bypass the self-switch cooldown")
    if inherit_parent:
        parser.add_argument("--models-file", default=argparse.SUPPRESS, help="override path to models.json")
        parser.add_argument("--db", default=argparse.SUPPRESS, help="override path to swarm.db")
        parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    else:
        parser.add_argument("--models-file", default=None, help="override path to models.json")
        parser.add_argument("--db", default=None, help="override path to swarm.db")
        parser.add_argument("--json", action="store_true", help="output JSON")


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "models",
        help="model catalog, pluggable CLI discovery, worker telemetry, and manager self-switch",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--models-file", default=None, help="override path to models.json")
    p.add_argument("--db", default=None, help="override path to swarm.db")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(run=cmd_models)

    msub = p.add_subparsers(dest="models_command", metavar="<action>")
    msub.required = False

    cat = msub.add_parser("catalog", help="show model catalog with worker starts and misses")
    cat.add_argument("--compact", action="store_true", help="compact bullet list instead of table")
    cat.add_argument("--days", type=int, default=30, help="telemetry lookback window in days (default 30)")
    cat.add_argument("--models-file", default=argparse.SUPPRESS, help="override path to models.json")
    cat.add_argument("--db", default=argparse.SUPPRESS, help="override path to swarm.db")
    cat.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    cat.set_defaults(run=cmd_models)

    chk = msub.add_parser("check", help="run configured discover_cmd and diff model families against swarm.db")
    chk.add_argument("--dry-run", action="store_true", help="preview diff without updating swarm.db or needs-you")
    chk.add_argument("--no-needs-you", action="store_true", help="do not append new families to needs-you/overall.md")
    chk.add_argument(
        "--allow-shrink",
        action="store_true",
        help="allow >50%% family count drop relative to previous snapshot",
    )
    chk.add_argument("--models-file", default=argparse.SUPPRESS, help="override path to models.json")
    chk.add_argument("--db", default=argparse.SUPPRESS, help="override path to swarm.db")
    chk.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    chk.set_defaults(run=cmd_models)

    sw = msub.add_parser("switch", help="bounded self-switch of a manager's model in models.json")
    _add_switch_args(sw, inherit_parent=True)
    sw.set_defaults(run=cmd_model_switch)

    st = msub.add_parser("stats", help="aggregate worker starts, misses, and manager switches from swarm.db")
    st.add_argument("--days", type=int, default=30, help="lookback window in days (default 30)")
    st.add_argument("--db", default=argparse.SUPPRESS, help="override path to swarm.db")
    st.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    st.set_defaults(run=cmd_models)

    miss = msub.add_parser("log-miss", help="record a model.worker_miss event in swarm.db")
    miss.add_argument("--model", required=True, help="model slug that missed")
    miss.add_argument("--task", required=True, help="task ID or slug")
    miss.add_argument("--reason", required=True, help="short explanation of the miss")
    miss.add_argument("--manager", default="", help="manager recording the miss (default $SWARM_AGENT or unknown)")
    miss.add_argument("--escalated-to", default="", help="stronger model slug escalated to, if any")
    miss.add_argument("--db", default=argparse.SUPPRESS, help="override path to swarm.db")
    miss.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    miss.set_defaults(run=cmd_models)

    alias = sub.add_parser(
        "model-switch",
        help="alias for `swarm models switch`: bounded manager model self-switch",
    )
    _add_switch_args(alias, inherit_parent=False)
    alias.set_defaults(run=cmd_model_switch)
