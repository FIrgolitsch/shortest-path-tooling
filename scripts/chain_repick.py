#!/usr/bin/env python3
"""Replay a release segment one commit at a time and check the result.

Rebuilding a release line on a changed base means replaying every commit of
the old line.  The replay must be mechanical and reproducible, so this tool
does it with the git sequencer, resolves the one kind of conflict a mechanical
import change causes, and proves afterwards that nothing was lost or added.

Subcommands

  pick --worktree WT --range A..B --log FILE [--universe FILE]
  pick --worktree WT --log FILE --continue --verdict TEXT
      Cherry-pick the commits of A..B (oldest first, no merges) onto the
      worktree's HEAD: one new commit per old commit, author, author date and
      message kept, no "cherry picked from" trailer, and a pick that turns
      empty is kept as an empty commit.  Whitespace at line ends is ignored
      when merging.  A conflict is resolved by itself only when every conflict
      block of the file holds nothing but import statements and blank lines on
      every side and lies inside the file's import section (between the
      package statement and the first declaration): the import section of the
      file is then replaced by the import section of the commit being picked,
      git's merged text stays everywhere else, and a src/main/java file is
      re-canonicalised by the wildcard rewriter.  Any other conflict leaves
      the worktree in the middle of the pick, logs the stop and exits 3
      ("hand resolution needed"); after resolving and staging it by hand,
      `--continue --verdict TEXT` records the verdict and resumes.  The log
      lists every pick: old SHA, new SHA, subject and the conflict, if any.

  map --repo R --log FILE --old A..B --new C..D [--inserted SHA[,SHA]]
      [--fix-patch FILE] --out FILE
      Prove the replay is one to one.  The old SHAs of the log(s) must equal
      A..B and the new SHAs plus the inserted commits must equal C..D; each
      pair must have the same subject and author.  A pair is "identical" when
      the two patches have the same stable patch id, "import-or-whitespace"
      when the two patches are equal after dropping import statement lines
      and whitespace (or, when the parents differ in whitespace and git
      aligned the hunks differently, when every normalised line has the same
      net change in both patches and the replayed tree equals the original's
      tree plus the fix patch apart from imports and whitespace),
      "conflict-recorded" when the log holds a conflict for
      it, otherwise "unexplained" (a hard failure).  The range-diff of the two
      ranges is stored.  Import-only pairing: a commit whose patch only adds
      or removes import lines can replay to a commit that range-diff does not
      pair with the original (on a wildcard tree the replayed diff may be
      empty or touch other import lines); range-diff then shows the original
      as an only-old row and the replay as an only-new row.  Such two rows are
      accepted only when all three hold: the log joins the two commits; the
      original's own patch touches nothing but import lines and whitespace
      (or deletes .java files that the replay deletes as well);
      and the replayed commit's tree equals the original's tree plus the fix
      patch (the original's tree as is without one) in every .java file apart
      from import lines and whitespace, and in every other file exactly.
      Every other only-old row, and any surplus of only-new rows over the
      inserted commits, is a failure.

  gate --repo R --worktree WT --tag T --old SHA --new SHA --prev-old SHA
       --prev-new SHA --inserted SHA[,SHA] --fix-patch FILE
       --classpath-file FILE --tags-before FILE --out DIR [--log FILE ...]
      Check every gate of one rebuilt release tag in a single run and write
      DIR/gate.json.  WT is a clean worktree at NEW.
        G1 suite       compileTestJava, test and both checkstyle tasks pass;
                       the resolved RuneLite client version (the gate fails if
                       it cannot be read) and the number of tests run (above
                       zero) are recorded.
        G2 hygiene     no change to the Gradle files or outside .java files
                       between OLD and NEW; every commit of PREV-NEW..NEW is a
                       logged pick, an inserted commit or the tip as the
                       re-picked marker (empty, OLD's subject and author);
                       inserted messages carry no attribution trailer and no
                       internal planning label; an inserted commit that is
                       neither the cleanup nor the wildcard commit and touches
                       ClientPlayerStateSource.java is the compile fix: its
                       patch id equals the fix patch's and its author is rsbfox
                       (--fix-author, --fix-file and --release-tags override
                       the defaults of one rebuild).
        G3 cleanup     the inserted `style:` commit passes
                       `style_cleanup.py check-diff --imports-subset`, which
                       examines .java paths only (G2 holds the other files).
        G4 wildcard    NEW is canonical for the wildcard rewriter; the inserted
                       `refactor: use wildcard imports` commit touches nothing
                       outside src/main/java, is exactly the rewriter's output
                       on its parent and compiles to the same class files as
                       its parent.
        G5 equivalence OLD plus the fix patch and NEW compile to the same class
                       files and differ in no .java file (tests included)
                       beyond import lines and whitespace.  One narrow
                       allowance exists, only when given with
                       --allow-leaf-edge-removal EDGE: the dependency-rule
                       test may lack the LEAF_EDGES.put statement of that edge
                       (the lint counts imports as edges, so removing an
                       unused import can strand the entry), and nothing else
                       beyond imports and whitespace; it is recorded in
                       gate.json.
        G6 tokens      cl100k token totals of OLD, PREV-NEW (when it differs from
                       PREV-OLD), the last pick, every inserted commit and NEW,
                       each keyed by the SHA it was measured on; NEW must be
                       below OLD.
        G7 map         with logs: the one to one map of PREV-OLD..OLD against
                       PREV-NEW..NEW has no error; without logs the old range is
                       the marker alone and PREV-NEW..NEW is exactly the
                       inserted commits plus the re-picked marker.
        G8 remote      the four upstream release tags are as listed in the
                       tags-before file and no rebuild/ branch exists on
                       upstream or origin.
      Exit 0 all gates pass, 1 a gate failed, 2 unusable input (WT dirty or
      not at NEW, a missing file).

  patched-tree --repo R --treeish T --patch FILE
      Print the tree SHA of T with the patch applied (exit 2 when it does not
      apply); no working tree is touched.

Exit codes: 0 ok, 1 a check failed, 2 unusable input, 3 (pick) a conflict
needs a hand resolution.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

import bytecode_identity as bi
import style_cleanup as sc
import wildcard_imports as wi

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent

SRC_MAIN = "src/main/java/"
PICK_FLAGS = ("-X", "ignore-space-at-eol", "--allow-empty", "--keep-redundant-commits")
FIELD, RECORD = "\x1f", "\x1e"
MARKER_LENGTH = len("<<<<<<<")


type PathArg = str | Path
# JSON documents (pick logs, gate results) have no fixed shape.
type JsonDict = dict[str, Any]
# A gate returns (passed, detail).
type GateResult = tuple[bool, JsonDict]


# The name matches the UnusableInput of the sibling scripts, which callers catch alongside it.
class UnusableInput(Exception):  # noqa: N818 - shared name across the scripts
    """Input that cannot be processed safely; mapped to exit code 2."""


# ---------- seams ----------


def run(
    argv: Sequence[str],
    cwd: PathArg | None = None,
    env: Mapping[str, str] | None = None,
    stdin: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run a command given as an argument list; stdout and stderr are bytes."""
    try:
        return subprocess.run(argv, check=False, capture_output=True, cwd=cwd, env=env, input=stdin)
    except OSError as e:
        raise UnusableInput(f"cannot run {argv[0]}: {e}") from e


def _text(data: bytes | str | None) -> str:
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="surrogateescape")
    return data or ""


def git_rc(
    repo: PathArg,
    *args: str,
    stdin: bytes | str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str, str]:
    """(returncode, stdout, stderr) of `git -C repo args...`; no exception."""
    if isinstance(stdin, str):
        stdin = stdin.encode("utf-8", errors="surrogateescape")
    full_env = dict(os.environ, GIT_EDITOR="true", **(env or {}))
    p = run(["git", "-C", str(repo), *args], env=full_env, stdin=stdin)
    return p.returncode, _text(p.stdout), _text(p.stderr)


def git(
    repo: PathArg,
    *args: str,
    stdin: bytes | str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Stdout of `git -C repo args...`; a failing git is unusable input."""
    rc, out, err = git_rc(repo, *args, stdin=stdin, env=env)
    if rc != 0:
        raise UnusableInput(
            f"git -C {repo} {' '.join(args)} failed with exit code {rc}:\n{err.strip()}"
        )
    return out


def rev_list(repo: PathArg, rng: str, *, no_merges: bool = False) -> list[str]:
    """Return the commits of `rng`, oldest first."""
    args = ["rev-list", "--reverse"] + (["--no-merges"] if no_merges else [])
    return git(repo, *args, rng).split()


def commit_info(repo: PathArg, shas: Sequence[str]) -> list[dict[str, str]]:
    """Return author, author date, subject and message of each sha, in the given order."""
    if not shas:
        return []
    fmt = FIELD.join(["%H", "%an", "%ae", "%aI", "%s", "%B"]) + RECORD
    out = git(repo, "log", "--no-walk=unsorted", f"--format={fmt}", *shas)
    infos = []
    for rec in out.split(RECORD):
        if not rec.strip():
            continue
        sha, name, email, date, subject, body = rec.lstrip("\n").split(FIELD, 5)
        infos.append(
            {
                "sha": sha,
                "author": f"{name} <{email}>",
                "date": date,
                "subject": subject,
                "message": body.strip(),
            }
        )
    return infos


def patched_tree(repo: PathArg, treeish: str, patch: PathArg) -> str:
    """Tree SHA of `treeish` with `patch` applied through a temporary index."""
    try:
        return sc.patched_tree(repo, treeish, patch)
    except sc.UnusableInput as e:
        raise UnusableInput(str(e)) from e


def check_diff(
    repo: PathArg,
    base: str,
    head: str,
    *,
    imports_subset: bool = False,
    base_patch: PathArg | None = None,
) -> tuple[list[str], Mapping[str, object]]:
    """Run `style_cleanup.check_diff`, mapping its unusable input to this module's."""
    try:
        return sc.check_diff(repo, base, head, imports_subset=imports_subset, base_patch=base_patch)
    except sc.UnusableInput as e:
        raise UnusableInput(str(e)) from e


# ---------- conflicts ----------

_MARKER = re.compile(r"^(?:<{7}|>{7}|\|{7})(?: .*)?$|^={7}$")
_PACKAGE = re.compile(r"^\s*package\s+[A-Za-z_$][\w$]*(?:\s*\.\s*[A-Za-z_$][\w$]*)*\s*;")


class ConflictBlock(TypedDict):
    """One conflict block of a merged file."""

    start: int
    ours: list[str]
    base: list[str] | None
    theirs: list[str]
    end: int


class MalformedConflictError(Exception):
    """A merged file whose conflict markers do not nest properly."""


def conflict_blocks(text: str) -> list[ConflictBlock]:
    """Return the conflict blocks of a merged file.

    Each block holds the 0-based `start` and `end` line indexes (of the opening
    and closing marker) and the lines of each side: `ours`, `base` (None
    without a ||||||| part) and `theirs`.
    """
    lines = text.split("\n")
    blocks: list[ConflictBlock] = []
    current: ConflictBlock | None = None
    side = None
    for number, raw in enumerate(lines):
        line = raw.rstrip("\r")
        if line.startswith("<<<<<<<") and (
            len(line) == MARKER_LENGTH or line[MARKER_LENGTH] == " "
        ):
            if current is not None:
                raise MalformedConflictError(f"line {number + 1}: a conflict block inside one")
            current = {"start": number, "ours": [], "base": None, "theirs": [], "end": -1}
            side = "ours"
        elif (
            current is not None
            and line.startswith("|||||||")
            and (len(line) == MARKER_LENGTH or line[MARKER_LENGTH] == " ")
        ):
            current["base"], side = [], "base"
        elif current is not None and line == "=======":
            side = "theirs"
        elif (
            current is not None
            and line.startswith(">>>>>>>")
            and (len(line) == MARKER_LENGTH or line[MARKER_LENGTH] == " ")
        ):
            current["end"] = number
            blocks.append(current)
            current, side = None, None
        elif current is not None:
            if side == "ours":
                current["ours"].append(line)
            elif side == "theirs":
                current["theirs"].append(line)
            elif current["base"] is not None:
                current["base"].append(line)
    if current is not None:
        raise MalformedConflictError("a conflict block is never closed")
    return blocks


def import_section(lines: Sequence[str]) -> tuple[int, int]:
    """Return (start, end): the half-open range of line indexes of the import section.

    It lies between the package statement and the first declaration.  Blank
    lines, import statements, `//` comments, `/* */` comments that are not
    Javadoc and conflict markers belong to it; the first other line (a Javadoc
    comment, an annotation, a class) ends it.
    """
    n, start, in_block = len(lines), 0, False
    for i, raw in enumerate(lines):
        s = raw.strip()
        if in_block:
            in_block = "*/" not in s
        elif s.startswith("/*"):
            in_block = "*/" not in s[2:]
        elif _PACKAGE.match(raw):
            start = i + 1
            break
        elif s and not s.startswith("//"):
            break
    end, in_block = start, False
    while end < n:
        raw = lines[end]
        s = raw.strip()
        if in_block:
            in_block = "*/" not in s
        elif not s or s.startswith("//") or _MARKER.match(s) or sc.IMPORT_STATEMENT.match(raw):
            pass
        elif s.startswith("/*") and not s.startswith("/**"):
            in_block = "*/" not in s[2:]
        else:
            break
        end += 1
    return start, end


def hand_reason(text: str) -> str | None:
    """Return None when every conflict block of `text` is an import-only conflict.

    That means it holds only import statements and blank lines on every side
    and lies inside the import section.  Otherwise return the reason a person
    has to resolve the file.
    """
    try:
        blocks = conflict_blocks(text)
    except MalformedConflictError as e:
        return f"malformed conflict: {e}"
    if not blocks:
        return "no conflict block in the file"
    start, end = import_section(text.split("\n"))
    for block in blocks:
        sides = [block["ours"], block["theirs"]] + (
            [block["base"]] if block["base"] is not None else []
        )
        for lines in sides:
            for line in lines:
                if line.strip() and not sc.IMPORT_STATEMENT.match(line):
                    return f"line {block['start'] + 1}: a conflict block holds code: {line.strip()}"
        if not (start <= block["start"] and block["end"] < end):
            return f"line {block['start'] + 1}: a conflict block outside the import section"
    return None


def resolve_import_conflict(merged: str, theirs: str) -> str:
    """Return `merged` with its import section replaced by the one of `theirs`.

    `theirs` is the version of the commit being picked; the text outside the
    import section is git's.
    """
    m_lines, t_lines = merged.split("\n"), theirs.split("\n")
    m_start, m_end = import_section(m_lines)
    t_start, t_end = import_section(t_lines)
    out = "\n".join(m_lines[:m_start] + t_lines[t_start:t_end] + m_lines[m_end:])
    if any(_MARKER.match(ln.rstrip("\r")) for ln in out.split("\n")):
        raise UnusableInput("a conflict marker is left after resolving the import section")
    return out


def canonical_texts(
    tree_texts: Mapping[str, str],
    resolved: Mapping[str, str],
    universe: wi.Universe,
) -> dict[str, str]:
    """Return {path: canonical text} for the resolved src/main/java files.

    They are rewritten by the wildcard rewriter against the tree (with the
    resolved texts in place); other resolved files keep their text.
    """
    texts = dict(tree_texts)
    texts.update(resolved)
    env = wi.make_env(universe, {p: t for p, t in texts.items() if p.startswith(SRC_MAIN)})
    out: dict[str, str] = {}
    for path, text in resolved.items():
        out[path] = wi.rewrite_text(text, path, env).new if path.startswith(SRC_MAIN) else text
    return out


# ---------- the sequencer loop ----------


def unmerged_stages(wt: PathArg) -> dict[str, set[int]]:
    """{path: set of stages} of the unmerged index entries."""
    out = git(wt, "ls-files", "-u", "-z")
    stages: dict[str, set[int]] = {}
    for entry in filter(None, out.split("\0")):
        meta, _, path = entry.partition("\t")
        stages.setdefault(path, set()).add(int(meta.split()[2]))
    return stages


def read_stop(wt: PathArg) -> tuple[str, list[str]] | None:
    """(sha being picked, unmerged paths) while a pick is stopped, else None."""
    rc, out, _ = git_rc(wt, "rev-parse", "-q", "--verify", "CHERRY_PICK_HEAD")
    if rc != 0:
        return None
    return out.strip(), sorted(unmerged_stages(wt))


def try_resolve(
    wt: PathArg,
    paths: Sequence[str],
    stages: Mapping[str, set[int]],
    universe: wi.Universe,
) -> str | None:
    """Resolve every path as an import-section conflict and stage it.

    Return the resolution text, or None (nothing touched) when one needs a person.
    """
    merged = {}
    for path in paths:
        if stages.get(path) != {1, 2, 3} or not path.endswith(".java"):
            return None
        try:
            text = (Path(wt) / path).read_bytes().decode("utf-8")
        except OSError, UnicodeDecodeError:
            return None
        if hand_reason(text) is not None:
            return None
        merged[path] = text
    resolved = {}
    for path, text in merged.items():
        theirs = git(wt, "show", f":3:{path}")
        resolved[path] = resolve_import_conflict(text, theirs)
    tree = wi.DiskTree(wt)
    try:
        tree_texts = {p: tree.read(p) for p in tree.paths() if p not in merged}
        final = canonical_texts(tree_texts, resolved, universe)
    except wi.UnusableInput as e:
        raise UnusableInput(str(e)) from e
    for path, text in final.items():
        (Path(wt) / path).write_bytes(text.encode("utf-8"))
    git(wt, "add", "--", *sorted(final))
    return (
        "import section of the picked commit; "
        "src/main/java files canonicalised by the wildcard rewriter"
    )


def load_log(path: PathArg) -> JsonDict:
    """Read a pick log."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise UnusableInput(f"cannot read the pick log {path}: {e}") from e


def save_log(path: PathArg, state: JsonDict) -> None:
    """Write a pick log."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def finish(wt: PathArg, state: JsonDict) -> None:
    """Pair the old commits with the new ones and verify author and message."""
    olds = state["old"]
    news = rev_list(wt, f"{state['onto']}..HEAD")
    if len(news) != len(olds):
        raise UnusableInput(
            f"{len(olds)} commits picked but {len(news)} new commits follow {state['onto']}"
        )
    old_info, new_info = commit_info(wt, olds), commit_info(wt, news)
    picks = []
    for o, n in zip(old_info, new_info, strict=False):
        for key in ("author", "date", "message"):
            if o[key] != n[key]:
                raise UnusableInput(f"{o['sha']} -> {n['sha']}: the {key} was not kept")
        picks.append(
            {
                "old": o["sha"],
                "new": n["sha"],
                "subject": o["subject"],
                "conflict": state["conflicts"].get(o["sha"]),
            }
        )
    state["picks"] = picks
    state["status"] = "complete"
    state["stopped"] = None
    state.pop("conflicts", None)
    state.pop("old", None)


def drive(
    wt: PathArg,
    state: JsonDict,
    log: PathArg,
    universe: wi.Universe,
    argv: Sequence[str],
) -> int:
    """Run the sequencer command `argv`, resolving import conflicts, until done or stopped."""
    rc, _, err = git_rc(wt, *argv)
    while rc != 0:
        stop = read_stop(wt)
        if stop is None:
            raise UnusableInput(f"git {' '.join(argv)} failed:\n{err.strip()}")
        old, paths = stop
        if not paths:
            raise UnusableInput(f"the pick of {old} stopped without a conflict:\n{err.strip()}")
        stages = unmerged_stages(wt)
        try:
            resolution = try_resolve(wt, paths, stages, universe)
        except UnusableInput as e:
            # try_resolve fails before it writes or stages anything, so the
            # worktree is still at the conflict: stop for a hand resolution
            # and keep the log (and the conflicts recorded so far) instead of
            # leaving a "running" log that --continue cannot resume.
            resolution = None
            reason = f"automatic resolution failed: {e}"
        else:
            reason = None
        if resolution is None:
            state["status"] = "stopped"
            state["stopped"] = {"old": old, "files": paths}
            if reason is not None:
                state["stopped"]["reason"] = reason
                print(f"{old}: {reason}", file=sys.stderr)
            save_log(log, state)
            print(f"hand resolution needed: {old} {' '.join(paths)}")
            return 3
        state["conflicts"][old] = {
            "files": paths,
            "class": "import-section",
            "resolution": resolution,
        }
        rc, _, err = git_rc(wt, "-c", "core.editor=true", "cherry-pick", "--continue")
    finish(wt, state)
    save_log(log, state)
    resolved = sum(1 for p in state["picks"] if p["conflict"])
    print(
        f"picked {len(state['picks'])} commits onto {state['onto']}; "
        f"{resolved} with a recorded conflict"
    )
    return 0


def require_clean(wt: PathArg) -> None:
    """Raise unless the worktree is clean."""
    if git(wt, "status", "--porcelain").strip():
        raise UnusableInput(f"{wt} is not clean")


def cmd_pick(args: argparse.Namespace) -> int:
    """Run the `pick` subcommand."""
    wt = Path(args.worktree)
    universe = wi.load_universe(args.universe or wi.DEFAULT_UNIVERSE)
    if args.continue_:
        if args.verdict is None:
            raise UnusableInput("--continue needs --verdict TEXT")
        state = load_log(args.log)
        stopped = state.get("stopped")
        if state.get("status") != "stopped" or not stopped:
            raise UnusableInput(f"{args.log} holds no stopped pick")
        stop = read_stop(wt)
        if stop is None or stop[0] != stopped["old"]:
            raise UnusableInput(f"the worktree is not stopped at {stopped['old']}")
        if stop[1]:
            raise UnusableInput("unmerged paths remain: " + " ".join(stop[1]))
        state["conflicts"][stopped["old"]] = {
            "files": stopped["files"],
            "class": "hand",
            "resolution": args.verdict,
        }
        return drive(
            wt, state, args.log, universe, ["-c", "core.editor=true", "cherry-pick", "--continue"]
        )
    if not args.range:
        raise UnusableInput("--range A..B is required")
    require_clean(wt)
    shas = rev_list(wt, args.range, no_merges=True)
    if shas != rev_list(wt, args.range):
        raise UnusableInput(f"{args.range} contains merge commits; they would be dropped")
    if not shas:
        raise UnusableInput(f"{args.range} holds no commits")
    onto = git(wt, "rev-parse", "HEAD").strip()
    state = {
        "range": args.range,
        "onto": onto,
        "status": "running",
        "stopped": None,
        "old": shas,
        "conflicts": {},
    }
    save_log(args.log, state)
    return drive(wt, state, args.log, universe, ["cherry-pick", *PICK_FLAGS, *shas])


# ---------- the one to one map ----------

_RANGE_ROW = re.compile(
    r"^ *(\d+|-):\s+([0-9a-f]+|-+)\s+([=!<>])\s+(\d+|-):\s+([0-9a-f]+|-+)\s+(.*)$"
)


def parse_range_diff(text: str) -> list[tuple[str, str | None, str | None]]:
    """Return [(marker, old abbreviation or None, new abbreviation or None)].

    One tuple per header row of `git range-diff` output.
    """
    rows: list[tuple[str, str | None, str | None]] = []
    for line in text.split("\n"):
        m = _RANGE_ROW.match(line)
        if m:
            old = None if m.group(2).startswith("-") else m.group(2)
            new = None if m.group(5).startswith("-") else m.group(5)
            rows.append((m.group(3), old, new))
    return rows


def patch_id(repo: PathArg, sha: str) -> str:
    """Return the stable patch id of a commit ("" for an empty patch)."""
    out = git(repo, "show", "--format=", "--no-color", "--no-renames", sha)
    ident = git(repo, "patch-id", "--stable", stdin=out)
    return ident.split()[0] if ident.strip() else ""


def significant_changes(diff: str) -> dict[str, tuple[str, str]]:
    """Return {file: (removed text, added text)} of a -U0 diff.

    Import statement lines and whitespace are dropped.  The changed lines of a
    file are normalised and joined, then the common beginning and end of the
    two texts is cut away, so a line that changed only in its whitespace counts
    as unchanged.  A file with nothing left is omitted.
    """
    minus: dict[str, str] = {}
    plus: dict[str, str] = {}
    path, in_hunk = "", False
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            path, in_hunk = line.rsplit(" b/", 1)[-1], False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line[:1] in ("+", "-"):
            (plus if line[0] == "+" else minus)[path] = (plus if line[0] == "+" else minus).get(
                path, ""
            ) + sc.normalise(line[1:])
    out = {}
    for path in sorted(set(minus) | set(plus)):
        a, b = minus.get(path, ""), plus.get(path, "")
        head = 0
        while head < min(len(a), len(b)) and a[head] == b[head]:
            head += 1
        a, b = a[head:], b[head:]
        tail = 0
        while tail < min(len(a), len(b)) and a[-1 - tail] == b[-1 - tail]:
            tail += 1
        a, b = a[: len(a) - tail], b[: len(b) - tail]
        if a or b:
            out[path] = (a, b)
    return out


def net_changes(diff: str) -> dict[str, dict[str, int]]:
    """Return {file: {normalised line: added minus removed}} of a -U0 diff.

    Import statement lines and whitespace are dropped, balanced lines and
    files omitted.  The net count of a line is how many more times the line is in the file
    after the commit than before it, so it does not depend on how git aligned
    the hunks: a line that one diff shows as removed and added again (because
    a whitespace-only line next to it differs in the two parents) counts zero.
    """
    net: dict[str, dict[str, int]] = {}
    path, in_hunk = "", False
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            path, in_hunk = line.rsplit(" b/", 1)[-1], False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line[:1] in ("+", "-"):
            text = sc.normalise(line[1:])
            if text:
                counts = net.setdefault(path, {})
                counts[text] = counts.get(text, 0) + (1 if line[0] == "+" else -1)
    out = {}
    for path, counts in net.items():
        unbalanced = {t: n for t, n in counts.items() if n}
        if unbalanced:
            out[path] = unbalanced
    return out


def trees_differ_only_in_imports(
    repo: PathArg, old: str, new: str, fix_patch: PathArg | None = None
) -> bool:
    """Return True when NEW's tree equals OLD's tree in every .java file but for imports.

    OLD's tree includes the fix patch, when there is one.  Import lines and
    whitespace are ignored.  A fix patch that does not apply counts as a
    difference.
    """
    try:
        return not check_diff(repo, old, new, base_patch=fix_patch)[0]
    except UnusableInput:
        return False


def classify_pair(
    repo: PathArg,
    old: str,
    new: str,
    conflict: JsonDict | None = None,
    fix_patch: PathArg | None = None,
) -> str:
    """How a replayed commit relates to its original.

    "identical": the two patches have the same stable patch id.
    "import-or-whitespace": after dropping import statement lines and
    whitespace the two patches make the same change.  When the parents differ
    in whitespace (the tag's cleanup commit sits before the picks) git can
    align the hunks of the same change differently and the positional
    comparison fails; the pair then still counts when the net change of every
    normalised line is the same in both patches AND the replayed commit's tree
    equals the original's tree (plus the fix patch) apart from import lines
    and whitespace, which also rules out a reordered or altered line.
    "conflict-recorded": the pick log holds a conflict for it (a resolved
    import section or a verdict written by hand).  Anything else is
    "unexplained", which fails the gate.
    """
    if patch_id(repo, old) == patch_id(repo, new):
        return "identical"
    diffs = [
        git(repo, "show", "--format=", "--no-color", "--no-renames", "-U0", sha)
        for sha in (old, new)
    ]
    if significant_changes(diffs[0]) == significant_changes(diffs[1]):
        return "import-or-whitespace"
    if net_changes(diffs[0]) == net_changes(diffs[1]) and trees_differ_only_in_imports(
        repo, old, new, fix_patch
    ):
        return "import-or-whitespace"
    if conflict is not None:
        return "conflict-recorded"
    return "unexplained"


def deleted_java(repo: PathArg, commit: str) -> set[str]:
    """Return the .java paths a commit deletes."""
    base, head = (
        git(repo, "rev-parse", f"{commit}{suffix}^{{tree}}").strip() for suffix in ("^", "")
    )
    return {path for status, path in sc.changed_java(repo, base, head) if status == "D"}


def accept_range_diff_pair(
    repo: PathArg,
    old: str,
    new: str | None,
    *,
    joined: bool,
    fix_patch: PathArg | None = None,
) -> JsonDict | None:
    """Accept an only-old and an only-new range-diff row as one import-only pick, or return None.

    The rows are those for `old` and `new`.  All three must hold: the pick log
    joins exactly these two commits; the old commit's own patch touches nothing
    but import lines and whitespace, except that it may delete .java files
    provided the replay deletes every one of them too; and the new commit's
    tree equals the old commit's tree plus the fix patch (the old tree as is
    when there is none) in every .java file apart from import lines and
    whitespace, and exactly in every other file.  A fix patch that does not
    apply to the old commit leaves the pair unaccepted.
    """
    if not joined or new is None:
        return None
    rc, _, _ = git_rc(repo, "diff", "--quiet", f"{old}^", old, "--", ".", ":(exclude)*.java")
    if rc != 0:
        return None
    try:
        deleted = deleted_java(repo, old)
        if deleted - deleted_java(repo, new):
            return None
        offences = [
            o
            for o in check_diff(repo, f"{old}^", old)[0]
            if not (o.endswith(": file deleted") and o[: -len(": file deleted")] in deleted)
        ]
        if offences:
            return None
        if check_diff(repo, old, new, base_patch=fix_patch)[0]:
            return None
    except UnusableInput:
        return None
    rc, _, _ = git_rc(repo, "diff", "--quiet", old, new, "--", ".", ":(exclude)*.java")
    if rc != 0:
        return None
    accepted = {
        "old": old,
        "new": new,
        "old_patch": "imports-or-whitespace",
        "tree": "equal-outside-imports",
    }
    if deleted:
        accepted["old_patch"] = "imports-whitespace-and-replayed-deletions"
        accepted["deleted"] = sorted(deleted)
    return accepted


def build_map(
    repo: PathArg,
    logs: Sequence[PathArg],
    old_range: str,
    new_range: str,
    inserted: Sequence[str],
    fix_patch: PathArg | None,
) -> JsonDict:
    """Return the map document; `errors` lists every failed check."""
    errors: list[str] = []
    old_list, new_list = rev_list(repo, old_range), rev_list(repo, new_range)
    picks = []
    for path in logs:
        state = load_log(path)
        if state.get("status") != "complete":
            raise UnusableInput(f"{path}: the pick log is not complete")
        picks += state["picks"]
    if [p["old"] for p in picks] != old_list:
        errors.append(f"the log's old commits differ from {old_range}")
    expected_new = [p["new"] for p in picks] + list(inserted)
    if sorted(expected_new) != sorted(new_list) or len(set(new_list)) != len(new_list):
        errors.append(f"the log's new commits plus the inserted ones differ from {new_range}")
    old_info = {i["sha"]: i for i in commit_info(repo, [p["old"] for p in picks])}
    new_info = {i["sha"]: i for i in commit_info(repo, [p["new"] for p in picks])}
    pairs, counts = [], {}
    for p in picks:
        o, n = old_info.get(p["old"]), new_info.get(p["new"])
        if o is None or n is None:
            errors.append(f"{p['old']} -> {p['new']}: a commit cannot be read")
            continue
        errors.extend(
            f"{p['old']} -> {p['new']}: the {key} differs"
            for key in ("subject", "author")
            if o[key] != n[key]
        )
        cls = classify_pair(repo, p["old"], p["new"], p.get("conflict"), fix_patch)
        if cls == "unexplained":
            errors.append(f"{p['old']} -> {p['new']}: unexplained difference")
        counts[cls] = counts.get(cls, 0) + 1
        pairs.append(
            {
                "old": p["old"],
                "new": p["new"],
                "subject": p["subject"],
                "class": cls,
                "conflict": (p.get("conflict") or {}).get("class"),
            }
        )
    rd = git(repo, "range-diff", "--no-color", old_range, new_range)
    rows = parse_range_diff(rd)
    marks = {m: sum(1 for r in rows if r[0] == m) for m in "=!<>"}
    joined = {p["old"]: p["new"] for p in picks}
    accepted, only_new = [], [r[2] for r in rows if r[0] == ">"]
    for marker, old_abbrev, _ in rows:
        if marker != "<" or old_abbrev is None:
            continue
        old = next((s for s in old_list if s.startswith(old_abbrev)), None)
        new = joined.get(old)
        in_new = new is not None and any(new.startswith(a) for a in only_new)
        got = None
        if old is not None:
            got = accept_range_diff_pair(repo, old, new, joined=in_new, fix_patch=fix_patch)
        if got is not None:
            accepted.append(got)
        else:
            errors.append(
                f"range-diff only-old row {old_abbrev} is not an accepted import-only pairing"
            )
    if marks[">"] - len(accepted) != len(inserted):
        errors.append(
            f"range-diff shows {marks['>']} only-new rows, {len(accepted)} of them "
            f"accepted pairs, for {len(inserted)} inserted commits"
        )
    return {
        "pairs": pairs,
        "counts": counts,
        "range_diff": marks,
        "range_diff_accepted": accepted,
        "errors": errors,
    }


def cmd_map(args: argparse.Namespace) -> int:
    """Run the `map` subcommand."""
    inserted = [s for s in (args.inserted or "").split(",") if s]
    doc = build_map(args.repo, args.log, args.old, args.new, inserted, args.fix_patch)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    print(
        f"{len(doc['pairs'])} pairs: "
        + ", ".join(f"{k}={v}" for k, v in sorted(doc["counts"].items()))
        + f"; range-diff {doc['range_diff']}; "
        f"{len(doc['range_diff_accepted'])} import-only pairing(s) accepted"
    )
    for e in doc["errors"]:
        print(f"error: {e}")
    return 1 if doc["errors"] else 0


def cmd_patched_tree(args: argparse.Namespace) -> int:
    """Run the `patched-tree` subcommand."""
    print(patched_tree(args.repo, args.treeish, args.patch))
    return 0


# ---------- the per-tag gate ----------

GATE_NAMES = ("G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8")
# Defaults of one rebuild; `gate` takes --fix-author, --fix-file and --release-tags.
FIX_AUTHOR = "rsbfox <aaron.crts@gmail.com>"
FIX_FILE = "src/main/java/shortestpath/requirement/ClientPlayerStateSource.java"
EDGE_TEST_FILE = "src/test/java/shortestpath/PluginDependencyRuleTest.java"
BUILD_PATHS = ("build.gradle", "settings.gradle", "gradle", "gradlew", "gradlew.bat", "config")
RELEASE_TAGS = ("v1.22.2", "v1.22.3", "v1.22.4", "v1.22.5")
CLEANUP_PREFIX = "style:"
WILDCARD_PREFIX = "refactor: use wildcard imports"
ATTRIBUTION = re.compile(
    r"(?im)^(?:co-authored-by|generated[ -]with|signed-off-by)\b|"
    r"cherry picked from|generated with \[?claude"
)
# G2 refuses an inserted commit message that names planning internals: a decision
# id (D-nn), a phase number ("Phase n", "36.n"), the tool's name, the planning
# directory or a verification id (V-01).  The patterns are broad on purpose, so
# an unrelated message that happens to match fails G2 and is reworded.
# Bracketed letters keep this file free of the very labels it looks for.
PLANNING_LABEL = re.compile(
    r"\b[D]-[0-9]{2}\b|[P]hase [0-9]|\b3[6]\.[0-9]|\b[G]SD\b|"
    r"\.[p]lanning|\b[V]-0[1]\b"
)
UNIVERSE = wi.DEFAULT_UNIVERSE


def gradle_run(worktree: PathArg, *tasks: str) -> tuple[str, int]:
    """Run Gradle on `worktree`; a red build is data.  Returns (output, rc)."""
    p = run(
        [str(ROOT / "gradlew"), "-p", str(Path(worktree).resolve()), *tasks, "--no-daemon"],
        cwd=str(ROOT),
    )
    return _text(p.stdout) + _text(p.stderr), p.returncode


def measure_tokens(repo: PathArg, refs: Sequence[str]) -> tuple[str, int]:
    """(output, rc) of scripts/measure_tokens.py over the refs."""
    p = run(
        [
            sys.executable,
            str(SCRIPTS / "measure_tokens.py"),
            "--ref",
            ",".join(refs),
            "--repo",
            str(repo),
        ]
    )
    return _text(p.stdout), p.returncode


def quiet(func: Callable[[list[str]], int], *args: list[str]) -> tuple[int, str]:
    """(return value, captured output) of an in-process script call."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        rc = func(*args)
    return rc, buf.getvalue()


def bytecode_identity(
    repo: PathArg, base: str, head: str, classpath_file: PathArg, work: PathArg
) -> tuple[int, str]:
    """(returncode, output) of the bytecode identity proof of two tree-ishes."""
    return quiet(
        bi.main,
        [
            "--repo",
            str(repo),
            "--base",
            base,
            "--head",
            head,
            "--classpath-file",
            str(classpath_file),
            "--work",
            str(work),
        ],
    )


def wildcard_main(*args: str) -> tuple[int, str]:
    """Run the wildcard rewriter's `main` in process."""
    return quiet(wi.main, [*args, "--universe", str(UNIVERSE)])


def ls_remote(repo: PathArg, remote: str, *patterns: str) -> tuple[int, str, str]:
    """`git ls-remote` of `remote`; (returncode, stdout, stderr)."""
    return git_rc(repo, "ls-remote", remote, *patterns)


class Ctx:
    """The inputs of one gate run, with a few lookups shared by the gates."""

    def __init__(
        self,
        repo: PathArg,
        worktree: PathArg,
        tag: str,
        old: str,
        new: str,
        prev_old: str,
        prev_new: str,
        inserted: Sequence[str],
        fix_patch: PathArg,
        classpath_file: PathArg,
        tags_before: PathArg,
        out: PathArg,
        logs: Sequence[PathArg],
        leaf_edge_removals: Sequence[str] = (),
        fix_author: str = FIX_AUTHOR,
        fix_file: str = FIX_FILE,
        release_tags: Sequence[str] = RELEASE_TAGS,
    ) -> None:
        """Hold the inputs of one gate run."""
        self.repo, self.worktree, self.tag = repo, worktree, tag
        self.fix_author, self.fix_file = fix_author, fix_file
        self.release_tags = tuple(release_tags)
        self.leaf_edge_removals = list(leaf_edge_removals)
        self.old, self.new, self.prev_old, self.prev_new = old, new, prev_old, prev_new
        self.inserted, self.fix_patch = list(inserted), fix_patch
        self.classpath_file, self.tags_before, self.out = classpath_file, tags_before, Path(out)
        self.logs = list(logs)
        self._picks: list[JsonDict] | None = None

    def picks(self) -> list[JsonDict]:
        """Return the picks of every log, loaded once."""
        if self._picks is None:
            self._picks = []
            for path in self.logs:
                state = load_log(path)
                if state.get("status") != "complete":
                    raise UnusableInput(f"{path}: the pick log is not complete")
                self._picks += state["picks"]
        return self._picks

    def info(self, sha: str) -> dict[str, str]:
        """Return author, date, subject and message of one commit."""
        return commit_info(self.repo, [sha])[0]

    def inserted_by_kind(self) -> dict[str, list[str]]:
        """{"cleanup": [...], "wildcard": [...], "other": [...]} of the inserted SHAs."""
        kinds: dict[str, list[str]] = {"cleanup": [], "wildcard": [], "other": []}
        for sha in self.inserted:
            subject = self.info(sha)["subject"]
            if subject.startswith(CLEANUP_PREFIX):
                kinds["cleanup"].append(sha)
            elif subject.startswith(WILDCARD_PREFIX):
                kinds["wildcard"].append(sha)
            else:
                kinds["other"].append(sha)
        return kinds


def is_re_picked_marker(ctx: Ctx, sha: str) -> bool:
    """Return whether `sha` is the re-picked marker: empty, with OLD's subject and author."""
    mine, old = ctx.info(sha), ctx.info(ctx.old)
    empty = (
        git(ctx.repo, "rev-parse", f"{sha}^{{tree}}").strip()
        == git(ctx.repo, "rev-parse", f"{sha}~1^{{tree}}").strip()
    )
    return empty and mine["subject"] == old["subject"] and mine["author"] == old["author"]


def fix_patch_id(ctx: Ctx) -> str:
    """Return the stable patch id of the fix patch."""
    ident = git(ctx.repo, "patch-id", "--stable", stdin=Path(ctx.fix_patch).read_text())
    return ident.split()[0] if ident.strip() else ""


def gate_g1(ctx: Ctx) -> GateResult:
    """G1: the suite and both checkstyle tasks pass."""
    detail: JsonDict = {}
    shutil.rmtree(Path(ctx.worktree) / "build" / "test-results" / "test", ignore_errors=True)
    out, rc = gradle_run(
        ctx.worktree, "compileTestJava", "test", "checkstyleMain", "checkstyleTest"
    )
    detail["gradle_exit"] = rc
    if rc != 0:
        detail["tail"] = out.strip().splitlines()[-20:]
    deps, deps_rc = gradle_run(
        ctx.worktree, "dependencies", "--configuration", "compileClasspath", "-q"
    )
    m = re.search(r"net\.runelite:client:(\S+)(?: -> (\S+))?", deps) if deps_rc == 0 else None
    detail["runelite_client"] = (m.group(2) or m.group(1)) if m else "unresolved"
    tests = 0
    unreadable: list[str] = []
    results = Path(ctx.worktree) / "build" / "test-results" / "test"
    for xml in sorted(results.glob("*.xml")):
        try:
            tests += int(ET.parse(xml).getroot().get("tests", "0"))  # noqa: S314 - Gradle's own test reports
        except ET.ParseError, ValueError, OSError:
            unreadable.append(xml.name)
    if unreadable:
        detail["unreadable_results"] = unreadable
    detail["tests"] = tests
    # The suite runs against whatever client the plugin's own build resolves
    # (latest.release), so a version other than the pinned one is recorded, not
    # failed; a probe that resolves nothing leaves the run unattributable.
    if detail["runelite_client"] == "unresolved":
        detail["problem"] = (
            "the RuneLite client version could not be read from the dependency probe"
        )
    return (
        rc == 0 and tests > 0 and "unreadable_results" not in detail and "problem" not in detail
    ), detail


def gate_g2(ctx: Ctx) -> GateResult:
    """G2: only picked, inserted or marker commits, and clean inserted messages."""
    problems: list[str] = []
    detail: JsonDict = {}
    changed = git(ctx.repo, "diff", "--name-only", ctx.old, ctx.new, "--", *BUILD_PATHS).split()
    if changed:
        problems.append("build files differ between OLD and NEW: " + ", ".join(changed))
    outside = git(
        ctx.repo, "diff", "--name-only", ctx.old, ctx.new, "--", ".", ":(exclude)*.java"
    ).split()
    if outside:
        problems.append("non-java files differ between OLD and NEW: " + ", ".join(outside))
    in_range = rev_list(ctx.repo, f"{ctx.prev_new}..{ctx.new}")
    logged = {p["new"] for p in ctx.picks()}
    foreign = []
    for sha in in_range:
        if sha in logged or sha in ctx.inserted:
            continue
        if sha == ctx.new and is_re_picked_marker(ctx, sha):
            continue
        foreign.append(sha)
    if foreign:
        problems.append("commits that are neither picked nor inserted: " + ", ".join(foreign))
    problems.extend(
        f"inserted commit {sha} is not in {ctx.prev_new}..{ctx.new}"
        for sha in ctx.inserted
        if sha not in in_range
    )
    fix_id = fix_patch_id(ctx)
    kinds = ctx.inserted_by_kind()
    for sha in ctx.inserted:
        info = ctx.info(sha)
        if ATTRIBUTION.search(info["message"]):
            problems.append(f"{sha}: the message carries an attribution trailer")
        if PLANNING_LABEL.search(info["message"]):
            problems.append(f"{sha}: the message carries an internal planning label")
    fix_commits: list[str] = []
    for sha in kinds["other"]:
        touched = git(ctx.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", sha).split()
        if ctx.fix_file not in touched:
            continue
        info = ctx.info(sha)
        if info["author"] != ctx.fix_author:
            problems.append(
                f"{sha}: the compile fix is authored by {info['author']}, not {ctx.fix_author}"
            )
        if patch_id(ctx.repo, sha) != fix_id:
            problems.append(f"{sha}: the compile fix differs from the fix patch")
        fix_commits.append(sha)
    if fix_commits:
        detail["fix_commits"] = fix_commits
    detail["problems"] = problems
    detail["range_commits"] = len(in_range)
    return not problems, detail


def gate_g3(ctx: Ctx) -> GateResult:
    """G3: the cleanup commit passes `style_cleanup.py check-diff --imports-subset`."""
    cleanup = ctx.inserted_by_kind()["cleanup"]
    if len(cleanup) != 1:
        return False, {"error": f"{len(cleanup)} inserted `style:` commits, expected one"}
    sha = cleanup[0]
    offences, summary = check_diff(ctx.repo, f"{sha}^", sha, imports_subset=True)
    return not offences, {
        "commit": sha,
        "offences": offences,
        "lines": summary["lines"],
        "files": summary["files"],
    }


def gate_g4(ctx: Ctx) -> GateResult:
    """G4: NEW is canonical for the wildcard rewriter and the wildcard commit is exact."""
    detail: JsonDict = {}
    problems: list[str] = []
    rc, out = wildcard_main("check", "--repo", str(ctx.repo), "--ref", ctx.new)
    detail["check_exit"] = rc
    if rc != 0:
        problems.append(
            "the rewriter's check fails at NEW: " + " | ".join(out.strip().splitlines()[-3:])
        )
    commits = ctx.inserted_by_kind()["wildcard"]
    if len(commits) != 1:
        problems.append(f"{len(commits)} inserted wildcard commits, expected one")
        detail["problems"] = problems
        return False, detail
    commit = commits[0]
    detail["commit"] = commit
    # The rewriter only touches src/main/java, and only that tree is compared
    # below; a wildcard commit that also edits src/test, a resource or a build
    # file would slip past G4 (and G5 tolerates import changes in any .java).
    touched = [
        p for p in git(ctx.repo, "diff", "--name-only", "-z", f"{commit}^", commit).split("\0") if p
    ]
    stray = [p for p in touched if not p.startswith(SRC_MAIN)]
    detail["files_outside_src_main"] = stray
    if stray:
        problems.append(
            "the wildcard commit touches files outside src/main/java: " + ", ".join(stray[:5])
        )
    work = ctx.out / "g4"
    shutil.rmtree(work, ignore_errors=True)
    try:
        bi.export_tree(ctx.repo, f"{commit}^", work / "parent")
        bi.export_tree(ctx.repo, commit, work / "commit")
    except bi.UnusableInput as e:
        raise UnusableInput(str(e)) from e
    rc, out = wildcard_main("rewrite", "--repo", str(work / "parent"))
    if rc != 0:
        problems.append("the rewriter fails on the parent: " + out.strip()[-200:])
    else:
        rc, lines = bi.compare_dirs(
            work / "parent" / "src" / "main" / "java", work / "commit" / "src" / "main" / "java"
        )
        detail["rewrite_diff_exit"] = rc
        if rc != 0:
            problems.append(
                "the wildcard commit is not the rewriter's output on its parent: "
                + "; ".join(lines[:5])
            )
    rc, out = bytecode_identity(
        ctx.repo, f"{commit}^", commit, ctx.classpath_file, work / "bytecode"
    )
    detail["bytecode_exit"] = rc
    if rc != 0:
        problems.append("class files differ from the parent's: " + out.strip()[-300:])
    detail["problems"] = problems
    return not problems, detail


def leaf_edge_statement(edge: str) -> re.Pattern[str]:
    """Regex of the one `LEAF_EDGES.put("EDGE", "description");` statement."""
    return re.compile(
        r'[ \t]*LEAF_EDGES\.put\(\s*"'
        + re.escape(edge)
        + r'"\s*,\s*"(?:[^"\\\n]|\\.)*"\s*\);[ \t]*\n?'
    )


def apply_leaf_edge_allowances(
    ctx: Ctx, base_tree: str, offences: Sequence[str]
) -> tuple[list[str], list[dict[str, str]]]:
    """(remaining offences, allowances used) of G5.

    The dependency-rule lint counts import statements as package edges, so the
    cleanup commit's removal of an unused import can leave a stale LEAF_EDGES
    entry whose test then fails.  The only non-import difference G5 tolerates
    is that: EDGE_TEST_FILE equals the base blob with the LEAF_EDGES.put
    statement of an allowed edge removed (and nothing else changed beyond
    imports and whitespace).  An allowance for another file, another edge, or a
    file that differs in anything else leaves the offence in place.
    """
    remaining = list(offences)
    used: list[dict[str, str]] = []
    if not ctx.leaf_edge_removals:
        return remaining, used
    marker = f"{EDGE_TEST_FILE}: changes more than import lines and whitespace"
    if marker not in remaining:
        return remaining, used
    old_text = git(ctx.repo, "cat-file", "blob", f"{base_tree}:{EDGE_TEST_FILE}")
    new_text = git(ctx.repo, "cat-file", "blob", f"{ctx.new}:{EDGE_TEST_FILE}")
    stripped = old_text
    for edge in ctx.leaf_edge_removals:
        stripped, count = leaf_edge_statement(edge).subn("", stripped)
        if count == 1:
            used.append({"file": EDGE_TEST_FILE, "edge": edge})
        else:
            return remaining, []
    if sc.normalise(stripped) != sc.normalise(new_text):
        return remaining, []
    remaining.remove(marker)
    return remaining, used


def gate_g5(ctx: Ctx) -> GateResult:
    """G5: OLD plus the fix patch and NEW are equivalent beyond imports and whitespace."""
    detail: JsonDict = {}
    problems: list[str] = []
    tree = patched_tree(ctx.repo, ctx.old, ctx.fix_patch)
    detail["old_plus_fix_tree"] = tree
    rc, out = bytecode_identity(
        ctx.repo, tree, ctx.new, ctx.classpath_file, ctx.out / "g5-bytecode"
    )
    detail["bytecode_exit"] = rc
    if rc != 0:
        problems.append("class files differ: " + out.strip()[-300:])
    offences, summary = check_diff(ctx.repo, ctx.old, ctx.new, base_patch=ctx.fix_patch)
    detail["java_files_differing"] = summary["files"]
    detail["lines"] = summary["lines"]
    offences, allowed = apply_leaf_edge_allowances(ctx, tree, offences)
    if allowed:
        detail["allowed_leaf_edge_removals"] = allowed
    if offences:
        problems.append("files differ beyond imports and whitespace: " + "; ".join(offences[:10]))
    detail["problems"] = problems
    return not problems, detail


def token_totals(output: str, refs: Sequence[str]) -> dict[str, int]:
    """{ref: total} from measure_tokens output over `refs`."""
    totals: dict[str, int] = {}
    current = None
    for line in output.split("\n"):
        if line.startswith("# ref "):
            current = line[len("# ref ") :].strip()
        elif line.startswith("TOTAL\t"):
            number = int(line.split("\t")[1].split()[0])
            totals[current if current is not None else refs[0]] = number
    return totals


def gate_g6(ctx: Ctx) -> GateResult:
    """G6: NEW has fewer tokens than OLD."""
    steps = [("old", ctx.old)]
    if ctx.prev_new != ctx.prev_old:
        steps.append(("prev_new", ctx.prev_new))
    picks = ctx.picks()
    if picks:
        steps.append(("last_pick", picks[-1]["new"]))
    steps += [(f"inserted: {ctx.info(s)['subject'][:60]}", s) for s in ctx.inserted]
    steps.append(("new", ctx.new))
    resolved = []
    for label, ref in steps:
        sha = git(ctx.repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
        if sha not in [r[1] for r in resolved]:
            resolved.append((label, sha))
    out, rc = measure_tokens(ctx.repo, [sha for _, sha in resolved])
    if rc != 0:
        return False, {"error": f"measure_tokens.py exited {rc}", "tail": out.strip()[-300:]}
    totals = token_totals(out, [sha for _, sha in resolved])
    if set(totals) != {sha for _, sha in resolved}:
        return False, {"error": "measure_tokens.py did not report every ref", "totals": totals}
    old = git(ctx.repo, "rev-parse", ctx.old).strip()
    new = git(ctx.repo, "rev-parse", ctx.new).strip()
    detail = {
        "totals": totals,
        "old_ref": old,
        "new_ref": new,
        "steps": [{"label": label, "ref": sha, "total": totals[sha]} for label, sha in resolved],
    }
    return totals[new] < totals[old], detail


def gate_g7(ctx: Ctx) -> GateResult:
    """G7: the one to one map has no error."""
    old_range, new_range = f"{ctx.prev_old}..{ctx.old}", f"{ctx.prev_new}..{ctx.new}"
    if ctx.logs:
        doc = build_map(ctx.repo, ctx.logs, old_range, new_range, ctx.inserted, ctx.fix_patch)
        (ctx.out).mkdir(parents=True, exist_ok=True)
        (ctx.out / "map.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        return not doc["errors"], {
            "counts": doc["counts"],
            "range_diff": doc["range_diff"],
            "range_diff_accepted": doc["range_diff_accepted"],
            "errors": doc["errors"],
        }
    problems: list[str] = []
    if rev_list(ctx.repo, old_range) != [ctx.old]:
        problems.append(f"{old_range} holds more than the marker but no pick log was given")
    in_range = rev_list(ctx.repo, new_range)
    if sorted(in_range) != sorted([*ctx.inserted, ctx.new]):
        problems.append(
            f"{new_range} is not exactly the inserted commits plus the re-picked marker"
        )
    elif not is_re_picked_marker(ctx, ctx.new):
        problems.append("the tip is not an empty re-pick of OLD's marker")
    return not problems, {"inserted": len(ctx.inserted), "problems": problems}


def normalised_refs(text: str) -> list[str]:
    """Return the non-blank lines of `text` with whitespace collapsed, sorted."""
    return sorted(" ".join(line.split()) for line in text.splitlines() if line.strip())


def gate_g8(ctx: Ctx) -> GateResult:
    """G8: the upstream release tags are untouched and no rebuild/ branch exists."""
    problems: list[str] = []
    detail: JsonDict = {}
    rc, out, err = ls_remote(ctx.repo, "upstream", *[f"refs/tags/{t}" for t in ctx.release_tags])
    if rc != 0:
        return False, {"error": f"git ls-remote upstream failed: {err.strip()}"}
    before = Path(ctx.tags_before).read_text(encoding="utf-8")
    if normalised_refs(out) != normalised_refs(before):
        problems.append("the upstream release tags moved: now " + " | ".join(normalised_refs(out)))
    for remote in ("upstream", "origin"):
        rc, out, err = ls_remote(ctx.repo, remote, "--heads", "refs/heads/rebuild/*")
        if rc != 0:
            problems.append(f"git ls-remote {remote} failed: {err.strip()}")
        elif out.strip():
            problems.append(f"{remote} has rebuild/ branches: " + " | ".join(normalised_refs(out)))
    detail["problems"] = problems
    return not problems, detail


GATES: dict[str, Callable[[Ctx], GateResult]] = {
    "G1": gate_g1,
    "G2": gate_g2,
    "G3": gate_g3,
    "G4": gate_g4,
    "G5": gate_g5,
    "G6": gate_g6,
    "G7": gate_g7,
    "G8": gate_g8,
}


def run_gates(ctx: Ctx) -> JsonDict:
    """Run every gate and return {name: {"pass": bool, "detail": ...}}."""
    results: JsonDict = {}
    for name in GATE_NAMES:
        try:
            ok, detail = GATES[name](ctx)
        except (UnusableInput, sc.UnusableInput, wi.UnusableInput, bi.UnusableInput) as e:
            ok, detail = False, {"error": str(e)}
        except (Exception, SystemExit) as e:  # noqa: BLE001 - a crashing gate must not hide the others
            # one gate's crash (a malformed TOTAL line, an argparse exit inside
            # a delegated tool) must not hide the results of the other gates
            ok, detail = False, {"error": f"{type(e).__name__}: {e}"}
        results[name] = {"pass": bool(ok), "detail": detail}
        print(f"{name}: {'pass' if ok else 'FAIL'}")
    return results


def cmd_gate(args: argparse.Namespace) -> int:
    """Run the `gate` subcommand."""
    for label, path in (
        ("fix patch", args.fix_patch),
        ("classpath file", args.classpath_file),
        ("tags-before file", args.tags_before),
    ):
        if not Path(path).is_file():
            raise UnusableInput(f"the {label} {path} does not exist")
    wt = Path(args.worktree).resolve()
    if git(wt, "status", "--porcelain").strip():
        raise UnusableInput(f"{wt} is not clean")
    new = git(args.repo, "rev-parse", "--verify", f"{args.new}^{{commit}}").strip()
    if git(wt, "rev-parse", "HEAD").strip() != new:
        raise UnusableInput(f"{wt} is not at {args.new}")

    def resolve(ref: str) -> str:
        return git(args.repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()

    inserted = [resolve(s) for s in (args.inserted or "").split(",") if s]
    ctx = Ctx(
        args.repo,
        wt,
        args.tag,
        resolve(args.old),
        new,
        resolve(args.prev_old),
        resolve(args.prev_new),
        inserted,
        args.fix_patch,
        args.classpath_file,
        args.tags_before,
        args.out,
        args.log or [],
        args.allow_leaf_edge_removal or [],
        args.fix_author,
        args.fix_file,
        [t for t in args.release_tags.split(",") if t],
    )
    ctx.out.mkdir(parents=True, exist_ok=True)
    gates = run_gates(ctx)
    doc = {
        "tag": args.tag,
        "old": ctx.old,
        "new": ctx.new,
        "prev_old": ctx.prev_old,
        "prev_new": ctx.prev_new,
        "inserted": inserted,
        "gates": gates,
        "pass": all(g["pass"] for g in gates.values()),
    }
    (ctx.out / "gate.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    failed = [n for n, g in gates.items() if not g["pass"]]
    print(f"{args.tag}: " + ("all gates pass" if not failed else "failed " + ", ".join(failed)))
    return 1 if failed else 0


# ---------- entry point ----------


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    k = sub.add_parser(
        "pick",
        help="replay a range one commit at a time",
        description="Cherry-pick A..B oldest first, resolving conflicts that "
        "only touch the import section; exit 3 when a person has to resolve one.",
    )
    k.add_argument("--worktree", required=True)
    k.add_argument("--range")
    k.add_argument("--log", required=True)
    k.add_argument("--continue", dest="continue_", action="store_true")
    k.add_argument("--verdict")
    k.add_argument("--universe")

    m = sub.add_parser(
        "map",
        help="prove a replay is one to one",
        description="Pair the old and the new commits through the pick log(s), "
        "classify every pair and compare with git range-diff.  An only-old "
        "range-diff row and the only-new row of its replay are accepted only "
        "for a legitimately import-only pick: the log joins the two commits, "
        "the original's patch touches nothing but import lines and whitespace, "
        "and the replay's tree equals the original's tree plus the fix patch "
        "outside import lines and whitespace.  Every other only-old row is a "
        "failure.",
    )
    m.add_argument("--repo", required=True)
    m.add_argument("--log", action="append", required=True)
    m.add_argument("--old", required=True)
    m.add_argument("--new", required=True)
    m.add_argument("--inserted")
    m.add_argument("--fix-patch")
    m.add_argument("--out", required=True)

    gt = sub.add_parser(
        "gate",
        help="check every gate of one rebuilt release tag",
        description="Run the suite, hygiene, cleanup, wildcard, equivalence, "
        "token, map and remote gates and write DIR/gate.json.",
    )
    for flag in (
        "--repo",
        "--worktree",
        "--tag",
        "--old",
        "--new",
        "--prev-old",
        "--prev-new",
        "--fix-patch",
        "--classpath-file",
        "--tags-before",
        "--out",
    ):
        gt.add_argument(flag, required=True)
    gt.add_argument("--inserted", default="")
    gt.add_argument(
        "--fix-author",
        default=FIX_AUTHOR,
        metavar="'NAME <EMAIL>'",
        help="author G2 requires on the compile-fix commit (default: %(default)s)",
    )
    gt.add_argument(
        "--fix-file",
        default=FIX_FILE,
        help="the file the compile-fix commit touches (default: %(default)s)",
    )
    gt.add_argument(
        "--release-tags",
        default=",".join(RELEASE_TAGS),
        help="comma-separated upstream tags G8 expects unmoved (default: %(default)s)",
    )
    gt.add_argument("--log", action="append")
    gt.add_argument(
        "--allow-leaf-edge-removal",
        action="append",
        metavar="EDGE",
        help="G5 allowance: the dependency-rule test may lose exactly the "
        "LEAF_EDGES entry EDGE (for example 'transport -> poh')",
    )

    t = sub.add_parser("patched-tree", help="print the tree of a tree-ish with a patch applied")
    t.add_argument("--repo", required=True)
    t.add_argument("--treeish", required=True)
    t.add_argument("--patch", required=True)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line; return the exit code."""
    args = build_parser().parse_args(argv)
    try:
        return {
            "pick": cmd_pick,
            "map": cmd_map,
            "gate": cmd_gate,
            "patched-tree": cmd_patched_tree,
        }[args.cmd](args)
    except (UnusableInput, wi.UnusableInput, sc.UnusableInput, bi.UnusableInput) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
