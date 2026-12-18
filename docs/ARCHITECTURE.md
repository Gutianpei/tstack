# tstack architecture

tstack is a `swarm` command (Python 3.9+, standard library only) plus text files: role prompts,
agent instructions, a memory-repo template, and herdr settings. It runs on macOS and Linux.

## Layout

```
bin/swarm               thin launcher: finds ../lib next to itself (symlinks resolved), runs tstack.cli
lib/tstack/
  util.py               SwarmError, KIT path, time stamps, atomic writes, flock-based file locks
  config.py             settings: load, merge with DEFAULTS, validate; `swarm config`
  agent.py              the agent CLI (default Claude Code): promptless start args, idle states, context use
  herdr.py              every herdr call (workspaces, tabs, panes, two-step agent start, pop-ups)
  tasks.py              task folders, `brief`, `friction`, `metrics`, herdr pop-ups, fail-open DB mirror hook
  messaging.py          coalesced `say` (safe per-target queued prompt) and `wake`
  managers.py           add/remove-manager, up, start-worker, restart
  commands.py           the list of modules that register subcommands
  cli.py                argparse: builds `swarm` from commands.MODULES, maps SwarmError to exit 2
  db.py                 feature: SQLite WAL state (`swarm.db`), `swarm db`, strict read-only `swarm sql`
  inbox.py              feature: read-only curses TUI (`swarm inbox`) and pane focus (`swarm go`)
  memory_db.py          standalone SQLite + FTS5 archive (`memory.db`), zero package imports
  server.py             feature: gpus, run, reserve, release, worktree, storage, disk (docs/server.md)
  gpu.py                GPU discovery backends (nvidia-smi, none), reservation and lock files
  background.py         run a swarm subcommand in the background: tmux or nohup backends
  routine.py            feature: unified daemon (`swarm routine` / `swarm daemon`) and pilot log (docs/routine.md)
  evolve.py             feature: opt-in self-evolution CLI, wedged-worker watchdog, and scheduled wakes (docs/routine.md)
  models.py             feature: capability-aware model catalog, pluggable CLI discovery, telemetry, bounded manager self-switch
  night.py              feature: the night runner (docs/routine.md)
  slack.py              feature: the Slack bridge and its chat Transport (docs/slack.md)
  upkeep.py             feature: backup, restore, weekly review, inventory, suggest-managers, memory (docs/upkeep.md)
  upkeep_snapshot.py    what a backup reads: git checkouts, memory and data folders, unique files
  upkeep_store.py       where a backup goes: disk and s3 stores
  history.py            reads Claude Code transcripts for `swarm suggest-managers`
  memory_tools.py       memory node checks, archiving, bundles, and `swarm memory` CLI wiring to `memory_db.py`
roles/                  first prompts, handoffs, and memory-node templates for managers
claude/                 CLAUDE.md block, concise rules, and skills that install.sh puts in ~/.claude
memory-template/        starting memory repo; git-hooks/pre-commit guards it
herdr/config.toml       herdr sections install.sh appends when missing (including `prefix+i` popup)
docs/                   this file, one page per layer, ADAPTING.md, a sample night-jobs file
tests/                  pytest unit, integration, and clean-room verification suite
SWARM.md                rules every manager and worker follows
install.sh              idempotent installer (bash 3.2+), `--dry-run` to preview
```

Dependencies point one way: `util` <- `config` <- `agent` <- `herdr` <- `tasks` <- `messaging`
<- `managers`. Feature modules (`db`, `inbox`, `models`, `server`, `routine`, `evolve`, `night`, `slack`, `upkeep`)
may import any core module; core modules never statically import a feature module (`tasks.py`
reaches `db` and `models` fail-open via `importlib`, `managers.py` reaches `models` fail-open via
`importlib`, and `routine.py` reaches `db`, `memory_db`, `models`, `evolve`, `server`, and
`slack` via `importlib`). `memory_db.py` has **zero** imports from `tstack` so it can be copied
and run standalone on any machine with Python 3.9+.

## Adding a command module

1. Write `lib/tstack/<feature>.py`. Use `config.section("<feature>")` for settings, `herdr.call`
   for herdr, `tasks.find_task`/`tasks.locked` for task files, `SwarmError` for expected failures.
2. Give it a `register(sub)` that adds its subcommands:

   ```python
   def register(sub):
       p = sub.add_parser("gpus", help="show GPU reservations")
       p.add_argument("--all", action="store_true")
       p.set_defaults(run=cmd_gpus)   # cmd_gpus(args) -> int exit code
   ```

3. In `lib/tstack/commands.py`, add its `from . import <feature>` line and its entry in `MODULES`.
   Lines are separated by blank lines so parallel branches merge cleanly.
4. Optional hooks: `config.VALIDATORS.append(fn)` (`fn(settings) -> problems`) for
   `swarm config check`; `tasks.CHECKS.append(fn)` (`fn() -> problems`) for `swarm check`.
5. Defaults for the feature's settings go in `config.DEFAULTS["<feature>"]` and
   `config.example.json`; path keys go in `config.PATH_KEYS`. Mac-only commands need a fallback.

## Settings

File: `$TSTACK_CONFIG`, else `~/.config/tstack/config.json`. It holds only what you change; every
missing key or section falls back to `config.DEFAULTS` (mirrored in `config.example.json`).
`$SWARM_DIR` overrides `data_dir`. Both variables are passed on to panes that swarm creates.

| Section | Keys |
|---|---|
| top level | `user`, `workspace` (`~/work`), `memory_dir` (`~/tstack-memory`), `data_dir` (`~/tstack-data`), `bin_dir` (`~/.local/bin`) |
| `agent` | `cmd` (`claude`), `herdr_kind` (`claude`), `manager_model`, `worker_model`, `model_flag`, `name_flag`, `extra_args`, `exit_command`, `idle_states`, `context_regex`, `context_reports`, `start_timeout_ms` |
| `swarm` | `overall`, `managers` (written by `swarm add-manager`), `max_workers` |
| `models` | `discover_cmd` (`[]` default; optional argv list for `swarm models check` and daily daemon discovery) |
| `memory` | `db_path` (`""` = `<data_dir>/memory.db`), `rules_dirs`, `claude_transcripts_dir`, `cursor_transcripts_dir`; see [memory-and-inbox.md](memory-and-inbox.md) |
| `inbox` | `just_finished_hours` (`48`), `aliases` (`{}` map of short alias -> agent/workspace name); see [memory-and-inbox.md](memory-and-inbox.md) |
| `server` | `scratch_dir`, `ckpts_dir`, `worktree_root`, `gpu_backend`, `gpu_command`, `gpu_locks`, `gpu_busy_mib`, `reserve_max_hours`, `disk_min_free_gb`, `disk_paths`; see [server.md](server.md) |
| `routine` | loop timing, optional `morning_restart` (`false`), `restart_at` (`80`), `early_restart_at` (`85`), `db_maintenance`, `memory_sync`, `backup_time` (`03:00`), `backup_keep` (`7`), `backup_dir`, notices, scheduled prompts, disk alert, and `night`; see [routine.md](routine.md) |
| `slack` | `channel`, `allowed_users`, `token_file`, `api_base`, `backend`, `poll_seconds`, `notices`, `say_wait_minutes`, `runner`; see [slack.md](slack.md) |
| `upkeep` | `backend` (`disk`/`s3`), `disk_path`, `s3_uri`, `aws_profile`, `backup_time`, `roots`, `skip`, `protected`, size limits, retention, `weekly_day`, `review_owner`, `runner`, `history_dir`; see [upkeep.md](upkeep.md) |

Another agent CLI: set `agent.cmd` and `agent.herdr_kind` to a kind herdr supports, adjust the
flags and `exit_command`, and set `context_regex` to whatever its screen prints about context.
`install.sh` writes the `~/.claude` instructions, skills, and permissions only when `herdr_kind`
is `claude`. [ADAPTING.md](ADAPTING.md) covers this and other swap points.
