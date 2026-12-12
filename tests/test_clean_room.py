"""Public-release hygiene and Python 3.9+ compatibility verification across tracked files and branch commits."""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path
from typing import List, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent

_BINARY_EXTS = {".png", ".gif", ".jpg", ".jpeg", ".webp", ".ico", ".pdf", ".db", ".sqlite"}

# Allowlisted generic documentation/example placeholders only.
_ALLOWED_HOME_USERS = {
    "alice",
    "bob",
    "dev",
    "example",
    "me",
    "runner",
    "runneradmin",
    "ubuntu",
    "user",
    "username",
    "you",
    "yourname",
}
_ALLOWED_SLACK_IDS = {
    "C0123456789",
    "U0123456789",
    "G0123456789",
    "C0000000000",
    "U0000000000",
    "G0000000000",
}

_HOME_PATH_RE = re.compile(r"/(?:home|Users)/([A-Za-z][A-Za-z0-9._-]{1,31})/")
_SLACK_ID_RE = re.compile(r"\b([CUG]0[A-Z0-9]{8,})\b")
_API_TOKEN_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("slack-token", re.compile(r"\b(?:xox[baprs]|xapp)-[A-Za-z0-9-]{8,}\b")),
    ("github-pat", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("gitlab-pat", re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b")),
    ("openai-key", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
]


def _repo_files() -> List[Path]:
    """Return tracked and non-ignored untracked files in the repo."""
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [REPO_ROOT / line for line in proc.stdout.splitlines() if line.strip()]


def _scan_text(label: str, text: str) -> List[str]:
    violations: List[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for match in _HOME_PATH_RE.finditer(line):
            user = match.group(1)
            if user.lower() not in _ALLOWED_HOME_USERS:
                violations.append(f"{label}:{lineno}: hardcoded home path for user {user!r}")
        for match in _SLACK_ID_RE.finditer(line):
            sid = match.group(1)
            if sid not in _ALLOWED_SLACK_IDS:
                violations.append(f"{label}:{lineno}: real-looking Slack ID {sid!r}")
        for kind, pattern in _API_TOKEN_PATTERNS:
            if pattern.search(line):
                violations.append(f"{label}:{lineno}: real-looking {kind}")
    return violations


def test_public_hygiene_files_and_commits() -> None:
    """Verify no personal home paths, Slack IDs, or API tokens appear in tracked files or branch commits."""
    violations: List[str] = []
    for path in _repo_files():
        if not path.is_file() or path.suffix.lower() in _BINARY_EXTS:
            continue
        data = path.read_bytes()
        if b"\x00" in data[:4096]:
            continue
        text = data.decode("utf-8", errors="replace")
        violations.extend(_scan_text(str(path.relative_to(REPO_ROOT)), text))

    # Also scan commit messages on this branch since v0.1.0 base (`f5a7298`) when reachable.
    check_base = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "-q", "f5a7298^{commit}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if check_base.returncode == 0:
        log_proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "log", "f5a7298..HEAD", "--format=%H%n%an <%ae>%n%cn <%ce>%n%B"],
            capture_output=True,
            text=True,
            check=True,
        )
        violations.extend(_scan_text("git-log(f5a7298..HEAD)", log_proc.stdout))

    assert not violations, "Public hygiene violations found:\n" + "\n".join(violations[:30])


def test_python39_ast_compatibility() -> None:
    """Verify every Python file compiles cleanly for Python 3.9 (no PEP 604 runtime unions or match)."""
    py_files = [p for p in _repo_files() if p.is_file() and (p.suffix == ".py" or p.name == "swarm")]
    errors: List[str] = []
    for path in py_files:
        text = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text, filename=str(path), feature_version=(3, 9))
        except SyntaxError as exc:
            errors.append(f"{path.relative_to(REPO_ROOT)}:{exc.lineno}: {exc.msg}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("isinstance", "issubclass"):
                if len(node.args) >= 2 and isinstance(node.args[1], ast.BinOp) and isinstance(node.args[1].op, ast.BitOr):
                    errors.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}: Python 3.10+ union in {node.func.id}()")
    assert not errors, "Python 3.9 compatibility errors:\n" + "\n".join(errors)


def test_memory_db_has_zero_tstack_imports() -> None:
    """memory_db.py must be strictly standalone with zero imports from tstack."""
    path = REPO_ROOT / "lib" / "tstack" / "memory_db.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    bad: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "tstack" or alias.name.startswith("tstack."):
                    bad.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0 or (node.module and (node.module == "tstack" or node.module.startswith("tstack."))):
                bad.append(f"from {'.' * node.level}{node.module or ''}")
    assert not bad, f"memory_db.py must not import tstack: {bad}"
