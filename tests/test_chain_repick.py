"""Tests for ``scripts/chain_repick.py``.

Conflict classification and resolution are tested on inline strings.  The
sequencer loop and the one to one map run real git commands on throw-away
repositories (what they decide is exactly what git reports); the only faked
git output is `git range-diff`, whose rows are scripted so each only-old /
only-new case is exact.
"""

import json
import os
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import pytest

import chain_repick as cr

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

ROOT = Path(__file__).resolve().parent.parent
MINI = Path(__file__).resolve().parent / "fixtures" / "wildcard_universe_mini.tsv"

type PathArg = str | Path
# The mutable settings box of the `seams` fixture.
type Box = dict[str, Any]

FOO = (
    "package acme;\n"
    "\n"
    "import acme.util.Alpha;\n"
    "import acme.util.Beta;\n"
    "\n"
    "class Foo\n"
    "{\n"
    "\tAlpha a;\n"
    "\tBeta b;\n"
    "}\n"
)
FOO_WILD = FOO.replace("import acme.util.Alpha;\nimport acme.util.Beta;\n", "import acme.util.*;\n")
BAR = "package acme;\n\nclass Bar\n{\n\tint v = 1;\n}\n"
MAIN_FOO = "src/main/java/acme/Foo.java"
MAIN_BAR = "src/main/java/acme/Bar.java"
TEST_FOO = "src/test/java/acme/FooTest.java"

ENV = dict(
    os.environ,
    GIT_AUTHOR_NAME="t",
    GIT_AUTHOR_EMAIL="t@example.com",
    GIT_COMMITTER_NAME="t",
    GIT_COMMITTER_EMAIL="t@example.com",
)


def g(
    repo: PathArg, *args: str, stdin: str | None = None, env: dict[str, str] | None = None
) -> str:
    p = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=dict(ENV, **(env or {})),
        input=stdin,
    )
    return p.stdout.strip()


def commit(
    repo: PathArg,
    files: Mapping[str, str],
    message: str,
    author: tuple[str, str] = ("Ann", "ann@example.com"),
    *,
    allow_empty: bool = False,
) -> str:
    for name, text in files.items():
        p = Path(repo) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    g(repo, "add", "-A")
    args = ["commit", "-q", "-m", message] + (["--allow-empty"] if allow_empty else [])
    g(
        repo,
        *args,
        env={
            "GIT_AUTHOR_NAME": author[0],
            "GIT_AUTHOR_EMAIL": author[1],
            "GIT_AUTHOR_DATE": "2026-01-02T03:04:05+00:00",
        },
    )
    return g(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    g(r, "init", "-q", "-b", "main")
    # The tool's own git calls do not see ENV; a runner without a global identity needs one here.
    g(r, "config", "user.name", "t")
    g(r, "config", "user.email", "t@example.com")
    commit(r, {MAIN_FOO: FOO, MAIN_BAR: BAR, ".gitignore": "build/\n"}, "base")
    return r


def pick(repo: Path, rng: str, log: Path, *extra: str) -> int:
    return cr.main(
        [
            "pick",
            "--worktree",
            str(repo),
            "--range",
            rng,
            "--log",
            str(log),
            "--universe",
            str(MINI),
            *extra,
        ]
    )


# ---------- conflict blocks ----------

CONFLICTED = (
    "package acme;\n"
    "\n"
    "<<<<<<< HEAD\n"
    "import acme.util.*;\n"
    "=======\n"
    "import acme.util.Alpha;\n"
    "import acme.util.Gamma;\n"
    ">>>>>>> abc1234 (pick)\n"
    "\n"
    "class Foo\n"
    "{\n"
    "}\n"
)


def test_conflict_blocks_reads_ours_theirs_and_positions() -> None:
    (block,) = cr.conflict_blocks(CONFLICTED)
    assert (block["start"], block["end"]) == (2, 7)
    assert block["ours"] == ["import acme.util.*;"]
    assert block["theirs"] == ["import acme.util.Alpha;", "import acme.util.Gamma;"]
    assert block["base"] is None


def test_conflict_blocks_reads_a_base_part() -> None:
    text = CONFLICTED.replace("=======", "||||||| base\nimport acme.util.Alpha;\n=======")
    (block,) = cr.conflict_blocks(text)
    assert block["base"] == ["import acme.util.Alpha;"]


def test_an_unclosed_block_is_malformed() -> None:
    with pytest.raises(cr.MalformedConflictError):
        cr.conflict_blocks("<<<<<<< HEAD\nx\n=======\ny\n")


def test_import_section_runs_from_the_package_to_the_first_declaration() -> None:
    lines = FOO.split("\n")
    assert cr.import_section(lines) == (1, 5)
    documented = [
        "package a;",
        "",
        "import a.B;",
        "// note",
        "/* block */",
        "",
        "/** doc */",
        "@Annotation",
        "class X {}",
        "",
    ]
    start, end = cr.import_section(documented)
    assert (start, end) == (1, 6)


def test_import_section_without_a_package_starts_at_the_top() -> None:
    assert cr.import_section(["import a.B;", "", "class X {}", ""]) == (0, 2)


def test_import_section_skips_a_leading_licence_comment() -> None:
    text = "/*\n * licence\n */\npackage a;\nimport a.B;\nclass X {}\n"
    assert cr.import_section(text.split("\n")) == (4, 5)


# ---------- eligibility ----------


def test_a_block_of_import_lines_inside_the_import_section_is_eligible() -> None:
    assert cr.hand_reason(CONFLICTED) is None


def test_a_base_part_with_only_imports_is_eligible() -> None:
    text = CONFLICTED.replace("=======", "||||||| base\nimport acme.util.Alpha;\n=======")
    assert cr.hand_reason(text) is None


def test_a_block_holding_a_method_line_is_not_eligible() -> None:
    text = CONFLICTED.replace("import acme.util.Gamma;", "void f() {}")
    reason = cr.hand_reason(text)
    assert reason is not None
    assert "holds code" in reason


def test_a_block_holding_code_only_in_the_base_part_is_not_eligible() -> None:
    text = CONFLICTED.replace("=======", "||||||| base\nint x;\n=======")
    reason = cr.hand_reason(text)
    assert reason is not None
    assert "holds code" in reason


def test_a_block_below_the_first_type_declaration_is_not_eligible() -> None:
    text = (
        "package acme;\n\nimport acme.util.Alpha;\n\nclass Foo\n{\n"
        "<<<<<<< HEAD\nimport acme.util.Beta;\n=======\nimport acme.util.Gamma;\n"
        ">>>>>>> x\n}\n"
    )
    reason = cr.hand_reason(text)
    assert reason is not None
    assert "outside the import section" in reason


def test_one_ineligible_block_among_eligible_ones_makes_the_file_ineligible() -> None:
    text = CONFLICTED + "<<<<<<< HEAD\nint a;\n=======\nint b;\n>>>>>>> x\n"
    assert cr.hand_reason(text) is not None


def test_a_file_without_a_block_is_not_eligible() -> None:
    assert cr.hand_reason(FOO) is not None


def test_modify_delete_and_add_add_stage_sets_are_not_resolved(tmp_path: Path) -> None:
    for stages in ({1, 2}, {1, 3}, {2, 3}):
        assert (
            cr.try_resolve(
                tmp_path,
                ["src/main/java/acme/Foo.java"],
                {"src/main/java/acme/Foo.java": stages},
                {},
            )
            is None
        )
    assert cr.try_resolve(tmp_path, ["data.tsv"], {"data.tsv": {1, 2, 3}}, {}) is None


# ---------- resolution ----------


def test_resolution_takes_the_picks_import_section_and_gits_text_elsewhere() -> None:
    merged = CONFLICTED.replace("class Foo\n{\n}\n", "class Foo\n{\n\tint merged;\n}\n")
    theirs = (
        "package acme;\n\nimport acme.util.Alpha;\nimport acme.util.Gamma;\n\n"
        "class Foo\n{\n\tint theirs;\n}\n"
    )
    out = cr.resolve_import_conflict(merged, theirs)
    assert out == (
        "package acme;\n\nimport acme.util.Alpha;\nimport acme.util.Gamma;\n\n"
        "class Foo\n{\n\tint merged;\n}\n"
    )


def universe() -> cr.wi.Universe:
    return cr.wi.load_universe(MINI)


def test_a_main_file_is_recanonicalised_and_a_test_file_keeps_the_section() -> None:
    section = "package acme;\n\nimport acme.util.Alpha;\nimport acme.util.Beta;\n\n"
    body = "class X\n{\n\tAlpha a;\n\tBeta b;\n}\n"
    out = cr.canonical_texts(
        {MAIN_FOO: FOO},
        {
            "src/main/java/acme/X.java": section + body,
            "src/test/java/acme/XTest.java": section + body,
        },
        universe(),
    )
    assert out["src/main/java/acme/X.java"] == "package acme;\n\nimport acme.util.*;\n\n" + body
    assert out["src/test/java/acme/XTest.java"] == section + body


# ---------- the sequencer loop, on real repositories ----------


def build_import_conflict(repo: Path) -> tuple[list[str], str]:
    """Build the old chain and the wildcard base of the replay.

    Old chain on `old`: O1 (Bar body), O2 (Foo gains Gamma), O3 (Bar body);
    base for the replay on `new`: the wildcard commit.
    """
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    o1 = commit(
        repo, {MAIN_BAR: BAR.replace("v = 1", "v = 2")}, "Bar two", ("Bob", "bob@example.com")
    )
    o2 = commit(
        repo,
        {
            MAIN_FOO: FOO.replace(
                "import acme.util.Beta;\n", "import acme.util.Beta;\nimport acme.util.Gamma;\n"
            ).replace(
                "\tBeta b;\n",
                "\tBeta b;\n\tGamma g;\n" + "".join(f"\tint f{i} = {i};\n" for i in range(8)),
            )
        },
        "Foo gains Gamma",
    )
    o3 = commit(repo, {MAIN_BAR: BAR.replace("v = 1", "v = 3")}, "Bar three")
    g(repo, "checkout", "-q", "-b", "new", "base")
    w = commit(repo, {MAIN_FOO: FOO_WILD}, "refactor: use wildcard imports")
    return [o1, o2, o3], w


def test_the_cherry_pick_argv_has_the_replay_flags_and_no_trailer_flag(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    olds, _ = build_import_conflict(repo)
    seen = []
    real = cr.git_rc

    def spy(
        r: Path, *args: str, stdin: str | None = None, env: dict[str, str] | None = None
    ) -> tuple[int, str, str]:
        seen.append(args)
        return real(r, *args, stdin=stdin, env=env)

    monkeypatch.setattr(cr, "git_rc", spy)
    assert pick(repo, "base..old", tmp_path / "log.json") == 0
    (argv,) = [a for a in seen if a[0] == "cherry-pick" and "--continue" not in a]
    assert argv[:5] == (
        "cherry-pick",
        "-X",
        "ignore-space-at-eol",
        "--allow-empty",
        "--keep-redundant-commits",
    )
    assert "-x" not in argv
    assert list(argv[5:]) == olds


def test_an_import_section_conflict_is_resolved_and_logged(repo: Path, tmp_path: Path) -> None:
    olds, w = build_import_conflict(repo)
    log = tmp_path / "log.json"
    assert pick(repo, "base..old", log) == 0
    data = json.loads(log.read_text())
    assert data["status"] == "complete"
    assert data["onto"] == w
    assert [p["old"] for p in data["picks"]] == olds
    assert next(p["conflict"] for p in data["picks"]) is None
    conflict = data["picks"][1]["conflict"]
    assert conflict["class"] == "import-section"
    assert conflict["files"] == [MAIN_FOO]
    assert g(repo, "status", "--porcelain") == ""
    # the wildcard stays, Gamma is used, the body of the pick is there
    text = (repo / MAIN_FOO).read_text()
    assert "import acme.util.*;" in text
    assert "\tGamma g;" in text
    assert "Alpha;" not in text.split("class Foo")[0]
    assert g(repo, "rev-list", "--count", f"{w}..HEAD") == "3"


def test_replayed_commits_keep_author_date_and_message_and_get_no_trailer(
    repo: Path, tmp_path: Path
) -> None:
    _olds, _w = build_import_conflict(repo)
    log = tmp_path / "log.json"
    pick(repo, "base..old", log)
    for pk in json.loads(log.read_text())["picks"]:
        fmt = "%an <%ae>|%aI|%B"
        assert g(repo, "log", "-1", f"--format={fmt}", pk["new"]) == g(
            repo, "log", "-1", f"--format={fmt}", pk["old"]
        )
        assert "cherry picked from" not in g(repo, "log", "-1", "--format=%B", pk["new"])
        assert pk["new"] != pk["old"]
    assert (
        g(repo, "log", "-1", "--format=%an", json.loads(log.read_text())["picks"][0]["new"])
        == "Bob"
    )


def test_a_pick_that_becomes_empty_is_kept_as_an_empty_commit(repo: Path, tmp_path: Path) -> None:
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    o1 = commit(repo, {MAIN_BAR: BAR.replace("v = 1", "v = 2")}, "Bar two")
    g(repo, "checkout", "-q", "-b", "new", "base")
    commit(repo, {MAIN_BAR: BAR.replace("v = 1", "v = 2")}, "same change made first")
    log = tmp_path / "log.json"
    assert pick(repo, "base..old", log) == 0
    (pk,) = json.loads(log.read_text())["picks"]
    assert pk["old"] == o1
    assert pk["new"] != o1
    assert g(repo, "rev-parse", f"{pk['new']}^{{tree}}") == g(
        repo, "rev-parse", f"{pk['new']}~1^{{tree}}"
    )


def test_an_originally_empty_commit_is_replayed(repo: Path, tmp_path: Path) -> None:
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    commit(repo, {}, "marker", allow_empty=True)
    g(repo, "checkout", "-q", "-b", "new", "base")
    log = tmp_path / "log.json"
    assert pick(repo, "base..old", log) == 0
    (pk,) = json.loads(log.read_text())["picks"]
    assert g(repo, "log", "-1", "--format=%s", pk["new"]) == "marker"


def test_a_conflict_in_a_test_source_keeps_the_picks_section_verbatim(
    repo: Path, tmp_path: Path
) -> None:
    base_test = (
        "package acme;\n\nimport acme.util.Alpha;\nimport acme.util.Beta;\n\n"
        "class FooTest\n{\n\tAlpha a;\n\tBeta b;\n}\n"
    )
    commit(repo, {TEST_FOO: base_test}, "add test")
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    commit(
        repo,
        {
            TEST_FOO: base_test.replace(
                "import acme.util.Beta;\n", "import acme.util.Beta;\nimport acme.util.Gamma;\n"
            ).replace("\tBeta b;\n", "\tBeta b;\n\tGamma g;\n")
        },
        "test gains Gamma",
    )
    g(repo, "checkout", "-q", "-b", "new", "base")
    commit(
        repo,
        {TEST_FOO: base_test.replace("import acme.util.Beta;\n", "")},
        "cleanup drops the Beta import",
    )
    log = tmp_path / "log.json"
    assert pick(repo, "base..old", log) == 0
    text = (repo / TEST_FOO).read_text()
    assert "import acme.util.Alpha;\nimport acme.util.Beta;\nimport acme.util.Gamma;\n" in text
    (pk,) = json.loads(log.read_text())["picks"]
    assert pk["conflict"]["class"] == "import-section"


def test_a_body_conflict_stops_the_pick_logs_it_and_exits_3(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    o1 = commit(repo, {MAIN_BAR: BAR.replace("v = 1", "v = 2")}, "Bar two")
    g(repo, "checkout", "-q", "-b", "new", "base")
    commit(repo, {MAIN_BAR: BAR.replace("v = 1", "v = 7")}, "Bar seven")
    log = tmp_path / "log.json"
    assert pick(repo, "base..old", log) == 3
    assert f"hand resolution needed: {o1} {MAIN_BAR}" in capsys.readouterr().out
    data = json.loads(log.read_text())
    assert data["status"] == "stopped"
    assert data["stopped"] == {"old": o1, "files": [MAIN_BAR]}
    # the worktree is left in the middle of the pick
    assert g(repo, "rev-parse", "-q", "--verify", "CHERRY_PICK_HEAD") == o1


def test_a_resolution_the_rewriter_rejects_stops_the_pick_and_keeps_the_log(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # O1's import conflict resolves by itself; O2's import conflict does
    # too but the rewriter refuses its text block.  The pick must stop at O2
    # (exit 3, "stopped" log, O1's conflict kept), not die with a "running" log.
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    o1 = commit(
        repo,
        {
            MAIN_FOO: FOO.replace(
                "import acme.util.Beta;\n", "import acme.util.Beta;\nimport acme.util.Gamma;\n"
            ).replace("\tBeta b;\n", "\tBeta b;\n\tGamma g;\n")
        },
        "Foo gains Gamma",
    )
    o2 = commit(
        repo,
        {
            MAIN_FOO: FOO.replace(
                "import acme.util.Beta;\n",
                "import acme.util.Beta;\nimport acme.util.Gamma;\nimport acme.util.Number;\n",
            ).replace(
                "\tBeta b;\n",
                '\tBeta b;\n\tGamma g;\n\tNumber n;\n\tString s = """\n\t\ttext""";\n',
            )
        },
        "Foo gains a text block",
    )
    g(repo, "checkout", "-q", "-b", "new", "base")
    commit(repo, {MAIN_FOO: FOO_WILD}, "refactor: use wildcard imports")
    log = tmp_path / "log.json"
    assert pick(repo, "base..old", log) == 3
    captured = capsys.readouterr()
    assert f"hand resolution needed: {o2} {MAIN_FOO}" in captured.out
    assert "text blocks are not supported" in captured.err
    data = json.loads(log.read_text())
    assert data["status"] == "stopped"
    assert data["stopped"]["old"] == o2
    assert data["stopped"]["files"] == [MAIN_FOO]
    assert "text blocks are not supported" in data["stopped"]["reason"]
    assert data["conflicts"][o1]["class"] == "import-section"
    assert g(repo, "rev-parse", "-q", "--verify", "CHERRY_PICK_HEAD") == o2
    # the stop can be resumed through the tool once a person has resolved the file
    (repo / MAIN_FOO).write_text(FOO_WILD)
    g(repo, "add", MAIN_FOO)
    rc = cr.main(
        [
            "pick",
            "--worktree",
            str(repo),
            "--log",
            str(log),
            "--continue",
            "--verdict",
            "resolved by hand",
            "--universe",
            str(MINI),
        ]
    )
    assert rc == 0
    done = json.loads(log.read_text())
    assert done["status"] == "complete"
    assert [p["conflict"]["class"] for p in done["picks"]] == ["import-section", "hand"]


def test_continue_with_a_verdict_records_it_and_resumes(repo: Path, tmp_path: Path) -> None:
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    o1 = commit(repo, {MAIN_BAR: BAR.replace("v = 1", "v = 2")}, "Bar two")
    o2 = commit(repo, {MAIN_FOO: FOO + "// tail\n"}, "Foo tail")
    g(repo, "checkout", "-q", "-b", "new", "base")
    commit(repo, {MAIN_BAR: BAR.replace("v = 1", "v = 7")}, "Bar seven")
    log = tmp_path / "log.json"
    assert pick(repo, "base..old", log) == 3
    (repo / MAIN_BAR).write_text(BAR.replace("v = 1", "v = 9"))
    g(repo, "add", MAIN_BAR)
    rc = cr.main(
        [
            "pick",
            "--worktree",
            str(repo),
            "--log",
            str(log),
            "--continue",
            "--verdict",
            "kept 9 on purpose",
            "--universe",
            str(MINI),
        ]
    )
    assert rc == 0
    data = json.loads(log.read_text())
    assert data["status"] == "complete"
    assert [p["old"] for p in data["picks"]] == [o1, o2]
    assert data["picks"][0]["conflict"] == {
        "files": [MAIN_BAR],
        "class": "hand",
        "resolution": "kept 9 on purpose",
    }
    assert (repo / MAIN_BAR).read_text() == BAR.replace("v = 1", "v = 9")
    assert g(repo, "status", "--porcelain") == ""


def test_continue_refuses_while_paths_are_still_unmerged(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    commit(repo, {MAIN_BAR: BAR.replace("v = 1", "v = 2")}, "Bar two")
    g(repo, "checkout", "-q", "-b", "new", "base")
    commit(repo, {MAIN_BAR: BAR.replace("v = 1", "v = 7")}, "Bar seven")
    log = tmp_path / "log.json"
    pick(repo, "base..old", log)
    rc = cr.main(
        [
            "pick",
            "--worktree",
            str(repo),
            "--log",
            str(log),
            "--continue",
            "--verdict",
            "x",
            "--universe",
            str(MINI),
        ]
    )
    assert rc == 2
    assert "unmerged paths remain" in capsys.readouterr().err


def test_a_dirty_worktree_and_a_merge_in_the_range_exit_2(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    commit(repo, {MAIN_BAR: BAR.replace("v = 1", "v = 2")}, "Bar two")
    g(repo, "checkout", "-q", "-b", "side", "base")
    commit(repo, {MAIN_FOO: FOO + "// side\n"}, "side")
    g(repo, "checkout", "-q", "old")
    g(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    g(repo, "checkout", "-q", "-b", "new", "base")
    assert pick(repo, "base..old", tmp_path / "l.json") == 2
    assert "merge commits" in capsys.readouterr().err
    (repo / MAIN_BAR).write_text("dirty\n")
    assert pick(repo, "base..side", tmp_path / "l2.json") == 2
    assert "is not clean" in capsys.readouterr().err


# ---------- the one to one map ----------


def write_log(
    path: Path,
    pairs: Sequence[tuple[str, str, dict[str, Any] | None]],
    subjects: dict[str, str] | None = None,
) -> None:
    picks = [
        {"old": o, "new": n, "subject": (subjects or {}).get(o, "s"), "conflict": c}
        for o, n, c in pairs
    ]
    path.write_text(json.dumps({"range": "x", "onto": "y", "status": "complete", "picks": picks}))


def test_a_real_replay_maps_with_no_unexplained_pair(repo: Path, tmp_path: Path) -> None:
    _, w = build_import_conflict(repo)
    log = tmp_path / "log.json"
    pick(repo, "base..old", log)
    out = tmp_path / "map.json"
    rc = cr.main(
        [
            "map",
            "--repo",
            str(repo),
            "--log",
            str(log),
            "--old",
            "base..old",
            "--new",
            f"{w}..HEAD",
            "--out",
            str(out),
        ]
    )
    assert rc == 0
    doc = json.loads(out.read_text())
    assert [p["class"] for p in doc["pairs"]] == ["identical", "import-or-whitespace", "identical"]
    assert doc["pairs"][1]["conflict"] == "import-section"
    assert doc["counts"] == {"identical": 2, "import-or-whitespace": 1}
    assert doc["errors"] == []
    assert doc["range_diff_accepted"] == []


def two_chains(
    repo: Path,
    old_change: Mapping[str, str],
    new_change: Mapping[str, str],
    new_subject: str = "Bar two",
) -> tuple[str, str]:
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    o = commit(repo, old_change, "Bar two")
    g(repo, "checkout", "-q", "-b", "new", "base")
    n = commit(repo, new_change, new_subject)
    return o, n


def run_map(
    repo: Path,
    tmp_path: Path,
    pairs: Sequence[tuple[str, str, dict[str, Any] | None]],
    *extra: str,
    old: str = "base..old",
    new: str = "base..new",
    log_name: str = "log.json",
) -> tuple[int, dict[str, Any]]:
    log = tmp_path / log_name
    write_log(log, pairs)
    out = tmp_path / "map.json"
    rc = cr.main(
        [
            "map",
            "--repo",
            str(repo),
            "--log",
            str(log),
            "--old",
            old,
            "--new",
            new,
            "--out",
            str(out),
            *extra,
        ]
    )
    return rc, json.loads(out.read_text())


def test_equal_patch_ids_classify_identical(repo: Path, tmp_path: Path) -> None:
    change = {MAIN_BAR: BAR.replace("v = 1", "v = 2")}
    o, n = two_chains(repo, change, change)
    rc, doc = run_map(repo, tmp_path, [(o, n, None)])
    assert rc == 0
    assert doc["pairs"][0]["class"] == "identical"


def test_a_body_change_without_a_log_entry_is_unexplained_and_exits_1(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    o, n = two_chains(
        repo, {MAIN_BAR: BAR.replace("v = 1", "v = 2")}, {MAIN_BAR: BAR.replace("v = 1", "v = 3")}
    )
    rc, doc = run_map(repo, tmp_path, [(o, n, None)])
    assert rc == 1
    assert doc["pairs"][0]["class"] == "unexplained"
    assert "unexplained difference" in capsys.readouterr().out


def test_the_same_difference_with_a_logged_conflict_is_conflict_recorded(
    repo: Path, tmp_path: Path
) -> None:
    o, n = two_chains(
        repo, {MAIN_BAR: BAR.replace("v = 1", "v = 2")}, {MAIN_BAR: BAR.replace("v = 1", "v = 3")}
    )
    conflict = {"files": [MAIN_BAR], "class": "hand", "resolution": "chose 3"}
    rc, doc = run_map(repo, tmp_path, [(o, n, conflict)])
    assert rc == 0
    assert doc["pairs"][0]["class"] == "conflict-recorded"


def test_a_pair_differing_only_in_import_lines_and_whitespace_is_import_or_whitespace(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    o, n = two_chains(
        repo,
        {
            MAIN_FOO: FOO.replace(
                "import acme.util.Beta;\n", "import acme.util.Beta;\nimport acme.util.Gamma;\n"
            ).replace("\tBeta b;\n", "\tBeta b;\n\tGamma g;\n")
        },
        {MAIN_FOO: FOO_WILD.replace("\tBeta b;\n", "\tBeta b; \n\tGamma g;\n")},
    )
    fake_range_diff["text"] = f"1:  {o[:7]} ! 1:  {n[:7]} Bar two\n"
    rc, doc = run_map(repo, tmp_path, [(o, n, None)])
    assert rc == 0
    assert doc["pairs"][0]["class"] == "import-or-whitespace"


CFG = "src/main/java/acme/Cfg.java"


def cfg_text(lines: Sequence[str], *, dirty: bool) -> str:
    """Build a small interface file.

    `dirty` marks the blank line at index 3 with a tab (trailing whitespace
    that a cleanup commit would have removed).
    """
    body = "".join(
        (("\t" if dirty and i == 3 and not line else "") + line) + "\n"
        for i, line in enumerate(lines)
    )
    return "package acme;\n\npublic interface Cfg\n{\n" + body + "}\n"


CFG_LINES = ["\t@Item(", "\t}", "\t@Item(", "", "\t\tposition = 1,"]


def whitespace_apart_chains(
    repo: Path, old_lines: list[str], new_lines: list[str], new_last: str = "\t\tposition = 1,"
) -> tuple[tuple[str, str], tuple[str, str]]:
    """Build two chains whose parents differ in whitespace.

    The old chain adds Cfg.java with trailing whitespace then changes its
    lines 1..3; the new chain adds it cleaned, then makes its own change.
    """
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    ox = commit(repo, {CFG: cfg_text(CFG_LINES, dirty=True)}, "Add Cfg")
    o = commit(
        repo, {CFG: cfg_text(CFG_LINES[:1] + old_lines + CFG_LINES[4:], dirty=True)}, "Change Cfg"
    )
    g(repo, "checkout", "-q", "-b", "new", "base")
    clean = [*CFG_LINES[:4], new_last]
    nx = commit(repo, {CFG: cfg_text(clean, dirty=False)}, "Add Cfg")
    n = commit(repo, {CFG: cfg_text(clean[:1] + new_lines + clean[4:], dirty=False)}, "Change Cfg")
    return (ox, nx), (o, n)


def patches_of(repo: Path, shas: Sequence[str]) -> list[str]:
    return [
        cr.git(repo, "show", "--format=", "--no-color", "--no-renames", "-U0", sha) for sha in shas
    ]


def map_whitespace_apart(
    repo: Path,
    tmp_path: Path,
    fake_range_diff: dict[str, str],
    add: tuple[str, str],
    change: tuple[str, str],
) -> tuple[int, dict[str, Any]]:
    fake_range_diff["text"] = (
        f"1:  {add[0][:7]} = 1:  {add[1][:7]} Add Cfg\n"
        f"2:  {change[0][:7]} ! 2:  {change[1][:7]} Change Cfg\n"
    )
    return run_map(repo, tmp_path, [(add[0], add[1], None), (change[0], change[1], None)])


def test_hunks_aligned_differently_by_whitespace_apart_parents_still_map(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    add, change = whitespace_apart_chains(repo, [""], [""])
    diffs = patches_of(repo, change)
    # the scenario is real: the positional comparison cannot tell they agree
    assert cr.significant_changes(diffs[0]) != cr.significant_changes(diffs[1])
    assert cr.net_changes(diffs[0]) == cr.net_changes(diffs[1])
    rc, doc = map_whitespace_apart(repo, tmp_path, fake_range_diff, add, change)
    assert rc == 0, doc["errors"]
    assert doc["pairs"][1]["class"] == "import-or-whitespace"


def test_a_real_token_difference_is_still_unexplained_with_whitespace_apart_parents(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    add, change = whitespace_apart_chains(repo, [""], ["\t\thidden = true"])
    assert cr.net_changes(patches_of(repo, change)[0]) != cr.net_changes(
        patches_of(repo, change)[1]
    )
    rc, doc = map_whitespace_apart(repo, tmp_path, fake_range_diff, add, change)
    assert rc == 1
    assert doc["pairs"][1]["class"] == "unexplained"


def test_equal_net_change_but_a_tree_differing_in_a_kept_line_is_unexplained(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    # same net lines, hunks aligned differently, but the new tree differs from
    # the old one in a line neither patch touches
    add, change = whitespace_apart_chains(repo, [""], [""], new_last="\t\tposition = 9,")
    diffs = patches_of(repo, change)
    assert cr.significant_changes(diffs[0]) != cr.significant_changes(diffs[1])
    assert cr.net_changes(diffs[0]) == cr.net_changes(diffs[1])
    rc, doc = map_whitespace_apart(repo, tmp_path, fake_range_diff, add, change)
    assert rc == 1
    assert doc["pairs"][1]["class"] == "unexplained"


def test_the_same_lines_added_in_another_order_are_unexplained(repo: Path, tmp_path: Path) -> None:
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    o = commit(
        repo,
        {MAIN_BAR: BAR.replace("\tint v = 1;\n", "\tint v = 1;\n\tint w = 2;\n\tint z = 3;\n")},
        "Bar two",
    )
    g(repo, "checkout", "-q", "-b", "new", "base")
    n = commit(
        repo,
        {MAIN_BAR: BAR.replace("\tint v = 1;\n", "\tint v = 1;\n\tint z = 3;\n\tint w = 2;\n")},
        "Bar two",
    )
    diffs = patches_of(repo, (o, n))
    assert cr.net_changes(diffs[0]) == cr.net_changes(diffs[1])
    rc, doc = run_map(repo, tmp_path, [(o, n, None)])
    assert rc == 1
    assert doc["pairs"][0]["class"] == "unexplained"


def test_net_changes_ignores_imports_whitespace_and_balanced_lines() -> None:
    diff = (
        "diff --git a/x/A.java b/x/A.java\n@@ -1,2 +1,2 @@\n"
        "-import a.B;\n-  keep  ;\n+ keep ;\n+int  x;\n"
    )
    assert cr.net_changes(diff) == {"x/A.java": {"int x;": 1}}


@pytest.mark.usefixtures("capsys")
def test_a_missing_old_commit_in_the_log_exits_1(repo: Path, tmp_path: Path) -> None:
    change = {MAIN_BAR: BAR.replace("v = 1", "v = 2")}
    _o, _n = two_chains(repo, change, change)
    rc, doc = run_map(repo, tmp_path, [])
    assert rc == 1
    assert any("old commits differ" in e for e in doc["errors"])


def test_a_subject_mismatch_exits_1(repo: Path, tmp_path: Path) -> None:
    change = {MAIN_BAR: BAR.replace("v = 1", "v = 2")}
    o, n = two_chains(repo, change, change, new_subject="another subject")
    rc, doc = run_map(repo, tmp_path, [(o, n, None)])
    assert rc == 1
    assert any("subject differs" in e for e in doc["errors"])


def test_an_author_mismatch_exits_1(repo: Path, tmp_path: Path) -> None:
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    change = {MAIN_BAR: BAR.replace("v = 1", "v = 2")}
    o = commit(repo, change, "Bar two", ("Ann", "ann@example.com"))
    g(repo, "checkout", "-q", "-b", "new", "base")
    n = commit(repo, change, "Bar two", ("Zed", "zed@example.com"))
    rc, doc = run_map(repo, tmp_path, [(o, n, None)])
    assert rc == 1
    assert any("author differs" in e for e in doc["errors"])


def test_a_new_commit_missing_from_the_range_exits_1(repo: Path, tmp_path: Path) -> None:
    change = {MAIN_BAR: BAR.replace("v = 1", "v = 2")}
    o, n = two_chains(repo, change, change)
    extra = commit(repo, {MAIN_FOO: FOO + "// more\n"}, "an extra commit")
    rc, doc = run_map(repo, tmp_path, [(o, n, None)])
    assert rc == 1
    assert any("new commits plus the inserted" in e for e in doc["errors"])
    rc, doc = run_map(repo, tmp_path, [(o, n, None)], "--inserted", extra)
    assert rc == 0


def test_an_incomplete_log_is_unusable(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "log.json"
    log.write_text(json.dumps({"status": "stopped", "picks": []}))
    rc = cr.main(
        [
            "map",
            "--repo",
            str(repo),
            "--log",
            str(log),
            "--old",
            "HEAD..HEAD",
            "--new",
            "HEAD..HEAD",
            "--out",
            str(tmp_path / "m.json"),
        ]
    )
    assert rc == 2
    assert "not complete" in capsys.readouterr().err


# ---------- the range-diff row parser ----------

RD = """1:  1111111 = 1:  aaaaaaa Bar two
2:  2222222 ! 2:  bbbbbbb Foo gains Gamma
    @@ Metadata
     ## Metadata ##
    +    1: not a header row
3:  3333333 < -:  ------- Foo imports
-:  ------- > 3:  ccccccc Foo imports
"""


def test_parse_range_diff_reads_header_rows_only() -> None:
    assert cr.parse_range_diff(RD) == [
        ("=", "1111111", "aaaaaaa"),
        ("!", "2222222", "bbbbbbb"),
        ("<", "3333333", None),
        (">", None, "ccccccc"),
    ]


# ---------- the import-only pairing of range-diff rows ----------


def import_only_scene(
    repo: Path,
    old_change: Mapping[str, str],
    new_change: Mapping[str, str],
    earlier: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Build an original O and its replay N; return (O, N).

    O is the original (an import-only patch unless `old_change` says more); N
    is its replay on the wildcard line; both subjects are equal.  `earlier` is
    a commit of the new line before the wildcard commit (a compile fix).
    """
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    o = commit(repo, old_change, "Foo imports")
    g(repo, "checkout", "-q", "-b", "new", "base")
    if earlier is not None:
        commit(repo, earlier, "earlier change on the new line")
    commit(repo, {MAIN_FOO: FOO_WILD}, "refactor: use wildcard imports")
    n = commit(repo, new_change, "Foo imports", allow_empty=not new_change)
    return o, n


GAMMA_IMPORT = {
    MAIN_FOO: FOO.replace(
        "import acme.util.Beta;\n", "import acme.util.Beta;\nimport acme.util.Gamma;\n"
    )
}


@pytest.fixture
def fake_range_diff(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Script `git range-diff`; every other git call is the real one."""
    box = {"text": ""}
    real = cr.git

    def fake(
        r: Path, *args: str, stdin: str | None = None, env: dict[str, str] | None = None
    ) -> str:
        if args and args[0] == "range-diff":
            return box["text"]
        return real(r, *args, stdin=stdin, env=env)

    monkeypatch.setattr(cr, "git", fake)
    return box


def rows(o: str, n: str) -> str:
    return f"1:  {o[:7]} < -:  ------- Foo imports\n-:  ------- > 1:  {n[:7]} Foo imports\n"


def map_pair(
    repo: Path, tmp_path: Path, o: str, n: str, *extra: str, joined_new: str | None = None
) -> tuple[int, dict[str, Any]]:
    log = tmp_path / "log.json"
    write_log(log, [(o, joined_new or n, None)], {o: "Foo imports"})
    out = tmp_path / "map.json"
    new_range = f"{n}~1..{n}"
    rc = cr.main(
        [
            "map",
            "--repo",
            str(repo),
            "--log",
            str(log),
            "--old",
            f"{o}~1..{o}",
            "--new",
            new_range,
            "--out",
            str(out),
            *extra,
        ]
    )
    return rc, json.loads(out.read_text())


def test_range_diff_import_only_pair_accepted(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    o, n = import_only_scene(repo, GAMMA_IMPORT, {})
    fake_range_diff["text"] = rows(o, n)
    rc, doc = map_pair(repo, tmp_path, o, n)
    assert rc == 0, doc["errors"]
    assert doc["range_diff_accepted"] == [
        {"old": o, "new": n, "old_patch": "imports-or-whitespace", "tree": "equal-outside-imports"}
    ]
    assert doc["range_diff"]["<"] == 1
    assert doc["range_diff"][">"] == 1


def test_range_diff_import_only_pair_accepted_with_a_fix_patch(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    o, n = import_only_scene(
        repo, GAMMA_IMPORT, {}, earlier={MAIN_BAR: BAR.replace("v = 1", "v = 4")}
    )
    fix = tmp_path / "fix.patch"
    fix.write_text(
        "--- a/src/main/java/acme/Bar.java\n+++ b/src/main/java/acme/Bar.java\n"
        "@@ -3,4 +3,4 @@\n class Bar\n {\n-\tint v = 1;\n+\tint v = 4;\n }\n"
    )
    fake_range_diff["text"] = rows(o, n)
    rc, doc = map_pair(repo, tmp_path, o, n, "--fix-patch", str(fix))
    assert rc == 0, doc["errors"]
    assert len(doc["range_diff_accepted"]) == 1


def test_range_diff_import_only_pair_rejected_when_the_old_patch_changes_a_non_import_line(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    old_change = {MAIN_FOO: GAMMA_IMPORT[MAIN_FOO].replace("\tBeta b;\n", "\tBeta b;\n\tint x;\n")}
    o, n = import_only_scene(
        repo, old_change, {MAIN_FOO: FOO_WILD.replace("\tBeta b;\n", "\tBeta b;\n\tint x;\n")}
    )
    fake_range_diff["text"] = rows(o, n)
    rc, doc = map_pair(repo, tmp_path, o, n)
    assert rc == 1
    assert doc["range_diff_accepted"] == []
    assert any("not an accepted import-only pairing" in e for e in doc["errors"])


def test_range_diff_import_only_pair_rejected_when_the_old_patch_touches_a_non_java_file(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    o, n = import_only_scene(repo, {**GAMMA_IMPORT, "data.tsv": "a\tb\n"}, {"data.tsv": "a\tb\n"})
    fake_range_diff["text"] = rows(o, n)
    rc, doc = map_pair(repo, tmp_path, o, n)
    assert rc == 1
    assert doc["range_diff_accepted"] == []


def test_range_diff_import_only_pair_rejected_when_the_new_tree_differs_in_a_non_import_line(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    o, n = import_only_scene(
        repo, GAMMA_IMPORT, {}, earlier={MAIN_BAR: BAR.replace("v = 1", "v = 4")}
    )
    fake_range_diff["text"] = rows(o, n)
    rc, doc = map_pair(repo, tmp_path, o, n)
    assert rc == 1
    assert doc["range_diff_accepted"] == []
    assert doc["pairs"][0]["class"] == "import-or-whitespace"


def test_range_diff_import_only_pair_rejected_when_the_log_joins_another_sha(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    o, n = import_only_scene(repo, GAMMA_IMPORT, {})
    other = commit(repo, {MAIN_FOO: FOO_WILD + "// other\n"}, "Foo imports")
    fake_range_diff["text"] = rows(o, n)
    log = tmp_path / "log.json"
    write_log(log, [(o, other, None)], {o: "Foo imports"})
    out = tmp_path / "map.json"
    rc = cr.main(
        [
            "map",
            "--repo",
            str(repo),
            "--log",
            str(log),
            "--old",
            f"{o}~1..{o}",
            "--new",
            f"{n}~1..{n}",
            "--out",
            str(out),
        ]
    )
    doc = json.loads(out.read_text())
    assert rc == 1
    assert doc["range_diff_accepted"] == []


def test_range_diff_import_only_pair_rejected_when_the_fix_patch_does_not_apply(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    o, n = import_only_scene(repo, GAMMA_IMPORT, {})
    fix = tmp_path / "fix.patch"
    fix.write_text(
        "--- a/src/main/java/acme/Bar.java\n+++ b/src/main/java/acme/Bar.java\n"
        "@@ -3,4 +3,4 @@\n class Bar\n {\n-\tint absent = 1;\n+\tint v = 4;\n }\n"
    )
    fake_range_diff["text"] = rows(o, n)
    rc, doc = map_pair(repo, tmp_path, o, n, "--fix-patch", str(fix))
    assert rc == 1
    assert doc["range_diff_accepted"] == []


def test_an_only_new_row_beyond_the_inserted_commits_exits_1(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    o, n = import_only_scene(repo, GAMMA_IMPORT, {})
    fake_range_diff["text"] = (
        f"1:  {o[:7]} = 1:  {n[:7]} Foo imports\n-:  ------- > 2:  {'f' * 7} surplus\n"
    )
    rc, doc = map_pair(repo, tmp_path, o, n)
    assert rc == 1
    assert any("only-new rows" in e for e in doc["errors"])
    fake_range_diff["text"] = (
        f"1:  {o[:7]} = 1:  {n[:7]} Foo imports\n-:  ------- > 2:  {n[:7]} surplus\n"
    )
    rc, doc = map_pair(repo, tmp_path, o, n, "--inserted", n)
    assert rc == 1  # the inserted commit is also a logged replay: set mismatch


def test_an_inserted_commit_accounts_for_its_only_new_row(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    change = {MAIN_BAR: BAR.replace("v = 1", "v = 2")}
    o, n = two_chains(repo, change, change)
    ins = commit(repo, {MAIN_FOO: FOO + "// more\n"}, "inserted")
    fake_range_diff["text"] = (
        f"1:  {o[:7]} = 1:  {n[:7]} Bar two\n-:  ------- > 2:  {ins[:7]} inserted\n"
    )
    rc, doc = run_map(repo, tmp_path, [(o, n, None)], "--inserted", ins)
    assert rc == 0, doc["errors"]


# ---------- patched-tree ----------


def test_patched_tree_prints_the_tree_and_exits_2_when_the_patch_does_not_apply(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / MAIN_BAR).write_text(BAR.replace("v = 1", "v = 5"))
    patch = tmp_path / "p.patch"
    patch.write_text(
        subprocess.run(
            ["git", "-C", str(repo), "diff"], capture_output=True, text=True, check=False
        ).stdout
    )
    g(repo, "checkout", "-q", "--", MAIN_BAR)
    head = g(repo, "rev-parse", "HEAD")
    assert (
        cr.main(["patched-tree", "--repo", str(repo), "--treeish", head, "--patch", str(patch)])
        == 0
    )
    sha = capsys.readouterr().out.strip()
    assert g(repo, "cat-file", "-p", f"{sha}:{MAIN_BAR}") == BAR.replace("v = 1", "v = 5").strip()
    bad = tmp_path / "bad.patch"
    bad.write_text("--- a/x\n+++ b/x\n@@ -1 +1 @@\n-no\n+yes\n")
    assert (
        cr.main(["patched-tree", "--repo", str(repo), "--treeish", head, "--patch", str(bad)]) == 2
    )


# ---------- the per-tag gate ----------

CPS_BASE = (
    "package shortestpath.requirement;\n\npublic final class ClientPlayerStateSource\n"
    "{\n\tint COL_QUESTPOINTS = 1;\n}\n"
)
CPS_FIXED = CPS_BASE.replace("COL_QUESTPOINTS", "COL_QUESTPOINTS_OVERRIDE")
CPS = cr.FIX_FILE
GATE_FOO_BASE = (
    "package acme;\n\nimport acme.util.Alpha;\nimport acme.util.Beta;\n"
    "import acme.util.Gamma;\n\nclass Foo\n{\n\tAlpha a; \n\tBeta b;\n}\n"
)
GATE_FOO_CLEAN = GATE_FOO_BASE.replace("import acme.util.Gamma;\n", "").replace("a; \n", "a;\n")
GATE_FOO_WILD = GATE_FOO_CLEAN.replace(
    "import acme.util.Alpha;\nimport acme.util.Beta;\n", "import acme.util.*;\n"
)
RSBFOX = ("rsbfox", "aaron.crts@gmail.com")
CLEANUP_SUBJECT = "style: remove unused imports and trailing whitespace"
WILDCARD_SUBJECT = "refactor: use wildcard imports where a file imports two or more types"
MARKER_SUBJECT = "Attributed source reductions for v1.22.2"
MAINTAINER = ("Mae", "mae@example.com")


class Scene:
    """The commits and paths of one rebuilt-tag scene, set by `gate_scene`."""

    repo: Path
    prev: str
    old_pick: str
    old: str
    fix: str
    fix_patch: Path
    cleanup: str
    wildcard: str
    foreign: str
    new: str
    inserted: list[str]
    classpath: Path
    tags_before: Path
    out: Path
    worktree: Path


def gate_scene(
    tmp_path: Path,
    fix_author: tuple[str, str] = RSBFOX,
    fix_message: str = "fix shortest path (#929)",
    cleanup_files: Mapping[str, str] | None = None,
    wildcard_files: Mapping[str, str] | None = None,
    cleanup_message: str = CLEANUP_SUBJECT,
    *,
    foreign: bool = False,
    marker_author: tuple[str, str] = MAINTAINER,
    old_pick: bool = False,
    base_files: Mapping[str, str] | None = None,
) -> Scene:
    """Build a tiny rebuilt .2 scene.

    P -> OLD(marker) on the old line; P -> FIX -> CLEANUP -> WILDCARD -> MARKER
    on the new line.
    """
    s = Scene()
    tmp_path.mkdir(parents=True, exist_ok=True)
    r = s.repo = tmp_path / "gate-repo"
    r.mkdir()
    g(r, "init", "-q", "-b", "main")
    s.prev = commit(
        r,
        {
            CPS: CPS_BASE,
            "src/main/java/acme/Foo.java": GATE_FOO_BASE,
            "build.gradle": "plugins {}\n",
            ".gitignore": "build/\n",
            **(base_files or {}),
        },
        "previous",
    )
    g(r, "checkout", "-q", "-b", "old")
    if old_pick:
        s.old_pick = commit(
            r, {"src/main/java/acme/Other.java": "package acme;\nclass Other {}\n"}, "an old pick"
        )
    s.old = commit(r, {}, MARKER_SUBJECT, MAINTAINER, allow_empty=True)
    g(r, "checkout", "-q", "-b", "new", s.prev)
    s.fix = commit(r, {CPS: CPS_FIXED}, fix_message, fix_author)
    s.fix_patch = tmp_path / "fix.patch"
    s.fix_patch.write_text(
        subprocess.run(
            ["git", "-C", str(r), "show", "--format=", s.fix],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    s.cleanup = commit(
        r, cleanup_files or {"src/main/java/acme/Foo.java": GATE_FOO_CLEAN}, cleanup_message
    )
    s.wildcard = commit(
        r, wildcard_files or {"src/main/java/acme/Foo.java": GATE_FOO_WILD}, WILDCARD_SUBJECT
    )
    if foreign:
        s.foreign = commit(
            r,
            {"src/main/java/acme/Other.java": "package acme;\nclass Other {}\n"},
            "an unrelated commit",
        )
    s.new = commit(r, {}, MARKER_SUBJECT, marker_author, allow_empty=True)
    s.inserted = [s.fix, s.cleanup, s.wildcard]
    s.classpath = tmp_path / "cp.txt"
    s.classpath.write_text("/m2/lombok-1.18.30.jar\n")
    s.tags_before = tmp_path / "tags-before.txt"
    s.tags_before.write_text("aaa\trefs/tags/v1.22.2\nbbb\trefs/tags/v1.22.3\n")
    s.out = tmp_path / "gate-out"
    s.worktree = tmp_path / "gate-wt"
    g(r, "worktree", "add", "-q", "--detach", str(s.worktree), s.new)
    return s


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Box:
    """Fake the slow and the remote seams; each can be tuned through the box."""
    box: Box = {
        "gradle_rc": 0,
        "tests": 12,
        "deps": "+--- net.runelite:client:latest.release -> 1.13.6\n",
        "bytecode_rc": 0,
        "totals": None,
        "remote": "aaa\trefs/tags/v1.22.2\nbbb\trefs/tags/v1.22.3\n",
        "rebuild_branches": "",
        "remote_rc": 0,
        "calls": [],
    }

    def gradle(worktree: PathArg, *tasks: str) -> tuple[str, int]:
        box["calls"].append(tasks)
        if tasks[0] == "dependencies":
            return str(box["deps"]), 0
        d = Path(worktree) / "build/test-results/test"
        d.mkdir(parents=True, exist_ok=True)
        (d / "TEST-a.xml").write_text(f'<testsuite name="a" tests="{box["tests"]}"/>')
        return "BUILD", int(box["gradle_rc"])

    def tokens(_repo: PathArg, refs: Sequence[str]) -> tuple[str, int]:
        # the first ref is OLD (largest), the last NEW (smallest)
        totals = box["totals"] or {ref: 1000 - 10 * i for i, ref in enumerate(refs)}
        out = "".join(f"# ref {ref}\n\nTOTAL\t{totals[ref]} tokens\t3 files\n" for ref in refs)
        return out, 0

    def bytecode(
        _repo: PathArg, _base: str, _head: str, _classpath: PathArg, _work: PathArg
    ) -> tuple[int, str]:
        return int(box["bytecode_rc"]), (
            "identical" if box["bytecode_rc"] == 0 else "class files differ"
        )

    def remote(_repo: PathArg, _name: str, *patterns: str) -> tuple[int, str, str]:
        if box["remote_rc"]:
            return int(box["remote_rc"]), "", "network down"
        if "--heads" in patterns:
            return 0, str(box["rebuild_branches"]), ""
        return 0, str(box["remote"]), ""

    monkeypatch.setattr(cr, "gradle_run", gradle)
    monkeypatch.setattr(cr, "measure_tokens", tokens)
    monkeypatch.setattr(cr, "bytecode_identity", bytecode)
    monkeypatch.setattr(cr, "ls_remote", remote)
    monkeypatch.setattr(cr, "UNIVERSE", MINI)
    return box


def ctx_of(s: Scene, **over: object) -> cr.Ctx:
    args: dict[str, Any] = {
        "repo": s.repo,
        "worktree": s.worktree,
        "tag": "v1.22.2",
        "old": s.old,
        "new": s.new,
        "prev_old": s.prev,
        "prev_new": s.prev,
        "inserted": s.inserted,
        "fix_patch": s.fix_patch,
        "classpath_file": s.classpath,
        "tags_before": s.tags_before,
        "out": s.out,
        "logs": [],
    }
    args.update(over)
    return cr.Ctx(**args)


def gate_argv(s: Scene, *extra: str) -> list[str]:
    return [
        "gate",
        "--repo",
        str(s.repo),
        "--worktree",
        str(s.worktree),
        "--tag",
        "v1.22.2",
        "--old",
        s.old,
        "--new",
        s.new,
        "--prev-old",
        s.prev,
        "--prev-new",
        s.prev,
        "--inserted",
        ",".join(s.inserted),
        "--fix-patch",
        str(s.fix_patch),
        "--classpath-file",
        str(s.classpath),
        "--tags-before",
        str(s.tags_before),
        "--out",
        str(s.out),
        *extra,
    ]


@pytest.mark.usefixtures("seams")
def test_gate_passes_all_eight_gates_and_writes_gate_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    s = gate_scene(tmp_path)
    assert cr.main(gate_argv(s)) == 0
    doc = json.loads((s.out / "gate.json").read_text())
    assert list(doc["gates"]) == ["G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8"]
    assert all(v["pass"] for v in doc["gates"].values()), doc["gates"]
    assert doc["tag"] == "v1.22.2"
    assert doc["old"] == s.old
    assert doc["new"] == s.new
    assert doc["inserted"] == s.inserted
    assert doc["pass"] is True
    g1 = doc["gates"]["G1"]["detail"]
    assert g1["tests"] == 12
    assert g1["runelite_client"] == "1.13.6"
    assert "all gates pass" in capsys.readouterr().out


def test_the_gradle_seam_gets_an_absolute_worktree_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    monkeypatch.setattr(
        cr,
        "run",
        lambda argv, **_kw: calls.append(argv) or subprocess.CompletedProcess(argv, 0, b"", b""),
    )
    monkeypatch.chdir(tmp_path)
    cr.gradle_run(Path("some-wt"), "test")
    argv = calls[0]
    assert Path(argv[argv.index("-p") + 1]) == (tmp_path / "some-wt").resolve()
    assert argv[argv.index("-p") + 2 :] == ["test"]


def test_a_missing_executable_is_unusable_input_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_such_binary(argv: Sequence[str], **_kw: object) -> NoReturn:
        raise FileNotFoundError(2, "No such file or directory", argv[0])

    monkeypatch.setattr(cr.subprocess, "run", no_such_binary)
    with pytest.raises(cr.UnusableInput, match="cannot run git"):
        cr.git(".", "status")


@pytest.mark.usefixtures("seams")
def test_a_gate_that_crashes_is_recorded_and_the_other_gates_and_gate_json_survive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # an unexpected exception used to abort the run before gate.json
    s = gate_scene(tmp_path)

    def crash(_ctx: cr.Ctx) -> NoReturn:
        raise IndexError("malformed TOTAL line")

    def argparse_exit(_ctx: cr.Ctx) -> NoReturn:
        raise SystemExit(2)

    monkeypatch.setitem(cr.GATES, "G6", crash)
    monkeypatch.setitem(cr.GATES, "G3", argparse_exit)
    assert cr.main(gate_argv(s)) == 1
    doc = json.loads((s.out / "gate.json").read_text())
    assert list(doc["gates"]) == ["G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8"]
    assert doc["gates"]["G6"] == {
        "pass": False,
        "detail": {"error": "IndexError: malformed TOTAL line"},
    }
    assert doc["gates"]["G3"]["pass"] is False
    assert "SystemExit" in doc["gates"]["G3"]["detail"]["error"]
    assert doc["gates"]["G4"]["pass"] is True
    assert doc["pass"] is False
    assert "failed G3, G6" in capsys.readouterr().out


@pytest.mark.usefixtures("seams")
def test_gate_takes_the_fix_author_fix_file_and_release_tags_as_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # another chain no longer needs a code edit
    s = gate_scene(tmp_path, fix_author=("Zed", "zed@example.com"))
    ok, detail = cr.gate_g2(ctx_of(s))
    assert not ok
    assert any("not rsbfox" in p for p in detail["problems"])
    ok, detail = cr.gate_g2(ctx_of(s, fix_author="Zed <zed@example.com>"))
    assert ok, detail
    ok, detail = cr.gate_g2(
        ctx_of(s, fix_author="Zed <zed@example.com>", fix_file="src/main/java/acme/Elsewhere.java")
    )
    assert ok
    assert "fix_commits" not in detail

    asked = []
    remote = cr.ls_remote
    monkeypatch.setattr(
        cr, "ls_remote", lambda repo, name, *pat: asked.append(pat) or remote(repo, name, *pat)
    )
    assert (
        cr.main(
            gate_argv(s, "--fix-author", "Zed <zed@example.com>", "--release-tags", "v9.0.1,v9.0.2")
        )
        == 0
    )
    assert ("refs/tags/v9.0.1", "refs/tags/v9.0.2") in asked
    assert cr.main(gate_argv(s)) == 1  # the default author is still rsbfox


def test_gate_g1_runs_the_four_tasks_without_the_daemon(tmp_path: Path, seams: Box) -> None:
    s = gate_scene(tmp_path)
    cr.main(gate_argv(s))
    assert ("compileTestJava", "test", "checkstyleMain", "checkstyleTest") in seams["calls"]


def test_a_failing_gate_makes_the_command_exit_1_but_the_others_still_run(
    tmp_path: Path, seams: Box
) -> None:
    seams["remote"] = "ccc\trefs/tags/v1.22.2\nbbb\trefs/tags/v1.22.3\n"
    s = gate_scene(tmp_path)
    assert cr.main(gate_argv(s)) == 1
    doc = json.loads((s.out / "gate.json").read_text())
    assert [k for k, v in doc["gates"].items() if not v["pass"]] == ["G8"]
    assert doc["pass"] is False


@pytest.mark.usefixtures("seams")
def test_a_dirty_worktree_or_one_not_at_new_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    s = gate_scene(tmp_path)
    (s.worktree / "src/main/java/acme/Foo.java").write_text("dirty\n")
    assert cr.main(gate_argv(s)) == 2
    assert "is not clean" in capsys.readouterr().err
    g(s.worktree, "checkout", "-q", "--", ".")
    g(s.worktree, "checkout", "-q", "--detach", s.fix)
    assert cr.main(gate_argv(s)) == 2
    assert "is not at" in capsys.readouterr().err
    assert not (s.out / "gate.json").exists()


@pytest.mark.usefixtures("seams")
def test_a_missing_input_file_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    s = gate_scene(tmp_path)
    s.fix_patch.unlink()
    assert cr.main(gate_argv(s)) == 2
    assert "fix patch" in capsys.readouterr().err


# ---- G1


def test_g1_fails_on_a_red_build_and_on_zero_tests(tmp_path: Path, seams: Box) -> None:
    s = gate_scene(tmp_path)
    seams["gradle_rc"] = 1
    ok, detail = cr.gate_g1(ctx_of(s))
    assert not ok
    assert detail["gradle_exit"] == 1
    seams["gradle_rc"], seams["tests"] = 0, 0
    ok, detail = cr.gate_g1(ctx_of(s))
    assert not ok
    assert detail["tests"] == 0


def test_g1_records_the_unpinned_client_version_it_resolved(tmp_path: Path, seams: Box) -> None:
    s = gate_scene(tmp_path)
    seams["deps"] = "+--- net.runelite:client:1.13.7\n"
    assert cr.gate_g1(ctx_of(s))[1]["runelite_client"] == "1.13.7"
    ok, detail = cr.gate_g1(ctx_of(s))
    assert ok  # recorded, not asserted: the plugin's build resolves latest.release
    seams["deps"] = "nothing useful\n"
    ok, detail = cr.gate_g1(ctx_of(s))
    assert detail["runelite_client"] == "unresolved"


def test_g1_fails_when_the_client_version_cannot_be_read(tmp_path: Path, seams: Box) -> None:
    # an unattributable run must not pass
    s = gate_scene(tmp_path)
    seams["deps"] = "nothing useful\n"
    ok, detail = cr.gate_g1(ctx_of(s))
    assert not ok
    assert "could not be read" in detail["problem"]
    assert detail["gradle_exit"] == 0
    assert detail["tests"] > 0


def test_the_init_script_pin_matches_the_rewriters_pin() -> None:
    # the pin lives in two places; they must not drift apart
    text = (ROOT / "scripts" / "data" / "runelite-1.13.6-classpath.init.gradle").read_text()
    (pin,) = re.findall(r"def pinnedRuneLite = '([^']+)'", text)
    assert pin == cr.wi.PINNED_RUNELITE
    assert pin in "runelite-1.13.6-classpath.init.gradle"


# ---- G2


@pytest.mark.usefixtures("seams")
def test_g2_passes_on_the_expected_shape(tmp_path: Path) -> None:
    s = gate_scene(tmp_path)
    ok, detail = cr.gate_g2(ctx_of(s))
    assert ok, detail
    assert detail["fix_commits"] == [s.fix]


def _break_fix_patch(s: Scene) -> None:
    s.fix_patch.write_text(s.fix_patch.read_text().replace("COL_QUESTPOINTS_OVERRIDE", "OTHER"))


# Each case builds a scene that breaks one rule of the gate, optionally edits
# it afterwards, and names the problems the gate must report.  The ids are
# the former test names without the g2_flags prefix.
G2_FLAG_CASES = [
    pytest.param(
        {"cleanup_message": CLEANUP_SUBJECT + "\n\nCo-Authored-By: Someone <s@x>"},
        None,
        lambda _s: ["attribution trailer"],
        id="an_attribution_trailer_in_an_inserted_commit",
    ),
    pytest.param(
        {"cleanup_message": CLEANUP_SUBJECT + "\n\nDone for D" + "-12."},
        None,
        lambda _s: ["planning label"],
        id="an_internal_planning_label",
    ),
    pytest.param(
        {"fix_author": ("Ann", "ann@example.com")},
        None,
        lambda _s: ["authored by Ann"],
        id="a_compile_fix_with_another_author",
    ),
    pytest.param(
        {},
        _break_fix_patch,
        lambda _s: ["differs from the fix patch"],
        id="a_compile_fix_that_differs_from_the_fix_patch",
    ),
    pytest.param(
        {"foreign": True},
        None,
        lambda s: [s.foreign],
        id="a_commit_that_is_neither_picked_nor_inserted",
    ),
    pytest.param(
        {"marker_author": ("Zed", "zed@example.com")},
        None,
        lambda s: [s.new],
        id="a_tip_that_is_not_an_empty_remark_of_the_old_marker",
    ),
    pytest.param(
        {
            "cleanup_files": {
                "src/main/java/acme/Foo.java": GATE_FOO_CLEAN,
                "build.gradle": "plugins { id 'x' }\n",
                "data.tsv": "a\n",
            }
        },
        None,
        lambda _s: ["build files differ", "non-java files differ"],
        id="a_change_to_a_gradle_file_and_to_a_non_java_file",
    ),
]


@pytest.mark.parametrize(("scene_args", "mutate", "expected"), G2_FLAG_CASES)
@pytest.mark.usefixtures("seams")
def test_g2_flags(
    tmp_path: Path,
    scene_args: dict[str, Any],
    mutate: Callable[[Scene], None] | None,
    expected: Callable[[Scene], list[str]],
) -> None:
    s = gate_scene(tmp_path, **scene_args)
    if mutate:
        mutate(s)
    ok, detail = cr.gate_g2(ctx_of(s))
    assert not ok
    for needle in expected(s):
        assert any(needle in p for p in detail["problems"]), needle


@pytest.mark.usefixtures("seams")
def test_g2_accepts_logged_picks_between_the_previous_tip_and_the_new_one(tmp_path: Path) -> None:
    s = gate_scene(tmp_path)
    log = tmp_path / "picks.json"
    write_log(log, [(s.old, s.new, None)])
    ok, detail = cr.gate_g2(ctx_of(s, logs=[str(log)], inserted=s.inserted))
    assert ok, detail


# ---- G3, G4, G5


@pytest.mark.usefixtures("seams")
def test_g3_passes_a_cleanup_that_only_removes_imports_and_whitespace(tmp_path: Path) -> None:
    s = gate_scene(tmp_path)
    ok, detail = cr.gate_g3(ctx_of(s))
    assert ok
    assert detail["files"] == 1


@pytest.mark.usefixtures("seams")
def test_g3_fails_a_cleanup_that_adds_an_import_or_changes_code(tmp_path: Path) -> None:
    s = gate_scene(
        tmp_path,
        cleanup_files={
            "src/main/java/acme/Foo.java": GATE_FOO_CLEAN.replace(
                "import acme.util.Beta;\n", "import acme.util.Beta;\nimport java.io.File;\n"
            )
        },
    )
    ok, detail = cr.gate_g3(ctx_of(s))
    assert not ok
    assert any("adds an import" in o for o in detail["offences"])
    s2 = gate_scene(
        tmp_path / "second",
        cleanup_files={"src/main/java/acme/Foo.java": GATE_FOO_CLEAN.replace("Beta b;", "Beta c;")},
    )
    ok, detail = cr.gate_g3(ctx_of(s2))
    assert not ok


@pytest.mark.usefixtures("seams")
def test_g3_needs_exactly_one_style_commit(tmp_path: Path) -> None:
    s = gate_scene(tmp_path, cleanup_message="chore: tidy")
    ok, detail = cr.gate_g3(ctx_of(s))
    assert not ok
    assert "expected one" in detail["error"]


@pytest.mark.usefixtures("seams")
def test_g4_passes_when_the_wildcard_commit_is_the_rewriters_output(tmp_path: Path) -> None:
    s = gate_scene(tmp_path)
    ok, detail = cr.gate_g4(ctx_of(s))
    assert ok, detail
    assert detail["check_exit"] == 0
    assert detail["bytecode_exit"] == 0


@pytest.mark.usefixtures("seams")
def test_g4_fails_when_the_wildcard_commit_differs_from_the_rewriters_output(
    tmp_path: Path,
) -> None:
    s = gate_scene(
        tmp_path,
        wildcard_files={
            "src/main/java/acme/Foo.java": GATE_FOO_WILD.replace(
                "import acme.util.*;\n", "import acme.util.*;\n\n"
            )
        },
    )
    ok, detail = cr.gate_g4(ctx_of(s))
    assert not ok
    assert any("not the rewriter's output" in p for p in detail["problems"])


@pytest.mark.usefixtures("seams")
def test_g4_fails_when_the_wildcard_commit_also_touches_a_test_source_or_a_resource(
    tmp_path: Path,
) -> None:
    # only src/main/java was compared; a stray src/test edit passed G4
    s = gate_scene(
        tmp_path,
        wildcard_files={
            "src/main/java/acme/Foo.java": GATE_FOO_WILD,
            TEST_FOO: "package acme;\n\nimport acme.util.*;\n\nclass FooTest {}\n",
            "src/main/resources/data.tsv": "x\n",
        },
    )
    ok, detail = cr.gate_g4(ctx_of(s))
    assert not ok
    assert detail["files_outside_src_main"] == ["src/main/resources/data.tsv", TEST_FOO]
    assert any("outside src/main/java" in p and TEST_FOO in p for p in detail["problems"])


@pytest.mark.usefixtures("seams")
def test_g4_records_no_stray_file_for_a_wildcard_commit_inside_src_main_java(
    tmp_path: Path,
) -> None:
    s = gate_scene(tmp_path)
    ok, detail = cr.gate_g4(ctx_of(s))
    assert ok
    assert detail["files_outside_src_main"] == []


@pytest.mark.usefixtures("seams")
def test_g4_fails_when_new_is_not_canonical(tmp_path: Path) -> None:
    s = gate_scene(
        tmp_path, wildcard_files={"src/main/java/acme/Foo.java": GATE_FOO_CLEAN + "// note\n"}
    )
    ok, detail = cr.gate_g4(ctx_of(s))
    assert not ok
    assert detail["check_exit"] == 1


def test_g4_fails_when_the_bytecode_differs(tmp_path: Path, seams: Box) -> None:
    s = gate_scene(tmp_path)
    seams["bytecode_rc"] = 1
    ok, detail = cr.gate_g4(ctx_of(s))
    assert not ok
    assert detail["bytecode_exit"] == 1


@pytest.mark.usefixtures("seams")
def test_g5_passes_for_old_plus_the_fix_against_new(tmp_path: Path) -> None:
    s = gate_scene(tmp_path)
    ok, detail = cr.gate_g5(ctx_of(s))
    assert ok, detail
    assert detail["java_files_differing"] >= 1


def test_g5_fails_on_different_bytecode_and_on_a_code_change_in_any_java_file(
    tmp_path: Path, seams: Box
) -> None:
    s = gate_scene(tmp_path)
    seams["bytecode_rc"] = 1
    assert not cr.gate_g5(ctx_of(s))[0]
    seams["bytecode_rc"] = 0
    s2 = gate_scene(
        tmp_path / "second",
        cleanup_files={
            "src/main/java/acme/Foo.java": GATE_FOO_CLEAN,
            "src/test/java/acme/FooTest.java": "package acme;\nclass FooTest {}\n",
        },
    )
    ok, detail = cr.gate_g5(ctx_of(s2))
    assert not ok
    assert any("FooTest.java" in p for p in detail["problems"])


EDGE_TEST = "src/test/java/shortestpath/PluginDependencyRuleTest.java"
EDGE_TEXT = (
    "package shortestpath;\n\npublic class PluginDependencyRuleTest\n{\n"
    "\tstatic\n\t{\n"
    '\t\tLEAF_EDGES.put("settings -> poh",\n\t\t\t"Settings reads POH config");\n'
    '\t\tLEAF_EDGES.put("transport -> poh",\n'
    '\t\t\t"TransportTypeConfig reads POH-facing config types");\n'
    '\t\tLEAF_EDGES.put("poh -> transport",\n\t\t\t"PohService reads Transport");\n'
    "\t}\n}\n"
)
EDGE_WITHOUT = EDGE_TEXT.replace(
    '\t\tLEAF_EDGES.put("transport -> poh",\n'
    '\t\t\t"TransportTypeConfig reads POH-facing config types");\n',
    "",
)


def edge_scene(tmp_path: Path, new_text: str) -> Scene:
    return gate_scene(
        tmp_path,
        base_files={EDGE_TEST: EDGE_TEXT},
        cleanup_files={"src/main/java/acme/Foo.java": GATE_FOO_CLEAN, EDGE_TEST: new_text},
    )


@pytest.mark.usefixtures("seams")
def test_g5_fails_on_a_removed_leaf_edge_entry_without_the_allowance(tmp_path: Path) -> None:
    s = edge_scene(tmp_path, EDGE_WITHOUT)
    ok, detail = cr.gate_g5(ctx_of(s))
    assert not ok
    assert any("PluginDependencyRuleTest.java" in p for p in detail["problems"])


@pytest.mark.usefixtures("seams")
def test_g5_allows_exactly_the_named_leaf_edge_entry_and_records_it(tmp_path: Path) -> None:
    s = edge_scene(tmp_path, EDGE_WITHOUT)
    ok, detail = cr.gate_g5(ctx_of(s, leaf_edge_removals=["transport -> poh"]))
    assert ok, detail
    assert detail["allowed_leaf_edge_removals"] == [{"file": EDGE_TEST, "edge": "transport -> poh"}]


@pytest.mark.usefixtures("seams")
def test_g5_rejects_the_allowance_for_another_edge_or_extra_changes(tmp_path: Path) -> None:
    s = edge_scene(tmp_path, EDGE_WITHOUT)
    # the entry removed is not the one allowed
    assert not cr.gate_g5(ctx_of(s, leaf_edge_removals=["settings -> poh"]))[0]
    # an allowed edge that the file never had
    assert not cr.gate_g5(ctx_of(s, leaf_edge_removals=["transport -> poh", "x -> y"]))[0]
    # a second entry removed as well
    two = EDGE_WITHOUT.replace(
        '\t\tLEAF_EDGES.put("poh -> transport",\n\t\t\t"PohService reads Transport");\n', ""
    )
    s2 = edge_scene(tmp_path / "two", two)
    assert not cr.gate_g5(ctx_of(s2, leaf_edge_removals=["transport -> poh"]))[0]
    # another line changed next to the removal
    changed = EDGE_WITHOUT.replace("Settings reads POH config", "Settings reads more")
    s3 = edge_scene(tmp_path / "three", changed)
    assert not cr.gate_g5(ctx_of(s3, leaf_edge_removals=["transport -> poh"]))[0]


@pytest.mark.usefixtures("seams")
def test_the_leaf_edge_allowance_covers_no_other_file(tmp_path: Path) -> None:
    other = "src/test/java/shortestpath/OtherTest.java"
    s = gate_scene(
        tmp_path,
        base_files={other: EDGE_TEXT},
        cleanup_files={"src/main/java/acme/Foo.java": GATE_FOO_CLEAN, other: EDGE_WITHOUT},
    )
    assert not cr.gate_g5(ctx_of(s, leaf_edge_removals=["transport -> poh"]))[0]


@pytest.mark.usefixtures("seams")
def test_the_gate_command_takes_the_leaf_edge_allowance(tmp_path: Path) -> None:
    # the scene puts the removal into the cleanup commit, so G3 fails whatever
    # G5 says; this only checks that the flag reaches G5 and is recorded
    s = edge_scene(tmp_path, EDGE_WITHOUT)
    cr.main(gate_argv(s))
    assert not json.loads((s.out / "gate.json").read_text())["gates"]["G5"]["pass"]
    s2 = edge_scene(tmp_path / "again", EDGE_WITHOUT)
    cr.main(gate_argv(s2, "--allow-leaf-edge-removal", "transport -> poh"))
    g5 = json.loads((s2.out / "gate.json").read_text())["gates"]["G5"]
    assert g5["pass"]
    assert g5["detail"]["allowed_leaf_edge_removals"][0]["edge"] == "transport -> poh"


# ---- G7 pairing with replayed deletions

GONE = "src/main/java/acme/Gone.java"


def deletion_scene(
    repo: Path, old_extra: Mapping[str, str] | None = None, *, replay_deletes: bool = True
) -> tuple[str, str]:
    """Build a deletion scene; return (O, N).

    Base holds an empty Gone.java.  O deletes it (plus `old_extra`, an
    import-only change by default); N replays on the wildcard line.
    """
    commit(repo, {GONE: ""}, "add Gone")
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    g(repo, "rm", "-q", GONE)
    o = commit(repo, GAMMA_IMPORT if old_extra is None else old_extra, "Foo imports")
    g(repo, "checkout", "-q", "-b", "new", "base")
    commit(repo, {MAIN_FOO: FOO_WILD}, "refactor: use wildcard imports")
    if replay_deletes:
        g(repo, "rm", "-q", GONE)
    n = commit(repo, {}, "Foo imports", allow_empty=not replay_deletes)
    return o, n


def test_range_diff_pair_with_replayed_deletions_is_accepted(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    o, n = deletion_scene(repo)
    fake_range_diff["text"] = rows(o, n)
    rc, doc = map_pair(repo, tmp_path, o, n)
    assert rc == 0, doc["errors"]
    (acc,) = doc["range_diff_accepted"]
    assert acc["old_patch"] == "imports-whitespace-and-replayed-deletions"
    assert acc["deleted"] == [GONE]
    assert acc["tree"] == "equal-outside-imports"


def test_range_diff_pair_is_rejected_when_the_replay_keeps_the_deleted_file(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    o, n = deletion_scene(repo, replay_deletes=False)
    fake_range_diff["text"] = rows(o, n)
    rc, doc = map_pair(repo, tmp_path, o, n)
    assert rc == 1
    assert doc["range_diff_accepted"] == []


def test_range_diff_pair_is_rejected_when_the_old_patch_also_changes_content(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    o, n = deletion_scene(repo, old_extra={MAIN_BAR: BAR.replace("v = 1", "v = 2")})
    fake_range_diff["text"] = rows(o, n)
    rc, doc = map_pair(repo, tmp_path, o, n)
    assert rc == 1
    assert doc["range_diff_accepted"] == []


def test_range_diff_pair_is_rejected_when_the_replay_deletes_another_file_only(
    repo: Path, tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    # the original deletes Gone.java; the replay deletes Bar.java instead
    commit(repo, {GONE: ""}, "add Gone")
    g(repo, "branch", "base")
    g(repo, "checkout", "-q", "-b", "old")
    g(repo, "rm", "-q", GONE)
    o = commit(repo, {}, "Foo imports")
    g(repo, "checkout", "-q", "-b", "new", "base")
    commit(repo, {MAIN_FOO: FOO_WILD}, "refactor: use wildcard imports")
    g(repo, "rm", "-q", MAIN_BAR)
    n = commit(repo, {}, "Foo imports")
    fake_range_diff["text"] = rows(o, n)
    rc, doc = map_pair(repo, tmp_path, o, n)
    assert rc == 1
    assert doc["range_diff_accepted"] == []


# ---- G6


@pytest.mark.usefixtures("seams")
def test_g6_keys_every_total_by_the_sha_it_was_measured_on(tmp_path: Path) -> None:
    s = gate_scene(tmp_path)
    ok, detail = cr.gate_g6(ctx_of(s))
    assert ok
    assert detail["old_ref"] == s.old
    assert detail["new_ref"] == s.new
    assert set(detail["totals"]) == {s.old, s.fix, s.cleanup, s.wildcard, s.new}
    assert [x["label"].split(":")[0] for x in detail["steps"]] == [
        "old",
        "inserted",
        "inserted",
        "inserted",
        "new",
    ]


def test_g6_fails_when_new_is_not_below_old(tmp_path: Path, seams: Box) -> None:
    s = gate_scene(tmp_path)
    seams["totals"] = {s.old: 10, s.fix: 11, s.cleanup: 12, s.wildcard: 13, s.new: 13}
    assert not cr.gate_g6(ctx_of(s))[0]


@pytest.mark.usefixtures("seams")
def test_g6_measures_the_previous_tip_only_when_it_differs_from_the_old_one(tmp_path: Path) -> None:
    s = gate_scene(tmp_path)
    labels = [x["label"] for x in cr.gate_g6(ctx_of(s))[1]["steps"]]
    assert "prev_new" not in labels
    _ok, detail = cr.gate_g6(ctx_of(s, prev_new=s.fix))
    steps = detail["steps"]
    assert [x["label"] for x in steps][:2] == ["old", "prev_new"]
    assert steps[1]["ref"] == s.fix
    assert len([x for x in steps if x["ref"] == s.fix]) == 1


@pytest.mark.usefixtures("seams")
def test_g6_measures_the_last_pick_when_there_are_logs(tmp_path: Path) -> None:
    s = gate_scene(tmp_path)
    log = tmp_path / "picks.json"
    write_log(log, [(s.old, s.cleanup, None)])
    steps = cr.gate_g6(ctx_of(s, logs=[str(log)]))[1]["steps"]
    assert "last_pick" in [x["label"] for x in steps]


# ---- G7


@pytest.mark.usefixtures("seams")
def test_g7_without_picks_wants_exactly_the_inserted_commits_plus_the_marker(
    tmp_path: Path,
) -> None:
    s = gate_scene(tmp_path)
    assert cr.gate_g7(ctx_of(s))[0]
    s2 = gate_scene(tmp_path / "second", foreign=True)
    ok, detail = cr.gate_g7(ctx_of(s2))
    assert not ok
    assert any("exactly the inserted" in p for p in detail["problems"])


@pytest.mark.usefixtures("seams")
def test_g7_without_logs_fails_when_the_old_segment_holds_picks(tmp_path: Path) -> None:
    s = gate_scene(tmp_path, old_pick=True)
    ok, detail = cr.gate_g7(ctx_of(s))
    assert not ok
    assert any("no pick log" in p for p in detail["problems"])


@pytest.mark.usefixtures("seams")
def test_g7_with_logs_runs_the_map_and_copies_the_accepted_pairings(
    tmp_path: Path, fake_range_diff: dict[str, str]
) -> None:
    s = gate_scene(tmp_path)
    log = tmp_path / "picks.json"
    write_log(log, [(s.old, s.new, None)], {s.old: MARKER_SUBJECT})
    fake_range_diff["text"] = f"1:  {s.old[:7]} = 4:  {s.new[:7]} {MARKER_SUBJECT}\n" + "".join(
        f"-:  ------- > {i}:  {c[:7]} inserted\n" for i, c in enumerate(s.inserted, 1)
    )
    ok, detail = cr.gate_g7(ctx_of(s, logs=[str(log)]))
    assert ok, detail
    assert detail["range_diff_accepted"] == []
    assert detail["errors"] == []
    assert (s.out / "map.json").exists()


# ---- G8


@pytest.mark.usefixtures("seams")
def test_g8_passes_when_the_tags_and_branches_are_untouched(tmp_path: Path) -> None:
    s = gate_scene(tmp_path)
    assert cr.gate_g8(ctx_of(s))[0]


def test_g8_fails_when_an_upstream_tag_moved(tmp_path: Path, seams: Box) -> None:
    seams["remote"] = "zzz\trefs/tags/v1.22.2\nbbb\trefs/tags/v1.22.3\n"
    ok, detail = cr.gate_g8(ctx_of(gate_scene(tmp_path)))
    assert not ok
    assert "moved" in detail["problems"][0]


def test_g8_fails_when_a_rebuild_branch_exists_or_ls_remote_fails(
    tmp_path: Path, seams: Box
) -> None:
    s = gate_scene(tmp_path)
    seams["rebuild_branches"] = "ddd\trefs/heads/rebuild/wildcards\n"
    ok, detail = cr.gate_g8(ctx_of(s))
    assert not ok
    assert any("rebuild/" in p for p in detail["problems"])
    seams["rebuild_branches"], seams["remote_rc"] = "", 128
    ok, detail = cr.gate_g8(ctx_of(s))
    assert not ok
    assert "ls-remote" in detail["error"]
