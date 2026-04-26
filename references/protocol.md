# Protocol Reference

Full file layouts, schemas, and command syntax for cmux-orchestrate.

## Coordination directory layout

```
~/.cmux-coord/<run-id>/
  run.json                # immutable run metadata + headline
  spec.md                 # immutable run-level intent (full description of what the user wants)
  plan.md                 # orchestrator's evolving task graph; references spec.md
  workflow.json           # mutable: task and worktree state
  events.log              # append-only event stream (text)
  .last-wait-cursor       # byte offset into events.log; managed by coord wait
  run-summary.md          # written by coord finalize
  tasks/<task-id>/
    spec.md               # IN: per-task spec (orchestrator-authored)
    pane.json             # IN: orchestrator-written after spawn
    status.json           # OUT: worker heartbeat
    events.jsonl          # OUT: worker-written breadcrumbs (optional)
    summary.md            # OUT: worker-written summary
    result.json           # OUT: worker-written structured result
    done                  # OUT: empty marker; atomic mv = "task is committed"
```

**Two layers of `spec.md`** — distinguish them by path:
- `~/.cmux-coord/<run-id>/spec.md` — the **run-level** spec (immutable intent for the whole run)
- `~/.cmux-coord/<run-id>/tasks/<task-id>/spec.md` — a **task-level** spec (the input to one worker)

Per-task specs typically reference the run-level spec when relevant context is needed.

Worktrees live OUTSIDE the coord dir, as siblings of the user's repo:

```
<base-repo-path>.cmux-worktrees/<worktree-name>/
```

## JSON schemas

### `run.json` (immutable after coord init)

```json
{
  "run_id": "run-20260425T203012Z-a3f2",
  "user_request": "...",
  "base_branch": "main",
  "base_sha": "abc123...",
  "base_repo_path": "/Users/jerry/code/myproject",
  "created_at": "2026-04-25T20:30:12Z",
  "concurrency_cap": 3
}
```

### `workflow.json` (mutated by coord subcommands)

```json
{
  "worktrees": {
    "<name>": {
      "branch": "cmux/<run-id>/<name>",
      "path": "/abs/path/to/worktree",
      "created_at": "...",
      "state": "active | ready-to-merge | merged | abandoned",
      "merged_at": "...",
      "conflict": false
    }
  },
  "tasks": {
    "<task-id>": {
      "state": "queued | starting | running | stalled | done | failed | cancelled",
      "worktree": "<name> | none",
      "surface_id": "...",
      "started_at": "...",
      "ended_at": "...",
      "queued_by": "<task-id>",
      "cancelled_at": "..."
    }
  }
}
```

Task `state` lifecycle:

```
queued → starting → running ↔ stalled → done | failed | cancelled
```

### `pane.json` (per task; written by coord dispatch)

```json
{
  "surface_id": "surface:7",
  "started_at": "...",
  "worktree": "feature-auth",
  "worktree_path": "/abs/path/to/worktree"
}
```

### `status.json` (per task; written by worker)

```json
{
  "state": "starting | running | blocked | done | failed",
  "progress": 0.0,
  "message": "free-form short string",
  "updated_at": "ISO-8601 UTC"
}
```

The background heartbeat in `coord worker-init` refreshes `updated_at` every 30s. The worker may also update `state`, `progress`, or `message` from inside Claude (via Bash) when meaningful transitions happen.

### `result.json` (per task; written by worker before signaling done)

```json
{
  "status": "success | failed",
  "summary": "one-line summary",
  "files_changed": ["path/to/file.ts", "..."],
  "followups": [
    {
      "spec": "tasks/<new-task-id>/spec.md",
      "reason": "why this followup exists"
    }
  ],
  "error": "only if status=failed"
}
```

Workers declare followups by writing **new task spec files** under a chosen task-id and listing them in `followups[].spec`. The orchestrator picks them up on the next `coord wait`, then registers them with `coord plan add <path>` before dispatching.

## Events log format

`events.log` is append-only plain text. Each line:

```
<ISO-8601 UTC>  <event-type>  key=value [key=value ...]
```

Event types:

| Event | Emitted by | Trigger |
|---|---|---|
| `run-initialized` | `coord init` | Run created |
| `task-queued` | `coord plan add` | Task spec registered |
| `task-spawned` | `coord dispatch` | Worker pane created |
| `task-resumed` | `coord wait` | Task transitioned `stalled → running` |
| `task-stalled` | `coord wait` | Heartbeat age > 120s |
| `task-completed` | `coord wait` | `done` marker observed; final state ≠ failed |
| `task-failed` | `coord wait` | `done` marker observed; status.json `state == "failed"` |
| `task-orphaned` | `coord wait` / `coord resume` | Task was `running`/`stalled`/`starting` but its cmux surface no longer exists. State flipped to `failed`. |
| `task-cancelled` | `coord cancel` | Operator cancelled |
| `worktree-created` | `coord worktree create` | Worktree added |
| `worktree-merged` | `coord worktree merge` | Clean merge |
| `worktree-merge-conflict` | `coord worktree merge` | Merge aborted on conflicts |
| `worktree-abandoned` | `coord worktree abandon` | Worktree removed without merge |
| `run-finalized` | `coord finalize` | Run closed |

`coord wait` returns events that have appeared since the previous wait (tracked via `.last-wait-cursor`).

## Command reference

> **Invocation.** The reference syntax below uses the conceptual short form `coord <subcommand>`. The actual command to type is `uv run scripts/coord.py <subcommand>` (run from the skill directory, or with an absolute path). uv reads the script's PEP 723 metadata to provision dependencies on first run.

### Run lifecycle

```
coord init "<user-request>" [--spec-file <path>] [--spec-stdin] [--force]
  Create a new run dir under ~/.cmux-coord/<run-id>/.
  Refuses if base repo is dirty (override with --force).

coord status
  Pretty-print run, worktrees, and tasks (with heartbeat ages).

coord finalize
  Verify all tasks ended and worktrees resolved; write run-summary.md.

coord runs [--active] [--json]
  List all runs under ~/.cmux-coord/. Read-only. Columns: run-id,
  created-at, task counts (queued/running/done/failed), last-event time,
  headline. Use to discover a run-id to pass to `coord resume`.

coord resume <run-id>
  Read-only briefing for an existing run. Validates the run dir, runs the
  same reconciliation pass as `coord wait` (heartbeat age, done markers,
  status.json), then prints run-dir, base, headline, spec/plan locations,
  tasks grouped by state, and worktree summary. Does not dispatch, cancel,
  kill panes, or merge. Prints the `export COORD_RUN_DIR=...` line for
  pointing subsequent commands at the run.
```

### Tasks

```
coord plan add <spec.md> [--id <task-id>]
  Copy SPEC into tasks/<id>/spec.md and mark it queued. Validates that the
  frontmatter declares a worktree (use 'worktree: none' for read-only tasks).

coord dispatch <task-id> [<task-id>...]
coord dispatch --all
  Spawn workers for one or more queued tasks. Honors the concurrency cap and
  single-writer-per-worktree rule. Tasks that don't fit are reported skipped
  (worktree busy) or deferred (cap reached); re-run after coord wait.

coord wait [--timeout <seconds>]
  Reconcile state, then block until coord-wakeup or timeout.
  Emit events that have appeared since the last wait.

coord summary <task-id>
  Print a task's summary.md and result.json.

coord screen <task-id> [--lines N]
  Read the worker pane's scrollback for debugging.

coord cancel <task-id>
  Send Ctrl-C twice to the worker pane; mark task cancelled.
```

### Worktrees

```
coord worktree create <name> [--from <ref>]
  git worktree add at <repo>.cmux-worktrees/<name> on branch cmux/<run-id>/<name>.

coord worktree list
  List all worktrees and their states.

coord worktree merge <name> [--into <branch>]
  Attempt fast-forward / trivial 3-way merge into the base branch.
  On clean success: worktree removed, branch deleted, state=merged.
  On conflict: merge aborted, state=ready-to-merge with conflict=true. Dispatch a merge task.

coord worktree abandon <name>
  Force-remove worktree and delete branch without merging.
```

### Internal

```
coord worker-init <run-dir> <task-id>
  Worker bootstrap. Invoked inside the spawned cmux pane by `coord dispatch`;
  not for direct use. cd's to the worktree, forks a heartbeat process, and
  execs `claude` with the combined system prompt + spec.
```

## Cwd convention

All `coord` subcommands (except `init`, `runs`, `resume`, and `worker-init`) accept the run dir via the `COORD_RUN_DIR` env var, falling back to the current working directory.

Because the recommended invocation `uv run scripts/coord.py …` uses a relative path, the orchestrator should stay in the skill directory and target the run with `export COORD_RUN_DIR=~/.cmux-coord/<run-id>` rather than `cd`-ing into the run dir. (`cd`-ing also works but only if you switch to absolute-path invocation: `uv run /abs/path/to/coord.py …`.)

`coord runs` operates on `~/.cmux-coord/` directly; `coord resume <run-id>` resolves the run dir from its argument.

## Concurrency and safety

- **Concurrency cap:** 3. Enforced at `coord dispatch` time.
- **Single-writer per worktree:** at most one running task per worktree. Enforced at `coord dispatch` time.
- **Atomic done:** workers always write `done` last via `mv` of a temp file, so observation of `done` implies all other artifacts are also flushed.
- **Atomic JSON:** all `workflow.json` mutations write to `workflow.json.tmp` then `mv`. There is no inter-process locking — assume scripts run serially from the orchestrator (which is true given the orchestrator is one process).
- **Wakeup signal:** every state-changing command sends `cmux wait-for -S coord-wakeup` so any blocked `coord wait` returns promptly.

## Failure modes worth knowing

- **Worker exits without writing result.json.** Treat as failure: redispatch with a refined spec, or surface to the user. There is no auto-retry.
- **Worker leaves uncommitted changes.** Not auto-detected by the script — but you should check before merging. Read `result.json.files_changed` and `git status` in the worktree.
- **Surface ID changes if the user closes a pane.** `coord screen` and `coord cancel` will fail; redispatch as a fresh task.
- **Heartbeat staleness during a long Claude tool-use turn.** If Claude is in a multi-minute thinking turn, the background heartbeat in the worker keeps `updated_at` fresh, so the orchestrator should not see false stalls. If a stall does fire, `coord screen` will show what's happening.
