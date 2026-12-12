"""Stdlib `curses` terminal inbox (`swarm inbox`) and target focus (`swarm go`).

    swarm inbox [--plain] [--view 1|2|3] [--db PATH]
    swarm go <target> [--print-only] [--json]

Three read-only views designed for a herdr popup (`Ctrl+b i`) or standalone terminal:
  1. Needs You       — open items across managers + pull-only `JUST FINISHED` section (a/A mark seen)
  2. Agents & Tasks  — live `herdr agent list` + active `waiting-on-you`/`running` tasks
  3. GPUs & Friction — current local GPU leases + recent friction entries

Press Enter or `g` on any row to focus that manager/agent/owner via `swarm go` and exit cleanly.
"""

from __future__ import annotations

import argparse
import curses
import json
import os
import re
import sqlite3
import sys
import textwrap
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from . import config, db, herdr
from .util import SwarmError

TAB_TITLES: Tuple[str, str, str] = (
    "1:Needs You",
    "2:Agents & Tasks",
    "3:GPUs & Friction",
)

NEEDS_YOU_EMPTY_TEXT = "All clear — 0 open items"
RESULT_SNIPPET_MAX_BYTES = 32768
_HHMM_RE = re.compile(r"(?<![:\d])(\d{1,2}):(\d{2})(?::\d{2}(?:\.\d+)?)?(?![:\d])")


# --- Target resolution and focus (`swarm go`) -------------------------------------------


HerdrRunner = Callable[[Sequence[str]], Dict[str, Any]]


@dataclass
class FocusResolution:
    query: str
    kind: str  # "agent" | "pane" | "workspace"
    match_type: str
    name: str
    agent: Optional[str] = None
    pane_id: Optional[str] = None
    tab_id: Optional[str] = None
    workspace_id: Optional[str] = None
    workspace_label: Optional[str] = None
    commands: List[List[str]] = field(default_factory=list)
    note: Optional[str] = None

    def to_dict(self, *, focused: bool = False) -> Dict[str, Any]:
        payload = asdict(self)
        payload["focused"] = focused
        return payload


def _default_herdr_runner(args: Sequence[str]) -> Dict[str, Any]:
    return herdr.call(*args, timeout=10)


def list_herdr_state(
    runner: Optional[HerdrRunner] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Fetch live `(agents, workspaces, panes)` from herdr."""
    call = runner or _default_herdr_runner
    agents_res = call(["agent", "list"])
    workspaces_res = call(["workspace", "list"])
    panes_res = call(["pane", "list"])

    agents = [a for a in (agents_res.get("agents") or []) if isinstance(a, dict)]
    workspaces = [w for w in (workspaces_res.get("workspaces") or []) if isinstance(w, dict)]
    panes = [p for p in (panes_res.get("panes") or []) if isinstance(p, dict)]
    return agents, workspaces, panes


def _build_agent_resolution(
    *,
    query: str,
    match_type: str,
    kind: str,
    agent_item: Mapping[str, Any],
    focus_target_arg: str,
    ws_labels: Mapping[str, str],
) -> FocusResolution:
    ws_id = str(agent_item.get("workspace_id") or "") or None
    tab_id = str(agent_item.get("tab_id") or "") or None
    pane_id = str(agent_item.get("pane_id") or "") or None
    agent_name = str(agent_item.get("name") or "") or None

    commands: List[List[str]] = []
    if ws_id:
        commands.append(["workspace", "focus", ws_id])
    if tab_id:
        commands.append(["tab", "focus", tab_id])
    commands.append(["agent", "focus", focus_target_arg])

    return FocusResolution(
        query=query,
        kind=kind,
        match_type=match_type,
        name=agent_name or pane_id or query,
        agent=agent_name,
        pane_id=pane_id,
        tab_id=tab_id,
        workspace_id=ws_id,
        workspace_label=ws_labels.get(ws_id or ""),
        commands=commands,
    )


def _build_workspace_resolution(
    *,
    query: str,
    match_type: str,
    workspace: Mapping[str, Any],
) -> FocusResolution:
    ws_id = str(workspace.get("workspace_id") or "")
    label = str(workspace.get("label") or ws_id)
    active_tab = str(workspace.get("active_tab_id") or "") or None
    return FocusResolution(
        query=query,
        kind="workspace",
        match_type=match_type,
        name=label,
        agent=None,
        pane_id=None,
        tab_id=active_tab,
        workspace_id=ws_id,
        workspace_label=label,
        commands=[["workspace", "focus", ws_id]],
    )


def _build_non_agent_pane_resolution(
    *,
    query: str,
    pane: Mapping[str, Any],
    ws_labels: Mapping[str, str],
) -> FocusResolution:
    ws_id = str(pane.get("workspace_id") or "") or None
    tab_id = str(pane.get("tab_id") or "") or None
    pane_id = str(pane.get("pane_id") or "")
    commands: List[List[str]] = []
    if ws_id:
        commands.append(["workspace", "focus", ws_id])
    if tab_id:
        commands.append(["tab", "focus", tab_id])
    if not commands:
        raise SwarmError(f"pane {pane_id!r} has no workspace_id or tab_id to focus")
    return FocusResolution(
        query=query,
        kind="pane",
        match_type="pane_id",
        name=str(pane.get("label") or pane_id),
        agent=None,
        pane_id=pane_id,
        tab_id=tab_id,
        workspace_id=ws_id,
        workspace_label=ws_labels.get(ws_id or ""),
        commands=commands,
        note="non-agent pane: focused workspace and tab",
    )


def resolve_target(
    target: str,
    *,
    agents: Sequence[Mapping[str, Any]],
    workspaces: Sequence[Mapping[str, Any]],
    panes: Sequence[Mapping[str, Any]] = (),
    aliases: Optional[Mapping[str, str]] = None,
    _allow_alias: bool = True,
) -> FocusResolution:
    """Resolve `<target>` in strict priority order without invoking any focus side effects.

    Priority order:
      1. Exact herdr agent name
      2. Exact pane_id or workspace_id
      3. Exact workspace label, configured alias, then unique substring match on agent or workspace
    """
    query = target.strip()
    if not query:
        raise SwarmError("target is empty")
    q_fold = query.casefold()
    alias_map: Dict[str, str] = {}
    if aliases is not None:
        alias_map = {str(k).casefold(): str(v) for k, v in aliases.items()}
    ws_labels = {
        str(ws.get("workspace_id") or ""): str(ws.get("label") or "")
        for ws in workspaces
        if ws.get("workspace_id")
    }

    # Priority 1: exact herdr agent name
    for item in agents:
        name = str(item.get("name") or "")
        if name == query:
            return _build_agent_resolution(
                query=query,
                match_type="exact_agent",
                kind="agent",
                agent_item=item,
                focus_target_arg=name,
                ws_labels=ws_labels,
            )
    ci_agents = [a for a in agents if str(a.get("name") or "").casefold() == q_fold]
    if len(ci_agents) == 1:
        name = str(ci_agents[0].get("name") or "")
        return _build_agent_resolution(
            query=query,
            match_type="exact_agent",
            kind="agent",
            agent_item=ci_agents[0],
            focus_target_arg=name,
            ws_labels=ws_labels,
        )

    # Priority 2: exact pane_id or workspace_id
    for item in agents:
        pane_id = str(item.get("pane_id") or "")
        if pane_id and pane_id == query:
            return _build_agent_resolution(
                query=query,
                match_type="pane_id",
                kind="pane",
                agent_item=item,
                focus_target_arg=pane_id,
                ws_labels=ws_labels,
            )
    for pane in panes:
        pane_id = str(pane.get("pane_id") or "")
        if pane_id and pane_id == query:
            return _build_non_agent_pane_resolution(query=query, pane=pane, ws_labels=ws_labels)
    for ws in workspaces:
        ws_id = str(ws.get("workspace_id") or "")
        if ws_id and ws_id == query:
            return _build_workspace_resolution(query=query, match_type="workspace_id", workspace=ws)

    # Priority 3a: exact workspace label
    ws_exact = [ws for ws in workspaces if str(ws.get("label") or "").casefold() == q_fold]
    if len(ws_exact) == 1:
        return _build_workspace_resolution(
            query=query, match_type="workspace_label", workspace=ws_exact[0]
        )

    # Priority 3b: configured alias fallback
    if _allow_alias:
        alias_target = alias_map.get(q_fold)
        if alias_target and alias_target.casefold() != q_fold:
            try:
                resolved = resolve_target(
                    alias_target,
                    agents=agents,
                    workspaces=workspaces,
                    panes=panes,
                    aliases=alias_map,
                    _allow_alias=False,
                )
            except SwarmError:
                resolved = None
            if resolved is not None:
                resolved.query = query
                resolved.match_type = "alias"
                resolved.note = f"alias {query!r} -> {alias_target!r}"
                return resolved

    # Priority 3c: unique substring match on agent name
    agent_subs = [
        a for a in agents if a.get("name") and q_fold in str(a.get("name") or "").casefold()
    ]
    if len(agent_subs) == 1:
        name = str(agent_subs[0].get("name") or "")
        return _build_agent_resolution(
            query=query,
            match_type="substring_agent",
            kind="agent",
            agent_item=agent_subs[0],
            focus_target_arg=name,
            ws_labels=ws_labels,
        )
    if len(agent_subs) > 1:
        names = ", ".join(sorted(str(a.get("name")) for a in agent_subs))
        raise SwarmError(f"ambiguous target {query!r}: matches agents {names}")

    # Priority 3d: unique substring match on workspace label
    ws_subs = [
        ws for ws in workspaces if ws.get("label") and q_fold in str(ws.get("label") or "").casefold()
    ]
    if len(ws_subs) == 1:
        return _build_workspace_resolution(
            query=query, match_type="substring_workspace", workspace=ws_subs[0]
        )
    if len(ws_subs) > 1:
        labels = ", ".join(f"{ws.get('label')} ({ws.get('workspace_id')})" for ws in ws_subs)
        raise SwarmError(f"ambiguous target {query!r}: matches workspaces {labels}")

    known_agents = ", ".join(sorted(str(a.get("name")) for a in agents if a.get("name"))) or "none"
    known_ws = ", ".join(
        f"{ws.get('label')}={ws.get('workspace_id')}" for ws in workspaces if ws.get("workspace_id")
    ) or "none"
    raise SwarmError(
        f"target {query!r} not found (agents: {known_agents}; workspaces: {known_ws})"
    )


def focus_target(
    target: str,
    *,
    print_only: bool = False,
    runner: Optional[HerdrRunner] = None,
    aliases: Optional[Mapping[str, str]] = None,
) -> FocusResolution:
    """Resolve `target` against live herdr state and execute focus commands unless `print_only=True`."""
    call = runner or _default_herdr_runner
    if aliases is None:
        cfg_aliases = config.section("inbox", config.load(required=False)).get("aliases")
        aliases = cfg_aliases if isinstance(cfg_aliases, dict) else {}
    agents, workspaces, panes = list_herdr_state(runner=call)
    resolution = resolve_target(
        target,
        agents=agents,
        workspaces=workspaces,
        panes=panes,
        aliases=aliases,
    )
    if not print_only:
        for cmd in resolution.commands:
            call(cmd)
    return resolution


def format_resolution(resolution: FocusResolution, *, focused: bool = False) -> str:
    """Human-readable summary of a focus resolution."""
    loc_parts = []
    if resolution.workspace_id:
        ws_text = resolution.workspace_id
        if resolution.workspace_label:
            ws_text = f"{ws_text} ({resolution.workspace_label})"
        loc_parts.append(f"workspace={ws_text}")
    if resolution.tab_id:
        loc_parts.append(f"tab={resolution.tab_id}")
    if resolution.pane_id:
        loc_parts.append(f"pane={resolution.pane_id}")
    if resolution.agent:
        loc_parts.append(f"agent={resolution.agent}")
    action = "Focused" if focused else "Resolved"
    cmd_str = " && ".join("herdr " + " ".join(c) for c in resolution.commands)
    lines = [
        f"{action} {resolution.kind} {resolution.name} [{resolution.match_type}]: {' '.join(loc_parts)}",
        f"Commands: {cmd_str}",
    ]
    if resolution.note:
        lines.append(f"Note: {resolution.note}")
    return "\n".join(lines)


# --- Terminal Inbox (`swarm inbox`) -----------------------------------------------------


@dataclass
class InboxData:
    needs_you: List[Dict[str, Any]] = field(default_factory=list)
    just_finished: List[Dict[str, Any]] = field(default_factory=list)
    agents: List[Dict[str, Any]] = field(default_factory=list)
    tasks: List[Dict[str, Any]] = field(default_factory=list)
    gpu_leases: List[Dict[str, Any]] = field(default_factory=list)
    friction: List[Dict[str, Any]] = field(default_factory=list)
    daemon_heartbeat: Optional[str] = None
    herdr_error: Optional[str] = None
    db_error: Optional[str] = None
    refreshed_at: str = ""
    base_url: str = ""
    just_finished_hours: float = 48.0


@dataclass
class InboxRow:
    text: str
    focus_target: Optional[str] = None
    detail_lines: List[str] = field(default_factory=list)
    selectable: bool = True
    badge: str = ""
    ack_task_id: Optional[str] = None


def _configured_manager_order(values: Optional[Dict[str, Any]] = None) -> List[str]:
    cfg = values if values is not None else config.load(required=False)
    swarm_cfg = config.section("swarm", cfg)
    overall = str(swarm_cfg.get("overall") or "overall")
    mgrs = list((swarm_cfg.get("managers") or {}).keys())
    return [overall] + [m for m in mgrs if m != overall]


def _manager_sort_key(manager: str, order: Sequence[str]) -> Tuple[int, int, str]:
    if manager in order:
        return (0, order.index(manager), manager)
    return (1, 0, manager)


def _agent_sort_key(agent_item: Mapping[str, Any]) -> Tuple[int, int, str]:
    name = str(agent_item.get("name") or "")
    status = str(agent_item.get("agent_status") or "unknown")
    status_rank = {"blocked": 0, "working": 1, "idle": 2, "done": 3, "unknown": 4}.get(status, 5)
    is_worker = 1 if ("-w" in name or "-r-" in name) else 0
    return (is_worker, status_rank, name)


def _clean_single_line(text: str) -> str:
    return " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())


def _preview_lines(body: str, *, max_lines: int = 4, width: int = 88) -> List[str]:
    if not body:
        return []
    out: List[str] = []
    for raw in body.splitlines():
        line = _clean_single_line(raw)
        if not line:
            continue
        for wrapped in textwrap.wrap(line, width=max(width, 20)):
            out.append(wrapped)
            if len(out) >= max_lines:
                return out
    return out


def _format_heartbeat_hhmm(value: Optional[str]) -> Optional[str]:
    """Format an ISO timestamp (or HH:MM string) from `kv_meta.daemon_heartbeat` as `HH:MM`."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    dt = db.parse_iso_dt(text)
    if dt is not None:
        return dt.astimezone().strftime("%H:%M")
    match = _HHMM_RE.search(text)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}"
    return _clean_single_line(text)[:16] or None


def _read_result_snippet(
    task_path: Optional[str],
    *,
    max_chars: int = 240,
    max_bytes: int = RESULT_SNIPPET_MAX_BYTES,
) -> str:
    """Read a short summary snippet from sibling `result.md` on disk (bounded to `max_bytes`)."""
    if not task_path:
        return ""
    path = Path(str(task_path)).expanduser()
    result_file = (path.parent / "result.md") if path.name == "task.md" else (path / "result.md")
    if not result_file.is_file():
        return ""
    try:
        with result_file.open("rb") as fh:
            raw = fh.read(max(int(max_bytes), 0)).decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = raw.splitlines()
    summary_lines: List[str] = []
    in_summary = False
    for line in lines:
        stripped = line.strip()
        if stripped == "## Summary":
            in_summary = True
            continue
        if in_summary:
            if stripped.startswith("## "):
                break
            if stripped:
                summary_lines.append(stripped)
    if not summary_lines:
        for line in lines:
            stripped = line.strip()
            if (
                not stripped
                or stripped.startswith("#")
                or stripped.lower().startswith("written once by the worker")
            ):
                continue
            summary_lines.append(stripped)
            if len(summary_lines) >= 3:
                break
    snippet = _clean_single_line(" ".join(summary_lines))
    if len(snippet) > max_chars:
        snippet = snippet[: max_chars - 1].rstrip() + "…"
    return snippet


def load_inbox_data(
    root_dir: Optional[Union[Path, str]] = None,
    *,
    db_file: Optional[Union[Path, str]] = None,
    sync: bool = True,
    herdr_runner: Optional[HerdrRunner] = None,
    friction_limit: int = 20,
    just_finished_hours: Optional[float] = None,
) -> InboxData:
    """Sync flat files into `swarm.db` (if requested) and load read-only inbox data fail-open."""
    cfg = config.load(required=False)
    inbox_cfg = config.section("inbox", cfg)
    hours = float(just_finished_hours if just_finished_hours is not None else inbox_cfg.get("just_finished_hours") or 48.0)
    mgr_order = _configured_manager_order(cfg)

    base = db.swarm_root(root_dir)
    db_errors: List[str] = []
    if sync:
        try:
            db.sync_from_files(base, db_file=db_file, record_sync_event=False)
        except sqlite3.Error as exc:
            db_errors.append(f"sync skipped ({exc})")

    needs_you: List[Dict[str, Any]] = []
    just_finished: List[Dict[str, Any]] = []
    active_tasks: List[Dict[str, Any]] = []
    gpu_leases: List[Dict[str, Any]] = []
    friction: List[Dict[str, Any]] = []
    daemon_heartbeat: Optional[str] = None
    try:
        needs_you = list(db.query_needs_you(base, db_file=db_file))
        needs_you.sort(
            key=lambda item: (
                _manager_sort_key(str(item.get("manager") or ""), mgr_order),
                int(item.get("item_index") or 0),
            )
        )
        for task in db.query_just_finished(base, db_file=db_file, hours=hours):
            item = dict(task)
            item["result_snippet"] = _read_result_snippet(item.get("task_path"))
            just_finished.append(item)
        active_tasks = db.query_tasks(
            statuses=("waiting-on-you", "running"),
            root_dir=base,
            db_file=db_file,
        )
        gpu_leases = db.query_gpu_leases(base, db_file=db_file)
        friction = db.query_friction(limit=friction_limit, root_dir=base, db_file=db_file)
        daemon_heartbeat = (
            db.query_kv_meta("daemon_heartbeat", base, db_file=db_file)
            or db.query_kv_meta("routine_heartbeat", base, db_file=db_file)
        )
    except sqlite3.Error as exc:
        db_errors.append(f"read failed ({exc})")

    agents: List[Dict[str, Any]] = []
    herdr_error: Optional[str] = None
    call = herdr_runner or _default_herdr_runner
    try:
        res = call(["agent", "list"])
        agents = [a for a in (res.get("agents") or []) if isinstance(a, dict)]
        agents.sort(key=_agent_sort_key)
    except Exception as exc:
        herdr_error = str(exc)

    base_url = os.environ.get("NEEDS_YOU_BASE_URL", "").strip().rstrip("/")
    return InboxData(
        needs_you=needs_you,
        just_finished=just_finished,
        agents=agents,
        tasks=active_tasks,
        gpu_leases=gpu_leases,
        friction=friction,
        daemon_heartbeat=daemon_heartbeat,
        herdr_error=herdr_error,
        db_error="; ".join(db_errors) if db_errors else None,
        refreshed_at=datetime.now().strftime("%H:%M:%S"),
        base_url=base_url,
        just_finished_hours=hours,
    )


class InboxController:
    """Pure state & navigation controller for `swarm inbox` (testable without a TTY)."""

    def __init__(self, data: InboxData, *, initial_tab: int = 0) -> None:
        self.data = data
        self.active_tab = max(0, min(2, int(initial_tab)))
        self.selected: Dict[int, int] = {0: 0, 1: 0, 2: 0}
        self.scroll: Dict[int, int] = {0: 0, 1: 0, 2: 0}
        self.status_message = ""
        self._result_snippet_cache: Dict[str, str] = {}
        self._clamp_selection(self.active_tab)

    def update_data(self, data: InboxData) -> None:
        self.data = data
        self._result_snippet_cache.clear()
        for tab in (0, 1, 2):
            self._clamp_selection(tab)

    def _get_result_snippet(self, task: Mapping[str, Any]) -> str:
        if "result_snippet" in task:
            return str(task.get("result_snippet") or "")
        task_path = str(task.get("task_path") or "")
        if not task_path:
            return ""
        if task_path not in self._result_snippet_cache:
            self._result_snippet_cache[task_path] = _read_result_snippet(task_path)
        return self._result_snippet_cache[task_path]

    def rows_for_tab(self, tab: int) -> List[InboxRow]:
        if tab == 0:
            return self._build_needs_you_rows()
        if tab == 1:
            return self._build_agents_tasks_rows()
        return self._build_gpus_friction_rows()

    def _build_needs_you_rows(self) -> List[InboxRow]:
        rows: List[InboxRow] = []
        if not self.data.needs_you:
            rows.append(
                InboxRow(
                    text=NEEDS_YOU_EMPTY_TEXT,
                    focus_target=None,
                    detail_lines=[
                        NEEDS_YOU_EMPTY_TEXT,
                        "Press 2 for Agents & Tasks, 3 for GPUs & Friction, or r to refresh.",
                    ],
                    selectable=False,
                )
            )
        else:
            rows.append(InboxRow(text=f"NEEDS YOU ({len(self.data.needs_you)})", selectable=False))
            for item in self.data.needs_you:
                manager = str(item.get("manager") or "?")
                idx = int(item.get("item_index") or 0)
                title = _clean_single_line(str(item.get("title") or ""))
                body = str(item.get("body") or "")
                url = str(item.get("url") or "").strip()
                has_media = bool(item.get("has_media"))
                updated = str(item.get("updated_at") or "")
                media_tag = " [visual]" if has_media else ""

                row_text = f"{manager:<15} #{idx:<2} {title}{media_tag}"
                detail: List[str] = [f"[{manager} #{idx}] {title}"]
                if updated:
                    detail.append(f"Updated: {updated}")
                if has_media and self.data.base_url:
                    detail.append(f"Visuals: {self.data.base_url}/m/{manager}")
                if url and (not self.data.base_url or url != f"{self.data.base_url}/m/{manager}"):
                    detail.append(f"Link: {url}")
                snippet = _preview_lines(body, max_lines=4, width=96)
                if snippet:
                    detail.append("Preview:")
                    detail.extend(f"  {line}" for line in snippet)
                rows.append(
                    InboxRow(
                        text=row_text,
                        focus_target=manager,
                        detail_lines=detail,
                        selectable=True,
                        badge="visual" if has_media else "",
                    )
                )

        if self.data.just_finished:
            hours_val = float(self.data.just_finished_hours or 48.0)
            hours_label = str(int(hours_val)) if hours_val.is_integer() else f"{hours_val:g}"
            rows.append(
                InboxRow(
                    text=f"JUST FINISHED ({len(self.data.just_finished)} unseen, last {hours_label}h)",
                    selectable=False,
                )
            )
            for task in self.data.just_finished:
                tid = str(task.get("id") or "?")
                status = str(task.get("status") or "done")
                owner = str(task.get("owner") or "?")
                title = _clean_single_line(str(task.get("title") or ""))
                verdict = _clean_single_line(str(task.get("verdict") or ""))
                updated = str(task.get("updated_at") or "-")
                label = verdict or status
                if len(label) > 24:
                    label = label[:23].rstrip() + "…"
                row_text = f"  [{label}] {owner:<14}  {tid} — {title}"
                detail = [
                    f"Task: {tid} ({status})",
                    f"Owner: {owner}   Updated: {updated}",
                ]
                if verdict:
                    detail.append(f"Verdict: {verdict}")
                else:
                    detail.append(f"Status: {status}")
                result_snippet = self._get_result_snippet(task)
                if result_snippet:
                    preview = _preview_lines(result_snippet, max_lines=2, width=96)
                    if preview:
                        detail.append(f"Result: {preview[0]}")
                        detail.extend(f"  {line}" for line in preview[1:])
                detail.append("Press a to mark seen, A to mark all seen, Enter/g to focus owner.")
                rows.append(
                    InboxRow(
                        text=row_text,
                        focus_target=owner,
                        detail_lines=detail,
                        selectable=True,
                        badge=status,
                        ack_task_id=tid,
                    )
                )
        return rows

    def _build_agents_tasks_rows(self) -> List[InboxRow]:
        rows: List[InboxRow] = []
        task_by_id = {str(t.get("id") or ""): t for t in self.data.tasks}

        agent_header = f"LIVE AGENTS ({len(self.data.agents)})"
        if self.data.herdr_error:
            agent_header += f" — herdr unavailable: {_clean_single_line(self.data.herdr_error)}"
        rows.append(InboxRow(text=agent_header, selectable=False))

        if not self.data.agents:
            rows.append(InboxRow(text="  (no live agents reported by herdr)", selectable=False))
        else:
            for item in self.data.agents:
                name = str(item.get("name") or "?")
                pane_id = str(item.get("pane_id") or "-")
                ws_id = str(item.get("workspace_id") or "-")
                status = str(item.get("agent_status") or "unknown")
                tokens = item.get("tokens") if isinstance(item.get("tokens"), dict) else {}
                task_slug = str(tokens.get("task") or "")
                title = _clean_single_line(str(item.get("terminal_title_stripped") or ""))
                matched_task = task_by_id.get(task_slug) if task_slug else None
                task_info = task_slug
                if matched_task and matched_task.get("title"):
                    task_info = f"{task_slug} — {matched_task['title']}"
                elif not task_info:
                    task_info = title or "-"
                row_text = f"  {name:<20} {pane_id:<8} [{status:<7}] {task_info}"
                detail = [
                    f"Agent: {name}  status={status}  workspace={ws_id}  pane={pane_id}",
                    f"CWD:   {item.get('cwd') or '-'}",
                    f"Task:  {task_info}",
                    "Press Enter or g to focus this agent pane.",
                ]
                rows.append(
                    InboxRow(
                        text=row_text,
                        focus_target=name if name != "?" else pane_id,
                        detail_lines=detail,
                        selectable=True,
                        badge=status,
                    )
                )

        rows.append(InboxRow(text=f"ACTIVE TASKS ({len(self.data.tasks)} running/waiting)", selectable=False))
        if not self.data.tasks:
            rows.append(InboxRow(text="  (no active running or waiting-on-you tasks)", selectable=False))
        else:
            for task in self.data.tasks:
                tid = str(task.get("id") or "?")
                status = str(task.get("status") or "?")
                owner = str(task.get("owner") or "?")
                title = _clean_single_line(str(task.get("title") or ""))
                gpus = str(task.get("gpus") or "")
                gpu_suffix = f" [gpus:{gpus}]" if gpus else ""
                row_text = f"  [{status:<14}] {owner:<14} {tid} — {title}{gpu_suffix}"
                detail = [
                    f"Task: {tid} ({status})",
                    f"Owner: {owner}   Updated: {task.get('updated_at') or '-'}",
                    f"Title: {title}",
                ]
                if task.get("waiting_since"):
                    detail.append(f"Waiting since: {task['waiting_since']}")
                if gpus:
                    detail.append(f"GPUs: {gpus}")
                detail.append(f"Press Enter or g to focus owner `{owner}`.")
                rows.append(
                    InboxRow(
                        text=row_text,
                        focus_target=owner,
                        detail_lines=detail,
                        selectable=True,
                        badge=status,
                    )
                )
        return rows

    def _build_gpus_friction_rows(self) -> List[InboxRow]:
        rows: List[InboxRow] = []
        rows.append(InboxRow(text=f"LOCAL GPU LEASES ({len(self.data.gpu_leases)})", selectable=False))
        if not self.data.gpu_leases:
            rows.append(InboxRow(text="  No active GPU leases.", selectable=False))
        else:
            for lease in self.data.gpu_leases:
                gpu_id = lease.get("gpu_id")
                owner = str(lease.get("owner") or "?")
                task_id = str(lease.get("task_id") or "-")
                pid = lease.get("pid")
                note = _clean_single_line(str(lease.get("note") or ""))
                row_text = f"  GPU {gpu_id}  owner={owner:<14} task={task_id}  {note}"
                detail = [
                    f"GPU {gpu_id} leased by {owner} (pid={pid or '-'})",
                    f"Task:     {task_id}",
                    f"Reserved: {lease.get('reserved_at') or '-'}",
                    f"Note:     {note or '-'}",
                ]
                rows.append(
                    InboxRow(
                        text=row_text,
                        focus_target=owner if owner != "?" else None,
                        detail_lines=detail,
                        selectable=True,
                        badge="gpu",
                    )
                )

        rows.append(InboxRow(text=f"RECENT FRICTION ({len(self.data.friction)})", selectable=False))
        if not self.data.friction:
            rows.append(InboxRow(text="  No friction entries.", selectable=False))
        else:
            for entry in self.data.friction:
                ts = str(entry.get("ts") or "")[:16].replace("T", " ")
                kind = str(entry.get("kind") or "other")
                source = str(entry.get("source") or "unknown")
                msg = _clean_single_line(str(entry.get("message") or ""))
                row_text = f"  [{ts}] ({kind:<5} {source:<14}) {msg}"
                detail = [
                    f"Friction #{entry.get('id', '?')} [{entry.get('ts') or '-'}]",
                    f"Kind: {kind}   Source: {source}",
                    *[f"  {line}" for line in _preview_lines(msg, max_lines=4, width=96)],
                ]
                focus = source if source and source != "unknown" else None
                rows.append(
                    InboxRow(
                        text=row_text,
                        focus_target=focus,
                        detail_lines=detail,
                        selectable=True,
                        badge=kind,
                    )
                )
        return rows

    def selectable_indices(self, tab: Optional[int] = None) -> List[int]:
        t = self.active_tab if tab is None else tab
        return [idx for idx, row in enumerate(self.rows_for_tab(t)) if row.selectable]

    def _clamp_selection(self, tab: int) -> None:
        selectable = self.selectable_indices(tab)
        if not selectable:
            self.selected[tab] = 0
            self.scroll[tab] = 0
            return
        cur = self.selected.get(tab, selectable[0])
        if cur not in selectable:
            after = [idx for idx in selectable if idx >= cur]
            self.selected[tab] = after[0] if after else selectable[-1]

    def current_row(self) -> Optional[InboxRow]:
        rows = self.rows_for_tab(self.active_tab)
        if not rows:
            return None
        idx = self.selected.get(self.active_tab, 0)
        if 0 <= idx < len(rows) and rows[idx].selectable:
            return rows[idx]
        return None

    def move(self, delta: int) -> None:
        selectable = self.selectable_indices(self.active_tab)
        if not selectable:
            return
        cur = self.selected.get(self.active_tab, selectable[0])
        if cur not in selectable:
            self.selected[self.active_tab] = selectable[0]
            return
        pos = selectable.index(cur)
        new_pos = max(0, min(len(selectable) - 1, pos + delta))
        self.selected[self.active_tab] = selectable[new_pos]

    def switch_tab(self, tab: int) -> None:
        self.active_tab = tab % 3
        self.status_message = ""
        self._clamp_selection(self.active_tab)

    def handle_key(self, key: Union[int, str]) -> Tuple[str, Optional[str]]:
        """Process one keypress and return `(action, arg)`."""
        ch = chr(key) if isinstance(key, int) and 0 <= key < 128 else (key if isinstance(key, str) else "")

        if key == 27 or ch in ("q", "Q"):
            return ("quit", None)
        if ch in ("r", "R"):
            return ("refresh", None)
        if ch == "1":
            self.switch_tab(0)
            return ("continue", None)
        if ch == "2":
            self.switch_tab(1)
            return ("continue", None)
        if ch == "3":
            self.switch_tab(2)
            return ("continue", None)
        if ch == "\t" or key == 9:
            self.switch_tab(self.active_tab + 1)
            return ("continue", None)
        if key == curses.KEY_BTAB:
            self.switch_tab(self.active_tab - 1)
            return ("continue", None)
        if ch == "j" or key == curses.KEY_DOWN:
            self.move(1)
            return ("continue", None)
        if ch == "k" or key == curses.KEY_UP:
            self.move(-1)
            return ("continue", None)
        if ch == "a":
            row = self.current_row()
            if row and row.ack_task_id:
                return ("ack", row.ack_task_id)
            self.status_message = "Select a Just finished item to mark seen."
            return ("continue", None)
        if ch == "A":
            if self.data.just_finished:
                return ("ack_all", None)
            self.status_message = "No unseen Just finished items."
            return ("continue", None)
        if ch in ("\n", "\r", "g", "G") or key in (curses.KEY_ENTER, 10, 13):
            row = self.current_row()
            if row and row.focus_target:
                return ("focus", row.focus_target)
            self.status_message = "Nothing focusable selected."
            return ("continue", None)
        return ("continue", None)

    def render_plain(self, *, view: Optional[int] = None) -> str:
        """Render a clean non-interactive text snapshot for `--plain`."""
        tabs = (view - 1,) if view in (1, 2, 3) else (0, 1, 2)
        hb = _format_heartbeat_hhmm(self.data.daemon_heartbeat)
        hb_part = f" | daemon:{hb}" if hb else ""
        sections: List[str] = [
            f"Swarm Inbox (refreshed {self.data.refreshed_at or 'now'})  "
            f"[needs-you: {len(self.data.needs_you)} | just finished: {len(self.data.just_finished)} | "
            f"agents: {len(self.data.agents)} | active tasks: {len(self.data.tasks)} | "
            f"gpu leases: {len(self.data.gpu_leases)} | friction: {len(self.data.friction)}{hb_part}]"
        ]
        if self.data.db_error:
            sections.append(f"Warning: swarm.db {self.data.db_error}")
        for tab in tabs:
            sections.append("")
            sections.append(f"=== {TAB_TITLES[tab]} ===")
            rows = self.rows_for_tab(tab)
            for row in rows:
                sections.append(row.text)
                if tab == 0 and row.selectable:
                    for line in row.detail_lines:
                        if line.startswith(("Visuals:", "Link:", "Result:")):
                            sections.append(f"    {line}")
        return "\n".join(sections)


# --- Safe curses rendering --------------------------------------------------------------


def _sanitize_curses_line(text: str) -> str:
    replaced = str(text or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    return "".join(ch for ch in replaced if ch >= " ")


def _safe_addstr(stdscr: Any, y: int, x: int, text: str, attr: int = 0) -> None:
    try:
        max_y, max_x = stdscr.getmaxyx()
    except curses.error:
        return
    if y < 0 or y >= max_y or x < 0 or x >= max_x:
        return
    avail = max_x - x - 1
    if avail <= 0:
        return
    clean = _sanitize_curses_line(text)
    if len(clean) > avail:
        clean = clean[: max(avail - 1, 0)] + ("…" if avail >= 2 else "")
    try:
        stdscr.addnstr(y, x, clean, avail, attr)
    except curses.error:
        pass


def _init_colors() -> Dict[str, int]:
    attrs = {
        "header": curses.A_BOLD,
        "tab_active": curses.A_REVERSE | curses.A_BOLD,
        "tab_idle": curses.A_DIM,
        "selected": curses.A_REVERSE,
        "section": curses.A_BOLD,
        "detail": curses.A_NORMAL,
        "footer": curses.A_DIM,
        "error": curses.A_BOLD,
    }
    if not curses.has_colors():
        return attrs
    try:
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        curses.init_pair(2, curses.COLOR_YELLOW, -1)
        curses.init_pair(3, curses.COLOR_GREEN, -1)
        curses.init_pair(4, curses.COLOR_RED, -1)
        attrs["header"] = curses.color_pair(1) | curses.A_BOLD
        attrs["section"] = curses.color_pair(2) | curses.A_BOLD
        attrs["error"] = curses.color_pair(4) | curses.A_BOLD
    except curses.error:
        pass
    return attrs


def render_curses(stdscr: Any, controller: InboxController, attrs: Mapping[str, int]) -> None:
    """Draw the 3-tab inbox + bottom detail pane cleanly for any terminal size."""
    stdscr.erase()
    try:
        max_y, max_x = stdscr.getmaxyx()
    except curses.error:
        return
    if max_y < 5 or max_x < 12:
        _safe_addstr(stdscr, 0, 0, "Swarm Inbox (enlarge pane; q to quit)", attrs.get("header", 0))
        stdscr.refresh()
        return

    hb = _format_heartbeat_hhmm(controller.data.daemon_heartbeat)
    hb_part = f" daemon:{hb}" if hb else ""
    summary = (
        f" SWARM INBOX  "
        f"NY:{len(controller.data.needs_you)} "
        f"FIN:{len(controller.data.just_finished)} "
        f"AG:{len(controller.data.agents)} "
        f"TK:{len(controller.data.tasks)} "
        f"GPU:{len(controller.data.gpu_leases)} "
        f"FR:{len(controller.data.friction)} "
        f"@{controller.data.refreshed_at}{hb_part}"
    )
    _safe_addstr(stdscr, 0, 0, summary, attrs.get("header", curses.A_BOLD))

    col = 1
    for idx, label in enumerate(TAB_TITLES):
        style = attrs.get("tab_active", curses.A_REVERSE) if idx == controller.active_tab else attrs.get("tab_idle", 0)
        chip = f" {label} "
        _safe_addstr(stdscr, 1, col, chip, style)
        col += len(chip) + 2

    footer_y = max_y - 1
    list_top = 3
    detail_height = 6 if max_y >= 16 else (3 if max_y >= 10 else 0)
    list_bottom = max(list_top + 1, footer_y - (detail_height + 1 if detail_height else 0))
    if list_bottom > footer_y:
        detail_height = 0
        list_bottom = footer_y
    visible_rows = max(1, list_bottom - list_top)

    rows = controller.rows_for_tab(controller.active_tab)
    sel_idx = controller.selected.get(controller.active_tab, 0)
    top_idx = controller.scroll.get(controller.active_tab, 0)
    if sel_idx < top_idx:
        top_idx = sel_idx
    elif sel_idx >= top_idx + visible_rows:
        top_idx = sel_idx - visible_rows + 1
    top_idx = max(0, min(top_idx, max(0, len(rows) - visible_rows)))
    controller.scroll[controller.active_tab] = top_idx

    _safe_addstr(stdscr, 2, 0, "─" * max(1, max_x - 1), attrs.get("footer", 0))

    for offset in range(visible_rows):
        row_idx = top_idx + offset
        if row_idx >= len(rows):
            break
        row = rows[row_idx]
        is_selected = row.selectable and row_idx == sel_idx
        if is_selected:
            style = attrs.get("selected", curses.A_REVERSE)
            prefix = "> "
        elif not row.selectable:
            style = attrs.get("section", curses.A_BOLD)
            prefix = ""
        else:
            style = 0
            prefix = "  "
        _safe_addstr(stdscr, list_top + offset, 0, f"{prefix}{row.text}", style)

    if detail_height:
        sep_y = list_bottom
        _safe_addstr(stdscr, sep_y, 0, "─" * max(1, max_x - 1), attrs.get("footer", 0))
        cur = controller.current_row()
        detail_lines = cur.detail_lines if cur else (rows[0].detail_lines if rows else [])
        for i in range(detail_height):
            if i >= len(detail_lines):
                break
            _safe_addstr(stdscr, sep_y + 1 + i, 1, detail_lines[i], attrs.get("detail", 0))

    if controller.status_message:
        _safe_addstr(stdscr, footer_y, 0, f" {controller.status_message}", attrs.get("error", curses.A_BOLD))
    elif controller.data.db_error:
        _safe_addstr(stdscr, footer_y, 0, f" swarm.db: {controller.data.db_error}", attrs.get("error", curses.A_BOLD))
    else:
        help_text = " j/k:move  1/2/3/Tab:view  Enter/g:focus  a/A:seen  r:refresh  q/Esc:quit"
        _safe_addstr(stdscr, footer_y, 0, help_text, attrs.get("footer", curses.A_DIM))

    stdscr.refresh()


def run_curses_inbox(
    *,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    initial_tab: int = 0,
    loader: Optional[Callable[[], InboxData]] = None,
    focuser: Optional[Callable[[str], Any]] = None,
    acker: Optional[Callable[[Sequence[str]], Any]] = None,
) -> int:
    """Launch the interactive `curses` inbox TUI. Returns process exit code."""
    load_fn = loader or (lambda: load_inbox_data(root_dir=root_dir, db_file=db_file, sync=True))
    focus_fn = focuser or (lambda target: focus_target(target, print_only=False))
    ack_fn = acker or (lambda task_ids: db.mark_tasks_seen(task_ids, root_dir=root_dir, db_file=db_file))
    os.environ.setdefault("ESCDELAY", "25")

    controller = InboxController(load_fn(), initial_tab=initial_tab)

    def _loop(stdscr: Any) -> None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.keypad(True)
        attrs = _init_colors()

        while True:
            render_curses(stdscr, controller, attrs)
            try:
                key = stdscr.getch()
            except KeyboardInterrupt:
                return
            if key == curses.KEY_RESIZE:
                continue
            action, arg = controller.handle_key(key)
            if action == "quit":
                return
            if action == "refresh":
                try:
                    controller.update_data(load_fn())
                    controller.status_message = f"Refreshed at {controller.data.refreshed_at}"
                except Exception as exc:
                    controller.status_message = f"Refresh failed: {exc}"
                continue
            if action == "ack" and arg:
                try:
                    ack_fn([arg])
                    controller.update_data(load_fn())
                    controller.status_message = "Marked 1 finished item seen"
                except Exception as exc:
                    controller.status_message = f"Mark seen failed: {exc}"
                continue
            if action == "ack_all":
                task_ids = [str(t.get("id") or "") for t in controller.data.just_finished if t.get("id")]
                if not task_ids:
                    controller.status_message = "No unseen Just finished items."
                    continue
                try:
                    ack_fn(task_ids)
                    controller.update_data(load_fn())
                    noun = "item" if len(task_ids) == 1 else "items"
                    controller.status_message = f"Marked {len(task_ids)} finished {noun} seen"
                except Exception as exc:
                    controller.status_message = f"Mark all seen failed: {exc}"
                continue
            if action == "focus" and arg:
                try:
                    focus_fn(arg)
                    return
                except Exception as exc:
                    controller.status_message = f"Focus failed ({arg}): {exc}"

    curses.wrapper(_loop)
    return 0


def run_inbox(
    *,
    plain: bool = False,
    view: Optional[int] = None,
    root_dir: Optional[Union[Path, str]] = None,
    db_file: Optional[Union[Path, str]] = None,
    herdr_runner: Optional[HerdrRunner] = None,
) -> int:
    """Entry point for `swarm inbox [--plain] [--view 1|2|3]`."""
    if plain:
        data = load_inbox_data(root_dir=root_dir, db_file=db_file, sync=True, herdr_runner=herdr_runner)
        controller = InboxController(data, initial_tab=(view - 1) if view in (1, 2, 3) else 0)
        print(controller.render_plain(view=view))
        return 0
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("swarm: inbox requires a TTY (pass --plain for non-interactive output)", file=sys.stderr)
        return 2
    return run_curses_inbox(
        root_dir=root_dir,
        db_file=db_file,
        initial_tab=(view - 1) if view in (1, 2, 3) else 0,
    )


# --- CLI commands -----------------------------------------------------------------------


def cmd_inbox(args: argparse.Namespace) -> int:
    return run_inbox(plain=args.plain, view=args.view, root_dir=db.swarm_root(), db_file=args.db)


def cmd_go(args: argparse.Namespace) -> int:
    resolution = focus_target(args.target, print_only=args.print_only)
    focused = not args.print_only
    if args.json:
        print(json.dumps(resolution.to_dict(focused=focused), indent=2))
        return 0
    print(format_resolution(resolution, focused=focused))
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("inbox", help="open the curses terminal inbox (or print snapshot with --plain)",
                       description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--plain", action="store_true", help="non-interactive plain-text snapshot output")
    p.add_argument("--view", type=int, choices=(1, 2, 3),
                   help="initial/filtered view (1=Needs You, 2=Agents & Tasks, 3=GPUs & Friction)")
    p.add_argument("--db", help="explicit path to swarm.db (default <data_dir>/swarm.db)")
    p.set_defaults(run=cmd_inbox)

    g = sub.add_parser("go", help="focus a herdr agent, pane, workspace, alias, or unique substring")
    g.add_argument("target", help="agent name, pane_id, workspace_id, alias, or unique substring")
    g.add_argument("--print-only", action="store_true", help="resolve target and print commands without focusing")
    g.add_argument("--json", action="store_true", help="print resolution payload as JSON")
    g.set_defaults(run=cmd_go)
