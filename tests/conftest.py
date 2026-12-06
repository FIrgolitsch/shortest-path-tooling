"""Isolated real-git fixtures for tests that drive the git binary.

Nothing here is autouse: a test opts in by naming a fixture, so the rest of
the suite keeps the environment it always had.  Every repository is built
with the global and system git configuration ignored, signing off and a
fixed identity, so a developer's own git setup (signed commits, templates,
hooks) cannot change or hang a run.  Commit dates advance by one minute per
commit from a fixed start, so object IDs are reproducible.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Mapping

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

    def rev(self, ref: str) -> str:
        return self.git("rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def _init_repo(path: Path) -> GitRepo:
    """Create an empty repository on `master` with signing off."""
    path.mkdir()
    repo = GitRepo(path)
    repo.git("init", "--quiet", "-b", "master")
    repo.git("config", "commit.gpgsign", "false")
    repo.git("config", "tag.gpgSign", "false")
    return repo


@pytest.fixture
def tmp_git_repo(tmp_path: Path, git_env: dict[str, str]) -> GitRepo:
    """Create an empty repository on `master` with signing off."""
    del git_env  # requested for the isolated git environment it sets up
    return _init_repo(tmp_path / "repo")
