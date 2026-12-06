"""Tests for ``scripts/maintenance.py``.

Every subprocess call goes through the module's single ``run`` seam, so
tests monkeypatch ``mm.run`` (or ``mm.subprocess.run`` for the seam
itself) and redirect ``mm.REPO``/``mm.SUBMODULE`` to ``tmp_path``
subdirs — no test touches the network, the real submodule, or the real
cache.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import maintenance as mm
import validate_data as vd
import verify_seasonal_regions as vsr

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Sequence

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"

# A recorded `run` call: (argv, cwd) or (argv, cwd, timeout).
CwdCall = tuple[list[str], Path | None]
TimedCall = tuple[list[str], Path | None, float | None]


def load_fixture(name: str) -> object:
    return json.loads((FIXTURES / name).read_text())


def cp(cmd: list[str], stdout: str = "", stderr: str = "", rc: int = 0) -> mm.Completed:
    return subprocess.CompletedProcess(cmd, rc, stdout, stderr)


def redirect_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Point the module's path constants at a scratch tree."""
    repo = tmp_path / "repo"
    submodule = repo / "shortest-path"
    submodule.mkdir(parents=True)
    monkeypatch.setattr(mm, "REPO", repo)
    monkeypatch.setattr(mm, "SUBMODULE", submodule)
    return repo, submodule


# ---------- run() seam ----------


def test_run_passes_list_argv_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {}

    def fake_run(cmd: list[str], **kwargs: object) -> mm.Completed:
        calls["cmd"] = cmd
        calls.update(kwargs)
        return cp(cmd)

    monkeypatch.setattr(mm.subprocess, "run", fake_run)
    mm.run(["git", "status"])
    assert isinstance(calls["cmd"], list)
    assert calls["cmd"] == ["git", "status"]
    assert isinstance(calls["timeout"], (int, float))
    assert calls["timeout"] > 0


def test_run_timeout_exits_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], *, timeout: float, **_kwargs: object) -> None:
        raise mm.subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(mm.subprocess, "run", fake_run)
    with pytest.raises(SystemExit):
        mm.run(["git", "status"])


def test_run_missing_command_exits_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], **_kwargs: object) -> None:
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(mm.subprocess, "run", fake_run)
    with pytest.raises(SystemExit) as exc:
        mm.run(["definitely-not-a-real-binary"])
    assert "command not found" in str(exc.value)


def test_run_binary_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {}

    def fake_run(cmd: list[str], **kwargs: object) -> mm.Completed:
        calls.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, b"bytes", b"")

    monkeypatch.setattr(mm.subprocess, "run", fake_run)
    proc = mm.run(["git", "show", "x:y"], binary=True)
    assert proc.stdout == b"bytes"
    # Binary mode must not decode — no text=True may reach the call.
    assert calls.get("text") is not True


# ---------- keys.json patching ----------


def test_patch_keys_json_renames_fields(tmp_path: Path) -> None:
    path = tmp_path / "keys.json"
    path.write_text((FIXTURES / "keys_raw.json").read_text())
    renamed = mm.patch_keys_json(path)
    assert renamed >= 1
    entries = json.loads(path.read_text())
    assert entries == load_fixture("keys_patched.json")
    for entry in entries:
        assert "region" in entry
        assert "keys" in entry
        assert "mapsquare" not in entry
        assert "key" not in entry


def test_patch_keys_json_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "keys.json"
    path.write_text((FIXTURES / "keys_raw.json").read_text())
    assert mm.patch_keys_json(path) >= 1
    after_first = path.read_bytes()
    assert mm.patch_keys_json(path) == 0
    assert path.read_bytes() == after_first


def test_patch_keys_json_rejects_malformed(tmp_path: Path) -> None:
    path = tmp_path / "keys.json"
    # Top-level object instead of a list.
    path.write_text('{"mapsquare": 1, "key": [1, 2, 3, 4]}')
    before = path.read_bytes()
    with pytest.raises(SystemExit):
        mm.patch_keys_json(path)
    assert path.read_bytes() == before
    # List containing a non-dict entry.
    path.write_text('[{"mapsquare": 1, "key": [1, 2, 3, 4]}, 42]')
    before = path.read_bytes()
    with pytest.raises(SystemExit):
        mm.patch_keys_json(path)
    assert path.read_bytes() == before


# ---------- cache subcommand ----------


def test_cache_invokes_download_with_repo_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = redirect_repo(tmp_path, monkeypatch)
    calls = []

    def fake_run(
        cmd: list[str], *, cwd: Path | None = None, timeout: float | None = None, **_kwargs: object
    ) -> mm.Completed:
        calls.append((cmd, cwd, timeout))
        # The script drops ./cache and ./keys.json into its cwd.
        (repo / "cache").mkdir(exist_ok=True)
        (repo / "cache" / "main_file_cache.idx255").write_bytes(b"idx")
        (repo / "keys.json").write_text((FIXTURES / "keys_raw.json").read_text())
        return cp(cmd)

    monkeypatch.setattr(mm, "run", fake_run)
    monkeypatch.setattr(mm, "check_tools", lambda _names: None)
    rc = mm.main(["cache"])
    assert rc == 0
    assert len(calls) == 1
    cmd, cwd, timeout = calls[0]
    assert cmd == [str(repo / "collision-map-update" / "download-latest-cache.sh")]
    assert isinstance(cmd, list)
    assert cwd == repo
    assert timeout > 0
    # The raw fixture keys got patched in place by the subcommand.
    entries = json.loads((repo / "keys.json").read_text())
    assert entries == load_fixture("keys_patched.json")


def test_cache_missing_keys_json_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _ = redirect_repo(tmp_path, monkeypatch)

    def fake_run(cmd: list[str], **_kwargs: object) -> mm.Completed:
        # Download "succeeds" but never produces keys.json.
        return cp(cmd)

    monkeypatch.setattr(mm, "run", fake_run)
    monkeypatch.setattr(mm, "check_tools", lambda _names: None)
    rc = mm.main(["cache"])
    assert rc != 0
    assert "keys.json" in capsys.readouterr().err


def test_cache_empty_dir_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A partial/failed unzip can leave cache/ existing but empty — that
    # must fail the step rather than report green and let every Gradle
    # dumper die inside the JVM later.
    repo, _ = redirect_repo(tmp_path, monkeypatch)

    def fake_run(cmd: list[str], **_kwargs: object) -> mm.Completed:
        (repo / "cache").mkdir(exist_ok=True)
        (repo / "keys.json").write_text((FIXTURES / "keys_raw.json").read_text())
        return cp(cmd)

    monkeypatch.setattr(mm, "run", fake_run)
    monkeypatch.setattr(mm, "check_tools", lambda _names: None)
    rc = mm.main(["cache"])
    assert rc == 1
    assert "empty" in capsys.readouterr().err


def test_cache_download_failure_returns_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _ = redirect_repo(tmp_path, monkeypatch)

    def fake_run(cmd: list[str], **_kwargs: object) -> mm.Completed:
        return cp(cmd, stderr="curl: (6) could not resolve host", rc=22)

    monkeypatch.setattr(mm, "run", fake_run)
    monkeypatch.setattr(mm, "check_tools", lambda _names: None)
    rc = mm.main(["cache"])
    assert rc == 1
    assert "could not resolve host" in capsys.readouterr().err


def test_cache_help_exits_zero() -> None:
    with pytest.raises(SystemExit) as exc:
        mm.main(["cache", "--help"])
    assert exc.value.code == 0


# ---------- collision-map (primary path) ----------


def collision_kind(cmd: list[str]) -> str:
    """Bucket a recorded argv into the pipeline step it represents."""
    if cmd[:4] == ["git", "-C", "shortest-path", "status"]:
        return "status"
    if cmd[:4] == ["git", "-C", "shortest-path", "rev-parse"]:
        return "rev-parse-short" if "--short" in cmd else "rev-parse"
    if cmd[:4] == ["git", "-C", "shortest-path", "fetch"]:
        return "fetch"
    if cmd[:4] == ["git", "-C", "shortest-path", "merge"]:
        return "merge"
    if cmd[:4] == ["git", "-C", "shortest-path", "show"]:
        return "show"
    if cmd[:2] == ["git", "add"]:
        return "add"
    if cmd[:2] == ["git", "commit"]:
        return "commit"
    if cmd[0] == sys.executable:
        return "compare"
    return f"other:{cmd}"


def make_collision_run(
    calls: list[list[str]],
    *,
    status_out: str = "",
    heads: Sequence[str] = ("oldsha", "newsha"),
    fetch_rc: int = 0,
    merge_rc: int = 0,
    show_bytes: bytes = b"ZIPBYTES",
    show_rc: int = 0,
    show_stderr: bytes = b"",
    diff_stdout: str = "EDGE TOTALS\n",
    diff_rc: int = 0,
    short: str = "newsha1",
    add_rc: int = 0,
    commit_rc: int = 0,
) -> Callable[..., mm.Completed]:
    """Fake mm.run for the primary submodule-bump path."""
    remaining = list(heads)

    def fake_run(cmd: list[str], *, binary: bool = False, **_kwargs: object) -> mm.Completed:
        calls.append(list(cmd))
        kind = collision_kind(cmd)
        if kind == "status":
            return cp(cmd, status_out)
        if kind == "rev-parse":
            head = remaining.pop(0) if len(remaining) > 1 else remaining[0]
            return cp(cmd, head)
        if kind == "rev-parse-short":
            return cp(cmd, short)
        if kind == "fetch":
            return cp(cmd, rc=fetch_rc)
        if kind == "merge":
            return cp(cmd, stderr="fatal: Not possible to fast-forward", rc=merge_rc)
        if kind == "show":
            assert binary is True, "git show of a zip must be binary"
            return subprocess.CompletedProcess(cmd, show_rc, show_bytes, show_stderr)
        if kind == "add":
            return cp(cmd, stderr="add failed", rc=add_rc)
        if kind == "commit":
            return cp(cmd, stderr="hook declined the commit", rc=commit_rc)
        if kind == "compare":
            return cp(cmd, diff_stdout, rc=diff_rc)
        raise AssertionError(f"unexpected argv: {cmd}")

    return fake_run


def test_collision_map_bump_diff_sequence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, submodule = redirect_repo(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(mm, "run", make_collision_run(calls, heads=["oldsha0000", "newsha1111"]))
    rc = mm.main(["collision-map"])
    assert rc == 0
    assert [collision_kind(c) for c in calls] == [
        "status",
        "rev-parse",
        "fetch",
        "merge",
        "rev-parse",
        "show",
        "compare",
    ]
    show = calls[5]
    assert show[3] == "show"
    assert show[4] == "oldsha0000:src/main/resources/collision-map.zip"
    old_zip = repo / "build" / "old-collision-map.zip"
    assert old_zip.read_bytes() == b"ZIPBYTES"
    compare = calls[6]
    assert compare[1].endswith("compare_collision_maps.py")
    assert compare[2] == str(old_zip)
    assert compare[3] == str(submodule / "src" / "main" / "resources" / "collision-map.zip")
    assert "EDGE TOTALS" in capsys.readouterr().out


def test_collision_map_already_up_to_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _ = redirect_repo(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(mm, "run", make_collision_run(calls, heads=["samesha", "samesha"]))
    rc = mm.main(["collision-map"])
    assert rc == 0
    kinds = [collision_kind(c) for c in calls]
    assert kinds == ["status", "rev-parse", "fetch", "merge", "rev-parse"]
    assert "show" not in kinds
    assert "compare" not in kinds
    assert "up to date" in capsys.readouterr().out


def test_collision_map_dirty_worktree_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, _ = redirect_repo(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(mm, "run", make_collision_run(calls, status_out=" M file"))
    with pytest.raises(SystemExit):
        mm.main(["collision-map"])
    kinds = [collision_kind(c) for c in calls]
    assert kinds == ["status"]


def test_collision_map_diverged_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _ = redirect_repo(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(mm, "run", make_collision_run(calls, merge_rc=128))
    rc = mm.main(["collision-map"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "merge or rebase" in err


def test_collision_map_show_failure_with_bytes_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # binary=True captures stderr as bytes — the diagnostic path must
    # decode it and return 1, not crash on a TypeError.
    _repo, _ = redirect_repo(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(
        mm, "run", make_collision_run(calls, show_rc=128, show_stderr=b"fatal: path does not exist")
    )
    rc = mm.main(["collision-map"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "could not extract collision-map.zip" in err
    assert "fatal: path does not exist" in err
    kinds = [collision_kind(c) for c in calls]
    assert "compare" not in kinds


def test_collision_map_commit_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo, _ = redirect_repo(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(mm, "run", make_collision_run(calls, short="abc1234"))
    rc = mm.main(["collision-map", "--commit"])
    assert rc == 0
    kinds = [collision_kind(c) for c in calls]
    assert kinds[-3:] == ["rev-parse-short", "add", "commit"]
    add = calls[-2]
    commit = calls[-1]
    assert add == ["git", "add", "shortest-path"]
    assert commit == ["git", "commit", "-m", "chore: update shortest-path submodule to abc1234"]


def test_collision_map_commit_failures_return_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A failed `git add` or `git commit` (hook, git error) must
    # surface — an unchecked failure silently loses the gitlink bump.
    failures: tuple[dict[str, Any], ...] = ({"add_rc": 1}, {"commit_rc": 1})
    for i, kwargs in enumerate(failures):
        _repo, _ = redirect_repo(tmp_path / str(i), monkeypatch)
        calls = []
        monkeypatch.setattr(mm, "run", make_collision_run(calls, **kwargs))
        rc = mm.main(["collision-map", "--commit"])
        assert rc == 1
        assert "failed" in capsys.readouterr().err


def test_collision_map_no_commit_prints_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _ = redirect_repo(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(mm, "run", make_collision_run(calls))
    rc = mm.main(["collision-map"])
    assert rc == 0
    kinds = [collision_kind(c) for c in calls]
    assert "add" not in kinds
    assert "commit" not in kinds
    out = capsys.readouterr().out
    assert "git add shortest-path" in out
    assert "chore: update shortest-path submodule" in out


# ---------- collision-map --local (fallback pipeline) ----------


def local_kind(cmd: list[str]) -> str:
    """Bucket a recorded argv into the local-pipeline step it represents."""
    if cmd[:4] == ["git", "-C", "shortest-path", "rev-parse"]:
        return "upstream" if "@{u}" in cmd else "branch"
    if cmd[:4] == ["git", "-C", "shortest-path", "status"]:
        return "status"
    if cmd[0].endswith("download-latest-cache.sh"):
        return "download"
    if cmd[:2] == ["git", "clone"]:
        return "clone"
    if cmd[:2] == ["git", "-C"] and "fetch" in cmd:
        return "fetch"
    if cmd[:2] == ["git", "-C"] and "reset" in cmd:
        return "reset"
    if cmd[:3] == ["git", "apply", "--check"]:
        return "apply-check"
    if cmd[:3] == ["git", "apply", "--reverse"]:
        return "apply-reverse-check"
    if cmd[:2] == ["git", "apply"]:
        return "apply"
    if cmd[0].endswith("gradlew") and "routingComponents" in cmd:
        return "routingComponents"
    if cmd[0].endswith("gradlew") and "routingCuts" in cmd:
        return "routingCuts"
    if cmd[0].endswith("gradlew"):
        return "shadowJar"
    if cmd[0] == "java":
        return "java"
    if cmd[0] == "zip":
        return "zip"
    if cmd[0] == sys.executable:
        return "compare"
    return f"other:{cmd}"


def make_local_run(
    repo: Path,
    calls: list[CwdCall],
    *,
    branch: str = "maint-x",
    upstream: str = "origin/maint-x",
    upstream_rc: int = 0,
    status_out: str = "",
    download_rc: int = 0,
    fetch_rc: int = 0,
    reset_rc: int = 0,
    clone_rc: int = 0,
    apply_check_rc: int = 0,
    reverse_check_rc: int = 1,
    apply_rc: int = 0,
    shadow_rc: int = 0,
    java_rc: int = 0,
    zip_rc: int = 0,
    cuts_rc: int = 0,
    components_rc: int = 0,
    diff_stdout: str = "EDGE TOTALS\n",
) -> Callable[..., mm.Completed]:
    """Build a fake mm.run for the --local pipeline.

    It fabricates the filesystem effects each step would produce under the tmp repo.
    """
    runelite = repo / "build" / "runelite-work" / "runelite"
    cache_mod = runelite / "cache"

    def fake_run(cmd: list[str], *, cwd: Path | None = None, **_kwargs: object) -> mm.Completed:
        calls.append((list(cmd), cwd))
        kind = local_kind(cmd)
        if kind == "branch":
            return cp(cmd, branch)
        if kind == "upstream":
            return cp(
                cmd,
                upstream if upstream_rc == 0 else "",
                "" if upstream_rc == 0 else "no upstream",
                rc=upstream_rc,
            )
        if kind == "status":
            return cp(cmd, status_out)
        if kind == "download":
            (repo / "cache").mkdir(exist_ok=True)
            (repo / "cache" / "main_file_cache.idx255").write_bytes(b"idx")
            (repo / "keys.json").write_text((FIXTURES / "keys_raw.json").read_text())
            return cp(cmd, rc=download_rc)
        if kind == "clone":
            if clone_rc == 0:
                target = Path(cmd[-1])
                (target / "cache" / "src" / "main" / "java" / "net" / "runelite" / "cache").mkdir(
                    parents=True
                )
                (target / ".git").mkdir()
            return cp(cmd, stderr="clone failed", rc=clone_rc)
        if kind == "fetch":
            return cp(cmd, stderr="fetch failed", rc=fetch_rc)
        if kind == "reset":
            return cp(cmd, stderr="reset failed", rc=reset_rc)
        if kind == "apply-check":
            return cp(cmd, stderr="patch does not apply", rc=apply_check_rc)
        if kind == "apply-reverse-check":
            return cp(cmd, rc=reverse_check_rc)
        if kind == "apply":
            return cp(cmd, stderr="apply failed", rc=apply_rc)
        if kind == "shadowJar":
            libs = cache_mod / "build" / "libs"
            libs.mkdir(parents=True, exist_ok=True)
            (libs / "cache-1.0-all.jar").write_bytes(b"JAR")
            return cp(cmd, rc=shadow_rc)
        if kind == "java":
            return cp(cmd, rc=java_rc)
        if kind == "zip":
            assert cwd is not None
            Path(cwd, "collision-map.zip").write_bytes(b"NEWZIP")
            return cp(cmd, rc=zip_rc)
        if kind == "routingCuts":
            for arg in cmd:
                if arg.startswith("-ProutingCutsOutput="):
                    out = Path(arg.split("=", 1)[1])
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(b"CUTS")
            return cp(cmd, rc=cuts_rc)
        if kind == "routingComponents":
            return cp(cmd, stderr="components failed", rc=components_rc)
        if kind == "compare":
            return cp(cmd, diff_stdout)
        raise AssertionError(f"unexpected argv: {cmd}")

    return fake_run


def prepare_local(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    cache_ready: bool = True,
    existing_zip: bool = True,
    new_layout: bool = False,
    **run_kwargs: Any,  # noqa: ANN401 - forwarded to the fake-run factory's typed keywords
) -> tuple[Path, Path, list[CwdCall]]:
    """Set up the common --local test state.

    That is a redirected repo, a stubbed tool check and the fake
    run seam.  Returns (repo, submodule, calls).
    """
    repo, submodule = redirect_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(mm, "check_tools", lambda _names: None)
    # The pipeline copies real inputs out of collision-map-update/ —
    # mirror the directory into the scratch repo.
    shutil.copytree(ROOT / "collision-map-update", repo / "collision-map-update")
    resources = submodule / "src" / "main" / "resources"
    resources.mkdir(parents=True)
    if existing_zip:
        (resources / "collision-map.zip").write_bytes(b"OLDZIP")
    if new_layout:
        # The plugin keeps its cuts in the test resources once the
        # routing component layer ships.
        test_resources = submodule / "src" / "test" / "resources"
        test_resources.mkdir(parents=True)
        (test_resources / "routing-cuts.bin").write_bytes(b"CUTS")
    if cache_ready:
        (repo / "cache").mkdir()
        (repo / "keys.json").write_text((FIXTURES / "keys_patched.json").read_text())
    calls = []
    monkeypatch.setattr(mm, "run", make_local_run(repo, calls, **run_kwargs))
    # The write path regenerates routing-cuts.bin via KaHIP's
    # node_separator — give the tests a fake one on PATH by default.
    fakebin = tmp_path / "bin"
    fakebin.mkdir(exist_ok=True)
    separator = fakebin / "node_separator"
    separator.write_bytes(b"")
    separator.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}:{os.environ['PATH']}")
    return repo, submodule, calls


def test_collision_map_local_sequence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Cache absent -> the pipeline downloads it first; existing
    # submodule zip -> snapshotted as the diff baseline.
    repo, submodule, calls = prepare_local(tmp_path, monkeypatch, cache_ready=False)
    rc = mm.main(["collision-map", "--local"])
    assert rc == 0
    kinds = [local_kind(c) for c, _ in calls]
    assert kinds == [
        "branch",
        "upstream",
        "status",
        "download",
        "clone",
        "apply-check",
        "apply",
        "shadowJar",
        "java",
        "zip",
        "routingCuts",
        "compare",
    ]

    runelite = repo / "build" / "runelite-work" / "runelite"
    build = repo / "build"
    # Clone argv and every scratch path live under build/.
    clone = next(c for c, _ in calls if local_kind(c) == "clone")
    assert clone[:4] == ["git", "clone", "--depth", "1"]
    assert clone[4] == "https://github.com/runelite/runelite"
    assert clone[5] == str(runelite)

    gradle = next(c for c, _ in calls if local_kind(c) == "shadowJar")
    assert gradle == [
        str(runelite / "gradlew"),
        ":cache:shadowJar",
        "-x",
        "test",
        "--dependency-verification=off",
    ]
    gradle_cwd = next(w for c, w in calls if local_kind(c) == "shadowJar")
    assert gradle_cwd == runelite

    java = next(c for c, _ in calls if local_kind(c) == "java")
    assert java[:3] == ["java", "-jar", str(build / "cache.jar")]
    assert str(build / "collision-output") in java

    # The new zip landed in the submodule; the old one was preserved.
    new_zip = submodule / "src" / "main" / "resources" / "collision-map.zip"
    assert new_zip.read_bytes() == b"NEWZIP"
    assert (build / "old-collision-map.zip").read_bytes() == b"OLDZIP"
    compare = next(c for c, _ in calls if local_kind(c) == "compare")
    assert compare[2] == str(build / "old-collision-map.zip")
    assert compare[3] == str(new_zip)
    assert "EDGE TOTALS" in capsys.readouterr().out


def test_collision_map_local_regenerates_routing_cuts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The write path must run routingCuts after the zip lands so the
    # committed cuts fingerprint stays in sync with the new map.
    _repo, submodule, calls = prepare_local(tmp_path, monkeypatch)
    rc = mm.main(["collision-map", "--local"])
    assert rc == 0
    cuts = next(c for c, _ in calls if local_kind(c) == "routingCuts")
    assert cuts[1] == "routingCuts"
    assert str(submodule / "src" / "main" / "resources" / "routing-cuts.bin") in cuts[3]
    assert "node_separator" in cuts[2]


def test_collision_map_local_requires_separator_for_cuts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without KaHIP's node_separator the write path must fail rather
    # than land a map whose committed cuts fingerprint is stale.
    _repo, _submodule, calls = prepare_local(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", "/nonexistent")
    rc = mm.main(["collision-map", "--local"])
    assert rc == 1
    assert "routingCuts" not in [local_kind(c) for c, _ in calls]


def test_collision_map_local_skip_cuts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # --skip-cuts bypasses KaHIP but warns about the stale artifact.
    _repo, _submodule, calls = prepare_local(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", "/nonexistent")
    rc = mm.main(["collision-map", "--local", "--skip-cuts"])
    assert rc == 0
    assert "routingCuts" not in [local_kind(c) for c, _ in calls]
    assert "stale" in capsys.readouterr().err


NEW_LAYOUT_KINDS = [
    "branch",
    "upstream",
    "status",
    "download",
    "clone",
    "apply-check",
    "apply",
    "shadowJar",
    "java",
    "zip",
    "routingCuts",
    "routingComponents",
    "compare",
]


def test_collision_map_local_new_layout_sequence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With the cuts in src/test/resources the layer is regenerated
    # right after the cuts and before the comparison.
    _repo, submodule, calls = prepare_local(
        tmp_path, monkeypatch, cache_ready=False, new_layout=True
    )
    rc = mm.main(["collision-map", "--local"])
    assert rc == 0
    assert [local_kind(c) for c, _ in calls] == NEW_LAYOUT_KINDS
    cuts = next(c for c, _ in calls if local_kind(c) == "routingCuts")
    assert cuts[3] == (
        "-ProutingCutsOutput=" + str(submodule / "src" / "test" / "resources" / "routing-cuts.bin")
    )
    assert not (submodule / "src" / "main" / "resources" / "routing-cuts.bin").exists()


def test_collision_map_local_new_layout_without_cuts_file_keeps_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A checkout that lost its cuts file is still the new layout: the
    # committed layer marks it, so the cuts are rewritten under
    # src/test/resources and no stray copy lands in the jar's
    # resources.
    _repo, submodule, calls = prepare_local(tmp_path, monkeypatch, new_layout=True)
    test_cuts = submodule / "src" / "test" / "resources" / "routing-cuts.bin"
    test_cuts.unlink()
    (submodule / "src" / "main" / "resources" / "routing-components.bin").write_bytes(b"LAYER")
    rc = mm.main(["collision-map", "--local"])
    assert rc == 0
    cuts = next(c for c, _ in calls if local_kind(c) == "routingCuts")
    assert cuts[3] == "-ProutingCutsOutput=" + str(test_cuts)
    assert test_cuts.is_file()
    assert not (submodule / "src" / "main" / "resources" / "routing-cuts.bin").exists()
    assert "routingComponents" in [local_kind(c) for c, _ in calls]


def test_collision_map_local_skip_cuts_without_cuts_file_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # --skip-cuts relies on the committed cuts; a missing file must
    # fail clearly instead of silently dropping the component layer.
    _repo, submodule, calls = prepare_local(tmp_path, monkeypatch, new_layout=True)
    (submodule / "src" / "test" / "resources" / "routing-cuts.bin").unlink()
    (submodule / "src" / "main" / "resources" / "routing-components.bin").write_bytes(b"LAYER")
    rc = mm.main(["collision-map", "--local", "--skip-cuts"])
    assert rc == 1
    assert "routing-cuts.bin not found" in capsys.readouterr().err
    assert "routingComponents" not in [local_kind(c) for c, _ in calls]


def test_collision_map_local_regenerates_routing_components(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, submodule, calls = prepare_local(tmp_path, monkeypatch, new_layout=True)
    rc = mm.main(["collision-map", "--local"])
    assert rc == 0
    argv, cwd = next((c, w) for c, w in calls if local_kind(c) == "routingComponents")
    assert argv[0] == str(repo / "gradlew")
    assert argv[1] == "routingComponents"
    assert (
        "-ProutingCutsFile=" + str(submodule / "src" / "test" / "resources" / "routing-cuts.bin")
        in argv
    )
    assert (
        "-ProutingComponentsOutput="
        + str(submodule / "src" / "main" / "resources" / "routing-components.bin")
        in argv
    )
    assert cwd == repo
    assert "routing-components.bin regenerated" in capsys.readouterr().out


def test_collision_map_local_skip_cuts_still_regenerates_components(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The layer must match whatever cuts are committed, so it is
    # rebuilt even when the cuts are not.
    _repo, _submodule, calls = prepare_local(tmp_path, monkeypatch, new_layout=True)
    monkeypatch.setenv("PATH", "/nonexistent")
    rc = mm.main(["collision-map", "--local", "--skip-cuts"])
    assert rc == 0
    kinds = [local_kind(c) for c, _ in calls]
    assert "routingCuts" not in kinds
    assert kinds.index("routingComponents") < kinds.index("compare")
    assert "stale" in capsys.readouterr().err


def test_collision_map_local_components_failure_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _submodule, calls = prepare_local(
        tmp_path, monkeypatch, new_layout=True, components_rc=1
    )
    rc = mm.main(["collision-map", "--local"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "routingComponents failed" in captured.err
    assert "components failed" in captured.err
    assert "compare" not in [local_kind(c) for c, _ in calls]


def test_compare_only_new_layout_skips_regeneration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, _submodule, calls = prepare_local(tmp_path, monkeypatch, new_layout=True)
    rc = mm.main(["collision-map", "--local", "--compare-only"])
    assert rc == 0
    kinds = [local_kind(c) for c, _ in calls]
    assert "routingCuts" not in kinds
    assert "routingComponents" not in kinds


def test_collision_map_local_cleans_stale_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Leftovers in collision-output — including a stale zip, which
    # `zip -r` would update rather than recreate — must not survive
    # into the artifact moved into the submodule.
    repo, submodule, _ = prepare_local(tmp_path, monkeypatch)
    output_dir = repo / "build" / "collision-output"
    output_dir.mkdir(parents=True)
    (output_dir / "stale.bin").write_bytes(b"STALE")
    (output_dir / "collision-map.zip").write_bytes(b"STALEZIP")
    rc = mm.main(["collision-map", "--local"])
    assert rc == 0
    assert not (output_dir / "stale.bin").exists()
    new_zip = submodule / "src" / "main" / "resources" / "collision-map.zip"
    assert new_zip.read_bytes() == b"NEWZIP"


def test_collision_map_local_checks_tools_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # git/java/zip are required up front — a missing binary must abort
    # before the submodule gates, not crash mid-pipeline.
    _repo, _, _ = prepare_local(tmp_path, monkeypatch)
    seen = []
    monkeypatch.setattr(mm, "check_tools", seen.append)
    rc = mm.main(["collision-map", "--local"])
    assert rc == 0
    assert seen == [["git", "java", "zip"]]


def test_collision_map_local_missing_tool_aborts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, _, calls = prepare_local(tmp_path, monkeypatch)

    def missing(names: list[str]) -> None:
        raise SystemExit(f"missing required tools: {names[0]}")

    monkeypatch.setattr(mm, "check_tools", missing)
    with pytest.raises(SystemExit):
        mm.main(["collision-map", "--local"])
    # The tool gate runs before any subprocess call.
    assert calls == []


def test_collision_map_local_refuses_master(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, _, calls = prepare_local(tmp_path, monkeypatch, branch="master")
    with pytest.raises(SystemExit):
        mm.main(["collision-map", "--local"])
    kinds = [local_kind(c) for c, _ in calls]
    assert kinds == ["branch"]


def test_collision_map_local_refuses_detached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, _, calls = prepare_local(tmp_path, monkeypatch, branch="HEAD")
    with pytest.raises(SystemExit):
        mm.main(["collision-map", "--local"])
    kinds = [local_kind(c) for c, _ in calls]
    assert kinds == ["branch"]


def test_collision_map_local_refuses_upstream_tracking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, _, calls = prepare_local(tmp_path, monkeypatch, upstream="upstream/master")
    with pytest.raises(SystemExit):
        mm.main(["collision-map", "--local"])
    kinds = [local_kind(c) for c, _ in calls]
    assert kinds == ["branch", "upstream"]
    assert "clone" not in kinds
    assert "download" not in kinds


def test_collision_map_local_no_upstream_warns_but_allows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, calls = prepare_local(tmp_path, monkeypatch, upstream_rc=1, existing_zip=False)
    rc = mm.main(["collision-map", "--local"])
    assert rc == 0
    assert "no upstream" in capsys.readouterr().err
    kinds = [local_kind(c) for c, _ in calls]
    assert "clone" in kinds


def test_collision_map_local_existing_clone_refreshed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, calls = prepare_local(tmp_path, monkeypatch, existing_zip=False)
    runelite = repo / "build" / "runelite-work" / "runelite"
    cache_mod = runelite / "cache"
    (cache_mod / "src" / "main" / "java" / "net" / "runelite" / "cache").mkdir(parents=True)
    (runelite / ".git").mkdir()
    rc = mm.main(["collision-map", "--local"])
    assert rc == 0
    kinds = [local_kind(c) for c, _ in calls]
    assert "clone" not in kinds
    assert "fetch" in kinds
    assert "reset" in kinds
    assert kinds.index("fetch") < kinds.index("reset") < kinds.index("apply-check")


def test_collision_map_local_existing_clone_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # An unchecked fetch/reset builds whatever the clone happens to
    # hold — each failure must abort the pipeline with a diagnostic.
    failures: tuple[dict[str, Any], ...] = ({"fetch_rc": 128}, {"reset_rc": 128})
    for i, kwargs in enumerate(failures):
        repo, _, calls = prepare_local(tmp_path / str(i), monkeypatch, existing_zip=False, **kwargs)
        runelite = repo / "build" / "runelite-work" / "runelite"
        (runelite / ".git").mkdir(parents=True)
        rc = mm.main(["collision-map", "--local"])
        assert rc == 1
        assert "failed" in capsys.readouterr().err
        kinds = [local_kind(c) for c, _ in calls]
        assert "shadowJar" not in kinds
        assert "java" not in kinds


def test_collision_map_local_clone_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, calls = prepare_local(tmp_path, monkeypatch, existing_zip=False, clone_rc=128)
    rc = mm.main(["collision-map", "--local"])
    assert rc == 1
    assert "git clone of runelite failed" in capsys.readouterr().err
    kinds = [local_kind(c) for c, _ in calls]
    # The pipeline must stop before copying the dumper into a
    # nonexistent tree.
    assert "apply-check" not in kinds
    assert "shadowJar" not in kinds


def test_collision_map_local_apply_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, calls = prepare_local(tmp_path, monkeypatch, existing_zip=False, apply_rc=1)
    rc = mm.main(["collision-map", "--local"])
    assert rc == 1
    assert "git apply" in capsys.readouterr().err
    kinds = [local_kind(c) for c, _ in calls]
    assert "shadowJar" not in kinds


def test_collision_map_local_patch_already_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, calls = prepare_local(
        tmp_path, monkeypatch, existing_zip=False, apply_check_rc=1, reverse_check_rc=0
    )
    rc = mm.main(["collision-map", "--local"])
    assert rc == 0
    kinds = [local_kind(c) for c, _ in calls]
    assert "apply-check" in kinds
    assert "apply-reverse-check" in kinds
    assert "apply" not in kinds
    assert "shadowJar" in kinds
    assert "already applied" in capsys.readouterr().out


def test_collision_map_local_old_zip_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _submodule, calls = prepare_local(tmp_path, monkeypatch)
    rc = mm.main(["collision-map", "--local"])
    assert rc == 0
    old_zip = repo / "build" / "old-collision-map.zip"
    assert old_zip.read_bytes() == b"OLDZIP"
    compare = next(c for c, _ in calls if local_kind(c) == "compare")
    assert compare[2] == str(old_zip)


def test_collision_map_local_no_baseline_no_diff_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # With no prior collision-map.zip there is no diff — the closing
    # message must not claim there is one.
    _repo, _, calls = prepare_local(tmp_path, monkeypatch, existing_zip=False)
    rc = mm.main(["collision-map", "--local"])
    assert rc == 0
    kinds = [local_kind(c) for c, _ in calls]
    assert "compare" not in kinds
    out = capsys.readouterr().out
    assert "no previous collision-map.zip" in out
    assert "review the diff" not in out


def test_collision_map_local_missing_cache_downloads_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, _, calls = prepare_local(tmp_path, monkeypatch, cache_ready=False, existing_zip=False)
    rc = mm.main(["collision-map", "--local"])
    assert rc == 0
    kinds = [local_kind(c) for c, _ in calls]
    assert kinds.index("download") < kinds.index("clone")


def test_compare_only_skips_write_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # On master with a dirty worktree plain --local refuses at the
    # first gate; --compare-only writes nothing into the submodule so
    # the write-branch/clean-worktree gates do not apply.
    _repo, _, calls = prepare_local(
        tmp_path / "plain", monkeypatch, branch="master", status_out=" M dirty.tsv"
    )
    with pytest.raises(SystemExit):
        mm.main(["collision-map", "--local"])
    assert [local_kind(c) for c, _ in calls] == ["branch"]

    _repo, _, calls = prepare_local(
        tmp_path / "compare", monkeypatch, branch="master", status_out=" M dirty.tsv"
    )
    rc = mm.main(["collision-map", "--local", "--compare-only"])
    assert rc == 0
    kinds = [local_kind(c) for c, _ in calls]
    assert "branch" not in kinds
    assert "status" not in kinds


def test_compare_only_diverts_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The regenerated zip lands under build/ — the submodule artifact
    # stays byte-identical.
    repo, submodule, _calls = prepare_local(tmp_path, monkeypatch)
    rc = mm.main(["collision-map", "--local", "--compare-only"])
    assert rc == 0
    new_zip = submodule / "src" / "main" / "resources" / "collision-map.zip"
    assert new_zip.read_bytes() == b"OLDZIP"
    staged = repo / "build" / "validate-collision-map.zip"
    assert staged.read_bytes() == b"NEWZIP"


def test_compare_only_diffs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _, calls = prepare_local(tmp_path, monkeypatch)
    rc = mm.main(["collision-map", "--local", "--compare-only"])
    assert rc == 0
    build = repo / "build"
    compare = next(c for c, _ in calls if local_kind(c) == "compare")
    assert compare[2] == str(build / "old-collision-map.zip")
    assert compare[3] == str(build / "validate-collision-map.zip")
    out = capsys.readouterr().out
    assert "EDGE TOTALS" in out
    assert "compare-only" in out
    # Advisory wording — never a commit/PR instruction.
    assert "commit on your origin" not in out


def test_local_compare_failure_returns_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A crashed comparator must not read as a clean diff — the
    # "review the diff" wording must never print.
    _repo, _, _calls = prepare_local(tmp_path, monkeypatch)
    inner = mm.run

    def fake_run(
        cmd: list[str],
        *,
        cwd: Path | None = None,
        timeout: int = mm.SCRIPT_TIMEOUT_SECONDS,
        binary: bool = False,
        stream: bool = False,
        on_line: Callable[[str], bool] | None = None,
    ) -> mm.Completed:
        proc = inner(cmd, cwd=cwd, timeout=timeout, binary=binary, stream=stream, on_line=on_line)
        if local_kind(cmd) == "compare":
            proc = cp(cmd, proc.stdout, "comparator blew up", rc=1)
        return proc

    monkeypatch.setattr(mm, "run", fake_run)
    rc = mm.main(["collision-map", "--local", "--compare-only"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "comparator blew up" in captured.err
    assert "review the diff" not in captured.out
    assert "compare-only: regenerated" not in captured.out


def test_compare_only_no_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, calls = prepare_local(tmp_path, monkeypatch, existing_zip=False)
    rc = mm.main(["collision-map", "--local", "--compare-only"])
    assert rc == 0
    kinds = [local_kind(c) for c, _ in calls]
    assert "compare" not in kinds
    out = capsys.readouterr().out
    assert "no committed baseline" in out
    assert "commit" not in out.split("baseline", 1)[-1]


def test_compare_only_requires_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _ = redirect_repo(tmp_path, monkeypatch)
    calls = []

    def fake_run(cmd: list[str], **_kwargs: object) -> None:
        calls.append(list(cmd))
        raise AssertionError(f"unexpected argv: {cmd}")

    monkeypatch.setattr(mm, "run", fake_run)
    rc = mm.main(["collision-map", "--compare-only"])
    assert rc == 1
    assert "requires --local" in capsys.readouterr().err
    assert calls == []


def test_local_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Plain --local is identical: gates enforced, the zip lands in the
    # submodule, and the closing wording points at the commit.
    repo, submodule, calls = prepare_local(tmp_path, monkeypatch)
    rc = mm.main(["collision-map", "--local"])
    assert rc == 0
    kinds = [local_kind(c) for c, _ in calls]
    assert kinds[:3] == ["branch", "upstream", "status"]
    new_zip = submodule / "src" / "main" / "resources" / "collision-map.zip"
    assert new_zip.read_bytes() == b"NEWZIP"
    assert not (repo / "build" / "validate-collision-map.zip").exists()
    assert "commit on your origin" in capsys.readouterr().out


# ---------- regions + bank subcommands ----------


def write_gate_kind(cmd: list[str]) -> str:
    """Bucket a recorded argv into the write-gate probe it answers."""
    if cmd[:4] == ["git", "-C", "shortest-path", "rev-parse"]:
        return "upstream" if "@{u}" in cmd else "branch"
    if cmd[:4] == ["git", "-C", "shortest-path", "status"]:
        return "status"
    return f"other:{cmd}"


def make_dump_run(
    repo: Path,
    calls: list[TimedCall],
    *,
    branch: str = "maint-x",
    upstream: str = "origin/maint-x",
    upstream_rc: int = 0,
    status_out: str = "",
    league_rc: int = 0,
    f2p_rc: int = 0,
    bank_rc: int = 0,
    script_rc: int = 0,
    script_stdout: str = "",
) -> Callable[..., mm.Completed]:
    """Build a fake mm.run for the regions/bank subcommands.

    It answers the write-gate git probes and fabricates each dumper's build/ output.
    """

    def fake_run(
        cmd: list[str], *, cwd: Path | None = None, timeout: float | None = None, **_kwargs: object
    ) -> mm.Completed:
        calls.append((list(cmd), cwd, timeout))
        kind = write_gate_kind(cmd)
        if kind == "branch":
            return cp(cmd, branch)
        if kind == "upstream":
            return cp(
                cmd,
                upstream if upstream_rc == 0 else "",
                "" if upstream_rc == 0 else "no upstream",
                rc=upstream_rc,
            )
        if kind == "status":
            return cp(cmd, status_out)
        if cmd[:2] == ["./gradlew", "leagueRegionDump"]:
            out = repo / "build" / "league-regions"
            out.mkdir(parents=True, exist_ok=True)
            (out / "regions.tsv").write_text("1\tVARLAMORE\n")
            return cp(cmd, "league dump ok", rc=league_rc)
        if cmd[:2] == ["./gradlew", "f2pRegionDump"]:
            out = repo / "build" / "f2p-regions"
            out.mkdir(parents=True, exist_ok=True)
            (out / "regions.tsv").write_text("2\tF2P\n")
            return cp(cmd, "f2p dump ok", rc=f2p_rc)
        if cmd[:2] == ["./gradlew", "bankTileDump"]:
            out = repo / "build" / "bank-tiles"
            out.mkdir(parents=True, exist_ok=True)
            (out / "bank_tile_placements.tsv").write_text("P\tL\n")
            return cp(cmd, "bank dump ok", rc=bank_rc)
        if cmd[0] == sys.executable:
            return cp(cmd, script_stdout, rc=script_rc)
        raise AssertionError(f"unexpected argv: {cmd}")

    return fake_run


def prepare_dump_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    cache_ready: bool = True,
    f2p_resources: bool = False,
    f2p_java: bool = False,
    **run_kwargs: Any,  # noqa: ANN401 - forwarded to the fake-run factory's typed keywords
) -> tuple[Path, Path, list[TimedCall]]:
    """Set up the common regions/bank test state.

    That is a redirected repo with cache + keys and
    the submodule's existing leagues/ resource dir.  Returns
    (repo, submodule, calls).
    """
    repo, submodule = redirect_repo(tmp_path, monkeypatch)
    if cache_ready:
        (repo / "cache").mkdir()
        (repo / "keys.json").write_text((FIXTURES / "keys_patched.json").read_text())
    resources = submodule / "src" / "main" / "resources"
    (resources / "leagues").mkdir(parents=True)
    (resources / "leagues" / "regions.tsv").write_text("OLD\n")
    if f2p_resources:
        (resources / "f2p").mkdir(parents=True)
    if f2p_java:
        pkg = submodule / "src" / "main" / "java" / "shortestpath" / "f2p"
        pkg.mkdir(parents=True)
        (pkg / "F2pRegionChecker.java").write_text("class F2pRegionChecker {}\n")
    calls = []
    monkeypatch.setattr(mm, "run", make_dump_run(repo, calls, **run_kwargs))
    return repo, submodule, calls


def gradle_calls(calls: list[TimedCall]) -> list[list[str]]:
    return [c for c, _, _ in calls if c[0] == "./gradlew"]


def test_regions_invokes_both_dumps_sequentially(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, calls = prepare_dump_repo(tmp_path, monkeypatch)
    rc = mm.main(["regions"])
    assert rc == 0
    dumps = gradle_calls(calls)
    assert dumps == [
        [
            "./gradlew",
            "leagueRegionDump",
            f"-PleagueRegionsCacheDir={repo / 'cache'}",
            f"-PleagueRegionsXteaPath={repo / 'keys.json'}",
        ],
        [
            "./gradlew",
            "f2pRegionDump",
            f"-Pf2pRegionsCacheDir={repo / 'cache'}",
            f"-Pf2pRegionsXteaPath={repo / 'keys.json'}",
        ],
    ]
    for cmd, cwd, timeout in calls:
        if cmd[0] == "./gradlew":
            assert cwd == repo
            assert timeout == mm.GRADLE_TIMEOUT_SECONDS


def test_regions_copies_leagues_unconditionally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, submodule, _calls = prepare_dump_repo(tmp_path, monkeypatch)
    rc = mm.main(["regions"])
    assert rc == 0
    copied = submodule / "src" / "main" / "resources" / "leagues" / "regions.tsv"
    assert copied.read_text() == "1\tVARLAMORE\n"


def test_regions_f2p_skipped_without_consumer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, submodule, calls = prepare_dump_repo(tmp_path, monkeypatch)
    rc = mm.main(["regions"])
    assert rc == 0
    f2p_out = submodule / "src" / "main" / "resources" / "f2p" / "regions.tsv"
    assert not f2p_out.exists()
    # The dump still ran — only the copy is gated.
    assert any(c[:2] == ["./gradlew", "f2pRegionDump"] for c in gradle_calls(calls))
    out = capsys.readouterr().out
    assert "build/f2p-regions/regions.tsv" in out
    assert "--f2p" in out


def test_regions_f2p_copied_when_consumer_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, submodule, _calls = prepare_dump_repo(tmp_path, monkeypatch, f2p_resources=True)
    rc = mm.main(["regions"])
    assert rc == 0
    copied = submodule / "src" / "main" / "resources" / "f2p" / "regions.tsv"
    assert copied.read_text() == "2\tF2P\n"


def test_regions_f2p_copied_when_java_consumer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, submodule, _calls = prepare_dump_repo(tmp_path, monkeypatch, f2p_java=True)
    rc = mm.main(["regions"])
    assert rc == 0
    copied = submodule / "src" / "main" / "resources" / "f2p" / "regions.tsv"
    assert copied.read_text() == "2\tF2P\n"


def test_regions_f2p_forced_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo, submodule, _calls = prepare_dump_repo(tmp_path, monkeypatch)
    rc = mm.main(["regions", "--f2p"])
    assert rc == 0
    copied = submodule / "src" / "main" / "resources" / "f2p" / "regions.tsv"
    assert copied.read_text() == "2\tF2P\n"


def test_regions_refuses_on_master_and_detached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, branch in (("a", "master"), ("b", "HEAD")):
        _repo, _, calls = prepare_dump_repo(tmp_path / name, monkeypatch, branch=branch)
        rc = mm.main(["regions"])
        assert rc == 1
        assert gradle_calls(calls) == []


def test_regions_missing_cache_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, calls = prepare_dump_repo(tmp_path, monkeypatch, cache_ready=False)
    rc = mm.main(["regions"])
    assert rc == 1
    assert "maintenance.py cache" in capsys.readouterr().err
    assert gradle_calls(calls) == []


def test_bank_sequence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _, calls = prepare_dump_repo(tmp_path, monkeypatch)
    rc = mm.main(["bank"])
    assert rc == 0
    dumps = gradle_calls(calls)
    assert dumps == [
        [
            "./gradlew",
            "bankTileDump",
            f"-PbankTileCacheDir={repo / 'cache'}",
            f"-PbankTileXteaPath={repo / 'keys.json'}",
        ]
    ]
    # The dump must use its default output path — the same hardcoded
    # PLACEMENTS_TSV rebuild_bank_tsv.py reads.
    assert not any("bankTileOutput" in arg for arg in dumps[0])
    script_calls = [c for c, _, _ in calls if c[0] == sys.executable]
    assert script_calls == [[sys.executable, str(repo / "scripts" / "rebuild_bank_tsv.py")]]
    kinds = [
        ("dump" if c[0] == "./gradlew" else "script")
        for c, _, _ in calls
        if c[0] in ("./gradlew", sys.executable)
    ]
    assert kinds == ["dump", "script"]


def test_bank_refuses_on_master(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo, _, calls = prepare_dump_repo(tmp_path, monkeypatch, branch="master")
    rc = mm.main(["bank"])
    assert rc == 1
    assert gradle_calls(calls) == []


def test_bank_missing_cache_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, calls = prepare_dump_repo(tmp_path, monkeypatch, cache_ready=False)
    rc = mm.main(["bank"])
    assert rc == 1
    assert "maintenance.py cache" in capsys.readouterr().err
    assert gradle_calls(calls) == []


# ---------- seasonal subcommand + transports path ----------


def test_transports_path_points_at_submodule() -> None:
    expected = str(
        Path(vsr.REPO) / "shortest-path/src/main/resources/transports/seasonal_transports.tsv"
    )
    assert expected == vsr.TRANSPORTS
    assert ".." not in vsr.TRANSPORTS


def test_transports_path_resolves_inside_submodule() -> None:
    sub = os.path.realpath(Path(vsr.REPO) / "shortest-path")
    assert os.path.realpath(vsr.TRANSPORTS).startswith(sub + os.sep)


def test_vsr_codes_match_only_as_whole_words() -> None:
    # Fairy-ring codes match only as whole words — a destination name
    # that merely contains the letters must not claim the code's
    # region.
    assert (
        vsr.expected_region("Fairy Mushroom: Morytania - CKS (Canifis)", vsr.MUSHROOM)
        == "MORYTANIA"
    )
    assert vsr.expected_region("Fairy Mushroom: Nowhere - Blocksdale", vsr.MUSHROOM) is None
    assert vsr.expected_region("Fairy Mushroom: Nowhere - Distant Shore", vsr.MUSHROOM) is None
    # Named destinations still match as substrings.
    assert (
        vsr.expected_region("Fairy Mushroom: Asgarnia - Port Sarim (planted)", vsr.MUSHROOM)
        == "ASGARNIA"
    )


def test_vsr_load_bboxes_missing_file_exits(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        vsr.load_bboxes(tmp_path / "missing.tsv")
    assert "cannot read" in str(exc.value)


def test_vsr_load_bboxes_malformed_line_exits(tmp_path: Path) -> None:
    bad = tmp_path / "bboxes.tsv"
    bad.write_text("VARLAMORE\t1\t2\tx\t4\n")
    with pytest.raises(SystemExit) as exc:
        vsr.load_bboxes(bad)
    assert "malformed bbox line" in str(exc.value)


def test_vsr_load_bboxes_matches_generator_grammar(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The Java dumper splits on any whitespace, upper-cases the region
    # name, and logs the rows it skips — the Python reader must see the
    # same box set or chunks classify NEUTRAL and downstream checks
    # report false "stale" findings.
    tsv = tmp_path / "bboxes.tsv"
    tsv.write_text(
        "VARLAMORE 1 2 3 4\n"  # space-separated: accepted
        "karamja\t5\t6\t7\t8\n"  # lower-case name: upper-cased
        "DESERT\t9\n"  # wrong arity: skipped + diagnostic
        "WILDERNESS\t5\t1\t0\t1\n"
    )  # inverted box: skipped + diagnostic
    assert vsr.load_bboxes(tsv) == [("VARLAMORE", 1, 2, 3, 4), ("KARAMJA", 5, 6, 7, 8)]
    err = capsys.readouterr().err
    assert "expected 5" in err
    assert "inverted" in err


def test_seasonal_invokes_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _ = redirect_repo(tmp_path, monkeypatch)
    calls = []

    def fake_run(
        cmd: list[str], *, cwd: Path | None = None, timeout: float | None = None, **_kwargs: object
    ) -> mm.Completed:
        calls.append((list(cmd), cwd, timeout))
        return cp(cmd, "Summary: 0 Alacrity\n", rc=2)

    monkeypatch.setattr(mm, "run", fake_run)
    rc = mm.main(["seasonal"])
    assert rc == 2
    assert calls == [
        (
            [sys.executable, str(repo / "scripts" / "verify_seasonal_regions.py")],
            repo,
            mm.SCRIPT_TIMEOUT_SECONDS,
        )
    ]


def test_seasonal_does_not_require_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo, _ = redirect_repo(tmp_path, monkeypatch)
    calls = []

    def fake_run(cmd: list[str], **_kwargs: object) -> mm.Completed:
        calls.append(list(cmd))
        # Even if asked, the submodule is on master — a read-only check
        # must not consult branch state at all.
        if cmd[:3] == ["git", "-C", "shortest-path"]:
            return cp(cmd, "master")
        return cp(cmd, "Summary: 0 Alacrity\n")

    monkeypatch.setattr(mm, "run", fake_run)
    rc = mm.main(["seasonal"])
    assert rc == 0
    assert not any(c[0] == "git" for c in calls)


# ---------- refresh chain + probes ----------


def make_gate_run(
    calls: list[list[str]],
    *,
    branch: str = "maint-x",
    upstream: str = "origin/maint-x",
    upstream_rc: int = 0,
    status_out: str = "",
) -> Callable[..., mm.Completed]:
    """Build a fake mm.run answering only the write-gate git probes.

    Any other argv fails the test.
    """

    def fake_run(cmd: list[str], **_kwargs: object) -> mm.Completed:
        calls.append(list(cmd))
        kind = write_gate_kind(cmd)
        if kind == "branch":
            return cp(cmd, branch)
        if kind == "upstream":
            return cp(
                cmd,
                upstream if upstream_rc == 0 else "",
                "" if upstream_rc == 0 else "no upstream",
                rc=upstream_rc,
            )
        if kind == "status":
            return cp(cmd, status_out)
        raise AssertionError(f"unexpected argv: {cmd}")

    return fake_run


def install_refresh_spies(
    monkeypatch: pytest.MonkeyPatch, results: dict[str, int] | None = None
) -> tuple[list[str], dict[str, argparse.Namespace]]:
    """Replace every refresh step with a call-recording spy.

    Each spy mirrors the callee's real arity — do_cache takes zero parameters,
    the rest take the args namespace — so a call site with the wrong
    signature fails instead of being masked.  Returns (events,
    captured_args).
    """
    events = []
    captured = {}
    results = results or {}

    def spy(name: str) -> Callable[[argparse.Namespace], int]:
        def one_arg(a: argparse.Namespace) -> int:
            events.append(name)
            captured[name] = a
            return results.get(name, 0)

        return one_arg

    monkeypatch.setattr(mm, "do_collision_map", spy("collision"))
    monkeypatch.setattr(mm, "do_collision_map_local", spy("collision-local"))

    def cache_spy() -> int:
        events.append("cache")
        return results.get("cache", 0)

    monkeypatch.setattr(mm, "do_cache", cache_spy)
    monkeypatch.setattr(mm, "do_regions", spy("regions"))
    monkeypatch.setattr(mm, "do_bank", spy("bank"))
    monkeypatch.setattr(mm, "do_seasonal", spy("seasonal"))
    return events, captured


def prepare_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    results: dict[str, int] | None = None,
    **gate_kwargs: Any,  # noqa: ANN401 - forwarded to the fake-run factory's typed keywords
) -> tuple[list[str], dict[str, argparse.Namespace], list[list[str]]]:
    _repo, _ = redirect_repo(tmp_path, monkeypatch)
    events, captured = install_refresh_spies(monkeypatch, results)
    calls = []
    monkeypatch.setattr(mm, "run", make_gate_run(calls, **gate_kwargs))
    return events, captured, calls


def test_refresh_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events, _, _ = prepare_refresh(tmp_path, monkeypatch)
    rc = mm.main(["refresh"])
    assert rc == 0
    assert events == ["collision", "cache", "regions", "bank", "seasonal"]


def test_refresh_args_cover_step_attrs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, captured, _ = prepare_refresh(tmp_path, monkeypatch)
    rc = mm.main(["refresh"])
    assert rc == 0
    a = captured["collision"]
    for attr in ("commit", "local", "f2p", "skip_collision"):
        assert hasattr(a, attr), f"refresh args missing '{attr}'"


def test_refresh_local_forwarded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events, _, _ = prepare_refresh(tmp_path, monkeypatch)
    rc = mm.main(["refresh", "--local"])
    assert rc == 0
    assert events[0] == "collision-local"
    assert "collision" not in events


def test_refresh_aborts_on_first_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    events, _, _ = prepare_refresh(tmp_path, monkeypatch, {"regions": 1})
    rc = mm.main(["refresh"])
    assert rc == 1
    assert events == ["collision", "cache", "regions"]
    assert "regions" in capsys.readouterr().err


def test_refresh_skip_collision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events, _, _ = prepare_refresh(tmp_path, monkeypatch)
    rc = mm.main(["refresh", "--skip-collision"])
    assert rc == 0
    assert events == ["cache", "regions", "bank", "seasonal"]


def test_refresh_requires_write_branch_up_front(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events, _, _ = prepare_refresh(tmp_path, monkeypatch, branch="master")
    rc = mm.main(["refresh"])
    assert rc == 1
    assert events == []


def make_probe_run(
    calls: list[TimedCall], *, fail: tuple[str, ...] = ()
) -> Callable[..., mm.Completed]:
    """Build a fake mm.run for the probes subcommand.

    It records each gradle argv; tasks named in ``fail`` exit 1.
    """

    def fake_run(
        cmd: list[str], *, cwd: Path | None = None, timeout: float | None = None, **_kwargs: object
    ) -> mm.Completed:
        calls.append((list(cmd), cwd, timeout))
        assert cmd[0] == "./gradlew", f"non-gradle argv: {cmd}"
        rc = 1 if cmd[1] in fail else 0
        return cp(cmd, f"{cmd[1]} output\n", rc=rc)

    return fake_run


def prepare_probes_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    cache_ready: bool = True,
    **run_kwargs: Any,  # noqa: ANN401 - forwarded to the fake-run factory's typed keywords
) -> tuple[Path, list[TimedCall]]:
    repo, _ = redirect_repo(tmp_path, monkeypatch)
    if cache_ready:
        (repo / "cache").mkdir()
        (repo / "keys.json").write_text((FIXTURES / "keys_patched.json").read_text())
    calls = []
    monkeypatch.setattr(mm, "run", make_probe_run(calls, **run_kwargs))
    return repo, calls


def test_probes_default_sequence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, calls = prepare_probes_repo(tmp_path, monkeypatch)
    rc = mm.main(["probes"])
    assert rc == 0
    expected = [
        ("leagueIdProbe", "leagueId", "leagueId"),
        ("leagueTeleportItemDump", "leagueTeleportItem", "leagueTeleportItem"),
        ("leagueAreaStructDump", "leagueAreaStruct", "leagueAreaStruct"),
        ("leagueScriptScan", "leagueScript", "leagueScript"),
        ("briefcaseEnumProbe", "briefcaseEnum", "briefcaseEnum"),
        ("briefcaseParamScriptScan", "briefcaseParam", "briefcaseParam"),
        ("briefcaseTeleportTables", "briefcaseTt", None),
        ("sailingAmenityVarbitDump", "sailingAmenity", "sailingAmenity"),
    ]
    built = []
    for task, cache_prop, xtea_prop in expected:
        argv = ["./gradlew", task, f"-P{cache_prop}CacheDir={repo / 'cache'}"]
        if xtea_prop is not None:
            argv.append(f"-P{xtea_prop}XteaPath={repo / 'keys.json'}")
        built.append(argv)
    assert [c for c, _, _ in calls] == built
    for _, cwd, timeout in calls:
        assert cwd == repo
        assert timeout == mm.GRADLE_TIMEOUT_SECONDS


def test_probes_names_file_unlocks_scans(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, calls = prepare_probes_repo(tmp_path, monkeypatch)
    names = repo / "names.txt"
    names.write_text("Varrock\n")
    rc = mm.main(["probes", "--names-file", str(names)])
    assert rc == 0
    argv = [c for c, _, _ in calls]
    assert len(argv) == 11
    assert argv[8:] == [
        [
            "./gradlew",
            "briefcaseDestOverlapScan",
            f"-PbriefcaseDestCacheDir={repo / 'cache'}",
            f"-PbriefcaseDestXteaPath={repo / 'keys.json'}",
            f"-PbriefcaseDestNamesFile={names}",
        ],
        [
            "./gradlew",
            "briefcaseStructHunt",
            f"-PbriefcaseStructCacheDir={repo / 'cache'}",
            f"-PbriefcaseStructNamesFile={names}",
        ],
        [
            "./gradlew",
            "briefcaseDbRowScan",
            f"-PbriefcaseDbCacheDir={repo / 'cache'}",
            f"-PbriefcaseDbNamesFile={names}",
        ],
    ]


def test_probes_names_file_resolved_for_gradle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A relative --names-file resolves against the caller's CWD for the
    # existence check; Gradle must get the absolute path, not a string
    # it would re-resolve against the project dir.
    repo, calls = prepare_probes_repo(tmp_path, monkeypatch)
    names = repo / "names.txt"
    names.write_text("Varrock\n")
    monkeypatch.chdir(repo)
    rc = mm.main(["probes", "--names-file", "names.txt"])
    assert rc == 0
    for c, _, _ in calls:
        for a in c:
            if "NamesFile=" in a:
                assert a.endswith(str(names))


def test_probes_names_file_relative_to_repo_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A relative --names-file resolves against the repo root, not the
    # process CWD — running the CLI from elsewhere must still find it.
    repo, calls = prepare_probes_repo(tmp_path, monkeypatch)
    names = repo / "names.txt"
    names.write_text("Varrock\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    rc = mm.main(["probes", "--names-file", "names.txt"])
    assert rc == 0
    for c, _, _ in calls:
        for a in c:
            if "NamesFile=" in a:
                assert a.endswith(str(names))


def test_probes_names_file_must_exist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, calls = prepare_probes_repo(tmp_path, monkeypatch)
    rc = mm.main(["probes", "--names-file", str(repo / "missing-names.txt")])
    assert rc == 1
    assert calls == []


def test_probes_missing_cache_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, calls = prepare_probes_repo(tmp_path, monkeypatch, cache_ready=False)
    rc = mm.main(["probes"])
    assert rc == 1
    assert calls == []
    assert "maintenance.py cache" in capsys.readouterr().err


def test_probes_failure_continues_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, calls = prepare_probes_repo(tmp_path, monkeypatch, fail={"leagueScriptScan"})
    rc = mm.main(["probes"])
    assert rc == 1
    # One failing probe must not mask the remaining output.
    assert len(calls) == 8
    result = capsys.readouterr()
    assert "sailingAmenityVarbitDump output" in result.out
    assert "leagueScriptScan" in result.err


# ---------- verify subcommand ----------


# The suites ./gradlew -q scenarioIndex lists.
DASHBOARD_CSVS = [
    "canonical",
    "clue-locations-full",
    "collision-map-issues",
    "f2p-routes",
    "quetzal-whistle-routes",
    "routes",
    "seasonal-briefcase-routes",
    "unit-tests",
]


def make_run_record(
    name: str = "alpha scenario",
    *,
    reached: bool = True,
    assertion_passed: bool = True,
    assertion_message: str | None = None,
    expected_reachable: bool | None = None,
) -> dict[str, Any]:
    """Build a report.json run record in the DashboardBundlePublisher shape."""
    rec = {
        "name": name,
        "reached": reached,
        "pathLength": 12,
        "assertionPassed": assertion_passed,
        "assertionMessage": assertion_message,
        "stats": {"elapsedNanos": 123456},
    }
    # The field is emitted only when the caller sets it — matching
    # Gson's absent-field semantics for reports written before
    # expectedReachable existed (absent means "expected reachable").
    if expected_reachable is not None:
        rec["expectedReachable"] = expected_reachable
    return rec


def write_report(path: Path, runs: list[dict[str, Any]]) -> Path:
    """Write a report.json with the given run records."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"runs": runs}))
    return path


def test_scan_report_flags_unreachable_and_failed_assertion(tmp_path: Path) -> None:
    report = write_report(
        tmp_path / "report.json",
        [
            make_run_record("gone", reached=False),
            make_run_record("bad", assertion_passed=False, assertion_message="expected 10 got 12"),
            make_run_record("fine"),
        ],
    )
    failures = mm.scan_report(report)
    assert "gone: unreachable" in failures
    assert "bad: expected 10 got 12" in failures
    assert len(failures) == 2


def test_scan_report_missing_or_malformed_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "nope" / "report.json"
    failures = mm.scan_report(missing)
    assert failures
    assert str(missing) in failures[0]
    bad = tmp_path / "report.json"
    bad.write_text('{"runs": [')
    failures = mm.scan_report(bad)
    assert failures
    assert str(bad) in failures[0]


def test_scan_report_wrong_shape_fails_closed(tmp_path: Path) -> None:
    # Syntactically valid JSON of the wrong shape must not crash the
    # verify run — it fails the dashboard tier closed instead.
    bad = tmp_path / "report.json"
    for payload in ("[]", '"text"', "42", '{"runs": "oops"}', '{"runs": [42]}'):
        bad.write_text(payload)
        failures = mm.scan_report(bad)
        assert failures, payload
        assert str(bad) in failures[0], payload


def test_scan_report_rejects_empty_runs(tmp_path: Path) -> None:
    # A vacuous bundle — an empty runs list or no runs key at all —
    # can never read as green: it fails closed like a missing file.
    # This is the check the fast smoke tier depends on.
    bad = tmp_path / "report.json"
    for payload in ('{"runs": []}', '{"title": "x"}'):
        bad.write_text(payload)
        assert mm.scan_report(bad) == [f"empty report: {bad}"], payload


def test_scan_report_exempts_expected_unreachable(tmp_path: Path) -> None:
    # An explicit expectedReachable=false exempts an unreached run —
    # intentional-failure dataset rows must not read as failures.
    report = write_report(
        tmp_path / "report.json",
        [
            make_run_record("neg", reached=False, expected_reachable=False),
            make_run_record("bad", reached=False),
        ],
    )
    assert mm.scan_report(report) == ["bad: unreachable"]


def test_scan_report_unreached_without_field_still_fails(tmp_path: Path) -> None:
    # Reports written before the field existed carry no expectation —
    # an unreached run there is a real failure, not an exemption.
    report = write_report(
        tmp_path / "report.json",
        [
            make_run_record("old", reached=False),
        ],
    )
    assert mm.scan_report(report) == ["old: unreachable"]


def test_scan_report_unreached_null_field_still_fails(tmp_path: Path) -> None:
    # A JSON null is not an expectation — only a literal false exempts.
    rec = make_run_record("null", reached=False)
    rec["expectedReachable"] = None
    report = write_report(tmp_path / "report.json", [rec])
    assert mm.scan_report(report) == ["null: unreachable"]


def test_scan_report_reached_expected_unreachable_is_a_failure(tmp_path: Path) -> None:
    # reached=true on an expected-unreachable row never enters the
    # unreached branch — the harness's assertion failure surfaces
    # verbatim instead.
    report = write_report(
        tmp_path / "report.json",
        [
            make_run_record(
                "reach",
                reached=True,
                expected_reachable=False,
                assertion_passed=False,
                assertion_message="Expected unreachable but path found",
            ),
        ],
    )
    assert mm.scan_report(report) == ["reach: Expected unreachable but path found"]


def test_scan_report_flags_expected_runs_mismatch(tmp_path: Path) -> None:
    # summary.expectedRuns declares the scenario count the sweep
    # scheduled; fewer records is dropped coverage, not a green run.
    report = write_report(tmp_path / "report.json", [make_run_record()])
    data = json.loads(report.read_text())
    data["summary"] = {"expectedRuns": 2}
    report.write_text(json.dumps(data))
    failures = mm.scan_report(report)
    assert failures
    assert "2" in failures[0]
    # A matching count stays green; an absent field is skipped.
    data["summary"]["expectedRuns"] = 1
    report.write_text(json.dumps(data))
    assert mm.scan_report(report) == []
    del data["summary"]["expectedRuns"]
    report.write_text(json.dumps(data))
    assert mm.scan_report(report) == []


def make_verify_run(
    repo: Path,
    calls: list[CwdCall],
    *,
    datasets: list[str] | None = None,
    compile_rc: int = 0,
    lint_rc: int = 0,
    dep_lint_ran: bool = True,
    dashboard_rc: int = 0,
    runs_for: Callable[[str], list[dict[str, Any]]] | None = None,
    missing_reports: tuple[str, ...] = (),
    ls_tree_rc: int = 0,
    gitlink: str = "160000 commit deadbeefcafe\tshortest-path",
    show_bytes: bytes = b"OLDZIP",
    show_rc: int = 0,
    diff_stdout: str = "EDGE TOTALS\n",
    diff_rc: int = 0,
) -> Callable[..., mm.Completed]:
    """Build a fake mm.run for the verify subcommand.

    It answers git ls-files / ls-tree / show, every gradle tier, and the compare
    script; writes a report.json bundle under build/ for each dashboard run.
    """
    if datasets is None:
        datasets = DASHBOARD_CSVS

    def fake_run(
        cmd: list[str], *, cwd: Path | None = None, binary: bool = False, **_kwargs: object
    ) -> mm.Completed:
        calls.append((list(cmd), cwd))
        if cmd == ["./gradlew", "-q", "scenarioIndex"]:
            return cp(cmd, json.dumps({d: [] for d in datasets}) + "\n")
        if cmd[:3] == ["git", "ls-tree", "HEAD"]:
            return cp(cmd, gitlink, rc=ls_tree_rc)
        if cmd[:4] == ["git", "-C", "shortest-path", "show"]:
            assert binary is True, "git show of a zip must be binary"
            return subprocess.CompletedProcess(cmd, show_rc, show_bytes, b"")
        if cmd[:2] == ["./gradlew", "dashboard"]:
            suite = next(a.split("=", 1)[1] for a in cmd if a.startswith("-PdashboardSuite="))
            tier = next((a.split("=", 1)[1] for a in cmd if a.startswith("-PdashboardTier=")), "")
            # all-mode runs every listed suite in one invocation and
            # publishes each bundle incrementally under its own slug;
            # a selected tier joins the stem the way dashboards.gradle's
            # sourceStem appends _<tier> before the slug fold.
            suites = datasets if suite == "all" else [suite]
            for csv in suites:
                stem = csv + ("_" + tier if tier else "")
                slug = stem.lower().replace("_", "-")
                runs = runs_for(csv) if runs_for else [make_run_record(csv)]
                if csv not in missing_reports:
                    write_report(
                        repo
                        / "build"
                        / "reports"
                        / "pathfinder-dashboard"
                        / "bundles"
                        / slug
                        / "report.json",
                        runs,
                    )
            return cp(cmd, f"dashboard {suite}\n", rc=dashboard_rc)
        if cmd[:2] == ["./gradlew", "compileTestJava"]:
            return cp(cmd, rc=compile_rc)
        if cmd == ["./gradlew", mm.SUBMODULE_TEST_TASK]:
            if dep_lint_ran:
                report = repo / "shortest-path" / mm.DEP_LINT_REPORT
                report.parent.mkdir(parents=True, exist_ok=True)
                report.write_text(
                    f'<testsuite name="{mm.DEP_LINT_CLASS}" tests="13" failures="0"/>',
                    encoding="utf-8",
                )
            return cp(cmd, rc=lint_rc)
        if cmd[0] == sys.executable:
            return cp(cmd, diff_stdout, rc=diff_rc)
        raise AssertionError(f"unexpected argv: {cmd}")

    return fake_run


def prepare_verify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    new_zip: bytes | None = b"OLDZIP",
    **run_kwargs: Any,  # noqa: ANN401 - forwarded to the fake-run factory's typed keywords
) -> tuple[Path, Path, list[CwdCall]]:
    """Set up the common verify test state.

    That is a redirected repo plus the submodule's worktree
    collision-map.zip.  Returns (repo, submodule, calls).
    """
    repo, submodule = redirect_repo(tmp_path, monkeypatch)
    resources = submodule / "src" / "main" / "resources"
    resources.mkdir(parents=True)
    if new_zip is not None:
        (resources / "collision-map.zip").write_bytes(new_zip)
    calls = []
    monkeypatch.setattr(mm, "run", make_verify_run(repo, calls, **run_kwargs))
    return repo, submodule, calls


def verify_kind(cmd: list[str]) -> str:
    """Bucket a recorded argv into the verify tier it belongs to."""
    if cmd[:2] == ["./gradlew", "dashboard"]:
        return "dashboard"
    if cmd[:2] == ["./gradlew", "compileTestJava"]:
        return "compile"
    if cmd[:2] == ["./gradlew", mm.SUBMODULE_TEST_TASK]:
        return "lint"
    if cmd[0] == sys.executable:
        return "compare"
    return "git"


def test_verify_derives_datasets_from_scenario_suites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, _, calls = prepare_verify(tmp_path, monkeypatch)
    seen = []
    real = mm.scan_report

    def spy(path: Path) -> list[str]:
        seen.append(Path(path))
        return real(path)

    monkeypatch.setattr(mm, "scan_report", spy)
    rc = mm.main(["verify"])
    assert rc == 0
    dashboards = [c for c, _ in calls if c[:2] == ["./gradlew", "dashboard"]]
    # The sweep is exactly one JVM invocation — the per-suite Gradle
    # loop is gone.
    assert dashboards == [
        ["./gradlew", "dashboard", "-PdashboardSuite=all", "-PdashboardProfile=false"]
    ]
    # The list comes from the Java suite registry, never a directory glob.
    assert ["./gradlew", "-q", "scenarioIndex"] in [c for c, _ in calls]
    # Every suite's report is still scanned individually by slug.
    scanned = sorted(p.parent.name for p in seen)
    assert scanned == sorted(s.lower().replace("_", "-") for s in DASHBOARD_CSVS)


def test_verify_unparseable_index_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # An index that is not JSON lists no suites, which fails the tier.
    _repo, _, _calls = prepare_verify(tmp_path, monkeypatch, datasets=[])
    real = mm.run

    def broken(
        cmd: list[str],
        *,
        cwd: Path | None = None,
        timeout: int = mm.SCRIPT_TIMEOUT_SECONDS,
        binary: bool = False,
        stream: bool = False,
        on_line: Callable[[str], bool] | None = None,
    ) -> mm.Completed:
        if cmd == ["./gradlew", "-q", "scenarioIndex"]:
            return cp(cmd, "Note: not json\n")
        return real(cmd, cwd=cwd, timeout=timeout, binary=binary, stream=stream, on_line=on_line)

    monkeypatch.setattr(mm, "run", broken)
    rc = mm.main(["verify"])
    assert rc == 1
    assert "no dashboard suites listed" in capsys.readouterr().out


def test_verify_datasets_single_suite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Even a one-suite index goes through the consolidated all-mode
    # call — the sweep never reverts to a per-suite argv.
    _repo, _, calls = prepare_verify(tmp_path, monkeypatch, datasets=["routes"])
    rc = mm.main(["verify"])
    assert rc == 0
    dashboards = [c for c, _ in calls if c[:2] == ["./gradlew", "dashboard"]]
    assert len(dashboards) == 1
    assert "-PdashboardSuite=all" in dashboards[0]


def test_verify_overlay_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Seasonal/f2p overlays derive from each suite's bundle-name prefix
    # inside the dashboard task — the consolidated argv must carry no
    # per-suite flags at all.
    _repo, _, calls = prepare_verify(tmp_path, monkeypatch)
    rc = mm.main(["verify"])
    assert rc == 0
    dashboards = [c for c, _ in calls if c[:2] == ["./gradlew", "dashboard"]]
    assert len(dashboards) == 1
    assert not any("dashboardSeasonal" in a for a in dashboards[0])
    assert not any("dashboardF2p" in a for a in dashboards[0])


def test_verify_missing_suite_report_names_the_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A suite the index lists but whose bundle never landed must fail
    # the tier attributed by slug — the consolidated call's exit code
    # carries no per-suite signal.
    _repo, _, _calls = prepare_verify(tmp_path, monkeypatch, missing_reports=["f2p-routes"])
    rc = mm.main(["verify"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL dashboard" in out
    assert "f2p-routes" in out


def test_verify_stale_bundle_never_scans_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A suite the sweep never reached must fail on a missing report —
    # not pass on the previous run's bundle, which a crashed sweep
    # would leave under the same slug.  do_verify wipes each stem's
    # bundle dir before the sweep republishes it.
    repo, _, _calls = prepare_verify(tmp_path, monkeypatch, missing_reports=["f2p-routes"])
    stale = (
        repo
        / "build"
        / "reports"
        / "pathfinder-dashboard"
        / "bundles"
        / "f2p-routes"
        / "report.json"
    )
    write_report(stale, [make_run_record("green last run")])
    rc = mm.main(["verify"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL dashboard" in out
    assert "missing or unreadable report" in out
    assert "f2p-routes" in out


def test_verify_fast_wipes_stale_smoke_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The --fast path is covered too: the canonical-smoke bundle is
    # deleted before the narrowed run, so a stale smoke report cannot
    # substitute for a crashed one.
    repo, _, _calls = prepare_verify(tmp_path, monkeypatch, missing_reports=["canonical"])
    stale = (
        repo
        / "build"
        / "reports"
        / "pathfinder-dashboard"
        / "bundles"
        / "canonical-smoke"
        / "report.json"
    )
    write_report(stale, [make_run_record("green last run")])
    rc = mm.main(["verify", "--fast"])
    assert rc == 1
    assert "missing or unreadable report" in capsys.readouterr().out


def test_verify_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # --fast narrows only the dashboard tier: one single-suite
    # canonical smoke invocation — never the all-mode sweep — whose
    # tier-suffixed bundle still has to carry real runs.
    _repo, _, calls = prepare_verify(tmp_path, monkeypatch)
    seen = []
    real = mm.scan_report

    def spy(path: Path) -> list[str]:
        seen.append(Path(path))
        return real(path)

    monkeypatch.setattr(mm, "scan_report", spy)
    rc = mm.main(["verify", "--fast"])
    assert rc == 0
    dashboards = [c for c, _ in calls if c[:2] == ["./gradlew", "dashboard"]]
    assert dashboards == [
        [
            "./gradlew",
            "dashboard",
            "-PdashboardSuite=canonical",
            "-PdashboardTier=smoke",
            "-PdashboardProfile=false",
        ]
    ]
    assert [p.parent.name for p in seen] == ["canonical-smoke"]
    assert "PASS dashboard" in capsys.readouterr().out

    # --fast composes with the --skip-* flags; the dashboard tier is
    # the only thing it narrows.
    _repo, _, calls = prepare_verify(tmp_path / "narrow", monkeypatch)
    rc = mm.main(["verify", "--fast", "--skip-lint", "--skip-diff"])
    assert rc == 0
    assert not any(verify_kind(c) == "lint" for c, _ in calls)
    assert not any(c[:3] == ["git", "ls-tree", "HEAD"] for c, _ in calls)
    assert any("-PdashboardTier=smoke" in a for c, _ in calls for a in c)

    # A vacuous smoke report fails the tier — catching exactly this is
    # the point of the fast path.
    _repo, _, calls = prepare_verify(tmp_path / "empty", monkeypatch, runs_for=lambda _csv: [])
    rc = mm.main(["verify", "--fast"])
    assert rc == 1
    assert "empty report" in capsys.readouterr().out


def test_verify_compile_failure_marks_tier_but_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, calls = prepare_verify(tmp_path, monkeypatch, compile_rc=1)
    rc = mm.main(["verify"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL compile" in out
    # A red tier must not hide the rest — every later tier still ran.
    assert any(verify_kind(c) == "lint" for c, _ in calls)
    assert any(c[:2] == ["./gradlew", "dashboard"] for c, _ in calls)
    assert any(c[:3] == ["git", "ls-tree", "HEAD"] for c, _ in calls)


def test_verify_missing_report_fails_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, _calls = prepare_verify(tmp_path, monkeypatch, missing_reports=DASHBOARD_CSVS)
    rc = mm.main(["verify"])
    assert rc == 1
    assert "FAIL dashboard" in capsys.readouterr().out


def test_verify_dashboard_nonzero_exit_fails_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Under ignoreFailures a nonzero dashboard exit can only be
    # infrastructure failure (compile error, task misconfiguration,
    # JVM death) — the tier must fail on it even when every scanned
    # report is green.
    _repo, _, _calls = prepare_verify(tmp_path, monkeypatch, dashboard_rc=1)
    rc = mm.main(["verify"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL dashboard" in out
    assert "dashboard sweep exited 1" in out


def test_verify_dashboard_nonzero_exit_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, _calls = prepare_verify(tmp_path, monkeypatch, dashboard_rc=1)
    rc = mm.main(["verify", "--fast"])
    assert rc == 1
    assert "FAIL dashboard" in capsys.readouterr().out


def test_verify_dashboard_tier_reads_bundles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The publisher has always written
    # build/reports/pathfinder-dashboard/bundles/{slug}/report.json —
    # a clean report at the real location must pass the tier.
    _repo, _, _calls = prepare_verify(tmp_path, monkeypatch, datasets=["routes"])
    rc = mm.main(["verify"])
    assert rc == 0
    assert "PASS dashboard" in capsys.readouterr().out


def test_verify_dashboard_tier_still_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A reachable-looking path fix must not soften the tier: an
    # unreached run still names itself, and an absent report still
    # fails closed on the path.
    def runs_for(_csv: str) -> list[dict[str, Any]]:
        return [make_run_record("no path", reached=False)]

    _repo, _, _calls = prepare_verify(tmp_path, monkeypatch, datasets=["routes"], runs_for=runs_for)
    rc = mm.main(["verify"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL dashboard" in out
    assert "no path: unreachable" in out

    _repo, _, _calls = prepare_verify(
        tmp_path / "missing", monkeypatch, datasets=["routes"], missing_reports=["routes"]
    )
    rc = mm.main(["verify"])
    assert rc == 1
    assert "missing or unreadable report" in capsys.readouterr().out


def test_verify_scan_path_contains_bundles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression: the path do_verify hands scan_report must keep the
    # bundles/ segment the publisher always writes — a future layout
    # edit cannot silently re-break the tier.
    _repo, _, _calls = prepare_verify(tmp_path, monkeypatch, datasets=["routes"])
    seen = []
    real = mm.scan_report

    def spy(path: Path) -> list[str]:
        seen.append(Path(path))
        return real(path)

    monkeypatch.setattr(mm, "scan_report", spy)
    mm.main(["verify"])
    assert len(seen) == 1
    assert "bundles" in seen[0].parts


def test_verify_edge_diff_identity_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, calls = prepare_verify(tmp_path, monkeypatch, show_bytes=b"OLDZIP", new_zip=b"OLDZIP")
    rc = mm.main(["verify"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "no edge changes" in out
    # Identical zips pass without invoking the compare script.
    assert not any(c[0] == sys.executable for c, _ in calls)


def test_verify_edge_diff_override_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo, _, calls = prepare_verify(tmp_path, monkeypatch)
    a = tmp_path / "a.zip"
    b = tmp_path / "b.zip"
    a.write_bytes(b"AAAA")
    b.write_bytes(b"BBBB")
    rc = mm.main(["verify", "--old-zip", str(a), "--new-zip", str(b)])
    assert rc == 0
    # Overrides skip the gitlink baseline derivation entirely.
    assert not any(c[:3] == ["git", "ls-tree", "HEAD"] for c, _ in calls)
    assert not any(c[:4] == ["git", "-C", "shortest-path", "show"] for c, _ in calls)
    compare = next(c for c, _ in calls if c[0] == sys.executable)
    assert compare[1].endswith("compare_collision_maps.py")
    assert compare[2] == str(a)
    assert compare[3] == str(b)


def test_verify_gitlink_must_be_a_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # If shortest-path were ever tracked as a plain tree, the gitlink
    # SHA would be a tree — report the real problem instead of a
    # confusing "could not extract" from git show.
    _repo, _, calls = prepare_verify(
        tmp_path, monkeypatch, gitlink="040000 tree deadbeefcafe\tshortest-path"
    )
    rc = mm.main(["verify"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL diff" in out
    assert "gitlink" in out
    assert not any(c[:4] == ["git", "-C", "shortest-path", "show"] for c, _ in calls)


def test_verify_zip_args_both_or_neither(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo, _, calls = prepare_verify(tmp_path, monkeypatch)
    a = tmp_path / "a.zip"
    a.write_bytes(b"AAAA")
    with pytest.raises(SystemExit) as exc:
        mm.main(["verify", "--old-zip", str(a)])
    assert exc.value.code == 2
    # argparse rejected the half-pair before any tier ran.
    assert calls == []


def test_verify_skip_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo, _, calls = prepare_verify(tmp_path / "a", monkeypatch)
    assert mm.main(["verify", "--skip-dashboard"]) == 0
    assert not any(c[:2] == ["./gradlew", "dashboard"] for c, _ in calls)

    _repo, _, calls = prepare_verify(tmp_path / "b", monkeypatch)
    assert mm.main(["verify", "--skip-compile"]) == 0
    assert not any(c[:2] == ["./gradlew", "compileTestJava"] for c, _ in calls)

    _repo, _, calls = prepare_verify(tmp_path / "c", monkeypatch)
    assert mm.main(["verify", "--skip-lint"]) == 0
    assert not any(verify_kind(c) == "lint" for c, _ in calls)

    _repo, _, calls = prepare_verify(tmp_path / "d", monkeypatch)
    assert mm.main(["verify", "--skip-diff"]) == 0
    assert not any(c[:3] == ["git", "ls-tree", "HEAD"] for c, _ in calls)
    assert not any(c[0] == sys.executable for c, _ in calls)


def test_verify_runs_dep_lint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The lint tier is one run of the plugin's whole test task, as the
    # included build's task of this build; the dependency-rule lint
    # inside it is proven by its JUnit report, not by a second run.
    _repo, _, calls = prepare_verify(tmp_path, monkeypatch)
    rc = mm.main(["verify"])
    assert rc == 0
    lints = [c for c, _ in calls if verify_kind(c) == "lint"]
    assert lints == [["./gradlew", ":shortest-path:test"]]


def test_dep_lint_ran_needs_a_report_with_tests(tmp_path: Path) -> None:
    report = tmp_path / "TEST-x.xml"
    assert not mm.dep_lint_ran(report)
    report.write_text('<testsuite name="x" tests="0" failures="0"/>', encoding="utf-8")
    assert not mm.dep_lint_ran(report)
    report.write_text('<testsuite name="x" tests="2" failures="0"/>', encoding="utf-8")
    assert mm.dep_lint_ran(report)


def test_verify_dep_lint_failure_fails_lint_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A dep-lint that did not run marks FAIL lint and names the lint
    # class — the gate is blocking, not advisory.
    _repo, _, _calls = prepare_verify(tmp_path, monkeypatch, dep_lint_ran=False)
    rc = mm.main(["verify"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL lint" in out
    assert "PluginDependencyRuleTest" in out


def test_verify_returns_nonzero_on_any_tier_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def runs_for(csv: str) -> list[dict[str, Any]]:
        if csv == "routes":
            return [make_run_record("broken route", reached=False)]
        return [make_run_record(csv)]

    _repo, _, _calls = prepare_verify(tmp_path, monkeypatch, runs_for=runs_for)
    rc = mm.main(["verify"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL dashboard" in out
    assert "broken route: unreachable" in out
    assert "tiers passed" in out


def test_verify_all_pass_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, _calls = prepare_verify(
        tmp_path, monkeypatch, show_bytes=b"OLDZIP", new_zip=b"OLDZIP"
    )
    rc = mm.main(["verify"])
    assert rc == 0
    assert "verify: 4/4 tiers passed" in capsys.readouterr().out


def test_verify_summary_counts_only_ran_tiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, _calls = prepare_verify(tmp_path, monkeypatch)
    rc = mm.main(["verify", "--skip-dashboard"])
    assert rc == 0
    # A skipped tier shrinks the denominator — 3/3 on a green run.
    assert "verify: 3/3 tiers passed" in capsys.readouterr().out


# ---------- validate subcommand ----------


def make_validate_run(
    _repo: Path,
    calls: list[CwdCall],
    *,
    check_rc: dict[str, int] | None = None,
    check_stdout: dict[str, str] | None = None,
    fetch_rc: int = 0,
    fetch_stderr: str = "",
    caches: list[dict[str, Any]] | None = None,
    curl_rc: int = 0,
    curl_stdout: str | None = None,
    auto_commit: str = "2026-09-10T01:18:05Z",
    auto_commit_rc: int = 0,
    ahead: str = "",
    ahead_rc: int = 0,
    gitlink: str = "160000 commit deadbeefcafe\tshortest-path",
    ls_tree_rc: int = 0,
    drift_rc: int = 0,
    drift_stdout: str = "drift output\n",
    probe_rc: int = 0,
    seasonal_stdout: str = "Summary: 0 Alacrity\n",
    seasonal_rc: int = 0,
) -> Callable[..., mm.Completed]:
    """Build a fake mm.run for the validate subcommand.

    It answers the leaf checks, the freshness git/curl probes, the drift Gradle task,
    and the season leaf + league probes, all keyed by argv content.
    Defaults produce the happy path: a live-cache timestamp behind the
    last upstream auto-commit and no collision commits ahead of the
    pin.
    """
    check_rc = check_rc or {}
    check_stdout = check_stdout or {}
    if caches is None:
        caches = [
            {
                "game": "oldschool",
                "environment": "live",
                "id": 2695,
                "timestamp": "2026-09-08T10:30:08Z",
            }
        ]

    def fake_run(cmd: list[str], *, cwd: Path | None = None, **_kwargs: object) -> mm.Completed:
        calls.append((list(cmd), cwd))
        if cmd[0] == sys.executable and len(cmd) >= 3 and cmd[1].endswith("validate_data.py"):
            name = cmd[2]
            return cp(cmd, check_stdout.get(name, ""), rc=check_rc.get(name, 0))
        if (
            cmd[0] == sys.executable
            and len(cmd) >= 2
            and cmd[1].endswith("verify_seasonal_regions.py")
        ):
            return cp(cmd, seasonal_stdout, rc=seasonal_rc)
        if cmd[:4] == ["git", "-C", "shortest-path", "fetch"]:
            return cp(cmd, stderr=fetch_stderr, rc=fetch_rc)
        if cmd[:3] == ["git", "ls-tree", "HEAD"]:
            return cp(cmd, gitlink, rc=ls_tree_rc)
        if cmd[:4] == ["git", "-C", "shortest-path", "log"]:
            if any(a.endswith("..upstream/master") for a in cmd):
                return cp(cmd, ahead, rc=ahead_rc)
            return cp(cmd, auto_commit, rc=auto_commit_rc)
        if cmd[:2] == ["curl", "-s"]:
            out = json.dumps(caches) if curl_stdout is None else curl_stdout
            return cp(cmd, out, rc=curl_rc)
        if cmd[:2] == ["./gradlew", "transportAnchorDrift"]:
            return cp(cmd, drift_stdout, rc=drift_rc)
        if cmd[:2] == ["./gradlew", "destinationDrift"]:
            return cp(cmd, drift_stdout, rc=drift_rc)
        if cmd[:2] == ["./gradlew", "leagueAreaStructDump"]:
            return cp(cmd, "area struct dump\n", rc=probe_rc)
        if cmd[:2] == ["./gradlew", "leagueScriptScan"]:
            return cp(cmd, "script scan\n", rc=probe_rc)
        raise AssertionError(f"unexpected argv: {cmd}")

    return fake_run


def prepare_validate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    marker: bool = False,
    cache_ready: bool = False,
    **run_kwargs: Any,  # noqa: ANN401 - forwarded to the fake-run factory's typed keywords
) -> tuple[Path, Path, list[CwdCall]]:
    """Set up the common validate test state.

    That is a redirected repo plus a recording fake run.
    Returns (repo, submodule, calls).
    """
    repo, submodule = redirect_repo(tmp_path, monkeypatch)
    # The marker constant binds at module load to the real repo —
    # repoint it at the scratch tree so the committed file can never
    # leak into tests.
    marker_path = repo / "src" / "test" / "resources" / "season_active"
    monkeypatch.setattr(mm, "SEASON_MARKER", marker_path, raising=False)
    if marker:
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text("# gates the season tier\nDemonic Pacts\n")
    if cache_ready:
        (repo / "cache").mkdir()
        (repo / "keys.json").write_text((FIXTURES / "keys_patched.json").read_text())
    calls = []
    monkeypatch.setattr(mm, "run", make_validate_run(repo, calls, **run_kwargs))
    return repo, submodule, calls


def validate_kind(cmd: list[str]) -> str:
    """Bucket a recorded argv into the validate step it runs."""
    if cmd[0] == sys.executable and len(cmd) >= 3 and cmd[1].endswith("validate_data.py"):
        return cmd[2]
    if cmd[0] == sys.executable and len(cmd) >= 2 and cmd[1].endswith("verify_seasonal_regions.py"):
        return "seasonal-leaf"
    if cmd[:4] == ["git", "-C", "shortest-path", "fetch"]:
        return "fetch"
    if cmd[:3] == ["git", "ls-tree", "HEAD"]:
        return "ls-tree"
    if cmd[:4] == ["git", "-C", "shortest-path", "log"]:
        return "log-pin" if any(a.endswith("..upstream/master") for a in cmd) else "log-auto"
    if cmd[:2] == ["curl", "-s"]:
        return "curl"
    if cmd[0] == "./gradlew":
        return f"gradle:{cmd[1]}"
    return "other"


def leaf_names(calls: list[CwdCall]) -> list[str]:
    """Return the validate_data.py leaf checks a recorded run invoked."""
    return [
        c[2]
        for c, _ in calls
        if c[0] == sys.executable and len(c) >= 3 and c[1].endswith("validate_data.py")
    ]


def hard_names() -> list[str]:
    return [n for n, _ in mm.VALIDATE_HARD_CHECKS]


def advisory_names() -> list[str]:
    return [n for n, _ in mm.VALIDATE_ADVISORY_CHECKS]


def hard_leaf_names() -> list[str]:
    return [n for n, k in mm.VALIDATE_HARD_CHECKS if k == "leaf"]


def advisory_leaf_names() -> list[str]:
    return [n for n, k in mm.VALIDATE_ADVISORY_CHECKS if k == "leaf"]


def test_validate_registered_and_dispatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_validate(tmp_path, monkeypatch)
    rc = mm.main(["validate"])
    assert rc == 0
    assert "checks passed" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc:
        mm.main(["--help"])
    assert exc.value.code == 0
    assert "validate" in capsys.readouterr().out


def test_validate_leaf_invocation_per_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, calls = prepare_validate(tmp_path, monkeypatch)
    rc = mm.main(["validate"])
    assert rc == 0
    names = leaf_names(calls)
    expected = hard_leaf_names() + advisory_leaf_names()
    assert names == expected
    for cmd, cwd in calls:
        if cmd[0] == sys.executable and len(cmd) >= 3 and cmd[1].endswith("validate_data.py"):
            assert cwd == repo


def test_validate_hard_failure_gates_rc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, calls = prepare_validate(
        tmp_path,
        monkeypatch,
        check_rc={"tsv-structure": 1},
        check_stdout={"tsv-structure": "FAIL x.tsv:3: bad row\n"},
    )
    rc = mm.main(["validate"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL tsv-structure" in out
    # A failed leaf must not stop later checks — every registered
    # leaf check is still invoked exactly once.
    assert leaf_names(calls) == hard_leaf_names() + advisory_leaf_names()


def test_validate_advisory_never_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_validate(
        tmp_path,
        monkeypatch,
        check_stdout={
            "destinations": "=== Destination walkability (2 findings) ===\n  a.tsv:1 1 2 3 Bank\n"
        },
    )
    assert "destinations" in advisory_names()
    rc = mm.main(["validate"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "ADVISORY destinations" in out
    # Advisory checks are excluded from both the numerator and the
    # denominator of the summary.
    n = len(mm.VALIDATE_HARD_CHECKS)
    assert f"validate: {n}/{n} checks passed" in out


def test_validate_destinations_skip_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, calls = prepare_validate(tmp_path, monkeypatch)
    rc = mm.main(["validate", "--skip-destinations"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "SKIP destinations" in out
    names = leaf_names(calls)
    assert "destinations" not in names
    # Hard leaf checks are unaffected by the advisory skip flag; the
    # skipped check's leaf call is the only one removed.
    assert sorted(names) == sorted(
        n for n in (hard_leaf_names() + advisory_leaf_names()) if n != "destinations"
    )


def test_validate_destinations_advisory_rc_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Even a nonzero leaf rc on an advisory check cannot move the
    # overall exit code.
    prepare_validate(tmp_path, monkeypatch, check_rc={"destinations": 1})
    rc = mm.main(["validate"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "ADVISORY destinations" in out


def test_validate_skip_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _, calls = prepare_validate(tmp_path, monkeypatch)
    rc = mm.main(["validate", "--skip-tsv-structure"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "SKIP tsv-structure" in out
    # The skipped check's leaf call is the only one removed — every
    # other registered leaf check still ran exactly once.
    names = leaf_names(calls)
    assert "tsv-structure" not in names
    assert sorted(names) == sorted(
        n for n in (hard_leaf_names() + advisory_leaf_names()) if n != "tsv-structure"
    )
    # The denominator counts only ran hard checks.
    n = len(mm.VALIDATE_HARD_CHECKS) - 1
    assert f"validate: {n}/{n} checks passed" in out


def test_validate_summary_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_validate(tmp_path, monkeypatch)
    rc = mm.main(["validate"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "PASS tsv-structure" in out
    n = len(mm.VALIDATE_HARD_CHECKS)
    assert f"validate: {n}/{n} checks passed" in out


def test_validate_region_override_skip_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, calls = prepare_validate(tmp_path, monkeypatch)
    rc = mm.main(["validate", "--skip-region-override"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "SKIP region-override" in out
    names = leaf_names(calls)
    assert "region-override" not in names
    assert sorted(names) == sorted(
        n for n in (hard_leaf_names() + advisory_leaf_names()) if n != "region-override"
    )
    n = len(mm.VALIDATE_HARD_CHECKS) - 1
    assert f"validate: {n}/{n} checks passed" in out


def _write_tsv(root: Path, rel: str, header_cells: list[str], rows: list[str]) -> str:
    """Write a fixture TSV: ``#``-prefixed header + verbatim rows."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# " + "\t".join(header_cells), *rows]
    path.write_text("\n".join(lines) + "\n")
    return rel


def test_validate_data_structure_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin = tmp_path / "shortest-path"
    rel = "src/main/resources/transports/transports.tsv"
    _write_tsv(
        plugin,
        rel,
        ["Origin", "Destination", "menuOption menuTarget objectID", "Bogus"],
        [
            "1 2 0\t3 4 0\tOpen Door 1\tok",
            "1 2 0",
            "not-a-coord\t3 4 0\tX",
            "# a section comment",
            "\t3 4 0\tY",
        ],
    )
    monkeypatch.setattr(vd, "PLUGIN", plugin)
    monkeypatch.setattr(vd, "_git_ls_files", lambda *_ps: [rel])
    rc = vd.main(["tsv-structure"])
    out = capsys.readouterr().out
    assert rc == 1
    # Unknown header cell named.
    assert "Bogus" in out
    # Short data row (line 3) and malformed coordinate (line 4) are
    # file:line findings, not silent skips.
    assert f"{rel}:3" in out
    assert f"{rel}:4" in out
    # The permutation pair check fires: row 6 has a blank Origin with a
    # concrete Destination but no row has a concrete Origin with a
    # blank Destination — a dead anchor set.
    assert "permutation" in out.lower()
    assert "Summary:" in out


def test_validate_data_structure_check_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin = tmp_path / "shortest-path"
    rel = "src/main/resources/transports/transports.tsv"
    _write_tsv(
        plugin,
        rel,
        ["Origin", "Destination", "menuOption menuTarget objectID"],
        ["1 2 0\t\tOpen Door 1", "\t3 4 0\tOpen Door 1"],
    )
    monkeypatch.setattr(vd, "PLUGIN", plugin)
    monkeypatch.setattr(vd, "_git_ls_files", lambda *_ps: [rel])
    rc = vd.main(["tsv-structure"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Summary:" in out


# ---------- validate: freshness hard check ----------


def test_freshness_happy_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, calls = prepare_validate(tmp_path, monkeypatch)
    mm.main(["validate"])
    out = capsys.readouterr().out
    assert "PASS freshness" in out
    # Both timestamps print either way — they are the diagnostic.
    assert "2026-09-08" in out
    assert "2026-09-10" in out
    kinds = [validate_kind(c) for c, _ in calls]
    assert "fetch" in kinds
    assert "curl" in kinds
    assert "log-auto" in kinds
    assert "log-pin" in kinds


def test_freshness_dead_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # No "Update collision map" commits on upstream/master — the weekly
    # regeneration CI is dead and that must be a hard failure.
    prepare_validate(tmp_path, monkeypatch, auto_commit="")
    rc = mm.main(["validate"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL freshness" in out
    assert "auto-commit" in out


def test_freshness_missed_bump(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Latest live cache is more than a weekly cadence newer than the
    # last auto-commit — upstream ran but skipped the bump.
    prepare_validate(
        tmp_path,
        monkeypatch,
        caches=[
            {
                "game": "oldschool",
                "environment": "live",
                "id": 1,
                "timestamp": "2026-09-25T00:00:00Z",
            }
        ],
    )
    rc = mm.main(["validate"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL freshness" in out
    assert "days" in out


def test_freshness_stale_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Collision-map commits on upstream/master that the submodule pin
    # lacks — the gitlink needs bumping.
    prepare_validate(tmp_path, monkeypatch, ahead="deadbeefcafe\nbeefcafe1234\n")
    rc = mm.main(["validate"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL freshness" in out
    assert "behind upstream/master" in out


def test_freshness_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Every unresolvable input is a FAIL naming what could not be
    # determined — never a silent pass.
    cases: tuple[tuple[dict[str, Any], str], ...] = (
        ({"fetch_rc": 128, "fetch_stderr": "fatal: unreachable"}, "upstream"),
        ({"curl_rc": 7}, "caches.json"),
        ({"curl_stdout": "{not json"}, "caches.json"),
        ({"caches": []}, "caches.json"),
        ({"ls_tree_rc": 128}, "gitlink"),
        ({"gitlink": "040000 tree deadbeefcafe\tshortest-path"}, "gitlink"),
    )
    for i, (kwargs, needle) in enumerate(cases):
        prepare_validate(tmp_path / str(i), monkeypatch, **kwargs)
        rc = mm.main(["validate"])
        out = capsys.readouterr().out
        assert rc == 1, kwargs
        assert "FAIL freshness" in out, kwargs
        assert needle in out, (kwargs, needle)


def test_freshness_missing_tool_is_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_validate(tmp_path, monkeypatch)

    def missing(names: list[str]) -> None:
        raise SystemExit(f"missing required tools: {names[0]}")

    monkeypatch.setattr(mm, "check_tools", missing)
    rc = mm.main(["validate"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL freshness" in out
    assert "curl" in out


# ---------- validate: drift advisory tier ----------


def test_drift_skip_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, calls = prepare_validate(tmp_path, monkeypatch, cache_ready=True)
    mm.main(["validate"])
    out = capsys.readouterr().out
    assert "SKIP drift" in out
    assert "--drift" in out
    assert not any(c[0] == "./gradlew" for c, _ in calls)


def test_drift_advisory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _, calls = prepare_validate(tmp_path, monkeypatch, cache_ready=True)
    mm.main(["validate", "--drift"])
    out = capsys.readouterr().out
    argv = next(c for c, _ in calls if c[:2] == ["./gradlew", "transportAnchorDrift"])
    assert argv == [
        "./gradlew",
        "transportAnchorDrift",
        f"-PtransportDriftCacheDir={repo / 'cache'}",
        f"-PtransportDriftXteaPath={repo / 'keys.json'}",
    ]
    argv = next(c for c, _ in calls if c[:2] == ["./gradlew", "destinationDrift"])
    assert argv == [
        "./gradlew",
        "destinationDrift",
        f"-PdestinationDriftCacheDir={repo / 'cache'}",
        f"-PdestinationDriftXteaPath={repo / 'keys.json'}",
    ]
    assert "ADVISORY drift" in out
    assert "build/transport-drift.txt" in out
    assert "build/destination-drift.txt" in out


def test_drift_advisory_detector_error_never_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A failing detector still reports ADVISORY — the exit code is
    # unreachable for the drift tier.
    _repo, _, _calls = prepare_validate(tmp_path, monkeypatch, cache_ready=True, drift_rc=1)
    rc = mm.main(["validate", "--drift"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "ADVISORY drift" in out
    assert "detector error" in out


def test_drift_no_cache_advises_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, calls = prepare_validate(tmp_path, monkeypatch, cache_ready=False)
    rc = mm.main(["validate", "--drift"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "ADVISORY drift" in out
    assert "maintenance.py cache" in out
    assert not any(c[0] == "./gradlew" for c, _ in calls)


# ---------- validate: season advisory tier ----------


def test_season_skip_and_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Ungated: no flag, no marker -> SKIP with the enablement hint.
    _, _, calls = prepare_validate(tmp_path / "a", monkeypatch)
    rc = mm.main(["validate"])
    out = capsys.readouterr().out
    assert "SKIP season" in out
    assert "--season-active" in out or "season_active" in out
    kinds = [validate_kind(c) for c, _ in calls]
    assert "seasonal-leaf" not in kinds

    # Flag on + cache present: wiki leaf then both league probes,
    # everything advisory.
    _repo, _, calls = prepare_validate(tmp_path / "b", monkeypatch, cache_ready=True)
    rc = mm.main(["validate", "--season-active"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "ADVISORY season" in out
    kinds = [validate_kind(c) for c, _ in calls]
    assert "seasonal-leaf" in kinds
    assert "gradle:leagueAreaStructDump" in kinds
    assert "gradle:leagueScriptScan" in kinds
    assert "leagues_regions.tsv" in out

    # The committed marker gates the tier on without the flag; with no
    # cache the probes are skipped but the tier stays advisory.
    _, _, calls = prepare_validate(tmp_path / "c", monkeypatch, marker=True)
    rc = mm.main(["validate"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "ADVISORY season" in out
    # The marker's season label reaches the report line.
    assert "Demonic Pacts" in out
    kinds = [validate_kind(c) for c, _ in calls]
    assert "seasonal-leaf" in kinds
    assert "gradle:leagueAreaStructDump" not in kinds
    assert "maintenance.py cache" in out


def test_season_flagless_marker_absent_never_calls_gradle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, calls = prepare_validate(tmp_path, monkeypatch, cache_ready=True)
    mm.main(["validate"])
    assert not any(c[0] == "./gradlew" for c, _ in calls)


# ---------- maintenance runbook (docs/maintenance.md) ----------


RUNBOOK = ROOT / "docs" / "maintenance.md"


def test_runbook_exists_and_names_every_subcommand() -> None:
    assert RUNBOOK.exists()
    doc = RUNBOOK.read_text()
    for sub in (
        "cache",
        "collision-map",
        "regions",
        "bank",
        "seasonal",
        "refresh",
        "probes",
        "verify",
        "validate",
    ):
        assert sub in doc, f"runbook never mentions '{sub}'"


def test_runbook_documents_three_tiers() -> None:
    doc = RUNBOOK.read_text()
    for heading in ("Weekly refresh", "New league season", "Upstream-issue-driven"):
        assert heading in doc, f"runbook lacks the '{heading}' tier"


def test_runbook_no_planning_literal() -> None:
    assert ".planning" not in RUNBOOK.read_text()


def test_runbook_states_key_rules() -> None:
    doc = RUNBOOK.read_text()
    assert "workflow_dispatch" in doc, "fork-Actions workflow_dispatch-only rule undocumented"
    assert "Region override" in doc, "Region override column rule undocumented"


# ---------- --shortest-path-dir (worktree support) ----------


def test_use_shortest_path_dir_repoints_submodule_and_gradle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    redirect_repo(tmp_path, monkeypatch)
    monkeypatch.setenv(mm.SUBMODULE_ENV, "placeholder")  # restored on teardown
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "build.gradle").write_text("")

    mm.use_shortest_path_dir(str(worktree))

    assert worktree.resolve() == mm.SUBMODULE
    assert mm.os.environ[mm.SUBMODULE_ENV] == str(worktree.resolve())
    assert mm._sub_git_dir() == str(worktree.resolve())


def test_use_shortest_path_dir_default_keeps_relative_git_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    redirect_repo(tmp_path, monkeypatch)
    mm.use_shortest_path_dir(None)
    assert mm._sub_git_dir() == "shortest-path"


def test_use_shortest_path_dir_rejects_non_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    redirect_repo(tmp_path, monkeypatch)
    with pytest.raises(SystemExit, match="not a shortest-path checkout"):
        mm.use_shortest_path_dir(str(tmp_path))


def test_clean_gate_inspects_the_overridden_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    redirect_repo(tmp_path, monkeypatch)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    monkeypatch.setattr(mm, "SUBMODULE", worktree.resolve())
    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> mm.Completed:
        seen.append(cmd)
        return cp(cmd)

    monkeypatch.setattr(mm, "run", fake_run)
    mm.require_clean_submodule()
    assert seen == [["git", "-C", str(worktree.resolve()), "status", "--porcelain"]]
