# Changelog

All notable changes to tstack are documented in this file.

## [Unreleased]

### Added
- **Capability-Aware Model Catalog, Discovery, Telemetry, and Bounded Manager Self-Switch (`lib/tstack/models.py`):**
  - Central `<data_dir>/models.json` registry with portable Claude Code defaults (`opus`, `sonnet`, `haiku`, honoring `agent.manager_model` and `agent.worker_model`) when absent, never overwriting an existing file.
  - `swarm models`, `swarm models catalog [--compact] [--days N] [--json]`, and compact bounded `## Model catalog` injection into `swarm brief <manager>`.
  - Pluggable CLI model discovery (`swarm models check [--dry-run] [--json]` plus optional once-per-day daemon hook in `routine.py` when `discover_cmd` is configured in `models.json` or `models.discover_cmd` in `config.json`), with family grouping, snapshot shrink/empty-output protection, and locked atomic updates to `needs-you/overall.md` preserving `## Settled` and `## Done` sections.
  - Worker telemetry and miss tracking in `swarm.db`: `swarm start-worker --reason` emits fail-open `model.worker_start` events, `swarm models log-miss` records `model.worker_miss` events (with optional `--escalated-to`), and `swarm models stats [--days N] [--json]` aggregates starts, misses, miss rates, and manager switches.
  - Bounded manager self-switch (`swarm models switch` and top-level alias `swarm model-switch`): enforces `manager.allowed`, blocks `restricted` / `no_self_switch` models unless explicitly enabled, enforces `self_switch_cooldown_hours` (default 24h, `--force` override), writes `models.json` atomically under an exclusive file lock, logs `model.manager_switch` in `swarm.db`, and applies on the manager's next restart (including optional per-manager/per-model context ceilings).

## [0.2.0] - 2026-12-11

### Added
- **SQLite Operational State (`lib/tstack/db.py`):** stdlib SQLite WAL store at `<data_dir>/swarm.db` mirroring tasks, `needs-you` items, GPU/port leases, friction entries, seen-state, key-value metadata, and append-only events fail-open. New commands: `swarm db sync|status|events|seen` and strict read-only `swarm sql` (`mode=ro`, `PRAGMA query_only=ON`, SQLite authorizer blocking `ATTACH`/`VACUUM INTO`/writes, 5s query timeout).
- **Read-Only Inbox TUI & Fast Focus (`lib/tstack/inbox.py`):** `swarm inbox` (bound to `prefix+i` popup in `herdr/config.toml`) with 3 views (`1:Needs You` + pull-only `JUST FINISHED` with bounded `result.md` snippets and `a`/`A` mark-seen, `2:Agents & Tasks`, `3:GPUs & Friction`), quiet daemon heartbeat indicator, `--plain` output, and `swarm go <target>` pane focusing with configurable `inbox.aliases`.
- **Portable Memory & Transcript Archive (`lib/tstack/memory_db.py`):** standalone Python 3.9+ stdlib SQLite + FTS5 archive (`swarm memory sync|status|search|show|export|snapshot` or `python3 lib/tstack/memory_db.py`) indexing memory nodes, swarm docs, rules, and both Claude Code and Cursor transcripts with incremental sync, ingest secret scrubbing, v2 `UNINDEXED` FTS5 metadata columns, cross-table RRF search with per-conversation deduplication and OR/phrase-preserving fallback, `show` default 200-message cap (`--all` to override), single-file `DELETE`-mode atomic `snapshot` with integrity verification, and guarded Markdown `export`.
- **Manager Resume Briefs, Friction Log & Automated Metrics (`lib/tstack/tasks.py`):**
  - `swarm brief <manager> [--max-bytes 8192]` bounded UTF-8 resume digest.
  - `swarm friction [MESSAGE] [--source] [--kind] [--list]` with automatic secret scrubbing.
  - `swarm metrics [--days 7]` deterministic operational metrics report.
- **Unified Daemon Maintenance (`lib/tstack/routine.py`):**
  - `swarm daemon` alias for `swarm routine`.
  - Per-pass `daemon_heartbeat` and `daemon_pid` in `swarm.db` `kv_meta`.
  - Hourly incremental `memory.db` sync and `PRAGMA wal_checkpoint(TRUNCATE)` on `swarm.db`/`memory.db`.
  - Nightly `PRAGMA integrity_check` + atomic `sqlite3.Connection.backup()` + 7-day rotation (skips pruning and saves `.corrupt.db` on corruption).
  - 10-minute `run`-only GPU lease dead-PID probe (`lease.stale` events, read-only on flock files).
  - 10-minute active manager transcript monitor for `Authentication error` / `Model Blocked` outages.
  - Opt-in 10-minute wedged-worker watchdog and hourly `self-evolve.json` scheduled wakes (inactive unless `<data_dir>/self-evolve.json` is enabled and `SWARM_SELF_EVOLVE` is not disabled).
- **Opt-In Self-Evolution & Codebase Audit (experimental, `lib/tstack/evolve.py`, `claude/skills/self-evolve-codebase/SKILL.md`, `self-evolve.example.json`):**
  - `swarm evolve digest|status|watchdog|trigger` CLI for weekly operational/friction/rule-budget digests, opt-in schedule status, read-only or alerting wedged-worker inspection (Claude Code and Cursor transcripts, Linux `/proc` + macOS `ps` fallback, zero auto-kills), and manual schedule triggers.
  - `self-evolve-codebase` skill installed to `~/.claude/skills/self-evolve-codebase/SKILL.md` via `install.sh` for measurement-gated repository audits (audit-only by default; human approval required before opening pull requests).
- **Test Suite & GitHub Actions CI (`tests/`, `.github/workflows/ci.yml`):** unit, integration, installer, and clean-room tests running on Python 3.9–3.12.

### Changed
- **Coalesced `swarm say` (`lib/tstack/messaging.py`):** per-target queue directory (`say-queue/`), brief lock only during readiness check and send, multi-message coalescing, `--background`, `--message-file`, `--max-wait-minutes`, and structured `say.log` / `say-undelivered.jsonl`.
- **Promptless Two-Step Startup (`lib/tstack/agent.py`, `lib/tstack/herdr.py`):** starts herdr agents without an inline prompt and delivers the first prompt via `herdr agent prompt` once booted, with unnamed-agent timeout rescue.
- **Daemon Defaults (`lib/tstack/config.py`, `config.example.json`):** `morning_restart` is now `false` by default (opt-in `"HH:MM"`), `restart_at: 80` and turn-end `early_restart_at: 85` replace the 60% ceiling, and `pilot_log` defaults to `false`.
- **Single-Date Task Slugs (`lib/tstack/tasks.py`):** `swarm new` strips repeated leading `YYYY-MM-DD-` prefixes to prevent doubled-date task IDs.
- **Concise Rules & Updated `SWARM.md`:** trimmed `claude/rules/*.md` for lower boot context and documented 3-tier review guidelines and direct `needs-you` workflow.

## [0.1.0] - 2026-10-01

### Added
- Initial public release of tstack: personal memory repo + git hook + `/resume` & `/curate` skills, multi-manager swarm on herdr, shared-server GPU/worktree/storage layer, routine & night runner, Slack bridge, and upkeep backups.
