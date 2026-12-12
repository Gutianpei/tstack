<!-- tstack rule (installed by {{KIT_DIR}}/install.sh; edit the kit copy, then rerun it) -->
# Long-running tasks (always on)

Run commands expected to exceed ~10 minutes (training, evals, heavy conversions, index builds, renders, large downloads/syncs) detached with a log, never in the foreground of an agent pane. Pane processes die on herdr restarts or disconnects.

- **Launch:** `mkdir -p {{DATA_DIR}}/logs`, then `tmux new-session -d -s <job> '<cmd> 2>&1 | tee {{DATA_DIR}}/logs/<job>.log'` (or `nohup <cmd> > {{DATA_DIR}}/logs/<job>.log 2>&1 &` without tmux). Never log to `/tmp`.
- **Inspect:** `tmux has-session -t <job>`, `tail -n 40 {{DATA_DIR}}/logs/<job>.log`, or `tmux capture-pane -pt <job> -S -50`.
- **Stop:** Only jobs you started (`tmux kill-session -t <job>` or `kill <pid>`). Never kill the tmux server or all sessions.
- **Track:** Name every job, report the log path when launched, and record long-lived jobs (name, log, finish condition) in `task.md` or the handoff. Never block an agent turn polling for hours.
