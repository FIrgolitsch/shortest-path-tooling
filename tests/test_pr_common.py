"""Tests for ``scripts/pr_common.py``.

Graph logic (own range, fork base, merge probe, diff guard) is exercised on
real throwaway git repositories built by the ``stacked_history`` fixture in
``conftest.py``; only the gh seam is faked.
"""

import os
import stat
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import pytest

import pr_common as pc

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from conftest import GitRepo, StackedHistory

ROOT = Path(__file__).resolve().parent.parent

ZEROS = "0" * 40


def shas(pairs: Iterable[tuple[str, str]]) -> list[str]:
    return [sha for sha, _subject in pairs]


# ---------- own commits ----------


def test_own_commits_stacked_drops_merges_and_reports_mainline_copy(
    stacked_history: StackedHistory,
) -> None:
    h = stacked_history
    result = pc.own_commits(h.repo.path, "stacked", old=h.old_tip)
    assert shas(result.own) == [h.sha["S1"], h.sha["S3"]]
    assert shas(result.filtered) == [h.sha["S2"]]
    assert result.filtered[0][1] == "Port settings (#816)"
    assert result.merges == 1
    assert result.warnings == []


def test_fork_base_prefers_reduction_base_for_stacked_head(stacked_history: StackedHistory) -> None:
    h = stacked_history
    base = pc.fork_base(h.repo.path, "stacked", old=h.old_tip)
    assert base.sha == h.sha["OLD"]
    assert base.anchor == "old-line"
    assert base.warnings == []


def test_fork_base_master_anchor_for_fresh_head(stacked_history: StackedHistory) -> None:
    h = stacked_history
    base = pc.fork_base(h.repo.path, "fresh", old=h.old_tip)
    assert base.sha == h.sha["M3"]
    assert base.anchor == "master"


def test_fork_base_and_own_commits_ignore_stale_local_master(
    stacked_history: StackedHistory,
) -> None:
    h = stacked_history
    assert h.repo.rev("master") == h.sha["M1"]
    assert h.repo.rev("upstream/master") == h.sha["M3"]
    assert h.local_master == h.sha["M1"]
    base = pc.fork_base(h.repo.path, "fresh", old=h.old_tip)
    assert base.sha == h.sha["M3"]
    result = pc.own_commits(h.repo.path, "fresh", old=h.old_tip)
    assert shas(result.own) == [h.sha["F1"]]
    assert result.filtered == []


def test_fork_base_rooted_head_picks_nearer_old_line_commit(
    stacked_history: StackedHistory,
) -> None:
    h = stacked_history
    base = pc.fork_base(h.repo.path, "rooted", old=h.old_tip)
    assert base.sha == h.sha["O1"]
    assert base.anchor == "old-line"
    result = pc.own_commits(h.repo.path, "rooted", old=h.old_tip)
    assert shas(result.own) == [h.sha["C1"]]


def test_fork_base_missing_reduction_base_warns_and_falls_back(
    stacked_history: StackedHistory,
) -> None:
    h = stacked_history
    base = pc.fork_base(h.repo.path, "stacked", old=ZEROS)
    assert base.anchor == "master"
    assert base.sha == h.sha["M1"]
    assert any(
        "reduction base " + ZEROS[:12] + " not found locally; "
        "falling back to the merge-base with upstream/master" in w
        for w in base.warnings
    )
    result = pc.own_commits(h.repo.path, "stacked", old=ZEROS)
    assert any("not found locally" in w for w in result.warnings)
    assert [s for s, _ in result.own][-1] == h.sha["S3"]


def test_own_count_warning_above_threshold(
    stacked_history: StackedHistory, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = stacked_history
    monkeypatch.setattr(pc, "OWN_COUNT_WARN", 1)
    result = pc.own_commits(h.repo.path, "stacked", old=h.old_tip)
    assert any("own count 2 exceeds 1" in w for w in result.warnings)


def test_git_failure_raises_unusable_input(tmp_git_repo: GitRepo) -> None:
    with pytest.raises(pc.UnusableInput):
        pc.git(tmp_git_repo.path, "rev-parse", "--verify", "no-such-ref")
    with pytest.raises(pc.UnusableInput):
        pc.resolve(tmp_git_repo.path, "upstream/master")


def test_run_missing_binary_and_timeout_are_unusable_input(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(pc.UnusableInput):
        pc.run(["no-such-binary-for-this-test"])

    def slow(argv: list[str], **kwargs: object) -> NoReturn:
        timeout = kwargs.get("timeout")
        assert isinstance(timeout, int | float)
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(pc.subprocess, "run", slow)
    with pytest.raises(pc.UnusableInput, match="timed out"):
        pc.run(["git", "status"], timeout=1)


def test_run_strips_hook_variables_and_disables_prompts(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setenv("GIT_DIR", "/elsewhere")
    monkeypatch.setattr(pc.subprocess, "run", fake)
    pc.run(["git", "status"])
    assert "GIT_DIR" not in seen["env"]
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0"


GROUP_SCRIPT = (
    "import os, subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "open(sys.argv[1], 'w').write(str(child.pid))\n"
    "time.sleep(60)\n"
)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_run_kill_group_stops_helpers_forked_by_a_timed_out_command(tmp_path: Path) -> None:
    pidfile = tmp_path / "child.pid"
    with pytest.raises(pc.UnusableInput, match="timed out"):
        pc.run([sys.executable, "-c", GROUP_SCRIPT, str(pidfile)], timeout=2, kill_group=True)
    child = int(pidfile.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(child)


def test_run_kill_group_returns_output_and_exit_code() -> None:
    p = pc.run(
        [
            sys.executable,
            "-c",
            "import sys; print('out'); print('err', file=sys.stderr);sys.exit(3)",
        ],
        kill_group=True,
    )
    assert (p.returncode, p.stdout.strip(), p.stderr.strip()) == (3, b"out", b"err")


@pytest.mark.parametrize("value", ["", "-x", "--upload-pack=evil"])
def test_check_ref_arg_refuses_leading_dash(value: str) -> None:
    with pytest.raises(pc.UnusableInput):
        pc.check_ref_arg(value)
    assert pc.check_ref_arg("upstream/master") == "upstream/master"


# ---------- merge probe ----------


def test_merge_probe_clean_and_conflicting(stacked_history: StackedHistory) -> None:
    h = stacked_history
    clean = pc.merge_probe(h.repo.path, h.sha["M3"], h.sha["M3"], "fresh")
    assert clean.clean is True
    assert clean.paths == []
    conflict = pc.merge_probe(h.repo.path, h.sha["M2"], h.sha["M3"], "conflicting")
    assert conflict.clean is False
    assert "src/main/resources/data.tsv" in conflict.paths


def test_merge_probe_uses_upstream_master_not_local_master(stacked_history: StackedHistory) -> None:
    h = stacked_history
    base = h.sha["M2"]
    upstream = pc.merge_probe(h.repo.path, base, pc.MASTER_REF, "conflicting")
    assert upstream.clean is False
    # Control: the stale local branch would have said "clean", so the
    # fixture really tells the two refs apart.
    local = pc.merge_probe(h.repo.path, base, "master", "conflicting")
    assert local.clean is True


def test_merge_probe_rejects_option_like_refs(stacked_history: StackedHistory) -> None:
    h = stacked_history
    with pytest.raises(pc.UnusableInput):
        pc.merge_probe(h.repo.path, "--all", h.sha["M3"], "fresh")


def test_merge_probe_unknown_ref_is_unusable(stacked_history: StackedHistory) -> None:
    h = stacked_history
    with pytest.raises(pc.UnusableInput):
        pc.merge_probe(h.repo.path, h.sha["M3"], h.sha["M3"], "no-such-branch")


# ---------- diff guard ----------

VERSION_FILE_NAME = "runelite-plugin.properties"


def _existing_branch(name: str) -> Callable[[StackedHistory], str]:
    return lambda _h: name


def _version_line(line: str) -> Callable[[StackedHistory], str]:
    def build(h: StackedHistory) -> str:
        h.repo.git("checkout", "--quiet", "-b", "version_variant", h.sha["M3"])
        h.repo.commit(
            "Change the version line",
            {VERSION_FILE_NAME: "displayName=Test Plugin\nauthor=tester\n" + line + "\n"},
        )
        return "version_variant"

    return build


def _wrapper_paths(h: StackedHistory) -> str:
    h.repo.git("checkout", "--quiet", "-b", "wrapper_change", h.sha["M3"])
    h.repo.commit(
        "Touch the wrapper",
        {
            "gradle/wrapper/gradle-wrapper.properties": "distributionUrl=x\n",
            "gradlew.bat": "echo off\n",
        },
    )
    return "wrapper_change"


def _renamed_gradle(h: StackedHistory) -> str:
    h.repo.git("checkout", "--quiet", "-b", "renamed_gradle", h.sha["M3"])
    h.repo.git("mv", "build.gradle", "build.txt")
    h.repo.commit("Rename the build file")
    # The rename must be seen even when git is configured to detect renames.
    h.repo.git("config", "diff.renames", "true")
    return "renamed_gradle"


# Each case builds a head the guard must refuse and names what must be
# blocking: `exact` entries are listed as they are, `prefixed` ones start
# with the file name (the entry then carries a reason).
DIFF_GUARD_BLOCK_CASES = [
    pytest.param(_existing_branch("gradle_change"), ["build.gradle"], [], id="gradle_file"),
    pytest.param(_existing_branch("version_change"), [], [VERSION_FILE_NAME], id="version_line"),
    *[
        pytest.param(
            _version_line(line), [], [VERSION_FILE_NAME], id=f"version_line_syntax_variant-{i}"
        )
        for i, line in enumerate(
            ["version = 2.0", "version: 2.0", "version 2.0", "  version=2.0", "\tversion\t=\t2.0"]
        )
    ],
    pytest.param(
        _wrapper_paths,
        ["gradle/wrapper/gradle-wrapper.properties", "gradlew.bat"],
        [],
        id="wrapper_and_gradle_dir_paths",
    ),
    pytest.param(_renamed_gradle, ["build.gradle"], [], id="gradle_file_removed_by_rename"),
]


@pytest.mark.parametrize(("make_branch", "exact", "prefixed"), DIFF_GUARD_BLOCK_CASES)
def test_diff_guard_blocks(
    stacked_history: StackedHistory,
    make_branch: Callable[[StackedHistory], str],
    exact: list[str],
    prefixed: list[str],
) -> None:
    h = stacked_history
    result = pc.diff_guard(h.repo.path, h.sha["M3"], make_branch(h))
    for entry in exact:
        assert entry in result.blocking
    for name in prefixed:
        assert any(e.startswith(name) for e in result.blocking), name


def test_diff_guard_ignores_an_external_diff_driver(stacked_history: StackedHistory) -> None:
    h = stacked_history
    h.repo.git("config", "diff.external", "true")
    h.repo.write(".gitattributes", "*.properties diff=hidden\n")
    h.repo.git("config", "diff.hidden.textconv", "true")
    result = pc.diff_guard(h.repo.path, h.sha["M3"], "version_change")
    assert result.blocking == [f"{pc.VERSION_FILE}: version line changed"]


def test_diff_guard_ignores_other_properties_in_version_file(
    stacked_history: StackedHistory,
) -> None:
    h = stacked_history
    repo = h.repo
    repo.git("checkout", "--quiet", "-b", "other_property", h.sha["M3"])
    repo.commit(
        "Rename the plugin",
        {
            "runelite-plugin.properties": (
                "displayName=Renamed Plugin\nauthor=tester\nversion=1.0.3\nversionCode=7\n"
            )
        },
    )
    result = pc.diff_guard(repo.path, h.sha["M3"], "other_property")
    assert result.blocking == []


def test_diff_guard_passes_data_only_change(stacked_history: StackedHistory) -> None:
    h = stacked_history
    result = pc.diff_guard(h.repo.path, h.sha["M3"], "fresh")
    assert result.blocking == []
    assert result.notes == []


def test_diff_guard_from_fork_base_ignores_inherited_history(
    stacked_history: StackedHistory,
) -> None:
    h = stacked_history
    from_fork_base = pc.diff_guard(h.repo.path, h.sha["OLD"], "stacked")
    assert from_fork_base.blocking == []
    from_master = pc.diff_guard(h.repo.path, h.sha["M3"], "stacked")
    assert "build.gradle" in from_master.blocking
    assert any(entry.startswith("runelite-plugin.properties") for entry in from_master.blocking)


def test_diff_guard_checkstyle_config_is_a_note(stacked_history: StackedHistory) -> None:
    h = stacked_history
    repo = h.repo
    repo.git("checkout", "--quiet", "-b", "style_change", h.sha["M3"])
    repo.commit(
        "Tune the style rules", {"config/checkstyle/checkstyle.xml": '<module name="Checker"/>\n'}
    )
    result = pc.diff_guard(repo.path, h.sha["M3"], "style_change")
    assert result.blocking == []
    assert any("config/checkstyle/checkstyle.xml" in note for note in result.notes)


def test_diff_guard_gradle_properties_and_buildsrc_are_notes(
    stacked_history: StackedHistory,
) -> None:
    h = stacked_history
    repo = h.repo
    repo.git("checkout", "--quiet", "-b", "props_change", h.sha["M3"])
    repo.commit(
        "Tune the build settings",
        {
            "gradle.properties": "org.gradle.jvmargs=-Xmx2g\n",
            "buildSrc/src/main/kotlin/Helper.kt": "object Helper\n",
        },
    )
    result = pc.diff_guard(repo.path, h.sha["M3"], "props_change")
    assert result.blocking == []
    assert sorted(result.notes) == [
        "buildSrc/src/main/kotlin/Helper.kt: Gradle build sources changed",
        "gradle.properties: Gradle properties changed",
    ]


# ---------- terminal-safe text ----------


def test_clean_replaces_control_characters_with_spaces() -> None:
    assert pc.clean("a\x1b[2Kb\x07c\x7fd\x9be\nf") == "a [2Kb c d e f"
    assert pc.clean("  plain text  ") == "plain text"
    assert pc.clean(12) == "12"


def test_clean_replaces_bidi_overrides_and_line_separators() -> None:
    assert pc.clean("a\u202eb\u2066c\u2069d\u200fe\u2028f\u2029g") == ("a b c d e f g")


def test_clean_keeps_emoji_joiners_and_ordinary_unicode() -> None:
    family = "\U0001f468\u200d\U0001f469"
    assert pc.clean(f"caf\u00e9 {family}") == f"caf\u00e9 {family}"


def test_signed_and_tail_helpers() -> None:
    assert (pc.signed(0), pc.signed(5), pc.signed(-5)) == ("0", "+5", "-5")
    assert pc.tail(b"abcdef\n", limit=3) == "def"
    assert pc.tail(None) == ""


def test_publish_mode_follows_the_umask(tmp_path: Path) -> None:
    target = tmp_path / "report.json"
    fd, tmp = tempfile.mkstemp(dir=tmp_path)
    os.close(fd)
    old = os.umask(0o027)
    try:
        pc.publish_mode(tmp)
    finally:
        os.umask(old)
    Path(tmp).replace(target)
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


def test_write_atomic_follows_the_umask_and_leaves_no_temp_file(tmp_path: Path) -> None:
    target = tmp_path / "out" / "report.json"
    old = os.umask(0o022)
    try:
        pc.write_atomic(target, "{}\n")
    finally:
        os.umask(old)
    assert target.read_text(encoding="utf-8") == "{}\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert [p.name for p in target.parent.iterdir()] == ["report.json"]


def test_write_atomic_keeps_the_old_file_when_the_rename_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "report.json"
    target.write_text("old\n", encoding="utf-8")

    def refuse(_src: object, _dst: object) -> NoReturn:
        raise OSError("rename refused")

    monkeypatch.setattr(pc.os, "replace", refuse)
    with pytest.raises(OSError, match="rename refused"):
        pc.write_atomic(target, "new\n")
    assert target.read_text(encoding="utf-8") == "old\n"
    assert [p.name for p in tmp_path.iterdir()] == ["report.json"]


# ---------- gh helper ----------


def completed(
    stdout: bytes = b"", stderr: bytes = b"", rc: int = 0
) -> Callable[..., subprocess.CompletedProcess[bytes]]:
    def fake(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, rc, stdout, stderr)

    return fake


def test_gh_json_parses_output(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen["argv"] = argv
        seen["timeout"] = kwargs["timeout"]
        return subprocess.CompletedProcess(argv, 0, b'[{"number": 812}]', b"")

    monkeypatch.setattr(pc.subprocess, "run", fake)
    assert pc.gh_json(["pr", "list", "--json", "number"]) == [{"number": 812}]
    assert seen["argv"][:3] == ["gh", "pr", "list"]
    assert seen["timeout"] == pc.GH_TIMEOUT_SECONDS


def test_gh_json_nonzero_exit_raises_with_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pc.subprocess, "run", completed(stderr=b"boom details", rc=4))
    with pytest.raises(pc.UnusableInput, match="boom details") as exc:
        pc.gh_json(["pr", "view", "812"])
    assert "gh pr view failed (exit 4)" in str(exc.value)


def test_gh_json_timeout_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(argv: list[str], **kwargs: object) -> NoReturn:
        timeout = kwargs.get("timeout")
        assert isinstance(timeout, int | float)
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(pc.subprocess, "run", slow)
    with pytest.raises(pc.UnusableInput, match="timed out"):
        pc.gh_json(["pr", "list"])


def test_gh_json_non_json_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pc.subprocess, "run", completed(stdout=b"not json {"))
    with pytest.raises(pc.UnusableInput, match="non-JSON"):
        pc.gh_json(["pr", "list"])


# ---------- token counter ----------


def _require_tiktoken() -> None:
    """Skip unless tiktoken imports and its encoding can actually be loaded."""
    tiktoken = pytest.importorskip("tiktoken")
    try:
        tiktoken.get_encoding("cl100k_base")
    except Exception as exc:  # noqa: BLE001 - network or cache failure, any error means skip
        pytest.skip(f"tiktoken encoding unavailable: {exc}")


def test_token_counter_unavailable_reports_reason(
    stacked_history: StackedHistory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    broken = tmp_path / "broken_measure_tokens.py"
    broken.write_text('raise ImportError("no tokenizer here")\n', encoding="utf-8")
    monkeypatch.setattr(pc, "MEASURE_TOKENS_PATH", broken)
    counter = pc.load_token_counter()
    assert counter.available is False
    assert counter.reason is not None
    assert "no tokenizer here" in counter.reason
    with pytest.raises(pc.UnusableInput):
        counter.measure(stacked_history.repo.path, "fresh")


def test_token_counter_start_failure_is_unusable_input(stacked_history: StackedHistory) -> None:
    class BrokenModule(types.ModuleType):
        @staticmethod
        def measure(_repo: str, _sha: str, _enc: object) -> NoReturn:
            raise FileNotFoundError("git")

    counter = pc.TokenCounter(available=True, module=BrokenModule("broken"), enc=None)
    with pytest.raises(pc.UnusableInput, match="cannot measure tokens"):
        counter.measure(stacked_history.repo.path, "fresh")


def test_token_counter_counts_synthetic_tree(
    stacked_history: StackedHistory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_tiktoken()
    h = stacked_history
    counter = pc.load_token_counter()
    assert counter.available is True
    tokens, files = counter.measure(h.repo.path, "fresh")
    assert tokens > 0
    assert files == 1

    # Cached per resolved SHA: a second measure of the same commit must not
    # touch the tokenizer again.
    def refuse(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("measured twice")

    assert counter.module is not None
    monkeypatch.setattr(counter.module, "measure", refuse)
    assert counter.measure(h.repo.path, h.sha["F1"]) == (tokens, files)


# ---------- commit-text lint ----------
#
# Every corpus below is assembled at run time, so this file never holds a
# literal label for the lint to trip over.

AT = chr(64)

FLAGGED = [
    ("D" + "-16", "planning"),
    ("TRIAGE" + "-01", "planning"),
    ("38" + "-01", "planning"),
    ("T" + "-38", "planning"),
    ("." + "planning/x", "planning"),
    ("Pha" + "se 3", "planning"),
    ("Wa" + "ve 2", "planning"),
    ("check" + "point plans", "planning"),
    ("Co-" + "Authored-By: someone", "attribution"),
    ("Generated " + "with a tool", "attribution"),
    ("Cla" + "ude", "attribution"),
    ("Anth" + "ropic", "attribution"),
    ("Hello " + AT + "someone", "mention"),
    ("\x40", "mention"),
]


@pytest.mark.parametrize(("value", "cls"), FLAGGED)
def test_lint_flags_each_class(value: str, cls: str) -> None:
    hits = pc.lint_text("message", value)
    assert hits, f"no hit for {value!r}"
    assert cls in {hit.cls for hit in hits}
    assert all(hit.label == "message" for hit in hits)


@pytest.mark.parametrize(
    "value",
    [
        "Add Lassar Undercity rope",
        "Re-plan on the next tick",
        "Use UTF-8 and SHA-256",
        "Restore `" + AT + "Range` handling",
    ],
)
def test_lint_passes_clean_messages(value: str) -> None:
    assert pc.lint_text("message", value) == []


def test_lint_strips_backtick_spans_only_for_messages() -> None:
    value = "Restore `" + AT + "Range` handling"
    assert pc.lint_text("message", value) == []
    assert pc.lint_text("file", value, strip=False)
    fenced = "Notes\n```\n" + AT + "Range\n```\nDone"
    assert pc.lint_text("message", fenced) == []
    assert pc.lint_text("file", fenced, strip=False)


def test_lint_backticks_do_not_hide_attribution_or_planning() -> None:
    inline = "Credit `Co-" + "Authored-By: Cla" + "ude` upstream"
    assert {h.cls for h in pc.lint_text("message", inline)} == {"attribution"}
    fenced = "Notes\n```\nGenerated " + "with a tool\n```\nDone"
    assert {h.cls for h in pc.lint_text("message", fenced)} == {"attribution"}
    planning = "Keep `Pha" + "se 3` wording"
    assert {h.cls for h in pc.lint_text("message", planning)} == {"planning"}


def test_lint_unterminated_backtick_does_not_hide_text() -> None:
    assert pc.lint_text("message", "broken ` " + AT + "x")


def test_lint_allowlist() -> None:
    allowed = "UTF-8 UTF-16 SHA-1 SHA-256 ISO-8601"
    assert pc.lint_text("message", allowed) == []
    assert pc.lint_text("message", "ABC" + "-12")


def test_lint_paths_missing_file_is_unusable(tmp_path: Path) -> None:
    with pytest.raises(pc.UnusableInput):
        pc.lint_paths([tmp_path / "absent.md"])


def test_lint_paths_empty_list_is_unusable() -> None:
    with pytest.raises(pc.UnusableInput):
        pc.lint_paths([])


def test_lint_paths_unreadable_python_is_unusable(tmp_path: Path) -> None:
    broken = tmp_path / "broken.py"
    broken.write_text("def f(:\n  '''unterminated\n", encoding="utf-8")
    with pytest.raises(pc.UnusableInput):
        pc.lint_paths([broken])


def test_lint_python_decorator_is_not_public_text(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "import pytest\n\n\n" + AT + "pytest.fixture\ndef thing():\n    return 1\n",
        encoding="utf-8",
    )
    assert pc.lint_paths([sample]) == []


def test_lint_python_comment_label_is_a_hit(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text("# " + "D" + "-16" + " keeps this\nvalue = 1\n", encoding="utf-8")
    hits = pc.lint_paths([sample])
    assert hits
    assert hits[0].cls == "planning"
    assert hits[0].label == str(sample)


def test_lint_python_string_label_is_a_hit_but_code_is_not(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text('LABEL = "' + "TRIAGE" + '-01"\nvalue = 1\n', encoding="utf-8")
    assert pc.lint_paths([sample])


def test_lint_other_files_are_linted_in_full(tmp_path: Path) -> None:
    doc = tmp_path / "notes.md"
    doc.write_text("Restore `" + AT + "Range` handling\n", encoding="utf-8")
    assert pc.lint_paths([doc])


def test_pr_common_files_are_clean() -> None:
    files = [
        ROOT / "scripts" / "pr_common.py",
        ROOT / "tests" / "conftest.py",
        ROOT / "tests" / "test_pr_common.py",
    ]
    hits = pc.lint_paths(files)
    assert hits == [], "\n".join(f"{h.label}: {h.cls}: {h.text!r}" for h in hits)
