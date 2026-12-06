#!/usr/bin/env python3
"""Gate one pull-request head: guard, isolated build, tests, checkstyle, TSV lint.

Usage:
  python3 scripts/pr_gate.py (--head REF | --pr N) [--base REF] [--repo DIR]
                             [--worktree DIR] [--keep] [--old-base SHA]
                             [--no-tokens] [--json FILE]

  --pr N      gate the head fetched by pr_inventory.py into refs/pr-inventory/N
  --json FILE write the result record (schema_version 1) atomically

Steps, in order:
  1. The build-file diff guard runs from the head's fork base (not from the
     mainline).  A head that changes Gradle files, the wrapper or the version
     line is refused before any worktree exists and before any of its code
     runs.
  2. A detached worktree is added at the head SHA (default: a fresh directory
     under build/; --worktree DIR needs a missing or empty directory).
  3. ./gradlew runs three times with the worktree as the working directory:
     compileJava compileTestJava, test, checkstyleMain checkstyleTest.  The
     steps share one warm Gradle daemon.  Every step runs even after a
     failure, so the report is complete.
  4. scripts/check_tsv.py ./src/main/resources runs in the worktree and
     validate_data.py --plugin WORKTREE lints the worktree's tracked files as
     they are on disk after the build steps ran.
  5. The worktree this run created is removed, also when a step raised,
     unless --keep is given.  Nothing else is ever pruned or removed: the
     plugin repository carries many unrelated worktrees.
  6. The token delta between the base and the head is printed (or reported as
     SKIPPED or FAILED with a reason).  It is information only and never
     changes the exit code.

A base given as the literal master means upstream/master; the repository's
local master branch is never consulted.  The gate runs no generator: only
git, the Gradle wrapper, check_tsv.py and validate_data.py are executed, so no
generated data file is rewritten.  Runs must be serialised: the plugin's test
task uses a large heap and parallel forks.

Gating executes the head's own build scripts and tests, so run it only on
heads that have been reviewed.  The steps run with a reduced environment (the
search path, home, locale, Java and Gradle settings and proxy variables) so
tokens, SSH agent sockets and cloud credentials of the calling shell are not
handed to that code.  Each step starts in its own process group, and a
timeout kills the group so no Gradle JVM outlives its step.

Exit codes: 0 every gate step passed, 1 the diff guard refused the head or a
gate step failed, 2 unusable input (including a worktree that could not be
removed after an otherwise clean run).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pr_common as pc

if TYPE_CHECKING:
    from collections.abc import Sequence

HERE = Path(__file__).resolve().parent

GRADLE_TIMEOUT_SECONDS = 1800
GRADLE_STEPS = (
    ("build", ("compileJava", "compileTestJava")),
    ("test", ("test",)),
    ("checkstyle", ("checkstyleMain", "checkstyleTest")),
)
CHECK_TSV = "scripts/check_tsv.py"
VALIDATE_DATA = HERE / "validate_data.py"
WORK_ROOT = pc.ROOT / "build"
OUTPUT_TAIL_LINES = 40

# Environment variables the gate steps keep; everything else is dropped.  The
# gate needs no credential: it only builds and tests a local worktree.
ENV_KEEP_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "TMP",
        "TEMP",
        "TZ",
        "TERM",
        "LANG",
        "LANGUAGE",
        "JAVA_HOME",
        "JAVA_TOOL_OPTIONS",
        "JDK_JAVA_OPTIONS",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "CI",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "all_proxy",
        "SYSTEMROOT",
        "COMSPEC",
        "PATHEXT",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "GIT_TERMINAL_PROMPT",
    }
)
ENV_KEEP_PREFIXES = ("LC_", "GRADLE_")

PASS = "PASS"  # noqa: S105 - a step status label, not a password
FAIL = "FAIL"
SCHEMA_VERSION = 1
PR_REF_NAMESPACE = "refs/pr-inventory"


@dataclass
class StepResult:
    """The outcome of one gate step."""

    name: str
    argv: list[str]
    rc: int
    status: str


def gate_env() -> dict[str, str]:
    """Return the environment the gate steps run in: an allow-list of git_env()."""
    return {
        k: v
        for k, v in pc.git_env().items()
        if k in ENV_KEEP_NAMES or k.startswith(ENV_KEEP_PREFIXES)
    }


def _tail(data: bytes | str | None) -> list[str]:
    lines = pc.text(data).splitlines()
    return lines[-OUTPUT_TAIL_LINES:]


def _run_step(
    name: str, argv: Sequence[str | Path], cwd: Path, timeout: float = pc.GIT_TIMEOUT_SECONDS
) -> StepResult:
    """Run one gate step; on failure print the tail of its output.

    A step that cannot run (a timeout, a missing or non-executable binary) is
    a failed step, not unusable input: the remaining steps still run and the
    record still shows what happened.
    """
    try:
        p = pc.run(argv, cwd=cwd, timeout=timeout, env=gate_env(), kill_group=True)
    except pc.UnusableInput as e:
        print(f"step {name}: {FAIL} ({e})")
        return StepResult(name, [str(a) for a in argv], -1, FAIL)
    status = PASS if p.returncode == 0 else FAIL
    print(f"step {name}: {status} (exit {p.returncode})")
    if status == FAIL:
        for label, data in (("stdout", p.stdout), ("stderr", p.stderr)):
            lines = _tail(data)
            if lines:
                print(f"  last {len(lines)} lines of {label}:")
                for line in lines:
                    print(f"    {pc.clean(line)}")
    return StepResult(name, [str(a) for a in argv], p.returncode, status)


def _prepare_worktree(args: argparse.Namespace) -> tuple[Path, bool]:
    """Return the directory for the worktree and whether this run created it."""
    if args.worktree:
        wt = Path(args.worktree).resolve()
        if wt.exists() and (not wt.is_dir() or any(wt.iterdir())):
            raise pc.UnusableInput(f"--worktree {wt} must not exist or be an empty directory")
        return wt, False
    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="pr-gate-", dir=WORK_ROOT)), True


def _add_worktree(repo: str | Path, wt: Path, head_sha: str, *, made_dir: bool) -> None:
    p = pc.git_rc(repo, "worktree", "add", "--detach", str(wt), head_sha)
    if p.returncode != 0:
        if made_dir:
            with contextlib.suppress(OSError):
                wt.rmdir()
        raise pc.UnusableInput(
            f"git worktree add failed with exit code {p.returncode}: {pc.tail(p.stderr)}"
        )


def _remove_worktree(repo: str | Path, wt: Path) -> bool:
    """Remove exactly the worktree this run created; True when it is gone."""
    p = pc.git_rc(repo, "worktree", "remove", "--force", str(wt))
    if p.returncode != 0 or wt.exists():
        print(
            f"error: could not remove worktree {wt}: "
            f"{pc.tail(p.stderr) or 'directory still exists'}",
            file=sys.stderr,
        )
        return False
    return True


def _run_steps(wt: Path) -> list[StepResult]:
    steps: list[StepResult] = []
    for name, tasks in GRADLE_STEPS:
        steps.append(_run_step(name, ["./gradlew", *tasks], wt, GRADLE_TIMEOUT_SECONDS))
    steps.append(_run_step("check_tsv", [sys.executable, CHECK_TSV, "./src/main/resources"], wt))
    steps.append(
        _run_step(
            "validate_data", [sys.executable, str(VALIDATE_DATA), "--plugin", str(wt)], pc.ROOT
        )
    )
    return steps


def _resolve_base(value: str) -> str:
    if value in ("master", "refs/heads/master"):
        print("note: base master means upstream/master; the local master branch is never used")
        return pc.MASTER_REF
    return value


def _head_ref(args: argparse.Namespace) -> str:
    """Return the head ref to gate: --head as given, or the inventoried PR head."""
    if args.pr is None:
        return pc.check_ref_arg(args.head)
    ref = f"{PR_REF_NAMESPACE}/{args.pr}"
    try:
        pc.resolve(args.repo, ref)
    except pc.UnusableInput:
        raise pc.UnusableInput(
            f"{ref} not found: run scripts/pr_inventory.py first, or pass --head"
        ) from None
    return ref


def _token_report(
    args: argparse.Namespace, repo: str | Path, base_sha: str, head_sha: str
) -> dict[str, Any]:
    """Print and return the token record; never raises, never gates."""
    record: dict[str, Any] = {"delta": None, "head": None, "base": None, "note": None}
    if args.no_tokens:
        record["note"] = "skipped: --no-tokens"
        return record
    counter = pc.load_token_counter()
    if not counter.available:
        record["note"] = f"skipped: {counter.reason}"
        print(f"token delta: SKIPPED ({counter.reason})")
        return record
    try:
        head_tokens, head_files = counter.measure(repo, head_sha)
        base_tokens, _ = counter.measure(repo, base_sha)
    except pc.UnusableInput as e:
        record["note"] = f"failed: {e}"
        print(f"token delta: FAILED ({e})")
        return record
    delta = head_tokens - base_tokens
    record.update(delta=delta, head=head_tokens, base=base_tokens)
    print(
        f"token delta (base to head): {pc.signed(delta)} "
        f"(head {head_tokens} tokens, {head_files} files)"
    )
    return record


def _write_json(path: str | Path, record: dict[str, Any]) -> None:
    """Atomic write: a temp file in the target directory, then a rename."""
    try:
        pc.write_atomic(path, json.dumps(record, indent=2) + "\n")
    except OSError as e:
        raise pc.UnusableInput(f"cannot write {path}: {e}") from e


def _gate(args: argparse.Namespace, record: dict[str, Any]) -> int:
    repo = args.repo
    base_ref = _resolve_base(pc.check_ref_arg(args.base))
    head_ref = _head_ref(args)
    pc.check_ref_arg(args.old_base)
    base_sha = pc.resolve(repo, base_ref)
    head_sha = pc.resolve(repo, head_ref)

    fb = pc.fork_base(repo, head_sha, master=base_ref, old=args.old_base)
    record.update(
        head=head_ref,
        head_sha=head_sha,
        base=base_ref,
        base_sha=base_sha,
        fork_base=fb.sha,
        anchor=fb.anchor,
    )
    print(f"head: {head_sha}")
    print(f"base: {base_sha} ({base_ref})")
    print(f"fork base: {fb.sha} (anchor: {fb.anchor})")
    for warning in fb.warnings:
        print(f"warning: {warning}")

    guard = pc.diff_guard(repo, fb.sha, head_sha)
    record["guard"] = {"blocking": list(guard.blocking), "notes": list(guard.notes)}
    for note in guard.notes:
        print(f"note: {pc.clean(note)}")
    if guard.blocking:
        print(
            "refused: the head changes build files that the plugin hub rejects; nothing was built:"
        )
        for entry in guard.blocking:
            print(f"  {pc.clean(entry)}")
        return pc.EXIT_REFUSED

    if not pc.is_ancestor(repo, base_sha, head_sha):
        warning = (
            f"{head_sha[:9]} does not contain {base_sha[:9]}; the "
            "build runs on the head's own history, not on master plus "
            "the PR. Gate rebased tips."
        )
        record["rooted_warning"] = warning
        print(f"warning: {warning}")

    wt, made_dir = _prepare_worktree(args)
    _add_worktree(repo, wt, head_sha, made_dir=made_dir)
    print(f"worktree: {wt}")
    steps: list[StepResult] = []
    removed = True
    try:
        steps = _run_steps(wt)
    finally:
        if args.keep:
            print(f"worktree kept at {wt}")
        else:
            removed = _remove_worktree(repo, wt)
    record["steps"] = [
        {"name": s.name, "argv": s.argv, "rc": s.rc, "status": s.status} for s in steps
    ]

    print("summary:")
    for s in steps:
        print(f"  {s.name:<14} {s.status}")
    record["tokens"] = _token_report(args, repo, base_sha, head_sha)
    if any(s.status == FAIL for s in steps):
        return pc.EXIT_REFUSED
    return pc.EXIT_OK if removed else pc.EXIT_UNUSABLE


def execute(args: argparse.Namespace) -> int:
    """Gate the head named by `args` and return the exit code."""
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "head": None,
        "head_sha": None,
        "base": None,
        "base_sha": None,
        "fork_base": None,
        "anchor": None,
        "guard": {"blocking": [], "notes": []},
        "rooted_warning": None,
        "steps": [],
        "tokens": {"delta": None, "head": None, "base": None, "note": "not measured"},
        "exit": None,
    }
    # A run that ends in unusable input still leaves its record behind: the
    # steps and refs gathered so far are the only trace of what was gated.
    code = pc.EXIT_UNUSABLE
    try:
        code = _gate(args, record)
    finally:
        record["exit"] = code
        if args.json:
            _write_json(args.json, record)
    return code


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    p = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    p.add_argument(
        "--repo",
        default=str(pc.ROOT / "shortest-path"),
        help="local clone of the plugin repository",
    )
    p.add_argument(
        "--base",
        default=pc.MASTER_REF,
        help="mainline ref; the literal master means upstream/master",
    )
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--head", metavar="REF", help="the pull-request head to gate")
    source.add_argument(
        "--pr", type=int, metavar="N", help="gate refs/pr-inventory/N (see pr_inventory.py)"
    )
    p.add_argument(
        "--worktree",
        metavar="DIR",
        help="build here instead of a fresh directory under build/ (must not exist or be empty)",
    )
    p.add_argument("--keep", action="store_true", help="leave the worktree in place after the run")
    p.add_argument(
        "--old-base",
        default=pc.OLD_LINE_TIP,
        metavar="SHA",
        help="reduction base anchoring branches stacked on the old line",
    )
    p.add_argument("--no-tokens", action="store_true", help="skip the token delta report")
    p.add_argument("--json", metavar="FILE", help="write the result record to FILE")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """Run the gate from the command line."""
    args = build_parser().parse_args(argv)
    try:
        return execute(args)
    except pc.UnusableInput as e:
        print(f"error: {e}", file=sys.stderr)
        return pc.EXIT_UNUSABLE


if __name__ == "__main__":
    sys.exit(main())
