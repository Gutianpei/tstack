---
name: self-evolve-codebase
description: "Run a measurement-gated codebase self-evolution audit and small-PR cleanup loop on an opted-in repository. Covers failure-to-invariant mining, dead-code and doc-drift sweeps, empirical performance burners with paired A/B benchmark gating, and triggered doc ablation."
---

<!-- tstack skill -->
# Self-Evolve Codebase

Use this skill to run a scheduled or on-demand codebase health loop on any opted-in repository. Every proposed change must clear a deterministic empirical gate before it earns a pull request or rule edit.

Start every cycle in read-only audit mode. Make no edits, restarts, or mutations until the audit ranks concrete evidence.

## Measurement-Gated Tracks

Run all applicable tracks over the lookback window (default: last 14 days):

### 1. Failure -> Invariant
- Mine recent `fix:` commits from git history and recurring review findings from merged pull requests (use HTTPS-only API queries).
- Group failures by root-cause class (for example, schema drift, path escaping, state-machine races, or unhandled edge cases).
- Convert each recurring failure class into a fast, deterministic guard: a property test (for example, Hypothesis), a state-machine test, or a CI lint check.
- Gate: reproduce the failure class without the guard and confirm the new guard fails before the fix and passes after.

### 2. Dead Code & Doc Drift
- Scan for unreachable modules, stale one-off scripts, duplicate utilities, and unused assets using static import and call-site checks.
- Measure agent-facing documentation byte size (`AGENTS.md`, instruction files, and rule files) against the repository's configured `doc_budget_bytes`.
- Split cleanups into small, reviewable pull requests (`<= 9.5K` changed LOC each).
- Gate: prove zero live callers or references before deleting code, and pass the repository's CPU test suite after deletion.

### 3. Empirical Perf Burners
- Rank compute, I/O, and latency burners strictly from real production or telemetry metrics over the lookback window (never from guesses or static intuition).
- Target only top measured burners where expected wall-time or cost savings matter end to end.
- Gate: pair every optimization pull request with a paired A/B benchmark check (`>= 1.2x` measured speedup over `>= 5` alternating A/B runs) plus bit-exact or metric parity.

### 4. Rule & Doc Ablation (On Trigger Only)
- Trigger this track only when a repository breaches its configured `doc_budget_bytes` or when a new always-applied rule is proposed.
- Run a blinded A/B/C task ablation comparing the full doc, trimmed doc, and minimal baseline on representative repo tasks.
- Move durable invariants into CI checks or scripts, and delete prose that does not improve blinded task scores.

## Autonomy Gates & Caps

- **Audit-only by default:** Emit the ranked read-only audit report and require explicit human approval before editing code or opening pull requests. Only open autonomous small (`<= 9.5K` LOC) pull requests on non-protected paths when the repository owner explicitly opts in, and only when each pull request clears its track gate, passes local tests and CI, and passes independent code review.
- **Human-attention cap:** Emit at most `<= 2` human-gated `needs-you` items per cycle.
- **Concurrency cap:** Run at most `2` concurrent self-evolve workers so active delivery and research tracks keep priority.
- **Mandatory human gate:** Always require human approval before merging UI or visual changes, running production deploys or service restarts, editing protected files (CI workflows, container builds, dependency locks, agent instruction or rule files), or executing cluster or object-storage mutations.

## Read-Only Audit Output

Produce a single concise markdown report with:
1. Lookback window, commit SHA audited, and signal sources queried.
2. Current doc byte counts versus `doc_budget_bytes`.
3. Ranked candidate table (`Track`, `Target`, `Measured Signal`, `Proposed Gate`, `Autonomy Lane`).
4. Explicit list of `needs-you` items (`<= 2`) if any human-gated work is recommended.

## Opt-In Configuration

Add an entry to `<data_dir>/self-evolve.json` (starting from `self-evolve.example.json`) to opt a repository into scheduled read-only audits:

```json
{
  "id": "my-repo-codebase",
  "owner": "repo-owner",
  "cadence_days": 14,
  "skill": "self-evolve-codebase",
  "repo_path": "/path/to/repo",
  "test_cmd": "pytest -q",
  "doc_budget_bytes": 2048,
  "doc_files": ["AGENTS.md"],
  "burner_metrics_cmd": "optional command outputting ranked perf metrics",
  "hold_paths": ["path/on-hold/"],
  "prompt": "Run a read-only self-evolve-codebase audit on /path/to/repo over the last 14 days."
}
```
