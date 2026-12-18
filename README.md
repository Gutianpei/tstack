# tstack

tstack runs a team of coding agents for one engineer. It is a `swarm` command (Python 3.9+,
standard library only) plus text files: agent instructions, role prompts, a memory-repo template,
and herdr settings. The agents are Claude Code sessions by default, hosted in
[herdr](https://herdr.dev), a terminal workspace manager for coding agents. It runs on macOS and on
Linux servers. MIT licensed.

![A tour of a tstack swarm: the task list, two managers' workers busy in parallel, and a manager's report](docs/images/tour.gif)

Two layers do the main work, and the rest are optional:

1. **Memory.** A private git repo of notes with one folder ("node") per project, paired with a
   portable SQLite + FTS5 archive (`memory.db`) that indexes your notes, swarm docs, rules, and
   Claude Code + Cursor transcripts for instant search and single-file laptop sync.
2. **Swarm.** Long-lived manager agents, one herdr workspace each. They turn your requests into
   task folders mirrored into SQLite (`swarm.db`), dispatch short-lived workers, verify evidence,
   and surface decisions in a fast read-only `swarm inbox` TUI (`prefix+i`).

On top of these: GPU and storage rules for shared servers, a unified daemon (`swarm routine` /
`swarm daemon`) for context restarts and SQLite health, an overnight runner, a Slack bridge, and
nightly backups.

## What is new in v0.2.0

- **SQLite state & read-only SQL (`swarm.db`):** every task, GPU lease, `needs-you` item, friction
  entry, and daemon event mirrors fail-open into `<data_dir>/swarm.db` (WAL mode). Query live state
  with `swarm db status|events|sync` or strict read-only `swarm sql "SELECT ..."`.
- **Fast read-only inbox TUI (`swarm inbox`, `prefix+i`) & `swarm go`:** 3 views (`1:Needs You` +
  pull-only `JUST FINISHED` with cached `result.md` snippets, `2:Agents & Tasks`, `3:GPUs &
  Friction`), one-keystroke jump to any agent pane, and a quiet daemon heartbeat indicator.
- **Portable `memory.db` (`swarm memory sync|search|show|export|snapshot`):** stdlib SQLite + FTS5
  index over your memory repo, swarm docs, rules, and both Claude Code and Cursor transcripts. Runs
  via `swarm memory` or completely standalone (`python3 lib/tstack/memory_db.py`).
- **Unified daemon (`swarm routine` / `swarm daemon`):** 10-minute context checks (`restart_at: 80%`,
  turn-end `early_restart_at: 85%`, `morning_restart: false` by default), hourly `memory.db` sync
  and WAL checkpoints, nightly `PRAGMA integrity_check` + atomic backup + 7-day rotation, 10-minute
  stale `run`-lease probing, and manager transcript auth/blocked outage monitoring.
- **Resilient operations:** coalesced per-target `swarm say` queuing, promptless two-step herdr
  startup, `swarm brief <manager>` bounded resume digests, `swarm friction`, and `swarm metrics`.
- **Opt-in self-evolution (`swarm evolve` & `self-evolve-codebase` skill, experimental):** strictly opt-in
  (`self-evolve.example.json` ships with `"enabled": false`), adding `swarm evolve digest|status|watchdog|trigger`,
  a 10-minute wedged-worker watchdog (never auto-kills, macOS + Linux CPU probing, Claude Code and
  Cursor transcripts), hourly scheduled wakes with concurrency caps, and the measurement-gated
  `self-evolve-codebase` skill (audit-only by default; human approval before opening pull requests).

See [CHANGELOG.md](CHANGELOG.md) for the full release notes.

## What it looks like

A demo swarm with three managers (`overall`, `web`, `data`) working on two small repos.

**A question waiting on you.** The `tasks` tab in the `overall` workspace. The `web` manager could
not decide how dark mode should work, so it asks, with its recommended answer. Everything else
keeps running.

![The task list: one question waiting on you with a recommended answer, two tasks running](docs/images/tasks-waiting.png)

**Workers in parallel.** The `workers` tab of the `web` workspace: one fresh Claude Code session
per task, each in its own git worktree. Finished workers report what they did and checked; the
sidebar shows every manager and worker and what it is doing.

![Four web workers: three finished with their reports, one still writing CSS](docs/images/web-workers.png)

![The data manager's workers: a forecast, a --region flag and unit tests](docs/images/data-workers.png)

## A day with it

- **You ask.** In the `overall` manager's pane: "the ingest job drops rows with empty ids; fix it
  and add a test." The manager opens a task (`swarm new`), routes it to the `backend` manager, and
  that manager starts a worker in its own git worktree.
- **You do something else.** When the worker finishes, a waiter wakes its manager. The manager
  reads `result.md` (commits, paths, check output), then marks the task done or asks you.
- **Pull, not push.** Press `prefix+i` in herdr to open `swarm inbox`. Open `needs-you` items sit
  on top, recently finished tasks sit below with their `result.md` summary (press `a` to mark seen,
  `Enter` to jump right into the manager's pane).
- **Search anything.** Run `swarm memory search "ingest empty id"` to search your memory notes,
  task results, and past Claude Code + Cursor transcripts in milliseconds.
- **Overnight.** Queue unattended jobs with `swarm night run`. At 03:00 the daemon verifies and
  backs up `swarm.db`, and upkeep backs up unpushed commits, dirty trees, and the memory repo.

## Layers

| Layer | What it adds | Needs | Optional? | Docs |
|---|---|---|---|---|
| Memory & `memory.db` | Notes repo, `/resume` & `/curate` skills, portable SQLite + FTS5 archive | git, Python 3.9+ | No (works without herdr) | [docs/memory-and-inbox.md](docs/memory-and-inbox.md) |
| Swarm & `swarm.db` | Managers, workers, task folders, SQLite state, `swarm inbox` & `swarm go`, coalesced `say`, `brief`, `friction`, `metrics` | herdr | Yes | [SWARM.md](SWARM.md), [docs/memory-and-inbox.md](docs/memory-and-inbox.md) |
| Server | GPU reservations and locks, worker worktrees, storage rule, disk check | `nvidia-smi` for GPUs | Yes | [docs/server.md](docs/server.md) |
| Routine / Daemon | Context restarts, hourly `memory.db` sync & WAL checkpoints, nightly DB backup, lease & outage probes, notices | tmux optional | Yes | [docs/routine.md](docs/routine.md) |
| Night runner | Queue of unattended prompts or tasks, morning report | tmux optional | Yes | [docs/routine.md](docs/routine.md#the-night-runner) |
| Slack bridge | Talk to the swarm from a Slack channel, task notices in threads | a Slack app (bot token) | Yes | [docs/slack.md](docs/slack.md) |
| Upkeep | Nightly backup to disk or S3, restore, weekly review, history scanner, memory tools | `aws` CLI for S3 | Yes | [docs/upkeep.md](docs/upkeep.md) |

Optional layers do nothing until you start or configure them.

## Requirements

- macOS or Linux, `bash` 3.2+, `git`, Python 3.9+ (standard library only, with SQLite FTS5).
- [Claude Code](https://docs.anthropic.com/en/docs/claude-code), logged in. Another agent CLI that
  herdr supports can replace it; see [docs/ADAPTING.md](docs/ADAPTING.md).
- [herdr](https://herdr.dev) for the swarm and everything built on it. Memory and `memory.db` work
  without it.
- Optional: `tmux` (background loops; `nohup` is the fallback), `nvidia-smi` (GPU commands), the
  `aws` CLI (S3 backups), a Slack app (Slack bridge).

## Quick start

```bash
git clone https://github.com/Gutianpei/tstack.git ~/work/tstack && cd ~/work/tstack
./install.sh --dry-run          # preview every change
./install.sh                    # safe to rerun after editing anything in the kit
swarm config check
swarm add-manager overall --role overall --dry-run
swarm add-manager overall --role overall
swarm db sync && swarm memory sync
```

Then open herdr, go to the `overall` workspace (or press `prefix+i` for `swarm inbox`), and talk
to the agent in the `manager` tab. The full walk-through, for macOS and for a Linux server over
SSH, is [GETTING_STARTED.md](GETTING_STARTED.md).

## Repo layout

```
bin/swarm            the command (thin launcher for lib/tstack)
lib/tstack/          Python 3.9+ stdlib package; one module per layer (docs/ARCHITECTURE.md)
claude/              CLAUDE.md block, concise rules, and skills installed to ~/.claude
roles/               first prompts, handoffs, and memory-node templates for managers
memory-template/     starting memory repo
git-hooks/           pre-commit guard for the memory repo
herdr/config.toml    herdr settings install.sh adds (including `prefix+i` for `swarm inbox`)
docs/                architecture, layer guides, memory & inbox guide, adapting guide
tests/               unit, integration, and clean-room test suite (pytest)
SWARM.md             rules every manager and worker follows
CHANGELOG.md         release history
config.example.json  every setting with its default
self-evolve.example.json  opt-in self-evolution schedule config (`enabled: false`)
install.sh           idempotent installer, --dry-run to preview
```

## Commands

Every command takes `-h`.

| Command | Does |
|---|---|
| `swarm init` | Create the data folder, `needs-you/`, and templates (install does this) |
| `swarm config show\|get\|check\|path` | Show, read, or validate settings |
| `swarm new <slug> --owner X --title T --request "..."` | New task folder (single-date slug); prints its path |
| `swarm set <id> <status>` | `waiting-on-you` (`--question --recommend`), `done` (`result.md` + `--verdict`), `dropped` (`--reason`) |
| `swarm verdict <id> "..." --by <name>` | Add a verdict line to a task |
| `swarm list [--all] [--owner X] [--watch 30]` | Tasks by status, questions waiting on you on top |
| `swarm brief <manager> [--max-bytes 8192]` | Bounded manager resume digest (handoff, active tasks, needs-you, model catalog) |
| `swarm models [catalog\|check\|switch\|stats\|log-miss]` | Capability-aware model catalog, pluggable CLI discovery, worker telemetry, and manager self-switch |
| `swarm model-switch <manager> <slug> --reason "..."` | Alias for `swarm models switch` (bounded, cooldown-gated, applies on next restart) |
| `swarm friction [MSG] [--source] [--kind] [--list]` | Log or list harness friction with automatic secret scrubbing |
| `swarm metrics [--days 7]` | Deterministic operational metrics report (tasks, restarts, say, friction) |
| `swarm inbox [--plain] [--view 1\|2\|3]` | Read-only curses TUI: Needs You + Just Finished, Agents & Tasks, GPUs & Friction |
| `swarm go <target> [--print-only] [--json]` | Focus a herdr manager/worker pane or workspace by name or alias |
| `swarm db sync\|status\|events\|seen` | Sync or inspect `<data_dir>/swarm.db` |
| `swarm sql "SELECT ..." [--json]` | Strict read-only SQLite query against `swarm.db` |
| `swarm memory sync\|status\|search\|show\|export\|snapshot` | Portable SQLite + FTS5 archive across memory, swarm docs, rules, and Claude/Cursor chats |
| `swarm memory check\|archive\|backup` | Keep memory nodes small without losing text |
| `swarm check` | Validate task files, reservations, and other modules' state |
| `swarm add-manager` / `remove-manager` / `up` / `start-worker` / `restart` | Manage manager workspaces, workers, and restarts |
| `swarm say <agent> "msg" [--urgent] [--background]` | Coalesced, focus-safe prompt delivery to an agent pane |
| `swarm wake <watched> --to <agent>` | Wait until one agent finishes, then notify another |
| `swarm gpus` / `run` / `reserve` / `release` / `worktree` / `storage` / `disk` | Shared server GPU, worktree, and storage management |
| `swarm routine\|daemon start\|stop\|status\|logs\|check\|once\|loop` | Unified daemon: context restarts, DB checkpoints & backups, probes, opt-in self-evolve watchdog & schedules, notices |
| `swarm evolve digest\|status\|watchdog\|trigger` | Experimental opt-in self-evolution digest, kill-switch/schedule status, wedged-worker inspection, and manual schedule trigger |
| `swarm night run\|run-file\|status\|logs\|stop\|report` | Overnight unattended jobs |
| `swarm slack start\|stop\|status\|logs\|test\|run\|post` | Slack bridge |
| `swarm upkeep run-once\|start\|stop\|status\|restore\|weekly\|inventory` | Backups and weekly review |

## Where things live

| What | Default path | Setting |
|---|---|---|
| This kit | wherever you cloned it | |
| Settings | `~/.config/tstack/config.json` | `$TSTACK_CONFIG` |
| Memory repo | `~/tstack-memory` | `memory_dir` |
| Tasks, `swarm.db`, `memory.db`, handoffs, logs | `~/tstack-data` | `data_dir` (or `$SWARM_DIR`) |
| Your repos | `~/work` | `workspace` |
| Worker worktrees | `<workspace>/<repo>-wt/<slug>` | `server.worktree_root` |
| Scratch and checkpoints | `<workspace>/scratch`, `<workspace>/ckpts` | `server.scratch_dir`, `server.ckpts_dir` |
| Backups | `~/tstack-backups` | `upkeep.disk_path` or `upkeep.s3_uri` |
| The `swarm` link | `~/.local/bin/swarm` | `bin_dir` |
| Agent instructions | `tstack` block in `~/.claude/CLAUDE.md`, `~/.claude/rules/`, `~/.claude/skills/` | |
| herdr settings | `~/.config/herdr/config.toml` | `$HERDR_CONFIG_PATH` |

Every setting and its default is in [config.example.json](config.example.json) and
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#settings). Your settings file holds only what you
change. `TSTACK_CONFIG=/other/config.json swarm ...` runs an isolated swarm; panes swarm creates
inherit it.

## More

- [GETTING_STARTED.md](GETTING_STARTED.md): install, first manager, first task, optional layers,
  troubleshooting, uninstall.
- [SWARM.md](SWARM.md): roles, task flow, 3-tier review guidelines, decision rights, messaging.
- [docs/memory-and-inbox.md](docs/memory-and-inbox.md): `swarm.db`, `swarm sql`, `swarm inbox`,
  `swarm go`, `memory.db`, `swarm brief`, `swarm friction`, and `swarm metrics`.
- [docs/routine.md](docs/routine.md): unified daemon (`swarm routine` / `swarm daemon`), night
  runner, and pilot log.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): modules, dependency DAG, settings, adding commands.
- [docs/ADAPTING.md](docs/ADAPTING.md): adapting to another agent CLI, GPU backend, or chat tool.

License: [MIT](LICENSE).
