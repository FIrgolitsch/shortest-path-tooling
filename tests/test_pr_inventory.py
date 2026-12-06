"""Tests for ``scripts/pr_inventory.py``.

Git behaviour (fetch, fork base, own range, merge probe) runs on the real
throwaway repositories built by the ``stacked_history`` fixture; only the gh
seam is faked, with a trimmed and neutralised capture of ``gh pr list``.
Nothing here touches the network, the real submodule or the planning files.
"""

import copy
import json
import os
import re
import shlex
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, override

import pytest

import pr_common as pc
import pr_inventory as pi

if TYPE_CHECKING:
    from collections.abc import Callable

    from conftest import StackedHistory

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "gh_pr_inventory.json"

# Branches of the stacked_history fixture that stand in for each PR head.
BRANCHES = {
    812: "stacked",
    836: "rooted",
    937: "conflicting",
    941: "fresh",
    942: "fresh",
    954: "fresh",
    960: "rooted",
}

COLUMNS = list(pi.TABLE_COLUMNS)


def _require_tiktoken() -> None:
    """Skip unless tiktoken imports and its encoding can actually be loaded."""
    tiktoken = pytest.importorskip("tiktoken")
    try:
        tiktoken.get_encoding("cl100k_base")
    except Exception as exc:  # noqa: BLE001 - network or cache failure, any error means skip
        pytest.skip(f"tiktoken encoding unavailable: {exc}")


def make_upstream_prs(
    h: StackedHistory, mapping: dict[int, str] | None = None
) -> list[dict[str, Any]]:
    """Push branch tips to refs/pull/N/head upstream; return the gh list.

    The fixture list has its headRefOid rewritten to the pushed SHAs for every
    mapped number (the others keep their placeholder).
    """
    mapping = BRANCHES if mapping is None else mapping
    prs = json.loads(FIXTURE.read_text(encoding="utf-8"))
    refspecs = [
        f"refs/heads/{branch}:refs/pull/{number}/head" for number, branch in sorted(mapping.items())
    ]
    if refspecs:
        h.repo.git("push", h.upstream_url, *refspecs)
    branches = sorted(set(mapping.values()))
    tips = h.repo.git("rev-parse", *[f"{b}^{{commit}}" for b in branches])
    tip_of = dict(zip(branches, tips.split(), strict=True))
    for pr in prs:
        if pr["number"] in mapping:
            pr["headRefOid"] = tip_of[mapping[pr["number"]]]
    return prs


def ledger_text() -> str:
    return "\n".join(  # noqa: FLY002 - a list of lines reads better than one long f-string
        [
            "# Sign-off",
            "",
            "## Decisions",
            "",
            "| PR | Decision | Work to do |",
            "|----|----------|------------|",
            "| #812 | Include, **full version** | Rewrite in place |",
            "| #836 | **Defer to next release** | Not in this release |",
            "| #937 | Excluded | Next release |",
            "| #941 + #942 | Include both | Merge the second one |",
            "| #954 | Include | Land early |",
            "| #900 | Include | Cherry-pick |",
            "",
            "## Token-reduction guidance",
            "",
            "| PR | Guidance |",
            "|----|----------|",
            "| #812, #954 | Deferred until later |",
            "| #941/#942 | Excluded for now |",
            "",
        ]
    )


class Result:
    """What one inventory run printed, returned and asked of gh."""

    def __init__(
        self,
        code: int,
        out: str,
        err: str,
        calls: list[list[str]],
        ledger_path: Path | None,
        sleeps: list[float],
    ) -> None:
        self.code = code
        self.out = out
        self.err = err
        self.calls = calls
        self.ledger_path = ledger_path
        self.sleeps = sleeps

    def view_calls(self, field: str) -> list[list[str]]:
        return [c for c in self.calls if c[1] == "view" and field in c[c.index("--json") + 1]]


def _default_view(number: int, args: list[str]) -> dict[str, Any]:
    fields = args[args.index("--json") + 1]
    if "mergedAt" in fields:
        return {
            "number": number,
            "state": "MERGED",
            "mergedAt": "2026-11-09T00:00:00Z",
            "mergeCommit": {"oid": "c" * 40},
        }
    return {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}


class RunInventory(Protocol):
    """The callable the `run_inventory` fixture provides."""

    def __call__(
        self,
        *extra: str,
        prs: list[dict[str, Any]] | None = None,
        view: Callable[[int, list[str]], dict[str, Any]] | None = None,
        tokens: bool = False,
        ledger: bool = True,
        list_result: object = None,
        release_tag: str | None = "v1.0.3",
    ) -> Result: ...


@pytest.fixture
def run_inventory(
    stacked_history: StackedHistory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> RunInventory:
    """Provide a runner for `pi.main` against the synthetic repository with gh faked.

    Extra command-line arguments are passed through, so later additions to
    the CLI can reuse this helper.  The fake gh fails the test on any
    subcommand other than `pr list` or `pr view`.
    """
    h = stacked_history

    def run(
        *extra: str,
        prs: list[dict[str, Any]] | None = None,
        view: Callable[[int, list[str]], dict[str, Any]] | None = None,
        tokens: bool = False,
        ledger: bool = True,
        list_result: object = None,
        release_tag: str | None = "v1.0.3",
    ) -> Result:
        prs = make_upstream_prs(h) if prs is None else prs
        calls: list[list[str]] = []
        sleeps: list[float] = []
        view_fn = view or _default_view
        listing = prs if list_result is None else list_result

        def fake_gh_json(args: list[str], **_kwargs: object) -> object:
            calls.append(list(args))
            assert args[0] == "pr", args
            assert args[1] in ("list", "view"), args
            if args[1] == "list":
                if isinstance(listing, Exception):
                    raise listing
                return copy.deepcopy(listing)
            return view_fn(int(args[2]), args)

        monkeypatch.setattr(pi.pc, "gh_json", fake_gh_json)
        monkeypatch.setattr(pi, "sleep", sleeps.append)
        argv = ["--repo", str(h.repo.path), "--old-base", h.old_tip]
        ledger_path: Path | None = None
        if ledger:
            ledger_path = tmp_path / "ledger.md"
            ledger_path.write_text(ledger_text(), encoding="utf-8")
            argv += ["--ledger", str(ledger_path)]
        if not tokens:
            argv.append("--no-tokens")
        if release_tag is not None:
            argv += ["--release-tag", release_tag]
        argv += list(extra)
        code = pi.main(argv)
        captured = capsys.readouterr()
        return Result(code, captured.out, captured.err, calls, ledger_path, sleeps)

    return run


def table_rows(out: str) -> dict[int, dict[str, str]]:
    """Return {number: {column: cell}} of the main table (the one with every column)."""
    rows: dict[int, dict[str, str]] = {}
    for line in out.splitlines():
        if not line.startswith("| #"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split(" | ")]
        if len(cells) != len(COLUMNS):
            continue
        rows[int(cells[0].lstrip("#"))] = dict(zip(COLUMNS, cells, strict=True))
    return rows


def table_order(out: str) -> list[int]:
    order: list[int] = []
    for line in out.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split(" | ")]
        if line.startswith("| #") and len(cells) == len(COLUMNS):
            order.append(int(cells[0].lstrip("#")))
    return order


# ---------- tracer: rows, ledger join, fork base ----------


def test_inventory_end_to_end_rows_sorted_with_dispositions(
    run_inventory: RunInventory, stacked_history: StackedHistory
) -> None:
    h = stacked_history
    assert h.local_master != h.sha["M3"]
    result = run_inventory()
    assert result.code == 0, result.err
    assert table_order(result.out) == [812, 836, 937, 941, 942, 954, 960]
    rows = table_rows(result.out)
    assert rows[812]["Disposition"] == "include"
    assert rows[836]["Disposition"] == "deferred"
    assert rows[937]["Disposition"] == "excluded"
    assert rows[812]["Own commits"].startswith(f"2, fork base {h.sha['OLD'][:9]} (old-line)")
    assert rows[812]["Head SHA"] == h.sha["S3"]
    assert rows[812]["GitHub"] == "CONFLICTING (DIRTY)"
    assert rows[937]["Local probe"].startswith("conflict, ")
    assert rows[954]["Local probe"] == "clean"
    # Based on the upstream tip M3, not on the stale local master M1.
    assert f"fork base {h.sha['M3'][:9]} (master)" in rows[941]["Own commits"]
    assert rows[941]["Can modify"] == "no"
    assert rows[812]["Can modify"] == "yes"
    assert rows[812]["Head"] == "contributor-c/shortest-path:example-branch-812"
    assert f"mainline: upstream/master at {h.sha['M3'][:12]}" in result.out


def test_min_number_boundary_is_inclusive(run_inventory: RunInventory) -> None:
    result = run_inventory()
    order = table_order(result.out)
    assert 812 in order
    assert 811 not in order
    assert 617 not in order
    assert "#811" not in result.out
    assert "#617" not in result.out


def test_two_key_ledger_row_applies_to_both(run_inventory: RunInventory) -> None:
    rows = table_rows(run_inventory().out)
    assert rows[941]["Disposition"] == rows[942]["Disposition"] == "include"
    assert rows[941]["Work plan"] == rows[942]["Work plan"] == "Merge the second one"


def test_table_shows_each_pr_title(run_inventory: RunInventory) -> None:
    rows = table_rows(run_inventory().out)
    assert rows[954]["Title"] == "Example change 954"
    assert rows[942]["Title"] == "Example change 942"


@pytest.mark.parametrize("title", ["a\\|b", "a\\\\|b", "tail\\", "a|b"])
def test_table_row_keeps_its_cell_count_for_backslashes_and_pipes(title: str) -> None:
    line = pi._table_line(["#1", title, "c"])
    # Split on pipes that are not escaped; a pipe after an even run of
    # backslashes is a separator.
    cells = re.split(r"(?<!\\)(?:\\\\)*\|", line)
    assert len(cells) == 3 + 2


def test_ledger_second_table_is_ignored(run_inventory: RunInventory) -> None:
    rows = table_rows(run_inventory().out)
    assert rows[812]["Disposition"] == "include"
    assert rows[954]["Disposition"] == "include"
    assert rows[954]["Work plan"] == "Land early"


def test_ledger_file_is_not_modified(run_inventory: RunInventory, tmp_path: Path) -> None:
    ledger = tmp_path / "own-ledger.md"
    ledger.write_text(ledger_text(), encoding="utf-8")
    before = ledger.read_bytes()
    mtime = ledger.stat().st_mtime_ns
    result = run_inventory("--ledger", str(ledger), ledger=False)
    assert result.code == 0, result.err
    assert table_rows(result.out)[812]["Disposition"] == "include"
    assert ledger.read_bytes() == before
    assert ledger.stat().st_mtime_ns == mtime


def test_head_that_differs_from_gh_aborts(
    run_inventory: RunInventory, stacked_history: StackedHistory
) -> None:
    h = stacked_history
    prs = make_upstream_prs(h)
    for pr in prs:
        if pr["number"] == 836:
            pr["headRefOid"] = "1" * 40
    result = run_inventory(prs=prs)
    assert result.code == 2
    assert "PR 836 head moved during the run" in result.err
    assert result.out == ""


# ---------- tokens ----------


def test_tokens_skipped_with_unavailable_counter(
    run_inventory: RunInventory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        pi.pc,
        "load_token_counter",
        lambda: pc.TokenCounter(available=False, reason="tiktoken unavailable: test"),
    )
    result = run_inventory(tokens=True)
    assert result.code == 0, result.err
    rows = table_rows(result.out)
    assert len(rows) == 7
    for row in rows.values():
        assert row["Tokens as submitted"].startswith("SKIPPED (tiktoken unavailable: test")


def test_token_delta_as_submitted_matches_measure(
    run_inventory: RunInventory, stacked_history: StackedHistory
) -> None:
    _require_tiktoken()
    h = stacked_history
    result = run_inventory(tokens=True)
    assert result.code == 0, result.err
    counter = pc.load_token_counter()
    head_tokens = counter.measure(h.repo.path, h.sha["S3"])[0]
    base_tokens = counter.measure(h.repo.path, h.sha["OLD"])[0]
    delta = head_tokens - base_tokens
    assert delta != 0
    assert table_rows(result.out)[812]["Tokens as submitted"] == f"{delta:+d}"


# ---------- UNKNOWN mergeability ----------


def _unknown_then(
    final_answers: list[dict[str, Any]],
) -> Callable[[int, list[str]], dict[str, Any]]:
    """Return a view fake answering the mergeable re-read from a list, in order."""
    answers = list(final_answers)

    def view(number: int, args: list[str]) -> dict[str, Any]:
        if "mergedAt" in args[args.index("--json") + 1]:
            return _default_view(number, args)
        return answers.pop(0) if len(answers) > 1 else answers[0]

    return view


def test_unknown_mergeable_resolves_on_retry(run_inventory: RunInventory) -> None:
    view = _unknown_then(
        [
            {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"},
            {"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"},
        ]
    )
    result = run_inventory(view=view)
    assert result.code == 0, result.err
    row = table_rows(result.out)[960]
    assert row["GitHub"] == "MERGEABLE (CLEAN)"
    assert "UNKNOWN" not in row["Flags"].split("; ")
    assert len(result.view_calls("mergeable")) == 2
    assert pi.UNKNOWN_DELAY_SECONDS in result.sleeps


def test_unknown_mergeable_flagged_after_retries(run_inventory: RunInventory) -> None:
    result = run_inventory()
    assert result.code == 0, result.err
    row = table_rows(result.out)[960]
    assert row["GitHub"] == "UNKNOWN"
    assert "UNKNOWN" in row["Flags"].split("; ")
    calls = result.view_calls("mergeable")
    assert len(calls) == pi.UNKNOWN_RETRIES == 3
    assert {c[2] for c in calls} == {"960"}
    assert result.sleeps
    assert set(result.sleeps) == {pi.UNKNOWN_DELAY_SECONDS}


# ---------- fail-closed aborts ----------


def test_list_length_equal_to_limit_aborts(run_inventory: RunInventory) -> None:
    result = run_inventory("--limit", "9")
    assert result.code == 2
    assert "--limit" in result.err
    assert result.out == ""


@pytest.mark.parametrize("where", ["list", "view"])
def test_gh_error_aborts_without_partial_output(run_inventory: RunInventory, where: str) -> None:
    error = pc.UnusableInput("gh pr failed (exit 1): boom")
    if where == "list":
        result = run_inventory(list_result=error)
    else:

        def view(number: int, args: list[str]) -> dict[str, Any]:
            if "mergedAt" in args[args.index("--json") + 1]:
                raise error
            return _default_view(number, args)

        result = run_inventory(view=view)
    assert result.code == 2
    assert "boom" in result.err
    assert result.out == ""


def test_non_list_gh_output_aborts(run_inventory: RunInventory) -> None:
    result = run_inventory(list_result={"message": "nope"})
    assert result.code == 2
    assert result.out == ""


# ---------- gone, new and changed ----------


def _gone_section(out: str) -> str:
    return out.split("## Gone since the sign-off", 1)[1]


def test_gone_pr_merged_and_closed(run_inventory: RunInventory) -> None:
    merged = run_inventory()
    assert merged.code == 0, merged.err
    assert "| #900 | include | GONE: MERGED (" + "c" * 9 + ") | Cherry-pick |" in _gone_section(
        merged.out
    )
    assert [c[2] for c in merged.view_calls("mergedAt")] == ["900"]
    assert merged.view_calls("mergedAt")[0][-1] == "number,state,mergedAt,mergeCommit"

    def closed(number: int, args: list[str]) -> dict[str, Any]:
        if "mergedAt" in args[args.index("--json") + 1]:
            return {"number": number, "state": "CLOSED", "mergedAt": None, "mergeCommit": None}
        return _default_view(number, args)

    result = run_inventory(view=closed)
    assert "| #900 | include | GONE: CLOSED | Cherry-pick |" in _gone_section(result.out)


def test_gone_pr_reported_open_aborts(run_inventory: RunInventory) -> None:
    def still_open(number: int, args: list[str]) -> dict[str, Any]:
        if "mergedAt" in args[args.index("--json") + 1]:
            return {"number": number, "state": "OPEN", "mergedAt": None, "mergeCommit": None}
        return _default_view(number, args)

    result = run_inventory(view=still_open)
    assert result.code == 2
    assert "900" in result.err
    assert result.out == ""


def test_open_pr_missing_from_ledger_is_new(run_inventory: RunInventory) -> None:
    rows = table_rows(run_inventory().out)
    assert rows[960]["Disposition"] == "unlisted"
    assert "NEW" in rows[960]["Flags"].split("; ")
    assert "NEW" not in rows[812]["Flags"].split("; ")
    assert "DRAFT" in rows[960]["Flags"].split("; ")


def _write_prev(tmp_path: Path, entries: list[dict[str, Any]], **overrides: object) -> Path:
    data: dict[str, Any] = {
        "schema_version": 1,
        "generated": "2026-11-01T00:00:00Z",
        "prs": entries,
    }
    data.update(overrides)
    path = tmp_path / "prev.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_prev_snapshot_flags_changed_head_and_mergeable(
    run_inventory: RunInventory, stacked_history: StackedHistory, tmp_path: Path
) -> None:
    h = stacked_history
    prs = make_upstream_prs(h)
    prev = _write_prev(
        tmp_path,
        [
            {"number": 812, "head_oid": "f" * 40, "github_mergeable": "CONFLICTING"},
            {"number": 836, "head_oid": h.repo.rev("rooted"), "github_mergeable": "CONFLICTING"},
            {"number": 954, "head_oid": h.repo.rev("fresh"), "github_mergeable": "MERGEABLE"},
        ],
    )
    result = run_inventory("--prev", str(prev), prs=prs)
    assert result.code == 0, result.err
    rows = table_rows(result.out)
    assert "CHANGED: head" in rows[812]["Flags"].split("; ")
    assert "CHANGED: mergeable" not in rows[812]["Flags"].split("; ")
    assert "CHANGED: mergeable" in rows[836]["Flags"].split("; ")
    assert "CHANGED: head" not in rows[836]["Flags"].split("; ")
    assert not any(f.startswith("CHANGED") for f in rows[954]["Flags"].split("; "))
    assert f"previous snapshot: {prev} (generated 2026-11-01T00:00:00Z)" in result.out


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        json.dumps({"schema_version": 2, "generated": "x", "prs": []}),
        json.dumps([1, 2]),
    ],
)
def test_unusable_prev_snapshot_aborts(
    run_inventory: RunInventory, tmp_path: Path, content: str
) -> None:
    path = tmp_path / "bad.json"
    path.write_text(content, encoding="utf-8")
    result = run_inventory("--prev", str(path))
    assert result.code == 2
    assert result.out == ""


def test_first_run_reports_baseline(run_inventory: RunInventory) -> None:
    result = run_inventory()
    assert "previous snapshot: none, this run is the baseline" in result.out
    assert "CHANGED" not in result.out


# ---------- rendering of edge cases ----------


def test_null_head_repository_renders_deleted_fork(run_inventory: RunInventory) -> None:
    result = run_inventory()
    assert result.code == 0, result.err
    assert table_rows(result.out)[960]["Head"] == "(deleted fork):example-branch-960"


def test_missing_ledger_marks_all_unlisted(run_inventory: RunInventory) -> None:
    result = run_inventory(ledger=False)
    assert result.code == 0, result.err
    assert "no ledger given: every PR is unlisted" in result.out
    rows = table_rows(result.out)
    assert {r["Disposition"] for r in rows.values()} == {"unlisted"}
    assert not any("NEW" in r["Flags"].split("; ") for r in rows.values())
    assert "## Gone since the sign-off" in result.out


def test_reduction_base_fallback_flagged(run_inventory: RunInventory) -> None:
    result = run_inventory("--old-base", "1" * 40)
    assert result.code == 0, result.err
    rows = table_rows(result.out)
    assert all("BASE-FALLBACK" in r["Flags"].split("; ") for r in rows.values())
    warnings = result.out.split("## Warnings", 1)[1]
    assert "#812: reduction base " + "1" * 12 + " not found locally" in warnings


def test_own_count_above_threshold_flagged(
    run_inventory: RunInventory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pi.pc, "OWN_COUNT_WARN", 1)
    result = run_inventory()
    rows = table_rows(result.out)
    assert "OWN>1" in rows[812]["Flags"].split("; ")
    assert not any(f.startswith("OWN>") for f in rows[954]["Flags"].split("; "))
    assert "#812: own count 2 exceeds 1" in result.out.split("## Warnings", 1)[1]


def test_tokens_skipped_rows_carry_flag(
    run_inventory: RunInventory, monkeypatch: pytest.MonkeyPatch
) -> None:
    skipped = run_inventory()
    assert skipped.code == 0
    rows = table_rows(skipped.out)
    assert all("TOKENS SKIPPED" in r["Flags"].split("; ") for r in rows.values())
    assert all(r["Tokens as submitted"] == "SKIPPED (--no-tokens)" for r in rows.values())
    monkeypatch.setattr(
        pi.pc,
        "load_token_counter",
        lambda: pc.TokenCounter(available=False, reason="tiktoken unavailable: test"),
    )
    with_tokens = run_inventory(tokens=True)
    assert with_tokens.code == skipped.code == 0


def test_token_measure_failure_is_reported_not_gating(
    run_inventory: RunInventory, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Failing(pc.TokenCounter):
        @override
        def measure(self, repo: str | Path, ref: str) -> tuple[int, int]:
            raise pc.UnusableInput("cannot measure tokens at x: boom")

    monkeypatch.setattr(
        pi.pc, "load_token_counter", lambda: Failing(available=True, module=None, enc=None)
    )
    result = run_inventory(tokens=True)
    assert result.code == 0, result.err
    row = table_rows(result.out)[812]
    assert row["Tokens as submitted"].startswith("FAILED (")
    assert "TOKENS SKIPPED" in row["Flags"].split("; ")
    assert "#812: token measure failed" in result.out.split("## Warnings", 1)[1]


def _without_generated(out: str) -> str:
    return "\n".join(line for line in out.splitlines() if not line.startswith("Generated: "))


def test_render_is_deterministic_and_order_independent(
    run_inventory: RunInventory, stacked_history: StackedHistory
) -> None:
    prs = make_upstream_prs(stacked_history)
    first = run_inventory(prs=prs)
    second = run_inventory(prs=prs)
    reverse = run_inventory(prs=prs, list_result=list(reversed(prs)))
    forward = run_inventory(prs=prs, list_result=sorted(prs, key=lambda p: p["number"]))
    assert first.code == second.code == reverse.code == 0
    assert _without_generated(first.out) == _without_generated(second.out)
    assert _without_generated(first.out) == _without_generated(reverse.out)
    assert _without_generated(first.out) == _without_generated(forward.out)
    assert table_order(first.out) == sorted(table_order(first.out))


def test_empty_open_list_prints_no_open_prs(run_inventory: RunInventory) -> None:
    result = run_inventory(list_result=[])
    assert result.code == 0, result.err
    assert "(no open PRs at or above #812)" in result.out
    assert table_rows(result.out) == {}
    gone = _gone_section(result.out)
    assert "| #900 |" in gone
    assert "| #812 |" in gone


def test_only_read_gh_commands_are_issued(run_inventory: RunInventory) -> None:
    result = run_inventory()
    assert result.calls
    assert all(c[:2] in (["pr", "list"], ["pr", "view"]) for c in result.calls)
    assert result.calls[0][:2] == ["pr", "list"]


def test_untrusted_marker_precedes_text_blocks(run_inventory: RunInventory) -> None:
    out = run_inventory().out
    lines = out.splitlines()
    for heading in ("## Titles", "## Details"):
        idx = lines.index(heading)
        assert pi.UNTRUSTED_MARKER in lines[idx + 1 : idx + 4]
    first_table = next(i for i, line in enumerate(lines) if line.startswith("| PR "))
    assert pi.UNTRUSTED_MARKER in lines[first_table - 3 : first_table]


# ---------- release block and token baseline ----------


def release_section(out: str) -> str:
    """Return the text of the "Master since" block, up to the next level-two heading."""
    return out.split("## Master since ", 1)[1].split("\n## ", 1)[0]


def push_tag(h: StackedHistory, name: str, ref: str, *, keep_local: bool = True) -> None:
    """Create a lightweight tag on `ref`, pushed to the bare upstream."""
    h.repo.git("tag", name, ref)
    h.repo.git("push", h.upstream_url, f"refs/tags/{name}:refs/tags/{name}")
    if not keep_local:
        h.repo.git("tag", "-d", name)


class FixedCounter(pc.TokenCounter):
    """A token counter answering from a table, without tiktoken."""

    def __init__(self, table: dict[str, tuple[int, int]]) -> None:
        super().__init__(available=True, module=None, enc=None)
        self.table = table

    @override
    def measure(self, repo: str | Path, ref: str) -> tuple[int, int]:
        sha = pc.resolve(repo, ref)
        if sha not in self.table:
            raise pc.UnusableInput(f"cannot measure tokens at {ref}: no data")
        return self.table[sha]


def test_release_block_lists_since_tag_commit_and_mapping(
    run_inventory: RunInventory, stacked_history: StackedHistory
) -> None:
    h = stacked_history
    result = run_inventory()
    assert result.code == 0, result.err
    block = release_section(result.out)
    assert f"- tag commit: {h.sha['M2']} (v1.0.3)" in block
    assert f"- master commit: {h.sha['M3']} (upstream/master)" in block
    assert h.sha["M1"] not in block
    assert "ahead of the tag by: 1 commit\n" in block
    assert "tag is an ancestor of master: yes" in block
    commits = block.split("### Commits since v1.0.3", 1)[1].split("###", 1)[0]
    assert pi.UNTRUSTED_MARKER in commits
    assert (
        f"- {h.sha['M3'][:9]} Test Author Add rope data (#900) "
        f"[ledger: include; GONE: MERGED ({'c' * 9})]"
    ) in commits
    assert commits.count("\n- ") == 1
    files = block.split("### Files changed since v1.0.3", 1)[1]
    assert "- src/main/resources/data.tsv" in files
    assert files.count("\n- ") == 1
    # The release block comes after the gone table.
    assert result.out.index(pi.GONE_HEADING) < result.out.index("## Master since")


def test_release_block_empty_range_prints_none(
    run_inventory: RunInventory, stacked_history: StackedHistory
) -> None:
    h = stacked_history
    push_tag(h, "v1.0.4", h.sha["M3"])
    result = run_inventory(release_tag="v1.0.4")
    assert result.code == 0, result.err
    block = release_section(result.out)
    assert "ahead of the tag by: 0 commits" in block
    assert (
        block.split("### Commits since v1.0.4", 1)[1].split("###", 1)[0].strip().endswith("(none)")
    )
    assert block.split("### Files changed since v1.0.4", 1)[1].strip().endswith("(none)")


def test_release_tag_is_fetched_when_only_the_remote_has_it(
    run_inventory: RunInventory, stacked_history: StackedHistory
) -> None:
    h = stacked_history
    push_tag(h, "v1.0.5", h.sha["M2"], keep_local=False)
    assert h.repo.git("tag", "--list", "v1.0.5").strip() == ""
    result = run_inventory(release_tag="v1.0.5")
    assert result.code == 0, result.err
    assert h.repo.rev("refs/tags/v1.0.5") == h.sha["M2"]
    assert f"- tag commit: {h.sha['M2']} (v1.0.5)" in release_section(result.out)


def test_release_block_missing_tag_records_master_only(
    run_inventory: RunInventory, stacked_history: StackedHistory
) -> None:
    h = stacked_history
    counter = FixedCounter({h.sha["M3"]: (4242, 3)})
    result = _run_with_counter(run_inventory, counter, release_tag="v9.9.9")
    assert result.code == 0, result.err
    block = release_section(result.out)
    assert "tag v9.9.9 not on upstream" in block
    assert f"- master commit: {h.sha['M3']} (upstream/master)" in block
    assert "- tokens at master: 4242 tokens, 3 files" in block
    assert "- tokens at the tag: SKIPPED (tag v9.9.9 not on upstream)" in block
    assert "- tokens master minus tag: SKIPPED (tag v9.9.9 not on upstream)" in block
    assert "(not computed: tag v9.9.9 not on upstream)" in block


def test_tag_not_ancestor_warns(
    run_inventory: RunInventory, stacked_history: StackedHistory
) -> None:
    h = stacked_history
    push_tag(h, "v0.9.0", h.sha["C1"])
    result = run_inventory(release_tag="v0.9.0")
    assert result.code == 0, result.err
    block = release_section(result.out)
    assert (
        "WARNING: v0.9.0 is not an ancestor of master: the list below is "
        "v0.9.0..master and needs a manual check"
    ) in block
    assert "tag is an ancestor of master: no" in block
    assert "ahead of the tag by: 3 commits" in block


def test_moved_release_tag_aborts(
    run_inventory: RunInventory, stacked_history: StackedHistory
) -> None:
    h = stacked_history
    h.repo.git("tag", "moved-source", h.sha["M3"])
    h.repo.git("push", "--force", h.upstream_url, "refs/tags/moved-source:refs/tags/v1.0.3")
    result = run_inventory()
    assert result.code == 2
    assert result.out == ""
    assert "fetch" in result.err
    # The local tag was not overwritten.
    assert h.repo.rev("refs/tags/v1.0.3") == h.sha["M2"]


def test_release_block_renders_with_no_open_prs(
    run_inventory: RunInventory, stacked_history: StackedHistory
) -> None:
    h = stacked_history
    result = run_inventory(list_result=[])
    assert result.code == 0, result.err
    assert "(no open PRs at or above #812)" in result.out
    block = release_section(result.out)
    assert f"- master commit: {h.sha['M3']} (upstream/master)" in block
    assert "Add rope data (#900)" in block


def test_release_tag_argument_is_validated(run_inventory: RunInventory) -> None:
    result = run_inventory("--release-tag=--upload-pack=x", release_tag=None)
    assert result.code == 2
    assert result.out == ""
    result = run_inventory(release_tag="bad..tag")
    assert result.code == 2
    assert result.out == ""


def test_release_commit_text_is_untrusted_and_escaped(
    run_inventory: RunInventory, stacked_history: StackedHistory
) -> None:
    h = stacked_history
    h.repo.git("checkout", "--quiet", "-b", "evil", h.sha["M3"])
    h.repo.commit(
        "Pipe | in subject (#901)",
        {"src/x|y.txt": "x\n"},
        author=("A | B", "evil\x40example.invalid"),
    )
    h.repo.git("push", h.upstream_url, "evil:refs/heads/master")
    result = run_inventory()
    assert result.code == 0, result.err
    block = release_section(result.out)
    commits = block.split("### Commits since v1.0.3", 1)[1].split("###", 1)[0]
    assert "A \\| B Pipe \\| in subject (#901) [ledger: not in ledger]" in commits
    assert "- src/x\\|y.txt" in block
    assert commits.index(pi.UNTRUSTED_MARKER) < commits.index("Pipe")


def _run_with_counter(
    run_inventory: RunInventory,
    counter: pc.TokenCounter,
    *extra: str,
    release_tag: str | None = "v1.0.3",
) -> Result:
    patcher = pytest.MonkeyPatch()
    try:
        patcher.setattr(pi.pc, "load_token_counter", lambda: counter)
        return run_inventory(*extra, tokens=True, release_tag=release_tag)
    finally:
        patcher.undo()


def test_release_tokens_skipped_with_reason(
    run_inventory: RunInventory, monkeypatch: pytest.MonkeyPatch
) -> None:
    skipped = run_inventory()
    assert skipped.code == 0, skipped.err
    block = release_section(skipped.out)
    assert "- tokens at the tag: SKIPPED (--no-tokens)" in block
    assert "- tokens at master: SKIPPED (--no-tokens)" in block
    assert "- tokens master minus tag: SKIPPED (--no-tokens)" in block
    monkeypatch.setattr(
        pi.pc,
        "load_token_counter",
        lambda: pc.TokenCounter(available=False, reason="tiktoken unavailable: test"),
    )
    unavailable = run_inventory(tokens=True)
    assert unavailable.code == 0, unavailable.err
    block = release_section(unavailable.out)
    for label in ("at the tag", "at master", "master minus tag"):
        assert f"- tokens {label}: SKIPPED (tiktoken unavailable: test)" in block


def test_release_token_figures_are_reported_never_gating(
    run_inventory: RunInventory, stacked_history: StackedHistory
) -> None:
    h = stacked_history
    table = {h.sha["M2"]: (1000, 2), h.sha["M3"]: (1250, 3)}
    result = _run_with_counter(run_inventory, FixedCounter(table))
    assert result.code == 0, result.err
    block = release_section(result.out)
    assert "- tokens at the tag: 1000 tokens, 2 files" in block
    assert "- tokens at master: 1250 tokens, 3 files" in block
    assert "- tokens master minus tag: +250" in block
    # A measure failure is shown as FAILED with a warning, and the exit code
    # does not depend on it.
    failing = _run_with_counter(run_inventory, FixedCounter({h.sha["M2"]: (1000, 2)}))
    assert failing.code == 0, failing.err
    block = release_section(failing.out)
    assert "- tokens at the tag: 1000 tokens, 2 files" in block
    assert "- tokens at master: FAILED (cannot measure tokens at" in block
    assert "- tokens master minus tag: FAILED (" in block
    assert "WARNING: token measure failed at upstream/master" in block


def test_release_token_totals_match_measure(
    run_inventory: RunInventory, stacked_history: StackedHistory
) -> None:
    _require_tiktoken()
    h = stacked_history
    result = run_inventory(tokens=True)
    assert result.code == 0, result.err
    counter = pc.load_token_counter()
    tag_tokens, tag_files = counter.measure(h.repo.path, h.sha["M2"])
    master_tokens, master_files = counter.measure(h.repo.path, h.sha["M3"])
    block = release_section(result.out)
    assert f"- tokens at the tag: {tag_tokens} tokens, {tag_files} files" in block
    assert f"- tokens at master: {master_tokens} tokens, {master_files} files" in block
    diff = master_tokens - tag_tokens
    expected = "0" if diff == 0 else f"{diff:+d}"
    assert f"- tokens master minus tag: {expected}" in block


# ---------- snapshot header, markdown file and JSON sidecar ----------

SIDECAR_KEYS = [
    "schema_version",
    "generated",
    "command",
    "gh_repo",
    "master",
    "min_number",
    "prs",
    "gone",
    "release",
    "warnings",
]


def test_md_snapshot_header_and_parent_dir(run_inventory: RunInventory, tmp_path: Path) -> None:
    target = tmp_path / "not" / "yet" / "there" / "snapshot.md"
    result = run_inventory("--md", str(target))
    assert result.code == 0, result.err
    text = target.read_text(encoding="utf-8")
    assert text == result.out
    lines = text.splitlines()
    assert lines[0] == "# PR inventory"
    assert lines[1].startswith("Generated: ")
    datetime.strptime(lines[1].removeprefix("Generated: "), "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=UTC
    )
    assert lines[2].startswith("Command: python3 scripts/pr_inventory.py --repo ")
    words = shlex.split(lines[2].removeprefix("Command: "))
    assert words[-4:] == ["--release-tag", "v1.0.3", "--md", str(target)]
    assert lines[3] == "Do not edit: regenerate with the command above."
    assert "gh repo: Skretzo/shortest-path" in lines
    assert f"ledger: {result.ledger_path}" in lines
    assert "previous snapshot: none, this run is the baseline" in lines
    assert (
        "refs updated: "
        + ", ".join(f"refs/pr-inventory/{n}" for n in (812, 836, 937, 941, 942, 954, 960))
        in lines
    )
    assert not list(target.parent.glob("*.tmp"))


def test_header_without_md_names_the_exact_command(run_inventory: RunInventory) -> None:
    result = run_inventory()
    line = next(ln for ln in result.out.splitlines() if ln.startswith("Command: "))
    words = shlex.split(line.removeprefix("Command: "))
    assert words[:2] == ["python3", "scripts/pr_inventory.py"]
    assert words[-2:] == ["--release-tag", "v1.0.3"]
    assert "--no-tokens" in words


def _read_json(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def test_json_sidecar_schema(
    run_inventory: RunInventory, stacked_history: StackedHistory, tmp_path: Path
) -> None:
    h = stacked_history
    target = tmp_path / "out" / "inventory.json"
    table = {
        h.sha["M2"]: (1000, 2),
        h.sha["M3"]: (1250, 3),
        h.sha["S3"]: (300, 4),
        h.sha["OLD"]: (250, 3),
    }
    result = _run_with_counter(run_inventory, FixedCounter(table), "--json", str(target))
    assert result.code == 0, result.err
    data = _read_json(target)
    assert list(data) == SIDECAR_KEYS
    assert data["schema_version"] == 1
    datetime.strptime(data["generated"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert data["command"].startswith("python3 scripts/pr_inventory.py ")
    assert data["gh_repo"] == "Skretzo/shortest-path"
    assert data["master"] == {"ref": "upstream/master", "sha": h.sha["M3"]}
    assert data["min_number"] == 812
    assert [e["number"] for e in data["prs"]] == [812, 836, 937, 941, 942, 954, 960]
    entry = next(e for e in data["prs"] if e["number"] == 812)
    for key in (
        "number",
        "title",
        "disposition",
        "work_plan",
        "head_repo",
        "head_branch",
        "head_oid",
        "fork_base",
        "fork_anchor",
        "github_mergeable",
        "merge_state",
        "probe",
        "own",
        "filtered",
        "merges",
        "maintainer_can_modify",
        "additions",
        "deletions",
        "changed_files",
        "tokens_as_submitted",
        "tokens_note",
        "flags",
    ):
        assert key in entry, key
    assert entry["head_oid"] == h.sha["S3"]
    assert entry["github_mergeable"] == "CONFLICTING"
    assert entry["fork_base"] == h.sha["OLD"]
    assert entry["fork_anchor"] == "old-line"
    assert entry["disposition"] == "include"
    assert entry["head_repo"] == "contributor-c/shortest-path"
    assert entry["maintainer_can_modify"] is True
    assert set(entry["probe"]) == {"clean", "paths"}
    assert [c["subject"] for c in entry["own"]] == ["Add stacked feature", "Extend stacked feature"]
    assert [c["subject"] for c in entry["filtered"]] == ["Port settings (#816)"]
    assert entry["tokens_as_submitted"] == 50
    assert entry["tokens_note"] is None
    skipped = next(e for e in data["prs"] if e["number"] == 954)
    assert skipped["tokens_as_submitted"] is None
    assert skipped["tokens_note"].startswith("FAILED (")
    assert data["gone"] == [
        {"number": 900, "state": "MERGED", "merge_commit": "c" * 40, "disposition": "include"}
    ]
    release = data["release"]
    assert release["tag"] == "v1.0.3"
    assert release["tag_commit"] == h.sha["M2"]
    assert release["master_commit"] == h.sha["M3"]
    assert release["ahead"] == 1
    assert release["tag_is_ancestor"] is True
    assert (release["tokens_tag"], release["files_tag"]) == (1000, 2)
    assert (release["tokens_master"], release["files_master"]) == (1250, 3)
    assert release["tokens_note"] is None
    assert release["since_tag"] == [
        {
            "sha": h.sha["M3"],
            "author": "Test Author",
            "subject": "Add rope data (#900)",
            "pr": 900,
            "ledger": "include",
            "gone": "GONE: MERGED (" + "c" * 9 + ")",
        }
    ]
    assert release["changed_files"] == ["src/main/resources/data.tsv"]
    assert isinstance(data["warnings"], list)


def test_json_sidecar_marks_skipped_tokens(run_inventory: RunInventory, tmp_path: Path) -> None:
    target = tmp_path / "inventory.json"
    result = run_inventory("--json", str(target))
    assert result.code == 0, result.err
    data = _read_json(target)
    assert data["release"]["tokens_tag"] is None
    assert data["release"]["tokens_note"] == "SKIPPED (--no-tokens)"
    assert all(e["tokens_as_submitted"] is None for e in data["prs"])


def _move_pr_head(h: StackedHistory, prs: list[dict[str, Any]], number: int, branch: str) -> str:
    """Add a new commit on `branch`, pushed as the head of PR `number`."""
    h.repo.checkout(branch)
    sha = h.repo.commit(
        "Move the head", {"src/main/java/x/Moved.java": "package x;\nclass Moved {}\n"}
    )
    h.repo.push(h.upstream_url, f"refs/heads/{branch}:refs/pull/{number}/head")
    for pr in prs:
        if pr["number"] == number:
            pr["headRefOid"] = sha
    return sha


def test_json_sidecar_round_trips_through_prev(
    run_inventory: RunInventory, stacked_history: StackedHistory, tmp_path: Path
) -> None:
    h = stacked_history
    prs = make_upstream_prs(h)
    sidecar = tmp_path / "first.json"
    first = run_inventory("--json", str(sidecar), prs=prs)
    assert first.code == 0, first.err
    unchanged = run_inventory("--prev", str(sidecar), prs=prs)
    assert unchanged.code == 0, unchanged.err
    assert "CHANGED" not in unchanged.out
    new_head = _move_pr_head(h, prs, 812, "stacked")
    second = run_inventory("--prev", str(sidecar), prs=prs)
    assert second.code == 0, second.err
    rows = table_rows(second.out)
    assert "CHANGED: head" in rows[812]["Flags"].split("; ")
    assert "CHANGED: mergeable" not in rows[812]["Flags"].split("; ")
    assert rows[812]["Head SHA"] == new_head
    assert not any("CHANGED" in r["Flags"] for n, r in rows.items() if n != 812)
    generated = _read_json(sidecar)["generated"]
    assert f"previous snapshot: {sidecar} (generated {generated})" in second.out


def test_existing_json_read_as_previous_when_prev_absent(
    run_inventory: RunInventory, stacked_history: StackedHistory, tmp_path: Path
) -> None:
    h = stacked_history
    prs = make_upstream_prs(h)
    target = tmp_path / "state" / "inventory.json"
    first = run_inventory("--json", str(target), prs=prs)
    assert first.code == 0, first.err
    assert "previous snapshot: none, this run is the baseline" in first.out
    generated = _read_json(target)["generated"]
    _move_pr_head(h, prs, 812, "stacked")
    second = run_inventory("--json", str(target), prs=prs)
    assert second.code == 0, second.err
    assert f"previous snapshot: {target} (generated {generated})" in second.out
    assert "CHANGED: head" in table_rows(second.out)[812]["Flags"].split("; ")
    # The file was read before it was overwritten with the new snapshot.
    heads = {e["number"]: e["head_oid"] for e in _read_json(target)["prs"]}
    assert heads[812] == next(p["headRefOid"] for p in prs if p["number"] == 812)
    # An explicit --prev wins over the existing --json file.
    other = tmp_path / "other.json"
    other.write_text(
        json.dumps({"schema_version": 1, "generated": "2026-01-01T00:00:00Z", "prs": []}),
        encoding="utf-8",
    )
    third = run_inventory("--json", str(target), "--prev", str(other), prs=prs)
    assert f"previous snapshot: {other} (generated 2026-01-01T00:00:00Z)" in third.out


@pytest.mark.parametrize("failure", ["list", "late"])
def test_failed_run_writes_no_snapshot(
    run_inventory: RunInventory, tmp_path: Path, failure: str
) -> None:
    md = tmp_path / "keep.md"
    js = tmp_path / "keep.json"
    prev = _write_prev(tmp_path, [])
    md.write_bytes(b"old markdown\n")
    js.write_bytes(b"old json\n")
    fresh_md = tmp_path / "fresh" / "new.md"
    fresh_js = tmp_path / "fresh" / "new.json"
    args = ["--prev", str(prev)]
    list_result: Exception | None = None
    view: Callable[[int, list[str]], dict[str, Any]] | None = None
    if failure == "list":
        list_result = pc.UnusableInput("gh pr list failed (exit 1): boom")
    else:

        def still_open(number: int, args: list[str]) -> dict[str, Any]:
            if "mergedAt" in args[args.index("--json") + 1]:
                return {"number": number, "state": "OPEN", "mergedAt": None, "mergeCommit": None}
            return _default_view(number, args)

        view = still_open
    for md_path, js_path in ((md, js), (fresh_md, fresh_js)):
        result = run_inventory(
            "--md", str(md_path), "--json", str(js_path), *args, list_result=list_result, view=view
        )
        assert result.code == 2
        assert result.out == ""
    assert md.read_bytes() == b"old markdown\n"
    assert js.read_bytes() == b"old json\n"
    assert not fresh_md.parent.exists()


def test_output_path_may_not_overwrite_an_input(
    run_inventory: RunInventory, tmp_path: Path
) -> None:
    ledger = tmp_path / "own-ledger.md"
    ledger.write_text(ledger_text(), encoding="utf-8")
    before = ledger.read_bytes()
    result = run_inventory("--ledger", str(ledger), "--md", str(ledger), ledger=False)
    assert result.code == 2
    assert "--ledger" in result.err
    assert result.out == ""
    assert ledger.read_bytes() == before
    same = tmp_path / "both.out"
    result = run_inventory("--md", str(same), "--json", str(same))
    assert result.code == 2
    assert not same.exists()


def test_unwritable_snapshot_path_aborts(run_inventory: RunInventory, tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    result = run_inventory("--md", str(blocker / "sub" / "snapshot.md"))
    assert result.code == 2
    assert result.out == ""
    assert "cannot write snapshot" in result.err


def test_written_files_follow_the_umask(tmp_path: Path) -> None:
    first, second = tmp_path / "out" / "a.md", tmp_path / "out" / "b.json"
    old = os.umask(0o022)
    try:
        pi.write_files([(first, "# report\n"), (second, "{}\n")])
    finally:
        os.umask(old)
    assert first.read_text(encoding="utf-8") == "# report\n"
    for path in (first, second):
        assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert not list(first.parent.glob("*.tmp"))


def test_inventory_files_are_clean() -> None:
    hits = pc.lint_paths(
        [ROOT / "scripts" / "pr_inventory.py", ROOT / "tests" / "test_pr_inventory.py"]
    )
    assert hits == [], hits
