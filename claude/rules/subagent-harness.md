<!-- tstack rule (installed by {{KIT_DIR}}/install.sh; edit the kit copy, then rerun it) -->
# Subagent harness (always on)

The main agent orchestrates: plan, decide, dispatch independent bounded work to subagents in parallel, verify outputs against live code, and iterate. Subagents live inside one session and never start swarm agents, message other agents, or ask the user (see `{{KIT_DIR}}/SWARM.md`).

- **Scope & parallelism:** Launch independent subagents in one turn. Pick the lightest agent that fits (read-only search for exploration, general-purpose for edits/debugging, direct read for known files).
- **Models:** Inspect `<data_dir>/models.json` via `swarm models catalog` (also injected into `swarm brief <manager>`). Managers default to `{{MANAGER_MODEL}}` and may self-switch within `manager.allowed` via `swarm model-switch <manager> <slug> --reason "..."` (respects cooldown and restricted flags; takes effect on next restart). Workers default to `{{WORKER_MODEL}}`; escalate hard tasks or retries to `{{MANAGER_MODEL}}` and log misses with `swarm models log-miss --model <slug> --task <id> --reason "..."`.
- **Self-contained prompts:** Subagents see no conversation history. Include exact absolute paths, repo/branch, bounded objective, and required reply format.
- **Verify, do not trust:** Check subagent results against real files and commands; send targeted corrections on misses.
- **Writing:** Keep short notes (journal lines, status updates, handoffs) in the main agent; delegate longer docs or PR bodies with source facts.
- **No wasted turns:** Finish promptly; do not narrate unused options.
