"""Task folders under <data_dir>/tasks: create, move, list, check, brief, friction, and metrics.

A task is a folder holding task.md (front matter plus fixed sections, written by its owner) and,
once a worker finishes, result.md (written once by the worker).
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from . import config, herdr
from .util import SwarmError, file_lock, log_stamp, now_stamp, one_line, today, write_atomic

STATUSES = ["open", "running", "waiting-on-you", "done", "dropped"]
ACTIVE = ("open", "running", "waiting-on-you")
KEYS = ["id", "title", "status", "owner", "created", "updated", "waiting_since", "worker"]
REQUIRED_KEYS = ["id", "title", "status", "owner", "created", "updated"]
NO_QUESTION = "None."
QUESTION = "Question for the user"
SECTIONS = [
    ("Request", ""),
    ("Reading", "How the owner reads the request."),
    ("Scope", "- In scope:\n- Do not touch:"),
    ("Touches", "- Repo and branch:\n- Worktree:\n- Ports:"),
    ("Acceptance checks", "1."),
    (QUESTION, NO_QUESTION),
    ("Verdicts", ""),
    ("Log", ""),
]
RESULT_TEMPLATE = """# Result: {id}

Written once by the worker. Managers add verdicts in task.md, not here.

## Summary

## Evidence

- Commits:
- Paths:
- Checks run and their output:

## Open issues

- None.
"""

SLUG_LIMIT = 48
LEADING_DATE_PREFIX = re.compile(r"^(?:\d{4}-\d{2}-\d{2}(?:-|$))+")
DOUBLED_DATE_SLUG = re.compile(r"^\d{4}-\d{2}-\d{2}-\d{4}-\d{2}-\d{2}-")
VERDICT_PREFIX = re.compile(r"^- \d{4}-\d{2}-\d{2} \d{2}:\d{2} [^:]*: ")
RESULT_LINK = " ([result](result.md))"

FRICTION_KINDS = ("tool", "rule", "hook", "auth", "other")
BRIEF_MAX_BYTES = 8192

_SECRET_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:gh[pos]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b"), "[REDACTED]"),
    (re.compile(r"\b(?:xox[baprs]|xapp)-[A-Za-z0-9-]+\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+\S+"), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
)

_NEEDS_YOU_ITEM_RE = re.compile(r"^(?:#{2,4}\s+)?(\d+)\.\s+(.*)$")
_NEEDS_YOU_SETTLED_RE = re.compile(r"^#{2,6}\s+(?:settled|answered|dropped|closed|resolved)\b", re.IGNORECASE)
_NEEDS_YOU_CLOSED_RE = re.compile(
    r"^(?:nothing\s+needs\s+you|nothing\s+(?:currently\s+)?waiting\s+on\s+you|"
    r"no\s+open\s+(?:decisions?|items?)|no\s+(?:decisions?|items?)\s+(?:currently\s+)?waiting\s+on\s+you|"
    r"nothing\s+open|all\s+clear|\(empty\)|none)\b",
    re.IGNORECASE,
)

_ROUTINE_LINE_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] ([a-z][a-z0-9_-]*): (.*)$")
_SAY_LINE_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] (\S+) to=(\S+)\b")

# Feature modules add checks to `swarm check`: CHECKS.append(fn), fn() -> [problem, ...].
CHECKS: List[Callable[[], List[str]]] = []


# --- fail-open SQLite mirror helper -----------------------------------------------------


def _mirror_to_db(action: str, fn: Callable[[Any], None]) -> None:
    """Mirror a flat-file mutation into swarm.db via importlib, fail-open."""
    try:
        db_mod = importlib.import_module(f"{__package__}.db")
    except ModuleNotFoundError:
        return
    except Exception:
        return
    try:
        fn(db_mod)
    except Exception as error:
        print(f"swarm: warning: swarm.db mirror failed ({action}): {error}", file=sys.stderr)


# --- owners and slugs -------------------------------------------------------------------


def owners(values: Optional[Dict[str, Any]] = None) -> List[str]:
    swarm = config.section("swarm", values if values is not None else config.load())
    return [str(swarm.get("overall") or "overall"), *map(str, swarm.get("managers") or {})]


def slugify(text: str) -> str:
    """Normalize a task slug and strip leading YYYY-MM-DD prefixes to prevent doubled dates."""
    normalized = re.sub(r"[^a-z0-9]+", "-", str(text).casefold()).strip("-")
    stripped = LEADING_DATE_PREFIX.sub("", normalized).strip("-")
    return stripped[:SLUG_LIMIT].strip("-")


def parse_stamp(value: str) -> datetime:
    """Parse an ISO timestamp; one without an offset counts as local time."""
    stamp = datetime.fromisoformat(value)
    return stamp if stamp.tzinfo else stamp.astimezone()


# --- task files -------------------------------------------------------------------------


def parse(text: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    if not text.startswith("---\n"):
        raise ValueError("task.md does not start with ---")
    head, _, body = text[4:].partition("\n---\n")
    meta = {}
    for line in head.splitlines():
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip()
    sections: Dict[str, str] = {}
    current = None
    for line in body.splitlines():
        match = re.match(r"^## (.+)$", line)
        if match:
            current = match.group(1).strip()
            sections[current] = ""
        elif current is not None:
            sections[current] += line + "\n"
    return meta, {key: value.strip("\n") for key, value in sections.items()}


def render(meta: Dict[str, str], sections: Dict[str, str]) -> str:
    keys = KEYS + [key for key in meta if key not in KEYS]
    head = "\n".join(f"{key}: {meta.get(key, '')}".rstrip() for key in keys)
    names = [name for name, _ in SECTIONS] + [name for name in sections if name not in dict(SECTIONS)]
    body = "\n\n".join(f"## {name}\n\n{sections.get(name, '')}".rstrip() for name in names)
    return f"---\n{head}\n---\n\n{body}\n"


class Task:
    def __init__(self, folder: Path):
        self.folder = folder
        self.meta, self.sections = parse((folder / "task.md").read_text(encoding="utf-8"))

    @property
    def id(self) -> str:
        return self.meta.get("id", self.folder.name)

    @property
    def title(self) -> str:
        return self.meta.get("title", "")

    @property
    def owner(self) -> str:
        return self.meta.get("owner", "")

    @property
    def status(self) -> str:
        return self.meta.get("status", "open")

    @property
    def path(self) -> Path:
        return self.folder

    @property
    def result(self) -> Path:
        return self.folder / "result.md"

    def save(self) -> None:
        write_atomic(self.folder / "task.md", render(self.meta, self.sections))

    def log(self, by: str, text: str) -> None:
        line = f"- {log_stamp()} {by}: {one_line(text)}"
        self.sections["Log"] = (self.sections.get("Log", "").rstrip("\n") + "\n" + line).strip("\n")
        self.meta["updated"] = now_stamp()


def tasks_root(root_dir: Optional[Path] = None) -> Path:
    return (root_dir if root_dir is not None else config.data_dir()) / "tasks"


def load_tasks(root_dir: Optional[Path] = None) -> List[Task]:
    found = []
    root = tasks_root(root_dir)
    if root.exists():
        for folder in sorted(root.iterdir()):
            if (folder / "task.md").exists():
                with contextlib.suppress(ValueError, OSError):
                    found.append(Task(folder))
    return found


def find_task(query: str, root_dir: Optional[Path] = None) -> Task:
    tasks = load_tasks(root_dir)
    exact = [task for task in tasks if task.id == query]
    hits = exact or [task for task in tasks if query in task.id]
    if not hits:
        raise SwarmError(f"no task matches {query!r}")
    if len(hits) > 1:
        raise SwarmError(f"{query!r} matches several tasks: {', '.join(task.id for task in hits)}")
    return hits[0]


@contextlib.contextmanager
def locked(root_dir: Optional[Path] = None) -> Iterator[None]:
    """Serialize task edits across processes."""
    base = root_dir if root_dir is not None else config.data_dir()
    with file_lock(base / ".lock"):
        yield


def add_verdict(task: Task, by: str, text: str) -> None:
    line = f"- {log_stamp()} {by}: {one_line(text)} ([result](result.md))"
    task.sections["Verdicts"] = (task.sections.get("Verdicts", "").rstrip("\n") + "\n" + line).strip("\n")


def last_verdict(task: Task) -> str:
    """Return the newest verdict line without its timestamp/author prefix or result link."""
    lines = [line for line in task.sections.get("Verdicts", "").splitlines() if line.startswith("- ")]
    if not lines:
        return ""
    text = VERDICT_PREFIX.sub("", lines[-1])
    return text[: -len(RESULT_LINK)] if text.endswith(RESULT_LINK) else text


# --- friction, brief, metrics -----------------------------------------------------------


def scrub_secrets(text: str) -> str:
    """Redact common API keys, tokens, and private key blocks before persisting logs."""
    cleaned = text
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def friction_path(root_dir: Optional[Path] = None) -> Path:
    return (root_dir if root_dir is not None else config.data_dir()) / "friction.jsonl"


def read_friction(root_dir: Optional[Path] = None) -> List[Dict[str, str]]:
    path = friction_path(root_dir)
    if not path.is_file():
        return []
    entries: List[Dict[str, str]] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict):
            entries.append({
                "ts": str(obj.get("ts") or ""),
                "source": str(obj.get("source") or "unknown"),
                "kind": str(obj.get("kind") or "other"),
                "message": str(obj.get("message") or ""),
            })
    return entries


def truncate_utf8_bytes(text: str, limit: int, suffix: str = "") -> str:
    """Truncate text so its UTF-8 byte length is at most `limit`, appending `suffix` if cut."""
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


def summarize_needs_you(path: Path) -> str:
    """Summarize a manager's needs-you markdown file as an item count or 'empty'."""
    if not path.is_file():
        return "empty"
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return "empty"
    items: List[str] = []
    in_fence = False
    non_header_lines: List[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence or not line:
            continue
        if _NEEDS_YOU_SETTLED_RE.match(line):
            break
        match = _NEEDS_YOU_ITEM_RE.match(line)
        if match:
            title = one_line(match.group(2))
            if len(title) > 120:
                title = title[:117].rstrip() + "..."
            items.append(title)
            continue
        if not line.startswith("#") and not line.lower().startswith("updated "):
            non_header_lines.append(line)
    if items:
        noun = "item" if len(items) == 1 else "items"
        lines = [f"{len(items)} open {noun}:"]
        for idx, title in enumerate(items[:10], start=1):
            lines.append(f"  {idx}. {title}")
        if len(items) > 10:
            lines.append(f"  ... (+{len(items) - 10} more)")
        return "\n".join(lines)
    if not non_header_lines or all(_NEEDS_YOU_CLOSED_RE.match(line.strip("*_ ")) for line in non_header_lines):
        return "empty"
    first = one_line(non_header_lines[0])
    if len(first) > 120:
        first = first[:117].rstrip() + "..."
    return f"1 unnumbered note: {first}"


def _brief_model_catalog(
    cfg: Dict[str, Any],
    base: Path,
    max_bytes: int,
    now: Optional[datetime] = None,
) -> str:
    """Load compact `## Model catalog` block from `models.py` fail-open."""
    if max_bytes <= 0:
        return ""
    try:
        models_mod = importlib.import_module(f"{__package__}.models")
    except Exception:
        return ""
    try:
        return str(
            models_mod.format_brief_catalog(
                cfg,
                max_bytes=max_bytes,
                root_dir=base,
                now=now,
                include_telemetry=False,
            )
            or ""
        ).strip()
    except Exception:
        return ""


def build_brief(
    manager: str,
    root_dir: Optional[Path] = None,
    values: Optional[Dict[str, Any]] = None,
    max_bytes: int = BRIEF_MAX_BYTES,
    now: Optional[datetime] = None,
) -> str:
    """Build a compact, bounded (<= max_bytes) UTF-8 resume packet for `manager`."""
    cfg = values if values is not None else config.load(required=False)
    base = root_dir if root_dir is not None else config.data_dir(cfg)
    stamp = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    day = stamp[:10]
    swarm_cfg = config.section("swarm", cfg)
    mgr_entry = (swarm_cfg.get("managers") or {}).get(manager)
    node = str(mgr_entry.get("node") or manager) if isinstance(mgr_entry, dict) else manager
    memory_node_path = config.path("memory_dir", cfg) / "nodes" / node

    owned = [task for task in load_tasks(base) if task.owner == manager]
    waiting_tasks = sorted(
        (task for task in owned if task.status == "waiting-on-you"),
        key=lambda task: task.meta.get("waiting_since") or task.meta.get("updated", ""),
    )
    running_tasks = sorted(
        (task for task in owned if task.status == "running"),
        key=lambda task: task.meta.get("updated", ""),
    )
    open_tasks = [task for task in owned if task.status == "open"]
    done_today = sorted(
        (task for task in owned if task.status == "done" and task.meta.get("updated", "")[:10] == day),
        key=lambda task: task.meta.get("updated", ""),
        reverse=True,
    )

    lines = [
        f"# Swarm brief: {manager}",
        f"- Timestamp: {stamp}",
        f"- Manager: {manager}",
        f"- Memory node: `{memory_node_path}`",
        "",
        "## Live tasks",
    ]
    if waiting_tasks:
        lines.append(f"- Waiting on you ({len(waiting_tasks)}):")
        for task in waiting_tasks:
            lines.append(f"  - `{task.id}` — {task.title}")
    else:
        lines.append("- Waiting on you: 0")
    if running_tasks:
        lines.append(f"- Running ({len(running_tasks)}):")
        for task in running_tasks:
            lines.append(f"  - `{task.id}` — {task.title}")
    else:
        lines.append("- Running: 0")
    lines.append(f"- Open: {len(open_tasks)}")
    if done_today:
        lines.append(f"- Done today ({len(done_today)}):")
        for task in done_today[:10]:
            lines.append(f"  - `{task.id}` — {task.title}")
        if len(done_today) > 10:
            lines.append(f"  - ... (+{len(done_today) - 10} more)")
    else:
        lines.append("- Done today: 0")

    needs_you_summary = summarize_needs_you(base / "needs-you" / f"{manager}.md")
    lines.extend(["", "## Needs you", needs_you_summary])

    handoff_file = base / "handoffs" / f"{manager}.md"
    handoff_text = handoff_file.read_text(encoding="utf-8", errors="replace").strip() if handoff_file.is_file() else ""
    if not handoff_text:
        handoff_text = "(none)"

    # Reserve space for `## Handoff` and its body before spending bytes on `## Model catalog`.
    base_with_handoff_bytes = len(("\n".join(lines) + "\n\n## Handoff\n").encode("utf-8"))
    handoff_reserve = min(len(handoff_text.encode("utf-8")), max(256, max_bytes // 3))
    catalog_headroom = max_bytes - base_with_handoff_bytes - handoff_reserve - 2
    catalog_budget = min(1200, max_bytes // 3, catalog_headroom)
    if catalog_budget >= 256:
        catalog_block = _brief_model_catalog(cfg, base, catalog_budget, now=now)
        if catalog_block:
            lines.extend(["", catalog_block])

    lines.extend(["", "## Handoff"])

    prefix = "\n".join(lines) + "\n"
    note = f"\n\n... [truncated to fit {max_bytes}-byte brief budget]"
    prefix_bytes = len(prefix.encode("utf-8"))
    if prefix_bytes >= max_bytes:
        return truncate_utf8_bytes(prefix, max_bytes, note)
    remaining = max_bytes - prefix_bytes
    bounded_handoff = truncate_utf8_bytes(handoff_text, remaining, note)
    return prefix + bounded_handoff


def build_metrics(
    days: int = 7,
    root_dir: Optional[Path] = None,
    log_dir: Optional[Path] = None,
    now: Optional[datetime] = None,
) -> str:
    """Build a deterministic Markdown metrics report over the last `days` days."""
    base = root_dir if root_dir is not None else config.data_dir()
    logs = log_dir if log_dir is not None else base / "logs"
    ref_now = now or datetime.now().astimezone()
    if ref_now.tzinfo is None:
        ref_now = ref_now.astimezone()
    cutoff = ref_now - timedelta(days=days)

    # 1. Tasks created / done / dropped by owner + doubled-date slug count.
    task_counts: Dict[str, Dict[str, int]] = {}
    doubled_slugs = 0
    for task in load_tasks(base):
        owner = task.owner or "unknown"
        created_in_window = False
        try:
            if task.meta.get("created") and parse_stamp(task.meta["created"]) >= cutoff:
                created_in_window = True
        except ValueError:
            pass
        if created_in_window:
            bucket = task_counts.setdefault(owner, {"created": 0, "done": 0, "dropped": 0})
            bucket["created"] += 1
            if DOUBLED_DATE_SLUG.match(task.id):
                doubled_slugs += 1
        if task.status in ("done", "dropped"):
            try:
                if task.meta.get("updated") and parse_stamp(task.meta["updated"]) >= cutoff:
                    bucket = task_counts.setdefault(owner, {"created": 0, "done": 0, "dropped": 0})
                    bucket[task.status] += 1
            except ValueError:
                pass

    # 2. Routine restarts by manager from routine.log.
    routine_counts: Dict[str, Dict[str, int]] = {}
    routine_log = logs / "routine.log"
    if routine_log.is_file():
        for line in routine_log.read_text(encoding="utf-8", errors="replace").splitlines():
            match = _ROUTINE_LINE_RE.match(line)
            if not match:
                continue
            try:
                stamp = parse_stamp(match.group(1))
            except ValueError:
                continue
            if stamp < cutoff:
                continue
            manager, rest = match.group(2), match.group(3)
            lower = rest.lower()
            if "restarted" in lower and "not restarted" not in lower and "restart failed" not in lower:
                bucket = routine_counts.setdefault(manager, {"morning": 0, "context": 0, "failed": 0})
                if "morning" in lower:
                    bucket["morning"] += 1
                else:
                    bucket["context"] += 1
            elif any(
                marker in lower
                for marker in (
                    "not restarted",
                    "restart failed",
                    "first prompt failed",
                    "fresh chat did not start",
                    "no handoff",
                    "did not exit",
                )
            ):
                bucket = routine_counts.setdefault(manager, {"morning": 0, "context": 0, "failed": 0})
                bucket["failed"] += 1

    # 3. swarm say outcomes by target from say.log.
    say_counts: Dict[str, Dict[str, int]] = {}
    say_log = logs / "say.log"
    if say_log.is_file():
        for line in say_log.read_text(encoding="utf-8", errors="replace").splitlines():
            match = _SAY_LINE_RE.match(line)
            if not match:
                continue
            try:
                stamp = parse_stamp(match.group(1))
            except ValueError:
                continue
            if stamp < cutoff:
                continue
            outcome, target = match.group(2), match.group(3)
            bucket = say_counts.setdefault(target, {"sent": 0, "coalesced": 0, "still-waiting": 0, "error": 0})
            if outcome == "sent":
                bucket["sent"] += 1
            elif outcome == "coalesced":
                bucket["coalesced"] += 1
            elif outcome == "still-waiting":
                bucket["still-waiting"] += 1
            elif outcome in ("error", "not-sent", "no-agent"):
                bucket["error"] += 1

    # 4. Friction entries by kind from friction.jsonl.
    friction_counts: Dict[str, int] = {}
    for entry in read_friction(base):
        try:
            if not entry["ts"] or parse_stamp(entry["ts"]) < cutoff:
                continue
        except ValueError:
            continue
        kind = entry["kind"] or "other"
        friction_counts[kind] = friction_counts.get(kind, 0) + 1

    out: List[str] = [
        f"# Swarm metrics (last {days} days)",
        f"Window: {cutoff.strftime('%Y-%m-%d %H:%M')} to {ref_now.strftime('%Y-%m-%d %H:%M')}",
        "",
        "## Tasks by owner",
    ]
    if task_counts:
        out.extend(["| Owner | Created | Done | Dropped |", "| --- | ---: | ---: | ---: |"])
        for owner in sorted(task_counts):
            row = task_counts[owner]
            out.append(f"| {owner} | {row['created']} | {row['done']} | {row['dropped']} |")
    else:
        out.append("No tasks in window.")
    out.append(f"- Doubled-date slugs created in window: {doubled_slugs}")

    out.extend(["", "## Routine restarts by manager"])
    if routine_counts:
        out.extend(["| Manager | Morning | Context | Failed |", "| --- | ---: | ---: | ---: |"])
        for manager in sorted(routine_counts):
            row = routine_counts[manager]
            out.append(f"| {manager} | {row['morning']} | {row['context']} | {row['failed']} |")
    else:
        out.append("No routine restarts in window.")

    out.extend(["", "## swarm say by target"])
    if say_counts:
        out.extend(["| Target | Sent | Coalesced | Still-waiting | Error/Not-sent |", "| --- | ---: | ---: | ---: | ---: |"])
        for target in sorted(say_counts):
            row = say_counts[target]
            out.append(
                f"| {target} | {row['sent']} | {row['coalesced']} | {row['still-waiting']} | {row['error']} |"
            )
    else:
        out.append("No swarm say events in window.")

    out.extend(["", "## Friction entries by kind"])
    if friction_counts:
        out.extend(["| Kind | Count |", "| --- | ---: |"])
        for kind, count in sorted(friction_counts.items(), key=lambda item: (-item[1], item[0])):
            out.append(f"| {kind} | {count} |")
    else:
        out.append("No friction entries in window.")

    return "\n".join(out)


# --- commands ---------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    root = config.data_dir()
    for sub in ("tasks", "handoffs", "needs-you", "logs", "templates"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    blank = {"id": "<id>", "title": "<title>", "status": "open", "owner": "<owner>",
             "created": "<now>", "updated": "<now>"}
    (root / "templates" / "task.md").write_text(render(blank, dict(SECTIONS)))
    (root / "templates" / "result.md").write_text(RESULT_TEMPLATE.format(id="<id>"))
    print(f"swarm data folder ready: {root}")
    return 0


def cmd_new(args: argparse.Namespace) -> int:
    values = config.load()
    if args.owner not in owners(values):
        raise SwarmError(f"unknown owner {args.owner}; allowed: {', '.join(owners(values))}")
    slug = slugify(args.slug)
    if not slug:
        raise SwarmError("the slug needs letters or digits")
    base_dir = config.data_dir(values)
    with locked(base_dir):
        base = f"{today()}-{slug}"
        task_id, number = base, 2
        while (tasks_root(base_dir) / task_id).exists():
            task_id, number = f"{base}-{number}", number + 1
        folder = tasks_root(base_dir) / task_id
        folder.mkdir(parents=True)
        stamp = now_stamp()
        title = one_line(args.title)
        meta = {"id": task_id, "title": title, "status": "open", "owner": args.owner,
                "created": stamp, "updated": stamp}
        sections = dict(SECTIONS)
        request = args.request or "(not given)"
        sections["Request"] = "\n".join("> " + line for line in request.splitlines())
        by = args.by or args.owner
        sections["Log"] = f"- {log_stamp()} {by}: created"
        (folder / "task.md").write_text(render(meta, sections))
        created_task = Task(folder)
    _mirror_to_db(
        "task.new",
        lambda db_mod: db_mod.mirror_task(
            created_task,
            event_kind="task.new",
            actor=by,
            summary=f"created {task_id} ({args.owner}): {title}",
            details={"owner": args.owner},
            root_dir=base_dir,
        ),
    )
    print(folder)
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    base_dir = config.data_dir()
    with locked(base_dir):
        task = find_task(args.id, base_dir)
        old, new = task.status, args.status
        if old == new:
            raise SwarmError(f"{task.id} is already {new}")
        by = args.by or task.meta.get("owner", "?")
        if new == "waiting-on-you":
            if not (args.question and args.recommend):
                raise SwarmError("waiting-on-you needs --question and --recommend")
            task.meta["waiting_since"] = now_stamp()
            task.sections[QUESTION] = f"{args.question}\n\nRecommended answer: {args.recommend}"
            note = f"waiting on the user: {args.question}"
        else:
            if old == "waiting-on-you":
                task.meta["waiting_since"] = ""
                task.sections[QUESTION] = NO_QUESTION
            note = f"{old} -> {new}"
        if new == "done":
            if not task.result.exists():
                raise SwarmError(f"done needs {task.result}")
            if not args.verdict:
                raise SwarmError("done needs --verdict")
            add_verdict(task, by, args.verdict)
        if new == "dropped":
            if not args.reason:
                raise SwarmError("dropped needs --reason")
            note += f" (reason: {args.reason})"
        task.meta["status"] = new
        task.log(by, note)
        task.save()
    _mirror_to_db(
        "task.set",
        lambda db_mod: db_mod.mirror_task(
            task,
            event_kind="task.set",
            actor=by,
            summary=f"{task.id}: {old} -> {new}",
            details={"old_status": old, "new_status": new},
            root_dir=base_dir,
        ),
    )
    print(f"{task.id}: {old} -> {new}")
    return 0


def cmd_verdict(args: argparse.Namespace) -> int:
    base_dir = config.data_dir()
    with locked(base_dir):
        task = find_task(args.id, base_dir)
        add_verdict(task, args.by, args.text)
        task.log(args.by, "verdict added")
        task.save()
    _mirror_to_db(
        "task.verdict",
        lambda db_mod: db_mod.mirror_task(
            task,
            event_kind="task.verdict",
            actor=args.by,
            summary=f"{task.id}: verdict added",
            details={"verdict": one_line(args.text)},
            root_dir=base_dir,
        ),
    )
    print(f"{task.id}: verdict added")
    return 0


def cmd_brief(args: argparse.Namespace) -> int:
    values = config.load()
    allowed = owners(values)
    if args.manager not in allowed:
        raise SwarmError(f"unknown manager {args.manager}; allowed: {', '.join(allowed)}")
    if args.max_bytes <= 0:
        raise SwarmError("--max-bytes must be positive")
    print(build_brief(args.manager, root_dir=config.data_dir(values), values=values, max_bytes=args.max_bytes))
    return 0


def cmd_friction(args: argparse.Namespace) -> int:
    base_dir = config.data_dir()
    if args.list:
        if args.limit <= 0:
            raise SwarmError("--limit must be positive")
        entries = read_friction(base_dir)
        if not entries:
            print("No friction entries.")
            return 0
        for entry in entries[-args.limit :]:
            print(f"[{entry['ts']}] ({entry['kind']}, {entry['source']}) {entry['message']}")
        return 0
    if not args.message or not args.message.strip():
        raise SwarmError("friction message is required (or pass --list)")
    if args.kind not in FRICTION_KINDS:
        raise SwarmError(f"kind {args.kind!r} is not one of: {', '.join(FRICTION_KINDS)}")
    source = scrub_secrets((args.source or os.environ.get("SWARM_AGENT") or "unknown").strip() or "unknown")
    record = {
        "ts": now_stamp(),
        "source": source,
        "kind": args.kind,
        "message": scrub_secrets(args.message.strip()),
    }
    path = friction_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.exists()
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
    if not existed:
        with contextlib.suppress(OSError):
            os.chmod(path, 0o644)
    _mirror_to_db("friction.add", lambda db_mod: db_mod.mirror_friction(record, root_dir=base_dir))
    print(f"logged friction ({record['kind']}, {record['source']})")
    return 0


def cmd_metrics(args: argparse.Namespace) -> int:
    if args.days <= 0:
        raise SwarmError("--days must be positive")
    log_dir = Path(args.log_dir).expanduser() if args.log_dir else None
    print(build_metrics(days=args.days, root_dir=config.data_dir(), log_dir=log_dir))
    return 0


def age(stamp: str) -> str:
    try:
        seconds = (datetime.now().astimezone() - datetime.fromisoformat(stamp)).total_seconds()
    except ValueError:
        return "?"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes}m"
    if minutes < 48 * 60:
        return f"{minutes // 60}h {minutes % 60}m"
    return f"{minutes // 1440}d"


def listing(show_all: bool, owner: Optional[str]) -> str:
    tasks = [task for task in load_tasks() if not owner or task.meta.get("owner") == owner]
    day = today()
    recent = lambda t: show_all or t.meta.get("updated", "").startswith(day)  # noqa: E731
    groups = [
        ("Waiting on you", [t for t in tasks if t.status == "waiting-on-you"]),
        ("Running", [t for t in tasks if t.status == "running"]),
        ("Open", [t for t in tasks if t.status == "open"]),
        ("Done" if show_all else "Done today", [t for t in tasks if t.status == "done" and recent(t)]),
        ("Dropped" if show_all else "Dropped today", [t for t in tasks if t.status == "dropped" and recent(t)]),
    ]
    lines = []
    for heading, items in groups:
        if not items:
            continue
        lines.append(f"{heading} ({len(items)})")
        for task in items:
            worker = f" [{task.meta['worker']}]" if task.meta.get("worker") and task.status in ACTIVE else ""
            lines.append(f"  {task.id}  @{task.meta.get('owner')}{worker}  {task.meta.get('title')}"
                         f"  ({age(task.meta.get('updated', ''))} ago)")
            if task.status == "waiting-on-you":
                for line in task.sections.get(QUESTION, "").splitlines():
                    if line.strip():
                        lines.append(f"      {line.strip()}")
        lines.append("")
    return "\n".join(lines).rstrip() or "No tasks."


NOTICE_STATUSES = ("waiting-on-you", "done", "dropped")
NOTICE_DAYS = 7


def notice_key(task: Task) -> str:
    """What makes a notice new (same rule as the Slack bridge): a task that waits again is new,
    a second verdict is not."""
    if task.status == "waiting-on-you":
        return f"waiting-on-you@{task.meta.get('waiting_since', '')}"
    return task.status


def popups(consumer: str = "herdr") -> int:
    """Show one herdr pop-up per task that newly waits on the user, or was newly done or dropped
    (done and dropped within NOTICE_DAYS). Returns the number shown.

    What was shown is `seen.<consumer>` in <data_dir>/state/notices.json, the notice state shared
    with the Slack bridge (format in docs/slack.md), under the flock state/notices.lock. `swarm list
    --watch` and the routine both call this, so each task pops up once whichever sees it first. A
    missing consumer is a first run: finished tasks are recorded without a pop-up.
    """
    path = config.data_dir() / "state" / "notices.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    shown = 0
    with file_lock(path.with_suffix(".lock")):
        state: Dict[str, Any] = {}
        with contextlib.suppress(OSError, ValueError):
            loaded = json.loads(path.read_text())
            state = loaded if isinstance(loaded, dict) else {}
        state.setdefault("version", 1)
        seen_all = state.setdefault("seen", {})
        first = consumer not in seen_all
        seen = seen_all.setdefault(consumer, {})
        cutoff = time.time() - NOTICE_DAYS * 86400
        for task in load_tasks():
            if task.status not in NOTICE_STATUSES or seen.get(task.id) == notice_key(task):
                continue
            if task.status != "waiting-on-you":
                try:
                    if datetime.fromisoformat(task.meta.get("updated", "")).timestamp() < cutoff:
                        continue
                except ValueError:
                    continue
            seen[task.id] = notice_key(task)
            if first and task.status != "waiting-on-you":
                continue
            owner = task.meta.get("owner", "?")
            if task.status == "waiting-on-you":
                question = (task.sections.get(QUESTION, "").splitlines() or [""])[0]
                herdr.notify(f"@{owner} needs you: {task.meta.get('title')}", question, "request")
            else:
                herdr.notify(f"{task.status}: {task.meta.get('title')}", f"@{owner} · {task.id}", "done")
            shown += 1
        write_atomic(path, json.dumps(state, indent=1) + "\n")
    return shown


def cmd_list(args: argparse.Namespace) -> int:
    if not args.watch:
        print(listing(args.all, args.owner))
        return 0
    while True:
        with contextlib.suppress(Exception):
            popups()
        text = listing(args.all, args.owner)
        sys.stdout.write("\033[2J\033[H" + f"swarm tasks · {datetime.now():%H:%M:%S} · every {args.watch}s\n\n"
                         + text + "\n")
        sys.stdout.flush()
        time.sleep(args.watch)


def check_task(folder: Path, allowed_owners: List[str]) -> List[str]:
    """Everything wrong with one task folder."""
    file = folder / "task.md"
    if not file.is_file():
        return ["task.md is missing"]
    try:
        meta, sections = parse(file.read_text())
    except (OSError, ValueError) as error:
        return [f"front matter does not parse: {error}"]
    problems = [f"missing key: {key}" for key in REQUIRED_KEYS if not meta.get(key)]
    if meta.get("id") and meta["id"] != folder.name:
        problems.append(f"id {meta['id']} differs from its folder")
    for key, allowed in (("status", STATUSES), ("owner", allowed_owners)):
        if meta.get(key) and meta[key] not in allowed:
            problems.append(f"{key} {meta[key]!r} is not one of: {', '.join(allowed)}")
    for key in ("created", "updated"):
        with contextlib.suppress(KeyError):
            try:
                datetime.fromisoformat(meta[key])
            except ValueError:
                problems.append(f"{key} {meta[key]!r} is not an ISO timestamp")
    names = [name for name, _ in SECTIONS]
    if [name for name in sections if name in names] != names:
        problems.append("headings are missing or out of order")
    status = meta.get("status")
    if status == "waiting-on-you":
        if not meta.get("waiting_since"):
            problems.append("waiting-on-you without waiting_since")
        if sections.get(QUESTION, "") in ("", NO_QUESTION):
            problems.append("waiting-on-you without a question")
    if status == "done":
        if not (folder / "result.md").is_file():
            problems.append("done without result.md")
        if not [line for line in sections.get("Verdicts", "").splitlines() if line.startswith("- ")]:
            problems.append("done without a verdict")
    if status == "dropped" and "reason:" not in sections.get("Log", ""):
        problems.append("dropped without a reason in the log")
    return problems


def cmd_check(args: argparse.Namespace) -> int:
    allowed = owners()
    root = tasks_root()
    problems = []
    folders = sorted(path for path in root.iterdir() if path.is_dir()) if root.exists() else []
    for folder in folders:
        if args.id and args.id not in folder.name:
            continue
        problems += [f"{folder.name}: {problem}" for problem in check_task(folder, allowed)]
    if not args.id:
        for check in CHECKS:
            problems += check()
    for problem in problems:
        print(problem)
    print(f"checked {len(folders)} task folder(s): {'ok' if not problems else str(len(problems)) + ' problem(s)'}")
    return 1 if problems else 0


def register(sub: argparse._SubParsersAction) -> None:
    sub.add_parser("init", help="create the data folder and templates").set_defaults(run=cmd_init)

    p = sub.add_parser("new", help="create a task")
    p.add_argument("slug")
    p.add_argument("--owner", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--request", help="the user's words, verbatim")
    p.add_argument("--by")
    p.set_defaults(run=cmd_new)

    p = sub.add_parser("set", help="move a task: " + "|".join(STATUSES))
    p.add_argument("id")
    p.add_argument("status", choices=STATUSES)
    p.add_argument("--by")
    p.add_argument("--question")
    p.add_argument("--recommend")
    p.add_argument("--reason")
    p.add_argument("--verdict")
    p.set_defaults(run=cmd_set)

    p = sub.add_parser("verdict", help="add a verdict line to a task")
    p.add_argument("id")
    p.add_argument("text")
    p.add_argument("--by", required=True)
    p.set_defaults(run=cmd_verdict)

    p = sub.add_parser("list", help="show tasks; --watch N redraws and shows herdr pop-ups")
    p.add_argument("--all", action="store_true")
    p.add_argument("--owner")
    p.add_argument("--watch", type=int, default=0, metavar="SECONDS")
    p.set_defaults(run=cmd_list)

    p = sub.add_parser("check", help="validate task files (and checks other modules add)")
    p.add_argument("id", nargs="?", help="only folders whose name contains this")
    p.set_defaults(run=cmd_check)

    p = sub.add_parser("brief", help="print a bounded <= 8 KB resume packet for a manager")
    p.add_argument("manager", help="manager name")
    p.add_argument("--max-bytes", type=int, default=BRIEF_MAX_BYTES, help="maximum UTF-8 byte budget (default 8192)")
    p.set_defaults(run=cmd_brief)

    p = sub.add_parser("friction", help="log or list secret-scrubbed swarm friction entries")
    p.add_argument("message", nargs="?", help="friction note to record")
    p.add_argument("--source", default="", help="agent or sender recording the friction")
    p.add_argument("--kind", default="other", help=f"friction kind: {', '.join(FRICTION_KINDS)}")
    p.add_argument("--list", action="store_true", help="print recent friction entries")
    p.add_argument("--limit", type=int, default=20, help="maximum entries to print with --list")
    p.set_defaults(run=cmd_friction)

    p = sub.add_parser("metrics", help="print a deterministic Markdown metrics report")
    p.add_argument("--days", type=int, default=7, help="lookback window in days (default 7)")
    p.add_argument("--log-dir", help="folder holding routine.log and say.log (default <data_dir>/logs)")
    p.set_defaults(run=cmd_metrics)
