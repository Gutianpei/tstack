# Swarm rules

The swarm is a set of coding agents in herdr: one user, one overall manager, domain managers,
and short-lived workers. You give direction and answer decisions; agents carry context, run tasks,
check evidence, and track state so you never copy context between chats by hand.

## Who is who

| Agent | Lives | Does |
|---|---|---|
| Overall manager (`overall`) | herdr workspace `overall`, tab `manager` | Turns requests into tasks, routes to owning managers, checks cross-manager overlap, runs the swarm. No domain work. |
| Domain manager (`<name>`) | workspace `<name>`, tab `manager` | Owns one area (one or more memory nodes). Plans tasks, starts workers, verifies evidence, asks you decisions. |
| Worker (`<manager>-w<n>`) | workspace `<manager>`, tab `workers`, 2x2 grid | One fresh session per task. Executes `task.md`, writes `result.md` once, stops. |
| Subagents | inside any session | Bounded searches and edits. Never start swarm agents or ask the user. |

You can talk to any manager directly at any time.

## How a task moves

1. You ask a manager for something.
2. It runs `swarm new <slug> --owner <manager> --title "..." --request "<your words>"`.
3. The owner fills in Reading, Scope, Touches, Acceptance checks in `task.md`, sets `running`.
4. The owner starts a worker: `swarm start-worker <manager> --task <id> [--cwd <worktree>]`.
   A background waiter wakes the manager when the worker finishes, writes `result.md`, or hits a
   permission dialog.
5. The manager verifies the evidence in `result.md` (commits, paths, check output), then runs
   `swarm set <id> done --verdict "..."`, or escalates with `waiting-on-you`.
6. Open decisions and recently finished tasks appear in `swarm inbox` (`prefix+i` in herdr) and
   `swarm list --watch 30`. Running work stays silent.

Statuses: `open`, `running`, `waiting-on-you` (needs `--question` and `--recommend`), `done`
(needs `result.md` and `--verdict`), `dropped` (needs `--reason`). No task is ever deleted.
Every task write mirrors fail-open into `<data_dir>/swarm.db`.

Who writes what: only the owning manager edits `task.md`; only the worker writes `result.md`,
once; a manager above may add a line with `swarm verdict`. Managers never inflate a worker's claims.

## Decision rights & `needs-you`

Managers decide alone:
- Technical approach, parameters, and architecture inside the agreed scope.
- Workers, subagents, tests; local worktrees, branches, and commits; retries.
- Their own workers' technical questions.

Act first, tell the user at once:
- Stopping a runaway job; restarting a crashed local dev service.

Ask the user first, one question at a time, with a recommended answer:
- Scope or direction changes, and subjective verdicts.
- Spending money or new cloud compute.
- Pushing branches; opening, commenting on, or merging PRs; deploys.
- Deleting data, schema changes, new dependencies.
- Sending code, data, or logs to a third party.

Record a decision via `swarm set <id> waiting-on-you --question "..." --recommend "..."`, or write
directly to `<data_dir>/needs-you/<slug>.md` (one item per file) when no task owns the question.
An open question pauses only its own task.

## 3-tier review guidelines

Match verification weight to blast radius so routine changes move fast while risky changes get a
thorough second look:

- **Tier 0 (docs, tests, formatting, or unchanged code):** automated checks and CI only.
- **Tier 1 (normal code, CLI, harness/scripts):** 1 independent review pass (prefer a fresh
  session or second model family) plus at most 1 fix-diff pass; escalate to the user on a 3rd failure.
  Blocking findings require run-verified evidence (command plus failing output).
- **Tier 2 (protected data paths, CI/workflows, production deploys, irreversible mutations):**
  independent review pass plus a concise diff summary for the user's approval gate.

## Shared resources

- **Git:** one agent per checkout. Every worker that edits code gets its own worktree
  (`swarm worktree add <repo> <slug> --task <id>`). Stage paths explicitly. Never `git checkout` or
  `git stash` in a shared tree.
- **Ports:** dev services use distinct ports; record them in Touches.
- **GPUs:** hold them with `swarm run --task <id> --gpus N -- <cmd>` or `swarm reserve`; never pick
  GPUs by hand on a shared machine. `swarm gpus` shows who holds what.
- **Storage:** scratch, checkpoints, caches, and worktrees go where `swarm storage` says
  (`<data_dir>/rules/storage.md`), never `/tmp`. Check `swarm disk` before large writes.
- **Long jobs:** over ~10 minutes, run detached (`tmux` or `nohup`) with a log under
  `<data_dir>/logs/`.

## Sessions, resume briefs, and restarts

- Workers get one session per task. Free the pane after: `swarm say <worker> /exit`.
- On resume (after a restart or fresh boot), managers run `swarm brief <manager>` to pull a bounded
  (<= 8 KB) digest of their handoff, active tasks, open `needs-you` items, and held GPUs.
- Managers restart instead of compacting when context crosses `routine.restart_at` (default 80%,
  early turn-end restart at `early_restart_at` = 85%). Morning restarts are optional and off by
  default (`routine.morning_restart: false`).
- `swarm restart <name>` asks for `<data_dir>/handoffs/<name>.md`, quits the agent, and starts a
  fresh session with two-step promptless startup so pane boot never drops the first prompt.

## Messaging, inbox, memory, and metrics

- **Safe messaging (`swarm say`):** herdr types into panes like a keyboard. Always use
  `swarm say <agent> "<sender>: <message>"`: it waits for idle and focus safety (5 minutes still
  screen), coalesces queued messages per target, and logs outcomes to `<data_dir>/logs/say.log`.
  Use `--urgent` to skip the focus wait, or `--background` to return immediately. Workers never
  message each other.
- **Inbox & jump (`swarm inbox`, `swarm go`):** press `prefix+i` in herdr or run `swarm inbox` for
  a read-only dashboard of open `needs-you` items, recently finished tasks (pull-only, no push
  alert fatigue), agents/tasks, and GPUs/friction. Press `Enter` or `g` (or `swarm go <target>`)
  to focus a pane directly.
- **Portable memory (`swarm memory sync|search|show|export|snapshot`):** indexes memory nodes,
  swarm docs, rules, and Claude Code + Cursor transcripts into `<data_dir>/memory.db` (FTS5).
- **Friction & metrics:** log harness snags with `swarm friction "<note>" --source <agent>`; run
  `swarm metrics --days 7` for deterministic weekly operational metrics; inspect state with
  `swarm db status|events` or read-only `swarm sql "SELECT ..."`.
- **Opt-in self-evolution (`swarm evolve`):** inactive by default. Copy `self-evolve.example.json`
  to `<data_dir>/self-evolve.json` and set `"enabled": true` to enable the daemon's 10-minute
  wedged-worker watchdog (alerts owning managers via non-blocking `swarm say --background`, never
  auto-kills) and hourly scheduled wakes (for example weekly `swarm evolve digest` or biweekly
  `self-evolve-codebase` read-only audits). Set `SWARM_SELF_EVOLVE=0` to pause immediately.
