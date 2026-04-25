---
worktree: <worktree-name-or-none>
---

# Task: <one-line title>

## Inputs

<!--
List any prior task outputs, files, or context the worker should read before starting.
Use absolute or run-relative paths.

Examples:
- The migration from task-2: ~/.cmux-coord/<run-id>/tasks/task-2/summary.md
- The schema file: src/db/schema.sql
- All .md files under docs/
-->

## Goal

<!--
A clear, scoped description of what the worker should produce or change.
Be specific about scope boundaries.

Examples:
- Add a JWT middleware at src/middleware/auth.ts that validates against env JWT_SECRET.
  Do NOT modify any existing routes.
- Run the test suite and produce a list of all failing test names.
  Do NOT attempt to fix anything.
-->

## Constraints

<!--
Optional. Hard rules the worker must follow.

Examples:
- Use TypeScript strict mode.
- Do not add new dependencies.
- All new functions must have unit tests.
-->

## Success criteria

<!--
How the worker should know it's done.

Examples:
- The middleware is exported from src/middleware/auth.ts and registered in src/app.ts.
- All new code is committed on this worktree branch.
- summary.md describes what was added and any caveats.
-->

## Out of scope

<!--
Optional. Explicitly call out things that look related but should be deferred.

Examples:
- Adding refresh token support — defer as a followup.
- Migrating existing auth checks to use the new middleware — defer as a followup.
-->
