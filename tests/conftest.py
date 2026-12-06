"""Isolated real-git fixtures for the pull-request tooling tests.

Nothing here is autouse: a test opts in by naming a fixture, so the rest of
the suite keeps the environment it always had.  Every repository is built
with the global and system git configuration ignored, signing off and a
fixed identity, so a developer's own git setup (signed commits, templates,
hooks) cannot change or hang a run.  Commit dates advance by one minute per
commit from a fixed start, so object IDs are reproducible.  The stacked
topology is expensive to build, so it is built once per session (once per
xdist worker) and each test gets a private copy of it.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

HOOK_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_QUARANTINE_PATH",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
)

# Assembled at run time so this file carries no literal at sign.
TEST_EMAIL = "tester" + chr(64) + "example.invalid"


def pytest_xdist_auto_num_workers() -> int | None:
    """Size ``-n auto``: all cores but two on a developer's machine, xdist's default on CI."""
    if os.environ.get("CI", ""):
        return None
    return max(1, (os.process_cpu_count() or 1) - 2)


FIRST_COMMIT_EPOCH = 1_600_000_000

FAKE_GRADLEW = """#!/bin/sh
# Stand-in for the Gradle wrapper: records its arguments and can be told to fail.
if [ -n "$FAKE_GRADLE_LOG" ]; then
  printf '%s\\n' "$*" >> "$FAKE_GRADLE_LOG"
fi
if [ -n "$FAKE_GRADLE_FAIL" ]; then
  for arg; do
    if [ "$arg" = "$FAKE_GRADLE_FAIL" ]; then
      exit 1
    fi
  done
fi
exit 0
"""

CHECK_TSV = """#!/usr/bin/env python3
print("TSV consistency check passed.")
"""

PROPERTIES = "displayName=Test Plugin\nauthor=tester\nversion={version}\n"

JAVA_A = """package x;

public class A {
    int one() {
        return 1;
    }

    int two() {
        return 2;
    }

    int three() {
        return 3;
    }
}
"""

DATA_TSV = "id\tvalue\n1\talpha\n2\tbeta\n3\tgamma\n"


def _set_git_env(mp: pytest.MonkeyPatch) -> None:
    """Apply the isolated git environment through a `pytest.MonkeyPatch`."""
    mp.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    mp.setenv("GIT_CONFIG_NOSYSTEM", "1")
    mp.setenv("GIT_TERMINAL_PROMPT", "0")
    mp.setenv("GIT_AUTHOR_NAME", "Test Author")
    mp.setenv("GIT_COMMITTER_NAME", "Test Committer")
    mp.setenv("GIT_AUTHOR_EMAIL", TEST_EMAIL)
    mp.setenv("GIT_COMMITTER_EMAIL", TEST_EMAIL)
    for var in HOOK_ENV_VARS:
        mp.delenv(var, raising=False)


@pytest.fixture
def git_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Ignore global and system git config, disable prompts, fix the identity."""
    _set_git_env(monkeypatch)
    return dict(os.environ)


class GitRepo:
    """A working repository driven through the real git binary."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._tick = 0

    def _next_date(self) -> str:
        self._tick += 1
        return f"{FIRST_COMMIT_EPOCH + 60 * self._tick} +0000"

    def git(self, *args: str, env: Mapping[str, str] | None = None) -> str:
        """Stdout of `git -C path args...`; a non-zero exit raises with stderr."""
        proc = subprocess.run(
            ["git", "-C", str(self.path), *args],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}"
            )
        return proc.stdout

    def write(self, rel: str, text: str, *, executable: bool = False) -> Path:
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        if executable:
            target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return target

    def read(self, rel: str) -> str:
        return (self.path / rel).read_text(encoding="utf-8")

    def _dated_env(
        self, date: str | None = None, author: tuple[str, str] | None = None
    ) -> dict[str, str]:
        stamp = date or self._next_date()
        env = dict(os.environ)
        env["GIT_AUTHOR_DATE"] = stamp
        env["GIT_COMMITTER_DATE"] = stamp
        if author is not None:
            name, email = author
            env["GIT_AUTHOR_NAME"] = name
            env["GIT_AUTHOR_EMAIL"] = email
        return env

    def commit(
        self,
        message: str,
        files: Mapping[str, str] | None = None,
        *,
        author: tuple[str, str] | None = None,
        date: str | None = None,
    ) -> str:
        """Commit `{rel: text}` files (or everything) and return the new SHA."""
        if files is None:
            self.git("add", "-A")
        else:
            for rel, text in files.items():
                self.write(rel, text)
                self.git("add", "--", rel)
        self.git("commit", "--allow-empty", "-m", message, env=self._dated_env(date, author))
        return self.rev("HEAD")

    def merge(self, ref: str, message: str) -> str:
        """Make a real two-parent merge commit of `ref` into the current branch."""
        self.git("merge", "--no-ff", "-m", message, ref, env=self._dated_env())
        return self.rev("HEAD")

    def branch(self, name: str, start: str) -> None:
        self.git("branch", name, start)

    def checkout(self, name: str) -> None:
        self.git("checkout", "--quiet", name)

    def tag(self, name: str, ref: str, message: str = "release") -> None:
        self.git("tag", "-a", name, ref, "-m", message, env=self._dated_env())

    def rev(self, ref: str) -> str:
        return self.git("rev-parse", "--verify", f"{ref}^{{commit}}").strip()

    def push(self, url: str, refspec: str) -> None:
        self.git("push", url, refspec)


def _init_repo(path: Path) -> GitRepo:
    """Create an empty repository on `master` with signing off."""
    path.mkdir()
    repo = GitRepo(path)
    repo.git("init", "--quiet", "-b", "master")
    repo.git("config", "commit.gpgsign", "false")
    repo.git("config", "tag.gpgSign", "false")
    return repo


def _init_bare(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--quiet", "--bare", "-b", "master", str(path)],
        check=True,
        capture_output=True,
    )
    return path


@pytest.fixture
def tmp_git_repo(tmp_path: Path, git_env: dict[str, str]) -> GitRepo:
    """Create an empty repository on `master` with signing off."""
    del git_env  # requested for the isolated git environment it sets up
    return _init_repo(tmp_path / "repo")


@pytest.fixture
def bare_remote(tmp_path: Path, git_env: dict[str, str]) -> Callable[[str], Path]:
    """Return a factory for bare repositories below the test's temp directory."""
    del git_env  # requested for the isolated git environment it sets up

    def make(rel_path: str) -> Path:
        return _init_bare(tmp_path / rel_path)

    return make


def _build_stacked_history(repo: GitRepo, upstream: Path) -> dict[str, str]:
    """Build the canonical topology the pull-request tooling is tested against.

    An old line (O1, OLD) and the mainline (M1, M2 tagged, M3) both fork from
    R.  `stacked` sits on OLD with its own commits, a rewritten mainline copy
    and a real merge of M1.  Further branches cover a head on the current
    mainline, a head rooted on the old line, and heads that touch build files,
    the version line, or the same data row as the mainline.

    The local `master` is deliberately left stale at M1 while `upstream/master`
    is M3, as in the real submodule, so any code that reads the local branch
    instead of the upstream one produces visibly wrong answers.
    """
    sha: dict[str, str] = {}

    def commit(
        name: str,
        message: str,
        files: Mapping[str, str] | None = None,
        *,
        author: tuple[str, str] | None = None,
        date: str | None = None,
    ) -> None:
        sha[name] = repo.commit(message, files, author=author, date=date)

    repo.write("runelite-plugin.properties", PROPERTIES.format(version="1.0.0"))
    repo.write("build.gradle", "plugins { id 'java' }\n")
    repo.write("gradlew", FAKE_GRADLEW, executable=True)
    repo.write("scripts/check_tsv.py", CHECK_TSV, executable=True)
    repo.write("src/main/java/x/A.java", JAVA_A)
    repo.write("src/main/resources/data.tsv", DATA_TSV)
    commit("R", "Initial import")

    # Old line: build file and version edits, then a source file.
    repo.git("checkout", "--quiet", "-b", "oldline")
    commit(
        "O1",
        "Old line build tweak",
        {
            "build.gradle": "plugins { id 'java' }\n// old line\n",
            "runelite-plugin.properties": PROPERTIES.format(version="1.0.5"),
        },
    )
    commit("OLD", "Old line source", {"src/main/java/x/Old.java": "package x;\nclass Old {}\n"})

    # Mainline.
    repo.checkout("master")
    commit(
        "M1",
        "Reduce code (#700)",
        {"src/main/java/x/A.java": JAVA_A.replace("return 1;", "return 10;")},
    )
    commit(
        "M2",
        "Version bump to 1.0.3",
        {"runelite-plugin.properties": PROPERTIES.format(version="1.0.3")},
    )
    repo.tag("v1.0.3", "master")
    commit("M3", "Add rope data (#900)", {"src/main/resources/data.tsv": DATA_TSV + "4\tdelta\n"})

    # Stacked head: own commits, a rewritten mainline copy, a real merge.
    repo.git("checkout", "--quiet", "-b", "stacked", sha["OLD"])
    commit("S1", "Add stacked feature", {"src/main/java/x/S.java": "package x;\nclass S {}\n"})
    commit(
        "S2",
        "Port settings (#816)",
        {"src/main/java/x/Settings.java": "package x;\nclass Settings {}\n"},
    )
    sha["MERGE"] = repo.merge(sha["M1"], "Merge mainline into stacked")
    commit(
        "S3",
        "Extend stacked feature",
        {"src/main/java/x/S.java": "package x;\nclass S { int n; }\n"},
    )

    # A head on the current mainline whose change does not touch M3's row.
    repo.git("checkout", "--quiet", "-b", "fresh", sha["M3"])
    commit(
        "F1",
        "Edit an older data row",
        {"src/main/resources/data.tsv": DATA_TSV.replace("1\talpha", "1\talpha2") + "4\tdelta\n"},
    )

    # A head rooted on the old line.
    repo.git("checkout", "--quiet", "-b", "rooted", sha["O1"])
    commit("C1", "Rooted change", {"src/main/java/x/C.java": "package x;\nclass C {}\n"})

    # Heads that a guard must refuse.
    repo.git("checkout", "--quiet", "-b", "gradle_change", sha["M3"])
    commit("G1", "Touch the build file", {"build.gradle": "plugins { id 'java' }\n// changed\n"})
    repo.git("checkout", "--quiet", "-b", "version_change", sha["M3"])
    commit(
        "V1",
        "Change the version",
        {"runelite-plugin.properties": PROPERTIES.format(version="1.0.4")},
    )

    # A head that edits the data row M3 appended, differently.
    repo.git("checkout", "--quiet", "-b", "conflicting", sha["M2"])
    commit("X1", "Add a conflicting row", {"src/main/resources/data.tsv": DATA_TSV + "4\tother\n"})

    repo.git("remote", "add", "upstream", upstream.as_uri())
    repo.git("push", "--quiet", "upstream", "master", "refs/tags/v1.0.3")
    repo.git("fetch", "--quiet", "upstream")

    # Leave the local master behind upstream/master.
    repo.checkout("master")
    repo.git("reset", "--quiet", "--hard", sha["M1"])

    return sha


@dataclass
class StackedHistory:
    """A private copy of the stacked topology."""

    repo: GitRepo
    sha: dict[str, str]
    old_tip: str
    upstream_url: str
    upstream_path: Path
    master_ref: str
    local_master: str


class StackedTemplate:
    """The stacked topology, built once and copied for each test."""

    def __init__(self, root: Path, sha: dict[str, str], tick: int) -> None:
        self._root = root
        self._sha = sha
        self._tick = tick

    def clone(self, dest: Path) -> StackedHistory:
        """Copy the template under `dest` with `repo` and `upstream.git` inside.

        The copy has the same objects, refs and commit clock as the template,
        its `upstream` remote points at its own bare repository, and its index
        is refreshed so plumbing sees a clean tree.
        """
        dest = Path(dest)
        shutil.copytree(self._root / "repo", dest / "repo", symlinks=True)
        shutil.copytree(self._root / "upstream.git", dest / "upstream.git", symlinks=True)
        repo = GitRepo(dest / "repo")
        repo._tick = self._tick
        upstream = dest / "upstream.git"
        repo.git("remote", "set-url", "upstream", upstream.as_uri())
        fetch_head = repo.path / ".git" / "FETCH_HEAD"
        if fetch_head.exists():
            fetch_head.write_text(
                fetch_head.read_text(encoding="utf-8").replace(self._root.as_uri(), dest.as_uri()),
                encoding="utf-8",
            )
        repo.git("update-index", "-q", "--refresh")
        sha = dict(self._sha)
        return StackedHistory(
            repo=repo,
            sha=sha,
            old_tip=sha["OLD"],
            upstream_url=upstream.as_uri(),
            upstream_path=upstream,
            master_ref="upstream/master",
            local_master=sha["M1"],
        )


@pytest.fixture(scope="session")
def stacked_template(tmp_path_factory: pytest.TempPathFactory) -> StackedTemplate:
    """Build the stacked topology once per session (per xdist worker)."""
    with pytest.MonkeyPatch.context() as mp:
        _set_git_env(mp)
        root = tmp_path_factory.mktemp("stacked_template")
        repo = _init_repo(root / "repo")
        upstream = _init_bare(root / "upstream.git")
        sha = _build_stacked_history(repo, upstream)
    return StackedTemplate(root, sha, repo._tick)


@pytest.fixture
def stacked_history(
    stacked_template: StackedTemplate, tmp_path: Path, git_env: dict[str, str]
) -> StackedHistory:
    """Copy the canonical stacked topology for one test (see the builder)."""
    del git_env  # requested for the isolated git environment it sets up
    return stacked_template.clone(tmp_path)
