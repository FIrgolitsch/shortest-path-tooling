#!/usr/bin/env python3
"""Push a rebased branch to a contributor fork, dry run first, under a lease.

Usage:
  python3 scripts/push_pr_fix.py (--pr N | --url URL --branch NAME) [--gh-repo OWNER/NAME]
                                 [--repo DIR] [--src REF] [--expect SHA]
                                 [--allow-inherited SHA]... [--master REF]
                                 [--old-base SHA] [--go]

  --pr N             resolve the destination from the pull request: fork URL,
                     head branch and head SHA are read fresh with gh
  --url, --branch    explicit SSH GitHub URL (the scp form, git user on
                     github.com, OWNER/NAME.git) and destination branch name
  --src              what to push (default HEAD); resolved to a SHA once, so
                     it cannot move between the dry run and the push
  --expect           the full 40 digit SHA the remote branch is expected to be
                     at (from the inventory), or an empty value for a branch
                     that must not exist yet; a different state means someone
                     pushed since
  --allow-inherited  downgrade the lint hits of one named pushed commit (full
                     SHA or a unique prefix of at least 7 characters) to a
                     listing; repeatable; only for an inherited or reworded
                     commit, never a new one; a value matching no pushed
                     commit is unusable input
  --go               really push; without it only a dry run is made

Refused (exit 1) before anything is pushed:
  - the current local branch is master, or --src names master or is a commit
    already on the mainline
  - the pushed range holds no commit of its own while the remote branch is at
    a different commit (the push would rewind or reset the branch)
  - the destination is not an explicit SSH GitHub URL (an https URL or a
    remote name such as origin or upstream is refused), or it is the
    upstream repository
  - with --pr: the pull request is not open or maintainer edits are off
  - the pushed history changes a Gradle file, the wrapper, or the version line,
    measured from the head's fork base
  - a new or reworded commit message carries an attribution line, a planning
    identifier or an at sign.  Commits that only carry over a contributor's
    existing message are listed with their hits but do not block.

A destination branch that is itself named master on a fork is allowed.

The lease is read with `git ls-remote` in the same invocation and passed to
`git push --force-with-lease=refs/heads/BRANCH:LEASE`; an absent remote branch
uses an empty lease.  With --go the lease is read again and a change since the
dry run refuses the push.  The default run changes nothing remotely.

Exit codes: 0 dry run passed or push succeeded, 1 refused or the push was
rejected, 2 unusable input.
"""

from __future__ import annotations

import argparse
import re
import shlex
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pr_common as pc

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

UPSTREAM_REPO = "Skretzo/shortest-path"
# Module-level so tests can replace it; there is deliberately no CLI flag that
# widens it.  Only the SSH form is accepted: pushes never go over https.
URL_PATTERN = re.compile(
    r"^git\x40github\.com:(?P<owner>[A-Za-z0-9_.-]+)/"
    r"(?P<name>[A-Za-z0-9_.-]+)\.git$"
)
SSH_HOST = "git" + chr(64) + "github.com"
PR_URL_TEMPLATE = SSH_HOST + ":{}.git"
FULL_SHA = re.compile(r"[0-9a-f]{40}")
ALLOW_SHA = re.compile(r"[0-9a-f]{7,40}")
MASTER_SOURCE_NAMES = frozenset({"master", "heads/master", "refs/heads/master"})
PR_FIELDS = "state,headRepository,headRefName,headRefOid,maintainerCanModify"

_FIELD = "\x1f"
_RECORD = "\x1e"
_META_FIELD_COUNT = 6
_LS_REMOTE_FIELD_COUNT = 2
_META_FORMAT = "%H%x1f%an%x1f%ae%x1f%ad%x1f%s%x1f%B%x1e"


class Refused(Exception):  # noqa: N818 - the name is part of the tooling's interface
    """A mechanical rule refused the push; mapped to exit code 1."""


# ---------- remote lease ----------


def read_lease(repo: pc.PathArg, url: str, branch: str) -> str:
    """Return the SHA the remote branch is at, or "" when it does not exist."""
    ref = f"refs/heads/{branch}"
    p = pc.git_rc(repo, "ls-remote", url, ref, timeout=pc.NETWORK_TIMEOUT_SECONDS)
    if p.returncode != 0:
        raise pc.UnusableInput(
            f"git ls-remote {url} failed with exit code {p.returncode}: "
            f"{pc.text(p.stderr).strip()[-500:]}"
        )
    for line in pc.text(p.stdout).splitlines():
        fields = line.split()
        if len(fields) >= _LS_REMOTE_FIELD_COUNT and fields[1] == ref:
            if not FULL_SHA.fullmatch(fields[0]):
                raise pc.UnusableInput(f"ls-remote returned {fields[0]!r}, not a 40 digit SHA")
            return fields[0]
    return ""


def ensure_lease_commit(repo: pc.PathArg, url: str, lease: str) -> None:
    """Make the lease commit available locally, or give up.

    The lint compares the pushed commits with the ones already on the remote
    branch, so a missing lease commit must never mean "nothing to compare".
    """
    if not lease or pc.commit_exists(repo, lease):
        return
    pc.git_rc(repo, "fetch", "--no-tags", url, lease, timeout=pc.NETWORK_TIMEOUT_SECONDS)
    if not pc.commit_exists(repo, lease):
        raise pc.UnusableInput(
            f"lease commit {lease[:9]} is not available and could not be "
            f"fetched; refusing to lint nothing"
        )


def push_argv(
    repo: pc.PathArg, url: str, branch: str, lease: str, src_sha: str, *, dry_run: bool = False
) -> list[str]:
    """Build the `git push` argument list."""
    argv = ["git", "-C", str(repo), "push"]
    if dry_run:
        argv.append("--dry-run")
    argv += [
        "--porcelain",
        f"--force-with-lease=refs/heads/{branch}:{lease}",
        url,
        f"{src_sha}:refs/heads/{branch}",
    ]
    return argv


def _run_push(argv: Sequence[str]) -> int:
    p = pc.run(argv, timeout=pc.NETWORK_TIMEOUT_SECONDS)
    for stream in (p.stdout, p.stderr):
        out = pc.text(stream).rstrip()
        if out:
            print(out)
    return p.returncode


# ---------- refusals ----------


def refuse_master_source(repo: pc.PathArg, src: str) -> None:
    """Refuse a push taken from master: the checked-out branch or --src."""
    p = pc.git_rc(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    if p.returncode == 0:
        if pc.text(p.stdout).strip() == "master":
            raise Refused("the current local branch is master; check out the branch to push first")
    elif p.returncode != 1:  # 1 is a detached HEAD, which is allowed
        raise pc.UnusableInput(
            f"git symbolic-ref failed with exit code {p.returncode}: "
            f"{pc.text(p.stderr).strip()[-300:]}"
        )
    if src in MASTER_SOURCE_NAMES:
        raise Refused(f"--src {src} is master; push a topic branch or a SHA")


def validate_destination(repo: pc.PathArg, url: str | None, branch: str) -> None:
    """Refuse a destination that is not an explicit SSH URL of a contributor fork."""
    # fullmatch: a "$" would also accept a trailing newline.
    m = URL_PATTERN.fullmatch(url or "")
    if not m:
        raise Refused(
            f"{url!r} is not an explicit SSH GitHub URL "
            f"({SSH_HOST}:OWNER/NAME.git); https, a remote name or a "
            f"path is never accepted"
        )
    if f"{m.group('owner')}/{m.group('name')}".lower() == UPSTREAM_REPO.lower():
        raise Refused(
            f"{UPSTREAM_REPO} is the upstream repository; this "
            f"wrapper only pushes to contributor forks"
        )
    pc.check_ref_arg(branch)
    p = pc.git_rc(repo, "check-ref-format", "--branch", branch)
    if p.returncode != 0:
        raise pc.UnusableInput(f"{branch!r} is not a valid branch name")


def resolve_pr(args: argparse.Namespace) -> tuple[str, str, str]:
    """Return (url, branch, head sha) of a pull request, read fresh with gh."""
    pc.check_ref_arg(args.gh_repo)
    data = pc.gh_json(["pr", "view", str(args.pr), "--repo", args.gh_repo, "--json", PR_FIELDS])
    if not isinstance(data, dict):
        raise pc.UnusableInput(f"gh pr view {args.pr} returned no object")
    if data.get("state") != "OPEN":
        raise Refused(f"PR {args.pr} is {data.get('state')}, not OPEN")
    if data.get("maintainerCanModify") is not True:
        raise Refused(f"PR {args.pr} does not allow maintainer edits")
    head_repo = data.get("headRepository")
    if not isinstance(head_repo, dict) or not head_repo.get("nameWithOwner"):
        raise pc.UnusableInput(f"PR {args.pr} has no head repository (the fork was deleted)")
    branch, oid = data.get("headRefName"), data.get("headRefOid")
    if (
        not isinstance(branch, str)
        or not branch
        or not isinstance(oid, str)
        or not FULL_SHA.fullmatch(oid)
    ):
        raise pc.UnusableInput(f"PR {args.pr}: gh returned an unusable head branch or SHA")
    return PR_URL_TEMPLATE.format(head_repo["nameWithOwner"]), branch, oid


# ---------- new, reworded and inherited commits ----------


@dataclass
class CommitInfo:
    """A commit to push and how it relates to the remote branch."""

    sha: str
    author_name: str
    author_email: str
    author_date: str
    subject: str
    message: str
    cls: str  # new, reworded or inherited
    match: str  # SHA of the lease-side commit it matched, or ""


def _metadata(repo: pc.PathArg, shas: Sequence[str]) -> list[list[str]]:
    if not shas:
        return []
    out = pc.git(
        repo,
        "log",
        "--no-walk=unsorted",
        "--stdin",
        "--date=raw",
        f"--format={_META_FORMAT}",
        input="\n".join(shas).encode(),
    )
    rows: list[list[str]] = []
    for raw_record in out.split(_RECORD):
        record = raw_record.lstrip("\n")
        if not record.strip():
            continue
        fields = record.split(_FIELD, _META_FIELD_COUNT - 1)
        if len(fields) != _META_FIELD_COUNT:
            raise pc.UnusableInput("unreadable git log output for a commit")
        rows.append(fields)
    return rows


def _patch_ids(repo: pc.PathArg, shas: Sequence[str]) -> dict[str, str]:
    """{commit SHA: stable patch id}; empty commits and merges have none."""
    if not shas:
        return {}
    log = pc.git_rc(
        repo,
        "log",
        "-p",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--no-walk=unsorted",
        "--stdin",
        "--format=commit %H",
        input="\n".join(shas).encode(),
    )
    if log.returncode != 0:
        raise pc.UnusableInput(
            f"git log -p failed with exit code {log.returncode}: "
            f"{pc.text(log.stderr).strip()[-300:]}"
        )
    ids = pc.git_rc(repo, "patch-id", "--stable", input=log.stdout)
    if ids.returncode != 0:
        raise pc.UnusableInput(
            f"git patch-id failed with exit code {ids.returncode}: "
            f"{pc.text(ids.stderr).strip()[-300:]}"
        )
    result: dict[str, str] = {}
    for line in pc.text(ids.stdout).splitlines():
        fields = line.split()
        if len(fields) == _LS_REMOTE_FIELD_COUNT:
            result[fields[1]] = fields[0]
    return result


def classify_commits(
    repo: pc.PathArg, pushed_spec: Sequence[str], old_spec: Sequence[str]
) -> list[CommitInfo]:
    """Return the pushed commits, oldest first, each marked new, reworded or inherited.

    Both specs are `git rev-list` arguments; `old_spec` is empty when the
    remote branch does not exist.  A pushed commit matches a remote-side one
    by author name, author email, author date and subject (a rebase keeps all
    four), else by stable patch id.  A match with an identical message is
    inherited, a match with a different message is reworded, no match is new.
    """
    pushed_shas = pc.git(repo, "rev-list", "--reverse", *pushed_spec).split()
    pushed = _metadata(repo, pushed_shas)
    old = []
    if old_spec:
        old = _metadata(repo, pc.git(repo, "rev-list", "--reverse", *old_spec).split())
    by_key: dict[tuple[str, ...], list[str]] = {}
    by_patch: dict[str, list[str]] = {}
    if old:
        for row in old:
            by_key.setdefault(tuple(row[1:5]), row)
        old_ids = _patch_ids(repo, [row[0] for row in old])
        rows_by_sha = {row[0]: row for row in old}
        for sha, patch in old_ids.items():
            by_patch.setdefault(patch, rows_by_sha[sha])
        pushed_ids = _patch_ids(repo, [row[0] for row in pushed])
    else:
        pushed_ids = {}
    commits: list[CommitInfo] = []
    for row in pushed:
        sha, name, email, date, subject, message = row
        found = by_key.get((name, email, date, subject))
        if found is None and sha in pushed_ids:
            found = by_patch.get(pushed_ids[sha])
        if found is None:
            cls, match = "new", ""
        else:
            cls = "inherited" if found[5] == message else "reworded"
            match = found[0]
        commits.append(CommitInfo(sha, name, email, date, subject, message, cls, match))
    return commits


def resolve_allowed(commits: Sequence[CommitInfo], values: Iterable[str]) -> set[str]:
    """Return the pushed SHAs named by --allow-inherited; each must name exactly one.

    A new commit is the maintainer's own text and the lint exists to guard it,
    so it can never be allow-listed.
    """
    allowed = set()
    for value in values:
        v = value.strip().lower()
        if not ALLOW_SHA.fullmatch(v):
            raise pc.UnusableInput(
                f"--allow-inherited {value!r}: give a SHA of at least 7 hex characters"
            )
        matches = [c.sha for c in commits if c.sha.startswith(v)]
        if len(matches) != 1:
            raise pc.UnusableInput(
                f"--allow-inherited {value}: matches {len(matches)} pushed "
                f"commits, expected exactly one"
            )
        chosen = next(c for c in commits if c.sha == matches[0])
        if chosen.cls == "new":
            raise pc.UnusableInput(
                f"--allow-inherited {value}: that is a new commit; fix its "
                f"message instead of allow-listing it"
            )
        allowed.add(chosen.sha)
    return allowed


# ---------- entry point ----------


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    p = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    p.add_argument(
        "--repo",
        default=str(pc.ROOT / "shortest-path"),
        help="local clone of the plugin repository",
    )
    dest = p.add_mutually_exclusive_group(required=True)
    dest.add_argument("--pr", type=int)
    dest.add_argument("--url")
    p.add_argument("--branch")
    p.add_argument("--gh-repo", default=UPSTREAM_REPO)
    p.add_argument("--src", default="HEAD")
    p.add_argument("--expect")
    p.add_argument("--allow-inherited", action="append", default=[])
    p.add_argument("--master", default=pc.MASTER_REF)
    p.add_argument("--old-base", default=pc.OLD_LINE_TIP)
    p.add_argument("--go", action="store_true")
    return p


def _hit_classes(hits: Iterable[pc.LintHit]) -> str:
    return ",".join(sorted({h.cls for h in hits}))


def _report(
    url: str,
    branch: str,
    lease: str,
    src_sha: str,
    master_sha: str,
    args: argparse.Namespace,
    fb: pc.ForkBase,
    commits: Sequence[CommitInfo],
    hits: dict[str, list[pc.LintHit]],
    guard: pc.GuardResult,
) -> None:
    # Everything below can carry contributor-controlled text; the dry run is
    # the maintainer's safety review, so no escape sequence may reach it.
    print(f"destination: {pc.clean(url)} branch {pc.clean(branch)}")
    print(f"lease: {lease or 'absent: new branch'}")
    print(f"source: {src_sha} ({pc.clean(args.src)})")
    print(f"master: {master_sha} ({pc.clean(args.master)})")
    print(f"fork base: {fb.sha} ({fb.anchor})")
    for warning in fb.warnings:
        print(f"warning: {pc.clean(warning)}")
    print(f"commits to push: {len(commits)}")
    for c in commits:
        found = _hit_classes(hits[c.sha])
        print(
            f"  {c.sha[:9]}  {c.cls}  {pc.clean(c.subject)}" + (f"  hits: {found}" if found else "")
        )
    if guard.blocking:
        print("build files: BLOCKED")
    else:
        print("build files: ok")
    for note in guard.notes:
        print(f"note: {pc.clean(note)}")


def _execute(args: argparse.Namespace) -> int:
    repo = args.repo
    if args.pr is not None and args.branch:
        raise pc.UnusableInput("--branch cannot be used with --pr")
    if args.pr is None and not args.branch:
        raise pc.UnusableInput("--branch is required with --url")

    if args.expect is not None and args.expect != "" and not FULL_SHA.fullmatch(args.expect):
        raise pc.UnusableInput(
            f"--expect {args.expect!r}: give the full 40 digit SHA, or an "
            f"empty value for a branch that must not exist"
        )

    refuse_master_source(repo, args.src)
    pr_oid = None
    if args.pr is not None:
        url, branch, pr_oid = resolve_pr(args)
    else:
        url, branch = args.url, args.branch
    validate_destination(repo, url, branch)
    src_sha = pc.resolve(repo, args.src)
    master_sha = pc.resolve(repo, args.master)
    if pc.is_ancestor(repo, src_sha, master_sha):
        raise Refused(
            f"--src {args.src} ({src_sha[:9]}) is already on {args.master}; "
            f"pushing it would reset the branch to the mainline"
        )

    lease = read_lease(repo, url, branch)
    if pr_oid is not None and lease != pr_oid:
        raise Refused(
            f"PR head moved between reads: gh says {pr_oid[:9]}, the remote "
            f"branch is at {lease[:9] or 'nothing'}"
        )
    if args.expect is not None and args.expect != lease:
        raise Refused(
            f"remote branch is at {lease[:9] or 'nothing'}, expected "
            f"{args.expect[:9]}: someone pushed; re-run the inventory"
        )
    if lease == src_sha:
        print(f"nothing to push: {branch} is already at {src_sha[:9]}")
        return pc.EXIT_OK

    ensure_lease_commit(repo, url, lease)
    pushed_spec = [src_sha, f"^{master_sha}"] + ([f"^{lease}"] if lease else [])
    old_spec = [lease, f"^{master_sha}"] if lease else []
    commits = classify_commits(repo, pushed_spec, old_spec)
    if not commits and lease:
        raise Refused(
            f"{src_sha[:9]} adds no commit beyond {lease[:9]} or {args.master}; "
            f"pushing it would rewind or reset the remote branch"
        )
    allowed = resolve_allowed(commits, args.allow_inherited)
    hits = {c.sha: pc.lint_text(f"commit {c.sha[:9]}", c.message, strip=True) for c in commits}
    fb = pc.fork_base(repo, src_sha, master=master_sha, old=args.old_base)
    guard = pc.diff_guard(repo, fb.sha, src_sha)

    _report(url, branch, lease, src_sha, master_sha, args, fb, commits, hits, guard)
    listed = [c for c in commits if hits[c.sha] and (c.cls == "inherited" or c.sha in allowed)]
    if listed:
        print("inherited or allowed commits with lint hits (not blocking):")
        for c in listed:
            for h in hits[c.sha]:
                print(f"  {c.sha[:9]}  {h.cls}  {h.text!r}")

    refusals: list[str] = []
    for c in commits:
        if c.cls != "inherited" and c.sha not in allowed:
            refusals.extend(
                f"commit {c.sha[:9]} ({c.cls}) lint hit [{h.cls}] {h.text!r}" for h in hits[c.sha]
            )
    refusals.extend(
        f"build change in the pushed history: {pc.clean(path)}" for path in guard.blocking
    )
    if refusals:
        for line in refusals:
            print(f"refused: {line}", file=sys.stderr)
        return pc.EXIT_REFUSED

    real = push_argv(repo, url, branch, lease, src_sha)
    print("push command: " + " ".join(shlex.quote(a) for a in real))
    if _run_push(push_argv(repo, url, branch, lease, src_sha, dry_run=True)) != 0:
        return pc.EXIT_REFUSED
    if not args.go:
        print("dry run only: nothing was pushed. Re-run with --go to push.")
        return pc.EXIT_OK

    if read_lease(repo, url, branch) != lease:
        raise Refused("remote branch moved after the dry run")
    return pc.EXIT_OK if _run_push(real) == 0 else pc.EXIT_REFUSED


def execute(args: argparse.Namespace) -> int:
    """Run the push for `args`; a refusal is printed and returns exit code 1."""
    try:
        return _execute(args)
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return pc.EXIT_REFUSED


def main(argv: Sequence[str] | None = None) -> int:
    """Run the wrapper from the command line."""
    args = build_parser().parse_args(argv)
    try:
        return execute(args)
    except pc.UnusableInput as e:
        print(f"error: {e}", file=sys.stderr)
        return pc.EXIT_UNUSABLE


if __name__ == "__main__":
    sys.exit(main())
