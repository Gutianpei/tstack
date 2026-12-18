"""The routine / unified daemon: keeps managers fresh, herdr updated, and SQLite databases healthy.

    swarm routine start|stop|status|logs     run the loop in the background (tmux or nohup)
    swarm daemon  start|stop|status|logs     alias for `swarm routine`
    swarm routine loop                       run the loop in the foreground
    swarm routine once [--dry-run]           one pass now; --dry-run prints what it would do
    swarm routine check                      each manager's state, context use and what is due
    swarm pilot-log show|add                 the daily pilot log, one row per day

Each pass (every `interval_seconds`, default 60s):
- Writes `daemon_heartbeat` and `daemon_pid` to `swarm.db` `kv_meta` (fail-open).
- Optional daily morning restart (off by default: `morning_restart: false`; set `"06:00"` to enable).
- Every `check_every_minutes` (default 10):
  - Checks manager context ceilings (`restart_at: 80`, `early_restart_at: 85`).
  - Probes `run`-kind GPU leases in `swarm.db` for dead local PIDs (read-only on locks; logs deduped `lease.stale`).
  - Scans active manager transcripts for `Authentication error` / `Model Blocked` outages.
  - Opt-in wedged-worker watchdog (active ONLY when `<data_dir>/self-evolve.json` is enabled; never auto-kills).
  - Sends due `scheduled_prompts` and runs the low-disk alert.
- Every 60 minutes:
  - Incrementally syncs `memory.db` (if present and `memory_sync` is enabled).
  - Runs `PRAGMA wal_checkpoint(TRUNCATE)` on `swarm.db` (and `memory.db` if present).
  - Checks opt-in `self-evolve.json` scheduled wakes (respecting first-boot baseline and `max_concurrent_workers`).
- Nightly (after `backup_time`, default `03:00`):
  - Runs `PRAGMA integrity_check` + atomic `sqlite3.Connection.backup()` + 7-day rotation
    (skips pruning and saves a `.corrupt.db` snapshot if integrity check fails).
- A due restart waits for idle + no question dialog + `quiet_minutes` of unchanged screen,
  except at or above `early_restart_at`, where a non-morning restart proceeds once idle across
  two watch passes >= 50 seconds apart with no question dialog open.
State: <data_dir>/routine-state.json. Log: <data_dir>/logs/routine.log.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import importlib
import io
import json
import os
import re
import socket
import sqlite3
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple, Union

from . import agent, background, config, herdr, managers, tasks
from .messaging import say
from .util import SwarmError, file_lock, now_stamp, today, write_atomic

MORNING = "the morning restart"
LABEL_SOURCE = "swarm"
CONTEXT_SOURCES = ("auto", "screen", "transcript")
EARLY_IDLE_SECONDS = 50.0
HOURLY_SECONDS = 3600.0
MAX_SEEN_ERRORS = 500

AUTH_ERROR_RE = re.compile(r"authentication\s+error", re.IGNORECASE)
MODEL_BLOCKED_RE = re.compile(r"model\s+blocked", re.IGNORECASE)
BACKUP_FILE_RE = re.compile(r"^swarm-\d{8}\.db$")


# --- settings, state, log ---------------------------------------------------------------


def settings(values: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return config.section("routine", values if values is not None else config.load())


def session_name(values: Optional[Dict[str, Any]] = None) -> str:
    return str(settings(values).get("session") or "tstack-routine")


def log_path() -> Path:
    return background.logs_dir() / "routine.log"


def state_path() -> Path:
    return config.data_dir() / "routine-state.json"


def backup_dir_path(values: Optional[Dict[str, Any]] = None) -> Path:
    cfg = values if values is not None else config.load(required=False)
    raw = str(settings(cfg).get("backup_dir") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return config.data_dir(cfg) / "backups" / "db"


def log(message: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}"
    print(line, flush=True)
    log_path().parent.mkdir(parents=True, exist_ok=True)
    with open(log_path(), "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def load_state() -> Dict[str, Any]:
    with contextlib.suppress(OSError, ValueError):
        found = json.loads(state_path().read_text(encoding="utf-8"))
        if isinstance(found, dict):
            return found
    return {}


def save_state(state: Dict[str, Any]) -> None:
    state_path().parent.mkdir(parents=True, exist_ok=True)
    write_atomic(state_path(), json.dumps(state, indent=1, sort_keys=True) + "\n")


def clock(text: str):
    return datetime.strptime(str(text).strip(), "%H:%M").time()


def morning_clock_value(routine: Mapping[str, Any]) -> str:
    """Return 'HH:MM' if morning_restart is enabled, else '' (False/None/'' all mean off)."""
    raw = routine.get("morning_restart")
    if raw is False or raw is None or raw == "":
        return ""
    if raw is True:
        return "06:00"
    return str(raw).strip()


def context_ceilings(values: Dict[str, Any]) -> Tuple[float, float]:
    """Return `(restart_at, early_restart_at)` thresholds from routine settings.

    Honors legacy `context_restart_percent` when `restart_at` is not explicitly set.
    """
    raw_routine = values.get("routine") if isinstance(values.get("routine"), dict) else {}
    routine = settings(values)
    if "restart_at" in raw_routine and raw_routine["restart_at"] is not None:
        restart_raw = raw_routine["restart_at"]
    elif "context_restart_percent" in raw_routine and raw_routine["context_restart_percent"] is not None:
        restart_raw = raw_routine["context_restart_percent"]
    else:
        restart_raw = routine.get("restart_at", 80)
    restart_at = float(restart_raw or 0)
    early_raw = routine.get("early_restart_at")
    early_at = float(early_raw) if early_raw is not None else 85.0
    if early_at > 0 and restart_at > 0 and early_at < restart_at:
        early_at = restart_at
    return restart_at, early_at


def manager_context_ceilings(name: str, values: Dict[str, Any]) -> Tuple[float, float]:
    """Return `(restart_at, early_restart_at)` for `name`, honoring `models.json` overrides when present."""
    models_mod = _import_optional("models")
    if models_mod is not None:
        with contextlib.suppress(Exception):
            override = models_mod.context_ceilings_for(values, name, root_dir=config.data_dir(values))
            if override is not None:
                return float(override[0]), float(override[1])
    return context_ceilings(values)


def manager_names(values: Dict[str, Any]) -> List[str]:
    """Every manager, the overall manager last, so closing messages reach its fresh session."""
    overall = str(config.section("swarm", values).get("overall") or "overall")
    return [name for name in tasks.owners(values) if name != overall] + [overall]


def overall_name(values: Dict[str, Any]) -> str:
    return str(config.section("swarm", values).get("overall") or "overall")


def _import_optional(name: str) -> Optional[Any]:
    try:
        return importlib.import_module(f"{__package__}.{name}")
    except ModuleNotFoundError as error:
        if error.name and error.name.endswith(f".{name}"):
            return None
        raise


# --- reading a manager: question dialog, context use, quiet time ------------------------


def question_open(found: Dict[str, Any], screen: str, values: Dict[str, Any]) -> bool:
    """True when the agent waits on an approval or question dialog (herdr blocked or screen regex)."""
    if found.get("agent_status") == "blocked":
        return True
    pattern = settings(values).get("question_regex")
    bottom = "\n".join(screen.splitlines()[-15:])
    return bool(pattern) and re.search(str(pattern), bottom) is not None


def transcript_slug(folder: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", folder)


def _session_name(path: Path) -> Optional[str]:
    """The `-n` name a Claude Code transcript records near its top, or None."""
    with contextlib.suppress(OSError):
        with open(path, errors="replace") as handle:
            for _, line in zip(range(40), handle):
                if '"agent-name"' in line or '"custom-title"' in line:
                    with contextlib.suppress(ValueError):
                        item = json.loads(line)
                        return str(item.get("agentName") or item.get("customTitle") or "") or None
    return None


def _last_usage(path: Path) -> Optional[int]:
    """Tokens in context at the last main-thread reply: input + cache read + cache creation."""
    with open(path, "rb") as handle:
        handle.seek(0, 2)
        size = handle.tell()
        handle.seek(max(0, size - 512 * 1024))
        lines = handle.read().decode("utf-8", errors="replace").splitlines()
    for line in reversed(lines):
        if '"usage"' not in line or '"assistant"' not in line:
            continue
        with contextlib.suppress(ValueError, AttributeError, TypeError):
            item = json.loads(line)
            if item.get("type") != "assistant" or item.get("isSidechain"):
                continue
            usage = item["message"]["usage"]
            return sum(int(usage.get(key) or 0) for key in
                       ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return None


def _find_manager_transcript(name: str, values: Dict[str, Any]) -> Optional[Path]:
    """Find the newest Claude Code transcript started with `-n <name>`, or None."""
    routine = settings(values)
    root = Path(str(routine.get("transcript_dir") or "~/.claude/projects")).expanduser()
    if not root.is_dir():
        return None
    folders: List[Path] = []
    with contextlib.suppress(SwarmError):
        cwd = managers.placeholders(name, managers.manager_entry(name, values), values)["CWD"]
        folders = [folder for folder in [root / transcript_slug(cwd)] if folder.is_dir()]
    folders = folders or [folder for folder in root.iterdir() if folder.is_dir()]
    recent = time.time() - 7 * 86400
    files = sorted((file for folder in folders for file in folder.glob("*.jsonl")
                    if file.stat().st_mtime >= recent), key=lambda file: file.stat().st_mtime, reverse=True)
    for file in files[:200]:
        if _session_name(file) == name:
            return file
    return None


def transcript_context(name: str, values: Dict[str, Any]) -> Optional[float]:
    """Context use from the newest Claude Code transcript started with `-n <name>`, or None."""
    window = float(settings(values).get("context_window_tokens") or 0)
    if window <= 0:
        return None
    file = _find_manager_transcript(name, values)
    if file is None:
        return None
    used = _last_usage(file)
    return None if used is None else round(100 * used / window, 1)


def context_percent(name: str, screen: str, values: Dict[str, Any]) -> Tuple[Optional[float], str]:
    """(percent of context in use, where it came from). The screen wins when it says; then the transcript."""
    source = str(settings(values).get("context_source") or "auto")
    if source in ("auto", "screen"):
        used = agent.context_used(screen, values)
        if used is not None or source == "screen":
            return used, "screen"
    with contextlib.suppress(OSError):
        return transcript_context(name, values), "transcript"
    return None, "transcript"


def observe_screen(state: Dict[str, Any], name: str, screen: str, now: float) -> float:
    """Record the screen's hash; return how many seconds it has been unchanged (0 when first seen)."""
    screens = state.setdefault("screens", {})
    digest = hashlib.sha1(screen.encode("utf-8", "replace")).hexdigest()
    seen = screens.get(name)
    if not seen or seen.get("hash") != digest:
        screens[name] = {"hash": digest, "since": now}
        return 0.0
    return now - float(seen.get("since") or now)


def observe_idle(state: Dict[str, Any], name: str, is_idle: bool, now: float) -> float:
    """Track how long `name` has stayed continuously idle across watch passes."""
    idle_map = state.setdefault("idle_since", {})
    if not is_idle:
        idle_map.pop(name, None)
        return 0.0
    since = idle_map.get(name)
    if since is None:
        idle_map[name] = now
        return 0.0
    return now - float(since)


# --- SQLite daemon maintenance: heartbeat, WAL checkpoint, nightly backup, probes -------


def write_heartbeat(
    *,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    pid: Optional[int] = None,
    ts: Optional[str] = None,
) -> Optional[Dict[str, str]]:
    """Write `daemon_heartbeat` and `daemon_pid` to `swarm.db` `kv_meta` fail-open."""
    db_mod = _import_optional("db")
    if db_mod is None:
        return None
    stamp = ts or now_stamp()
    proc_pid = str(os.getpid() if pid is None else int(pid))
    try:
        db_mod.set_kv_meta(
            {"daemon_heartbeat": stamp, "daemon_pid": proc_pid},
            root_dir=root_dir,
            db_file=db_file,
            ts=stamp,
        )
        return {"daemon_heartbeat": stamp, "daemon_pid": proc_pid}
    except Exception:
        return None


def wal_checkpoint_db(path: Path) -> Optional[Dict[str, int]]:
    """Run `PRAGMA wal_checkpoint(TRUNCATE)` on one SQLite file if present. Fail-open."""
    if not path.is_file():
        return None
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(str(path), timeout=5.0)
        conn.execute("PRAGMA busy_timeout=5000;")
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
        if not row:
            return None
        return {"busy": int(row[0]), "log": int(row[1]), "checkpointed": int(row[2])}
    except Exception:
        return None
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


def hourly_db_maintenance(
    *,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    memory_db_file: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Checkpoint `swarm.db` (and `memory.db` if present) hourly."""
    base = Path(root_dir).expanduser().absolute() if root_dir is not None else config.data_dir(config.load(required=False))
    swarm_path = Path(db_file).expanduser().absolute() if db_file is not None else base / "swarm.db"
    mem_path = Path(memory_db_file).expanduser().absolute() if memory_db_file is not None else base / "memory.db"
    return {
        "swarm_db": wal_checkpoint_db(swarm_path),
        "memory_db": wal_checkpoint_db(mem_path),
    }


def hourly_memory_sync(values: Dict[str, Any], *, db_file: Optional[Union[Path, str]] = None) -> Optional[Dict[str, Any]]:
    """Incrementally refresh `memory.db` hourly ONLY when it already exists on disk. Fail-open."""
    mem_mod = _import_optional("memory_db")
    if mem_mod is None:
        return None
    mem_cfg = config.section("memory", values)
    data_dir = config.data_dir(values)
    if db_file is not None:
        mem_path = Path(db_file).expanduser().absolute()
    else:
        db_override = str(mem_cfg.get("db_path") or "").strip()
        mem_path = Path(db_override).expanduser().absolute() if db_override else data_dir / "memory.db"
    if not mem_path.is_file():
        return None
    rules_dirs = [Path(str(r)).expanduser() for r in (mem_cfg.get("rules_dirs") or ["~/.claude/rules", "~/.cursor/rules"])]
    ws_cursor_rules = config.path("workspace", values) / ".cursor" / "rules"
    if ws_cursor_rules.is_dir() and ws_cursor_rules not in rules_dirs:
        rules_dirs.append(ws_cursor_rules)
    try:
        return mem_mod.sync(
            db_path=mem_path,
            memory_dir=config.path("memory_dir", values),
            data_dir=data_dir,
            rules_dirs=rules_dirs,
            claude_dir=Path(str(mem_cfg.get("claude_transcripts_dir") or "~/.claude/projects")).expanduser(),
            cursor_dir=Path(str(mem_cfg.get("cursor_transcripts_dir") or "~/.cursor/projects")).expanduser(),
        )
    except Exception:
        return None


def nightly_due(state: Mapping[str, Any], now: datetime, backup_time: str = "03:00") -> bool:
    """True once per calendar day at or after `backup_time`."""
    if now.time() < clock(backup_time or "03:00"):
        return False
    return state.get("last_nightly_date") != now.date().isoformat()


def prune_backups(backup_dir: Path, keep: int = 7) -> List[Path]:
    """Delete oldest `swarm-YYYYMMDD.db` backups beyond the newest `keep` files."""
    if keep < 0 or not backup_dir.is_dir():
        return []
    candidates = sorted(
        path for path in backup_dir.iterdir() if path.is_file() and BACKUP_FILE_RE.match(path.name)
    )
    if len(candidates) <= keep:
        return []
    removed: List[Path] = []
    for old in candidates[: len(candidates) - keep]:
        with contextlib.suppress(OSError):
            old.unlink()
            removed.append(old)
    return removed


def _atomic_copy_file(src: Path, dst: Path, tmp: Path) -> bool:
    """Copy raw bytes from `src` to `dst` via `tmp` + chmod 0644 + fsync + os.replace."""
    try:
        if tmp.exists():
            tmp.unlink()
        with src.open("rb") as rfh, tmp.open("wb") as wfh:
            while True:
                chunk = rfh.read(65536)
                if not chunk:
                    break
                wfh.write(chunk)
            wfh.flush()
            os.fsync(wfh.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, dst)
        return True
    except OSError:
        with contextlib.suppress(OSError):
            if tmp.exists():
                tmp.unlink()
        return False


def nightly_db_backup_and_verify(
    state: Dict[str, Any],
    now: datetime,
    *,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    backup_dir: Optional[Path] = None,
    keep: int = 7,
) -> Optional[Dict[str, Any]]:
    """Run nightly `PRAGMA integrity_check`, atomic `sqlite3.Connection.backup()`, and rotation.

    When `integrity_check` fails or raises a SQLite error, preserves a `.corrupt.db` copy
    (falling back to a raw atomic file copy if SQLite cannot open/backup the file), SKIPS
    pruning so existing good backups are never rotated out, records `last_nightly_date`,
    and returns an alert message so `overall` is notified.
    """
    base = Path(root_dir).expanduser().absolute() if root_dir is not None else config.data_dir(config.load(required=False))
    src_path = Path(db_file).expanduser().absolute() if db_file is not None else base / "swarm.db"
    if not src_path.is_file():
        return None
    dest_dir = backup_dir if backup_dir is not None else backup_dir_path()
    today_iso = now.date().isoformat()
    stamp_day = now.strftime("%Y%m%d")

    integrity = "unknown"
    integrity_ok = False
    backed_up = False
    pruned: List[str] = []
    target_path = dest_dir / f"swarm-{stamp_day}.db"

    src_conn: Optional[sqlite3.Connection] = None
    try:
        try:
            src_conn = sqlite3.connect(str(src_path), timeout=5.0)
            src_conn.execute("PRAGMA busy_timeout=5000;")
            rows = [str(r[0]) for r in src_conn.execute("PRAGMA integrity_check;").fetchall()]
            integrity = "ok" if rows == ["ok"] else "; ".join(rows)
            integrity_ok = rows == ["ok"]
        except Exception as exc:
            integrity = f"error: {exc}"
            integrity_ok = False
            if src_conn is not None:
                with contextlib.suppress(Exception):
                    src_conn.close()
                src_conn = None

        if not integrity_ok and src_conn is not None:
            db_mod = _import_optional("db")
            if db_mod is not None:
                with contextlib.suppress(Exception):
                    with src_conn:
                        db_mod.record_event(
                            src_conn,
                            "db.integrity_error",
                            f"integrity_check failed: {integrity[:200]}",
                            actor="routine",
                            target="swarm.db",
                            details={"integrity": integrity},
                        )

        dest_dir.mkdir(parents=True, exist_ok=True)
        if integrity_ok:
            target_path = dest_dir / f"swarm-{stamp_day}.db"
            tmp_path = dest_dir / f".swarm-{stamp_day}.db.tmp.{os.getpid()}"
        else:
            target_path = dest_dir / f"swarm-{stamp_day}.corrupt.db"
            tmp_path = dest_dir / f".swarm-{stamp_day}.corrupt.db.tmp.{os.getpid()}"

        if src_conn is not None:
            dst_conn: Optional[sqlite3.Connection] = None
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
                dst_conn = sqlite3.connect(str(tmp_path))
                src_conn.backup(dst_conn)
                dst_conn.close()
                dst_conn = None
                os.chmod(tmp_path, 0o644)
                with tmp_path.open("rb") as fh:
                    os.fsync(fh.fileno())
                os.replace(tmp_path, target_path)
                backed_up = True
            except Exception:
                if dst_conn is not None:
                    with contextlib.suppress(Exception):
                        dst_conn.close()
                with contextlib.suppress(OSError):
                    if tmp_path.exists():
                        tmp_path.unlink()

        if not backed_up and not integrity_ok:
            backed_up = _atomic_copy_file(src_path, target_path, tmp_path)

        if backed_up and integrity_ok:
            removed = prune_backups(dest_dir, keep=keep)
            pruned = [str(p) for p in removed]
    finally:
        if src_conn is not None:
            with contextlib.suppress(Exception):
                src_conn.close()

    alert = None if integrity_ok else f"swarm daemon: swarm.db integrity_check failed: {integrity}"
    state["last_nightly_date"] = today_iso
    state["last_integrity"] = integrity
    if backed_up:
        state["last_backup"] = str(target_path)
    return {
        "date": today_iso,
        "integrity": integrity,
        "integrity_ok": integrity_ok,
        "alert": alert,
        "backup_path": str(target_path) if backed_up else None,
        "pruned": pruned,
    }


def _pid_alive(pid: int) -> bool:
    """Return True if `pid` exists on the current host (PermissionError counts as alive)."""
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True


def _is_run_lease(lease: Mapping[str, Any]) -> bool:
    """True only for `swarm run` leases (`note` starts with 'run'), never `swarm reserve`."""
    note = str(lease.get("note") or "").strip()
    if not note:
        return False
    return note.split(None, 1)[0] == "run"


def probe_gpu_leases(
    state: Dict[str, Any],
    *,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    hostname: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Probe `run`-kind GPU leases in `swarm.db` for dead local PIDs and log deduped `lease.stale` events.

    `swarm reserve` stores the short-lived CLI PID, so only `run` leases are PID-probed.
    Never deletes kernel `flock` lock files or lease JSON files.
    """
    db_mod = _import_optional("db")
    if db_mod is None:
        return []
    try:
        leases = db_mod.query_gpu_leases(root_dir, db_file=db_file)
    except Exception:
        return []

    local_host = hostname or socket.gethostname()
    current_stale: Dict[str, Dict[str, Any]] = {}
    for lease in leases:
        if not _is_run_lease(lease):
            continue
        lease_host = lease.get("host")
        if lease_host and str(lease_host) != local_host:
            continue
        pid = lease.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            continue
        if not _pid_alive(pid):
            key = f"{lease['gpu_id']}:{pid}:{lease.get('task_id') or ''}"
            current_stale[key] = lease

    reported = set(state.get("reported_stale_leases") or [])
    new_stale = [lease for key, lease in current_stale.items() if key not in reported]
    state["reported_stale_leases"] = sorted(current_stale.keys())

    if not new_stale:
        return []

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = db_mod.connect(root_dir, db_file=db_file)
        with conn:
            for lease in new_stale:
                gpu_id = int(lease["gpu_id"])
                pid = int(lease["pid"])
                task_id = lease.get("task_id")
                owner = lease.get("owner")
                summary = (
                    f"GPU {gpu_id} lease PID {pid} is dead "
                    f"(task={task_id or '-'}, owner={owner or '-'})"
                )
                db_mod.record_event(
                    conn,
                    "lease.stale",
                    summary,
                    actor="routine",
                    target=str(task_id or f"gpu-{gpu_id}"),
                    details={
                        "gpu_id": gpu_id,
                        "pid": pid,
                        "host": lease.get("host") or local_host,
                        "task_id": task_id,
                        "owner": owner,
                    },
                )
    except Exception:
        pass
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
    return new_stale


def classify_transcript_error(error_text: str) -> Optional[str]:
    """Classify a transcript error string into `authentication_error`, `model_blocked`, or None."""
    if not error_text:
        return None
    if AUTH_ERROR_RE.search(error_text):
        return "authentication_error"
    if MODEL_BLOCKED_RE.search(error_text):
        return "model_blocked"
    return None


def latest_transcript_error(path: Path) -> Optional[str]:
    """Inspect the tail of a Claude Code or Cursor JSONL transcript for an auth/blocked error."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 256 * 1024))
            lines = handle.read().decode("utf-8", errors="replace").split("\n")
    except OSError:
        return None
    for raw in reversed(lines):
        line = raw.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        etype = entry.get("type")
        if etype == "turn_ended":
            err = str(entry.get("error") or "").strip()
            return err or None
        if etype in ("result", "system", "assistant"):
            if entry.get("is_error") or entry.get("error"):
                err = str(entry.get("error") or entry.get("result") or "").strip()
                if err:
                    return err
            # Latest non-error assistant/result turn clears prior errors.
            if etype in ("result", "assistant"):
                return None
    return None


def check_manager_transcripts(
    state: Dict[str, Any],
    values: Dict[str, Any],
    *,
    live_names: Optional[List[str]] = None,
    transcript_finder: Optional[Any] = None,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    alert_fn: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Inspect active managers' transcripts for `Authentication error` / `Model Blocked` outages."""
    names = live_names if live_names is not None else manager_names(values)
    find_fn = transcript_finder or (lambda n: _find_manager_transcript(n, values))

    current_hits: List[Dict[str, Any]] = []
    for name in names:
        try:
            tpath = find_fn(name)
            if tpath is None or not Path(tpath).is_file():
                continue
            err_text = latest_transcript_error(Path(tpath))
            if not err_text:
                continue
            kind = classify_transcript_error(err_text)
            if not kind:
                continue
            current_hits.append({
                "manager": name,
                "transcript": str(tpath),
                "kind": kind,
                "error": err_text,
            })
        except Exception:
            continue

    seen_list: List[str] = list(state.get("seen_transcript_errors") or [])
    seen_set = set(seen_list)
    new_events: List[Dict[str, Any]] = []
    for hit in current_hits:
        dedupe_key = f"{hit['transcript']}|{hit['kind']}|{hit['error'][:160]}"
        if dedupe_key in seen_set:
            continue
        seen_set.add(dedupe_key)
        seen_list.append(dedupe_key)
        new_events.append(hit)

    if len(seen_list) > MAX_SEEN_ERRORS:
        seen_list = seen_list[-MAX_SEEN_ERRORS:]
    state["seen_transcript_errors"] = seen_list

    if new_events:
        db_mod = _import_optional("db")
        if db_mod is not None:
            conn: Optional[sqlite3.Connection] = None
            try:
                conn = db_mod.connect(root_dir, db_file=db_file)
                with conn:
                    for hit in new_events:
                        db_mod.record_event(
                            conn,
                            "agent.transcript_error",
                            f"{hit['manager']}: {hit['kind']} ({hit['error'][:160]})",
                            actor="routine",
                            target=hit["manager"],
                            details={
                                "transcript": hit["transcript"],
                                "kind": hit["kind"],
                                "error": hit["error"],
                            },
                        )
            except Exception:
                pass
            finally:
                if conn is not None:
                    with contextlib.suppress(Exception):
                        conn.close()

    active_outages: Dict[str, str] = dict(state.get("active_outages") or {})
    by_kind: Dict[str, List[Dict[str, Any]]] = {}
    for hit in current_hits:
        by_kind.setdefault(hit["kind"], []).append(hit)

    for existing_kind in list(active_outages):
        if existing_kind not in by_kind:
            active_outages.pop(existing_kind, None)

    for kind, hits in sorted(by_kind.items()):
        if kind in active_outages:
            continue
        active_outages[kind] = now_stamp()
        label = "Authentication error" if kind == "authentication_error" else "Model Blocked"
        affected = ", ".join(sorted({h["manager"] for h in hits}))
        sample = hits[0]["error"][:180]
        msg = f"swarm daemon: {label} in active manager transcript(s) ({affected}): {sample}"
        if alert_fn is not None:
            alert_fn(msg)
        else:
            tell(overall_name(values), msg, values, False)

    state["active_outages"] = active_outages
    return new_events


# --- one pass ---------------------------------------------------------------------------


def missing(name: str, found: Optional[Dict[str, Any]], values: Dict[str, Any]) -> Optional[str]:
    try:
        node = managers.manager_entry(name, values).get("node") or name
    except SwarmError as error:
        return str(error)
    folder = config.path("memory_dir", values) / "nodes" / str(node)
    if not folder.is_dir():
        return f"no memory node {folder}"
    if found is None:
        return "no herdr agent"
    return None


def run_restart(name: str) -> str:
    """managers.cmd_restart, with its printed lines folded into one result line."""
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            managers.cmd_restart(argparse.Namespace(agent=name, handoff_written=False))
    except SwarmError as error:
        return f"{name}: not restarted ({error})"
    except Exception as error:
        return f"{name}: restart failed ({error!r})"
    return out.getvalue().strip().splitlines()[-1] if out.getvalue().strip() else f"{name}: restarted"


def tell(name: str, message: str, values: Dict[str, Any], dry_run: bool) -> None:
    if dry_run:
        print(f"  would tell {name}: {message}")
        return
    try:
        if not say(name, message, wait_minutes=float(settings(values).get("say_wait_minutes") or 10)):
            log(f"{name} stayed busy; not sent: {message}")
    except SwarmError as error:
        log(f"could not reach {name}: {error}")


def one_pass(state: Dict[str, Any], dry_run: bool = False, force_morning: bool = False,
             force_check: bool = False, force_hourly: bool = False,
             *, now: Optional[datetime] = None, now_ts: Optional[float] = None) -> List[str]:
    """Run one pass of the routine/daemon on `state` (saved by the caller). Returns log lines."""
    values = config.load()
    routine = settings(values)
    names = manager_names(values)
    now_dt = now if now is not None else datetime.now()
    stamp = time.time() if now_ts is None else float(now_ts)
    out: List[str] = []
    say_line = (lambda text: print("  " + text)) if dry_run else out.append

    evolve_mod = _import_optional("evolve")
    evolve_active = bool(
        evolve_mod is not None and evolve_mod.is_active(root_dir=config.data_dir(values))
    )
    pruned_panes: Set[str] = set()
    watchdog_checked_ts: Optional[float] = None

    if not dry_run and routine.get("db_maintenance", True):
        write_heartbeat(root_dir=config.data_dir(values))

    live = {str(item.get("name")): item for item in herdr.agents() if item.get("name")}
    screens = {name: herdr.screen(name) if name in live else "" for name in names}
    quiet = {name: observe_screen(state, name, screens[name], stamp) for name in names if name in live}
    idle_durations = {
        name: observe_idle(state, name, agent.is_idle(live[name].get("agent_status"), values), stamp)
        for name in names if name in live
    }

    # Which restarts become due.
    due: Dict[str, str] = state.setdefault("due", {})
    morning_at = morning_clock_value(routine)
    if morning_at and "morning" not in state and now_dt.time() >= clock(morning_at):
        state["morning"] = today()
    morning_due = force_morning or (
        bool(morning_at) and now_dt.time() >= clock(morning_at) and state.get("morning") != today()
    )
    check_due = force_check or stamp - float(state.get("last_check") or 0) >= float(routine.get("check_every_minutes") or 10) * 60
    hourly_due = force_hourly or stamp - float(state.get("last_hourly") or 0) >= HOURLY_SECONDS
    skipped = {name: why for name in names if (why := missing(name, live.get(name), values))}

    if morning_due:
        state["morning"] = today()
        state["morning_results"] = []
        for name in names:
            if name not in skipped:
                due[name] = MORNING
        if skipped:
            say_line("morning restart skips: " + "; ".join(f"{n} ({w})" for n, w in skipped.items()))

    if check_due:
        state["last_check"] = stamp
        for name in names:
            mgr_restart_at, _ = manager_context_ceilings(name, values)
            if name in skipped or mgr_restart_at <= 0:
                continue
            used, source = context_percent(name, screens[name], values)
            if used is not None and used >= mgr_restart_at:
                due.setdefault(name, f"context {used:g}% (from {source}) is at least {mgr_restart_at:g}%")

        if routine.get("db_maintenance", True):
            if dry_run:
                say_line("db maintenance: would probe run-kind GPU leases and active manager transcripts")
            else:
                try:
                    stale = probe_gpu_leases(state, root_dir=config.data_dir(values))
                    for item in stale:
                        out.append(f"stale GPU lease detected: GPU {item['gpu_id']} pid {item['pid']}")
                except Exception as error:
                    out.append(f"gpu lease probe failed: {error!r}")
                try:
                    hits = check_manager_transcripts(
                        state, values, live_names=[n for n in names if n in live],
                        root_dir=config.data_dir(values),
                    )
                    for hit in hits:
                        out.append(f"transcript error on {hit['manager']} ({hit['kind']})")
                except Exception as error:
                    out.append(f"transcript monitor failed: {error!r}")

        if evolve_active and evolve_mod is not None:
            if dry_run:
                say_line("self-evolve: would run wedged-worker watchdog")
            else:
                try:
                    evolve_mod.merge_external_evolve_state(state, state_path())
                    prev_panes = (
                        set(state["watchdog_panes"].keys())
                        if isinstance(state.get("watchdog_panes"), Mapping)
                        else set()
                    )
                    wd_alerts = evolve_mod.check_wedged_workers(
                        state,
                        now_ts=stamp,
                        root_dir=config.data_dir(values),
                        values=values,
                    )
                    next_panes = (
                        set(state["watchdog_panes"].keys())
                        if isinstance(state.get("watchdog_panes"), Mapping)
                        else set()
                    )
                    pruned_panes = prev_panes - next_panes
                    watchdog_checked_ts = stamp
                    for alert in wd_alerts:
                        out.append(
                            f"wedged worker {alert['worker']} ({alert['pane_id']}) -> "
                            f"{alert['owner']}: {alert['reason']}"
                        )
                except Exception as error:
                    out.append(f"wedged-worker watchdog failed: {error!r}")

    for name in [name for name in due if name not in names]:
        say_line(f"{name}: no longer a manager; dropped its pending restart ({due.pop(name)})")

    # Restart each due manager that is quiet (or qualifies for early restart); others wait.
    quiet_seconds = float(routine.get("quiet_minutes") or 0) * 60
    waiting = state.setdefault("postponed", {})
    for name in names:
        if name not in due:
            continue
        reason, found = due[name], live.get(name)
        if found is None:
            say_line(f"{name}: not running, restart skipped ({reason})")
            due.pop(name)
            continue
        others_first = name == overall_name(values) and reason == MORNING and any(
            why == MORNING for other, why in due.items() if other != name)
        idle = agent.is_idle(found.get("agent_status"), values)
        has_question = question_open(found, screens[name], values)

        early_ok = False
        _, mgr_early_at = manager_context_ceilings(name, values)
        if (
            not others_first
            and reason != MORNING
            and mgr_early_at > 0
            and idle
            and not has_question
            and idle_durations.get(name, 0.0) >= EARLY_IDLE_SECONDS
        ):
            fresh_used, _ = context_percent(name, screens[name], values)
            if fresh_used is not None and fresh_used >= mgr_early_at:
                early_ok = True

        if others_first:
            kind, hold = "order", "waits for the other managers' morning restarts"
        elif has_question:
            kind, hold = "question", "a question dialog is open"
        elif not idle:
            kind, hold = "busy", f"busy ({found.get('agent_status')})"
        elif not early_ok and quiet.get(name, 0) < quiet_seconds:
            kind, hold = "quiet", (f"screen changed {quiet.get(name, 0) / 60:.0f} min ago; "
                                   f"needs {quiet_seconds / 60:g} min quiet")
        else:
            kind, hold = "", ""
        if hold:
            if dry_run:
                print(f"  {name}: restart due ({reason}), waiting: {hold}")
            elif waiting.get(name) != kind:
                out.append(f"{name}: restart due ({reason}), waiting: {hold}")
                waiting[name] = kind
            continue
        if dry_run:
            extra = " [early restart]" if early_ok else ""
            print(f"  {name}: WOULD RESTART now ({reason}){extra}")
            if reason == MORNING:
                state.setdefault("morning_results", []).append(f"{name}: would restart")
            due.pop(name)
            continue
        result = run_restart(name)
        out.append(f"{result} [{reason}]")
        if reason == MORNING:
            state.setdefault("morning_results", []).append(result)
        due.pop(name)
        waiting.pop(name, None)
        state.get("screens", {}).pop(name, None)
        state.get("idle_since", {}).pop(name, None)

    if state.get("morning_results") is not None and not any(why == MORNING for why in due.values()):
        results = state.pop("morning_results")
        if results or morning_due:
            message = "swarm routine: morning restarts done (" + ("; ".join(results) or "none") + ")."
            if routine.get("pilot_log", False):
                message += (f" Add today's row to {pilot_path()}: swarm pilot-log add --transfers N "
                            "--status-turns X/Y --surprises N --questions 'N (M unneeded)' --time '...' --notes '...'")
            tell(overall_name(values), message, values, dry_run)

    if check_due:
        for step in (scheduled_prompts, disk_alert):
            try:
                step(state, values, now_dt, dry_run, say_line)
            except Exception as error:
                say_line(f"{step.__name__} failed: {error!r}")

    if hourly_due:
        state["last_hourly"] = stamp
        if routine.get("memory_sync", True):
            if dry_run:
                say_line("hourly: would incrementally sync memory.db if present")
            else:
                try:
                    msum = hourly_memory_sync(values)
                    if msum and (int(msum.get("changed") or 0) > 0 or msum.get("errors")):
                        out.append(
                            f"memory-sync: docs +{msum['docs_added']}/~{msum['docs_updated']}, "
                            f"chats +{msum['conversations_added']}/~{msum['conversations_updated']}"
                        )
                except Exception as error:
                    out.append(f"memory-sync failed: {error!r}")
        if routine.get("db_maintenance", True):
            if dry_run:
                say_line("hourly: would run PRAGMA wal_checkpoint(TRUNCATE) on swarm.db and memory.db")
            else:
                try:
                    hourly_db_maintenance(root_dir=config.data_dir(values))
                except Exception as error:
                    out.append(f"hourly db checkpoint failed: {error!r}")
        if evolve_active and evolve_mod is not None:
            if dry_run:
                say_line("hourly: would check self-evolve.json scheduled wakes")
            else:
                try:
                    evolve_mod.merge_external_evolve_state(state, state_path())
                    wakes = evolve_mod.check_self_evolve_schedules(
                        state,
                        now=now_dt if now_dt.tzinfo is not None else now_dt.astimezone(),
                        root_dir=config.data_dir(values),
                    )
                    for wake in wakes:
                        out.append(f"self-evolve wake {wake['schedule_id']} -> {wake['owner']}")
                except Exception as error:
                    out.append(f"self-evolve schedule check failed: {error!r}")
        models_mod = _import_optional("models")
        if models_mod is not None:
            discover_cmd = []
            with contextlib.suppress(Exception):
                discover_cmd = models_mod.resolve_discover_cmd(values, root_dir=config.data_dir(values))
            if discover_cmd:
                if dry_run:
                    say_line("hourly: would run daily model discovery if not checked today")
                else:
                    try:
                        mres = models_mod.check_daily_models(
                            values,
                            root_dir=config.data_dir(values),
                            now=now_dt if now_dt.tzinfo is not None else now_dt.astimezone(),
                        )
                        if mres is not None:
                            if mres.get("baseline_seeded"):
                                out.append(
                                    f"models check: seeded baseline ({mres.get('total_families', 0)} families)"
                                )
                            else:
                                out.append(
                                    f"models check: {mres.get('total_families', 0)} families "
                                    f"(+{len(mres.get('new_families') or [])} new, "
                                    f"-{len(mres.get('removed_families') or [])} removed)"
                                )
                    except Exception as error:
                        out.append(f"daily model discovery failed: {error!r}")

    if routine.get("db_maintenance", True):
        btime = str(routine.get("backup_time") or "03:00")
        bkeep = int(routine.get("backup_keep") or 7)
        if nightly_due(state, now_dt, backup_time=btime):
            if dry_run:
                say_line(f"nightly: would verify swarm.db integrity and back up (keep {bkeep})")
            else:
                try:
                    bres = nightly_db_backup_and_verify(
                        state, now_dt, root_dir=config.data_dir(values),
                        backup_dir=backup_dir_path(values), keep=bkeep,
                    )
                    if bres is not None:
                        out.append(
                            f"nightly db check={bres['integrity']}, backup={bres['backup_path'] or 'none'}, "
                            f"pruned={len(bres['pruned'])}"
                        )
                        if not bres["integrity_ok"]:
                            tell(
                                overall_name(values),
                                bres.get("alert") or f"swarm daemon: swarm.db integrity_check failed: {bres['integrity']}",
                                values,
                                False,
                            )
                except Exception as error:
                    out.append(f"nightly db backup failed: {error!r}")

    if dry_run:
        owner = config.section("slack", values).get("notices") == "routine"
        slack_line = "posted by the routine" if owner else "left to the bridge (slack.notices)"
        print(f"  notices: herdr pop-ups and labels {'on' if routine.get('herdr_notices', True) else 'off'}; "
              f"Slack notices {slack_line}")
    else:
        notices(state, values, out)
        if evolve_mod is not None:
            with contextlib.suppress(Exception):
                evolve_mod.merge_external_evolve_state(
                    state,
                    state_path(),
                    pruned_panes=pruned_panes,
                    watchdog_checked_ts=watchdog_checked_ts,
                )
    state["last_pass"] = now_dt.isoformat(timespec="seconds")
    return out


# --- scheduled prompts, disk alert, herdr notices ---------------------------------------


def scheduled_due(item: Dict[str, Any], last: Optional[str], now: datetime) -> bool:
    start = date.fromisoformat(str(item.get("start_date") or now.date().isoformat()))
    every = max(int(item.get("every_days") or 1), 1)
    day = now.date()
    if day < start or (day - start).days % every or now.time() < clock(item.get("after") or "00:00"):
        return False
    return last != day.isoformat()


def scheduled_prompts(state: Dict[str, Any], values: Dict[str, Any], now: datetime, dry_run: bool, note) -> None:
    sent = state.setdefault("scheduled", {})
    for index, item in enumerate(settings(values).get("scheduled_prompts") or []):
        try:
            key = "|".join(str(item.get(k, "")) for k in ("agent", "start_date", "every_days", "after", "message"))
            if not scheduled_due(item, sent.get(key), now):
                continue
            target, message = str(item["agent"]), str(item["message"])
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            note(f"scheduled prompt {index + 1} is malformed, skipped: {error!r}")
            continue
        if dry_run:
            print(f"  scheduled prompt {index + 1} due: would tell {target}: {message}")
            continue
        sent[key] = now.date().isoformat()
        tell(target, message, values, False)
        note(f"{target}: scheduled prompt {index + 1} sent")


def disk_status(values: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    server = _import_optional("server")
    if server is None:
        return None
    function = getattr(server, "disk_status", None)
    return list(function(values) or []) if callable(function) else None


def low_disk(entry: Any) -> Optional[str]:
    if not isinstance(entry, dict):
        return None
    status = str(entry.get("status") or "").lower()
    if not (entry.get("ok") is False or entry.get("low") or entry.get("warn") or status in ("low", "warn", "warning", "alert")):
        return None
    if entry.get("message"):
        return str(entry["message"])
    free = entry.get("free_gb")
    if free is None and entry.get("free_bytes") is not None:
        free = float(entry["free_bytes"]) / 1e9
    line = f"{entry.get('path', '?')}: {float(free):.0f} GB free" if free is not None else str(entry.get("path", "?"))
    return line + (f" (line {entry['min_free_gb']} GB)" if entry.get("min_free_gb") is not None else "")


def disk_alert(state: Dict[str, Any], values: Dict[str, Any], now: datetime, dry_run: bool, note) -> None:
    alert = settings(values).get("disk_alert") or {}
    if not alert or not alert.get("enabled", True):
        return
    entries = disk_status(values)
    if entries is None:
        if dry_run:
            print("  disk alert: no server module with disk_status; skipped")
        return
    problems = [problem for problem in map(low_disk, entries) if problem]
    if dry_run:
        print(f"  disk alert: {'; '.join(problems) if problems else 'all paths above their line'}")
        return
    every = float(alert.get("every_hours") or 24) * 3600
    if not problems or time.time() - float(state.get("disk_alert_at") or 0) < every:
        return
    state["disk_alert_at"] = time.time()
    target = str(alert.get("agent") or overall_name(values))
    message = "swarm routine: low disk: " + "; ".join(problems) + ". Free some space (swarm disk for details)."
    herdr.notify("Low disk", "; ".join(problems)[:120], "request")
    tell(target, message, values, False)
    note(f"disk alert sent to {target}: {'; '.join(problems)}")


ACTIVE_ORDER = ("waiting-on-you", "running", "open")
COUNT_WORDS = {"waiting-on-you": "waiting", "running": "running", "open": "open"}


def sidebar_labels(loaded: List[tasks.Task]) -> Tuple[Dict[str, str], Dict[str, str]]:
    by_owner: Dict[str, List[tasks.Task]] = {}
    for task in loaded:
        if task.status in ACTIVE_ORDER:
            by_owner.setdefault(str(task.meta.get("owner")), []).append(task)
    lines, counts = {}, {}
    for owner, items in by_owner.items():
        items.sort(key=lambda task: (ACTIVE_ORDER.index(task.status), task.meta.get("updated", "")))
        more = f" +{len(items) - 1}" if len(items) > 1 else ""
        lines[owner] = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", items[0].id)[:30] + more
        counts[owner] = " · ".join(f"{sum(t.status == s for t in items)} {COUNT_WORDS[s]}"
                                   for s in ACTIVE_ORDER if any(t.status == s for t in items))
    return lines, counts


def notices(state: Dict[str, Any], values: Dict[str, Any], out: List[str]) -> None:
    errors = state.setdefault("notice_errors", {})
    steps = []
    if settings(values).get("herdr_notices", True):
        steps += [("pop-ups", tasks.popups), ("labels", lambda: label_sidebar(state, values))]
    slack_settings = config.section("slack", values)
    if slack_settings.get("notices") == "routine" and slack_settings.get("channel"):
        steps.append(("slack notices", lambda: slack_notices(str(slack_settings["channel"]))))
    for step, action in steps:
        try:
            action()
            errors.pop(step, None)
        except Exception as error:
            if errors.get(step) != repr(error):
                out.append(f"{step} failed, trying again next pass: {error!r}")
            errors[step] = repr(error)


def slack_notices(channel: str) -> int:
    slack = importlib.import_module(f"{__package__}.slack")
    return slack.post_notices(slack.transport(), channel)


def label_sidebar(state: Dict[str, Any], values: Dict[str, Any]) -> int:
    lines, counts = sidebar_labels(tasks.load_tasks())
    known_owners = set(tasks.owners(values))
    wanted: List[Tuple[str, str, str, str]] = []
    for item in herdr.agents():
        if item.get("name") in known_owners and item.get("pane_id"):
            wanted.append(("pane", str(item["pane_id"]), "task", lines.get(str(item["name"]), "")))
    for item in herdr.call("workspace", "list").get("workspaces") or []:
        if item.get("label") in known_owners:
            wanted.append(("workspace", str(item["workspace_id"]), "tasks", counts.get(str(item["label"]), "")))
    shown = state.setdefault("labels", {})
    written = 0
    for kind, target, token, value in wanted:
        key = f"{kind}:{target}:{token}"
        if shown.get(key) == value:
            continue
        change = ["--token", f"{token}={value}"] if value else ["--clear-token", token]
        extra = ["--agent", agent.kind(values)] if kind == "pane" else []
        herdr.call(kind, "report-metadata", target, "--source", LABEL_SOURCE, *extra, *change)
        shown[key] = value
        written += 1
    return written


# --- the loop and commands --------------------------------------------------------------


def loop() -> None:
    with background.single_instance("routine"):
        log(f"routine/daemon loop started (pid {os.getpid()})")
        while True:
            interval = 60.0
            try:
                interval = float(settings().get("interval_seconds") or 60)
                with file_lock(background.logs_dir() / ".routine-state.lock"):
                    state = load_state()
                    lines = one_pass(state)
                    save_state(state)
                for line in lines:
                    log(line)
            except Exception as error:
                log(f"pass failed, trying again next pass: {error!r}")
            time.sleep(max(interval, 5))


def cmd_routine(args: argparse.Namespace) -> int:
    values = config.load()
    name = session_name(values)
    if args.action == "start":
        print(background.start(name, str(settings(values).get("backend") or "auto"), "routine", "loop"))
        print(f"Log: {log_path()}")
    elif args.action == "stop":
        print(background.stop(name))
    elif args.action == "status":
        found = background.find_running(name)
        print(f"routine/daemon: {'running, ' + found.where(name) if found else 'stopped'}")
        state = load_state()
        hb = None
        db_mod = _import_optional("db")
        if db_mod is not None:
            with contextlib.suppress(Exception):
                hb = db_mod.query_kv_meta("daemon_heartbeat", root_dir=config.data_dir(values))
        print(f"heartbeat: {hb or 'never'}; last pass: {state.get('last_pass') or 'never'}")
        print(f"morning restart: {morning_clock_value(settings(values)) or 'off'} "
              f"(last: {state.get('morning') or 'never'}); pending restarts: "
              f"{', '.join(f'{k} ({v})' for k, v in (state.get('due') or {}).items()) or 'none'}")
        print(f"nightly db: {state.get('last_nightly_date') or 'never'} "
              f"(integrity={state.get('last_integrity') or 'unknown'}, "
              f"stale leases={len(state.get('reported_stale_leases') or [])}, "
              f"outages={', '.join(sorted((state.get('active_outages') or {}).keys())) or 'none'})")
        evolve_mod = _import_optional("evolve")
        if evolve_mod is not None:
            with contextlib.suppress(Exception):
                ev_st = evolve_mod.build_status(
                    state_path=state_path(),
                    root_dir=config.data_dir(values),
                )
                eff = "enabled" if ev_st["effective_enabled"] else "disabled (opt-in)"
                wd = ev_st["watchdog"]
                print(
                    f"self-evolve: {eff} "
                    f"({len(ev_st['schedules'])} schedule(s), {wd['wedged_count']} wedged worker(s))"
                )
        models_mod = _import_optional("models")
        if models_mod is not None:
            with contextlib.suppress(Exception):
                last_mcheck = models_mod.last_check_date(root_dir=config.data_dir(values))
                if last_mcheck:
                    print(f"Last model check: {last_mcheck}")
        background.tail(log_path(), 10)
    elif args.action == "logs":
        return background.tail(log_path(), args.lines, args.follow)
    elif args.action == "loop":
        loop()
    elif args.action == "check":
        return cmd_check(values)
    elif args.action == "once":
        with file_lock(background.logs_dir() / ".routine-state.lock"):
            state = load_state()
            work = copy.deepcopy(state) if args.dry_run else state
            if args.dry_run:
                print(f"Dry run of one routine pass at {datetime.now():%H:%M} (nothing sent, state not saved):")
            lines = one_pass(work, args.dry_run, args.morning, True, force_hourly=args.hourly)
            if not args.dry_run:
                save_state(state)
        for line in lines:
            log(line)
    return 0


def cmd_check(values: Dict[str, Any]) -> int:
    """Read-only: each manager's herdr state, context use, question dialog, quiet time, pending restart."""
    routine = settings(values)
    restart_at, early_at = context_ceilings(values)
    problems = validate(values)
    for problem in problems:
        print(f"problem: {problem}")
    state = load_state()
    live = {str(item.get("name")): item for item in herdr.agents() if item.get("name")}
    print(f"{'manager':<14} {'status':<9} {'context':<18} {'quiet':<8} note")
    for name in manager_names(values):
        found = live.get(name)
        why = missing(name, found, values)
        if found is None:
            print(f"{name:<14} {'-':<9} {'-':<18} {'-':<8} {why}")
            continue
        screen = herdr.screen(name)
        used, source = context_percent(name, screen, values)
        seen = (state.get("screens") or {}).get(name) or {}
        same = seen.get("hash") == hashlib.sha1(screen.encode("utf-8", "replace")).hexdigest()
        quiet = f"{(time.time() - float(seen['since'])) / 60:.0f}m" if same and seen.get("since") else "0m"
        notes = [why] if why else []
        if question_open(found, screen, values):
            notes.append("question dialog open")
        mgr_restart_at, _ = manager_context_ceilings(name, values)
        if used is not None and mgr_restart_at > 0 and used >= mgr_restart_at:
            notes.append("context over restart_at")
        if name in (state.get("due") or {}):
            notes.append(f"restart pending: {state['due'][name]}")
        context = f"{used:g}% ({source})" if used is not None else f"unknown ({source})"
        print(f"{name:<14} {str(found.get('agent_status')):<9} {context:<18} {quiet:<8} {'; '.join(notes)}")
    print(f"morning restart: {morning_clock_value(routine) or 'off'}, ceilings: "
          f"restart_at={restart_at:g}% early_restart_at={early_at:g}%, quiet {routine.get('quiet_minutes')} min")
    return 1 if problems else 0


def validate(values: Dict[str, Any]) -> List[str]:
    routine = settings(values)
    problems = []
    morning_raw = routine.get("morning_restart")
    if isinstance(morning_raw, str) and morning_raw.strip():
        try:
            clock(morning_raw)
        except ValueError:
            problems.append("routine.morning_restart must be false, empty, or HH:MM")
    elif morning_raw is not None and not isinstance(morning_raw, (bool, str)):
        problems.append("routine.morning_restart must be false, empty, or HH:MM")
    if routine.get("backup_time"):
        try:
            clock(str(routine["backup_time"]))
        except ValueError:
            problems.append("routine.backup_time must be HH:MM")
    for key in ("restart_at", "early_restart_at", "context_restart_percent", "quiet_minutes",
                "check_every_minutes", "interval_seconds", "backup_keep"):
        if key in routine and (isinstance(routine[key], bool) or not isinstance(routine[key], (int, float))):
            problems.append(f"routine.{key} must be a number")
    backends = ("auto", *background.BACKENDS)
    for key, value in (("backend", routine.get("backend")), ("night.backend", (routine.get("night") or {}).get("backend"))):
        if (value or "auto") not in backends:
            problems.append(f"routine.{key} must be one of {', '.join(backends)}")
    if routine.get("context_source", "auto") not in CONTEXT_SOURCES:
        problems.append(f"routine.context_source must be one of {', '.join(CONTEXT_SOURCES)}")
    if not isinstance(routine.get("scheduled_prompts", []), list):
        problems.append("routine.scheduled_prompts must be a list")
    for index, item in enumerate(routine.get("scheduled_prompts") or []):
        if not isinstance(item, dict) or not item.get("agent") or not item.get("message"):
            problems.append(f"routine.scheduled_prompts[{index}] needs agent and message")
            continue
        try:
            date.fromisoformat(str(item.get("start_date") or "2000-01-01"))
            clock(item.get("after") or "00:00")
        except ValueError:
            problems.append(f"routine.scheduled_prompts[{index}]: start_date YYYY-MM-DD, after HH:MM")
    night = routine.get("night") or {}
    for key in ("window_start", "window_end"):
        try:
            clock(night.get(key) or "00:00")
        except ValueError:
            problems.append(f"routine.night.{key} must be HH:MM")
    return problems


config.VALIDATORS.append(validate)


# --- pilot log --------------------------------------------------------------------------

PILOT_COLUMNS = ["Date", "Context passed by hand", "Status-check turns", "Surprises",
                 "Questions to you (unneeded)", "Your time vs output", "Notes"]
PILOT_HEADER = """# Pilot log

One row per day (for deterministic automated metrics, prefer `swarm metrics`). The five measures:

1. Context passed by hand: times you carried context between agents yourself. Target 0.
2. Status-check turns: your "what's the status?" turns out of all your turns. Target under 1 in 10.
3. Surprises: collisions (GPUs, checkouts, ports, storage), unnoticed job failures, false "done"
   reports. Target 0.
4. Questions to you: decisions that reached you, and how many of them were not needed.
5. Your time vs output: less time supervising without less work done; a short note.

"""


def pilot_path(values: Optional[Dict[str, Any]] = None) -> Path:
    return config.data_dir(values) / "pilot-log.md"


def pilot_rows(text: str) -> List[List[str]]:
    rows = []
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if line.startswith("|") and re.fullmatch(r"\d{4}-\d{2}-\d{2}", cells[0]):
            rows.append(cells)
    return rows


def cmd_pilot_log(args: argparse.Namespace) -> int:
    path = pilot_path()
    table = "| " + " | ".join(PILOT_COLUMNS) + " |\n|" + "---|" * len(PILOT_COLUMNS) + "\n"
    if args.action == "show":
        if not path.exists():
            print(f"No pilot log yet at {path}; `swarm pilot-log add` starts it (or run `swarm metrics`).")
            return 0
        if args.last:
            print(table + "\n".join("| " + " | ".join(row) + " |" for row in pilot_rows(path.read_text())[-args.last:]))
        else:
            print(path.read_text().rstrip())
        return 0
    day = args.date or today()
    date.fromisoformat(day)
    cells = [day, args.transfers, args.status_turns, args.surprises, args.questions, args.time, args.notes]
    row = "| " + " | ".join((cell or "-").replace("|", "/").replace("\n", " ") for cell in cells) + " |"
    with file_lock(background.logs_dir() / ".pilot-log.lock"):
        text = path.read_text() if path.exists() else PILOT_HEADER + table
        lines = text.rstrip("\n").splitlines()
        existing = [index for index, line in enumerate(lines) if line.startswith(f"| {day} |")]
        if existing and not args.replace:
            raise SwarmError(f"{path} already has a row for {day}; pass --replace to rewrite it")
        if existing:
            lines[existing[0]] = row
        else:
            later = [index for index, line in enumerate(lines) if re.match(r"\| (\d{4}-\d{2}-\d{2}) \|", line)
                     and line[2:12] > day]
            lines.insert(later[0] if later else len(lines), row)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, "\n".join(lines) + "\n")
    print(f"{'Replaced' if existing else 'Added'} the {day} row in {path}:\n{row}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "routine",
        aliases=["daemon"],
        help="the unified daemon loop: context restarts, DB maintenance, memory sync, probes, notices",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("action", choices=["start", "stop", "status", "logs", "check", "once", "loop"])
    p.add_argument("--dry-run", action="store_true", help="once: print what the pass would do, change nothing")
    p.add_argument("--morning", action="store_true", help="once: treat the morning restart as due now")
    p.add_argument("--hourly", action="store_true", help="once: also run hourly memory.db sync and WAL checkpoint")
    p.add_argument("-n", "--lines", type=int, default=40, help="logs: lines to show")
    p.add_argument("-f", "--follow", action="store_true", help="logs: keep following")
    p.set_defaults(run=cmd_routine)

    p = sub.add_parser("pilot-log", help="show the daily pilot log or add today's row")
    p.add_argument("action", nargs="?", choices=["show", "add"], default="show")
    p.add_argument("--last", type=int, default=0, help="show: only the last N rows")
    p.add_argument("--date", help="add: YYYY-MM-DD (default today)")
    p.add_argument("--transfers", default="", help="times context was passed between agents by hand")
    p.add_argument("--status-turns", default="", help="status-check turns out of all turns, for example 2/31")
    p.add_argument("--surprises", default="", help="collisions, unnoticed failures, false done reports")
    p.add_argument("--questions", default="", help="questions that reached the user, for example '4 (1 unneeded)'")
    p.add_argument("--time", default="", help="user time vs output, a short note")
    p.add_argument("--notes", default="")
    p.add_argument("--replace", action="store_true", help="add: rewrite an existing row for that date")
    p.set_defaults(run=cmd_pilot_log)
