# The unified daemon (`swarm routine` / `swarm daemon`), pilot log, and night runner

Three helpers that keep a swarm healthy without you watching it:

- **The unified daemon** (`swarm routine` or its alias `swarm daemon`): an always-on loop. It
  restarts managers when their context gets heavy (with optional morning restarts), keeps `swarm.db`
  and `memory.db` fresh and backed up, probes for stale `run` GPU leases and manager transcript
  auth/blocked outages, sends scheduled prompts, raises low-disk alerts, and updates herdr pop-ups
  and sidebar labels.
- **The pilot log** (`swarm pilot-log`): optional manual daily table (for deterministic automated
  metrics, prefer `swarm metrics`).
- **The night runner** (`swarm night`): a queue of prompts or tasks that fresh headless agent
  sessions work through overnight, with a report waiting in the morning.

Code: `lib/tstack/routine.py`, `lib/tstack/evolve.py`, `lib/tstack/night.py`, `lib/tstack/background.py`.

## Setup

Python 3.9+, herdr, and the agent CLI (Claude Code by default). `tmux` is optional (`nohup` is the
fallback).

```bash
swarm daemon check                # each manager's state, context use, and config problems
swarm daemon once --dry-run       # preview one pass without changing state
swarm daemon start                # run the loop in the background
swarm daemon status               # running?, heartbeat, nightly DB check, stale leases, outages
```

Every `swarm daemon ...` command is identical to `swarm routine ...`. Only one loop runs at a time
(enforced via lock file).

## Commands

| Command | What it does |
|---|---|
| `swarm daemon start` | Start the loop in the background (`tmux` or `nohup`, session `routine.session`) |
| `swarm daemon stop` | Stop it, whichever backend started it |
| `swarm daemon status` | Running state, `daemon_heartbeat`, last pass, morning restart config, pending restarts, nightly integrity/backup status, stale lease count, active outages, last model check date (if configured), recent log |
| `swarm daemon logs [-n N] [-f]` | Tail `<data_dir>/logs/routine.log` |
| `swarm daemon check` | Read-only table of manager status, context use, quiet time, and config validation |
| `swarm daemon once [--dry-run] [--morning] [--hourly]` | Run one pass now; `--dry-run` changes nothing |
| `swarm daemon loop` | Run the loop in the foreground (used by `start` and systemd/launchd services) |
| `swarm pilot-log [show\|add]` | Optional daily manual log |
| `swarm evolve digest\|status\|watchdog\|trigger` | Opt-in self-evolution digest, schedule status, wedged-worker watchdog, and manual schedule trigger |
| `swarm night run\|run-file\|status\|logs\|stop\|report` | Overnight unattended job queue |

## What one pass does

Every `interval_seconds` (default 60s):

1. **Heartbeat.** Writes `daemon_heartbeat` and `daemon_pid` into `swarm.db` `kv_meta` (fail-open).
   `swarm inbox` displays a quiet `daemon:HH:MM` timestamp in its header from this key.
2. **Optional morning restart.** Off by default (`morning_restart: false`). Set to `"06:00"` (any
   `"HH:MM"`) to enable daily morning restarts of all managers, with `overall` last.
3. **10-minute checks (`check_every_minutes`, default 10):**
   - **Context ceilings:** marks a manager due for restart when context use reaches `restart_at`
     (default `80%`).
   - **GPU lease probe (`run` leases only):** checks `swarm.db` `gpu_leases` whose `note` starts
     with `run` on the local host for dead PIDs. Logs deduped `lease.stale` events in `swarm.db`
     without touching kernel `flock` lock files or lease JSONs. (`swarm reserve` leases store the
     short-lived CLI PID and are intentionally skipped.)
   - **Manager transcript outage monitor:** inspects active managers' transcripts for
     `Authentication error` or `Model Blocked` errors, logs deduped `agent.transcript_error` events
     in `swarm.db`, and alerts `overall` once per outage wave.
   - **Opt-in wedged-worker watchdog:** inactive by default; runs only when `<data_dir>/self-evolve.json`
     exists with `"enabled": true` and `SWARM_SELF_EVOLVE` is not disabled. Alerts owning managers
     via non-blocking `swarm say --background` when a working worker pane has an unchanged
     transcript and normalized screen for 30 minutes, or its coding-agent PID holds >= 90% CPU for
     20 minutes with an unchanged transcript (reads Linux `/proc/<pid>/stat` utime+stime only,
     falling back to `ps -o pcpu=` on macOS; inspects both Claude Code and Cursor transcripts;
     never auto-kills).
   - **Scheduled prompts and disk alert.**
4. **Waiting for a safe moment:**
   - Standard restart (`restart_at`, default 80%): waits until the manager is idle, no question
     dialog is open, and its screen has been unchanged for `quiet_minutes` (default 10).
   - **Turn-end early restart (`early_restart_at`, default 85%):** non-morning restarts at or above
     `early_restart_at` skip the `quiet_minutes` wait once the manager stays continuously idle
     across two watch passes at least 50 seconds apart with no question dialog open.
5. **Hourly maintenance (every 60 minutes):**
   - Incrementally syncs `memory.db` if the file already exists and `memory_sync` is true.
   - Runs `PRAGMA wal_checkpoint(TRUNCATE)` on `swarm.db` (and `memory.db` if present).
   - **Opt-in `self-evolve.json` scheduled wakes:** active only when `<data_dir>/self-evolve.json`
     is enabled. Seeds a first-boot baseline so daemon restarts never trigger a burst, respects
     `max_concurrent_workers`, and wakes schedule owners via non-blocking `swarm say --background`.
   - **Optional daily model discovery:** runs at most once per calendar day (tracked in `swarm.db`
     `kv_meta['models.last_check_date']`) when `discover_cmd` is configured in `<data_dir>/models.json`
     or `models.discover_cmd` in `config.json`. Diffs discovered model families against the saved
     snapshot and appends new families to `<data_dir>/needs-you/overall.md` without overwriting
     `## Settled` or `## Done` sections. Fail-open and disabled by default when `discover_cmd` is empty.
6. **Nightly DB verify & backup (once per day after `backup_time`, default `03:00`):**
   - Runs `PRAGMA integrity_check` on `swarm.db`.
   - Performs an atomic `sqlite3.Connection.backup()` + `fsync` into `<data_dir>/backups/db/swarm-YYYYMMDD.db`
     (or `routine.backup_dir`) and prunes backups older than `backup_keep` (default 7).
   - If `integrity_check` fails, records a `db.integrity_error` event, writes
     `swarm-YYYYMMDD.corrupt.db`, alerts `overall`, and **skips pruning** so good backups stay intact.
7. **Task notices:** updates herdr pop-ups and sidebar labels (`herdr_notices: true`), plus Slack
   notices when `slack.notices` is `"routine"`.

State lives in `<data_dir>/routine-state.json`.

## Reading context use & question dialogs

`context_source` chooses `screen` (regex over the visible pane), `transcript` (last main-thread
assistant token usage in `~/.claude/projects/.../*.jsonl` divided by `context_window_tokens`), or
`auto` (screen first, then transcript). A manager with herdr status `blocked` or a match of
`question_regex` in the last 15 lines is never restarted.

## Opt-in self-evolution (`swarm evolve`, experimental)

Self-evolution is strictly opt-in: nothing runs until you copy `self-evolve.example.json` to
`<data_dir>/self-evolve.json` and set `"enabled": true`. Set `SWARM_SELF_EVOLVE=0` (or `false`,
`no`, `off`) to pause immediately without editing the file.

```bash
swarm evolve status                     # opt-in switch, schedules, and tracked watchdog panes
swarm evolve digest --days 7            # tasks, friction clusters, events, rule/doc byte budgets
swarm evolve watchdog                   # read-only wedged-worker check (add --alert to notify)
swarm evolve trigger weekly-swarm-digest --dry-run
```

CLI commands and the daemon share `<data_dir>/routine-state.json` and merge `self_evolve_schedules`
and `watchdog_panes` cleanly so manual triggers and watchdog alerts are never clobbered by daemon
ticks.

## The night runner

Queue work during the day; the runner executes jobs inside `window_start`..`window_end` (default
`22:00`..`07:00`) one job at a time using headless agent sessions, with optional `--verify` command
retries up to `max_attempts`, and writes a morning report at `<data_dir>/night/report.md`. Sample
jobs file: [`night-jobs.example.json`](night-jobs.example.json).

## Settings

All keys live under `routine` (`swarm config get routine`):

| Key | Default | Meaning |
|---|---|---|
| `backend` | `auto` | `tmux`, `nohup`, or `auto` |
| `session` | `tstack-routine` | tmux session / pid-file name |
| `interval_seconds` | `60` | Time between passes |
| `morning_restart` | `false` | Optional daily restart time (`false` = off, or `"HH:MM"`) |
| `restart_at` | `80` | Context % ceiling for standard quiet restart (`0` disables) |
| `early_restart_at` | `85` | Context % ceiling for turn-end early restart (2 idle passes >= 50s apart) |
| `check_every_minutes` | `10` | Interval for context check, GPU probe, transcript probe, scheduled prompts, disk alert |
| `quiet_minutes` | `10` | Unchanged-screen wait for standard restarts |
| `context_source` | `auto` | `auto`, `screen`, or `transcript` |
| `transcript_dir` | `~/.claude/projects` | Claude Code transcript root for context & outage checks |
| `context_window_tokens` | `200000` | Denominator for transcript context % |
| `db_maintenance` | `true` | Enable heartbeat, hourly WAL checkpoints, nightly verify/backup, and probes |
| `memory_sync` | `true` | Enable hourly incremental `memory.db` sync (when `memory.db` exists) |
| `backup_time` | `"03:00"` | Local time after which nightly `swarm.db` verify + backup runs |
| `backup_keep` | `7` | Number of daily `swarm-YYYYMMDD.db` backups to retain |
| `backup_dir` | `""` | Override backup directory (default `<data_dir>/backups/db`) |
| `herdr_notices` | `true` | herdr task pop-ups and sidebar labels |
| `pilot_log` | `false` | Ask `overall` for a manual pilot-log row after morning restarts |
| `scheduled_prompts` | `[]` | Periodic messages sent to named agents |
| `disk_alert` | `{"enabled": true, "agent": "", "every_hours": 24}` | Low-disk herdr pop-up + manager alert |
| `night.*` | see `config.example.json` | Night runner window, headless args, retries, model, and report target |

## Optional: run as a service

Run `swarm daemon loop` under `launchd` (macOS) or `systemd --user` (Linux) instead of
`swarm daemon start`. Make sure `PATH` includes `herdr`, your agent CLI, `git`, and `~/.local/bin`.
