"""Tests for ``scripts/push_pr_fix.py``.

Every remote is a bare repository addressed by a file URL, and the URL
validator and the pull-request URL template are replaced so that nothing can
reach GitHub.  The ``fork`` fixture also wraps the subprocess seam: any command
carrying an https or SSH GitHub argument fails the test.
"""

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import pr_common as pc
import push_pr_fix as pp
from conftest import StackedHistory

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"


@dataclass
class ForkHistory(StackedHistory):
    """The stacked history plus a contributor fork and the commands run against it."""

    fork_path: Path
    url: str
    lease: str
    fix: str
    calls: list[list[str]] = field(default_factory=list)


AT = chr(64)
SSH = "git" + AT + "github.com:"
FILE_URL_PATTERN = re.compile(r"^file://.*/(?P<owner>[^/]+)/(?P<name>[^/]+)\.git$")


@pytest.fixture
def fork(
    stacked_history: StackedHistory,
    bare_remote: Callable[[str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> ForkHistory:
    """Return a bare contributor fork holding `feat`, and a local branch `fix` ahead of it."""
    repo = stacked_history.repo
    path = bare_remote("forks/contrib/shortest-path.git")
    url = path.as_uri()
    repo.push(url, "fresh:refs/heads/feat")
    lease = repo.rev("fresh")
    repo.git("checkout", "--quiet", "-b", "fix", "fresh")
    fix = repo.commit(
        "Tidy a data row",
        {
            "src/main/resources/data.tsv": (
                "id\tvalue\n1\talpha2\n2\tbeta\n3\tgamma\n4\tdelta\n5\tepsilon\n"
            )
        },
    )

    monkeypatch.setattr(pp, "URL_PATTERN", FILE_URL_PATTERN)
    monkeypatch.setattr(pp, "PR_URL_TEMPLATE", (tmp_path / "forks").as_uri() + "/{}.git")

    h = ForkHistory(**vars(stacked_history), fork_path=path, url=url, lease=lease, fix=fix)
    real_run = pc.run

    def guarded_run(argv: Sequence[str | Path], **kw: Any) -> object:  # noqa: ANN401 - forwards keyword arguments to pc.run
        h.calls.append([str(a) for a in argv])
        for arg in argv:
            if isinstance(arg, str) and arg.startswith(("https:", "http:", "git" + AT, "ssh:")):
                raise AssertionError(f"network tripwire: {argv}")
        return real_run(argv, **kw)

    monkeypatch.setattr(pp.pc, "run", guarded_run)
    return h


def run_wrapper(
    h: ForkHistory,
    *extra: str,
    url: str | None = None,
    branch: str = "feat",
    src: str | None = None,
    pr: int | None = None,
) -> int:
    argv = ["--repo", str(h.repo.path)]
    if pr is None:
        argv += ["--url", url or h.url, "--branch", branch]
    else:
        argv += ["--pr", str(pr)]
    if bool(src):
        argv += ["--src", str(src)]
    argv += list(extra)
    return pp.main(argv)


def remote_sha(h: ForkHistory, branch: str = "feat") -> str:
    p = subprocess.run(
        ["git", "-C", str(h.fork_path), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return p.stdout.strip()


def git_calls(h: ForkHistory, word: str) -> list[list[str]]:
    return [c for c in h.calls if word in c]


# ---------- lease, dry run and push ----------


def test_dry_run_is_default_and_pushes_nothing(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_wrapper(fork) == 0
    out = capsys.readouterr().out
    assert f"--force-with-lease=refs/heads/feat:{fork.lease}" in out
    assert "dry run only: nothing was pushed" in out
    assert remote_sha(fork) == fork.lease


@pytest.mark.usefixtures("capsys")
def test_go_pushes_with_lease(fork: ForkHistory) -> None:
    assert run_wrapper(fork, "--go") == 0
    assert remote_sha(fork) == fork.fix
    pushes = [c for c in git_calls(fork, "push") if "--dry-run" not in c]
    assert len(pushes) == 1
    assert f"--force-with-lease=refs/heads/feat:{fork.lease}" in pushes[0]


def test_absent_branch_uses_empty_lease(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_wrapper(fork, branch="newbranch") == 0
    out = capsys.readouterr().out
    assert "--force-with-lease=refs/heads/newbranch: " in out
    assert remote_sha(fork, "newbranch") == ""
    assert run_wrapper(fork, "--go", branch="newbranch") == 0
    assert remote_sha(fork, "newbranch") == fork.fix
    real = next(c for c in git_calls(fork, "push") if "--dry-run" not in c)
    assert "--force-with-lease=refs/heads/newbranch:" in real


def test_expect_mismatch_refuses(fork: ForkHistory, capsys: pytest.CaptureFixture[str]) -> None:
    other = "0" * 40
    assert run_wrapper(fork, "--expect", other) == 1
    assert "someone pushed" in capsys.readouterr().err
    assert not git_calls(fork, "push")
    assert run_wrapper(fork, "--expect", fork.lease) == 0


def test_expect_abbreviated_sha_is_unusable(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_wrapper(fork, "--expect", fork.lease[:9]) == 2
    assert "--expect" in capsys.readouterr().err
    assert not git_calls(fork, "ls-remote")


def test_expect_with_a_trailing_newline_is_unusable(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_wrapper(fork, "--expect", fork.lease + "\n") == 2
    assert "--expect" in capsys.readouterr().err
    assert not git_calls(fork, "ls-remote")


@pytest.mark.parametrize("value", ["a" * 40 + "\n", "a" * 40 + " ", ""])
def test_full_sha_pattern_matches_the_whole_value(value: str) -> None:
    assert not pp.FULL_SHA.fullmatch(value)


def test_expect_empty_means_the_branch_must_not_exist(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_wrapper(fork, "--expect", "", branch="newbranch") == 0
    capsys.readouterr()
    fork.calls.clear()
    assert run_wrapper(fork, "--expect", "") == 1
    assert "someone pushed" in capsys.readouterr().err
    assert not git_calls(fork, "push")


def test_nothing_to_push_when_already_at_source(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_wrapper(fork, src="fresh") == 0
    assert "nothing to push" in capsys.readouterr().out
    assert not git_calls(fork, "push")


# ---------- helpers for the refusal and lint tests ----------

CONTRIB = ("Contributor", "contrib" + chr(64) + "example.invalid")
# Assembled at run time so this file carries no literal label.
TRAILER = "Co-" + "Authored-By: Helper <helper" + chr(64) + "example.invalid>"


def fake_gh(monkeypatch: pytest.MonkeyPatch, h: ForkHistory, **override: object) -> list[list[str]]:
    data: dict[str, object] = {
        "state": "OPEN",
        "headRepository": {"nameWithOwner": "contrib/shortest-path"},
        "headRefName": "feat",
        "headRefOid": h.lease,
        "maintainerCanModify": True,
    }
    data.update(override)
    seen: list[list[str]] = []

    def fake(args: Sequence[str], **_kw: object) -> dict[str, object]:
        seen.append(list(args))
        return data

    monkeypatch.setattr(pp.pc, "gh_json", fake)
    return seen


def inherited_scenario(h: ForkHistory) -> str:
    """Add a contributor commit on the fork, carried onto upstream/master locally.

    Returns the contributor's SHA; the checked-out branch holds a clean new
    commit plus the carried-over copy, and the fork branch is `feat2`.
    """
    repo = h.repo
    repo.git("checkout", "--quiet", "-b", "contrib", "upstream/master")
    original = repo.commit(
        "Add contributor note\n\n" + TRAILER,
        {"docs/note.txt": "note\n"},
        author=CONTRIB,
        date="1500000000 +0000",
    )
    repo.push(h.url, "contrib:refs/heads/feat2")
    repo.git("checkout", "--quiet", "-b", "rebased", "upstream/master")
    repo.commit("Add helper notes", {"docs/helper.txt": "helper\n"})
    repo.git("cherry-pick", original)
    return original


def make_clone(h: ForkHistory, tmp_path: Path) -> Path:
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "--quiet", "--branch", "feat", h.url, str(clone)],
        check=True,
        capture_output=True,
    )
    return clone


def clone_push(clone: Path, message: str) -> str:
    subprocess.run(
        ["git", "-C", str(clone), "commit", "--allow-empty", "-q", "-m", message],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(clone), "push", "-q", "origin", "feat"], check=True, capture_output=True
    )
    return subprocess.run(
        ["git", "-C", str(clone), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


# ---------- refusals ----------


def test_refuses_local_master_branch(fork: ForkHistory, capsys: pytest.CaptureFixture[str]) -> None:
    fork.repo.checkout("master")
    assert run_wrapper(fork, src="fix") == 1
    assert "master" in capsys.readouterr().err
    assert not git_calls(fork, "ls-remote")


@pytest.mark.parametrize("src", ["master", "refs/heads/master", "heads/master"])
def test_refuses_master_source_ref(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str], src: str
) -> None:
    assert run_wrapper(fork, src=src) == 1
    assert "master" in capsys.readouterr().err
    assert not git_calls(fork, "ls-remote")


@pytest.mark.parametrize("src", ["upstream/master", "upstream/master~1", "M3"])
def test_refuses_source_already_on_mainline(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str], src: str
) -> None:
    if src == "M3":
        src = fork.sha["M3"]
    assert run_wrapper(fork, src=src) == 1
    assert "already on" in capsys.readouterr().err
    assert not git_calls(fork, "ls-remote")
    assert not git_calls(fork, "push")
    assert remote_sha(fork) == fork.lease


def test_refuses_source_that_would_rewind_the_remote_branch(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    fork.repo.push(fork.url, "fix:refs/heads/feat3")
    assert run_wrapper(fork, "--go", branch="feat3", src="fresh") == 1
    assert "rewind or reset" in capsys.readouterr().err
    assert not git_calls(fork, "push")
    assert remote_sha(fork, "feat3") == fork.fix


def test_refuses_remote_name_instead_of_url(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    for value in ("origin", "upstream", str(fork.fork_path)):
        assert run_wrapper(fork, url=value) == 1
        assert "explicit SSH GitHub URL" in capsys.readouterr().err
    assert not git_calls(fork, "ls-remote")


def test_refuses_url_with_trailing_newline(
    fork: ForkHistory, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    url = (tmp_path / "forks" / "contrib" / "shortest-path.git").as_uri() + "\n"
    assert run_wrapper(fork, url=url) == 1
    assert "explicit SSH GitHub URL" in capsys.readouterr().err
    assert not git_calls(fork, "ls-remote")


def test_refuses_upstream_repo(
    fork: ForkHistory, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for owner in ("Skretzo", "skretzo"):
        url = (tmp_path / owner / "shortest-path.git").as_uri()
        assert run_wrapper(fork, url=url) == 1
        assert "upstream repository" in capsys.readouterr().err
    assert not git_calls(fork, "ls-remote")


def test_fork_branch_named_master_is_allowed(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    fork.repo.push(fork.url, "fresh:refs/heads/master")
    assert run_wrapper(fork, branch="master") == 0
    assert "dry run only" in capsys.readouterr().out


# ---------- --pr resolution ----------


def test_pr_refuses_maintainer_cannot_modify_before_network(
    fork: ForkHistory, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_gh(monkeypatch, fork, maintainerCanModify=False)
    assert run_wrapper(fork, pr=7) == 1
    assert "maintainer edits" in capsys.readouterr().err
    assert not git_calls(fork, "ls-remote")


def test_pr_refuses_closed(
    fork: ForkHistory, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_gh(monkeypatch, fork, state="CLOSED")
    assert run_wrapper(fork, pr=7) == 1
    assert "not OPEN" in capsys.readouterr().err
    assert not git_calls(fork, "ls-remote")


def test_pr_null_head_repository_is_unusable(
    fork: ForkHistory, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_gh(monkeypatch, fork, headRepository=None)
    assert run_wrapper(fork, pr=7) == 2
    assert "fork was deleted" in capsys.readouterr().err
    assert not git_calls(fork, "ls-remote")


def test_pr_head_moved_refuses(
    fork: ForkHistory, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_gh(monkeypatch, fork, headRefOid="1" * 40)
    assert run_wrapper(fork, pr=7) == 1
    assert "PR head moved" in capsys.readouterr().err
    assert not git_calls(fork, "push")


def test_pr_resolves_url_and_branch(
    fork: ForkHistory, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = fake_gh(monkeypatch, fork)
    assert run_wrapper(fork, "--go", pr=7) == 0
    out = capsys.readouterr().out
    assert fork.url in out
    assert "branch feat" in out
    assert remote_sha(fork) == fork.fix
    assert seen[0][:5] == ["pr", "view", "7", "--repo", pp.UPSTREAM_REPO]


# ---------- the new-or-reworded commit lint ----------


def test_inherited_trailer_commit_is_listed_not_blocking(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    inherited_scenario(fork)
    assert run_wrapper(fork, branch="feat2") == 0
    out = capsys.readouterr().out
    assert "inherited or allowed commits with lint hits (not blocking)" in out
    assert "inherited  Add contributor note  hits: attribution" in out
    assert "new  Add helper notes" in out


def test_reworded_commit_blocks(fork: ForkHistory, capsys: pytest.CaptureFixture[str]) -> None:
    inherited_scenario(fork)
    fork.repo.git("commit", "--amend", "-q", "-m", "Reword the contributor note\n\n" + TRAILER)
    assert run_wrapper(fork, branch="feat2") == 1
    cap = capsys.readouterr()
    assert "reworded  Reword the contributor note" in cap.out
    assert "(reworded) lint hit [attribution]" in cap.err
    assert not git_calls(fork, "push")


def test_new_commit_with_planning_label_blocks(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    fork.repo.commit("Handle the Ph" + "ase 3 follow-up", {"docs/x.txt": "x\n"})
    assert run_wrapper(fork) == 1
    assert "lint hit [planning]" in capsys.readouterr().err
    assert not git_calls(fork, "push")


def test_dry_run_strips_control_characters_from_subjects(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    fork.repo.commit("Tidy \x1b[2K\x1b]0;title\x07 and \x9b notes", {"docs/x.txt": "x\n"})
    assert run_wrapper(fork) == 0
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if "title" in line]
    assert len(lines) == 1
    assert "Tidy" in lines[0]
    assert "notes" in lines[0]
    assert not [c for c in lines[0] if ord(c) < 32 or 127 <= ord(c) < 160]


def test_backticked_annotation_passes(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    fork.repo.commit("Restore `" + chr(64) + "Range` handling", {"docs/x.txt": "x\n"})
    assert run_wrapper(fork) == 0
    assert "dry run only" in capsys.readouterr().out


@pytest.mark.parametrize("prefix_length", [40, 7])
def test_allow_inherited_downgrades_named_commit(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str], prefix_length: int
) -> None:
    inherited_scenario(fork)
    fork.repo.git("commit", "--amend", "-q", "-m", "Reword the contributor note\n\n" + TRAILER)
    reworded = fork.repo.rev("HEAD")
    assert run_wrapper(fork, branch="feat2") == 1
    capsys.readouterr()
    assert run_wrapper(fork, "--allow-inherited", reworded[:prefix_length], branch="feat2") == 0
    out = capsys.readouterr().out
    assert "(not blocking)" in out
    assert reworded[:9] in out


def test_allow_inherited_refuses_a_new_commit(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    new = fork.repo.commit("Handle the Ph" + "ase 3 follow-up", {"docs/x.txt": "x\n"})
    assert run_wrapper(fork, "--allow-inherited", new[:12]) == 2
    assert "new commit" in capsys.readouterr().err
    assert not git_calls(fork, "push")


@pytest.mark.parametrize("value", ["deadbee", "abc", "not-a-sha"])
def test_allow_inherited_unknown_sha_is_unusable(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    assert run_wrapper(fork, "--allow-inherited", value) == 2
    assert "--allow-inherited" in capsys.readouterr().err
    assert not git_calls(fork, "push")


# ---------- fork-base guard ----------


@pytest.mark.parametrize("branch", ["gradle_change", "version_change"])
def test_guard_blocks_gradle_and_version_changes(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str], branch: str
) -> None:
    assert run_wrapper(fork, src=branch) == 1
    assert "build change in the pushed history" in capsys.readouterr().err
    assert not git_calls(fork, "push")


def test_guard_refusal_strips_control_characters_from_paths(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = fork.repo
    repo.git("checkout", "--quiet", "-b", "evilname", fork.sha["M3"])
    repo.commit("Add a build helper", {"\x1b]0;owned\x07evil.gradle": "x\n"})
    assert run_wrapper(fork, src="evilname") == 1
    err = capsys.readouterr().err
    lines = [line for line in err.splitlines() if "evil.gradle" in line]
    assert len(lines) == 1
    assert "build change" in lines[0]
    assert not [c for c in lines[0] if ord(c) < 32 or 127 <= ord(c) < 160]


def test_guard_uses_fork_base_for_old_line_head(
    fork: ForkHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = fork.repo
    repo.git("checkout", "--quiet", "-b", "oldfix", "rooted")
    repo.commit("Tidy the rooted change", {"docs/y.txt": "y\n"})
    assert run_wrapper(fork, "--old-base", fork.old_tip, branch="oldbranch") == 0
    assert "(old-line)" in capsys.readouterr().out
    # Without the reduction base the same head is measured from the mainline,
    # which shows the old line's build edits as if the head had made them.
    assert run_wrapper(fork, "--old-base", "0" * 40, branch="oldbranch") == 1
    assert "build change in the pushed history" in capsys.readouterr().err


# ---------- lease handling ----------


def test_absent_lease_commit_is_fetched_by_sha(
    fork: ForkHistory, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clone = make_clone(fork, tmp_path)
    new_lease = clone_push(clone, "Contributor tweak")
    assert not pc.commit_exists(fork.repo.path, new_lease)
    assert run_wrapper(fork) == 0
    assert git_calls(fork, "fetch")
    assert f"lease: {new_lease}" in capsys.readouterr().out


def test_lease_fetch_failure_is_unusable(
    fork: ForkHistory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clone_push(make_clone(fork, tmp_path), "Contributor tweak")
    inner = pp.pc.run

    def failing_fetch(argv: list[str], **kw: Any) -> object:  # noqa: ANN401 - forwards keyword arguments to pc.run
        if "fetch" in argv:
            return subprocess.CompletedProcess(argv, 1, b"", b"unreachable")
        return inner(argv, **kw)

    monkeypatch.setattr(pp.pc, "run", failing_fetch)
    assert run_wrapper(fork) == 2
    assert "refusing to lint nothing" in capsys.readouterr().err
    assert not git_calls(fork, "push")


def test_go_refuses_when_remote_moved_after_dry_run(
    fork: ForkHistory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clone = make_clone(fork, tmp_path)
    inner = pp.pc.run
    moved: dict[str, str] = {}

    def mover(argv: list[str], **kw: Any) -> object:  # noqa: ANN401 - forwards keyword arguments to pc.run
        result = inner(argv, **kw)
        if "--dry-run" in argv:
            moved["sha"] = clone_push(clone, "Late contributor push")
        return result

    monkeypatch.setattr(pp.pc, "run", mover)
    assert run_wrapper(fork, "--go") == 1
    assert "moved after the dry run" in capsys.readouterr().err
    assert remote_sha(fork) == moved["sha"]
    assert moved["sha"] != fork.fix


def test_default_repo_is_anchored_on_the_tooling_root() -> None:
    args = pp.build_parser().parse_args(["--url", "u", "--branch", "b"])
    assert args.repo == str(pc.ROOT / "shortest-path")


# ---------- the wrapper and its tests pass the shared lint ----------


def test_push_files_are_clean() -> None:
    hits = pc.lint_paths([SCRIPTS / "push_pr_fix.py", Path(__file__)])
    assert hits == [], "\n".join(f"{h.label}: {h.cls} {h.text!r}" for h in hits)


# ---------- the checklist next to the wrapper ----------

CHECKLIST_PHRASES = (
    "maintainerCanModify",
    "pre-authorized",
    "The maintainer merges",
    "base moved",
    "scripts/push_pr_fix.py",
    "--go",
    "dry run",
    "no git hook",
)


def test_push_safety_doc_names_checks() -> None:
    text = (ROOT / "docs" / "push-safety.md").read_text(encoding="utf-8")
    missing = [phrase for phrase in CHECKLIST_PHRASES if phrase not in text]
    assert missing == [], f"docs/push-safety.md lacks: {missing}"


# ---------- every tracked file of the PR tooling passes the shared lint ----------

TOOL_SCRIPTS = ("pr_common", "pr_inventory", "pr_gate", "push_pr_fix")
AGENTS_MARKERS = ("pr_common", "pr_inventory", "pr_gate", "push_pr_fix", "push-safety", "--plugin")


def test_tracked_files_are_clean() -> None:
    paths = [SCRIPTS / f"{name}.py" for name in TOOL_SCRIPTS]
    paths += [
        ROOT / "tests" / name
        for name in (
            "conftest.py",
            "test_pr_common.py",
            "test_pr_inventory.py",
            "test_pr_gate.py",
            "test_push_pr_fix.py",
            "test_validate_data.py",
        )
    ]
    paths.append(ROOT / "docs" / "push-safety.md")
    hits = pc.lint_paths(paths)
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines()
    for number, line in enumerate(agents, 1):
        if any(marker in line for marker in AGENTS_MARKERS):
            hits.extend(pc.lint_text(f"AGENTS.md:{number}", line, strip=False))
    assert hits == [], "\n".join(f"{h.label}: {h.cls} {h.text!r}" for h in hits)


def test_agents_scripts_map_lists_pr_tools() -> None:
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    rows = [line for line in text.splitlines() if line.startswith("|")]
    for name in TOOL_SCRIPTS:
        assert any(row.startswith(f"| `scripts/{name}.py`") for row in rows), name
    assert "push-safety.md" in text
    assert "--plugin" in text


def test_real_pattern_accepts_ssh_and_refuses_https() -> None:
    ok = pp.URL_PATTERN.fullmatch(SSH + "contrib/shortest-path.git")
    assert ok
    assert ok.group("owner") == "contrib"
    assert pp.PR_URL_TEMPLATE.format("contrib/shortest-path") == SSH + "contrib/shortest-path.git"
    for url in (
        "https://github.com/contrib/shortest-path.git",
        "ssh://git" + AT + "github.com/contrib/shortest-path.git",
        SSH + "contrib/shortest-path.git\n",
        "git" + AT + "example.com:contrib/shortest-path.git",
    ):
        assert not pp.URL_PATTERN.fullmatch(url)
