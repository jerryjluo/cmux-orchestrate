# Worktrees Reference

Worktrees give workers true file-level isolation. Two workers editing files in the same logical area cannot collide because they're operating on independent checkouts on independent branches.

## When to use a worktree vs `worktree: none`

Use a **named worktree** for any task that:
- Edits files
- Runs builds or generates artifacts
- Modifies git state (commits, etc.)

Use **`worktree: none`** for any task that:
- Only reads files (analysis, summarization, planning)
- Returns its result purely as text in `summary.md` / `result.json`
- Does not need to commit anything

Read-only tasks share the base repo path, which is fine because they don't write.

## Naming

Branches are always named `cmux/<run-id>/<worktree-name>`. The verbose prefix:
- Disambiguates from human branches
- Makes it obvious that the branch is coord-owned (easy to GC if anything is left over)
- Includes the run-id so concurrent runs don't collide on names

Worktree paths are always `<base-repo-path>.cmux-worktrees/<worktree-name>/`. As siblings of the main repo (rather than under `~/.cmux-coord/`), editors and language servers treat them as ordinary checkouts.

The orchestrator should choose **descriptive worktree names** based on the work being done: `feature-auth`, `refactor-handlers`, `migrate-schema`. Avoid generic names like `task-1` or `wt1`.

## Lifecycle

A worktree progresses through these states:

```
(does not exist) → active → ready-to-merge → merged | abandoned
                     ↑           ↓
                     └─ active ←─┘ (after a merge task fixes conflicts)
```

- **active** — created, has at least zero or more tasks targeting it
- **ready-to-merge** — `coord worktree merge` was attempted but conflicts aborted it; the branch still exists in its conflicted-but-restorable state
- **merged** — successfully merged into the base; worktree and branch removed
- **abandoned** — worktree and branch removed without merging

## Multiple tasks per worktree

A worktree typically hosts **a sequence of related tasks**:

1. Implement task: scaffolds the feature, writes initial code, commits
2. Test task: runs in the same worktree, adds tests, fixes bugs found, commits
3. Refine task (optional): polishes documentation, formatting, etc., commits
4. Merge: `coord worktree merge` runs cleanly because the work is now coherent

These tasks **must run sequentially** on the same worktree (single-writer enforcement). The orchestrator dispatches one, waits for `done`, then dispatches the next. Note that `coord dispatch --all` will *report* (and skip) tasks blocked by single-writer — it won't queue them up — so for sequential pipelines, dispatch each one explicitly after `coord wait`.

## Parallel work across multiple worktrees

For independent feature streams, create one worktree per stream:

- `feature-auth` — JWT middleware
- `refactor-handlers` — handler simplification
- `migrate-schema` — database migration

Each can have its own task sequence. The 3-concurrent-worker cap applies across all worktrees combined: at any moment up to 3 workers are running, each in a different worktree (or in `none`).

## Merging strategy: incremental

Merge a worktree as soon as its work is complete. Don't batch all merges to the end of the run.

Pros:
- Faster feedback if a merge breaks something
- Base advances incrementally; downstream worktrees can rebase against the new base if needed
- Less coordination at finalize time

Cons:
- The base branch is mutated mid-run; later merges may face conflicts they wouldn't have if the base were frozen

To attempt a merge:

```
coord worktree merge <name>
```

The script:
1. Checks no running task is in the worktree (refuses if so)
2. `git checkout <base-branch>` in the base repo
3. Attempts `git merge --no-ff <branch>`
4. On success: removes worktree, deletes branch, marks state=merged
5. On conflict: aborts cleanly (`git merge --abort`), restores the previously-checked-out branch, marks state=ready-to-merge with `conflict: true`

## Resolving merge conflicts: dispatch a merge task

The script never resolves conflicts. Instead, the orchestrator dispatches a **merge task** — a fresh worker that handles the conflict resolution:

Spec template for a merge task:

```markdown
---
worktree: <name>
---

# Task: resolve merge conflicts for <name> into <base>

## Goal
Merge `cmux/<run-id>/<name>` into `<base-branch>` so it applies cleanly.

## Steps
1. From inside the worktree, fetch the latest base: `git fetch origin <base-branch>` (if appropriate; this is local-only, no remote)
2. Rebase or merge the base into this branch: `git merge <base-branch>` or `git rebase <base-branch>`
3. Resolve all conflicts in the working tree
4. Run any tests/build to verify the resolution doesn't break things
5. Commit the resolution
6. Write summary.md + result.json describing what conflicts existed and how they were resolved

After this task succeeds, the orchestrator retries `coord worktree merge <name>`, which should now succeed cleanly.
```

The merge task is just another worker — same lifecycle, same protocol. The conflict resolution happens with a fresh Claude context, no orchestrator pollution.

## Base branch advancing during the run

If the user (or another process) commits to the base branch while a run is in progress, later worktrees may need to rebase before merging. Detect this at merge time: if `git merge` fails not on conflict but on "non-fast-forward" or similar, treat it the same way — dispatch a merge task to handle the rebase.

## Cleanup at finalize

`coord finalize` refuses to complete if any worktree is still in `active` or `ready-to-merge` state. Resolve each:
- For done work: `coord worktree merge`
- For exploratory or failed work: `coord worktree abandon`

After finalize, no `cmux/<run-id>/*` branches and no `<repo>.cmux-worktrees/*` directories remain.

## What `coord` does NOT do

- **Never pushes to a remote.** All worktree operations are local. The user pushes manually after reviewing the merged base.
- **Never resolves conflicts directly.** Always delegates to a worker task.
- **Never deletes worktrees that aren't tracked in workflow.json.** If something is leftover from a crashed run, it must be cleaned up by the user (`git worktree list && git worktree remove ...`).
- **Never modifies the base branch besides merging worktrees onto it.** No commits, rebases, or amendments to base from `coord` directly.
