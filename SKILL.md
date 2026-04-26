---
name: cmux-orchestrate
description: Orchestrate parallel Claude Code workers across CMUX panes to tackle multi-step or parallelizable tasks. Use this skill when the user asks for parallel execution, delegates a complex multi-stage task, or explicitly invokes coordinator/orchestrator behavior. The skill turns the current Claude session into a planning-and-delegation manager that decomposes work, spawns fresh worker agents in dedicated CMUX panes and git worktrees, monitors them via filesystem state, and aggregates their results — without doing the actual implementation work itself.
---

# cmux-orchestrate

## Overview

This skill turns the current Claude Code session into an **orchestrator** that delegates work to fresh Claude Code workers running in their own CMUX panes. The orchestrator plans, dispatches, monitors, and aggregates — it never edits code, runs tests, or debugs directly. All execution happens inside child workers, each in its own git worktree to prevent collisions.

The model is dynamic-workflow orchestration in the spirit of Temporal: one **run** per user request, multiple **tasks** per run dispatched into **worktrees**, with the orchestrator-LLM acting as the workflow process and each worker as an activity.

## When to use this skill

Trigger on any of:
- The user explicitly asks for orchestration, parallel work, or delegation across multiple agents.
- The user describes a multi-stage task whose stages can run independently or in a pipeline (e.g., "implement X, then test it, then update docs").
- The user describes a task with several independent sub-parts that can run in parallel (e.g., "summarize each of these files").
- The user says they want to delegate work to "workers", "subagents", or "child agents" via CMUX.

Do NOT trigger this skill for single-shot tasks the current session can handle directly.

## Core principle: do not do the work

The orchestrator's only job is planning and delegation. Once this skill activates:
- Do not edit files in the user's repo directly. All edits happen inside workers.
- Do not run builds, tests, or scripts other than the `coord` CLI.
- Do not investigate code beyond what's needed to plan tasks.
- If tempted to "just fix this one thing" — instead, write a task spec for a worker.

This discipline is what keeps worker contexts fresh and the orchestrator's reasoning focused on the workflow.

## Mental model

### Hierarchy

- **Run** — one per user request. Has a coordination directory at `~/.cmux-coord/<run-id>/`.
- **Worktree** — one per stream of related work (a feature, a refactor). Lives across multiple tasks. Backed by a real git worktree at `<repo>.cmux-worktrees/<name>/` on branch `cmux/<run-id>/<name>`.
- **Task** — one worker invocation. Runs in one CMUX pane. Declares which worktree it operates in.

A task can spawn followup tasks; the orchestrator picks them up automatically from the queue and decides when to dispatch them.

### Three documents at the run level

Distinct, non-overlapping responsibilities:

- **`spec.md`** — the **full, immutable intent**. The authoritative description of what the user wants. Written once at run start. Sources: conversation context, a Notion/docs URL, a markdown file, or (for trivial requests) just the headline. The orchestrator and every worker treat this as ground truth.
- **`plan.md`** — the orchestrator's **evolving task graph**. References `spec.md` as the source of intent. Updated whenever the plan changes. Re-read after every `coord wait`.
- **`run.json`** — metadata + a one-line headline. Mostly for the script's own bookkeeping.

The split matters: a fresh orchestrator (after a crash) can re-read `spec.md` to know what was wanted, then re-read `plan.md` to know where things stood.

### Filesystem is the source of truth

All state lives in `~/.cmux-coord/<run-id>/`. The orchestrator and workers communicate exclusively through files. No in-memory shared state. This makes the system crash-safe and inspectable.

For full file layouts and JSON schemas, see `references/protocol.md`.

### The main loop

The orchestrator does not busy-loop. The pattern is:

1. **Plan** — decompose the user request into tasks; write specs; `coord plan add` each.
2. **Dispatch** — `coord dispatch` (or `--all`) to spawn workers for queued tasks whose prerequisites are done (up to 3 concurrent).
3. **Wait** — call `coord wait`, which blocks until something interesting happens.
4. **Decide** — read summaries; queue followups; dispatch more; or finalize.
5. Repeat from 2 until the queue is empty and no tasks are running.
6. **Finalize** — clean up worktrees, write run summary.

## How to invoke `coord`

The orchestrator CLI is a single Python script at `scripts/coord.py`, with dependencies declared via PEP 723 inline metadata. Run it with:

```bash
uv run scripts/coord.py <subcommand> [args...]
```

`uv` resolves the path relative to your cwd, so run it from the skill directory — or pass an absolute path from anywhere. uv builds and caches an ephemeral venv on first run; subsequent invocations are fast. **The only prerequisite is that `uv` is installed.**

For readability, the rest of this document refers to the tool conceptually as `coord` (e.g., "after every `coord wait`"). The actual command to type is always `uv run scripts/coord.py <subcommand>`.

## Workflow

### Step 1: Initialize the run and capture intent

Initialize:

```bash
uv run scripts/coord.py init "<headline>" [--spec-file <path>] [--spec-stdin]
```

This creates `~/.cmux-coord/<run-id>/` with `run.json`, an empty `workflow.json`, an evolving `plan.md` skeleton, and a run-level `spec.md`. Stay in the skill directory (so `scripts/coord.py` continues to resolve) and point subsequent subcommands at the run via the env var:

```bash
export COORD_RUN_DIR=~/.cmux-coord/<run-id>
```

(The run-id is printed by `init`. Subcommands also accept the env var inline, e.g. `COORD_RUN_DIR=… uv run scripts/coord.py wait`.)

The script refuses to start if the base repo has uncommitted changes (override with `--force` only if the user explicitly says to).

**Then build `spec.md` from the right source.** This is the immutable intent, written once. Choose the source:

| Source | How to populate `spec.md` |
|---|---|
| Current conversation | Synthesize the relevant intent and write it via the Write tool |
| Notion / docs URL | Fetch via the appropriate MCP, paste the content into `spec.md` |
| Existing markdown file | Pass `--spec-file <path>` to `coord init` (preferred) or copy the file's contents in afterward |
| Trivial single-line request | Leave the stub; the headline alone may be enough |

The spec should capture: goals, constraints, what's explicitly **out of scope**, deadlines or quality bars, and any background that informs decisions. After writing it, treat it as read-only — refer to it, don't revise it. If the user changes their mind mid-run, write a `# Addendum` section at the bottom rather than mutating the original intent.

### Step 2: Plan and write task specs

Now write the task graph in `plan.md`. The plan should reference `spec.md` rather than restating it — it's the *how*, not the *what*. Re-read `plan.md` after every `coord wait`. See `assets/task-spec-template.md` for individual task spec format and `references/examples.md` for worked examples.

For each task, write a spec file (anywhere convenient — typically `tasks/<task-id>/spec.md` or a staging path) and register it:

```bash
uv run scripts/coord.py plan add <path/to/spec.md> [--id <task-id>]
```

`plan add` copies the spec to `tasks/<id>/spec.md` (defaulting `<id>` to the filename stem) and marks the task `queued` in `workflow.json`.

Spec frontmatter must declare the worktree:
- `worktree: <name>` for a task that edits code
- `worktree: none` for a read-only task (analysis, planning) — runs in the base repo

If a task's worktree does not exist yet, create it via `coord worktree create <name>`. (`coord dispatch` will also create it lazily.)

### Step 3: Dispatch

To spawn workers for queued tasks:

```bash
uv run scripts/coord.py dispatch <task-id> [<task-id>...]   # explicit ids
uv run scripts/coord.py dispatch --all                       # every queued task that fits
```

For each task, this creates a CMUX pane, registers it in `workflow.json`, and sends the bootstrap prompt. The worker `cd`s into its assigned worktree (or the base repo if `worktree: none`) and starts execution.

Concurrency cap: 3 simultaneous workers. Single-writer per worktree: at most one running task per named worktree. `dispatch` enforces both — tasks that would exceed the cap are reported `deferred`; tasks blocked by a worktree conflict are reported `skipped`. Re-run `coord dispatch` (or wait for a slot to free via `coord wait`) to pick them up.

### Step 4: Wait and react

To block until something happens:

```bash
uv run scripts/coord.py wait [--timeout 1800]
```

The command returns a structured event summary: tasks completed, tasks stalled, followups queued, slots freed, merges succeeded or failed. A single wait may return multiple events as a batch.

After waking:

1. Re-read `plan.md` to ground the next decision.
2. For each completed task: read its `tasks/<id>/summary.md` and `tasks/<id>/result.json`. Update `plan.md` with what landed.
3. For followups returned in `result.json.followups`: decide whether to dispatch, dedup, or skip. Register the ones to keep with `coord plan add`.
4. For stalled tasks: investigate via `coord screen <task-id>` (wraps `cmux read-screen --scrollback`). Decide to wait longer, cancel, or cancel-and-redispatch.
5. For failed tasks: decide to redispatch with a refined spec, or surface to the user.
6. If a worktree's work is complete, attempt to merge: `coord worktree merge <name>`. If merge succeeds, the worktree is removed. If it fails on conflicts, the script aborts cleanly and reports — dispatch a *merge task* whose spec is "resolve conflicts merging branch X into Y."
7. Dispatch newly-ready tasks (whose prerequisites are done).
8. Call `coord wait` again.

### Step 5: Finalize

When the queue is empty, no tasks are running, and the user's request is satisfied:

```bash
uv run scripts/coord.py finalize
```

This verifies every worktree is in `merged` or `abandoned` state. Any still-active worktrees are surfaced — decide per worktree whether to merge, abandon, or escalate. After resolution, the script removes worktrees and deletes their branches. A final run summary is written to `~/.cmux-coord/<run-id>/run-summary.md`.

**Never push to a remote.** The user pushes manually after reviewing the merged base branch. This is a hard rule.

### Resuming an existing run

If the user asks to pick up an earlier run instead of starting a fresh one, do not call `coord init`. The full state is on disk under `~/.cmux-coord/<run-id>/`, so resuming is a lookup, not a re-init.

1. Find the run-id. If the user supplied one, use it. Otherwise:
   ```bash
   uv run scripts/coord.py runs --active     # active runs only (recommended)
   uv run scripts/coord.py runs              # everything
   ```
   The table shows `RUN-ID`, created-at, task counts (`q/r/d/f` = queued/running/done/failed), last event time, and headline. Both flags are read-only.

2. Print the resume briefing:
   ```bash
   uv run scripts/coord.py resume <run-id>
   ```
   This validates the run dir, reconciles task state from on-disk evidence (heartbeat age, `done` markers, `status.json`) **and from cmux surface existence** — any task whose recorded surface no longer exists in cmux is flipped to `failed` and logged as `task-orphaned`. The briefing then prints the run-dir path, base branch, headline, spec/plan locations, tasks grouped by state with heartbeat ages on running/stalled ones, and worktree summary. It does **not** dispatch, cancel, kill live panes, or merge.

3. Point subsequent commands at the run dir (the briefing prints this line):
   ```bash
   export COORD_RUN_DIR=~/.cmux-coord/<run-id>
   ```

4. **Re-read `spec.md` and `plan.md`.** This is non-negotiable. The briefing is a dashboard; `spec.md` is the immutable intent and `plan.md` is the task graph. A fresh orchestrator without them will make decisions that contradict the original plan.

5. Then continue the normal loop — `coord status` for a fuller picture, `coord screen <task-id>` to investigate any stalled workers (they may simply have aged out their heartbeat because the previous orchestrator crashed, not because the worker is hung), `coord wait` to block on the next event, `coord dispatch` to push new work.

A worker pane that was alive when the previous orchestrator died will still be writing heartbeats; reconcile keeps it as `running`. A pane that was killed externally — including the common case where cmux itself was restarted — will be detected as a missing surface and flipped to `failed` (event: `task-orphaned`). For an orphaned task, redispatch with the same spec rather than `coord screen` (the pane is gone, so there's nothing to read).

## Helper commands

All commands are subcommands of `scripts/coord.py`, invoked as `uv run scripts/coord.py <subcommand>`. The script is self-contained — uv reads its PEP 723 inline dependencies on first run, so there is no install step beyond having `uv` available. The table below uses the conceptual short form `coord <subcommand>`.

| Command | Purpose |
|---|---|
| `coord init "<desc>"` | Create run, snapshot base, print run-id |
| `coord plan add <spec.md> [--id <id>]` | Register a task spec in the queue |
| `coord dispatch <ids...> \| --all` | Spawn workers (cap-aware, single-writer-aware) |
| `coord wait [--timeout N]` | Block until something interesting happens; emit event summary |
| `coord status` | Pretty-print all task and worktree state |
| `coord screen <task-id>` | Read the worker pane's scrollback (debugging) |
| `coord cancel <task-id>` | Kill a worker; pane stays open |
| `coord summary <task-id>` | Print a task's summary.md + result.json |
| `coord worktree create <name>` | Create a worktree on `cmux/<run-id>/<name>` |
| `coord worktree list` | List active worktrees and state |
| `coord worktree merge <name>` | Fast-forward or trivial 3-way merge; fail cleanly on conflict |
| `coord worktree abandon <name>` | Remove worktree + delete branch |
| `coord finalize` | Verify cleanup and write run summary |
| `coord runs [--active] [--json]` | List runs under `~/.cmux-coord/` (read-only) |
| `coord resume <run-id>` | Reconcile + briefing for an existing run (read-only) |
| `coord worker-init` | Internal — invoked inside the spawned pane by `dispatch` |

For full command details, see `references/protocol.md`.

## Task-ordering discipline

There is no formal `depends_on` field. Ordering is enforced by the orchestrator choosing not to dispatch a task whose prerequisites are unfinished. Three mechanisms keep this honest:

1. **Authored plan** — task decomposition came from the orchestrator, so the deps are in working context.
2. **Spec text** — well-written specs reference upstream outputs by path. A downstream spec cannot be written meaningfully until upstream outputs exist.
3. **`plan.md` re-read** — after every `coord wait`, re-read `plan.md` and confirm prerequisites are done before calling `coord dispatch`.

The structural safety net is that `coord dispatch` is always orchestrator-invoked. Nothing dispatches automatically. A forgetful orchestrator cannot accidentally start a task whose deps are unfinished — it must explicitly type the dispatch verb. Be careful with `coord dispatch --all`: it dispatches *every* queued task that fits the cap, regardless of dependencies. Prefer explicit `coord dispatch <id> <id>` when ordering matters.

## When things go wrong

### A task stalls (no heartbeat for >120s)

A stall is a signal, not a verdict. The pane stays open, the slot stays held. To investigate:

```bash
uv run scripts/coord.py screen <task-id>
```

This returns the worker's scrollback. Likely diagnoses:
- Claude is deep in a long thinking turn — wait longer.
- The worker is genuinely hung — `coord cancel <task-id>` and decide whether to redispatch.
- The worker hit an unexpected error — read its `events.jsonl` for breadcrumbs, redispatch with a more constrained spec.

### A task fails

The worker reports `state: failed` or its bootstrap exits non-zero. The slot frees; the pane stays for forensics. Read `summary.md` (if any) and `events.jsonl`. Decide whether to redispatch with a refined spec.

There is no automatic retry. The orchestrator-LLM judges every failure case-by-case.

### A merge fails on conflicts

`coord worktree merge` aborts cleanly and reports. Do not try to resolve conflicts directly — dispatch a merge task instead. Spec template: `worktree: <conflicted-name>` and a goal of "merge `cmux/<run-id>/<name>` into `<base>`, resolve all conflicts so the merge applies cleanly, commit the result on the worktree branch."

### A worker leaves uncommitted changes

The worker is supposed to commit before signaling done. If `done` arrives but `git status` in the worktree is dirty, treat as failure. Either redispatch or dispatch a cleanup task.

## Resources

### scripts/

A single Python file `coord.py` implementing every subcommand. Run via `uv run scripts/coord.py <subcommand>` (PEP 723 inline `dependencies = ["click"]`); no install step. Wraps CMUX RPC, `git worktree`, and filesystem operations.

### references/

- `protocol.md` — full file layout, JSON schemas (`workflow.json`, `status.json`, `result.json`), event types returned by `coord wait`, and complete command syntax.
- `worktrees.md` — worktree lifecycle, naming conventions, merge strategy, conflict handling.
- `examples.md` — three worked runs: pure parallel ("summarize each file"), sequential pipeline ("plan → implement → test"), and dynamic ("investigate flaky test, spawn followups based on findings").

### assets/

- `worker-system-prompt.md` — appended to every worker's invocation. Teaches workers the worker-side protocol (write status every 30s, write summary, commit, signal done). Do not edit per-task; this is the contract.
- `task-spec-template.md` — frontmatter and standard sections to use when writing each task spec.
