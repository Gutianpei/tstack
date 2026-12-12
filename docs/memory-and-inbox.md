# SQLite state (`swarm.db`), Inbox TUI, and Portable Memory (`memory.db`)

v0.2.0 adds three stdlib-only capabilities that make a multi-agent swarm fast to inspect, easy to
search, and portable across machines:

1. **`swarm.db`** (`lib/tstack/db.py`): SQLite WAL operational mirror of tasks, `needs-you` items,
   GPU/port leases, friction entries, seen-state, and daemon events, plus strict read-only `swarm sql`.
2. **`swarm inbox` & `swarm go`** (`lib/tstack/inbox.py`): a fast read-only curses TUI (bound to
   `prefix+i` in herdr) and one-command pane focus.
3. **`memory.db`** (`lib/tstack/memory_db.py`): a standalone SQLite + FTS5 archive across your
   memory repo, swarm docs, rules, and Claude Code + Cursor transcripts.

## `swarm.db` & `swarm sql`

Tasks and handoffs remain plain Markdown files under `<data_dir>/tasks/` so agents and git tools
can read them directly. Every task write (`swarm new`, `swarm set`, `swarm verdict`), GPU lease
change (`swarm reserve`, `swarm run`, `swarm release`), and `swarm friction` write mirrors
fail-open into `<data_dir>/swarm.db`.

```bash
swarm db sync                     # rebuild/refresh swarm.db from Markdown/JSON files
swarm db status                   # schema version, row counts, daemon heartbeat
swarm db events --limit 30        # recent append-only events (task.*, lease.stale, agent.transcript_error)
swarm db seen <task-id> [...]     # mark finished tasks as seen in the inbox
swarm sql "SELECT id, owner, status FROM tasks ORDER BY updated_at DESC LIMIT 10"
swarm sql --json "SELECT * FROM gpu_leases"
swarm sql "SELECT kind, count(*) AS n FROM friction GROUP BY kind"
```

`swarm sql` opens the database read-only (`mode=ro`), enables `PRAGMA query_only=ON`, installs a
SQLite authorizer that rejects writes, `ATTACH`, and `VACUUM INTO`, and aborts any query exceeding
5 seconds via `set_progress_handler`.

## `swarm inbox` & `swarm go`

Press `prefix+i` in herdr (configured by `herdr/config.toml`) or run `swarm inbox`:

```bash
swarm inbox                       # interactive curses TUI
swarm inbox --plain               # non-interactive plain text snapshot
swarm inbox --view 2              # open directly on Agents & Tasks (1, 2, or 3)
```

Views:
- **`1:Needs You`:** open `needs-you` items (with question & recommended answer) followed by
  `JUST FINISHED` tasks from the last `inbox.just_finished_hours` (default 48h). Each finished task
  shows its cached summary snippet from `result.md` (read with a 32 KB cap). Press `a` to mark the
  selected finished task seen or `A` to mark all seen. Pull-only: no push sounds or pop-up storms.
  If a seen task is later updated/reopened, it automatically re-surfaces.
- **`2:Agents & Tasks`:** live herdr agents plus active tasks.
- **`3:GPUs & Friction`:** active GPU leases plus recent `swarm friction` entries.

Keys: `1`/`2`/`3` or `Tab` switch views, `j`/`k` or arrows move selection, `Enter` or `g` focuses
the selected agent/manager pane via `swarm go`, `r` refreshes, `q` quits. The top bar displays a
quiet `daemon:HH:MM` heartbeat whenever the daemon is running.

Jump directly from any shell with `swarm go`:

```bash
swarm go backend                  # focus herdr agent or workspace `backend`
swarm go be                       # resolves custom aliases from config `inbox.aliases`
swarm go backend --print-only     # print the resolved herdr focus command without executing it
```

## Portable `memory.db`

`memory.db` indexes:
- Your memory repo Markdown files (`source="memory"`),
- Swarm docs, handoffs, task specs, results, and `needs-you` files (`source="swarm"`),
- Rule directories (`source="rules"`, defaults `~/.claude/rules`, `~/.cursor/rules`, plus
  `<workspace>/.cursor/rules` when present),
- Claude Code JSONL transcripts (`~/.claude/projects/**/*.jsonl`), and
- Cursor agent transcripts (`~/.cursor/projects/*/agent-transcripts/**/*.jsonl` and
  `compaction/*.md`).

```bash
swarm memory sync                 # incremental sync (skips unchanged size+mtime files)
swarm memory sync --prune         # also drop rows whose source files were deleted
swarm memory status               # doc/conversation counts, FTS5 status, DB size
swarm memory search "checkpoint" --limit 10
swarm memory show <doc_id|path|conversation_id>         # chats default to 200 messages
swarm memory show <conversation_id> --all               # show every message in a chat
swarm memory snapshot ~/Desktop/memory-snapshot.db      # atomic single-file DELETE-mode DB
swarm memory export ~/exported-memory                   # safe Markdown export to an empty dir
```

`lib/tstack/memory_db.py` has **zero** imports from `tstack`. You can copy that single file to any
laptop with Python 3.9+ and query a snapshot directly:

```bash
python3 memory_db.py search --db ~/Desktop/memory-snapshot.db "checkpoint"
python3 memory_db.py show --db ~/Desktop/memory-snapshot.db <id> --all
```

Search and safety guards:
- Search excludes metadata columns (`doc_key`, `node_or_owner`, `conv_id`, `role` are `UNINDEXED`),
  deduplicates chat hits to the single best-scoring message per conversation, merges cross-table
  `--scope all` results with Reciprocal Rank Fusion (`k=60`, curated docs winning ties), and
  preserves `OR`/`AND`/`NOT` operators and quoted phrases on query-sanitizer fallback.
- Common secrets (API keys, Bearer tokens, URL credentials, and private keys) are redacted on
  ingest across documents, chat messages, and conversation previews (and on v1-to-v2 upgrades).
- `show` caps conversations at 200 messages by default (`--limit N` or `--all` overrides; documents
  and `export --include-chats` remain untruncated).
- Deleted source files are preserved in `memory.db` by default so historical notes and pruned
  transcripts remain searchable (pass `--prune` to remove them).
- `snapshot` builds a `DELETE`-journal VACUUMed copy, verifies `PRAGMA integrity_check` and FTS5
  integrity, removes any temporary sidecar files, `fsync`s, and atomically replaces the destination.
- `export` refuses to write into a non-empty directory or any directory overlapping live source trees.

## Resume briefs, friction log, and automated metrics

- **`swarm brief <manager> [--max-bytes 8192]`:** prints a bounded UTF-8 digest for a freshly
  booted or resumed manager (latest handoff, active/waiting tasks, open `needs-you`, held GPUs).
- **`swarm friction "<note>" --source <agent> [--kind tool]`:** appends a secret-scrubbed entry
  to `<data_dir>/friction.jsonl` and mirrors it to `swarm.db`. List with `swarm friction --list`.
- **`swarm metrics [--days 7]`:** deterministic Markdown report over tasks by owner, doubled-date
  slug count, routine restart activity, `swarm say` delivery outcomes, and friction by kind.
