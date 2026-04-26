# Worked Examples

Three end-to-end runs illustrating typical orchestrator flows.

> All `coord` invocations below are `uv run scripts/coord.py <subcommand>` from the skill directory. Examples use `COORD_RUN_DIR` to target a specific run, since `uv run scripts/coord.py` requires staying in the skill dir for the relative path to resolve. See `references/protocol.md` for the full cwd convention.

## Example 1: Pure parallel — "summarize each .md file in this directory"

User request: *"For each .md file in this directory, write a one-paragraph summary, then assemble them into a single overview."*

Decomposition: N read-only summarization tasks (parallelizable) + 1 dependent assembly task.

### Orchestrator's actions

```bash
uv run scripts/coord.py init "summarize all markdown files and produce overview"
# init prints the run-id; point subsequent commands at it via env var
export COORD_RUN_DIR=~/.cmux-coord/run-<id>

# Find the files (read-only operation; orchestrator can do this directly).
# Run `cat "$COORD_RUN_DIR/run.json"` to find base_repo_path, then `ls *.md` there.

# Write a spec per file (anywhere convenient — e.g., a staging dir under the run)
mkdir -p "$COORD_RUN_DIR/staging"
cat > "$COORD_RUN_DIR/staging/task-1.md" <<'EOF'
---
worktree: none
---
# Task: summarize README.md
Read README.md in the base repo. Write a one-paragraph summary
to summary.md. No code changes.
EOF
# ... similar for task-2.md, task-3.md

# Register each spec in the queue
uv run scripts/coord.py plan add "$COORD_RUN_DIR/staging/task-1.md"
uv run scripts/coord.py plan add "$COORD_RUN_DIR/staging/task-2.md"
uv run scripts/coord.py plan add "$COORD_RUN_DIR/staging/task-3.md"

# Update plan.md
cat >> "$COORD_RUN_DIR/plan.md" <<'EOF'
## Tasks
- task-1: summarize README.md — worktree none — QUEUED
- task-2: summarize ARCHITECTURE.md — worktree none — QUEUED
- task-3: summarize CONTRIBUTING.md — worktree none — QUEUED
- task-4: combine summaries into OVERVIEW — worktree none — depends on 1, 2, 3 — QUEUED
EOF

# Dispatch the parallel batch (or use --all if no other queued tasks)
uv run scripts/coord.py dispatch task-1 task-2 task-3

# Wait for them
uv run scripts/coord.py wait
# Output may be: task-completed task=task-1 / task-completed task=task-2 / ...

# Read each summary
uv run scripts/coord.py summary task-1
uv run scripts/coord.py summary task-2
uv run scripts/coord.py summary task-3

# Write the dependent assembly spec
cat > "$COORD_RUN_DIR/staging/task-4.md" <<'EOF'
---
worktree: none
---
# Task: combine summaries
Read the summary.md files from tasks 1-3 (paths listed below).
Produce a combined OVERVIEW summary.md.
EOF
uv run scripts/coord.py plan add "$COORD_RUN_DIR/staging/task-4.md"

# Update plan.md to mark 1-3 done, dispatch 4
uv run scripts/coord.py dispatch task-4
uv run scripts/coord.py wait

uv run scripts/coord.py summary task-4
uv run scripts/coord.py finalize
```

Key patterns:
- `worktree: none` for all tasks (read-only)
- Parallelism limited by the cap of 3 (would need to batch if > 3 files)
- Dependent task waits for all three to complete before dispatching

## Example 2: Sequential pipeline on one worktree — "implement, test, polish"

User request: *"Implement a JWT middleware, write tests for it, then polish the docs."*

Decomposition: 3 tasks, all on the same worktree, run sequentially.

### Orchestrator's actions

```bash
uv run scripts/coord.py init "implement JWT middleware with tests and docs"
export COORD_RUN_DIR=~/.cmux-coord/run-<id>

# Create the worktree up front (optional — coord dispatch will do it lazily)
uv run scripts/coord.py worktree create feature-jwt

# Plan
cat >> "$COORD_RUN_DIR/plan.md" <<'EOF'
## Worktrees
- feature-jwt (active) — JWT middleware work

## Tasks
- task-1: scaffold JWT middleware — worktree feature-jwt — RUNNING
- task-2: write tests — worktree feature-jwt — depends on 1 — QUEUED
- task-3: update docs — worktree feature-jwt — depends on 2 — QUEUED
EOF

# Spec for task-1
mkdir -p "$COORD_RUN_DIR/staging"
cat > "$COORD_RUN_DIR/staging/task-1.md" <<'EOF'
---
worktree: feature-jwt
---
# Task: implement JWT validation middleware
Add a Express middleware that validates JWT tokens against env JWT_SECRET.
Reject requests with missing or invalid tokens. Commit on the worktree branch.
EOF
uv run scripts/coord.py plan add "$COORD_RUN_DIR/staging/task-1.md"

uv run scripts/coord.py dispatch task-1
uv run scripts/coord.py wait
# wait for task-1 to complete

uv run scripts/coord.py summary task-1
# read what was implemented to inform the test spec

# Spec for task-2 (now writable with knowledge of task-1's outputs)
cat > "$COORD_RUN_DIR/staging/task-2.md" <<'EOF'
---
worktree: feature-jwt
---
# Task: write tests for JWT middleware
Read src/middleware/auth.ts (committed in task-1). Add tests for:
- valid token passes through
- missing token returns 401
- invalid signature returns 401
- expired token returns 401
Commit on the worktree branch.
EOF
uv run scripts/coord.py plan add "$COORD_RUN_DIR/staging/task-2.md"

uv run scripts/coord.py dispatch task-2
uv run scripts/coord.py wait
uv run scripts/coord.py summary task-2

# Spec for task-3, dispatch, wait
cat > "$COORD_RUN_DIR/staging/task-3.md" <<'EOF'
---
worktree: feature-jwt
---
# Task: update docs for JWT middleware
Add a section to docs/auth.md describing the new JWT middleware,
its env requirements, and how it integrates. Commit on the worktree branch.
EOF
uv run scripts/coord.py plan add "$COORD_RUN_DIR/staging/task-3.md"
uv run scripts/coord.py dispatch task-3
uv run scripts/coord.py wait
uv run scripts/coord.py summary task-3

# All three tasks landed cleanly on feature-jwt; merge
uv run scripts/coord.py worktree merge feature-jwt

uv run scripts/coord.py finalize
```

Key patterns:
- One worktree, three sequential tasks (single-writer enforcement makes this natural)
- Each task's spec references prior task outputs by path
- Merge happens immediately after the last task on the worktree completes
- If merge had conflicted, would have dispatched a merge task

## Example 3: Dynamic followups — "investigate flaky test"

User request: *"Investigate why test/api/users.test.ts is flaky and fix it."*

Decomposition: starts as one investigation task; followups are spawned dynamically based on findings.

### Orchestrator's actions

```bash
uv run scripts/coord.py init "investigate and fix flaky users.test.ts"
export COORD_RUN_DIR=~/.cmux-coord/run-<id>

# Initial investigation task: read-only, no worktree yet
mkdir -p "$COORD_RUN_DIR/staging"
cat > "$COORD_RUN_DIR/staging/task-1.md" <<'EOF'
---
worktree: none
---
# Task: investigate flaky test
Read test/api/users.test.ts and the code paths it exercises.
Run the test 20 times: `npx vitest run test/api/users.test.ts --repeat=20`.
Identify why it's flaky. Write findings to summary.md.

In result.json.followups, propose the next concrete task(s) needed to fix the issue.
Write each followup spec to a new file under staging/ and reference its path.
EOF
uv run scripts/coord.py plan add "$COORD_RUN_DIR/staging/task-1.md"

uv run scripts/coord.py dispatch task-1
uv run scripts/coord.py wait

# Read findings
uv run scripts/coord.py summary task-1
# Suppose findings: "Test races on shared state in the in-memory user store. Need to reset between tests."

# task-1's result.json.followups proposes:
#   { spec: "staging/task-2.md", reason: "fix the test to reset shared state" }

# Read the proposed spec
cat "$COORD_RUN_DIR/staging/task-2.md"

# Decide to register and dispatch (could also edit the spec, dedupe, or skip)
uv run scripts/coord.py plan add "$COORD_RUN_DIR/staging/task-2.md"
uv run scripts/coord.py dispatch task-2
uv run scripts/coord.py wait

uv run scripts/coord.py summary task-2

# task-2's result.json reports success and may propose more (e.g., investigate other tests for the same pattern)
# Decide based on cost/benefit.

# When the queue is empty and the user's request is satisfied:
uv run scripts/coord.py worktree merge fix-flaky-users-test  # if task-2 created this worktree
uv run scripts/coord.py finalize
```

Key patterns:
- The first task is read-only investigation; it writes followup specs based on findings
- The orchestrator reviews followups before registering and dispatching (dedup, refine, or skip)
- Worktrees are created lazily — only when a task that edits code runs
- Dynamic — the task graph isn't planned upfront; it grows based on results

## Anti-patterns to avoid

- **Don't run two tasks on the same worktree concurrently.** Single-writer enforcement will refuse it (reported as `skipped` in `coord dispatch`). Sequence them with `coord wait` between dispatches.
- **Don't skip `coord wait` between dependent tasks.** Even if a task's `done` marker arrives quickly, you must `coord wait` to update workflow.json state.
- **Don't write specs that reference upstream outputs that don't exist yet.** A task spec should reference real, written paths from completed upstream tasks.
- **Don't push or amend the base branch directly.** Only `coord worktree merge` mutates the base.
- **Don't read files in the user's repo to "help" — write a task spec instead.** The orchestrator's job is delegation, not investigation.
- **Don't `coord dispatch --all` when ordering matters.** It will spawn every queued task that fits the cap, regardless of dependencies. Use explicit ids when sequencing.
