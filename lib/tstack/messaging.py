"""Safe prompts between agents (say) with coalesced per-target queuing, and finish waiters (wake)."""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

from . import agent, config, herdr
from .tasks import find_task
from .util import SWARM_BIN, SwarmError, log_stamp

FOCUSED_STILL_SECONDS = 300
POLL_SECONDS = 5
SETTLE_SECONDS = 2
LOCK_WAIT_SECONDS = 30
DEFAULT_WAIT_MINUTES = 30.0
DEFAULT_BG_MAX_WAIT_MINUTES = 240.0


def _safe_target(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def _safe_tmux_target(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


def logs_dir() -> Path:
    path = config.data_dir() / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def queue_dir() -> Path:
    return logs_dir() / "say-queue"


def say_log_path() -> Path:
    return logs_dir() / "say.log"


def undelivered_path() -> Path:
    return logs_dir() / "say-undelivered.jsonl"


def _lock_path(name: str) -> Path:
    return logs_dir() / f".say-{_safe_target(name)}.lock"


@contextlib.contextmanager
def _target_lock(name: str, deadline: float) -> Iterator[bool]:
    """Acquire the per-target lock without blocking past `deadline`."""
    path = _lock_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if time.time() >= deadline:
                    yield False
                    return
                time.sleep(1)
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _log_outcome(outcome: str, name: str, message: str) -> None:
    """Append one outcome line to say.log; a logging failure never stops delivery."""
    words = message.replace("\r", " ").replace("\n", " ")[:80]
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f'[{stamp}] {outcome} to={name} pid={os.getpid()} words="{words}"\n'
    with contextlib.suppress(OSError):
        with say_log_path().open("a", encoding="utf-8") as handle:
            handle.write(line)


def _record_undelivered(name: str, message: str) -> None:
    record = {"date": datetime.now().isoformat(timespec="seconds"), "target": name, "text": message}
    with contextlib.suppress(OSError):
        with undelivered_path().open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")


def _queue_file_pattern(name: str) -> re.Pattern:
    return re.compile(rf"^{re.escape(_safe_target(name))}@(\d+)-(\d+)(?:-(\d+))?\.txt$")


def is_queue_file(path: Path, name: str) -> bool:
    """Return True when `path` is a say-queue file belonging to `name`."""
    try:
        in_dir = path.parent.resolve() == queue_dir().resolve()
    except OSError:
        return False
    return in_dir and _queue_file_pattern(name).fullmatch(path.name) is not None


def pending_queue_files(name: str) -> List[Path]:
    """Return all queued message files for `name`, ordered chronologically."""
    qdir = queue_dir()
    if not qdir.is_dir():
        return []
    pattern = _queue_file_pattern(name)
    found: List[Tuple[int, int, int, str, Path]] = []
    for entry in qdir.iterdir():
        match = pattern.fullmatch(entry.name)
        if not match or not entry.is_file():
            continue
        try:
            mtime_ns = entry.stat().st_mtime_ns
        except OSError:
            continue
        ts = int(match.group(1))
        seq = int(match.group(3) or 0)
        found.append((ts, seq, mtime_ns, entry.name, entry))
    found.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return [item[4] for item in found]


def format_coalesced(messages: List[str]) -> str:
    """Return verbatim text for 1 message, or one combined digest for 2+ queued messages."""
    if len(messages) == 1:
        return messages[0]
    parts = [f"- {msg.strip()}" for msg in messages]
    return f"swarm say: {len(messages)} queued messages:\n\n" + "\n\n".join(parts)


def _send_if_ready(
    name: str,
    message: str,
    deadline: float,
    urgent: bool,
    last_screen: Optional[str],
    queue_file: Optional[Path] = None,
) -> Tuple[str, str]:
    """Take the per-target lock briefly, re-check readiness, coalesce any queued messages, and send."""
    with _target_lock(name, min(deadline, time.time() + LOCK_WAIT_SECONDS)) as held:
        if not held:
            return "retry", message
        if queue_file is not None and not queue_file.exists():
            return "already-consumed", ""
        found = herdr.agent_named(name)
        if found is None:
            raise SwarmError(f"no live agent named {name}")
        if found.get("focused") and not urgent and last_screen is not None and herdr.screen(name) != last_screen:
            return "retry", message
        if not agent.is_idle(found.get("agent_status")):
            return "retry", message
        consumed: List[Path] = []
        payload = message
        if queue_file is not None:
            files = pending_queue_files(name)
            if queue_file not in files and queue_file.exists():
                files.append(queue_file)
            messages: List[str] = []
            for qpath in files:
                try:
                    messages.append(qpath.read_text(encoding="utf-8"))
                    consumed.append(qpath)
                except OSError:
                    continue
            if not consumed:
                return "already-consumed", ""
            payload = format_coalesced(messages)
        herdr.prompt(name, payload)
        for qpath in consumed:
            with contextlib.suppress(OSError):
                qpath.unlink()
        time.sleep(SETTLE_SECONDS)
        return "sent", payload


def say(
    name: str,
    message: str,
    urgent: bool = False,
    wait_minutes: float = DEFAULT_WAIT_MINUTES,
    max_minutes: Optional[float] = None,
    queue_file: Optional[Path] = None,
) -> bool:
    """Prompt an agent once it is idle and the user is not using its pane.

    Waiters do not hold the per-target lock while polling, so urgent messages are not stuck
    behind non-urgent waiters, and queued background messages coalesce into a single digest.
    """
    start = time.time()
    cap_minutes = wait_minutes if max_minutes is None else max_minutes
    deadline = start + cap_minutes * 60
    notice_seconds = max(wait_minutes * 60, 60.0)
    next_notice = start + notice_seconds
    outcome = "error"
    logged_message = message
    try:
        last_screen: Optional[str] = None
        still_since, calm = time.time(), 0
        while time.time() < deadline:
            if queue_file is not None and not queue_file.exists():
                outcome = "coalesced"
                return True
            if time.time() >= next_notice:
                _log_outcome("still-waiting", name, message)
                next_notice += notice_seconds
            found = herdr.agent_named(name)
            if found is None:
                outcome = "no-agent"
                raise SwarmError(f"no live agent named {name}")
            if found.get("focused") and not urgent:
                now_screen = herdr.screen(name)
                if now_screen != last_screen:
                    last_screen, still_since = now_screen, time.time()
                if time.time() - still_since < FOCUSED_STILL_SECONDS:
                    calm = 0
                    time.sleep(POLL_SECONDS)
                    continue
            calm = calm + 1 if agent.is_idle(found.get("agent_status")) else 0
            if calm >= 3:
                status, sent_text = _send_if_ready(
                    name, message, deadline, urgent, last_screen, queue_file=queue_file
                )
                if sent_text:
                    logged_message = sent_text
                if status == "sent":
                    outcome = "sent"
                    return True
                if status == "already-consumed":
                    outcome = "coalesced"
                    return True
                calm = 0
            time.sleep(POLL_SECONDS)
        outcome = "not-sent"
        _record_undelivered(name, message)
        return False
    finally:
        _log_outcome(outcome, name, logged_message)


def _enqueue_background(args: argparse.Namespace) -> int:
    """Write a queued message file and launch a detached sender for coalesced delivery."""
    target = args.agent
    safe_file = _safe_target(target)
    safe_tmux = _safe_tmux_target(target)
    qdir = queue_dir()
    qdir.mkdir(parents=True, exist_ok=True)
    base_stamp = f"{int(time.time())}-{os.getpid()}"
    stamp, seq = base_stamp, 0
    path = qdir / f"{safe_file}@{stamp}.txt"
    while path.exists():
        seq += 1
        stamp = f"{base_stamp}-{seq}"
        path = qdir / f"{safe_file}@{stamp}.txt"
    tmp_path = qdir / f".tmp-{safe_file}@{stamp}.txt"
    tmp_path.write_text(args.message, encoding="utf-8")
    os.replace(tmp_path, path)

    cmd = [sys.executable, str(SWARM_BIN), "say", target, "--message-file", str(path)]
    if args.urgent:
        cmd.append("--urgent")
    if args.wait_minutes is not None:
        cmd += ["--wait-minutes", f"{args.wait_minutes:g}"]
    if args.max_wait_minutes is not None:
        cmd += ["--max-wait-minutes", f"{args.max_wait_minutes:g}"]
    elif args.wait_minutes is None:
        cmd += ["--max-wait-minutes", f"{DEFAULT_BG_MAX_WAIT_MINUTES:g}"]

    env = dict(os.environ)
    env["TSTACK_CONFIG"] = str(config.config_path())
    env["SWARM_DIR"] = str(config.data_dir())

    if shutil.which("tmux"):
        session = f"tstack-say-{safe_tmux}-{stamp}"
        shell = (
            f"TSTACK_CONFIG={shlex.quote(env['TSTACK_CONFIG'])} "
            f"SWARM_DIR={shlex.quote(env['SWARM_DIR'])} "
            + " ".join(shlex.quote(part) for part in cmd)
        )
        done = subprocess.run(["tmux", "new-session", "-d", "-s", session, shell], capture_output=True, text=True)
        if done.returncode == 0:
            print(f"queued for {target} in tmux session {session}; log {say_log_path()}")
            return 0
    with open(say_log_path(), "a", encoding="utf-8") as handle:
        subprocess.Popen(cmd, stdout=handle, stderr=handle, stdin=subprocess.DEVNULL, start_new_session=True, env=env)
    print(f"queued for {target} in background; log {say_log_path()}")
    return 0


def cmd_say(args: argparse.Namespace) -> int:
    if (args.message is None) == (args.message_file is None):
        raise SwarmError("give exactly one of message or --message-file")
    queued_file: Optional[Path] = None
    msg_file = Path(args.message_file) if args.message_file else None
    if msg_file is not None:
        queued = is_queue_file(msg_file, args.agent)
        try:
            args.message = msg_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            if queued and not args.background:
                _log_outcome("coalesced", args.agent, f"(already consumed {msg_file.name})")
                return 0
            raise SwarmError(f"cannot read {msg_file}: file not found")
        except OSError as error:
            raise SwarmError(f"cannot read {msg_file}: {error}")
        if queued:
            queued_file = msg_file
    wait = args.wait_minutes if args.wait_minutes is not None else DEFAULT_WAIT_MINUTES
    cap = args.max_wait_minutes if args.max_wait_minutes is not None else wait
    if args.background:
        if msg_file is not None:
            with contextlib.suppress(OSError):
                msg_file.unlink()
        return _enqueue_background(args)
    try:
        sent = say(args.agent, args.message, args.urgent, wait, max_minutes=cap, queue_file=queued_file)
    finally:
        if msg_file is not None and queued_file is None:
            with contextlib.suppress(OSError):
                msg_file.unlink()
    if not sent and queued_file is not None:
        with contextlib.suppress(OSError):
            queued_file.unlink()
    if sent:
        return 0
    print(f"{args.agent} stayed busy for {cap:g} min; not sent. Put the note in the task file.",
          file=sys.stderr)
    return 1


def cmd_wake(args: argparse.Namespace) -> int:
    """Wait until the watched agent finishes its turn (or writes result.md), then tell another agent."""
    result = find_task(args.task).result if args.task else None
    time.sleep(float(os.environ.get("WAKE_DELAY", "15")))
    seen_working, settled, blocked_told = False, 0, False
    deadline = time.time() + args.hours * 3600
    why = "timed out"
    while time.time() < deadline:
        if result is not None and result.exists():
            why = f"wrote {result}"
            break
        found = herdr.agent_named(args.watched)
        if found is None:
            why = "is gone (exited or lost its name); read its pane"
            break
        status = found.get("agent_status")
        if status == "working":
            seen_working, settled = True, 0
        elif status == "blocked":
            settled = 0
            if not blocked_told:
                blocked_told = True
                say(args.to, f"swarm: {args.watched} is blocked on an approval or question dialog ({args.note}). "
                             f"Check with: herdr agent read {args.watched} --source visible")
        elif agent.is_idle(status):
            settled += 1
            if settled >= 3 and (seen_working or settled >= 20):
                why = "finished its turn without result.md" if result else "finished its turn"
                break
        time.sleep(15)
    message = f"swarm: {args.watched} {why} ({args.note})."
    if args.task:
        message += f" Task {args.task}: check result.md, then set a verdict."
    print(f"{log_stamp()} {message}")
    say(args.to, message, wait_minutes=120)
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("say", help="prompt an agent once it is idle and you are not typing in it")
    p.add_argument("agent")
    p.add_argument("message", nargs="?")
    p.add_argument("--message-file", help="read the message from this file and delete it after delivery")
    p.add_argument("--background", action="store_true", help="queue and deliver in a detached background sender")
    p.add_argument("--urgent", action="store_true", help="do not wait while the user has the pane focused")
    p.add_argument("--wait-minutes", type=float, default=None, help="wait minutes (default 30)")
    p.add_argument("--max-wait-minutes", type=float, default=None, help="hard timeout in minutes")
    p.set_defaults(run=cmd_say)

    p = sub.add_parser("wake", help="wait until <watched> finishes, then tell --to <agent>")
    p.add_argument("watched")
    p.add_argument("--to", required=True)
    p.add_argument("--task")
    p.add_argument("--note", default="")
    p.add_argument("--hours", type=float, default=24)
    p.set_defaults(run=cmd_wake)
