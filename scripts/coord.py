# /// script
# requires-python = ">=3.11"
# dependencies = ["click>=8.1"]
# ///
"""coord — orchestrator CLI for the cmux-orchestrate skill.

Invoke via `uv run scripts/coord.py <subcommand>` from the skill directory,
or `uv run /abs/path/to/coord.py …` from anywhere. uv reads the PEP 723
metadata above to provision the click dependency on first run.

Manages a "run" directory under ~/.cmux-coord/<run-id>/ and spawns/monitors
worker agents in cmux panes against per-task git worktrees.

All subcommands except `init` and `worker-init` assume cwd is the run dir
(or COORD_RUN_DIR is set).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import click

DEFAULT_CONCURRENCY_CAP = 3
STALL_THRESHOLD_SECONDS = 120
HEARTBEAT_INTERVAL_SECONDS = 30
DEFAULT_WAIT_TIMEOUT = 1800
SPAWN_SETTLE_SECONDS = 1.0
TUI_LOAD_SECONDS = 8.0


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_to_epoch(iso: str) -> int:
    return int(
        datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")
        .replace(tzinfo=timezone.utc)
        .timestamp()
    )


# ---------------------------------------------------------------------------
# Run dir + JSON
# ---------------------------------------------------------------------------

def run_dir() -> Path:
    rd = Path(os.environ.get("COORD_RUN_DIR", os.getcwd()))
    if not (rd / "run.json").exists():
        click.echo(f"error: not a run dir (no run.json): {rd}", err=True)
        sys.exit(1)
    return rd


def task_dir(rd: Path, task_id: str) -> Path:
    return rd / "tasks" / task_id


def load_json(path: Path) -> dict:
    return json.loads(path.read_text())


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Events + wakeup
# ---------------------------------------------------------------------------

def log_event(rd: Path, msg: str) -> None:
    with (rd / "events.log").open("a") as f:
        f.write(f"{now_iso()} {msg}\n")


def wake_orchestrator() -> None:
    subprocess.run(
        ["cmux", "wait-for", "-S", "coord-wakeup"],
        check=False, capture_output=True,
    )


# ---------------------------------------------------------------------------
# Frontmatter
# ---------------------------------------------------------------------------

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def parse_frontmatter(spec_path: Path) -> dict:
    text = spec_path.read_text()
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}
    fm: dict = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            fm[k.strip()] = v.strip()
    return fm


def task_worktree(spec_path: Path) -> str:
    return parse_frontmatter(spec_path).get("worktree", "none") or "none"


# ---------------------------------------------------------------------------
# Shell quoting (for the bootstrap line we send into the spawned pane)
# ---------------------------------------------------------------------------

def shquote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


# ===========================================================================
# CLI root
# ===========================================================================

@click.group()
def cli() -> None:
    """coord — cmux-orchestrate worker pool manager."""


# ===========================================================================
# coord init
# ===========================================================================

_SPEC_STUB = """# Run spec

Headline: {headline}

> **TODO (orchestrator):** This is a stub. Replace with the full intent before
> planning. Pull the content from one of:
> - The current conversation (synthesize and write directly via the Write tool)
> - A Notion / Linear / docs URL (fetch via MCP, paste here)
> - A local markdown file (next time, pass --spec-file at coord init)
> - Just keep the headline if the work is genuinely simple — but be deliberate.
>
> The spec is **immutable** once written. Capture goals, constraints, and what
> is explicitly out of scope. plan.md will reference this and translate it into
> a task graph.
"""

_PLAN_SKELETON = """# Plan for run {run_id}

Headline: {headline}
Spec: ./spec.md  ← read this first; it is the authoritative intent

Base: {base_branch} @ {base_sha}
Base repo: {base_repo}

## Worktrees
(none yet)

## Tasks
(none yet)

## Dispatch order rationale
(to be filled in as the plan develops)
"""


@cli.command()
@click.argument("headline")
@click.option(
    "--spec-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Copy this markdown file as the immutable run spec.",
)
@click.option("--spec-stdin", is_flag=True, help="Read the run spec from stdin.")
@click.option("--force", is_flag=True, help="Allow init on a dirty base repo.")
def init(headline: str, spec_file: Path | None, spec_stdin: bool, force: bool) -> None:
    """Create a new run dir and snapshot the base branch."""
    if spec_file and spec_stdin:
        raise click.UsageError("--spec-file and --spec-stdin are mutually exclusive")

    try:
        base_repo = Path(subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"], text=True,
        ).strip())
    except subprocess.CalledProcessError:
        click.echo("error: not inside a git repository", err=True)
        sys.exit(1)

    base_branch = subprocess.check_output(
        ["git", "-C", str(base_repo), "branch", "--show-current"], text=True,
    ).strip()
    base_sha = subprocess.check_output(
        ["git", "-C", str(base_repo), "rev-parse", "HEAD"], text=True,
    ).strip()

    if not force:
        unstaged = subprocess.run(
            ["git", "-C", str(base_repo), "diff", "--quiet"], check=False,
        ).returncode != 0
        staged = subprocess.run(
            ["git", "-C", str(base_repo), "diff", "--cached", "--quiet"], check=False,
        ).returncode != 0
        if unstaged or staged:
            click.echo(
                "error: base repo has uncommitted changes; commit or stash, "
                "or pass --force", err=True,
            )
            sys.exit(1)

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    rid = f"run-{ts}-{secrets.token_hex(2)}"
    rd = Path.home() / ".cmux-coord" / rid
    (rd / "tasks").mkdir(parents=True)

    write_json(rd / "run.json", {
        "run_id": rid,
        "user_request": headline,
        "base_branch": base_branch,
        "base_sha": base_sha,
        "base_repo_path": str(base_repo),
        "created_at": now_iso(),
        "concurrency_cap": DEFAULT_CONCURRENCY_CAP,
    })
    write_json(rd / "workflow.json", {"worktrees": {}, "tasks": {}})
    (rd / "events.log").touch()
    (rd / ".last-wait-cursor").write_text("0")

    spec_path = rd / "spec.md"
    if spec_file:
        shutil.copy(spec_file, spec_path)
        spec_source = f"file:{spec_file}"
    elif spec_stdin:
        spec_path.write_text(sys.stdin.read())
        spec_source = "stdin"
    else:
        spec_path.write_text(_SPEC_STUB.format(headline=headline))
        spec_source = "stub"

    (rd / "plan.md").write_text(_PLAN_SKELETON.format(
        run_id=rid, headline=headline,
        base_branch=base_branch, base_sha=base_sha, base_repo=base_repo,
    ))

    log_event(rd, f"run-initialized run-id={rid}")

    click.echo("Run initialized.")
    click.echo(f"  run-id:   {rid}")
    click.echo(f"  run-dir:  {rd}")
    click.echo(f"  base:     {base_branch} @ {base_sha[:8]}")
    click.echo(f"  spec:     {spec_source}")
    click.echo()
    click.echo("Next:")
    click.echo(f"  1. cd {rd}")
    if spec_source == "stub":
        click.echo("  2. Build spec.md from the source (conversation, Notion, file, or keep stub)")
        click.echo("  3. Update plan.md with the task graph")
    else:
        click.echo("  2. Update plan.md with the task graph (spec.md is already populated)")


# ===========================================================================
# coord plan add
# ===========================================================================

@cli.group()
def plan() -> None:
    """Manage the task queue."""


@plan.command("add")
@click.argument("spec_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--id", "task_id", help="Task id (default: spec filename stem).")
def plan_add(spec_path: Path, task_id: str | None) -> None:
    """Register a task spec in the queue.

    Copies SPEC_PATH to tasks/<id>/spec.md and marks the task as queued in
    workflow.json. Validates that the spec has a worktree: frontmatter field.
    """
    rd = run_dir()
    if not task_id:
        task_id = spec_path.stem
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", task_id):
        click.echo(f"error: task id must match [a-zA-Z0-9_-]+: {task_id}", err=True)
        sys.exit(2)

    td = task_dir(rd, task_id)
    if td.exists():
        click.echo(f"error: task '{task_id}' already exists at {td}", err=True)
        sys.exit(1)

    fm = parse_frontmatter(spec_path)
    if "worktree" not in fm:
        click.echo(
            "error: spec frontmatter missing 'worktree:' field "
            "(use 'worktree: none' for read-only tasks)", err=True,
        )
        sys.exit(1)
    worktree = fm["worktree"] or "none"

    td.mkdir(parents=True)
    shutil.copy(spec_path, td / "spec.md")

    workflow = load_json(rd / "workflow.json")
    workflow["tasks"][task_id] = {
        "state": "queued",
        "worktree": worktree,
        "queued_at": now_iso(),
    }
    write_json(rd / "workflow.json", workflow)

    log_event(rd, f"task-queued task={task_id} worktree={worktree}")
    click.echo(f"Queued task '{task_id}' (worktree: {worktree})")


# ===========================================================================
# coord dispatch
# ===========================================================================

class _CapReached(Exception):
    pass


class _WorktreeBusy(Exception):
    pass


@cli.command()
@click.argument("task_ids", nargs=-1)
@click.option("--all", "dispatch_all", is_flag=True, help="Dispatch all queued tasks.")
def dispatch(task_ids: tuple[str, ...], dispatch_all: bool) -> None:
    """Spawn workers for one or more tasks (subject to concurrency cap)."""
    rd = run_dir()

    if dispatch_all and task_ids:
        raise click.UsageError("pass either explicit task ids or --all, not both")
    if not dispatch_all and not task_ids:
        raise click.UsageError("pass task ids or --all")

    workflow = load_json(rd / "workflow.json")

    if dispatch_all:
        candidates = [tid for tid, t in workflow["tasks"].items() if t.get("state") == "queued"]
        if not candidates:
            click.echo("(no queued tasks)")
            return
    else:
        candidates = list(task_ids)
        for tid in candidates:
            if not (task_dir(rd, tid) / "spec.md").exists():
                click.echo(f"error: unknown task '{tid}' (no tasks/{tid}/spec.md)", err=True)
                sys.exit(1)

    spawned: list[str] = []
    skipped: list[tuple[str, str]] = []
    deferred: list[str] = []

    for tid in candidates:
        try:
            _spawn_one(rd, tid)
            spawned.append(tid)
        except _CapReached:
            deferred.append(tid)
        except _WorktreeBusy as e:
            skipped.append((tid, str(e)))

    for tid in spawned:
        click.echo(f"spawned: {tid}")
    for tid, why in skipped:
        click.echo(f"skipped: {tid} ({why})")
    for tid in deferred:
        click.echo(f"deferred: {tid} (concurrency cap reached)")

    if not spawned:
        sys.exit(1)


def _spawn_one(rd: Path, task_id: str) -> None:
    """Register a worker pane for one task. Mirrors coord-spawn (bash)."""
    td = task_dir(rd, task_id)
    spec = td / "spec.md"
    if not spec.exists():
        raise click.ClickException(f"spec not found: {spec}")

    run = load_json(rd / "run.json")
    workflow = load_json(rd / "workflow.json")
    cap = run["concurrency_cap"]
    base_repo = run["base_repo_path"]

    running_count = sum(
        1 for t in workflow["tasks"].values() if t.get("state") == "running"
    )
    if running_count >= cap:
        raise _CapReached()

    worktree = task_worktree(spec)

    if worktree != "none":
        for tid_, t in workflow["tasks"].items():
            if t.get("state") == "running" and t.get("worktree") == worktree:
                raise _WorktreeBusy(f"worktree '{worktree}' busy with {tid_}")

        wt_entry = workflow["worktrees"].get(worktree)
        if not wt_entry:
            click.echo(
                f"info: worktree '{worktree}' not yet created; creating it",
                err=True,
            )
            _worktree_create(rd, worktree, run["base_branch"])
            workflow = load_json(rd / "workflow.json")
            wt_entry = workflow["worktrees"][worktree]
        worktree_path = wt_entry["path"]
    else:
        worktree_path = base_repo

    rpc_out = subprocess.check_output(
        ["cmux", "rpc", "pane.create", '{"direction":"right","type":"terminal"}'],
        text=True,
    )
    pane = json.loads(rpc_out)
    surface_id = pane.get("surface_id")
    if not surface_id:
        click.echo(f"error: pane.create returned no surface_id: {rpc_out}", err=True)
        sys.exit(1)

    started = now_iso()
    write_json(td / "pane.json", {
        "surface_id": surface_id,
        "started_at": started,
        "worktree": worktree,
        "worktree_path": worktree_path,
    })
    write_json(td / "status.json", {
        "state": "starting",
        "progress": 0,
        "message": "spawned",
        "updated_at": started,
    })

    workflow = load_json(rd / "workflow.json")
    workflow["tasks"][task_id] = {
        **workflow["tasks"].get(task_id, {}),
        "state": "running",
        "surface_id": surface_id,
        "worktree": worktree,
        "started_at": started,
    }
    write_json(rd / "workflow.json", workflow)

    coord_bin = Path(__file__).resolve()
    bootstrap = (
        f"env COORD_RUN_DIR={shquote(str(rd))} "
        f"COORD_TASK_ID={shquote(task_id)} "
        f"uv run {shquote(str(coord_bin))} worker-init "
        f"{shquote(str(rd))} {shquote(task_id)}"
    )

    # Brief pause so the fresh shell in the new pane is ready to receive input.
    time.sleep(SPAWN_SETTLE_SECONDS)
    subprocess.run(
        ["cmux", "send", "--surface", surface_id, "--", bootstrap],
        check=True, capture_output=True,
    )
    time.sleep(0.2)
    subprocess.run(
        ["cmux", "send-key", "--surface", surface_id, "enter"],
        check=True, capture_output=True,
    )

    # Wait for claude TUI to load, then auto-submit the prompt
    # (`claude "<prompt>"` loads the prompt as a draft; doesn't auto-send).
    time.sleep(TUI_LOAD_SECONDS)
    subprocess.run(
        ["cmux", "send-key", "--surface", surface_id, "enter"],
        check=True, capture_output=True,
    )

    log_event(
        rd,
        f"task-spawned task={task_id} surface={surface_id} worktree={worktree}",
    )
    wake_orchestrator()


# ===========================================================================
# coord wait
# ===========================================================================

@cli.command()
@click.option("--timeout", type=int, default=DEFAULT_WAIT_TIMEOUT)
def wait(timeout: int) -> None:
    """Block until something interesting happens; emit new events."""
    rd = run_dir()
    _reconcile(rd)
    if _emit_new_events(rd):
        return

    subprocess.run(
        ["cmux", "wait-for", "coord-wakeup", "--timeout", str(timeout)],
        check=False, capture_output=True,
    )

    _reconcile(rd)
    if not _emit_new_events(rd):
        click.echo(f"{now_iso()} wait-timeout no new events")


_SURFACE_DEAD_PATTERNS = ("not_found", "not a terminal")


def _surface_alive(surface_id: str) -> bool | None:
    """Probe whether a cmux surface is usable as a worker target.

    Returns True if it's a live terminal, False if cmux reports the surface
    is gone or no longer a terminal, None if the state is uncertain (cmux
    unreachable, timeout). Callers should only mutate task state on a
    definitive False.

    A surface that "exists but is not a terminal" counts as dead: the
    worker pane has been replaced or torn down, so the orchestrator can
    no longer read its scrollback or send signals to it. The heartbeat
    may keep updating from a process orphaned by the lost terminal, so
    surface state — not heartbeat freshness — is the authoritative signal.
    """
    if not surface_id:
        return None
    try:
        result = subprocess.run(
            ["cmux", "read-screen", "--surface", surface_id, "--lines", "1"],
            check=False, capture_output=True, text=True, timeout=5,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode == 0:
        return True
    stderr = result.stderr or ""
    if any(pat in stderr for pat in _SURFACE_DEAD_PATTERNS):
        return False
    return None


def _reconcile(rd: Path) -> None:
    workflow = load_json(rd / "workflow.json")
    now = int(time.time())
    changed = False
    for tid, t in workflow["tasks"].items():
        old_state = t.get("state")
        if old_state not in {"running", "stalled", "starting"}:
            continue
        td = task_dir(rd, tid)
        done_marker = td / "done"
        status_file = td / "status.json"
        new_state = old_state
        age = 0
        orphaned = False

        if done_marker.exists():
            if status_file.exists():
                status_state = load_json(status_file).get("state", "done")
            else:
                status_state = "done"
            new_state = "failed" if status_state == "failed" else "done"
        else:
            surface_id = t.get("surface_id", "")
            alive = _surface_alive(surface_id) if surface_id else None
            if alive is False:
                new_state = "failed"
                orphaned = True
            elif status_file.exists():
                status = load_json(status_file)
                status_state = status.get("state", "running")
                updated = status.get("updated_at")
                if status_state == "failed":
                    new_state = "failed"
                elif updated:
                    try:
                        upd_epoch = iso_to_epoch(updated)
                    except ValueError:
                        upd_epoch = now
                    age = now - upd_epoch
                    new_state = "stalled" if age > STALL_THRESHOLD_SECONDS else "running"

        if new_state != old_state:
            t["state"] = new_state
            changed = True
            if new_state == "done":
                log_event(rd, f"task-completed task={tid}")
            elif new_state == "failed":
                if orphaned:
                    log_event(
                        rd,
                        f"task-orphaned task={tid} surface={t.get('surface_id', '')}",
                    )
                else:
                    log_event(rd, f"task-failed task={tid}")
            elif new_state == "stalled":
                sid = t.get("surface_id", "")
                if sid:
                    subprocess.run(
                        ["cmux", "notify", "--surface", sid,
                         "--title", f"Worker stalled: {tid}",
                         "--body", f"No heartbeat in >{STALL_THRESHOLD_SECONDS}s"],
                        check=False, capture_output=True,
                    )
                log_event(rd, f"task-stalled task={tid} age={age}s")
            elif new_state == "running":
                log_event(rd, f"task-resumed task={tid}")

    if changed:
        write_json(rd / "workflow.json", workflow)


def _emit_new_events(rd: Path) -> bool:
    cursor_file = rd / ".last-wait-cursor"
    events_log = rd / "events.log"
    cursor = int(cursor_file.read_text().strip() or "0") if cursor_file.exists() else 0
    size = events_log.stat().st_size if events_log.exists() else 0
    if size > cursor:
        with events_log.open("rb") as f:
            f.seek(cursor)
            sys.stdout.write(f.read().decode())
        cursor_file.write_text(str(size))
        return True
    return False


# ===========================================================================
# coord status
# ===========================================================================

@cli.command()
def status() -> None:
    """Pretty-print the current state of the run."""
    rd = run_dir()
    run = load_json(rd / "run.json")
    workflow = load_json(rd / "workflow.json")

    click.echo(f"Run:        {run['run_id']}")
    click.echo(f"Request:    {run['user_request']}")
    click.echo(f"Base:       {run['base_branch']} @ {run['base_sha'][:8]}")
    click.echo(f"Cap:        {run['concurrency_cap']} concurrent")
    click.echo()

    click.echo("Worktrees:")
    if not workflow["worktrees"]:
        click.echo("  (none)")
    else:
        rows = [(name, w["state"], w["branch"]) for name, w in workflow["worktrees"].items()]
        widths = [max(len(r[i]) for r in rows) for i in range(3)]
        for name, st, br in rows:
            click.echo(f"  {name:<{widths[0]}}  {st:<{widths[1]}}  {br}")
    click.echo()

    click.echo("Tasks:")
    if not workflow["tasks"]:
        click.echo("  (none)")
        return

    now = int(time.time())
    for tid, t in workflow["tasks"].items():
        st = t.get("state", "?")
        wt = t.get("worktree", "none")
        sid = t.get("surface_id", "")
        age = ""
        msg = ""
        if st in {"running", "stalled", "starting"}:
            sf = task_dir(rd, tid) / "status.json"
            if sf.exists():
                s = load_json(sf)
                msg = s.get("message", "")
                upd = s.get("updated_at")
                if upd:
                    try:
                        age = f"{now - iso_to_epoch(upd)}s"
                    except ValueError:
                        age = ""
        click.echo(
            f"  {tid:<12}  {st:<9}  {wt:<16}  surface={sid:<10}  hb={age:<6}  {msg}"
        )


# ===========================================================================
# coord summary
# ===========================================================================

@cli.command()
@click.argument("task_id")
def summary(task_id: str) -> None:
    """Print a task's summary.md and result.json."""
    rd = run_dir()
    td = task_dir(rd, task_id)
    if not td.is_dir():
        click.echo(f"error: no task dir for {task_id}", err=True)
        sys.exit(1)

    click.echo(f"=== task: {task_id} ===")
    click.echo()
    sm = td / "summary.md"
    if sm.exists():
        click.echo("--- summary.md ---")
        click.echo(sm.read_text())
    else:
        click.echo("(no summary.md)")
    click.echo()
    click.echo("--- result.json ---")
    rj = td / "result.json"
    if rj.exists():
        click.echo(json.dumps(load_json(rj), indent=2))
    else:
        click.echo("(no result.json)")


# ===========================================================================
# coord screen
# ===========================================================================

@cli.command()
@click.argument("task_id")
@click.option("--lines", type=int, default=None)
def screen(task_id: str, lines: int | None) -> None:
    """Read the worker pane's scrollback (debugging)."""
    rd = run_dir()
    pj = task_dir(rd, task_id) / "pane.json"
    if not pj.exists():
        click.echo(f"error: no pane.json for {task_id}", err=True)
        sys.exit(1)
    sid = load_json(pj)["surface_id"]
    cmd = ["cmux", "read-screen", "--surface", sid, "--scrollback"]
    if lines is not None:
        cmd += ["--lines", str(lines)]
    subprocess.run(cmd, check=False)


# ===========================================================================
# coord cancel
# ===========================================================================

@cli.command()
@click.argument("task_id")
def cancel(task_id: str) -> None:
    """Kill a worker; pane stays open for forensics."""
    rd = run_dir()
    pj = task_dir(rd, task_id) / "pane.json"
    if not pj.exists():
        click.echo(f"error: no pane.json for {task_id}", err=True)
        sys.exit(1)
    sid = load_json(pj)["surface_id"]
    subprocess.run(["cmux", "send-key", "--surface", sid, "ctrl+c"],
                   check=False, capture_output=True)
    time.sleep(1)
    subprocess.run(["cmux", "send-key", "--surface", sid, "ctrl+c"],
                   check=False, capture_output=True)

    workflow = load_json(rd / "workflow.json")
    if task_id in workflow["tasks"]:
        workflow["tasks"][task_id]["state"] = "cancelled"
        workflow["tasks"][task_id]["cancelled_at"] = now_iso()
        write_json(rd / "workflow.json", workflow)
    log_event(rd, f"task-cancelled task={task_id}")
    wake_orchestrator()
    click.echo(f"Cancelled {task_id} (pane left open at {sid} for inspection)")


# ===========================================================================
# coord finalize
# ===========================================================================

@cli.command()
def finalize() -> None:
    """Verify cleanup and write run-summary.md."""
    rd = run_dir()
    workflow = load_json(rd / "workflow.json")
    run = load_json(rd / "run.json")

    active = {"running", "stalled", "starting"}
    running = [tid for tid, t in workflow["tasks"].items() if t.get("state") in active]
    if running:
        click.echo("error: tasks still running or stalled:", err=True)
        for tid in running:
            click.echo(f"  {tid}", err=True)
        click.echo("cancel or wait for completion before finalize", err=True)
        sys.exit(1)

    unresolved = [
        (name, w["state"]) for name, w in workflow["worktrees"].items()
        if w.get("state") not in {"merged", "abandoned"}
    ]
    if unresolved:
        click.echo("error: unresolved worktrees:", err=True)
        for name, st in unresolved:
            click.echo(f"  {name} ({st})", err=True)
        click.echo("merge or abandon each worktree before finalize", err=True)
        sys.exit(1)

    summary_path = rd / "run-summary.md"
    lines = [
        f"# Run summary: {run['run_id']}",
        "",
        f"User request: {run['user_request']}",
        "",
        f"Base: {run['base_branch']} @ {run['base_sha'][:8]}",
        f"Started: {run['created_at']}",
        f"Finalized: {now_iso()}",
        "",
        "## Tasks",
    ]
    for tid, t in workflow["tasks"].items():
        lines.append(
            f"- **{tid}** ({t.get('state', '?')}) — worktree: {t.get('worktree', 'none')}"
        )
    lines.append("")
    lines.append("## Worktrees")
    for name, w in workflow["worktrees"].items():
        lines.append(
            f"- **{name}** — {w.get('state', '?')} — branch: {w.get('branch', '?')}"
        )
    lines.append("")
    lines.append("## Plan (final)")
    plan_md = rd / "plan.md"
    if plan_md.exists():
        lines.append(plan_md.read_text())
    summary_path.write_text("\n".join(lines) + "\n")

    log_event(rd, "run-finalized")

    click.echo("Run finalized.")
    click.echo(f"  Summary: {summary_path}")
    click.echo()
    click.echo(
        "Reminder: nothing has been pushed to a remote. "
        f"The user pushes manually after reviewing {run['base_branch']}."
    )


# ===========================================================================
# coord runs (list runs under ~/.cmux-coord/)
# ===========================================================================

def _rel_time(now: int, iso: str) -> str:
    if not iso:
        return ""
    try:
        delta = now - iso_to_epoch(iso)
    except ValueError:
        return ""
    if delta < 60:
        return f"{delta}s ago"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def _last_event_iso(events_log: Path) -> str:
    if not events_log.exists() or events_log.stat().st_size == 0:
        return ""
    try:
        with events_log.open("rb") as f:
            f.seek(max(0, events_log.stat().st_size - 4096))
            tail = f.read().decode(errors="replace")
    except OSError:
        return ""
    lines = [ln for ln in tail.strip().splitlines() if ln.strip()]
    if not lines:
        return ""
    return lines[-1].split(" ", 1)[0]


@cli.command()
@click.option("--active", is_flag=True,
              help="Show only runs with queued or running tasks.")
@click.option("--json", "as_json", is_flag=True,
              help="Output JSON instead of a table.")
def runs(active: bool, as_json: bool) -> None:
    """List all runs under ~/.cmux-coord/.

    Read-only. Use to discover a run-id to pass to `coord resume`.
    """
    root = Path.home() / ".cmux-coord"
    rows: list[dict] = []
    if root.exists():
        for rd in sorted(root.glob("run-*")):
            run_json = rd / "run.json"
            if not run_json.exists():
                continue
            try:
                run = load_json(run_json)
            except (json.JSONDecodeError, OSError):
                continue
            tasks: dict = {}
            wf_path = rd / "workflow.json"
            if wf_path.exists():
                try:
                    tasks = load_json(wf_path).get("tasks", {})
                except (json.JSONDecodeError, OSError):
                    tasks = {}
            counts = {"queued": 0, "running": 0, "done": 0, "failed": 0}
            for t in tasks.values():
                st = t.get("state", "")
                if st == "queued":
                    counts["queued"] += 1
                elif st in {"running", "stalled", "starting"}:
                    counts["running"] += 1
                elif st == "done":
                    counts["done"] += 1
                elif st == "failed":
                    counts["failed"] += 1
            if active and counts["queued"] == 0 and counts["running"] == 0:
                continue
            rows.append({
                "run_id": run.get("run_id", rd.name),
                "created_at": run.get("created_at", ""),
                "headline": run.get("user_request", ""),
                "counts": counts,
                "last_event_at": _last_event_iso(rd / "events.log"),
            })

    rows.sort(key=lambda r: r["created_at"], reverse=True)

    if as_json:
        click.echo(json.dumps(rows, indent=2))
        return
    if not rows:
        click.echo("(no active runs)" if active else "(no runs)")
        return

    now = int(time.time())
    headers = ("RUN-ID", "CREATED", "TASKS (q/r/d/f)", "LAST EVENT", "HEADLINE")
    table: list[tuple[str, ...]] = [headers]
    for r in rows:
        c = r["counts"]
        headline = r["headline"]
        if len(headline) > 60:
            headline = headline[:57] + "..."
        table.append((
            r["run_id"],
            r["created_at"],
            f"{c['queued']}/{c['running']}/{c['done']}/{c['failed']}",
            _rel_time(now, r["last_event_at"]),
            headline,
        ))
    widths = [max(len(row[i]) for row in table) for i in range(len(headers))]
    for row in table:
        click.echo("  ".join(cell.ljust(w) for cell, w in zip(row, widths)))


# ===========================================================================
# coord resume (read-only briefing for an existing run)
# ===========================================================================

@cli.command()
@click.argument("run_id")
def resume(run_id: str) -> None:
    """Print a briefing for resuming an existing run.

    Validates the run dir, reconciles task state from on-disk evidence
    (heartbeat age, done markers, status.json), and prints everything a
    fresh orchestrator needs to pick up. Does not dispatch, cancel, kill
    panes, or touch worktrees.
    """
    rd = Path.home() / ".cmux-coord" / run_id
    if not (rd / "run.json").exists():
        click.echo(f"error: no run dir at {rd}", err=True)
        sys.exit(1)

    _reconcile(rd)

    run = load_json(rd / "run.json")
    workflow = load_json(rd / "workflow.json")

    click.echo(f"Resumed {run['run_id']}")
    click.echo(f"  run-dir:  {rd}")
    click.echo(
        f"  base:     {run['base_branch']} @ {run['base_sha'][:8]}  "
        f"(repo: {run['base_repo_path']})"
    )
    click.echo(f"  headline: {run['user_request']}")
    spec_path = rd / "spec.md"
    plan_path = rd / "plan.md"
    if spec_path.exists():
        click.echo(f"  spec:     ./spec.md ({spec_path.stat().st_size} bytes)")
    if plan_path.exists():
        plan_age = _rel_time(int(time.time()),
                             datetime.fromtimestamp(plan_path.stat().st_mtime,
                                                    tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        click.echo(f"  plan:     ./plan.md (modified {plan_age})")
    click.echo()

    by_state: dict[str, list[tuple[str, dict]]] = {}
    for tid, t in workflow["tasks"].items():
        by_state.setdefault(t.get("state", "?"), []).append((tid, t))

    now = int(time.time())
    click.echo("Tasks:")
    if not workflow["tasks"]:
        click.echo("  (none)")
    else:
        order = ["queued", "starting", "running", "stalled", "done", "failed"]
        seen = set()
        for st in order:
            items = by_state.get(st, [])
            if not items:
                continue
            seen.add(st)
            click.echo(f"  {st}:")
            for tid, t in items:
                extra = ""
                if st in {"running", "stalled", "starting"}:
                    sf = task_dir(rd, tid) / "status.json"
                    if sf.exists():
                        s = load_json(sf)
                        upd = s.get("updated_at")
                        msg = s.get("message", "")
                        age = ""
                        if upd:
                            try:
                                age = f"hb {now - iso_to_epoch(upd)}s"
                            except ValueError:
                                pass
                        bits = [b for b in (age, msg) if b]
                        if bits:
                            extra = f"  ({', '.join(bits)})"
                wt = t.get("worktree", "none")
                click.echo(f"    {tid}  worktree={wt}{extra}")
        for st, items in by_state.items():
            if st in seen:
                continue
            click.echo(f"  {st}:")
            for tid, t in items:
                click.echo(f"    {tid}  worktree={t.get('worktree', 'none')}")
    click.echo()

    click.echo("Worktrees:")
    if not workflow["worktrees"]:
        click.echo("  (none)")
    else:
        for name, w in workflow["worktrees"].items():
            click.echo(
                f"  {name}  {w.get('state', '?')}  branch: {w.get('branch', '?')}"
            )
    click.echo()

    click.echo("To continue, point coord at this run and re-read intent + plan:")
    click.echo(f"  export COORD_RUN_DIR={rd}")
    click.echo("  # read spec.md and plan.md, then `coord status` and `coord wait`")


# ===========================================================================
# coord worktree
# ===========================================================================

@cli.group()
def worktree() -> None:
    """Manage git worktrees attached to the run."""


@worktree.command("create")
@click.argument("name")
@click.option("--from", "from_ref", default=None,
              help="Base ref (default: run base branch).")
def worktree_create_cmd(name: str, from_ref: str | None) -> None:
    """git worktree add at <repo>.cmux-worktrees/<name>."""
    rd = run_dir()
    run = load_json(rd / "run.json")
    _worktree_create(rd, name, from_ref or run["base_branch"])


def _worktree_create(rd: Path, name: str, from_ref: str) -> None:
    run = load_json(rd / "run.json")
    workflow = load_json(rd / "workflow.json")
    base_repo = run["base_repo_path"]
    rid = run["run_id"]

    existing = workflow["worktrees"].get(name)
    if existing:
        st = existing.get("state")
        if st not in {"abandoned", "merged"}:
            click.echo(f"error: worktree '{name}' already exists (state: {st})", err=True)
            sys.exit(1)
        del workflow["worktrees"][name]

    branch = f"cmux/{rid}/{name}"
    path = f"{base_repo}.cmux-worktrees/{name}"
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-C", base_repo, "worktree", "add", path, "-b", branch, from_ref],
        check=True,
    )

    workflow["worktrees"][name] = {
        "branch": branch,
        "path": path,
        "created_at": now_iso(),
        "state": "active",
    }
    write_json(rd / "workflow.json", workflow)
    log_event(rd, f"worktree-created name={name} branch={branch}")
    wake_orchestrator()
    click.echo(f"Created worktree '{name}' at {path} on branch {branch}")


@worktree.command("list")
def worktree_list() -> None:
    """List all worktrees and their states."""
    rd = run_dir()
    workflow = load_json(rd / "workflow.json")
    if not workflow["worktrees"]:
        click.echo("(no worktrees)")
        return
    rows = [
        (n, w["state"], w["branch"], w["path"])
        for n, w in workflow["worktrees"].items()
    ]
    widths = [max(len(r[i]) for r in rows) for i in range(3)]
    for n, st, br, p in rows:
        click.echo(f"{n:<{widths[0]}}  {st:<{widths[1]}}  {br:<{widths[2]}}  {p}")


@worktree.command("merge")
@click.argument("name")
@click.option("--into", default=None, help="Branch to merge into (default: run base).")
def worktree_merge(name: str, into: str | None) -> None:
    """Fast-forward / trivial 3-way merge into the base branch."""
    rd = run_dir()
    run = load_json(rd / "run.json")
    workflow = load_json(rd / "workflow.json")
    into = into or run["base_branch"]
    base_repo = run["base_repo_path"]

    if name not in workflow["worktrees"]:
        click.echo(f"error: no worktree '{name}'", err=True)
        sys.exit(1)
    branch = workflow["worktrees"][name]["branch"]
    path = workflow["worktrees"][name]["path"]

    running = sum(
        1 for t in workflow["tasks"].values()
        if t.get("state") == "running" and t.get("worktree") == name
    )
    if running:
        click.echo(
            f"error: {running} running task(s) still using worktree '{name}'",
            err=True,
        )
        sys.exit(1)

    saved = subprocess.check_output(
        ["git", "-C", base_repo, "branch", "--show-current"], text=True,
    ).strip()
    subprocess.run(["git", "-C", base_repo, "checkout", into],
                   check=True, capture_output=True)
    merge = subprocess.run(
        ["git", "-C", base_repo, "merge", "--no-edit", "--no-ff", branch],
        capture_output=True,
    )
    if merge.returncode == 0:
        subprocess.run(["git", "-C", base_repo, "worktree", "remove", path],
                       check=False, capture_output=True)
        if Path(path).exists():
            shutil.rmtree(path, ignore_errors=True)
        subprocess.run(["git", "-C", base_repo, "branch", "-D", branch],
                       check=False, capture_output=True)
        if saved:
            subprocess.run(["git", "-C", base_repo, "checkout", saved],
                           check=False, capture_output=True)

        workflow = load_json(rd / "workflow.json")
        workflow["worktrees"][name]["state"] = "merged"
        workflow["worktrees"][name]["merged_at"] = now_iso()
        write_json(rd / "workflow.json", workflow)
        log_event(rd, f"worktree-merged name={name} into={into}")
        wake_orchestrator()
        click.echo(
            f"Merged worktree '{name}' into {into}; worktree and branch removed"
        )
    else:
        subprocess.run(["git", "-C", base_repo, "merge", "--abort"],
                       check=False, capture_output=True)
        if saved:
            subprocess.run(["git", "-C", base_repo, "checkout", saved],
                           check=False, capture_output=True)
        workflow = load_json(rd / "workflow.json")
        workflow["worktrees"][name]["state"] = "ready-to-merge"
        workflow["worktrees"][name]["conflict"] = True
        write_json(rd / "workflow.json", workflow)
        log_event(rd, f"worktree-merge-conflict name={name} into={into}")
        wake_orchestrator()
        click.echo(
            f"error: merge conflict for '{name}' into {into}; "
            "merge aborted, branch unchanged",
            err=True,
        )
        click.echo(
            "hint: dispatch a merge task to resolve conflicts on the branch, "
            "then retry coord worktree merge",
            err=True,
        )
        sys.exit(2)


@worktree.command("abandon")
@click.argument("name")
def worktree_abandon(name: str) -> None:
    """Force-remove worktree and delete branch."""
    rd = run_dir()
    run = load_json(rd / "run.json")
    workflow = load_json(rd / "workflow.json")
    base_repo = run["base_repo_path"]

    if name not in workflow["worktrees"]:
        click.echo(f"error: no worktree '{name}'", err=True)
        sys.exit(1)
    branch = workflow["worktrees"][name]["branch"]
    path = workflow["worktrees"][name]["path"]

    subprocess.run(["git", "-C", base_repo, "worktree", "remove", "--force", path],
                   check=False, capture_output=True)
    if Path(path).exists():
        shutil.rmtree(path, ignore_errors=True)
    subprocess.run(["git", "-C", base_repo, "branch", "-D", branch],
                   check=False, capture_output=True)

    workflow["worktrees"][name]["state"] = "abandoned"
    write_json(rd / "workflow.json", workflow)
    log_event(rd, f"worktree-abandoned name={name}")
    wake_orchestrator()
    click.echo(f"Abandoned worktree '{name}'")


# ===========================================================================
# coord worker-init  (internal: invoked inside the spawned cmux pane)
# ===========================================================================

@cli.command("worker-init")
@click.argument("rd_arg", type=click.Path(path_type=Path))
@click.argument("task_id")
def worker_init(rd_arg: Path, task_id: str) -> None:
    """Worker bootstrap: cd to worktree, fork a heartbeat, exec claude.

    Invoked from inside the spawned cmux pane by `coord dispatch`. Not for
    direct use.
    """
    rd = rd_arg
    td = rd / "tasks" / task_id
    spec = td / "spec.md"

    os.environ["COORD_RUN_DIR"] = str(rd)
    os.environ["COORD_TASK_ID"] = task_id
    os.environ["COORD_TASK_DIR"] = str(td)

    if not spec.exists():
        click.echo(f"fatal: spec not found at {spec}", err=True)
        sys.exit(1)

    pane = load_json(td / "pane.json")
    worktree_path = pane["worktree_path"]
    worktree_name = pane["worktree"]

    os.chdir(worktree_path)

    # Resolve the skill's assets directory (this script lives in scripts/).
    skill_dir = Path(__file__).resolve().parent.parent
    worker_prompt_file = skill_dir / "assets" / "worker-system-prompt.md"

    write_json(td / "status.json", {
        "state": "running",
        "message": f"worker initialized in {worktree_path}",
        "updated_at": now_iso(),
    })

    # Fork the heartbeat. The child survives execvp below and refreshes
    # updated_at every 30s. It self-terminates when its parent process
    # dies: after execvp the parent is the claude TUI, so if claude exits
    # for any reason (clean done, crash, pane kill) the child gets
    # reparented (ppid changes, typically to PID 1) and breaks out.
    # Worst-case orphan lifetime = HEARTBEAT_INTERVAL_SECONDS.
    pid = os.fork()
    if pid == 0:
        initial_ppid = os.getppid()
        try:
            while True:
                time.sleep(HEARTBEAT_INTERVAL_SECONDS)
                if os.getppid() != initial_ppid:
                    break
                sf = td / "status.json"
                if sf.exists():
                    try:
                        s = load_json(sf)
                        s["updated_at"] = now_iso()
                        write_json(sf, s)
                    except Exception:
                        pass
        except Exception:
            pass
        os._exit(0)

    combined_prompt = (
        worker_prompt_file.read_text()
        + "\n\n---\n\n"
        + f"RUN_DIR: {rd}\n"
        + f"TASK_ID: {task_id}\n"
        + f"TASK_DIR: {td}\n"
        + f"WORKTREE: {worktree_name} ({worktree_path})\n\n"
        + "## Task spec\n\n"
        + spec.read_text()
    )

    # Exec claude in INTERACTIVE mode so the orchestrator (and human) can
    # watch the worker's TUI live in the cmux pane.
    #  - claude does NOT exit on its own; the worker contract instructs the
    #    agent to write result.json AND `touch $TASK_DIR/done` to signal done.
    #  - --dangerously-skip-permissions: the pane is unattended, so any
    #    permission prompt would block forever.
    #  - --name makes the worker easy to identify in cmux's window list.
    os.execvp("claude", [
        "claude",
        "--dangerously-skip-permissions",
        "--name", f"worker-{task_id}",
        combined_prompt,
    ])


if __name__ == "__main__":
    cli()
