"""Opt-in swarm self-evolution CLI, wedged-worker watchdog, and scheduled wake runner.

    swarm evolve digest [--days 7] [--owner <mgr>] [--json]
    swarm evolve status [--json]
    swarm evolve watchdog [--dry-run] [--alert] [--json]
    swarm evolve trigger <schedule_id> [--dry-run] [--json]

Strictly opt-in: inactive unless `<data_dir>/self-evolve.json` exists with `"enabled": true`
and `SWARM_SELF_EVOLVE` (or configured `env_override`) is not set to `0`/`false`/`no`/`off`.
Python 3.9+ stdlib-only; works on macOS and Linux.
"""

from __future__ import annotations

import argparse
from collections import Counter
import contextlib
import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, Union

from . import agent, config, db, herdr, tasks
from .util import KIT, SWARM_BIN, SwarmError, file_lock

DEFAULT_CONFIG_NAME = "self-evolve.json"
DEFAULT_STATE_NAME = "routine-state.json"
DEFAULT_ENV_OVERRIDE = "SWARM_SELF_EVOLVE"
PROC_ROOT = Path("/proc")

AGENT_BINARIES: Tuple[str, ...] = ("claude", "cursor-agent", "agent")

RULES_BUDGET_BYTES = 8 * 1024
SWARM_MD_BUDGET_BYTES = 12 * 1024

FLAT_STALL_SECONDS = 30 * 60
HIGH_CPU_STALL_SECONDS = 20 * 60
HIGH_CPU_PCT = 90.0
REALERT_SECONDS = 60 * 60
SHIM_EXPIRY_DAYS = 30

RELEVANT_EVENT_KINDS: Tuple[str, ...] = (
    "worker.wedged",
    "evolve.wake",
    "lease.stale",
    "db.integrity_error",
)
DISABLED_ENV_VALUES: FrozenSet[str] = frozenset({"0", "false", "no", "off"})
ENABLED_STR_VALUES: FrozenSet[str] = frozenset({"1", "true", "yes", "on"})

_WORKER_SUFFIX_RE = re.compile(r"^(.+)-w\d+$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_BRAILLE_RE = re.compile(r"[\u2800-\u28ff]+")
_CLOCK_RE = re.compile(r"\b\d{1,2}:\d{2}:\d{2}\b")
_HMS_ELAPSED_RE = re.compile(r"\b\d+h\s*\d+m(?:\s*\d+s)?\b")
_MS_ELAPSED_RE = re.compile(r"\b\d+m\s*\d+s\b")
_SEC_ELAPSED_RE = re.compile(r"\b\d+(?:\.\d+)?s\b")
_GUARD_TAG_RE = re.compile(r"^\[((?:shim:30d|permanent):[^\]]+)\]")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_ALWAYS_APPLY_TRUE_RE = re.compile(r"^\s*alwaysApply\s*:\s*true\s*$", re.IGNORECASE | re.MULTILINE)
_ALWAYS_APPLY_FALSE_RE = re.compile(r"^\s*alwaysApply\s*:\s*false\s*$", re.IGNORECASE | re.MULTILINE)
_SCOPED_PATHS_RE = re.compile(r"^\s*(?:paths|globs)\s*:", re.IGNORECASE | re.MULTILINE)
_PANE_ID_RE = re.compile(r"\bw[0-9a-z]+:p[0-9a-z]+\b", re.IGNORECASE)
_TOKEN_RE = re.compile(r"\b[a-z][a-z0-9_-]{2,}\b")
_CURSOR_CHAT_FD_RE = re.compile(r"\.cursor/chats/[^/]+/([A-Za-z0-9_-]+)/store\.db$")
_CURSOR_TX_FD_RE = re.compile(r"agent-transcripts/(?:([A-Za-z0-9_-]+)/)?([A-Za-z0-9_-]+)\.jsonl$")
_STOPWORDS: FrozenSet[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "after",
        "that",
        "this",
        "was",
        "were",
        "not",
        "are",
        "into",
        "onto",
        "per",
        "via",
        "has",
        "have",
        "had",
        "but",
        "all",
        "any",
        "too",
        "its",
        "out",
        "can",
        "did",
        "one",
        "two",
        "new",
        "same",
        "only",
    }
)


class SwarmEvolveError(SwarmError):
    """Raised on user-facing CLI errors in `swarm evolve`."""


# --- Small helpers ----------------------------------------------------------


def _parse_bool(val: Any, default: bool = False) -> bool:
    """Strictly parse a config boolean so strings like `"false"` never evaluate truthy."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        token = val.strip().lower()
        if token in ENABLED_STR_VALUES:
            return True
        if token in DISABLED_ENV_VALUES:
            return False
    return False


def _now_dt(now: Optional[dt.datetime] = None) -> dt.datetime:
    ref = now if now is not None else dt.datetime.now().astimezone()
    return ref if ref.tzinfo is not None else ref.astimezone()


def _parse_iso(value: Optional[str]) -> Optional[dt.datetime]:
    return db.parse_iso_dt(value)


def _load_cfg(values: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return values if values is not None else config.load(required=False)


def _overall_name(values: Optional[Dict[str, Any]] = None) -> str:
    cfg = _load_cfg(values)
    return str(config.section("swarm", cfg).get("overall") or "overall")


def _known_managers(values: Optional[Dict[str, Any]] = None) -> Set[str]:
    cfg = _load_cfg(values)
    return set(tasks.owners(cfg)) | {_overall_name(cfg)}


def _log(message: str, *, root_dir: Optional[Union[Path, str]] = None) -> None:
    """Append one timestamped line to `<data_dir>/logs/routine.log` fail-open."""
    line = f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {message}\n"
    try:
        base = db.swarm_root(root_dir)
        path = base / "logs" / "routine.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass


def default_state_path(
    state_override: Optional[Union[Path, str]] = None,
    *,
    root_dir: Optional[Union[Path, str]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    """Resolve shared daemon state file (`<data_dir>/routine-state.json`)."""
    if state_override is not None:
        return Path(state_override).expanduser().absolute()
    if root_dir is not None:
        return Path(root_dir).expanduser().absolute() / DEFAULT_STATE_NAME
    if env is not None:
        swarm_dir = env.get("SWARM_DIR")
        if swarm_dir and swarm_dir.strip():
            return Path(swarm_dir).expanduser().absolute() / DEFAULT_STATE_NAME
        return config.path("data_dir", config.load(required=False)).absolute() / DEFAULT_STATE_NAME
    return config.data_dir(config.load(required=False)).absolute() / DEFAULT_STATE_NAME


def _state_lock_context(state_path: Path, root_dir: Optional[Union[Path, str]] = None):
    """Hold the shared routine state lock when mutating the default daemon state file."""
    default_path = default_state_path(root_dir=root_dir)
    if state_path.resolve() == default_path.resolve():
        lock_file = default_path.parent / "logs" / ".routine-state.lock"
        return file_lock(lock_file)
    return contextlib.nullcontext()


def _workspace_labels() -> Dict[str, str]:
    """Return `{workspace_id: label}` from `herdr workspace list` fail-open."""
    try:
        workspaces = herdr.call("workspace", "list").get("workspaces") or []
    except Exception:
        return {}
    labels: Dict[str, str] = {}
    for ws in workspaces:
        if not isinstance(ws, Mapping):
            continue
        ws_id = str(ws.get("workspace_id") or "").strip()
        label = str(ws.get("label") or "").strip()
        if ws_id and label:
            labels[ws_id] = label
    return labels


def infer_worker_owner(
    name: str,
    *,
    workspace_id: Optional[str] = None,
    workspace_labels: Optional[Mapping[str, str]] = None,
    terminal_title: Optional[str] = None,
    known_managers: Optional[Set[str]] = None,
    overall: Optional[str] = None,
    values: Optional[Dict[str, Any]] = None,
) -> str:
    """Infer owning manager from `<mgr>-w<n>`, else validated manager workspace label / title prefix, else overall."""
    known = set(known_managers) if known_managers is not None else _known_managers(values)
    fallback = overall if overall is not None else _overall_name(values)
    clean = str(name or "").strip()
    match = _WORKER_SUFFIX_RE.match(clean)
    if match and match.group(1) in known:
        return match.group(1)
    if not clean:
        if workspace_id and workspace_labels:
            ws_label = str(workspace_labels.get(str(workspace_id)) or "").strip()
            if ws_label and ws_label in known:
                return ws_label
        title = str(terminal_title or "").strip()
        if title:
            first_token = re.split(r"[\s:/]+", title, maxsplit=1)[0].strip()
            title_match = _WORKER_SUFFIX_RE.match(first_token)
            if title_match and title_match.group(1) in known:
                return title_match.group(1)
            if first_token in known:
                return first_token
    return fallback


def load_state(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load shared daemon JSON state fail-open."""
    target = path if path is not None else default_state_path()
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: Mapping[str, Any], path: Optional[Path] = None) -> None:
    """Persist shared daemon JSON state atomically with a PID-scoped temp file."""
    target = path if path is not None else default_state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(dict(state), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, target)


def merge_external_evolve_state(
    in_mem_state: Dict[str, Any],
    state_path: Path,
    *,
    pruned_panes: Optional[Union[Set[str], FrozenSet[str]]] = None,
    watchdog_checked_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Merge newer `self_evolve_schedules` and `watchdog_panes` entries from disk into `in_mem_state`.

    Prevents daemon ticks from clobbering `last_run` or watchdog alert dedupe state
    written out-of-band by CLI `swarm evolve trigger` or `swarm evolve watchdog --alert`.
    """
    disk_state = load_state(state_path)
    if not disk_state:
        return in_mem_state

    # 1. Merge `self_evolve_schedules`: keep the newer `last_run` per schedule ID.
    disk_scheds = disk_state.get("self_evolve_schedules")
    if isinstance(disk_scheds, Mapping):
        raw_mem_scheds = in_mem_state.get("self_evolve_schedules")
        mem_scheds: Dict[str, Dict[str, Any]] = (
            {str(k): dict(v) for k, v in raw_mem_scheds.items() if isinstance(v, Mapping)}
            if isinstance(raw_mem_scheds, Mapping)
            else {}
        )
        for sched_id, disk_entry in disk_scheds.items():
            if not isinstance(disk_entry, Mapping):
                continue
            sid = str(sched_id)
            mem_entry = mem_scheds.get(sid)
            if mem_entry is None:
                mem_scheds[sid] = dict(disk_entry)
                continue
            disk_dt = _parse_iso(disk_entry.get("last_run"))
            mem_dt = _parse_iso(mem_entry.get("last_run"))
            if disk_dt is not None and (mem_dt is None or disk_dt > mem_dt):
                mem_scheds[sid] = dict(disk_entry)
            elif (
                disk_dt is not None
                and mem_dt is not None
                and disk_dt == mem_dt
                and disk_entry.get("last_trigger") == "manual"
                and mem_entry.get("last_trigger") != "manual"
            ):
                mem_scheds[sid] = dict(disk_entry)
        in_mem_state["self_evolve_schedules"] = mem_scheds

    # 2. Merge `watchdog_panes`: keep newer `alerted_at`/matching `alerted_seq` per pane.
    disk_panes = disk_state.get("watchdog_panes")
    if isinstance(disk_panes, Mapping):
        raw_mem_panes = in_mem_state.get("watchdog_panes")
        mem_panes: Dict[str, Dict[str, Any]] = (
            {str(k): dict(v) for k, v in raw_mem_panes.items() if isinstance(v, Mapping)}
            if isinstance(raw_mem_panes, Mapping)
            else {}
        )
        pruned = pruned_panes or frozenset()
        for pane_key, disk_entry in disk_panes.items():
            if not isinstance(disk_entry, Mapping):
                continue
            pid = str(pane_key)
            disk_seen = float(disk_entry.get("last_seen_at") or 0.0)
            mem_entry = mem_panes.get(pid)
            if mem_entry is None:
                # Do not resurrect panes just pruned on this tick unless disk has a newer observation.
                if pid in pruned and (
                    watchdog_checked_ts is None or disk_seen <= float(watchdog_checked_ts)
                ):
                    continue
                mem_panes[pid] = dict(disk_entry)
                continue

            mem_seen = float(mem_entry.get("last_seen_at") or 0.0)
            same_seq = mem_entry.get("state_change_seq") == disk_entry.get("state_change_seq")
            if same_seq:
                disk_at = disk_entry.get("alerted_at")
                mem_at = mem_entry.get("alerted_at")
                if disk_at is not None and (mem_at is None or float(disk_at) > float(mem_at)):
                    mem_entry["alerted_seq"] = disk_entry.get("alerted_seq")
                    mem_entry["alerted_at"] = disk_at
                if disk_seen > mem_seen:
                    merged_seq = mem_entry.get("alerted_seq")
                    merged_at = mem_entry.get("alerted_at")
                    updated = dict(disk_entry)
                    if merged_at is not None and (
                        updated.get("alerted_at") is None
                        or float(merged_at) >= float(updated["alerted_at"])
                    ):
                        updated["alerted_seq"] = merged_seq
                        updated["alerted_at"] = merged_at
                    mem_panes[pid] = updated
            elif disk_seen > mem_seen:
                mem_panes[pid] = dict(disk_entry)
        in_mem_state["watchdog_panes"] = mem_panes

    return in_mem_state


def _say_background_cmd(target: str, message: str) -> List[str]:
    return [sys.executable, str(SWARM_BIN), "say", "--background", "--", target, message]


def send_background(
    target: str,
    message: str,
    *,
    timeout: float = 15.0,
    root_dir: Optional[Union[Path, str]] = None,
) -> bool:
    """Send a prompt via non-blocking `swarm say --background`. Never blocks the caller."""
    cmd = _say_background_cmd(target, message)
    env = dict(os.environ)
    env["TSTACK_CONFIG"] = str(config.config_path())
    if root_dir is not None:
        env["SWARM_DIR"] = str(Path(root_dir).expanduser().absolute())
    try:
        completed = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False, env=env
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            _log(f"evolve: swarm say --background failed for {target}: {detail[:200]}", root_dir=root_dir)
            return False
        return True
    except Exception as error:
        _log(f"evolve: swarm say --background error for {target}: {error!r}", root_dir=root_dir)
        return False


def _record_event_fail_open(
    kind: str,
    summary: str,
    *,
    actor: str,
    target: Optional[str] = None,
    details: Optional[Mapping[str, Any]] = None,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
) -> bool:
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = db.connect(root_dir, db_file=db_file)
        with conn:
            db.record_event(
                conn,
                kind,
                summary,
                actor=actor,
                target=target,
                details=details,
            )
        return True
    except Exception as error:
        _log(f"evolve: failed to record {kind} event: {error!r}", root_dir=root_dir)
        return False
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


# --- Config loading & opt-in kill switch ------------------------------------


def default_config_path(root_dir: Optional[Union[Path, str]] = None) -> Path:
    return db.swarm_root(root_dir) / DEFAULT_CONFIG_NAME


def resolve_config_path(
    config_path: Optional[Union[Path, str]] = None,
    root_dir: Optional[Union[Path, str]] = None,
) -> Path:
    if config_path is not None:
        return Path(config_path).expanduser().absolute()
    return default_config_path(root_dir)


def load_config(
    config_path: Optional[Union[Path, str]] = None,
    *,
    root_dir: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Load `<data_dir>/self-evolve.json` fail-open with strictly opt-in defaults (`enabled: False`)."""
    path = resolve_config_path(config_path, root_dir)
    base: Dict[str, Any] = {
        "path": str(path),
        "exists": False,
        "error": None,
        "schema_version": 1,
        "enabled": False,
        "env_override": DEFAULT_ENV_OVERRIDE,
        "max_concurrent_workers": 2,
        "max_needs_you_per_cycle": 2,
        "schedules": [],
    }
    if not path.is_file():
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        base["exists"] = True
        base["error"] = str(error)
        return base
    if not isinstance(raw, dict):
        base["exists"] = True
        base["error"] = "config root must be a JSON object"
        return base

    schedules_raw = raw.get("schedules")
    schedules = (
        [item for item in schedules_raw if isinstance(item, dict)]
        if isinstance(schedules_raw, list)
        else []
    )
    env_override = str(raw.get("env_override") or DEFAULT_ENV_OVERRIDE).strip() or DEFAULT_ENV_OVERRIDE
    try:
        max_workers = max(0, int(raw.get("max_concurrent_workers", 2)))
    except (TypeError, ValueError):
        max_workers = 2
    try:
        max_needs_you = max(0, int(raw.get("max_needs_you_per_cycle", 2)))
    except (TypeError, ValueError):
        max_needs_you = 2

    base.update(
        {
            "exists": True,
            "schema_version": raw.get("schema_version", 1),
            "enabled": _parse_bool(raw.get("enabled"), default=False),
            "env_override": env_override,
            "max_concurrent_workers": max_workers,
            "max_needs_you_per_cycle": max_needs_you,
            "schedules": schedules,
        }
    )
    return base


def is_enabled(
    cfg: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """True only when `cfg['enabled']` is truthy and env_override is not set to a falsy token."""
    if not _parse_bool(cfg.get("enabled"), default=False):
        return False
    env_map = os.environ if env is None else env
    env_var = str(cfg.get("env_override") or DEFAULT_ENV_OVERRIDE).strip() or DEFAULT_ENV_OVERRIDE
    raw_val = env_map.get(env_var)
    if raw_val is not None and raw_val.strip().lower() in DISABLED_ENV_VALUES:
        return False
    return True


def is_active(
    config_path: Optional[Union[Path, str]] = None,
    *,
    root_dir: Optional[Union[Path, str]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Return True only when `self-evolve.json` exists, parses cleanly, and is enabled."""
    cfg = load_config(config_path, root_dir=root_dir)
    if not cfg["exists"] or cfg["error"]:
        return False
    return is_enabled(cfg, env=env)


# --- Wedged-worker watchdog -------------------------------------------------


def normalize_screen(screen: str) -> str:
    """Strip ANSI codes, Braille spinners, and dynamic timers before hashing."""
    text = _ANSI_RE.sub("", screen or "")
    text = _BRAILLE_RE.sub("", text)
    text = _CLOCK_RE.sub("<CLOCK>", text)
    text = _HMS_ELAPSED_RE.sub("<ELAPSED>", text)
    text = _MS_ELAPSED_RE.sub("<ELAPSED>", text)
    text = _SEC_ELAPSED_RE.sub("<ELAPSED>", text)
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").splitlines()]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def hash_screen(screen: str) -> str:
    """Return a short deterministic SHA-256 hash of a normalized pane screen."""
    norm = normalize_screen(screen)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def _agent_binary_names(values: Optional[Dict[str, Any]] = None) -> Set[str]:
    names: Set[str] = set(AGENT_BINARIES)
    cfg = _load_cfg(values)
    cmd = str(agent.settings(cfg).get("cmd") or "").strip()
    if cmd:
        names.add(Path(cmd).name)
    return names


def _is_agent_process(argv: Sequence[Any], binaries: Set[str]) -> bool:
    if not argv:
        return False
    binary = Path(str(argv[0])).name
    if binary in binaries:
        return True
    if binary in ("node", "nodejs") and len(argv) >= 2:
        for arg in argv[1:3]:
            token = Path(str(arg)).name.lower()
            if token in binaries or "claude" in token or "cursor-agent" in token:
                return True
    return False


def pane_process_info(pane_id: str) -> Dict[str, Any]:
    """Return `herdr pane process-info` payload for `pane_id` fail-open."""
    try:
        info = herdr.call("pane", "process-info", "--pane", pane_id).get("process_info") or {}
        return dict(info) if isinstance(info, Mapping) else {}
    except Exception:
        return {}


def pane_agent_pid(
    pane_id: str,
    *,
    process_info: Optional[Mapping[str, Any]] = None,
    values: Optional[Dict[str, Any]] = None,
) -> Optional[int]:
    """Return the coding-agent PID in `pane_id`, never child build/test PIDs."""
    info = process_info if process_info is not None else pane_process_info(pane_id)
    binaries = _agent_binary_names(values)
    pids: List[int] = []
    for proc in info.get("foreground_processes") or []:
        if not isinstance(proc, Mapping):
            continue
        argv = proc.get("argv") or []
        if _is_agent_process(argv, binaries) and proc.get("pid") is not None:
            try:
                pids.append(int(proc["pid"]))
            except (TypeError, ValueError):
                continue
    if not pids:
        return None
    fg_pgrp = info.get("foreground_process_group_id")
    if isinstance(fg_pgrp, int) and fg_pgrp in pids:
        return fg_pgrp
    return pids[0]


def read_proc_stat(pid: int, *, proc_root: Path = PROC_ROOT) -> Optional[Tuple[float, int]]:
    """Read `(cpu_seconds, starttime)` for `pid` itself from `/proc/<pid>/stat` (utime + stime only)."""
    stat_path = proc_root / str(int(pid)) / "stat"
    try:
        text = stat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    rparen = text.rfind(")")
    if rparen < 0:
        return None
    fields = text[rparen + 1 :].split()
    if len(fields) < 20:
        return None
    try:
        utime = int(fields[11])
        stime = int(fields[12])
        starttime = int(fields[19])
    except ValueError:
        return None
    try:
        clk_tck = float(os.sysconf("SC_CLK_TCK"))
        if clk_tck <= 0:
            clk_tck = 100.0
    except (AttributeError, OSError, ValueError):
        clk_tck = 100.0
    return (utime + stime) / clk_tck, starttime


def read_ps_pcpu(pid: int) -> Optional[float]:
    """Portable fallback (`ps -o pcpu= -p <pid>`) when `/proc` is unavailable (for example macOS)."""
    try:
        completed = subprocess.run(
            ["ps", "-o", "pcpu=", "-p", str(int(pid))],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return None
    if completed.returncode != 0:
        return None
    raw = completed.stdout.strip()
    if not raw:
        return None
    try:
        return float(raw.splitlines()[0].strip())
    except ValueError:
        return None


def measure_process_cpu(
    pid: int,
    prev_sample: Optional[Mapping[str, Any]],
    now_ts: float,
    *,
    proc_root: Path = PROC_ROOT,
) -> Dict[str, Any]:
    """Measure CPU% of `pid` itself via `/proc/<pid>/stat` delta, falling back to `ps` when `/proc` is absent."""
    if proc_root.is_dir():
        stat = read_proc_stat(pid, proc_root=proc_root)
        if stat is None:
            return {"cpu_pct": None, "method": "proc", "sample": None, "window_start": None}
        cpu_ticks_s, starttime = stat
        sample = {
            "pid": int(pid),
            "starttime": starttime,
            "cpu_ticks_s": cpu_ticks_s,
            "ts": float(now_ts),
        }
        if (
            prev_sample
            and prev_sample.get("pid") == int(pid)
            and prev_sample.get("starttime") == starttime
            and prev_sample.get("cpu_ticks_s") is not None
            and prev_sample.get("ts") is not None
        ):
            prev_ts = float(prev_sample["ts"])
            dt_wall = float(now_ts) - prev_ts
            d_cpu = cpu_ticks_s - float(prev_sample["cpu_ticks_s"])
            if dt_wall > 0 and d_cpu >= 0:
                cpu_pct = round((d_cpu / dt_wall) * 100.0, 2)
                return {
                    "cpu_pct": cpu_pct,
                    "method": "proc",
                    "sample": sample,
                    "window_start": prev_ts,
                }
        return {"cpu_pct": None, "method": "proc", "sample": sample, "window_start": None}

    pcpu = read_ps_pcpu(pid)
    return {
        "cpu_pct": round(pcpu, 2) if pcpu is not None else None,
        "method": "ps",
        "sample": {"pid": int(pid), "ts": float(now_ts)},
        "window_start": None,
    }


def _claude_session_name(path: Path) -> Optional[str]:
    """Read `-n` session name from the header of a Claude Code JSONL transcript."""
    with contextlib.suppress(OSError):
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for _, line in zip(range(40), handle):
                if '"agent-name"' in line or '"custom-title"' in line:
                    with contextlib.suppress(ValueError):
                        item = json.loads(line)
                        if isinstance(item, dict):
                            found = str(item.get("agentName") or item.get("customTitle") or "").strip()
                            if found:
                                return found
    return None


def _extract_argv_session_ids(process_info: Optional[Mapping[str, Any]]) -> List[str]:
    """Extract `--resume` / `--session-id` values from foreground process argv."""
    if not isinstance(process_info, Mapping):
        return []
    found: List[str] = []
    for proc in process_info.get("foreground_processes") or []:
        if not isinstance(proc, Mapping):
            continue
        argv = [str(part) for part in (proc.get("argv") or [])]
        for idx, arg in enumerate(argv):
            if arg in ("--resume", "--session-id") and idx + 1 < len(argv):
                val = argv[idx + 1].strip()
                if val and not val.startswith("-") and val not in found:
                    found.append(val)
            elif arg.startswith(("--resume=", "--session-id=")):
                val = arg.split("=", 1)[1].strip()
                if val and val not in found:
                    found.append(val)
    return found


def _open_chat_ids_from_proc(pid: Optional[int], *, proc_root: Path = PROC_ROOT) -> List[str]:
    """Inspect `/proc/<pid>/fd` on Linux for open Cursor chat/transcript IDs. Fail-open."""
    if pid is None:
        return []
    fd_dir = proc_root / str(int(pid)) / "fd"
    if not fd_dir.is_dir():
        return []
    found: List[str] = []
    try:
        entries = list(fd_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        try:
            target = os.readlink(str(entry))
        except OSError:
            continue
        m_chat = _CURSOR_CHAT_FD_RE.search(target)
        if m_chat and m_chat.group(1) not in found:
            found.append(m_chat.group(1))
            continue
        m_tx = _CURSOR_TX_FD_RE.search(target)
        if m_tx:
            cid = m_tx.group(1) or m_tx.group(2)
            if cid and cid not in found:
                found.append(cid)
    return found


def _find_claude_transcript(
    *,
    name: str = "",
    session_ids: Sequence[str] = (),
    claude_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Locate a Claude Code transcript under `<claude_dir>` (`~/.claude/projects`)."""
    root = claude_dir if claude_dir is not None else Path("~/.claude/projects").expanduser()
    if not root.is_dir():
        return None
    for sid in session_ids:
        matches = sorted(
            (p for p in root.glob(f"*/{sid}.jsonl") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if matches:
            return matches[0]
    if not name:
        return None
    recent = time.time() - 7 * 86400
    candidates: List[Tuple[float, Path]] = []
    try:
        folders = [folder for folder in root.iterdir() if folder.is_dir()]
    except OSError:
        return None
    for folder in folders:
        try:
            for file in folder.glob("*.jsonl"):
                if not file.is_file():
                    continue
                mtime = file.stat().st_mtime
                if mtime >= recent:
                    candidates.append((mtime, file))
        except OSError:
            continue
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    for _, file in candidates[:200]:
        if _claude_session_name(file) == name:
            return file
    return None


def _find_cursor_transcript(
    chat_ids: Sequence[str],
    *,
    cursor_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Locate a Cursor agent transcript under `<cursor_dir>` (`~/.cursor/projects`)."""
    root = cursor_dir if cursor_dir is not None else Path("~/.cursor/projects").expanduser()
    if not root.is_dir():
        return None
    for cid in chat_ids:
        if not cid:
            continue
        for pattern in (
            f"*/agent-transcripts/{cid}/{cid}.jsonl",
            f"*/agent-transcripts/{cid}.jsonl",
        ):
            matches = [p for p in root.glob(pattern) if p.is_file()]
            if matches:
                matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                return matches[0]
    return None


def find_worker_transcript(
    pane_id: str,
    *,
    name: str = "",
    agent_kind: str = "",
    pid: Optional[int] = None,
    process_info: Optional[Mapping[str, Any]] = None,
    chat_id: Optional[str] = None,
    claude_dir: Optional[Path] = None,
    cursor_dir: Optional[Path] = None,
    proc_root: Path = PROC_ROOT,
    values: Optional[Dict[str, Any]] = None,
) -> Optional[Path]:
    """Find a worker's active transcript across both Claude Code (`~/.claude/projects`) and Cursor (`~/.cursor/projects`)."""
    cfg = _load_cfg(values)
    mem_cfg = config.section("memory", cfg)
    routine_cfg = config.section("routine", cfg)

    c_dir = (
        claude_dir
        if claude_dir is not None
        else Path(
            str(mem_cfg.get("claude_transcripts_dir") or routine_cfg.get("transcript_dir") or "~/.claude/projects")
        ).expanduser()
    )
    cur_dir = (
        cursor_dir
        if cursor_dir is not None
        else Path(str(mem_cfg.get("cursor_transcripts_dir") or "~/.cursor/projects")).expanduser()
    )

    candidate_ids: List[str] = []
    if chat_id and str(chat_id).strip():
        candidate_ids.append(str(chat_id).strip())
    for sid in _extract_argv_session_ids(process_info):
        if sid not in candidate_ids:
            candidate_ids.append(sid)
    for cid in _open_chat_ids_from_proc(pid, proc_root=proc_root):
        if cid not in candidate_ids:
            candidate_ids.append(cid)

    kind = str(agent_kind or "").strip().lower()
    if kind == "cursor":
        found = _find_cursor_transcript(candidate_ids, cursor_dir=cur_dir)
        if found is not None:
            return found
        return _find_claude_transcript(name=name, session_ids=candidate_ids, claude_dir=c_dir)

    found = _find_claude_transcript(name=name, session_ids=candidate_ids, claude_dir=c_dir)
    if found is not None:
        return found
    return _find_cursor_transcript(candidate_ids, cursor_dir=cur_dir)


def _transcript_stat(
    pane_id: str,
    *,
    name: str = "",
    agent_kind: str = "",
    pid: Optional[int] = None,
    process_info: Optional[Mapping[str, Any]] = None,
    chat_id: Optional[str] = None,
    claude_dir: Optional[Path] = None,
    cursor_dir: Optional[Path] = None,
    proc_root: Path = PROC_ROOT,
    values: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[int], Optional[int]]:
    try:
        tpath = find_worker_transcript(
            pane_id,
            name=name,
            agent_kind=agent_kind,
            pid=pid,
            process_info=process_info,
            chat_id=chat_id,
            claude_dir=claude_dir,
            cursor_dir=cursor_dir,
            proc_root=proc_root,
            values=values,
        )
        if tpath is None or not tpath.is_file():
            return None, None
        st = tpath.stat()
        return int(st.st_mtime_ns), int(st.st_size)
    except Exception:
        return None, None


def _pane_screen(pane_id: str, name: str = "") -> str:
    """Read visible screen text for a worker pane fail-open."""
    target = name or pane_id
    return herdr.screen(target)


def inspect_wedged_workers(
    state: Dict[str, Any],
    *,
    now_ts: Optional[float] = None,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    dry_run: bool = False,
    proc_root: Path = PROC_ROOT,
    claude_dir: Optional[Path] = None,
    cursor_dir: Optional[Path] = None,
    values: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Inspect active non-manager working panes, track observations, and alert owning managers when wedged.

    Never auto-kills any pane or process. Uses non-blocking `swarm say --background`.
    """
    current_ts = time.time() if now_ts is None else float(now_ts)
    cfg = _load_cfg(values)
    try:
        agents = herdr.agents()
    except Exception as error:
        _log(f"evolve: watchdog could not list agents: {error!r}", root_dir=root_dir)
        return {"checked": 0, "panes": [], "wedged": [], "alerts": [], "error": str(error), "dry_run": dry_run}

    managers = _known_managers(cfg)
    overall = _overall_name(cfg)
    allowed_kinds = {"", "claude", "cursor", agent.kind(cfg).lower()}

    working_workers: List[Dict[str, Any]] = []
    for item in agents:
        if not isinstance(item, Mapping):
            continue
        pane_id = str(item.get("pane_id") or "").strip()
        if not pane_id:
            continue
        name = str(item.get("name") or "").strip()
        if name in managers:
            continue
        kind = str(item.get("agent") or "").strip().lower()
        if kind not in allowed_kinds:
            continue
        if item.get("agent_status") != "working":
            continue
        working_workers.append(dict(item))

    existing_raw = state.get("watchdog_panes")
    prev_panes: Dict[str, Dict[str, Any]] = (
        {str(k): dict(v) for k, v in existing_raw.items() if isinstance(v, Mapping)}
        if isinstance(existing_raw, Mapping)
        else {}
    )
    next_panes: Dict[str, Dict[str, Any]] = {}
    wedged_list: List[Dict[str, Any]] = []
    alerts: List[Dict[str, Any]] = []

    ws_labels: Dict[str, str] = (
        _workspace_labels()
        if any(not str(item.get("name") or "").strip() for item in working_workers)
        else {}
    )

    for item in working_workers:
        pane_id = str(item["pane_id"])
        name = str(item.get("name") or "").strip()
        agent_kind = str(item.get("agent") or "").strip()
        owner = infer_worker_owner(
            name,
            workspace_id=str(item.get("workspace_id") or "") or None,
            workspace_labels=ws_labels,
            terminal_title=str(
                item.get("terminal_title_stripped") or item.get("terminal_title") or ""
            )
            or None,
            known_managers=managers,
            overall=overall,
            values=cfg,
        )
        seq = item.get("state_change_seq")
        prev = prev_panes.get(pane_id)
        same_seq = prev is not None and prev.get("state_change_seq") == seq

        proc_info = pane_process_info(pane_id)
        pid = pane_agent_pid(pane_id, process_info=proc_info, values=cfg)

        tx_mtime_ns, tx_size = _transcript_stat(
            pane_id,
            name=name,
            agent_kind=agent_kind,
            pid=pid,
            process_info=proc_info,
            chat_id=str(item.get("chat_id") or item.get("session_id") or "") or None,
            claude_dir=claude_dir,
            cursor_dir=cursor_dir,
            proc_root=proc_root,
            values=cfg,
        )
        try:
            scr_hash: Optional[str] = hash_screen(_pane_screen(pane_id, name))
        except Exception:
            scr_hash = None

        prev_cpu_sample: Optional[Dict[str, Any]] = None
        if same_seq and prev and prev.get("cpu_pid") is not None and prev.get("cpu_sample_ts") is not None:
            prev_cpu_sample = {
                "pid": prev.get("cpu_pid"),
                "starttime": prev.get("cpu_starttime"),
                "cpu_ticks_s": prev.get("cpu_ticks_s"),
                "ts": prev.get("cpu_sample_ts"),
            }

        cpu_info = (
            measure_process_cpu(pid, prev_cpu_sample, current_ts, proc_root=proc_root)
            if pid is not None
            else {"cpu_pct": None, "method": None, "sample": None, "window_start": None}
        )
        cpu_pct = cpu_info.get("cpu_pct")
        cpu_sample = cpu_info.get("sample") or {}
        cpu_window_start = cpu_info.get("window_start")

        has_tx = tx_mtime_ns is not None and tx_size is not None
        if not same_seq:
            transcript_flat_since = current_ts if has_tx else None
            flat_since = current_ts if (has_tx and scr_hash is not None) else None
            high_cpu_since = (
                current_ts if (cpu_pct is not None and cpu_pct >= HIGH_CPU_PCT) else None
            )
            alerted_seq = None
            alerted_at = None
        else:
            tx_same = (
                has_tx
                and prev.get("transcript_mtime_ns") == tx_mtime_ns
                and prev.get("transcript_size") == tx_size
            )
            scr_same = scr_hash is not None and prev.get("screen_hash") == scr_hash
            if tx_same and prev.get("transcript_flat_since") is not None:
                transcript_flat_since = float(prev["transcript_flat_since"])
            else:
                transcript_flat_since = current_ts if has_tx else None

            if tx_same and scr_same and prev.get("flat_since") is not None:
                flat_since = float(prev["flat_since"])
            else:
                flat_since = current_ts if (has_tx and scr_hash is not None) else None

            if cpu_pct is not None and cpu_pct >= HIGH_CPU_PCT:
                if prev.get("high_cpu_since") is not None:
                    high_cpu_since = float(prev["high_cpu_since"])
                elif cpu_window_start is not None:
                    high_cpu_since = float(cpu_window_start)
                else:
                    high_cpu_since = current_ts
            else:
                high_cpu_since = None

            alerted_seq = prev.get("alerted_seq")
            alerted_at = prev.get("alerted_at")

        flat_elapsed = (current_ts - flat_since) if flat_since is not None else 0.0
        tx_flat_elapsed = (
            (current_ts - transcript_flat_since) if transcript_flat_since is not None else 0.0
        )
        high_cpu_elapsed = (current_ts - high_cpu_since) if high_cpu_since is not None else 0.0

        cond_flat = flat_since is not None and flat_elapsed >= FLAT_STALL_SECONDS
        cond_cpu = (
            high_cpu_since is not None
            and high_cpu_elapsed >= HIGH_CPU_STALL_SECONDS
            and transcript_flat_since is not None
            and tx_flat_elapsed >= HIGH_CPU_STALL_SECONDS
        )
        wedged = cond_flat or cond_cpu

        reasons: List[str] = []
        if cond_cpu:
            reasons.append(
                f"agent PID {pid} at {cpu_pct:.1f}% CPU for {int(high_cpu_elapsed // 60)}m "
                f"with unchanged transcript ({int(tx_flat_elapsed // 60)}m)"
            )
        if cond_flat:
            reasons.append(f"unchanged transcript and screen for {int(flat_elapsed // 60)}m")
        wedge_reason = "; ".join(reasons) if reasons else None

        seq_token = seq if seq is not None else "none"
        should_alert = False
        if wedged:
            if alerted_seq != seq_token:
                should_alert = True
            elif alerted_at is not None and (current_ts - float(alerted_at)) >= REALERT_SECONDS:
                should_alert = True

        alert_record: Optional[Dict[str, Any]] = None
        if should_alert:
            label = name or pane_id
            message = (
                f"swarm daemon watchdog: worker {label} ({pane_id}) appears wedged ({wedge_reason}). "
                "Inspect pane; watchdog never auto-kills processes."
            )
            alert_record = {
                "pane_id": pane_id,
                "worker": label,
                "owner": owner,
                "state_change_seq": seq,
                "reason": wedge_reason,
                "cpu_pct": cpu_pct,
                "pid": pid,
                "dry_run": dry_run,
                "sent": False,
            }
            if not dry_run:
                sent = send_background(owner, message, root_dir=root_dir)
                alert_record["sent"] = sent
                # Always record alerted_seq/alerted_at so failed sends back off for REALERT_SECONDS
                # instead of logging duplicate worker.wedged events every 10 minutes.
                alerted_seq = seq_token
                alerted_at = current_ts
                _record_event_fail_open(
                    "worker.wedged",
                    f"{label} ({pane_id}) -> {owner}: {wedge_reason}",
                    actor="routine",
                    target=label,
                    details={
                        "pane_id": pane_id,
                        "worker": label,
                        "owner": owner,
                        "state_change_seq": seq,
                        "reason": wedge_reason,
                        "cpu_pct": cpu_pct,
                        "pid": pid,
                        "sent": sent,
                    },
                    root_dir=root_dir,
                    db_file=db_file,
                )
                _log(f"routine: worker.wedged {label} ({pane_id}) -> {owner}: {wedge_reason}", root_dir=root_dir)
            alerts.append(alert_record)

        entry: Dict[str, Any] = {
            "pane_id": pane_id,
            "name": name,
            "owner": owner,
            "state_change_seq": seq,
            "transcript_mtime_ns": tx_mtime_ns,
            "transcript_size": tx_size,
            "screen_hash": scr_hash,
            "flat_since": flat_since,
            "transcript_flat_since": transcript_flat_since,
            "high_cpu_since": high_cpu_since,
            "cpu_pct": cpu_pct,
            "cpu_pid": pid,
            "cpu_starttime": cpu_sample.get("starttime"),
            "cpu_ticks_s": cpu_sample.get("cpu_ticks_s"),
            "cpu_sample_ts": cpu_sample.get("ts"),
            "alerted_seq": alerted_seq,
            "alerted_at": alerted_at,
            "last_seen_at": current_ts,
            "wedged": wedged,
            "wedge_reason": wedge_reason,
        }
        next_panes[pane_id] = entry
        if wedged:
            wedged_list.append(entry)

    # Prunes stale entries automatically because next_panes only holds live working workers.
    state["watchdog_panes"] = next_panes
    return {
        "checked": len(working_workers),
        "panes": list(next_panes.values()),
        "wedged": wedged_list,
        "alerts": alerts,
        "dry_run": dry_run,
    }


def check_wedged_workers(
    state: Dict[str, Any],
    *,
    now_ts: Optional[float] = None,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    dry_run: bool = False,
    proc_root: Path = PROC_ROOT,
    claude_dir: Optional[Path] = None,
    cursor_dir: Optional[Path] = None,
    values: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Run one watchdog pass and return alerts triggered (used by `routine.py`)."""
    report = inspect_wedged_workers(
        state,
        now_ts=now_ts,
        root_dir=root_dir,
        db_file=db_file,
        dry_run=dry_run,
        proc_root=proc_root,
        claude_dir=claude_dir,
        cursor_dir=cursor_dir,
        values=values,
    )
    return list(report.get("alerts") or [])


# --- Config-driven self-evolve.json scheduled wakes -------------------------


def count_active_evolve_workers(values: Optional[Dict[str, Any]] = None) -> int:
    """Count active non-manager workers whose name, task token, or title matches `self-evolve`."""
    try:
        agents = herdr.agents()
    except Exception:
        return 0
    managers = _known_managers(values)
    count = 0
    for item in agents:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip()
        if name in managers:
            continue
        status = str(item.get("agent_status") or "").strip().lower()
        if status in ("done", "exited", "closed"):
            continue
        tokens = item.get("tokens") if isinstance(item.get("tokens"), Mapping) else {}
        haystack = " ".join(
            [
                name,
                str(tokens.get("task") or ""),
                str(item.get("terminal_title_stripped") or item.get("terminal_title") or ""),
            ]
        ).lower()
        if "self-evolve" in haystack or "self_evolve" in haystack:
            count += 1
    return count


def _schedule_prompt_text(schedule: Mapping[str, Any]) -> str:
    sched_id = str(schedule.get("id") or "").strip()
    prompt = str(schedule.get("prompt") or "").strip()
    if not prompt:
        return f"[self-evolve:{sched_id}] Run scheduled self-evolution pass for {sched_id}."
    return f"[self-evolve:{sched_id}] {prompt}"


def check_self_evolve_schedules(
    state: Dict[str, Any],
    *,
    now: Optional[dt.datetime] = None,
    config_path: Optional[Union[Path, str]] = None,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Run one hourly scheduled-wake check against `self-evolve.json`. Strictly opt-in and fail-open."""
    cfg = load_config(config_path, root_dir=root_dir)
    if not cfg["exists"] or cfg["error"]:
        return []
    if not is_enabled(cfg, env=env):
        return []

    ref_now = _now_dt(now)
    now_iso = ref_now.isoformat(timespec="seconds")
    max_workers = int(cfg.get("max_concurrent_workers", 2))

    raw_sched_state = state.get("self_evolve_schedules")
    sched_state: Dict[str, Dict[str, Any]] = (
        {str(k): dict(v) for k, v in raw_sched_state.items() if isinstance(v, Mapping)}
        if isinstance(raw_sched_state, Mapping)
        else {}
    )

    active_workers: Optional[int] = None
    wakes: List[Dict[str, Any]] = []

    for schedule in cfg.get("schedules") or []:
        sched_id = str(schedule.get("id") or "").strip()
        owner = str(schedule.get("owner") or "").strip()
        if not sched_id or not owner:
            continue
        if not _parse_bool(schedule.get("enabled"), default=True):
            continue
        try:
            cadence_days = float(schedule.get("cadence_days", 0))
        except (TypeError, ValueError):
            continue
        if cadence_days <= 0:
            continue

        entry = sched_state.get(sched_id)
        last_run_raw = str(entry.get("last_run") or "").strip() if entry else ""
        if not last_run_raw:
            if not _parse_bool(schedule.get("run_immediately"), default=False):
                # First-boot baseline: avoid surprise spam burst on daemon restart.
                sched_state[sched_id] = {"last_run": now_iso, "last_trigger": "baseline"}
                continue
            due = True
        else:
            last_dt = _parse_iso(last_run_raw)
            due = last_dt is None or (ref_now - last_dt) >= dt.timedelta(days=cadence_days)

        if not due:
            continue

        if active_workers is None:
            active_workers = count_active_evolve_workers()
        if active_workers >= max_workers:
            _log(
                f"routine: self-evolve schedule {sched_id} deferred "
                f"({active_workers}/{max_workers} self-evolve workers active)",
                root_dir=root_dir,
            )
            continue

        message = _schedule_prompt_text(schedule)
        sent = send_background(owner, message, root_dir=root_dir)
        if not sent:
            continue

        sched_state[sched_id] = {"last_run": now_iso, "last_trigger": "scheduled"}
        active_workers += 1
        _record_event_fail_open(
            "evolve.wake",
            f"scheduled wake {sched_id} -> {owner}",
            actor="routine",
            target=owner,
            details={
                "schedule_id": sched_id,
                "owner": owner,
                "cadence_days": cadence_days,
                "trigger": "scheduled",
            },
            root_dir=root_dir,
            db_file=db_file,
        )
        _log(f"routine: evolve.wake {sched_id} -> {owner}", root_dir=root_dir)
        wakes.append(
            {
                "schedule_id": sched_id,
                "owner": owner,
                "cadence_days": cadence_days,
                "triggered_at": now_iso,
                "trigger": "scheduled",
            }
        )

    state["self_evolve_schedules"] = sched_state
    return wakes


def trigger_schedule(
    schedule_id: str,
    *,
    dry_run: bool = False,
    now: Optional[dt.datetime] = None,
    config_path: Optional[Union[Path, str]] = None,
    state_path: Optional[Union[Path, str]] = None,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Manually trigger one schedule from `self-evolve.json` on demand."""
    cfg = load_config(config_path, root_dir=root_dir)
    if not cfg["exists"]:
        raise SwarmEvolveError(f"self-evolve config not found: {cfg['path']}")
    if cfg["error"]:
        raise SwarmEvolveError(f"invalid self-evolve config ({cfg['path']}): {cfg['error']}")

    schedules = cfg.get("schedules") or []
    matched = next((s for s in schedules if str(s.get("id") or "").strip() == schedule_id), None)
    if matched is None:
        valid = ", ".join(sorted(str(s.get("id") or "") for s in schedules if s.get("id"))) or "(none)"
        raise SwarmEvolveError(f"unknown schedule {schedule_id!r}; available: {valid}")

    owner = str(matched.get("owner") or "").strip()
    if not owner:
        raise SwarmEvolveError(f"schedule {schedule_id!r} has no owner configured")

    ref_now = _now_dt(now)
    now_iso = ref_now.isoformat(timespec="seconds")
    message = _schedule_prompt_text(matched)

    result: Dict[str, Any] = {
        "schedule_id": schedule_id,
        "owner": owner,
        "prompt": message,
        "dry_run": dry_run,
        "sent": False,
        "triggered_at": now_iso,
    }
    if dry_run:
        return result

    sent = send_background(owner, message, root_dir=root_dir)
    result["sent"] = sent
    if not sent:
        raise SwarmEvolveError(f"failed to queue swarm say --background to {owner} for {schedule_id}")

    resolved_state = default_state_path(state_path, root_dir=root_dir)
    with _state_lock_context(resolved_state, root_dir=root_dir):
        state = load_state(resolved_state)
        raw_sched = state.get("self_evolve_schedules")
        sched_state: Dict[str, Dict[str, Any]] = (
            {str(k): dict(v) for k, v in raw_sched.items() if isinstance(v, Mapping)}
            if isinstance(raw_sched, Mapping)
            else {}
        )
        sched_state[schedule_id] = {"last_run": now_iso, "last_trigger": "manual"}
        state["self_evolve_schedules"] = sched_state
        merge_external_evolve_state(state, resolved_state)
        save_state(state, resolved_state)

    _record_event_fail_open(
        "evolve.wake",
        f"manual wake {schedule_id} -> {owner}",
        actor="cli",
        target=owner,
        details={
            "schedule_id": schedule_id,
            "owner": owner,
            "trigger": "manual",
        },
        root_dir=root_dir,
        db_file=db_file,
    )
    return result


# --- Status builder ---------------------------------------------------------


def build_status(
    *,
    config_path: Optional[Union[Path, str]] = None,
    state_path: Optional[Union[Path, str]] = None,
    root_dir: Optional[Union[Path, str]] = None,
    now: Optional[dt.datetime] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Return read-only status of `self-evolve.json` schedules and watchdog state."""
    cfg = load_config(config_path, root_dir=root_dir)
    env_map = os.environ if env is None else env
    env_var = str(cfg.get("env_override") or DEFAULT_ENV_OVERRIDE)
    env_value = env_map.get(env_var)
    effective = bool(cfg["exists"] and not cfg["error"] and is_enabled(cfg, env=env_map))

    state = load_state(default_state_path(state_path, root_dir=root_dir, env=env_map))
    sched_state = (
        state.get("self_evolve_schedules")
        if isinstance(state.get("self_evolve_schedules"), Mapping)
        else {}
    )
    ref_now = _now_dt(now)

    schedules_out: List[Dict[str, Any]] = []
    for sched in cfg.get("schedules") or []:
        sched_id = str(sched.get("id") or "").strip()
        if not sched_id:
            continue
        owner = str(sched.get("owner") or "").strip()
        try:
            cadence_days = float(sched.get("cadence_days", 0))
        except (TypeError, ValueError):
            cadence_days = 0.0
        entry = sched_state.get(sched_id) if isinstance(sched_state.get(sched_id), Mapping) else {}
        last_run = str(entry.get("last_run") or "") or None
        last_trigger = str(entry.get("last_trigger") or "") or None
        run_immediately = _parse_bool(sched.get("run_immediately"), default=False)
        sched_enabled = _parse_bool(sched.get("enabled"), default=True)

        next_due: str
        due_now = False
        if not sched_enabled or cadence_days <= 0:
            next_due = "disabled"
        elif last_run:
            last_dt = _parse_iso(last_run)
            if last_dt is not None:
                due_dt = last_dt + dt.timedelta(days=cadence_days)
                next_due = due_dt.isoformat(timespec="seconds")
                due_now = ref_now >= due_dt
            else:
                next_due = "immediate"
                due_now = True
        elif run_immediately:
            next_due = "immediate"
            due_now = True
        else:
            next_due = "pending baseline"
            due_now = False

        schedules_out.append(
            {
                "id": sched_id,
                "owner": owner,
                "cadence_days": cadence_days,
                "enabled": sched_enabled,
                "run_immediately": run_immediately,
                "last_run": last_run,
                "last_trigger": last_trigger,
                "next_due": next_due,
                "due_now": due_now,
            }
        )

    raw_panes = (
        state.get("watchdog_panes") if isinstance(state.get("watchdog_panes"), Mapping) else {}
    )
    panes_out = [dict(v) for v in raw_panes.values() if isinstance(v, Mapping)]
    panes_out.sort(key=lambda item: (not bool(item.get("wedged")), str(item.get("pane_id") or "")))
    wedged_count = sum(1 for p in panes_out if p.get("wedged"))

    return {
        "config_path": cfg["path"],
        "config_exists": cfg["exists"],
        "config_error": cfg["error"],
        "enabled": cfg["enabled"],
        "env_override": env_var,
        "env_value": env_value,
        "effective_enabled": effective,
        "max_concurrent_workers": cfg["max_concurrent_workers"],
        "max_needs_you_per_cycle": cfg["max_needs_you_per_cycle"],
        "schedules": schedules_out,
        "watchdog": {
            "tracked_count": len(panes_out),
            "wedged_count": wedged_count,
            "panes": panes_out,
        },
    }


def format_status(info: Mapping[str, Any]) -> str:
    """Format `build_status()` output as plain-English text."""
    eff = "enabled" if info.get("effective_enabled") else "disabled"
    env_var = info.get("env_override") or DEFAULT_ENV_OVERRIDE
    env_val = info.get("env_value")
    env_note = f"{env_var}={env_val}" if env_val is not None else f"{env_var} unset"
    lines = [
        f"# Swarm Self-Evolution Status ({eff})",
        f"- Config: `{info.get('config_path')}` ({'present' if info.get('config_exists') else 'missing'})",
        f"- Config enabled: {info.get('enabled')} | Override: {env_note} | Effective: {eff}",
        f"- Caps: max_concurrent_workers={info.get('max_concurrent_workers')}, max_needs_you_per_cycle={info.get('max_needs_you_per_cycle')}",
    ]
    if info.get("config_error"):
        lines.append(f"- Config error: {info['config_error']}")

    lines.extend(["", "## Schedules"])
    schedules = info.get("schedules") or []
    if schedules:
        lines.extend(
            [
                "| ID | Owner | Cadence (d) | Last Run | Next Due |",
                "| --- | --- | ---: | --- | --- |",
            ]
        )
        for sched in schedules:
            cadence = sched["cadence_days"]
            cadence_str = str(int(cadence)) if float(cadence).is_integer() else f"{cadence:g}"
            lines.append(
                f"| {sched['id']} | {sched['owner']} | {cadence_str} | "
                f"{sched.get('last_run') or 'never'} | {sched.get('next_due') or '-'} |"
            )
    else:
        lines.append("No schedules configured.")

    wd = info.get("watchdog") or {}
    panes = wd.get("panes") or []
    lines.extend(
        [
            "",
            f"## Watchdog ({wd.get('tracked_count', 0)} tracked, {wd.get('wedged_count', 0)} wedged)",
        ]
    )
    if panes:
        lines.extend(
            [
                "| Pane | Worker | Owner | CPU % | Status | Reason |",
                "| --- | --- | --- | ---: | --- | --- |",
            ]
        )
        for pane in panes:
            cpu = f"{pane['cpu_pct']:.1f}" if pane.get("cpu_pct") is not None else "-"
            state_str = "WEDGED" if pane.get("wedged") else "working"
            lines.append(
                f"| {pane.get('pane_id') or '-'} | {pane.get('name') or '-'} | "
                f"{pane.get('owner') or '-'} | {cpu} | {state_str} | {pane.get('wedge_reason') or '-'} |"
            )
    else:
        lines.append("No active worker panes tracked in daemon state.")
    return "\n".join(lines)


# --- Digest aggregation -----------------------------------------------------


def _classify_guard_category(reason: str) -> str:
    match = _GUARD_TAG_RE.match(reason.strip())
    if match:
        return match.group(1)
    lower = reason.lower()
    if any(
        tok in lower
        for tok in ("waits more than", "polling loop", "until interrupted", "holds the turn")
    ):
        return "shim:30d:wait>30s"
    if (
        "tmux kill" in lower
        or "kills every tmux" in lower
        or "kills all other tmux" in lower
        or "kills the tmux server" in lower
    ):
        return "permanent:tmux-kill"
    return f"other:{reason[:48]}"


def audit_shell_guard_log(
    log_dir: Path,
    *,
    cutoff: dt.datetime,
    now: dt.datetime,
    days: int,
    owner: Optional[str] = None,
    known_shims: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Read optional `manager-shell-guard.log` denials grouped by `shim:30d:*` vs `permanent:*` and flag expiry candidates."""
    log_path = log_dir / "manager-shell-guard.log"
    shims: Dict[str, Dict[str, Any]] = {}
    permanent: Dict[str, int] = {}
    other: Dict[str, int] = {}

    for tag in sorted(set(known_shims or ())):
        shims[tag] = {
            "tag": tag,
            "window_count": 0,
            "total_count": 0,
            "first_seen": None,
            "last_seen": None,
        }

    if log_path.is_file():
        for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            stamp = _parse_iso(parts[0].strip())
            if stamp is None:
                continue
            actor = parts[1].strip()
            if owner and actor != owner and not actor.startswith(f"{owner}-w"):
                continue
            category = _classify_guard_category(parts[2].strip())
            in_window = stamp >= cutoff
            if category.startswith("shim:30d:"):
                entry = shims.setdefault(
                    category,
                    {
                        "tag": category,
                        "window_count": 0,
                        "total_count": 0,
                        "first_seen": None,
                        "last_seen": None,
                    },
                )
                entry["total_count"] += 1
                if in_window:
                    entry["window_count"] += 1
                stamp_iso = stamp.isoformat(timespec="seconds")
                first_prev = _parse_iso(entry["first_seen"]) if entry["first_seen"] else None
                if first_prev is None or stamp < first_prev:
                    entry["first_seen"] = stamp_iso
                last_prev = _parse_iso(entry["last_seen"]) if entry["last_seen"] else None
                if last_prev is None or stamp > last_prev:
                    entry["last_seen"] = stamp_iso
            elif category.startswith("permanent:"):
                if in_window:
                    permanent[category] = permanent.get(category, 0) + 1
            else:
                if in_window:
                    other[category] = other.get(category, 0) + 1

    expiry_candidates: List[Dict[str, Any]] = []
    for tag, entry in sorted(shims.items()):
        reasons: List[str] = []
        if entry["window_count"] == 0:
            reasons.append(f"0 denials in last {days}d")
        age_days: Optional[int] = None
        if entry["first_seen"]:
            first_dt = _parse_iso(entry["first_seen"])
            if first_dt is not None:
                age_days = max(0, int((now - first_dt).total_seconds() // 86400))
                if age_days >= SHIM_EXPIRY_DAYS:
                    reasons.append(f"age {age_days}d >= {SHIM_EXPIRY_DAYS}d")
        idle_days: Optional[int] = None
        if entry["last_seen"]:
            last_dt = _parse_iso(entry["last_seen"])
            if last_dt is not None:
                idle_days = max(0, int((now - last_dt).total_seconds() // 86400))
                if idle_days >= SHIM_EXPIRY_DAYS:
                    reasons.append(f"last seen {idle_days}d ago >= {SHIM_EXPIRY_DAYS}d")
        entry["age_days"] = age_days
        entry["expiry_candidate"] = bool(reasons)
        entry["expiry_reasons"] = reasons
        if reasons:
            expiry_candidates.append(
                {
                    "tag": tag,
                    "window_count": entry["window_count"],
                    "total_count": entry["total_count"],
                    "age_days": age_days,
                    "reasons": reasons,
                }
            )

    return {
        "log_path": str(log_path),
        "exists": log_path.is_file(),
        "shims": [shims[k] for k in sorted(shims)],
        "permanent": dict(sorted(permanent.items(), key=lambda kv: (-kv[1], kv[0]))),
        "other": dict(sorted(other.items(), key=lambda kv: (-kv[1], kv[0]))),
        "expiry_candidates": expiry_candidates,
    }


def _is_always_applied_rule(path: Path) -> bool:
    """True when a `.mdc` or `.md` rule file is always loaded into agent context."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    match = _FRONTMATTER_RE.match(text)
    if path.suffix.lower() == ".mdc":
        return bool(match and _ALWAYS_APPLY_TRUE_RE.search(match.group(1)))
    if path.suffix.lower() == ".md":
        if not match:
            return True
        fm = match.group(1)
        if _ALWAYS_APPLY_FALSE_RE.search(fm) or _SCOPED_PATHS_RE.search(fm):
            return False
        return True
    return False


def _discover_swarm_md(
    root_dir: Path,
    swarm_md_path: Optional[Union[Path, str]] = None,
) -> Path:
    if swarm_md_path is not None:
        return Path(swarm_md_path).expanduser().absolute()
    env_path = os.environ.get("SWARM_MD")
    if env_path and env_path.strip():
        return Path(env_path).expanduser().absolute()
    local_candidate = root_dir / "SWARM.md"
    if local_candidate.is_file():
        return local_candidate
    if os.environ.get("SWARM_DIR"):
        return local_candidate
    kit_candidate = KIT / "SWARM.md"
    if kit_candidate.is_file():
        return kit_candidate
    return local_candidate


def audit_doc_budgets(
    *,
    root_dir: Path,
    rules_dir: Optional[Union[Path, str]] = None,
    swarm_md_path: Optional[Union[Path, str]] = None,
    evolve_config: Optional[Mapping[str, Any]] = None,
    owner: Optional[str] = None,
    values: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Audit always-applied rule files (<= 8 KB), `SWARM.md` (<= 12 KB), and schedule doc budgets."""
    cfg = _load_cfg(values)
    rule_dirs: List[Path] = []
    if rules_dir is not None:
        rule_dirs.append(Path(rules_dir).expanduser().absolute())
    else:
        mem_cfg = config.section("memory", cfg)
        for raw_dir in mem_cfg.get("rules_dirs") or ["~/.claude/rules", "~/.cursor/rules"]:
            p = Path(str(raw_dir)).expanduser().absolute()
            if p not in rule_dirs:
                rule_dirs.append(p)

    rule_files: List[Dict[str, Any]] = []
    always_total = 0
    seen_paths: Set[str] = set()
    for rdir in rule_dirs:
        if not rdir.is_dir():
            continue
        entries = sorted(list(rdir.glob("*.mdc")) + list(rdir.glob("*.md")))
        for path in entries:
            if not path.is_file():
                continue
            key = str(path.resolve())
            if key in seen_paths:
                continue
            seen_paths.add(key)
            try:
                size = int(path.stat().st_size)
            except OSError:
                continue
            always = _is_always_applied_rule(path)
            if always:
                always_total += size
            rule_files.append(
                {
                    "name": path.name,
                    "path": str(path),
                    "bytes": size,
                    "always_apply": always,
                }
            )

    swarm_md = _discover_swarm_md(root_dir, swarm_md_path)
    swarm_md_exists = bool(swarm_md and swarm_md.is_file())
    swarm_md_bytes = int(swarm_md.stat().st_size) if swarm_md_exists else 0

    schedule_docs: List[Dict[str, Any]] = []
    for sched in (evolve_config or {}).get("schedules") or []:
        if not isinstance(sched, Mapping):
            continue
        sched_owner = str(sched.get("owner") or "").strip()
        if owner and sched_owner != owner:
            continue
        doc_files = sched.get("doc_files")
        budget_raw = sched.get("doc_budget_bytes")
        if not doc_files and budget_raw is None:
            continue
        try:
            budget_bytes = int(budget_raw) if budget_raw is not None else None
        except (TypeError, ValueError):
            budget_bytes = None
        repo_path_raw = sched.get("repo_path")
        base_dir = Path(str(repo_path_raw)).expanduser() if repo_path_raw else root_dir
        files_info: List[Dict[str, Any]] = []
        total_bytes = 0
        for rel in doc_files or []:
            p = Path(str(rel)).expanduser()
            full = p if p.is_absolute() else (base_dir / p)
            exists = full.is_file()
            size = int(full.stat().st_size) if exists else 0
            total_bytes += size
            files_info.append(
                {
                    "file": str(rel),
                    "path": str(full),
                    "exists": exists,
                    "bytes": size,
                }
            )
        schedule_docs.append(
            {
                "schedule_id": str(sched.get("id") or ""),
                "owner": sched_owner,
                "repo_path": str(base_dir),
                "total_bytes": total_bytes,
                "budget_bytes": budget_bytes,
                "over_budget": bool(budget_bytes is not None and total_bytes > budget_bytes),
                "files": files_info,
            }
        )

    return {
        "rules": {
            "dir": str(rule_dirs[0]) if len(rule_dirs) == 1 else ", ".join(str(d) for d in rule_dirs),
            "dirs": [str(d) for d in rule_dirs],
            "exists": any(d.is_dir() for d in rule_dirs),
            "always_applied_bytes": always_total,
            "budget_bytes": RULES_BUDGET_BYTES,
            "over_budget": always_total > RULES_BUDGET_BYTES,
            "files": rule_files,
        },
        "swarm_md": {
            "path": str(swarm_md) if swarm_md else None,
            "exists": swarm_md_exists,
            "bytes": swarm_md_bytes,
            "budget_bytes": SWARM_MD_BUDGET_BYTES,
            "over_budget": swarm_md_bytes > SWARM_MD_BUDGET_BYTES,
        },
        "schedule_docs": schedule_docs,
    }


def _friction_tokens(message: str) -> Set[str]:
    cleaned = _PANE_ID_RE.sub(" ", message.lower())
    cleaned = re.sub(r"-w\d+\b", " ", cleaned)
    return {
        tok
        for tok in _TOKEN_RE.findall(cleaned)
        if tok not in _STOPWORDS and not re.fullmatch(r"[0-9a-f]{7,}", tok)
    }


def cluster_friction(
    entries: Sequence[Mapping[str, Any]], *, max_clusters: int = 10
) -> List[Dict[str, Any]]:
    """Deterministically group recurring friction messages by token overlap."""
    clusters: List[Dict[str, Any]] = []
    for entry in entries:
        msg = str(entry.get("message") or "").strip()
        if not msg:
            continue
        tokens = _friction_tokens(msg)
        best_idx: Optional[int] = None
        best_score = 0.0
        for idx, cluster in enumerate(clusters):
            rep_tokens: Set[str] = cluster["_tokens"]
            if not tokens or not rep_tokens:
                score = 1.0 if msg.lower() == cluster["sample"].lower() else 0.0
            else:
                inter = len(tokens & rep_tokens)
                denom = min(len(tokens), len(rep_tokens))
                score = inter / denom if denom else 0.0
            if score >= 0.35 and score > best_score:
                best_score = score
                best_idx = idx
        source = str(entry.get("source") or "unknown")
        kind = str(entry.get("kind") or "other")
        if best_idx is None:
            clusters.append(
                {
                    "_tokens": set(tokens),
                    "_token_counts": Counter(tokens),
                    "count": 1,
                    "sample": msg[:140],
                    "sources": {source},
                    "kinds": {kind},
                }
            )
        else:
            cl = clusters[best_idx]
            cl["count"] += 1
            cl["_token_counts"].update(tokens)
            shared = cl["_tokens"] & tokens
            if len(shared) >= 2:
                cl["_tokens"] = shared
            cl["sources"].add(source)
            cl["kinds"].add(kind)

    out: List[Dict[str, Any]] = []
    for cl in clusters:
        top_words = [word for word, _ in cl["_token_counts"].most_common(4)]
        label = " ".join(top_words) if top_words else cl["sample"][:40]
        out.append(
            {
                "label": label,
                "count": cl["count"],
                "sample": cl["sample"],
                "sources": sorted(cl["sources"]),
                "kinds": sorted(cl["kinds"]),
            }
        )
    out.sort(key=lambda item: (-int(item["count"]), item["label"]))
    return out[:max_clusters]


def _load_db_or_flat_data(
    root_dir: Path,
    *,
    db_file: Optional[Union[Path, str]],
    cutoff: dt.datetime,
    owner: Optional[str],
) -> Dict[str, Any]:
    """Query tasks, friction, and relevant events from `swarm.db`, failing open to flat files."""
    db_path = db.db_path(root_dir, db_file)
    db_used = False
    db_error: Optional[str] = None
    task_rows: List[Dict[str, Any]] = []
    friction_rows: List[Dict[str, Any]] = []
    event_rows: List[Dict[str, Any]] = []

    if db_path.is_file():
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = db.connect(root_dir, db_file=db_file)
            if owner:
                t_rows = conn.execute(
                    "SELECT id, title, status, owner, created_at, updated_at FROM tasks WHERE owner = ?",
                    (owner,),
                ).fetchall()
            else:
                t_rows = conn.execute(
                    "SELECT id, title, status, owner, created_at, updated_at FROM tasks"
                ).fetchall()
            task_rows = [dict(r) for r in t_rows]

            f_rows = conn.execute(
                "SELECT id, ts, source, kind, message FROM friction ORDER BY ts DESC, id DESC"
            ).fetchall()
            friction_rows = [dict(r) for r in f_rows]

            placeholders = ",".join("?" for _ in RELEVANT_EVENT_KINDS)
            e_rows = conn.execute(
                f"""
                SELECT id, ts, kind, actor, target, summary, details_json
                FROM events
                WHERE kind IN ({placeholders})
                ORDER BY id DESC
                LIMIT 500
                """,
                RELEVANT_EVENT_KINDS,
            ).fetchall()
            event_rows = [dict(r) for r in e_rows]
            db_used = True
        except sqlite3.Error as error:
            db_error = str(error)
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    if not db_used:
        for task in tasks.load_tasks(root_dir):
            if owner and task.owner != owner:
                continue
            task_rows.append(
                {
                    "id": task.id,
                    "title": task.title,
                    "status": task.status,
                    "owner": task.owner,
                    "created_at": task.meta.get("created") or "",
                    "updated_at": task.meta.get("updated") or "",
                }
            )
        friction_rows = tasks.read_friction(root_dir)

    window_friction: List[Dict[str, Any]] = []
    for entry in friction_rows:
        stamp = _parse_iso(entry.get("ts"))
        if stamp is None or stamp < cutoff:
            continue
        source = str(entry.get("source") or "unknown")
        if owner and source != owner and not source.startswith(f"{owner}-w"):
            continue
        window_friction.append(entry)

    window_events: List[Dict[str, Any]] = []
    for ev in event_rows:
        stamp = _parse_iso(ev.get("ts"))
        if stamp is None or stamp < cutoff:
            continue
        if owner:
            target = str(ev.get("target") or "")
            actor = str(ev.get("actor") or "")
            details_raw = ev.get("details_json")
            details_owner = ""
            if isinstance(details_raw, str) and details_raw:
                try:
                    parsed_details = json.loads(details_raw)
                    if isinstance(parsed_details, Mapping):
                        details_owner = str(parsed_details.get("owner") or "")
                except ValueError:
                    pass
            if not (
                target == owner
                or target.startswith(f"{owner}-w")
                or actor == owner
                or details_owner == owner
            ):
                continue
        window_events.append(ev)

    return {
        "source": "swarm.db" if db_used else "flat-files",
        "db_path": str(db_path),
        "db_error": db_error,
        "tasks": task_rows,
        "friction": window_friction,
        "events": window_events,
    }


def build_digest(
    *,
    days: int = 7,
    owner: Optional[str] = None,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    log_dir: Optional[Union[Path, str]] = None,
    rules_dir: Optional[Union[Path, str]] = None,
    swarm_md_path: Optional[Union[Path, str]] = None,
    config_path: Optional[Union[Path, str]] = None,
    now: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """Aggregate swarm tasks, friction clusters, events, optional shell-guard shims, and rule/doc byte budgets."""
    if days <= 0:
        raise SwarmEvolveError("--days must be positive")
    base = db.swarm_root(root_dir)
    logs = Path(log_dir).expanduser().absolute() if log_dir is not None else (base / "logs")
    ref_now = _now_dt(now)
    cutoff = ref_now - dt.timedelta(days=days)

    loaded = _load_db_or_flat_data(base, db_file=db_file, cutoff=cutoff, owner=owner)

    by_status: Dict[str, int] = {}
    by_owner: Dict[str, Dict[str, int]] = {}
    window_created = 0
    window_done = 0
    window_dropped = 0
    for task in loaded["tasks"]:
        status = str(task.get("status") or "unknown")
        t_owner = str(task.get("owner") or "unknown")
        by_status[status] = by_status.get(status, 0) + 1
        ob = by_owner.setdefault(t_owner, {"total": 0, "created": 0, "done": 0, "dropped": 0})
        ob["total"] += 1
        created_dt = _parse_iso(task.get("created_at"))
        if created_dt is not None and created_dt >= cutoff:
            window_created += 1
            ob["created"] += 1
        updated_dt = _parse_iso(task.get("updated_at"))
        if updated_dt is not None and updated_dt >= cutoff:
            if status == "done":
                window_done += 1
                ob["done"] += 1
            elif status == "dropped":
                window_dropped += 1
                ob["dropped"] += 1

    friction_by_kind: Dict[str, int] = {}
    friction_by_source: Dict[str, int] = {}
    for entry in loaded["friction"]:
        kind = str(entry.get("kind") or "other")
        src = str(entry.get("source") or "unknown")
        friction_by_kind[kind] = friction_by_kind.get(kind, 0) + 1
        friction_by_source[src] = friction_by_source.get(src, 0) + 1
    friction_clusters = cluster_friction(loaded["friction"])

    events_by_kind: Dict[str, int] = {k: 0 for k in RELEVANT_EVENT_KINDS}
    for ev in loaded["events"]:
        k = str(ev.get("kind") or "")
        events_by_kind[k] = events_by_kind.get(k, 0) + 1
    recent_events = [
        {
            "id": ev.get("id"),
            "ts": ev.get("ts"),
            "kind": ev.get("kind"),
            "actor": ev.get("actor"),
            "target": ev.get("target"),
            "summary": ev.get("summary"),
        }
        for ev in loaded["events"][:20]
    ]

    shell_guard = audit_shell_guard_log(
        logs, cutoff=cutoff, now=ref_now, days=days, owner=owner
    )

    evolve_cfg = load_config(config_path, root_dir=base)
    budgets = audit_doc_budgets(
        root_dir=base,
        rules_dir=rules_dir,
        swarm_md_path=swarm_md_path,
        evolve_config=evolve_cfg,
        owner=owner,
    )

    return {
        "days": days,
        "owner": owner,
        "window_start": cutoff.isoformat(timespec="seconds"),
        "window_end": ref_now.isoformat(timespec="seconds"),
        "data_source": loaded["source"],
        "db_error": loaded["db_error"],
        "tasks": {
            "total": len(loaded["tasks"]),
            "by_status": dict(sorted(by_status.items())),
            "by_owner": dict(sorted(by_owner.items())),
            "window_created": window_created,
            "window_done": window_done,
            "window_dropped": window_dropped,
        },
        "friction": {
            "total": len(loaded["friction"]),
            "by_kind": dict(sorted(friction_by_kind.items(), key=lambda kv: (-kv[1], kv[0]))),
            "by_source": dict(sorted(friction_by_source.items(), key=lambda kv: (-kv[1], kv[0]))),
            "clusters": friction_clusters,
        },
        "events": {
            "total": len(loaded["events"]),
            "by_kind": events_by_kind,
            "recent": recent_events,
        },
        "shell_guard": shell_guard,
        "budgets": budgets,
    }


def format_digest(digest: Mapping[str, Any]) -> str:
    """Format `build_digest()` output as concise plain-English Markdown."""
    owner_part = f" | Owner: `{digest['owner']}`" if digest.get("owner") else ""
    lines = [
        f"# Swarm Self-Evolution Digest (last {digest['days']} days)",
        f"Window: {digest['window_start']} to {digest['window_end']}{owner_part} | Source: `{digest['data_source']}`",
    ]
    if digest.get("db_error"):
        lines.append(
            f"- Note: fell back to flat files because `swarm.db` failed ({digest['db_error']})."
        )

    tasks_data = digest["tasks"]
    lines.extend(
        [
            "",
            "## Tasks",
            f"- Total: {tasks_data['total']} | Window: +{tasks_data['window_created']} created, "
            f"{tasks_data['window_done']} done, {tasks_data['window_dropped']} dropped",
        ]
    )
    if tasks_data["by_status"]:
        status_str = ", ".join(f"{k}={v}" for k, v in tasks_data["by_status"].items())
        lines.append(f"- By status: {status_str}")
    if tasks_data["by_owner"]:
        lines.extend(
            [
                "| Owner | Total | Created | Done | Dropped |",
                "| --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for own, row in tasks_data["by_owner"].items():
            lines.append(
                f"| {own} | {row['total']} | {row['created']} | {row['done']} | {row['dropped']} |"
            )

    fr = digest["friction"]
    lines.extend(["", f"## Friction ({fr['total']} in window)"])
    if fr["total"] == 0:
        lines.append("No friction entries in window.")
    else:
        kinds_str = ", ".join(f"{k}={v}" for k, v in fr["by_kind"].items())
        sources_str = ", ".join(f"{k}={v}" for k, v in list(fr["by_source"].items())[:8])
        lines.append(f"- By kind: {kinds_str}")
        lines.append(f"- By source: {sources_str}")
        if fr["clusters"]:
            lines.extend(["", "Top recurring clusters:"])
            for idx, cl in enumerate(fr["clusters"][:5], 1):
                srcs = ", ".join(cl["sources"][:4])
                lines.append(f"{idx}. **{cl['count']}x** `{cl['label']}` ({srcs}): {cl['sample']}")

    ev = digest["events"]
    lines.extend(["", f"## Relevant Events ({ev['total']} in window)"])
    ev_summary = ", ".join(f"{k}={v}" for k, v in ev["by_kind"].items())
    lines.append(f"- Counts: {ev_summary}")
    for item in ev["recent"][:5]:
        lines.append(
            f"- [{item.get('ts')}] `{item.get('kind')}` ({item.get('target') or '-'}): {item.get('summary')}"
        )

    sg = digest["shell_guard"]
    if sg["exists"] or sg["shims"] or sg["permanent"]:
        lines.extend(["", "## Shell Guard Denials & Shim Expiry"])
        if sg["shims"]:
            lines.extend(
                [
                    "| Shim Tag | Window | Total | Age (d) | Expiry Candidate |",
                    "| --- | ---: | ---: | ---: | --- |",
                ]
            )
            for s in sg["shims"]:
                age = str(s["age_days"]) if s.get("age_days") is not None else "-"
                flag = "YES (" + "; ".join(s["expiry_reasons"]) + ")" if s["expiry_candidate"] else "no"
                lines.append(
                    f"| `{s['tag']}` | {s['window_count']} | {s['total_count']} | {age} | {flag} |"
                )
        if sg["permanent"]:
            perm_str = ", ".join(f"`{k}`={v}" for k, v in sg["permanent"].items())
            lines.append(f"- Permanent guard denials in window: {perm_str}")
        else:
            lines.append("- Permanent guard denials in window: 0")
        if sg["expiry_candidates"]:
            tags = ", ".join(f"`{c['tag']}`" for c in sg["expiry_candidates"])
            lines.append(f"- Expiry candidates: {tags}")

    budgets = digest["budgets"]
    rules = budgets["rules"]
    smd = budgets["swarm_md"]
    lines.extend(["", "## Rule & Doc Byte Budgets"])
    r_status = "OVER BUDGET" if rules["over_budget"] else "OK"
    lines.append(
        f"- Always-applied rules: {rules['always_applied_bytes']:,} B / "
        f"{rules['budget_bytes']:,} B ({r_status})"
    )
    if rules["files"]:
        for rf in rules["files"]:
            if rf["always_apply"]:
                lines.append(f"  - `{rf['name']}`: {rf['bytes']:,} B")
    if smd["exists"]:
        s_status = "OVER BUDGET" if smd["over_budget"] else "OK"
        lines.append(
            f"- `SWARM.md` (`{smd['path']}`): {smd['bytes']:,} B / {smd['budget_bytes']:,} B ({s_status})"
        )
    else:
        lines.append(f"- `SWARM.md`: not found (budget {smd['budget_bytes']:,} B)")

    for sd in budgets["schedule_docs"]:
        budget_part = (
            f" / {sd['budget_bytes']:,} B ({'OVER BUDGET' if sd['over_budget'] else 'OK'})"
            if sd["budget_bytes"] is not None
            else ""
        )
        file_names = ", ".join(f["file"] for f in sd["files"]) or "(none)"
        lines.append(
            f"- Schedule `{sd['schedule_id']}` ({file_names}): {sd['total_bytes']:,} B{budget_part}"
        )

    return "\n".join(lines)


def format_watchdog_report(report: Mapping[str, Any]) -> str:
    """Format `inspect_wedged_workers()` output as plain-English text."""
    mode = "dry-run" if report.get("dry_run") else "alert"
    lines = [
        f"# Wedged-Worker Watchdog ({mode})",
        f"- Working worker panes inspected: {report.get('checked', 0)} | "
        f"Wedged: {len(report.get('wedged') or [])} | Alerts: {len(report.get('alerts') or [])}",
    ]
    if report.get("error"):
        lines.append(f"- Error: {report['error']}")
    panes = report.get("panes") or []
    if panes:
        lines.extend(
            [
                "",
                "| Pane | Worker | Owner | PID | CPU % | Status | Reason |",
                "| --- | --- | --- | ---: | ---: | --- | --- |",
            ]
        )
        for pane in panes:
            pid_str = str(pane["cpu_pid"]) if pane.get("cpu_pid") is not None else "-"
            cpu_str = f"{pane['cpu_pct']:.1f}" if pane.get("cpu_pct") is not None else "-"
            status_str = "WEDGED" if pane.get("wedged") else "working"
            lines.append(
                f"| {pane.get('pane_id')} | {pane.get('name') or '-'} | {pane.get('owner') or '-'} | "
                f"{pid_str} | {cpu_str} | {status_str} | {pane.get('wedge_reason') or '-'} |"
            )
    else:
        lines.append("No active working worker panes found.")
    return "\n".join(lines)


# --- CLI wiring -------------------------------------------------------------


def cmd_evolve(args: argparse.Namespace, *, root_dir: Optional[Union[Path, str]] = None) -> int:
    """Execute one `swarm evolve <subcommand>` invocation."""
    cmd = getattr(args, "evolve_command", None)
    if cmd == "digest":
        data = build_digest(
            days=args.days,
            owner=args.owner,
            root_dir=root_dir,
            db_file=args.db,
            log_dir=args.log_dir,
            rules_dir=args.rules_dir,
            swarm_md_path=args.swarm_md,
            config_path=args.config,
        )
        if args.json:
            print(json.dumps(data, indent=2))
        else:
            print(format_digest(data))
        return 0

    if cmd == "status":
        state_path = default_state_path(args.state, root_dir=root_dir)
        info = build_status(
            config_path=args.config,
            state_path=state_path,
            root_dir=root_dir,
        )
        if args.json:
            print(json.dumps(info, indent=2))
        else:
            print(format_status(info))
        return 0

    if cmd == "watchdog":
        state_path = default_state_path(args.state, root_dir=root_dir)
        effective_dry_run = bool(args.dry_run) or not bool(args.alert)
        if effective_dry_run:
            loaded = load_state(state_path)
            working_state = copy.deepcopy(loaded)
            report = inspect_wedged_workers(
                working_state,
                now_ts=time.time(),
                root_dir=root_dir,
                db_file=args.db,
                dry_run=True,
            )
        else:
            with _state_lock_context(state_path, root_dir=root_dir):
                working_state = load_state(state_path)
                prev_pane_ids = (
                    set(working_state["watchdog_panes"].keys())
                    if isinstance(working_state.get("watchdog_panes"), Mapping)
                    else set()
                )
                checked_ts = time.time()
                report = inspect_wedged_workers(
                    working_state,
                    now_ts=checked_ts,
                    root_dir=root_dir,
                    db_file=args.db,
                    dry_run=False,
                )
                next_pane_ids = (
                    set(working_state["watchdog_panes"].keys())
                    if isinstance(working_state.get("watchdog_panes"), Mapping)
                    else set()
                )
                merge_external_evolve_state(
                    working_state,
                    state_path,
                    pruned_panes=prev_pane_ids - next_pane_ids,
                    watchdog_checked_ts=checked_ts,
                )
                save_state(working_state, state_path)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(format_watchdog_report(report))
        return 0

    if cmd == "trigger":
        state_path = default_state_path(args.state, root_dir=root_dir)
        result = trigger_schedule(
            args.schedule_id,
            dry_run=bool(args.dry_run),
            config_path=args.config,
            state_path=state_path,
            root_dir=root_dir,
            db_file=args.db,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            prefix = "[dry-run] " if result["dry_run"] else ""
            print(f"{prefix}triggered {result['schedule_id']} -> {result['owner']}")
        return 0

    raise SwarmEvolveError(f"unknown evolve subcommand: {cmd!r}")


def add_evolve_subcommands(subparsers: argparse._SubParsersAction) -> None:
    """Attach `digest`, `status`, `watchdog`, and `trigger` subcommands to a subparser group."""
    p_digest = subparsers.add_parser(
        "digest",
        help="aggregate swarm.db tasks/friction/events, shell-guard shims, and rule/doc byte budgets",
    )
    p_digest.add_argument("--days", type=int, default=7, help="lookback window in days (default 7)")
    p_digest.add_argument("--owner", help="filter tasks, friction, events, and schedule docs by owner")
    p_digest.add_argument("--log-dir", help="directory holding optional manager-shell-guard.log")
    p_digest.add_argument("--rules-dir", help="directory holding rule files (*.md, *.mdc)")
    p_digest.add_argument("--swarm-md", help="explicit path to SWARM.md")
    p_digest.add_argument("--config", help="explicit path to self-evolve.json")
    p_digest.add_argument("--db", help="explicit path to swarm.db")
    p_digest.add_argument("--json", action="store_true", help="output digest as JSON")
    p_digest.set_defaults(run=cmd_evolve)

    p_status = subparsers.add_parser(
        "status", help="show self-evolve.json opt-in switch, schedule cadences, and watchdog state"
    )
    p_status.add_argument("--config", help="explicit path to self-evolve.json")
    p_status.add_argument("--state", help="explicit path to routine-state.json")
    p_status.add_argument("--json", action="store_true", help="output status as JSON")
    p_status.set_defaults(run=cmd_evolve)

    p_wd = subparsers.add_parser(
        "watchdog", help="run one wedged-worker inspection pass (read-only by default unless --alert)"
    )
    p_wd.add_argument(
        "--dry-run", action="store_true", help="read-only inspection (default when --alert is omitted)"
    )
    p_wd.add_argument(
        "--alert", action="store_true", help="send non-blocking alerts, write swarm.db events, and save state"
    )
    p_wd.add_argument("--state", help="explicit path to routine-state.json")
    p_wd.add_argument("--db", help="explicit path to swarm.db")
    p_wd.add_argument("--json", action="store_true", help="output watchdog report as JSON")
    p_wd.set_defaults(run=cmd_evolve)

    p_trig = subparsers.add_parser(
        "trigger", help="manually fire one configured schedule from self-evolve.json"
    )
    p_trig.add_argument("schedule_id", help="schedule ID from self-evolve.json")
    p_trig.add_argument("--dry-run", action="store_true", help="preview wake without sending or writing state")
    p_trig.add_argument("--config", help="explicit path to self-evolve.json")
    p_trig.add_argument("--state", help="explicit path to routine-state.json")
    p_trig.add_argument("--db", help="explicit path to swarm.db")
    p_trig.add_argument("--json", action="store_true", help="output trigger result as JSON")
    p_trig.set_defaults(run=cmd_evolve)


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "evolve",
        help="opt-in self-evolution: digest, status, wedged-worker watchdog, and schedule triggers",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ev_sub = p.add_subparsers(dest="evolve_command", metavar="<action>")
    ev_sub.required = True
    add_evolve_subcommands(ev_sub)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="swarm evolve", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="evolve_command", metavar="<action>")
    sub.required = True
    add_evolve_subcommands(sub)
    args = parser.parse_args(argv)
    try:
        return cmd_evolve(args)
    except SwarmEvolveError as error:
        print(f"swarm evolve: {error}", file=sys.stderr)
        return 2
