#!/usr/bin/env python3
"""Shared logic for the pull-request inventory, gate and push wrapper.

The fork base, the own-commit range, the merge probe, the build-file diff
guard and the commit-text lint live here once, so the three tools cannot
disagree about them.  Every git and gh call goes through the single `run`
seam, with git hook variables stripped and terminal prompts disabled; the one
exception is the token counter, which reuses measure_footprint.git.

Two refs are shared by every caller: `upstream/master` (the mainline; the
submodule's local `master` branch is never consulted, it is routinely stale)
and an explicit reduction-base SHA (`OLD_LINE_TIP`, overridable per call)
that anchors branches stacked on the pre-reduction line.

Exit codes used by the tools built on this module:
  0  ok
  1  refused or a pattern was hit
  2  unusable input (a failing git or gh call, a timeout, unreadable input,
     unparsable output): never reported as a pass.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import signal
import subprocess
import tempfile
import tokenize
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from types import ModuleType

type PathArg = str | Path

MASTER_REF = "upstream/master"
# The last commit of the old line, before the reduction.  It is on no upstream
# ref (only on contributor heads), so it may disappear once those are rebased;
# callers warn and fall back to the mainline merge-base when it is absent.
OLD_LINE_TIP = "adf8c2e4eec24c0e90d367001925466d06fdb53a"
# Subjects of mainline commits that a rewritten history carries as copies.
MAINLINE_SUBJECT = re.compile(r"\(#\d+\)$|^Version bump to ")
OWN_COUNT_WARN = 30
GIT_TIMEOUT_SECONDS = 120
NETWORK_TIMEOUT_SECONDS = 300
GH_TIMEOUT_SECONDS = 120

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_UNUSABLE = 2

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

# Git exports these into hook environments.  Inherited by a subprocess they
# redirect even `-C`-rooted calls at the hook's repository.
_GIT_HOOK_ENV_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_QUARANTINE_PATH",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
    }
)


class UnusableInput(Exception):  # noqa: N818 - the name is part of the tooling's interface
    """Input that cannot be processed; mapped to exit code 2."""


# ---------- seams ----------


def git_env() -> dict[str, str]:
    """Return the process environment without hook variables, prompts disabled."""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_HOOK_ENV_VARS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run(
    argv: Sequence[PathArg],
    *,
    cwd: PathArg | None = None,
    timeout: float = GIT_TIMEOUT_SECONDS,
    env: Mapping[str, str] | None = None,
    input: bytes | None = None,  # noqa: A002 - mirrors the subprocess.run keyword
    kill_group: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    """Run a command given as an argument list; stdout and stderr are bytes.

    The single seam tests replace.  A missing binary or a timeout is
    unusable input (exit 2), never "no hit".  With `kill_group` the command
    starts in its own session and a timeout kills the whole process group,
    so the helpers a build tool forks do not outlive it.
    """
    env = git_env() if env is None else env
    try:
        if kill_group:
            return _run_in_group(argv, cwd, timeout, env, input)
        return subprocess.run(
            argv, cwd=cwd, env=env, input=input, check=False, capture_output=True, timeout=timeout
        )
    except OSError as e:
        raise UnusableInput(f"cannot run {argv[0]}: {e}") from e
    except subprocess.TimeoutExpired:
        raise UnusableInput(
            f"{' '.join(str(a) for a in argv[:4])} timed out after {timeout}s"
        ) from None


def _run_in_group(
    argv: Sequence[PathArg],
    cwd: PathArg | None,
    timeout: float,
    env: Mapping[str, str],
    input: bytes | None,  # noqa: A002 - mirrors the subprocess.run keyword
) -> subprocess.CompletedProcess[bytes]:
    """`subprocess.run` in a new session; a timeout kills the whole group."""
    with subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        start_new_session=True,
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError, AttributeError:  # no process groups here
                proc.kill()
            proc.communicate()
            raise
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def text(data: bytes | str | None) -> str:
    """Decode process output to text; None becomes an empty string."""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data or ""


def signed(n: int) -> str:
    """Format a token delta with an explicit sign; zero has none."""
    return "0" if n == 0 else f"{n:+d}"


def publish_mode(path: PathArg) -> None:
    """Give a file made with mkstemp the mode a plain open() would have.

    mkstemp creates files readable by the owner only; a published report
    should follow the umask like any other file the user writes.
    """
    mask = os.umask(0)
    os.umask(mask)
    Path(path).chmod(0o666 & ~mask)


def stage_text(path: PathArg, text: str) -> tuple[str, Path]:
    """Write `text` to a temp file next to `path`; return (tmp, target).

    Nothing at `path` changes until `commit_staged`.  The caller removes
    the temp file with `discard_staged` when it will not be published.
    Raises OSError.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    except BaseException:
        discard_staged(tmp)
        raise
    return tmp, target


def commit_staged(tmp: PathArg, target: PathArg) -> None:
    """Move a staged file into place with the mode of an ordinary file."""
    publish_mode(tmp)
    Path(tmp).replace(target)


def discard_staged(tmp: PathArg) -> None:
    """Remove a staged temp file; a file already gone is fine."""
    with contextlib.suppress(OSError):
        Path(tmp).unlink()


def write_atomic(path: PathArg, text: str) -> None:
    """Write `text` to `path` through a temp file and a rename.  Raises OSError."""
    tmp, target = stage_text(path, text)
    try:
        commit_staged(tmp, target)
    finally:
        discard_staged(tmp)


# Code points of the printable ASCII range and the C1 controls, for `clean`.
_FIRST_PRINTABLE = 32
_DEL = 127
_FIRST_PRINTABLE_LATIN1 = 160

# Characters beyond the C0, DEL and C1 controls that change how a line is
# laid out: bidirectional marks, embeddings, overrides and isolates, and the
# Unicode line and paragraph separators.  Other format characters, such as the
# joiner inside emoji sequences, are left alone.
_LAYOUT_CHARS = frozenset(
    {0x061C, 0x200E, 0x200F, 0x2028, 0x2029}
    | set(range(0x202A, 0x202F))
    | set(range(0x2066, 0x206A))
)


def clean(value: object) -> str:
    """Return one line of text without control characters.

    Contributor-controlled text (commit subjects, titles, branch names) is
    printed to a terminal the maintainer trusts; an escape sequence in it
    could rewrite what that terminal shows, and a bidirectional override
    could reorder what is read.  C0, DEL, C1 and the layout characters above
    become spaces.
    """
    return "".join(
        " "
        if ord(c) < _FIRST_PRINTABLE
        or _DEL <= ord(c) < _FIRST_PRINTABLE_LATIN1
        or ord(c) in _LAYOUT_CHARS
        else c
        for c in str(value)
    ).strip()


def check_ref_arg(value: object) -> str:
    """Refuse an empty ref or one that git would read as an option."""
    if not isinstance(value, str) or not value or value.startswith("-"):
        raise UnusableInput(f"refusing ref argument {value!r}")
    return value


def tail(data: bytes | str | None, limit: int = 500) -> str:
    """Return the last `limit` characters of process output."""
    return text(data).strip()[-limit:]


def git_rc(
    repo: PathArg,
    *args: str,
    timeout: float = GIT_TIMEOUT_SECONDS,
    input: bytes | None = None,  # noqa: A002 - mirrors the subprocess.run keyword
) -> subprocess.CompletedProcess[bytes]:
    """Run `git -C repo args...` without raising on a non-zero exit."""
    return run(["git", "-C", str(repo), *args], timeout=timeout, input=input)


def git(
    repo: PathArg,
    *args: str,
    timeout: float = GIT_TIMEOUT_SECONDS,
    input: bytes | None = None,  # noqa: A002 - mirrors the subprocess.run keyword
) -> str:
    """Return the stdout (str) of `git -C repo args...`; a failing git is unusable input."""
    p = git_rc(repo, *args, timeout=timeout, input=input)
    if p.returncode != 0:
        raise UnusableInput(
            f"git -C {repo} {' '.join(args)} failed with exit code {p.returncode}: {tail(p.stderr)}"
        )
    return text(p.stdout)


# ---------- refs and ranges ----------


def resolve(repo: PathArg, ref: str) -> str:
    """Return the commit SHA of `ref`; an unresolvable ref is unusable input."""
    check_ref_arg(ref)
    p = git_rc(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    sha = text(p.stdout).strip()
    if p.returncode != 0 or not sha:
        if ref == MASTER_REF:
            raise UnusableInput(
                f"{MASTER_REF} not found in {repo}: fetch upstream first "
                f"(git -C {repo} fetch upstream master --tags)"
            )
        raise UnusableInput(f"cannot resolve {ref!r} in {repo}")
    return sha


def commit_exists(repo: PathArg, sha: str) -> bool:
    """Tell whether `sha` names a commit present in the repository."""
    check_ref_arg(sha)
    return git_rc(repo, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def merge_base(repo: PathArg, a: str, b: str) -> str | None:
    """Return the merge-base of two refs, or None when they share no history."""
    check_ref_arg(a)
    check_ref_arg(b)
    p = git_rc(repo, "merge-base", a, b)
    if p.returncode == 0:
        return text(p.stdout).strip()
    if p.returncode == 1:
        return None
    raise UnusableInput(
        f"git -C {repo} merge-base {a} {b} failed with exit code {p.returncode}: {tail(p.stderr)}"
    )


def is_ancestor(repo: PathArg, a: str, b: str) -> bool:
    """Tell whether `a` is an ancestor of `b`."""
    check_ref_arg(a)
    check_ref_arg(b)
    p = git_rc(repo, "merge-base", "--is-ancestor", a, b)
    if p.returncode in (0, 1):
        return p.returncode == 0
    raise UnusableInput(
        f"git -C {repo} merge-base --is-ancestor {a} {b} failed with exit "
        f"code {p.returncode}: {tail(p.stderr)}"
    )


def count_between(repo: PathArg, base: str, head: str) -> int:
    """Count the commits reachable from `head` but not from `base`."""
    check_ref_arg(base)
    check_ref_arg(head)
    out = git(repo, "rev-list", "--count", f"{base}..{head}").strip()
    try:
        return int(out)
    except ValueError:
        raise UnusableInput(f"git rev-list --count returned {out!r}") from None


@dataclass
class ForkBase:
    """The commit a head forked from, which line it is on, and any warnings."""

    sha: str
    anchor: str
    warnings: list[str] = field(default_factory=list)


@dataclass
class OwnRange:
    """A head's own commits, the mainline copies filtered out, and the merge count."""

    own: list[tuple[str, str]]
    filtered: list[tuple[str, str]]
    merges: int
    warnings: list[str] = field(default_factory=list)


def _missing_old_warning(old: str, master: str) -> str:
    return (
        f"reduction base {old[:12]} not found locally; falling back to the merge-base with {master}"
    )


def fork_base(
    repo: PathArg, head: str, master: str = MASTER_REF, old: str = OLD_LINE_TIP
) -> ForkBase:
    """Return the commit a head forked from.

    That is the nearer of the reduction-base and mainline merge-bases.  A tie
    picks the mainline.
    """
    warnings: list[str] = []
    head_sha = resolve(repo, head)
    master_sha = resolve(repo, master)
    candidates = []
    mb = merge_base(repo, head_sha, master_sha)
    if bool(mb):
        candidates.append((mb, "master"))
    if commit_exists(repo, old):
        mb = merge_base(repo, head_sha, old)
        if bool(mb):
            candidates.append((mb, "old-line"))
    else:
        warnings.append(_missing_old_warning(old, master))
    if not candidates:
        raise UnusableInput(f"{head} shares no history with {master} or the reduction base")
    best_sha, best_anchor = candidates[0]
    best_count = count_between(repo, best_sha, head_sha)
    for sha, anchor in candidates[1:]:
        if sha == best_sha:
            continue
        n = count_between(repo, sha, head_sha)
        if n < best_count:
            best_sha, best_anchor, best_count = sha, anchor, n
    return ForkBase(best_sha, best_anchor, warnings)


def own_commits(
    repo: PathArg, head: str, master: str = MASTER_REF, old: str = OLD_LINE_TIP
) -> OwnRange:
    """Return the non-merge commits of `head`, oldest first.

    These are the commits reachable from `head` but from neither the
    reduction base nor the mainline.

    Commits whose subject marks a mainline copy are returned separately in
    `filtered`, never dropped silently.  Merge commits are only counted.
    """
    warnings: list[str] = []
    head_sha = resolve(repo, head)
    master_sha = resolve(repo, master)
    exclude = [f"^{master_sha}"]
    if commit_exists(repo, old):
        exclude.insert(0, f"^{old}")
    else:
        warnings.append(_missing_old_warning(old, master))
    shas = git(repo, "rev-list", "--no-merges", "--reverse", head_sha, *exclude).split()
    own: list[tuple[str, str]] = []
    filtered: list[tuple[str, str]] = []
    if shas:
        listing = git(
            repo,
            "log",
            "--no-walk=unsorted",
            "--stdin",
            "--format=%H%x1f%s",
            input="\n".join(shas).encode(),
        )
        for line in listing.splitlines():
            sha, _, subject = line.partition("\x1f")
            (filtered if MAINLINE_SUBJECT.search(subject) else own).append((sha, subject))
    merges = int(git(repo, "rev-list", "--merges", "--count", head_sha, *exclude).strip() or 0)
    if len(own) > OWN_COUNT_WARN:
        warnings.append(
            f"own count {len(own)} exceeds {OWN_COUNT_WARN}: the head may "
            f"not contain the reduction base"
        )
    return OwnRange(own, filtered, merges, warnings)


# ---------- merge probe ----------


@dataclass
class MergeProbe:
    """The outcome of a merge probe: clean, or the conflicting paths."""

    clean: bool
    paths: list[str] = field(default_factory=list)


def merge_probe(repo: PathArg, base: str, master: str, head: str) -> MergeProbe:
    """Probe whether `head` merges cleanly into `master`, given the merge base `base`.

    One `git merge-tree` call: nothing is checked out and no ref is written.
    Exit 0 is clean; exit 1 is a conflict whose paths follow the tree ID on
    the first output line; anything else is unusable input.
    """
    for ref in (base, master, head):
        check_ref_arg(ref)
    p = git_rc(
        repo,
        "merge-tree",
        "--write-tree",
        "--no-messages",
        "--name-only",
        f"--merge-base={base}",
        master,
        head,
    )
    if p.returncode == 0:
        return MergeProbe(clean=True, paths=[])
    if p.returncode == 1:
        paths: list[str] = []
        for line in text(p.stdout).splitlines()[1:]:
            if not line:
                break
            if line not in paths:
                paths.append(line)
        return MergeProbe(clean=False, paths=paths)
    raise UnusableInput(
        f"git -C {repo} merge-tree failed with exit code {p.returncode}: {tail(p.stderr)}"
    )


# ---------- build-file diff guard ----------

VERSION_FILE = "runelite-plugin.properties"
# Build changes the plugin hub rejects: any Gradle script (*.gradle and
# *.gradle.kts), the wrapper directory, the wrapper scripts, and the version
# line.  gradle.properties and buildSrc/ are not in this list; they are noted.
GUARD_PATH_PATTERNS = (
    re.compile(r"(^|/)[^/]*\.gradle(\.kts)?$"),
    re.compile(r"^gradle/"),
    re.compile(r"^gradlew"),
)
# Surfaced but not blocking: a change here alters what the checkstyle gate
# checks or how Gradle runs, yet whether the hub rejects it is the
# maintainer's call, so it is reported instead of refused.  Each entry is a
# pattern and the label shown with the path.
GUARD_NOTE_PATTERNS = (
    (re.compile(r"^config/checkstyle/"), "checkstyle configuration changed"),
    (re.compile(r"^gradle\.properties$"), "Gradle properties changed"),
    (re.compile(r"^buildSrc/"), "Gradle build sources changed"),
)
# A properties file accepts `version=x`, `version = x`, `version: x`,
# `version x` and leading whitespace; a longer key such as `versionCode` is a
# different property.
VERSION_LINE = re.compile(r"^[+-][ \t]*version(?:[ \t]*[=:]|[ \t]|$)")


@dataclass
class GuardResult:
    """Build-file changes that block a head, and notes that only inform."""

    blocking: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def diff_guard(repo: PathArg, base: str, head: str) -> GuardResult:
    """Report build-file changes between `base` and `head`.

    Callers pass the fork base as `base`, never the mainline: measured from
    the mainline, a head stacked on the old line shows that line's Gradle
    and version history as if the head had changed it.
    """
    check_ref_arg(base)
    check_ref_arg(head)
    # Without --no-renames a renamed file lists only its destination, so a
    # Gradle file renamed to a harmless name would not match any pattern.
    names = git(repo, "diff", "--name-only", "--no-renames", "-z", base, head, "--")
    result = GuardResult()
    for path in names.split("\0"):
        if not path:
            continue
        if any(pat.search(path) for pat in GUARD_PATH_PATTERNS):
            result.blocking.append(path)
        else:
            for pat, label in GUARD_NOTE_PATTERNS:
                if pat.search(path):
                    result.notes.append(f"{path}: {label}")
                    break
    # An external diff driver or textconv from the caller's own git
    # configuration would change the text parsed below.
    version_diff = git(
        repo, "diff", "--no-ext-diff", "--no-textconv", "-U0", base, head, "--", VERSION_FILE
    )
    for line in version_diff.splitlines():
        if line.startswith(("+++", "---")):
            continue
        if VERSION_LINE.match(line):
            result.blocking.append(f"{VERSION_FILE}: version line changed")
            break
    return result


# ---------- gh ----------


def gh_json(args: Sequence[str], *, timeout: float = GH_TIMEOUT_SECONDS) -> object:
    """Run a `gh` call and return its parsed JSON.

    Callers in the tooling pass read commands only.  A failing call, a
    timeout or non-JSON output is unusable input, never an empty result.
    """
    label = " ".join(args[:2])
    p = run(["gh", *args], timeout=timeout)
    if p.returncode != 0:
        raise UnusableInput(f"gh {label} failed (exit {p.returncode}): {tail(p.stderr)}")
    try:
        return json.loads(text(p.stdout))
    except json.JSONDecodeError:
        raise UnusableInput(f"gh {label} returned non-JSON output") from None


# ---------- token counter ----------

TOKEN_ENCODING = "cl100k_base"  # noqa: S105 - a tokenizer encoding name, not a password
MEASURE_TOKENS_PATH = HERE / "measure_tokens.py"


class TokenCounter:
    """Token counts of a ref's src/main/java, cached per resolved SHA.

    `available` is False, with a visible `reason`, when the tokenizer cannot
    be loaded: the optional tiktoken package is absent in CI and its
    encoding is downloaded on first use.
    """

    def __init__(
        self,
        *,
        available: bool,
        reason: str | None = None,
        module: ModuleType | None = None,
        enc: object = None,
    ) -> None:
        """Record whether counting works, why not, and the loaded tokenizer parts."""
        self.available = available
        self.reason = reason
        self.module = module
        self.enc = enc
        self._cache: dict[tuple[str, str], tuple[int, int]] = {}

    def measure(self, repo: PathArg, ref: str) -> tuple[int, int]:
        """(tokens, files) of `ref`; raises when the counter is unavailable."""
        if not self.available:
            raise UnusableInput(f"token counter unavailable: {self.reason}")
        sha = resolve(repo, ref)
        key = (str(repo), sha)
        if key not in self._cache:
            # measure_footprint.git is the one git call outside the `run`
            # seam (inherited environment, no timeout); the counter only
            # feeds the informational token delta, so a failure to start git
            # is reported here instead of being routed through `run`.
            if self.module is None:
                raise UnusableInput("token counter has no measuring module")
            try:
                counts = self.module.measure(str(repo), sha, self.enc)
            except (RuntimeError, OSError) as e:
                raise UnusableInput(f"cannot measure tokens at {ref}: {e}") from e
            self._cache[key] = (sum(counts.values()), len(counts))
        return self._cache[key]


def load_token_counter() -> TokenCounter:
    """Load a TokenCounter; never raises.  Failure to load is reported, not hidden."""
    try:
        mt_spec = importlib.util.spec_from_file_location("measure_tokens", MEASURE_TOKENS_PATH)
        if mt_spec is None or mt_spec.loader is None:
            raise ImportError(f"cannot load {MEASURE_TOKENS_PATH}")  # noqa: TRY301 - reported below
        module = importlib.util.module_from_spec(mt_spec)
        # measure_tokens imports tiktoken at the top, so a missing package
        # surfaces here as ImportError.
        mt_spec.loader.exec_module(module)
        import tiktoken  # noqa: PLC0415 - optional package, absent in CI

        enc = tiktoken.get_encoding(TOKEN_ENCODING)
    except Exception as e:  # noqa: BLE001 - ImportError, offline encoding download, ...
        return TokenCounter(available=False, reason=f"tiktoken unavailable: {e}")
    return TokenCounter(available=True, module=module, enc=enc)


# ---------- commit-text lint ----------
#
# Public text (commit messages, tracked files) must carry no attribution
# lines, no planning identifiers and no at signs.  Every label below has one
# letter bracketed, or is written as a hex escape, so this file passes its
# own lint.  The contract is fail-closed: an unreadable input raises
# UnusableInput (exit 2); nothing reports "clean" on an error.


class LintHit(NamedTuple):
    """One lint finding: the input label, the pattern class and the matched text."""

    label: str
    cls: str
    text: str


_CI = re.IGNORECASE
_NOT_LETTER_BEFORE = r"(?<![A-Za-z])"
_NOT_ALNUM_BEFORE = r"(?<![A-Za-z0-9])"

# Unlike the stricter release lint these patterns were ported from,
# the bare word "plan" is not matched: a route planner's commit messages
# legitimately say "re-plan". "plan" followed by a number is still matched.
LINT_PATTERNS = (
    ("attribution", re.compile(r"[c]o-authored-by|[c]o-authored", _CI)),
    ("attribution", re.compile(r"[g]enerated[ -]with", _CI)),
    ("attribution", re.compile(r"(?m)^[ \t]*[s]igned-off-by\b", _CI)),
    ("attribution", re.compile(r"[c]herry[ -]picked from", _CI)),
    ("attribution", re.compile(r"[c]laude|[a]nthropic", _CI)),
    ("planning", re.compile(_NOT_LETTER_BEFORE + r"[D]-[0-9]+", _CI)),
    ("planning", re.compile(_NOT_LETTER_BEFORE + r"([p]hase|[p]lan|[w]ave)s?[ _-]?[0-9]", _CI)),
    ("planning", re.compile(_NOT_LETTER_BEFORE + r"([p]hase|[w]ave)(?![A-Za-z])", _CI)),
    ("planning", re.compile(_NOT_LETTER_BEFORE + r"([d]ecision|[f]inding)s?[ _-]?[0-9]", _CI)),
    ("planning", re.compile(_NOT_ALNUM_BEFORE + r"([w]r|[i]n|[c]r)-[0-9]", _CI)),
    ("planning", re.compile(r"[g]ap closure|must_[h]aves", _CI)),
    ("planning", re.compile(r"\.[p]lanning|[g]sd|[c]heckpoint", _CI)),
    ("planning", re.compile(_NOT_ALNUM_BEFORE + r"[A-Z]{2,}-[0-9]+")),
    ("planning", re.compile(_NOT_ALNUM_BEFORE + r"[A-Z]{2,}[0-9]+-[0-9]+")),
    ("planning", re.compile(_NOT_ALNUM_BEFORE + r"D[0-9]{1,3}(?![A-Za-z0-9])")),
    ("planning", re.compile(_NOT_ALNUM_BEFORE + r"[DT]-[0-9]+")),
    ("planning", re.compile(r"(?<![0-9-])[0-9]{2}(\.[0-9]+)*-[0-9]{2}(?![0-9-])")),
    ("mention", re.compile(r"\x40")),
)

# Tokens that match the identifier shapes above but are ordinary technical
# names.  Compared case-sensitively against the matched text.
LINT_ALLOW = frozenset({"UTF-8", "UTF-16", "SHA-1", "SHA-256", "ISO-8601"})

_FENCED_BLOCK = re.compile(r"```.*?```", re.DOTALL)
_INLINE_SPAN = re.compile(r"`[^`\n]+`")


def strip_code(value: str) -> str:
    """`value` without fenced blocks and inline backtick spans."""
    return _INLINE_SPAN.sub("", _FENCED_BLOCK.sub("", value))


def lint_text(label: str, value: str, *, strip: bool = True) -> list[LintHit]:
    """Return every lint hit in `value`; never short-circuits.

    `strip` removes backtick spans and fenced code before the mention check
    only, which is right for commit messages (a Java annotation in backticks
    is not a mention).  Attribution and planning identifiers land in public
    history wherever they sit, so those patterns always see the whole text.
    """
    stripped = strip_code(value) if strip else value
    hits: list[LintHit] = []
    for cls, pattern in LINT_PATTERNS:
        body = stripped if cls == "mention" else value
        for m in pattern.finditer(body):
            if m.group(0) in LINT_ALLOW:
                continue
            hits.append(LintHit(label, cls, m.group(0)))
    return hits


_PUBLIC_TOKEN_NAMES = frozenset({"COMMENT", "STRING", "FSTRING_MIDDLE", "TSTRING_MIDDLE"})


def _read_text(path: PathArg) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise UnusableInput(f"cannot read {path}: {e}") from e


def python_public_text(path: PathArg) -> str:
    """Comments and string literals of a Python file, one per line.

    Decorators and code are not public text.  Token types are compared by
    name so an interpreter without template-string tokens still works.
    """
    source = _read_text(path)
    try:
        parts = [
            tok.string
            for tok in tokenize.generate_tokens(io.StringIO(source).readline)
            if tokenize.tok_name.get(tok.type) in _PUBLIC_TOKEN_NAMES
        ]
    except (tokenize.TokenError, SyntaxError) as e:
        raise UnusableInput(f"cannot tokenize {path}: {e}") from e
    return "\n".join(parts)


def lint_paths(paths: Iterable[PathArg]) -> list[LintHit]:
    """Lint tracked files: Python over comments and strings, others in full.

    No backtick exemption applies to files.  An empty path list or an
    unreadable file is unusable input.
    """
    path_list = list(paths)
    if not path_list:
        raise UnusableInput("no paths to lint")
    hits: list[LintHit] = []
    for path in path_list:
        body = python_public_text(path) if str(path).endswith(".py") else _read_text(path)
        hits.extend(lint_text(str(path), body, strip=False))
    return hits
