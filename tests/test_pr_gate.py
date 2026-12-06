"""Tests for ``scripts/pr_gate.py``.

Git behaviour (fork base, diff guard, worktrees) runs on the real throwaway
repositories built by the ``stacked_history`` fixture.  The repository's
``gradlew`` is a fake script that records its arguments, so no test starts
real Gradle, and the lint step is a stub that records its arguments.  One test
leaves the real ``validate_data.py`` in place to exercise the wiring end to end.
"""

import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import pr_common as pc
import pr_gate as pg
import validate_data as real_vd
from conftest import StackedHistory

if TYPE_CHECKING:
    from collections.abc import Sequence

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"


@dataclass
class GateHistory(StackedHistory):
    """The stacked history plus the logs and directories the gate tests read."""

    gradle_log: Path
    stub_log: Path
    work_root: Path


@pytest.fixture
def gate_env(
    stacked_history: StackedHistory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> GateHistory:
    """Return the synthetic repository plus a fake Gradle log and a stub lint script."""
    gradle_log = tmp_path / "gradle.log"
    monkeypatch.setenv("FAKE_GRADLE_LOG", str(gradle_log))
    monkeypatch.delenv("FAKE_GRADLE_FAIL", raising=False)
    stub_log = tmp_path / "validate.log"
    stub = tmp_path / "stub_validate_data.py"
    stub.write_text(
        "import sys\n"
        f"with open({str(stub_log)!r}, 'a') as f:\n"
        "    f.write(' '.join(sys.argv[1:]) + '\\n')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pg, "WORK_ROOT", tmp_path / "build")
    monkeypatch.setattr(pg, "VALIDATE_DATA", stub)
    # The fake Gradle script reads its settings from the environment, which
    # the gate otherwise reduces.
    monkeypatch.setattr(pg, "ENV_KEEP_PREFIXES", (*pg.ENV_KEEP_PREFIXES, "FAKE_GRADLE_"))
    return GateHistory(
        **vars(stacked_history),
        gradle_log=gradle_log,
        stub_log=stub_log,
        work_root=tmp_path / "build",
    )


def gradle_calls(h: GateHistory) -> list[str]:
    if not h.gradle_log.exists():
        return []
    return h.gradle_log.read_text(encoding="utf-8").splitlines()


def stub_calls(h: GateHistory) -> list[str]:
    if not h.stub_log.exists():
        return []
    return h.stub_log.read_text(encoding="utf-8").splitlines()


def run_gate(
    h: StackedHistory,
    *extra: str,
    head: str = "fresh",
    base: str | None = None,
    old: bool = True,
    tokens: bool = False,
) -> int:
    argv = ["--repo", str(h.repo.path), "--head", head]
    if base is not None:
        argv += ["--base", base]
    if old:
        argv += ["--old-base", h.old_tip]
    if not tokens:
        argv.append("--no-tokens")
    return pg.main([*argv, *extra])


# ---------- tracer ----------


def test_gate_end_to_end_passes_and_removes_worktree(
    gate_env: GateHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    h = gate_env
    assert run_gate(h) == 0
    out = capsys.readouterr().out
    assert gradle_calls(h) == [
        "compileJava compileTestJava",
        "test",
        "checkstyleMain checkstyleTest",
    ]
    assert [name for name, _ in pg.GRADLE_STEPS] == ["build", "test", "checkstyle"]
    calls = stub_calls(h)
    assert len(calls) == 1
    flag, wt = calls[0].split(" ", 1)
    assert flag == "--plugin"
    assert not Path(wt).exists()
    assert wt not in h.repo.git("worktree", "list")
    assert "pr-gate-" not in h.repo.git("worktree", "list")
    assert f"worktree: {wt}" in out


def test_gate_base_master_maps_to_upstream_master(
    gate_env: GateHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    h = gate_env
    upstream = h.sha["M3"]
    assert h.local_master != upstream
    assert h.repo.rev("master") == h.local_master
    assert h.repo.rev("upstream/master") == upstream
    assert run_gate(h, base="master") == 0
    out = capsys.readouterr().out
    assert "base master means upstream/master" in out
    assert f"base: {upstream} (upstream/master)" in out
    assert h.local_master not in out


def test_gate_default_worktree_under_work_root(gate_env: GateHistory) -> None:
    h = gate_env
    assert not h.work_root.exists()
    assert run_gate(h) == 0
    assert h.work_root.is_dir()
    wt = Path(stub_calls(h)[0].split(" ", 1)[1]).resolve()
    assert wt.parent == h.work_root.resolve()
    assert wt.name.startswith("pr-gate-")
    assert not wt.exists()


# ---------- refusals and teardown ----------


def make_wt(tmp_path: Path) -> Path:
    return tmp_path / "wt"


def listed_worktrees(h: StackedHistory) -> str:
    return h.repo.git("worktree", "list")


@pytest.mark.parametrize("branch", ["gradle_change", "version_change"])
def test_guard_blocks_build_changes_before_worktree(
    gate_env: GateHistory, capsys: pytest.CaptureFixture[str], branch: str
) -> None:
    h = gate_env
    assert run_gate(h, head=branch) == 1
    out = capsys.readouterr().out
    assert "refused" in out
    assert ("build.gradle" in out) or ("version line changed" in out)
    assert gradle_calls(h) == []
    assert stub_calls(h) == []
    assert not h.work_root.exists()
    assert listed_worktrees(h).count("\n") == 1


def test_guard_blocks_gradle_change_before_worktree(
    gate_env: GateHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    h = gate_env
    assert run_gate(h, head="gradle_change") == 1
    assert "build.gradle" in capsys.readouterr().out
    assert gradle_calls(h) == []
    assert not h.work_root.exists()


def test_guard_blocks_version_change_before_worktree(
    gate_env: GateHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    h = gate_env
    assert run_gate(h, head="version_change") == 1
    assert "version line changed" in capsys.readouterr().out
    assert gradle_calls(h) == []
    assert not h.work_root.exists()


def test_guard_refusal_strips_control_characters_from_paths(
    gate_env: GateHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    h = gate_env
    h.repo.git("checkout", "--quiet", "-b", "evilname", h.sha["M3"])
    h.repo.commit("Add a build helper", {"\x1b]0;owned\x07evil.gradle": "x\n"})
    assert run_gate(h, head="evilname") == 1
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if "evil.gradle" in line]
    assert len(lines) == 1
    assert not [c for c in lines[0] if ord(c) < 32 or 127 <= ord(c) < 160]


def test_failing_step_output_strips_control_characters(
    gate_env: GateHistory, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    h = gate_env
    real_run = pc.run

    class Result:
        returncode = 1
        stdout = b"ok\n\x1b]0;owned\x07line two\n"
        stderr = b""

    def noisy(argv: list[str], **kw: Any) -> object:  # noqa: ANN401 - forwards keyword arguments to pc.run
        if "test" in argv and "./gradlew" in argv:
            return Result()
        return real_run(argv, **kw)

    monkeypatch.setattr(pc, "run", noisy)
    assert run_gate(h) == 1
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if "line two" in line]
    assert len(lines) == 1
    assert not [c for c in lines[0] if ord(c) < 32 or 127 <= ord(c) < 160]


def test_guard_uses_fork_base_for_stacked_head(
    gate_env: GateHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    h = gate_env
    # Measured from the mainline the stacked head would look like it changed
    # the build files; from its fork base it did not.
    assert pc.diff_guard(h.repo.path, h.master_ref, "stacked").blocking
    assert run_gate(h, head="stacked") == 0
    out = capsys.readouterr().out
    assert f"fork base: {h.old_tip} (anchor: old-line)" in out
    assert len(gradle_calls(h)) == 3


def test_failing_step_reports_and_removes_worktree(
    gate_env: GateHistory, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    h = gate_env
    monkeypatch.setenv("FAKE_GRADLE_FAIL", "test")
    assert run_gate(h) == 1
    out = capsys.readouterr().out
    statuses = dict(re.findall(r"^  (\w+)\s+(PASS|FAIL)$", out, re.MULTILINE))
    assert statuses == {
        "build": "PASS",
        "test": "FAIL",
        "checkstyle": "PASS",
        "check_tsv": "PASS",
        "validate_data": "PASS",
    }
    assert len(gradle_calls(h)) == 3
    wt = Path(stub_calls(h)[0].split(" ", 1)[1])
    assert not wt.exists()
    assert "pr-gate-" not in listed_worktrees(h)


def test_exception_mid_run_still_removes_worktree(
    gate_env: GateHistory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    h = gate_env
    wt = make_wt(tmp_path)
    real = pg._run_step

    def flaky(
        name: str, argv: Sequence[str | Path], cwd: Path, timeout: float = pc.GIT_TIMEOUT_SECONDS
    ) -> object:
        if name == "test":
            raise pc.UnusableInput("boom")
        return real(name, argv, cwd, timeout)

    monkeypatch.setattr(pg, "_run_step", flaky)
    assert run_gate(h, "--worktree", str(wt)) == 2
    assert "boom" in capsys.readouterr().err
    assert gradle_calls(h) == ["compileJava compileTestJava"]
    assert not wt.exists()
    assert str(wt.name) not in listed_worktrees(h)


def test_step_timeout_is_a_failed_step_and_later_steps_still_run(
    gate_env: GateHistory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    h = gate_env
    real_run = pc.run

    def hanging_test_task(argv: list[str], **kw: Any) -> object:  # noqa: ANN401 - forwards keyword arguments to pc.run
        if "./gradlew" in argv and "test" in argv:
            raise pc.UnusableInput("./gradlew test timed out")
        return real_run(argv, **kw)

    monkeypatch.setattr(pc, "run", hanging_test_task)
    target = tmp_path / "gate.json"
    assert run_gate(h, "--json", str(target)) == 1
    out = capsys.readouterr().out
    statuses = dict(re.findall(r"^  (\w+)\s+(PASS|FAIL)$", out, re.MULTILINE))
    assert statuses == {
        "build": "PASS",
        "test": "FAIL",
        "checkstyle": "PASS",
        "check_tsv": "PASS",
        "validate_data": "PASS",
    }
    assert "timed out" in out
    rec = json.loads(target.read_text(encoding="utf-8"))
    by_name = {s["name"]: s for s in rec["steps"]}
    assert by_name["test"]["rc"] == -1
    assert by_name["test"]["status"] == "FAIL"
    assert rec["exit"] == 1
    wt = Path(stub_calls(h)[0].split(" ", 1)[1])
    assert not wt.exists()


def test_json_record_written_when_the_run_is_unusable(
    gate_env: GateHistory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = gate_env
    real = pg._run_step

    def flaky(
        name: str, argv: Sequence[str | Path], cwd: Path, timeout: float = pc.GIT_TIMEOUT_SECONDS
    ) -> object:
        if name == "test":
            raise pc.UnusableInput("boom")
        return real(name, argv, cwd, timeout)

    monkeypatch.setattr(pg, "_run_step", flaky)
    target = tmp_path / "gate.json"
    assert run_gate(h, "--json", str(target)) == 2
    rec = json.loads(target.read_text(encoding="utf-8"))
    assert rec["exit"] == 2
    assert rec["head_sha"] == h.sha["F1"]
    assert rec["fork_base"] == h.sha["M3"]


def test_keep_retains_worktree(
    gate_env: GateHistory, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    h = gate_env
    wt = make_wt(tmp_path)
    assert run_gate(h, "--worktree", str(wt), "--keep") == 0
    try:
        assert wt.is_dir()
        assert (wt / "gradlew").exists()
        assert f"worktree kept at {wt.resolve()}" in capsys.readouterr().out
    finally:
        h.repo.git("worktree", "remove", "--force", str(wt))


def test_existing_nonempty_worktree_dir_is_unusable(
    gate_env: GateHistory, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    h = gate_env
    wt = make_wt(tmp_path)
    wt.mkdir()
    (wt / "keep.txt").write_text("x", encoding="utf-8")
    assert run_gate(h, "--worktree", str(wt)) == 2
    assert "--worktree" in capsys.readouterr().err
    assert (wt / "keep.txt").exists()
    assert gradle_calls(h) == []


# ---------- --pr, warnings, tokens, record ----------


def test_pr_flag_uses_inventory_ref(
    gate_env: GateHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    h = gate_env
    h.repo.git("update-ref", "refs/pr-inventory/954", h.sha["F1"])
    assert (
        pg.main(["--repo", str(h.repo.path), "--pr", "954", "--old-base", h.old_tip, "--no-tokens"])
        == 0
    )
    assert f"head: {h.sha['F1']}" in capsys.readouterr().out
    assert len(gradle_calls(h)) == 3


def test_pr_flag_missing_ref_is_unusable(
    gate_env: GateHistory, capsys: pytest.CaptureFixture[str]
) -> None:
    h = gate_env
    assert (
        pg.main(["--repo", str(h.repo.path), "--pr", "954", "--old-base", h.old_tip, "--no-tokens"])
        == 2
    )
    err = capsys.readouterr().err
    assert "refs/pr-inventory/954" in err
    assert "pr_inventory.py" in err
    assert gradle_calls(h) == []


def test_pr_and_head_are_exclusive(gate_env: GateHistory) -> None:
    h = gate_env
    with pytest.raises(SystemExit) as e:
        pg.main(["--repo", str(h.repo.path), "--pr", "954", "--head", "fresh"])
    assert e.value.code == 2
    with pytest.raises(SystemExit) as e:
        pg.main(["--repo", str(h.repo.path)])
    assert e.value.code == 2


def test_rooted_head_warns(gate_env: GateHistory, capsys: pytest.CaptureFixture[str]) -> None:
    h = gate_env
    assert run_gate(h, head="rooted") == 0
    out = capsys.readouterr().out
    assert (f"warning: {h.sha['C1'][:9]} does not contain {h.sha['M3'][:9]}") in out
    assert "Gate rebased tips" in out


class FakeCounter:
    def __init__(self, counts: dict[str, tuple[int, int]], *, fail: bool = False) -> None:
        self.available = True
        self.reason: str | None = None
        self.counts = counts
        self.fail = fail

    def measure(self, repo: str | Path, ref: str) -> tuple[int, int]:
        if self.fail:
            raise pc.UnusableInput("cannot measure tokens: broken")
        return self.counts[pc.resolve(repo, ref)]


def patch_counter(monkeypatch: pytest.MonkeyPatch, counter: object) -> None:
    monkeypatch.setattr(pg.pc, "load_token_counter", lambda: counter)


def test_tokens_skipped_never_change_exit(
    gate_env: GateHistory, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    h = gate_env
    patch_counter(
        monkeypatch, pc.TokenCounter(available=False, reason="tiktoken unavailable: absent")
    )
    assert run_gate(h, tokens=True) == 0
    assert "token delta: SKIPPED (tiktoken unavailable: absent)" in capsys.readouterr().out
    monkeypatch.setenv("FAKE_GRADLE_FAIL", "test")
    assert run_gate(h, tokens=True) == 1
    patch_counter(monkeypatch, FakeCounter({}, fail=True))
    monkeypatch.delenv("FAKE_GRADLE_FAIL")
    assert run_gate(h, tokens=True) == 0
    assert "token delta: FAILED (" in capsys.readouterr().out
    out_flag = run_gate(h, tokens=False)
    assert out_flag == 0
    assert "token delta" not in capsys.readouterr().out


def test_token_delta_reported_never_changes_exit(
    gate_env: GateHistory, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    h = gate_env
    counts = {h.sha["F1"]: (150, 4), h.sha["M3"]: (100, 3)}
    patch_counter(monkeypatch, FakeCounter(counts))
    assert run_gate(h, tokens=True) == 0
    assert "token delta (base to head): +50 (head 150 tokens, 4 files)" in capsys.readouterr().out
    monkeypatch.setenv("FAKE_GRADLE_FAIL", "checkstyleMain")
    assert run_gate(h, tokens=True) == 1
    assert "token delta (base to head): +50" in capsys.readouterr().out


def test_json_record_written(
    gate_env: GateHistory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = gate_env
    counts = {h.sha["F1"]: (150, 4), h.sha["M3"]: (100, 3)}
    patch_counter(monkeypatch, FakeCounter(counts))
    target = tmp_path / "out" / "gate.json"
    assert run_gate(h, "--json", str(target), tokens=True) == 0
    rec = json.loads(target.read_text(encoding="utf-8"))
    assert rec["schema_version"] == 1
    assert rec["head"] == "fresh"
    assert rec["head_sha"] == h.sha["F1"]
    assert rec["base"] == "upstream/master"
    assert rec["base_sha"] == h.sha["M3"]
    assert rec["fork_base"] == h.sha["M3"]
    assert rec["anchor"] == "master"
    assert rec["guard"] == {"blocking": [], "notes": []}
    assert rec["rooted_warning"] is None
    assert [s["name"] for s in rec["steps"]] == [
        "build",
        "test",
        "checkstyle",
        "check_tsv",
        "validate_data",
    ]
    assert all(s["status"] == "PASS" and s["rc"] == 0 for s in rec["steps"])
    assert rec["steps"][0]["argv"] == ["./gradlew", "compileJava", "compileTestJava"]
    assert rec["tokens"] == {"delta": 50, "head": 150, "base": 100, "note": None}
    assert rec["exit"] == 0
    assert not list(target.parent.glob("*.tmp"))


def test_json_record_mode_follows_the_umask(gate_env: GateHistory, tmp_path: Path) -> None:
    h = gate_env
    target = tmp_path / "gate.json"
    old = os.umask(0o022)
    try:
        assert run_gate(h, "--json", str(target)) == 0
    finally:
        os.umask(old)
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_json_record_written_on_guard_refusal(gate_env: GateHistory, tmp_path: Path) -> None:
    h = gate_env
    target = tmp_path / "gate.json"
    assert run_gate(h, "--json", str(target), head="gradle_change") == 1
    rec = json.loads(target.read_text(encoding="utf-8"))
    assert rec["guard"]["blocking"] == ["build.gradle"]
    assert rec["steps"] == []
    assert rec["exit"] == 1


def test_gate_steps_run_without_the_callers_credentials(
    gate_env: GateHistory, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = gate_env
    secrets = {
        "GH_TOKEN": "t",
        "GITHUB_TOKEN": "t",
        "SSH_AUTH_SOCK": "/s",
        "AWS_SECRET_ACCESS_KEY": "k",
        "NPM_TOKEN": "n",
    }
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("GRADLE_OPTS", "-Xmx1g")
    seen: list[dict[str, Any]] = []
    real_run = pc.run

    def recording(argv: list[str], **kw: Any) -> object:  # noqa: ANN401 - forwards keyword arguments to pc.run
        if "env" in kw and argv[0] != "git":
            seen.append(kw)
        return real_run(argv, **kw)

    monkeypatch.setattr(pc, "run", recording)
    assert run_gate(h) == 0
    assert len(seen) == len(pg.GRADLE_STEPS) + 2
    for kw in seen:
        env = kw["env"]
        assert kw["kill_group"] is True
        assert not set(secrets) & set(env)
        assert env["GRADLE_OPTS"] == "-Xmx1g"
        assert "PATH" in env
        assert "GIT_DIR" not in env


def test_only_expected_commands_run(gate_env: GateHistory, monkeypatch: pytest.MonkeyPatch) -> None:
    h = gate_env
    calls: list[list[str]] = []
    real_run = pc.run

    def recording(argv: list[str], **kw: Any) -> object:  # noqa: ANN401 - forwards keyword arguments to pc.run
        calls.append([str(a) for a in argv])
        return real_run(argv, **kw)

    monkeypatch.setattr(pc, "run", recording)
    assert run_gate(h) == 0
    wt = stub_calls(h)[0].split(" ", 1)[1]
    gradle_lists = [["./gradlew", *tasks] for _, tasks in pg.GRADLE_STEPS]
    for argv in calls:
        if argv[0] == "git":
            sub = argv[3]
            assert sub in {"rev-parse", "cat-file", "merge-base", "rev-list", "diff", "worktree"}, (
                argv
            )
            if sub == "worktree":
                assert argv[4] in {"add", "remove"}, argv
            continue
        assert (
            argv in gradle_lists
            or argv == [sys.executable, pg.CHECK_TSV, "./src/main/resources"]
            or argv == [sys.executable, str(pg.VALIDATE_DATA), "--plugin", wt]
        ), argv
    flat = " ".join(" ".join(a) for a in calls)
    for banned in (
        "prune",
        "clean",
        "generate",
        "routing-components",
        "teleport_restrictions",
        "config-items",
    ):
        assert banned not in flat


def test_gate_runs_real_validate_data_on_worktree(
    gate_env: GateHistory, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    h = gate_env
    real_path = ROOT / "scripts" / "validate_data.py"
    monkeypatch.setattr(pg, "VALIDATE_DATA", real_path)
    expected_checks = len(real_vd.CHECKS)
    assert expected_checks > 0

    calls: list[list[str]] = []
    real_run = pc.run

    def recording(argv: list[str], **kw: Any) -> object:  # noqa: ANN401 - forwards keyword arguments to pc.run
        calls.append([str(a) for a in argv])
        return real_run(argv, **kw)

    monkeypatch.setattr(pc, "run", recording)
    # The synthetic worktree has no collision map, so the real tool reports
    # findings and its step fails while everything else passes.
    assert run_gate(h) == 1
    out = capsys.readouterr().out
    lint = [a for a in calls if len(a) > 1 and a[1] == str(real_path)]
    assert len(lint) == 1
    assert lint[0][2] == "--plugin"
    assert len(lint[0]) == 4
    assert Path(lint[0][3]).name.startswith("pr-gate-")
    statuses = dict(re.findall(r"^  (\w+)\s+(PASS|FAIL)$", out, re.MULTILINE))
    assert statuses == {
        "build": "PASS",
        "test": "PASS",
        "checkstyle": "PASS",
        "check_tsv": "PASS",
        "validate_data": "FAIL",
    }
    m = re.search(r"Summary: (\d+) findings across (\d+) checks", out)
    assert m, out
    assert int(m.group(1)) > 0
    assert int(m.group(2)) == expected_checks


def test_gate_files_are_clean() -> None:
    assert pc.lint_paths([SCRIPTS / "pr_gate.py", ROOT / "tests" / "test_pr_gate.py"]) == []
