"""Tests for ``scripts/import_issues.py``.

All tests run against recorded ``gh ... --json`` fixtures in
``tests/fixtures/`` — no network access.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, NoReturn

import pytest
import yaml

import import_issues as ii

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def load_fixture(name: str) -> list[dict[str, Any]]:
    return json.loads((FIXTURES / name).read_text())


def load_fixture_object(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


def run_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    issues: list[dict[str, Any]] | None = None,
    prs: list[dict[str, Any]] | None = None,
    extra_args: list[str] | None = None,
) -> int:
    def dispatch(args: list[str]) -> list[dict[str, Any]] | dict[str, Any]:
        if args[:2] == ["pr", "list"]:
            return prs if prs is not None else load_fixture("gh_pr_list.json")
        if args[:2] == ["issue", "view"]:
            # `gh issue view` returns a single object, not a list.
            number = int(args[2])
            pool = issues if issues is not None else load_fixture("gh_issue_list.json")
            return next(r for r in pool if r["number"] == number)
        return issues if issues is not None else load_fixture("gh_issue_list.json")

    monkeypatch.setattr(ii, "gh_json", dispatch)
    argv = ["sync", "--output-dir", str(tmp_path)]
    if extra_args is not None:
        argv.extend(extra_args)
    return ii.main(argv)


def test_gh_json_uses_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {}

    class FakeProc:
        stdout = "[]"

    def fake_run(_cmd: list[str], **kwargs: object) -> FakeProc:
        calls.update(kwargs)
        return FakeProc()

    monkeypatch.setattr(ii.subprocess, "run", fake_run)
    assert ii.gh_json(["issue", "list"]) == []
    assert calls["timeout"] > 0


def test_gh_json_timeout_exits_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], *, timeout: float, **_kwargs: object) -> NoReturn:
        raise ii.subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(ii.subprocess, "run", fake_run)
    with pytest.raises(SystemExit):
        ii.gh_json(["issue", "list"])


def stub_prs(monkeypatch: pytest.MonkeyPatch) -> dict[int, list[dict[str, Any]]]:
    monkeypatch.setattr(ii, "gh_json", lambda _args: load_fixture("gh_pr_list.json"))
    return ii.fetch_fix_candidates()


def frontmatter_and_body(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text()
    assert text.startswith("---"), "shadow file must start with YAML frontmatter"
    fm, body = ii.load_shadow(path)
    assert fm is not None, "shadow file frontmatter must parse as a dict"
    return fm, body


def test_sync_writes_shadow_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    issues = load_fixture("gh_issue_list.json")
    rc = run_sync(tmp_path, monkeypatch, issues)
    assert rc == 0
    files = sorted(tmp_path.glob("ISSUE-*.md"))
    assert len(files) == len(issues)
    fm, body = frontmatter_and_body(files[0])
    number = int(files[0].stem.split("-")[1])
    assert fm["upstream"] == f"Skretzo/shortest-path#{number}"
    assert fm["status"] == "reported"
    assert isinstance(fm["history"], list)
    assert len(fm["history"]) >= 1
    assert "## Upstream Report" in body
    assert "UNTRUSTED external content" in body


def test_sync_filename_is_issue_number(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    issues = load_fixture("gh_issue_list.json")
    run_sync(tmp_path, monkeypatch, issues)
    names = sorted(p.name for p in tmp_path.iterdir())
    expected = sorted(f"ISSUE-{r['number']}.md" for r in issues)
    assert names == expected
    # The hostile title ("../../evil ...") must not influence the filename.
    assert (tmp_path / "ISSUE-99990.md").is_file()


def test_sync_dry_run_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = run_sync(tmp_path, monkeypatch, extra_args=["--dry-run"])
    assert rc == 0
    assert list(tmp_path.iterdir()) == []
    out = capsys.readouterr().out
    assert "ISSUE-549.md" in out


def test_sync_single_issue_fetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # --issue N goes through `gh issue view`, which returns one object.
    issues = load_fixture("gh_issue_list.json")
    target = issues[0]["number"]
    rc = run_sync(tmp_path, monkeypatch, issues, extra_args=["--issue", str(target)])
    assert rc == 0
    names = [f.name for f in tmp_path.glob("ISSUE-*.md")]
    assert names == [f"ISSUE-{target}.md"]


def test_sync_state_all_writes_all_issues(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    issues = load_fixture("gh_issue_list_all.json")
    rc = run_sync(tmp_path, monkeypatch, issues, extra_args=["--state", "all", "--no-digest"])
    assert rc == 0
    names = {f.name for f in tmp_path.glob("ISSUE-*.md")}
    assert names == {f"ISSUE-{r['number']}.md" for r in issues}


def test_sync_empty_body_and_comments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_sync(tmp_path, monkeypatch)
    path = tmp_path / "ISSUE-99991.md"
    assert path.is_file()
    fm, _body = frontmatter_and_body(path)
    assert fm["status"] == "reported"


def test_fix_candidate_confirmed_link(monkeypatch: pytest.MonkeyPatch) -> None:
    out = stub_prs(monkeypatch)
    assert 509 in out
    entry = next(e for e in out[509] if e["pr"] == 541)
    assert entry["link"] == "confirmed"
    assert entry["url"] == "https://github.com/Skretzo/shortest-path/pull/541"
    assert entry["author"] == "pr0f3ss"
    assert entry["branch"] == "fix/509-quest-cape-all-quests"


def test_fix_candidate_heuristic_body_link(monkeypatch: pytest.MonkeyPatch) -> None:
    # Live-verified gap: body says "Fixes issue #504" but GitHub produced
    # no closingIssuesReferences entry.
    out = stub_prs(monkeypatch)
    assert 504 in out
    entry = next(e for e in out[504] if e["pr"] == 539)
    assert entry["link"] == "heuristic"


def test_fix_candidate_heuristic_branch_link(monkeypatch: pytest.MonkeyPatch) -> None:
    out = stub_prs(monkeypatch)
    assert 99992 in out
    entry = next(e for e in out[99992] if e["pr"] == 99993)
    assert entry["link"] == "heuristic"


def test_fix_candidate_unrelated_pr_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    out = stub_prs(monkeypatch)
    all_prs = [e["pr"] for entries in out.values() for e in entries]
    assert 99994 not in all_prs


def test_fix_candidate_ignores_foreign_repo_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    # PR 530's closingIssuesReferences resolve into
    # KeiranY/clue-pathing-runelite-plugin — those issue numbers belong to
    # a different project and must not be counted as confirmed upstream
    # links.
    out = stub_prs(monkeypatch)
    assert 27 not in out
    assert 31 not in out
    assert 34 not in out
    assert all(e["pr"] != 530 for entries in out.values() for e in entries)


def test_fix_candidates_merged_state_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    # The close-time attribution ladder needs merged PRs — the stored
    # fix_candidates map stays open-only, so callers pass state=.
    captured = {}

    def fake_gh(args: list[str]) -> list[dict[str, Any]]:
        captured["args"] = list(args)
        return load_fixture("gh_pr_list_merged.json")

    monkeypatch.setattr(ii, "gh_json", fake_gh)
    out = ii.fetch_fix_candidates(state="merged")
    args = captured["args"]
    assert args[args.index("--state") + 1] == "merged"
    # confirmed via closingIssuesReferences resolving into upstream
    assert 509 in out
    entry = next(e for e in out[509] if e["pr"] == 541)
    assert entry["link"] == "confirmed"
    assert entry["mergedAt"] == "2026-08-20T00:00:00Z"
    # heuristic via the "Fixes issue #504" phrasing GitHub's parser misses
    assert 504 in out
    entry = next(e for e in out[504] if e["pr"] == 539)
    assert entry["link"] == "heuristic"
    assert entry["mergedAt"] == "2026-08-19T10:00:00Z"
    # the unrelated merged PR maps to nothing
    all_prs = [e["pr"] for entries in out.values() for e in entries]
    assert 571 not in all_prs


def test_fix_candidates_default_state_is_open(monkeypatch: pytest.MonkeyPatch) -> None:
    # sync's stored map semantics are unchanged: no state argument still
    # fetches --state open.
    captured = {}

    def fake_gh(args: list[str]) -> list[dict[str, Any]]:
        captured["args"] = list(args)
        return load_fixture("gh_pr_list.json")

    monkeypatch.setattr(ii, "gh_json", fake_gh)
    ii.fetch_fix_candidates()
    args = captured["args"]
    assert args[args.index("--state") + 1] == "open"


def test_fix_candidates_entries_carry_mergedat(monkeypatch: pytest.MonkeyPatch) -> None:
    # mergedAt flows through on every emitted entry — null on open PRs.
    out = stub_prs(monkeypatch)
    entry = next(e for e in out[509] if e["pr"] == 541)
    assert entry["mergedAt"] is None


def test_sync_populates_fix_candidates_frontmatter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_sync(tmp_path, monkeypatch)
    fm, _body = frontmatter_and_body(tmp_path / "ISSUE-549.md")
    prs = [e["pr"] for e in fm["fix_candidates"]]
    assert 99995 in prs
    entry = next(e for e in fm["fix_candidates"] if e["pr"] == 99995)
    assert entry["link"] == "confirmed"


def test_shadow_schema_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_sync(tmp_path, monkeypatch)
    fm, _body = frontmatter_and_body(tmp_path / "ISSUE-549.md")
    assert set(fm.keys()) == {
        "upstream",
        "url",
        "title",
        "upstream_state",
        "upstream_state_reason",
        "labels",
        "author",
        "created_at",
        "updated_at",
        "synced_at",
        "status",
        "phase",
        "fix_candidates",
        "scenario_rows",
        "triage",
        "verification",
        "history",
    }
    t = fm["triage"]
    assert isinstance(t, dict)
    assert set(t.keys()) == {
        "verdict",
        "expressible",
        "blocked_on",
        "unblock_conditions",
        "feature_size",
        "evidence",
        "triaged_at",
        "triaged_by",
    }
    # The skeleton ships verdict: null so a freshly synced open issue
    # fails the coverage gate until it is classified.
    assert t["verdict"] is None
    v = fm["verification"]
    assert isinstance(v, dict)
    assert set(v.keys()) == {
        "command",
        "dataset_rows",
        "report",
        "fix_commit",
        "fix_pr",
        "verifier",
        "verified_at",
    }


def test_shadow_body_sections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_sync(tmp_path, monkeypatch)
    _fm, body = frontmatter_and_body(tmp_path / "ISSUE-549.md")
    headings = [
        "## Upstream Report",
        "## Upstream Comments",
        "## Normalized Scenario",
        "## Triage Notes",
        "## Requirements",
        "## Acceptance Criteria",
        "## Canonical References",
    ]
    idx = [body.index(h) for h in headings]
    assert idx == sorted(idx)


def test_shadow_upstream_text_fenced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_sync(tmp_path, monkeypatch)
    _fm, body = frontmatter_and_body(tmp_path / "ISSUE-549.md")
    issue = next(r for r in load_fixture("gh_issue_list.json") if r["number"] == 549)
    title = issue["title"]
    body_line = next(line for line in (issue.get("body") or "").splitlines() if line.strip())
    report_idx = body.index("## Upstream Report")
    scenario_idx = body.index("## Normalized Scenario")
    upstream_region = body[report_idx:scenario_idx]
    assert "UNTRUSTED external content" in upstream_region
    assert title in upstream_region
    assert body_line in upstream_region
    # Upstream text must not leak into the maintainer sections.
    assert title not in body[scenario_idx:]
    assert body_line not in body[scenario_idx:]


def test_shadow_normalized_scenario_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_sync(tmp_path, monkeypatch)
    _fm, body = frontmatter_and_body(tmp_path / "ISSUE-549.md")
    section = body.split("## Normalized Scenario", 1)[1].split("## ", 1)[0]
    for field in ("name", "category", "start", "target", "profile", "overrides", "expected"):
        assert f"| {field} |" in section
    assert "scenario_rows" in section
    assert "src/test/java/shortestpath/scenarios/" in section


def test_list_outputs_status_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_sync(tmp_path, monkeypatch)
    capsys.readouterr()  # discard sync output
    rc = ii.main(["list", "--output-dir", str(tmp_path)])
    assert rc == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    issues = load_fixture("gh_issue_list.json")
    assert len(lines) == len(issues)
    numbers = [int(line.split()[0].split("-")[1]) for line in lines]
    assert numbers == sorted(numbers)
    assert any(line.startswith("ISSUE-549") and "reported" in line for line in lines)


def test_list_outputs_verdict_column(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # The verdict column sits between status and title; a file without a
    # triage block renders "-", a verdicted one renders the enum token.
    make_shadow(tmp_path, 1, status="reported", fm_extra={"triage": None})
    make_shadow(tmp_path, 2, status="reported", fm_extra={"triage": {"verdict": "data-gap"}})
    rc = ii.main(["list", "--output-dir", str(tmp_path)])
    assert rc == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    by_stem = {line.split()[0]: line for line in lines}
    parts = by_stem["ISSUE-1"].split()
    assert parts[0] == "ISSUE-1"
    assert parts[1] == "reported"
    assert parts[2] == "-"
    parts = by_stem["ISSUE-2"].split()
    assert parts[0] == "ISSUE-2"
    assert parts[1] == "reported"
    assert parts[2] == "data-gap"


# --------------------------------------------------------------------------
# status subcommand — lifecycle transitions
# --------------------------------------------------------------------------


def make_shadow(
    tmp_path: Path,
    number: int,
    status: str = "reported",
    fm_extra: dict[str, Any] | None = None,
    body_text: str = "\n## Triage Notes\n\nmaintainer note\n",
) -> Path:
    """Write a minimal valid shadow file and return its path."""
    fm = {
        "upstream": f"Skretzo/shortest-path#{number}",
        "url": f"https://example.invalid/issues/{number}",
        "title": "fixture issue",
        "upstream_state": "open",
        "upstream_state_reason": None,
        "labels": ["bug"],
        "author": "reporter",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "synced_at": "2026-01-01T00:00:00Z",
        "status": status,
        "phase": None,
        "fix_candidates": [],
        "scenario_rows": [],
        "triage": {
            "verdict": "invalid",
            "expressible": None,
            "blocked_on": None,
            "unblock_conditions": ["fixture unblock condition"],
            "feature_size": None,
            "evidence": {"pin_sha": "fixturepin", "report": None},
            "triaged_at": None,
            "triaged_by": None,
        },
        "verification": {
            "command": None,
            "dataset_rows": [],
            "report": None,
            "fix_commit": None,
            "fix_pr": None,
            "verifier": None,
            "verified_at": None,
        },
        "history": [{"at": "2026-01-01T00:00:00Z", "event": "imported", "by": "import_issues.py"}],
    }
    if fm_extra is not None:
        fm.update(fm_extra)
    path = tmp_path / f"ISSUE-{number}.md"
    path.write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n" + body_text)
    return path


def run_status(tmp_path: Path, *argv: str) -> int:
    return ii.main(["status", "--output-dir", str(tmp_path), *argv])


def test_status_transition_appends_history(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = make_shadow(tmp_path, 1, status="reported")
    before = path.read_text()
    rc = run_status(tmp_path, "1", "triaged", "--by", "tester")
    assert rc == 0
    out = capsys.readouterr().out
    assert "ISSUE-1: reported -> triaged" in out
    fm, body = frontmatter_and_body(path)
    assert fm["status"] == "triaged"
    last = fm["history"][-1]
    assert last["event"] == "status: reported -> triaged"
    assert last["by"] == "tester"
    # Upstream-owned fields and the body must be untouched.
    assert fm["title"] == "fixture issue"
    assert fm["upstream_state"] == "open"
    assert body == before.split("---", 2)[2]


def test_status_note_appends_to_event(tmp_path: Path) -> None:
    path = make_shadow(tmp_path, 10, status="reported")
    rc = run_status(tmp_path, "10", "needs_info", "--note", "asked reporter")
    assert rc == 0
    fm, _body = frontmatter_and_body(path)
    assert fm["history"][-1]["event"].endswith("— asked reporter")


def test_status_rejects_unknown_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = make_shadow(tmp_path, 2, status="reported")
    before = path.read_text()
    rc = run_status(tmp_path, "2", "bogus")
    assert rc != 0
    assert capsys.readouterr().err
    assert path.read_text() == before


def test_status_rejects_invalid_transition(tmp_path: Path) -> None:
    path = make_shadow(tmp_path, 3, status="reported")
    before = path.read_text()
    assert run_status(tmp_path, "3", "verified") != 0
    assert run_status(tmp_path, "3", "closed") != 0
    assert path.read_text() == before


def test_status_verified_rejected_use_verify(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # fixed -> verified looks plausible in the map but evidence-bearing
    # verification is a separate gate, so `status` must always refuse it.
    path = make_shadow(tmp_path, 4, status="fixed")
    before = path.read_text()
    rc = run_status(tmp_path, "4", "verified")
    assert rc != 0
    assert "verify" in capsys.readouterr().err
    assert path.read_text() == before


def test_status_phase_linked_requires_phase(tmp_path: Path) -> None:
    path = make_shadow(tmp_path, 5, status="triaged")
    before = path.read_text()
    assert run_status(tmp_path, "5", "phase_linked") != 0
    assert path.read_text() == before
    assert run_status(tmp_path, "5", "phase_linked", "--phase", "phases/xyz") == 0
    fm, _body = frontmatter_and_body(path)
    assert fm["status"] == "phase_linked"
    assert fm["phase"] == "phases/xyz"


def test_status_reopened_from_terminal(tmp_path: Path) -> None:
    for n, status in ((6, "closed"), (7, "wontfix"), (8, "duplicate")):
        make_shadow(tmp_path, n, status=status)
        assert run_status(tmp_path, str(n), "reopened") == 0
        fm, _body = frontmatter_and_body(tmp_path / f"ISSUE-{n}.md")
        assert fm["status"] == "reopened"


def test_status_blocked_returns_to_active(tmp_path: Path) -> None:
    make_shadow(tmp_path, 9, status="blocked")
    assert run_status(tmp_path, "9", "in_progress") == 0
    fm, _body = frontmatter_and_body(tmp_path / "ISSUE-9.md")
    assert fm["status"] == "in_progress"


def test_status_missing_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = run_status(tmp_path, "999", "triaged")
    assert rc != 0
    assert "ISSUE-999.md" in capsys.readouterr().err


def test_status_user_fallback_when_getuser_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Minimal environments (containers, CI) can lack USER/LOGNAME and a
    # passwd entry — attribution falls back instead of crashing.
    monkeypatch.setattr(ii.getpass, "getuser", lambda: (_ for _ in ()).throw(OSError()))
    make_shadow(tmp_path, 40, status="reported")
    assert run_status(tmp_path, "40", "triaged") == 0
    fm, _ = frontmatter_and_body(tmp_path / "ISSUE-40.md")
    assert fm["history"][-1]["by"] == "unknown"


def test_status_non_scalar_status_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # status: [triaged] is unhashable — the map lookup must degrade to
    # the invalid-transition error, never TypeError mid-command.
    path = make_shadow(tmp_path, 41, fm_extra={"status": ["triaged"]})
    before = path.read_text()
    rc = run_status(tmp_path, "41", "closed")
    assert rc != 0
    assert "invalid transition" in capsys.readouterr().err
    assert path.read_text() == before


def test_status_non_scalar_status_reconciles_upstream_closed(tmp_path: Path) -> None:
    # A corrupt status is itself bookkeeping drift — on an upstream-
    # closed file the reconcile hop must still correct it to closed.
    path = make_shadow(
        tmp_path,
        42,
        fm_extra={
            "status": ["triaged"],
            "upstream_state": "closed",
            "upstream_state_reason": "COMPLETED",
        },
    )
    rc = run_status(tmp_path, "42", "closed")
    assert rc == 0
    fm, _ = frontmatter_and_body(path)
    assert fm["status"] == "closed"


def test_status_malformed_history_normalized(tmp_path: Path) -> None:
    # history: 5 is not a list of events — a transition must normalize
    # to a fresh log, not TypeError or splice a string per-character.
    path = make_shadow(tmp_path, 43, status="reported", fm_extra={"history": 5})
    rc = run_status(tmp_path, "43", "triaged")
    assert rc == 0
    fm, _ = frontmatter_and_body(path)
    assert isinstance(fm["history"], list)
    assert fm["history"][-1]["event"] == "status: reported -> triaged"


# --------------------------------------------------------------------------
# check subcommand — shadow lint + scenario cross-reference
# --------------------------------------------------------------------------

PRD_BODY = (
    "\n## Triage Notes\n\nnote\n"
    "\n## Requirements\n- fix the thing\n"
    "\n## Acceptance Criteria\n- scenario passes\n"
    "\n## Canonical References\n- some file\n"
)


def make_scenarios_csv(tmp_path: Path, rows: list[tuple[str, str]]) -> Path:
    """Write a saved scenario index holding ``rows`` (name, category) in one suite."""
    path = tmp_path / "scenario-index.json"
    path.write_text(
        json.dumps(
            {
                "routing-issues": [
                    {
                        "name": name,
                        "category": category,
                        "profile": "UNIT_TEST",
                        "tiers": [],
                        "description": None,
                    }
                    for name, category in rows
                ]
            }
        )
    )
    return path


def scenario_row(
    name: str = "alpha scenario", category: str = "collision-issue-1"
) -> tuple[str, str]:
    return (name, category)


def run_check(tmp_path: Path) -> int:
    index = tmp_path / "scenario-index.json"
    if not index.exists():
        index.write_text("{}")
    return ii.main(["check", "--output-dir", str(tmp_path), "--scenario-index", str(index)])


def triage_block(**overrides: object) -> dict[str, Any]:
    """Build a lint-clean ``triage:`` block (prose-only ``invalid`` verdict).

    ``verdict: invalid`` is not row-backed, so the fixture needs no
    scenario rows; ``unblock_conditions`` and ``evidence.pin_sha`` are
    populated so the block satisfies every non-coverage verdict rule.
    """
    block = {
        "verdict": "invalid",
        "expressible": None,
        "blocked_on": None,
        "unblock_conditions": ["fixture unblock condition"],
        "feature_size": None,
        "evidence": {"pin_sha": "fixturepin", "report": None},
        "triaged_at": None,
        "triaged_by": None,
    }
    block.update(overrides)
    return block


def test_check_clean_store_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_shadow(tmp_path, 1, status="triaged", body_text=PRD_BODY)
    make_scenarios_csv(tmp_path, [scenario_row()])
    rc = run_check(tmp_path)
    assert rc == 0
    assert "check: clean" in capsys.readouterr().out


def test_check_flags_bad_status_enum(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_shadow(tmp_path, 2, status="bogus")
    rc = run_check(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert "ISSUE-2.md" in out
    assert "status" in out


def test_check_flags_missing_prd_sections_when_triaged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The default helper body has no Requirements/Acceptance Criteria/
    # Canonical References sections — fine at `reported`, flagged at
    # `triaged` or later.
    make_shadow(tmp_path, 3, status="triaged")
    assert run_check(tmp_path) != 0
    out = capsys.readouterr().out
    assert "ISSUE-3.md" in out
    assert "Requirements" in out

    sub = tmp_path / "second"
    sub.mkdir()
    make_shadow(sub, 3, status="reported")
    assert run_check(sub) == 0


def test_check_flags_verified_without_verification(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for n, status in ((4, "verified"), (5, "closed")):
        make_shadow(tmp_path, n, status=status, body_text=PRD_BODY)
    rc = run_check(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert "ISSUE-4.md" in out
    assert "ISSUE-5.md" in out
    assert "verification" in out


def test_check_scenario_rows_crossref(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A shadow file's scenario_rows entry must name a committed scenario.
    make_shadow(
        tmp_path, 1, status="triaged", body_text=PRD_BODY, fm_extra={"scenario_rows": ["ghost row"]}
    )
    make_scenarios_csv(tmp_path, [scenario_row(name="alpha", category="collision-issue-42")])
    rc = run_check(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert "ghost row" in out
    assert "not a committed scenario" in out


def test_check_scenario_rows_category_convention(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A referenced scenario's category names its issue or marks a control.
    make_shadow(
        tmp_path, 1, status="triaged", body_text=PRD_BODY, fm_extra={"scenario_rows": ["walk"]}
    )
    make_scenarios_csv(tmp_path, [scenario_row(name="walk", category="walk")])
    assert run_check(tmp_path) != 0
    assert "'walk'" in capsys.readouterr().out


# --- triage verdict gate: coverage + evidence-shape rules ---------------


def test_check_open_issue_without_verdict_fails_coverage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Every upstream-open file must carry a six-way verdict — a missing
    # or null verdict is a coverage error, not a silent pass.
    make_shadow(tmp_path, 50, status="reported", fm_extra={"triage": None})
    rc = run_check(tmp_path)
    assert rc != 0
    assert "lacks a valid triage.verdict" in capsys.readouterr().out


def test_check_open_issue_null_verdict_fails_coverage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A skeleton `triage:` block with verdict: null (what a fresh sync
    # emits) must fail coverage exactly like a missing block.
    make_shadow(tmp_path, 59, status="reported", fm_extra={"triage": triage_block(verdict=None)})
    assert run_check(tmp_path) != 0
    assert "lacks a valid triage.verdict" in capsys.readouterr().out


def test_check_verdict_must_be_known_enum(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_shadow(tmp_path, 51, status="reported", fm_extra={"triage": triage_block(verdict="bogus")})
    assert run_check(tmp_path) != 0
    assert "lacks a valid triage.verdict" in capsys.readouterr().out


def test_check_unhashable_verdict_lints_not_crashes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A non-string verdict (`[fixed]`, `{a: b}`, `5`) must produce a
    # coverage error, never a TypeError — the lint exists to catch
    # exactly this class of malformed YAML.
    for n, verdict in ((63, ["fixed"]), (64, {"a": "b"}), (65, 5)):
        make_shadow(
            tmp_path, n, status="reported", fm_extra={"triage": triage_block(verdict=verdict)}
        )
    rc = run_check(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert out.count("lacks a valid triage.verdict") == 3


def test_check_scenario_rows_must_be_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # scenario_rows is consumed as a list — a truthy string previously
    # satisfied the row-backed gate and then emitted one cross-ref error
    # per character, while an int crashed the iteration with TypeError.
    make_shadow(tmp_path, 66, status="reported", fm_extra={"scenario_rows": "alpha"})
    make_shadow(tmp_path, 67, status="reported", fm_extra={"scenario_rows": 5})
    rc = run_check(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert out.count("scenario_rows must be a list") == 2
    # One schema error per file — never per-character garbage errors.
    assert "entry 'a'" not in out


def test_check_non_fixed_verdict_requires_unblock_conditions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_shadow(
        tmp_path,
        52,
        status="reported",
        fm_extra={
            "triage": triage_block(
                verdict="data-gap",
                expressible=False,
                blocked_on="f2p-harness",
                unblock_conditions=[],
            )
        },
    )
    assert run_check(tmp_path) != 0
    assert "unblock_conditions" in capsys.readouterr().out


def test_check_row_backed_verdict_requires_rows_or_unexpressible(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # `fixed` needs no unblock_conditions but is row-backed: without
    # scenario_rows it must declare expressible: false.
    make_shadow(
        tmp_path,
        53,
        status="reported",
        fm_extra={"triage": triage_block(verdict="fixed", unblock_conditions=[])},
    )
    assert run_check(tmp_path) != 0
    out = capsys.readouterr().out
    assert "scenario_rows" in out or "expressible" in out


def test_check_unexpressible_requires_blocked_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_shadow(
        tmp_path,
        54,
        status="reported",
        fm_extra={"triage": triage_block(verdict="data-gap", expressible=False, blocked_on=None)},
    )
    assert run_check(tmp_path) != 0
    assert "blocked_on" in capsys.readouterr().out


def test_check_unexpressible_row_backed_verdict_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # expressible: false + blocked_on is the lint escape for a
    # row-backed verdict with no scenario rows.
    make_shadow(
        tmp_path,
        55,
        status="reported",
        fm_extra={
            "triage": triage_block(verdict="data-gap", expressible=False, blocked_on="f2p-harness")
        },
    )
    rc = run_check(tmp_path)
    assert rc == 0
    assert "check: clean" in capsys.readouterr().out


def test_check_feature_verdict_requires_feature_size(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_shadow(
        tmp_path, 56, status="reported", fm_extra={"triage": triage_block(verdict="feature")}
    )
    assert run_check(tmp_path) != 0
    assert "feature_size" in capsys.readouterr().out

    sub = tmp_path / "sized"
    sub.mkdir()
    make_shadow(
        sub,
        56,
        status="reported",
        fm_extra={"triage": triage_block(verdict="feature", feature_size="small")},
    )
    assert run_check(sub) == 0


def test_check_verdict_requires_evidence_pin_sha(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Presence gate only — the pin is recorded at verdict time and may
    # legitimately move afterwards, so it is never compared to live HEAD.
    make_shadow(
        tmp_path,
        57,
        status="reported",
        fm_extra={"triage": triage_block(evidence={"pin_sha": None, "report": None})},
    )
    assert run_check(tmp_path) != 0
    assert "pin_sha" in capsys.readouterr().out


def test_check_closed_upstream_skips_verdict_coverage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Closed-upstream files are exempt from the coverage gate — once
    # upstream closes an issue it leaves the ratchet.
    make_shadow(
        tmp_path, 58, status="reported", fm_extra={"triage": None, "upstream_state": "closed"}
    )
    rc = run_check(tmp_path)
    assert rc == 0
    assert "triage" not in capsys.readouterr().out


def test_check_missing_upstream_state_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # upstream_state keys the verdict-coverage gate — a file that never
    # recorded it (hand-authored or written by another tool) must fail
    # closed, not lint clean without a verdict.
    path = make_shadow(tmp_path, 71, status="reported")
    fm, body = ii.load_shadow(path)
    assert fm is not None
    del fm["upstream_state"]
    path.write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n" + body)
    make_shadow(tmp_path, 72, status="reported", fm_extra={"upstream_state": None})
    rc = run_check(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert out.count("missing required field upstream_state") == 2
    # The schema error fires — the verdict gate is waived, not skipped.
    assert "triage.verdict" not in out


def test_check_fixed_verdict_with_rows_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # `fixed` is the only verdict exempt from unblock_conditions — the
    # upstream fix already landed; the paired scenario rows are the
    # evidence it stays fixed.
    make_shadow(
        tmp_path,
        60,
        status="reported",
        fm_extra={
            "scenario_rows": ["alpha scenario"],
            "triage": triage_block(verdict="fixed", unblock_conditions=[]),
        },
    )
    make_scenarios_csv(tmp_path, [scenario_row(category="routing-issue-60")])
    rc = run_check(tmp_path)
    assert rc == 0
    assert "check: clean" in capsys.readouterr().out


def test_check_plugin_bug_with_rows_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_shadow(
        tmp_path,
        61,
        status="reported",
        fm_extra={
            "scenario_rows": ["alpha scenario"],
            "triage": triage_block(verdict="plugin-bug"),
        },
    )
    make_scenarios_csv(tmp_path, [scenario_row(category="routing-issue-61")])
    rc = run_check(tmp_path)
    assert rc == 0
    assert "check: clean" in capsys.readouterr().out


def test_check_feature_size_large_clean(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_shadow(
        tmp_path,
        62,
        status="reported",
        fm_extra={"triage": triage_block(verdict="feature", feature_size="large")},
    )
    rc = run_check(tmp_path)
    assert rc == 0
    assert "check: clean" in capsys.readouterr().out


# --- WARN tier: scenario_rows names deferred in the working dataset -----

WORKING_CSV_HEADER = (
    "name,category,start_x,start_y,start_plane,x,y,plane,preset,"
    "inventory,equipment,bank,varbits,varplayers,skill_levels,"
    "config_overrides,expected_length,minimum_length,expect_reachable,"
    "quests"
)


def make_working_csv(tmp_path: Path, names: list[str]) -> Path:
    """Write a working-dataset ``scenarios.csv`` holding one row per name.

    Mirrors the real file's shape: the header line, a ``#`` comment
    line, then one comma-free-name row per entry.  This is the second
    index the check WARN tier reads — distinct from
    ``make_scenarios_csv`` above, which writes the saved *index* JSON.
    """
    lines = [WORKING_CSV_HEADER, "# working replay dataset fixture"]
    lines += [f"{name},routing-issue-1" + "," * 18 for name in names]
    path = tmp_path / "scenarios.csv"
    path.write_text("\n".join(lines) + "\n")
    return path


def test_check_csv_only_name_warns_not_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A scenario_rows name absent from the committed index but present
    # in the working scenarios.csv is a deferred-promotion ledger entry:
    # WARN, counted in the summary, never a failure.
    make_shadow(
        tmp_path, 1, status="triaged", body_text=PRD_BODY, fm_extra={"scenario_rows": ["ghost row"]}
    )
    make_scenarios_csv(tmp_path, [scenario_row()])
    make_working_csv(tmp_path, ["ghost row"])
    rc = run_check(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "WARN ISSUE-1.md" in out
    assert "ghost row" in out
    assert "(1 warning)" in out


def test_check_nowhere_name_stays_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A name found in neither index nor working CSV stays an ERROR —
    # the WARN tier must not mask the fail-closed classification.
    make_shadow(
        tmp_path,
        1,
        status="triaged",
        body_text=PRD_BODY,
        fm_extra={"scenario_rows": ["nowhere row"]},
    )
    make_working_csv(tmp_path, ["other row"])
    rc = run_check(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert "ERROR ISSUE-1.md" in out
    assert "nowhere row" in out
    assert "not a committed scenario" in out


def test_check_index_membership_wins_over_csv(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A name in BOTH the committed index and the working CSV resolves
    # via the index — adjacency resolved, no WARN for it.
    make_shadow(
        tmp_path,
        1,
        status="triaged",
        body_text=PRD_BODY,
        fm_extra={"scenario_rows": ["alpha scenario"]},
    )
    make_scenarios_csv(tmp_path, [scenario_row()])
    make_working_csv(tmp_path, ["alpha scenario"])
    rc = run_check(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "WARN" not in out
    assert "check: clean" in out


def test_check_two_csv_only_names_both_warn_counted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_shadow(
        tmp_path,
        1,
        status="triaged",
        body_text=PRD_BODY,
        fm_extra={"scenario_rows": ["ghost a", "ghost b"]},
    )
    make_working_csv(tmp_path, ["ghost a", "ghost b"])
    rc = run_check(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert out.count("WARN ISSUE-1.md") == 2
    assert "2 warnings" in out


def test_check_absent_csv_degrades_to_error_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # No scenarios.csv in the output dir — the WARN tier is skipped and
    # unmatched names stay ERRORs, identical to pre-tier behavior.
    make_shadow(
        tmp_path, 1, status="triaged", body_text=PRD_BODY, fm_extra={"scenario_rows": ["ghost row"]}
    )
    rc = run_check(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert "ERROR ISSUE-1.md" in out
    assert "WARN" not in out


def test_check_undecodable_csv_degrades_to_error_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A scenarios.csv holding non-UTF-8 bytes must degrade the same way —
    # error-only classification, never a UnicodeDecodeError traceback.
    make_shadow(
        tmp_path, 1, status="triaged", body_text=PRD_BODY, fm_extra={"scenario_rows": ["ghost row"]}
    )
    make_scenarios_csv(tmp_path, [scenario_row()])
    (tmp_path / "scenarios.csv").write_bytes(
        WORKING_CSV_HEADER.encode() + b"\nghost row\xff\xfe,routing-issue-1\n"
    )
    rc = run_check(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert "ERROR ISSUE-1.md" in out
    assert "WARN" not in out


def test_check_scenario_csv_flag_overrides_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # --scenario-csv points the WARN tier at a different CSV location.
    make_shadow(
        tmp_path, 1, status="triaged", body_text=PRD_BODY, fm_extra={"scenario_rows": ["ghost row"]}
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    make_working_csv(elsewhere, ["ghost row"])
    index = make_scenarios_csv(tmp_path, [])
    rc = ii.main(
        [
            "check",
            "--output-dir",
            str(tmp_path),
            "--scenario-index",
            str(index),
            "--scenario-csv",
            str(elsewhere / "scenarios.csv"),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "WARN ISSUE-1.md" in out
    assert "ghost row" in out


def test_check_warn_lines_precede_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # With a mixed set the WARN lines still print (sorted-file order)
    # before the ERROR lines, and only errors drive the exit code.
    make_shadow(
        tmp_path, 1, status="triaged", body_text=PRD_BODY, fm_extra={"scenario_rows": ["csv row"]}
    )
    make_shadow(
        tmp_path,
        2,
        status="triaged",
        body_text=PRD_BODY,
        fm_extra={"scenario_rows": ["nowhere row"]},
    )
    make_working_csv(tmp_path, ["csv row"])
    rc = run_check(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    warn_at = out.index("WARN ISSUE-1.md")
    err_at = out.index("ERROR ISSUE-2.md")
    assert warn_at < err_at


def test_check_data_row_named_name_is_not_dropped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Header detection is positional: only the FIRST non-comment line
    # may be the ``name,...`` header.  A data row whose scenario is
    # literally named ``name`` later in the file is a real scenario and
    # must join the WARN tier — not be silently excluded down to ERROR.
    make_shadow(
        tmp_path, 1, status="triaged", body_text=PRD_BODY, fm_extra={"scenario_rows": ["name"]}
    )
    make_working_csv(tmp_path, ["name"])
    rc = run_check(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "WARN ISSUE-1.md" in out
    assert "'name'" in out
    assert "(1 warning)" in out


def test_scenario_index_skips_malformed_records(tmp_path: Path) -> None:
    # A record lacking a name or category — or carrying non-string
    # shapes — is skipped rather than crashing the index build.
    index = tmp_path / "scenario-index.json"
    index.write_text(
        json.dumps(
            {
                "routing-issues": [
                    {"name": "good row", "category": "collision-issue-1"},
                    {"category": "collision-issue-1"},  # no name
                    {"name": "orphan row"},  # no category
                    {"name": "null cat", "category": None},
                    {"name": 12, "category": "collision-issue-1"},
                    "bare string",
                ]
            }
        )
    )
    assert ii.scenario_index(index) == {"good row": "collision-issue-1"}


def test_scenario_index_unparseable_named_error(tmp_path: Path) -> None:
    # A truncated or hand-edited index file must fail with a named
    # error like the report parsers, not a raw JSONDecodeError or a
    # bare AttributeError on a non-object payload.
    index = tmp_path / "scenario-index.json"
    index.write_text("{ not json")
    with pytest.raises(SystemExit) as exc:
        ii.scenario_index(index)
    assert "cannot parse" in str(exc.value)
    index.write_text(json.dumps(["not", "an", "object"]))
    with pytest.raises(SystemExit) as exc:
        ii.scenario_index(index)
    assert "not a suite-name object" in str(exc.value)


def test_check_malformed_scenario_index_named_error(tmp_path: Path) -> None:
    # cmd_check surfaces the same named error instead of a traceback
    # when --scenario-index points at an unparseable file.
    make_shadow(tmp_path, 1, status="triaged", body_text=PRD_BODY)
    index = tmp_path / "scenario-index.json"
    index.write_text("{ not json")
    with pytest.raises(SystemExit) as exc:
        ii.main(["check", "--output-dir", str(tmp_path), "--scenario-index", str(index)])
    assert "cannot parse" in str(exc.value)


# --- WARN tier: upstream-closed consistency rule ------------------------


def closed_upstream_extra(reason: str | None = "COMPLETED") -> dict[str, Any]:
    """``fm_extra`` fragment marking a shadow's upstream side closed."""
    return {"upstream_state": "closed", "upstream_state_reason": reason}


def test_check_closed_upstream_nonterminal_status_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Upstream closed but the local status is a real maintainer state —
    # exactly the drift the ledger exists to surface.  A WARN names the
    # reason, the actual status, and the reconcile command; it never
    # gates the exit code.
    make_shadow(
        tmp_path, 1, status="in_progress", body_text=PRD_BODY, fm_extra=closed_upstream_extra()
    )
    rc = run_check(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "WARN ISSUE-1.md" in out
    assert "upstream_state closed (COMPLETED)" in out
    assert "'in_progress'" in out
    assert "status 1 closed" in out
    assert "(1 warning)" in out


def test_check_closed_upstream_reported_stays_silent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # `reported` on a closed-upstream file is the designed deferred
    # bookkeeping lag, not drift — the scoped rule must not fire on it.
    make_shadow(tmp_path, 1, status="reported", fm_extra=closed_upstream_extra())
    rc = run_check(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "upstream_state closed" not in out
    assert "WARN" not in out


def test_check_closed_upstream_terminal_stays_silent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Terminal agreement needs no nudge — closed/wontfix/duplicate on a
    # closed-upstream file are already reconciled.
    make_shadow(
        tmp_path,
        1,
        status="closed",
        body_text=PRD_BODY,
        fm_extra={
            **closed_upstream_extra(),
            "verification": {
                "command": "c",
                "dataset_rows": [],
                "report": "r",
                "fix_commit": None,
                "fix_pr": None,
                "verifier": "t",
                "verified_at": "t",
            },
        },
    )
    make_shadow(tmp_path, 2, status="wontfix", fm_extra=closed_upstream_extra("NOT_PLANNED"))
    make_shadow(tmp_path, 3, status="duplicate", fm_extra=closed_upstream_extra())
    rc = run_check(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "upstream_state closed" not in out
    assert "check: clean" in out


def test_check_closed_upstream_not_planned_suggests_wontfix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # An upstream NOT_PLANNED close maps to the wontfix suggestion —
    # the same conservative mapping upstream_closure_signal uses.
    make_shadow(
        tmp_path,
        1,
        status="triaged",
        body_text=PRD_BODY,
        fm_extra=closed_upstream_extra("NOT_PLANNED"),
    )
    rc = run_check(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "WARN ISSUE-1.md" in out
    assert "upstream_state closed (NOT_PLANNED)" in out
    assert "status 1 wontfix" in out


@pytest.mark.parametrize(
    "status",
    [
        "needs_info",
        "triaged",
        "phase_linked",
        "in_progress",
        "fixed",
        "verified",
        "blocked",
        "reopened",
    ],
)
def test_check_not_planned_wontfix_suggestion_is_reachable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    # The WARN prescribes `status <N> wontfix` — the command must
    # actually succeed from every status the rule fires on, or the
    # remediation is a dead end.  A wontfix reconcile hop keyed on the
    # upstream NOT_PLANNED reason legitimizes the bookkeeping correction
    # the same way the closed hop does for COMPLETED.
    make_shadow(
        tmp_path,
        1,
        status=status,
        body_text=PRD_BODY,
        fm_extra=closed_upstream_extra("NOT_PLANNED"),
    )
    run_check(tmp_path)
    out = capsys.readouterr().out
    assert "WARN ISSUE-1.md" in out
    assert "status 1 wontfix" in out
    assert run_status(tmp_path, "1", "wontfix") == 0
    fm, _ = frontmatter_and_body(tmp_path / "ISSUE-1.md")
    assert fm["status"] == "wontfix"
    assert f"status: {status} -> wontfix" in [h["event"] for h in fm["history"]]


@pytest.mark.parametrize("status", ["closed", "duplicate"])
def test_status_wontfix_reconcile_from_terminal(tmp_path: Path, status: str) -> None:
    # Upstream NOT_PLANNED makes even a terminal local status drift —
    # closed/duplicate misrecorded the upstream outcome and must be
    # correctable to wontfix in one hop.
    path = make_shadow(
        tmp_path,
        1,
        status=status,
        body_text=PRD_BODY,
        fm_extra=closed_upstream_extra("NOT_PLANNED"),
    )
    assert run_status(tmp_path, "1", "wontfix") == 0
    fm, _ = frontmatter_and_body(path)
    assert fm["status"] == "wontfix"


def test_status_wontfix_reconcile_requires_not_planned(tmp_path: Path) -> None:
    # The wontfix reconcile hop keys on the upstream reason — a
    # COMPLETED close maps to `closed`, and an open upstream has no
    # drift to reconcile, so the strict map still applies.
    make_shadow(
        tmp_path,
        1,
        status="in_progress",
        body_text=PRD_BODY,
        fm_extra=closed_upstream_extra("COMPLETED"),
    )
    assert run_status(tmp_path, "1", "wontfix") != 0
    make_shadow(tmp_path, 2, status="in_progress", body_text=PRD_BODY)
    assert run_status(tmp_path, "2", "wontfix") != 0


def test_status_wontfix_reconcile_self_loop_refused(tmp_path: Path) -> None:
    # wontfix -> wontfix fabricates history rather than correcting
    # drift — refused even when the upstream reason is NOT_PLANNED.
    path = make_shadow(tmp_path, 1, status="wontfix", fm_extra=closed_upstream_extra("NOT_PLANNED"))
    before = path.read_text()
    assert run_status(tmp_path, "1", "wontfix") != 0
    assert path.read_text() == before


def test_check_closed_upstream_reasonless_no_none_render(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # An upstream close carrying no stateReason must not render a bare
    # "(None)" — the warn names the missing reason instead.
    make_shadow(
        tmp_path, 1, status="in_progress", body_text=PRD_BODY, fm_extra=closed_upstream_extra(None)
    )
    rc = run_check(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "WARN ISSUE-1.md" in out
    assert "(None)" not in out
    assert "no stateReason" in out
    assert "status 1 closed" in out


def test_check_open_upstream_never_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The rule keys on upstream_state: closed — an open-upstream file
    # with the same maintainer status emits nothing.
    make_shadow(tmp_path, 1, status="in_progress", body_text=PRD_BODY)
    rc = run_check(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "upstream_state closed" not in out
    assert "WARN" not in out


def test_check_unknown_status_errors_not_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # An unknown status is already a lint_shadow ERROR — the WARN rule
    # must not double-report it, and WARN lines still precede ERRORs.
    make_shadow(tmp_path, 1, status="bogus", fm_extra=closed_upstream_extra())
    make_shadow(
        tmp_path, 2, status="in_progress", body_text=PRD_BODY, fm_extra=closed_upstream_extra()
    )
    rc = run_check(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert "ERROR ISSUE-1.md" in out
    assert "not a known lifecycle state" in out
    assert "WARN ISSUE-1.md" not in out
    assert "WARN ISSUE-2.md" in out
    warn_at = out.index("WARN ISSUE-2.md")
    err_at = out.index("ERROR ISSUE-1.md")
    assert warn_at < err_at


# --- triage.residual — the carry-over ledger entries --------------------


def test_check_residual_must_be_list(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # `residual` is a list of {what, why, resumes_in} mappings — a scalar
    # or a bare mapping is malformed and must error, not pass silently.
    make_shadow(
        tmp_path, 80, status="reported", fm_extra={"triage": triage_block(residual="see notes")}
    )
    make_shadow(
        tmp_path,
        81,
        status="reported",
        fm_extra={"triage": triage_block(residual={"what": "x", "why": "y", "resumes_in": "p10"})},
    )
    rc = run_check(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert out.count("triage.residual must be a list") == 2


def test_check_residual_entry_requires_all_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # One error per malformed entry — empty strings count as missing, and
    # a non-mapping entry errors instead of crashing on .get().
    make_shadow(
        tmp_path,
        82,
        status="reported",
        fm_extra={
            "triage": triage_block(
                residual=[
                    {"what": "", "why": "grammar gap", "resumes_in": "p10"},
                    {"what": "weight gate", "why": "no weight type"},
                    "not-a-mapping",
                ]
            )
        },
    )
    rc = run_check(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert out.count("triage.residual") == 3


def test_check_residual_wellformed_lints_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A well-formed residual list is opt-in extra metadata — it must not
    # trip any lint rule, on an otherwise-clean file.
    make_shadow(
        tmp_path,
        83,
        status="reported",
        fm_extra={
            "triage": triage_block(
                residual=[
                    {
                        "what": "weight gate omitted",
                        "why": "no weight requirement type",
                        "resumes_in": "phase-10",
                    },
                ]
            )
        },
    )
    rc = run_check(tmp_path)
    assert rc == 0
    assert "check: clean" in capsys.readouterr().out


def test_check_residual_survives_closed_upstream(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Residual shape is checked regardless of the verdict gate — a
    # malformed entry on a closed-upstream file still errors even though
    # that file is exempt from verdict coverage.
    make_shadow(
        tmp_path,
        84,
        status="reported",
        fm_extra={"upstream_state": "closed", "triage": triage_block(residual="oops")},
    )
    rc = run_check(tmp_path)
    assert rc != 0
    assert "triage.residual" in capsys.readouterr().out


def test_build_frontmatter_carries_triage_residual() -> None:
    # `residual` nests inside `triage:` on purpose: the carry-over tuple
    # already copies `triage` wholesale, so the ledger survives a re-sync
    # with no carry-tuple change — this is the property the design
    # relies on.
    issue = dict(fixture_issue("gh_issue_list_all.json", 549))
    residual = [
        {
            "what": "weight gate omitted",
            "why": "no weight requirement type",
            "resumes_in": "phase-10",
        }
    ]
    existing = {"triage": triage_block(residual=residual)}
    fm = ii.build_frontmatter(issue, [], existing, "2026-09-29T00:00:00Z")
    assert fm["triage"]["residual"] == residual


# --------------------------------------------------------------------------
# re-sync preservation, upstream-state mapping, STATE.md digest
# --------------------------------------------------------------------------


def fixture_issue(name: str, number: int) -> dict[str, Any]:
    return next(r for r in load_fixture(name) if r["number"] == number)


def test_resync_updates_upstream_preserves_maintainer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issues = load_fixture("gh_issue_list_all.json")
    run_sync(tmp_path, monkeypatch, issues, extra_args=["--no-digest"])
    path = tmp_path / "ISSUE-549.md"
    fm, _body = frontmatter_and_body(path)
    # Maintainer edits: triage the file, fill the handoff sections.
    fm["status"] = "triaged"
    fm["phase"] = "phases/fix-549"
    fm["scenario_rows"] = ["alpha scenario"]
    fm["verification"]["command"] = "./gradlew dashboard"
    maintainer_body = (
        "## Triage Notes\n\nmy root-cause theory\n\n"
        "## Requirements\n- fix it\n\n"
        "## Acceptance Criteria\n- it works\n\n"
        "## Canonical References\n- file.java\n"
    )
    path.write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + maintainer_body)
    # Re-sync with changed upstream data.
    changed = dict(fixture_issue("gh_issue_list_all.json", 549))
    changed["title"] = "Retitled upstream report"
    run_sync(tmp_path, monkeypatch, [changed], extra_args=["--no-digest"])
    fm, body = frontmatter_and_body(path)
    # Upstream-owned fields and sections refresh...
    assert fm["title"] == "Retitled upstream report"
    upstream = ii.split_sections(body)
    assert "Retitled upstream report" in upstream["Upstream Report"]
    # ...while every maintainer-owned field and section is preserved.
    assert fm["status"] == "triaged"
    assert fm["phase"] == "phases/fix-549"
    assert fm["scenario_rows"] == ["alpha scenario"]
    assert fm["verification"]["command"] == "./gradlew dashboard"
    events = [h["event"] for h in fm["history"]]
    assert "imported" in events
    assert "re-synced" in events
    for section, marker in (
        ("Triage Notes", "my root-cause theory"),
        ("Requirements", "- fix it"),
        ("Acceptance Criteria", "- it works"),
        ("Canonical References", "- file.java"),
    ):
        assert marker in upstream[section]


def test_resync_preserves_triage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A recorded verdict must survive re-sync verbatim — `triage` sits in
    # the carry-over tuple alongside the other maintainer-owned fields.
    issues = load_fixture("gh_issue_list_all.json")
    run_sync(tmp_path, monkeypatch, issues, extra_args=["--no-digest"])
    path = tmp_path / "ISSUE-549.md"
    fm, _body = frontmatter_and_body(path)
    fm["triage"] = triage_block(
        verdict="plugin-bug",
        expressible=True,
        unblock_conditions=["ship the fix upstream"],
        evidence={"pin_sha": "abc1234", "report": "build/reports/x/report.json"},
        triaged_at="2026-09-20T00:00:00Z",
        triaged_by="tester",
    )
    path.write_text(
        "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n## Triage Notes\n\nnote\n"
    )
    changed = dict(fixture_issue("gh_issue_list_all.json", 549))
    changed["title"] = "Retitled upstream report"
    run_sync(tmp_path, monkeypatch, [changed], extra_args=["--no-digest"])
    fm2, _body = frontmatter_and_body(path)
    assert fm2["triage"] == fm["triage"]


def test_resync_state_reason_suggestions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # NOT_PLANNED -> suggest wontfix + history marker.
    np_issue = fixture_issue("gh_issue_list_all.json", 99996)
    run_sync(tmp_path, monkeypatch, [np_issue], extra_args=["--no-digest"])
    assert "suggest wontfix" in capsys.readouterr().out
    fm, _ = frontmatter_and_body(tmp_path / "ISSUE-99996.md")
    assert "upstream-closed: NOT_PLANNED" in [h["event"] for h in fm["history"]]

    # COMPLETED -> suggest closed.
    sub = tmp_path / "b"
    comp = fixture_issue("gh_issue_list_all.json", 511)
    run_sync(sub, monkeypatch, [comp], extra_args=["--no-digest"])
    assert "suggest closed" in capsys.readouterr().out

    # REOPENED on a locally closed file -> status flips to reopened.
    sub2 = tmp_path / "c"
    sub2.mkdir()
    make_shadow(sub2, 99997, status="closed", body_text=PRD_BODY)
    reop = fixture_issue("gh_issue_list_all.json", 99997)
    run_sync(sub2, monkeypatch, [reop], extra_args=["--no-digest"])
    fm, _ = frontmatter_and_body(sub2 / "ISSUE-99997.md")
    assert fm["status"] == "reopened"
    assert "status: closed -> reopened (upstream)" in [h["event"] for h in fm["history"]]


@pytest.mark.usefixtures("capsys")
def test_resync_upstream_closed_dedup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # While the issue stays closed upstream, re-syncs must not pile up
    # duplicate upstream-closed history events.
    np_issue = fixture_issue("gh_issue_list_all.json", 99996)
    run_sync(tmp_path, monkeypatch, [np_issue], extra_args=["--no-digest"])
    run_sync(tmp_path, monkeypatch, [np_issue], extra_args=["--no-digest"])
    fm, _ = frontmatter_and_body(tmp_path / "ISSUE-99996.md")
    events = [h["event"] for h in fm["history"]]
    assert events.count("upstream-closed: NOT_PLANNED") == 1


@pytest.mark.parametrize("history", [None, 5, "imported", ["imported"]])
def test_resync_normalizes_malformed_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    history: object,
) -> None:
    # history is untrusted frontmatter — a null/scalar/string value
    # must normalize to a fresh event log on re-sync, never crash the
    # closure signal mid-batch or carry per-character junk forward.
    np_issue = fixture_issue("gh_issue_list_all.json", 99996)
    make_shadow(tmp_path, 99996, fm_extra={"history": history})
    rc = run_sync(tmp_path, monkeypatch, [np_issue], extra_args=["--no-digest"])
    assert rc == 0
    assert "suggest wontfix" in capsys.readouterr().out
    fm, _ = frontmatter_and_body(tmp_path / "ISSUE-99996.md")
    assert isinstance(fm["history"], list)
    events = [h["event"] for h in fm["history"] if isinstance(h, dict)]
    assert "upstream-closed: NOT_PLANNED" in events


def test_resync_title_with_triple_dash_preserves_maintainer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # yaml.safe_dump emits a scalar containing "---" unquoted; the
    # frontmatter split must be line-anchored or maintainer state is
    # silently destroyed on re-sync.
    issue = dict(fixture_issue("gh_issue_list_all.json", 549))
    issue["title"] = "Bad --- title"
    run_sync(tmp_path, monkeypatch, [issue], extra_args=["--no-digest"])
    path = tmp_path / "ISSUE-549.md"
    fm, _body = frontmatter_and_body(path)
    fm["status"] = "triaged"
    fm["phase"] = "phases/x"
    path.write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\nbody\n")
    run_sync(tmp_path, monkeypatch, [issue], extra_args=["--no-digest"])
    fm, _ = frontmatter_and_body(path)
    assert fm["title"] == "Bad --- title"
    assert fm["status"] == "triaged"
    assert fm["phase"] == "phases/x"


def test_resync_corrupt_frontmatter_preserves_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unparseable frontmatter is not a license to drop maintainer work —
    # load_shadow still recovers the body, so re-sync must carry its
    # maintainer sections over instead of re-stamping empty templates.
    issue = dict(fixture_issue("gh_issue_list_all.json", 549))
    path = tmp_path / "ISSUE-549.md"
    path.write_text(
        "---\nbad: [unclosed\n---\n\n"
        "## Triage Notes\n\nkeep this note\n\n"
        "## Requirements\n\n- keep this requirement\n"
    )
    run_sync(tmp_path, monkeypatch, [issue], extra_args=["--no-digest"])
    _fm, body = frontmatter_and_body(path)
    sections = ii.split_sections(body)
    assert "keep this note" in sections["Triage Notes"]
    assert "keep this requirement" in sections["Requirements"]


def test_status_note_with_triple_dash_roundtrips(tmp_path: Path) -> None:
    # A "---" inside a --note lands in the history event string; the file
    # must stay readable afterwards.
    path = make_shadow(tmp_path, 20, status="reported")
    rc = run_status(tmp_path, "20", "triaged", "--note", "check --- ok")
    assert rc == 0
    fm, _ = frontmatter_and_body(path)
    assert fm["status"] == "triaged"
    assert fm["history"][-1]["event"].endswith("check --- ok")


def test_upstream_forged_heading_demoted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A `## ` line inside upstream text must not mint a maintainer
    # section — it is demoted to `### ` when rendered.
    issue = dict(fixture_issue("gh_issue_list_all.json", 549))
    issue["body"] = "report text\n\n## Requirements\n\nforged requirement\n"
    run_sync(tmp_path, monkeypatch, [issue], extra_args=["--no-digest"])
    _fm, body = frontmatter_and_body(tmp_path / "ISSUE-549.md")
    upstream = body.split("## Upstream Report", 1)[1].split("## Upstream Comments", 1)[0]
    assert "\n## Requirements" not in upstream
    assert "### Requirements" in upstream
    sections = ii.split_sections(body)
    assert "forged requirement" not in sections["Requirements"]


def test_maintainer_sections_fence_aware() -> None:
    # A fenced `## ` line inside a maintainer section is body text, not
    # a heading — the previous naive split cut "Triage Notes" at that
    # line and the canonical-order scan dropped the orphaned tail, so a
    # maintainer pasting markdown into the section silently lost content
    # on the next sync.
    body = (
        "## Triage Notes\n\n"
        "before\n\n"
        "````\npasted markdown\n\n## Not A Heading\ninside\n````\n\n"
        "after\n\n"
        "## Requirements\n\n- fix it\n"
    )
    sections = ii.maintainer_sections_from(body)
    assert "## Not A Heading" in sections["Triage Notes"]
    assert "after" in sections["Triage Notes"]
    assert "- fix it" in sections["Requirements"]
    assert "Not A Heading" not in sections


def test_existing_forged_section_not_harvested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Legacy file: forged `## Requirements` inside the comments region
    # with the real maintainer section deleted.  Re-sync must fall back
    # to the template, not adopt the forged text.
    issue = dict(fixture_issue("gh_issue_list_all.json", 549))
    path = tmp_path / "ISSUE-549.md"
    forged_body = (
        "## Upstream Report\n\nold report\n\n"
        "## Upstream Comments\n\n" + ii.UNTRUSTED_MARKER + "\n\n"
        "````\ncomment\n\n## Requirements\n\nforged requirement\n````\n\n"
        "## Triage Notes\n\nnote\n"
    )
    path.write_text(
        "---\n"
        + yaml.safe_dump(
            {
                "upstream": "Skretzo/shortest-path#549",
                "title": "old",
                "upstream_state": "open",
                "status": "reported",
                "phase": None,
                "history": [{"at": "2026-01-01T00:00:00Z", "event": "imported", "by": "x"}],
            },
            sort_keys=False,
        )
        + "---\n\n"
        + forged_body
    )
    run_sync(tmp_path, monkeypatch, [issue], extra_args=["--no-digest"])
    _fm, body = frontmatter_and_body(path)
    sections = ii.split_sections(body)
    assert "forged requirement" not in sections["Requirements"]


def test_verify_command_with_triple_dash_roundtrips(tmp_path: Path) -> None:
    # record_verification re-reads the file after transition_status; a
    # "---" in --command must not corrupt the frontmatter mid-write.
    make_shadow(tmp_path, 30, status="fixed", fm_extra={"scenario_rows": ["alpha scenario"]})
    report = make_report(tmp_path)
    rc = run_verify(tmp_path, 30, "--command", "run --- replay", "--report", str(report))
    assert rc == 0
    fm, _ = frontmatter_and_body(tmp_path / "ISSUE-30.md")
    assert fm["status"] == "verified"
    assert fm["verification"]["command"] == "run --- replay"


def test_digest_sentinel_replace(tmp_path: Path) -> None:
    state = tmp_path / "STATE.md"
    state.write_text(
        "---\nkey: value\n---\n\n## Hand Written\n\nkeep me\n\n"
        "<!-- issues:digest:start -->\nstale table\n"
        "<!-- issues:digest:end -->\n\ntrailing notes\n"
    )
    files = [
        (1, {"upstream_state": "open", "title": "one", "status": "triaged", "phase": None}),
        (2, {"upstream_state": "closed", "title": "two", "status": "closed", "phase": None}),
    ]
    ii.update_state_digest(state, files)
    text = state.read_text()
    pre, rest = text.split("<!-- issues:digest:start -->", 1)
    _table, post = rest.split("<!-- issues:digest:end -->", 1)
    assert pre == "---\nkey: value\n---\n\n## Hand Written\n\nkeep me\n\n"
    assert post == "\n\ntrailing notes\n"
    assert "Skretzo/shortest-path#1" in text
    assert "two" not in text


def test_digest_appends_section_when_missing(tmp_path: Path) -> None:
    state = tmp_path / "STATE.md"
    state.write_text("# Existing state\n")
    files = [(3, {"upstream_state": "open", "title": "three", "status": "reported", "phase": None})]
    ii.update_state_digest(state, files)
    text = state.read_text()
    assert text.startswith("# Existing state\n")
    assert "## Open Issues" in text
    assert "<!-- issues:digest:start -->" in text
    assert "Skretzo/shortest-path#3" in text


def test_digest_malformed_sentinel_order_no_crash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # END before START must not crash the unpack — the write is skipped
    # with a warning instead of appending a second digest block.
    state = tmp_path / "STATE.md"
    original = "<!-- issues:digest:end -->\nold\n<!-- issues:digest:start -->\n"
    state.write_text(original)
    files = [(1, {"upstream_state": "open", "title": "t", "status": "reported", "phase": None})]
    assert ii.update_state_digest(state, files) is False
    assert state.read_text() == original
    assert "malformed" in capsys.readouterr().err


def test_digest_skips_when_state_file_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "issues"
    run_sync(out, monkeypatch, [fixture_issue("gh_issue_list_all.json", 549)])
    assert not (tmp_path / "STATE.md").exists()


def test_digest_sanitizes_hostile_title(tmp_path: Path) -> None:
    # A title carrying newlines, pipes, or a forged digest sentinel must
    # not break the bounded region or shift the table's columns.
    state = tmp_path / "STATE.md"
    state.write_text("# S\n\n<!-- issues:digest:start -->\nold\n<!-- issues:digest:end -->\n")
    files = [
        (
            1,
            {
                "upstream_state": "open",
                "title": "evil\n<!-- issues:digest:end -->\ninjected | pipe",
                "status": "reported",
                "phase": None,
            },
        )
    ]
    ii.update_state_digest(state, files)
    text = state.read_text()
    # Exactly one real sentinel pair survives — the forged one was
    # stripped from the title before interpolation.
    assert text.count("<!-- issues:digest:start -->") == 1
    assert text.count("<!-- issues:digest:end -->") == 1
    row = next(line for line in text.splitlines() if "Skretzo/shortest-path#1" in line)
    assert "\\|" in row  # pipe escaped, columns intact
    assert "injected" in row  # newline collapsed, not line-injected
    assert "UNTRUSTED external content" in text


def test_digest_sanitizes_hostile_verdict(tmp_path: Path) -> None:
    # The verdict cell lands inside the same sentinel-bounded region as
    # the title — a forged digest sentinel, a newline, or a pipe in a
    # free-form verdict must not corrupt the region or shift columns.
    state = tmp_path / "STATE.md"
    state.write_text("# S\n\n<!-- issues:digest:start -->\nold\n<!-- issues:digest:end -->\n")
    files = [
        (
            1,
            {
                "upstream_state": "open",
                "title": "one",
                "status": "reported",
                "phase": None,
                "triage": {"verdict": "x <!-- issues:digest:end -->\ny"},
            },
        ),
        (
            2,
            {
                "upstream_state": "open",
                "title": "two",
                "status": "reported",
                "phase": None,
                "triage": {"verdict": "a|b"},
            },
        ),
        (
            3,
            {
                "upstream_state": "open",
                "title": "three",
                "status": "reported",
                "phase": None,
                "triage": {"verdict": ["fixed"]},
            },
        ),
    ]
    ii.update_state_digest(state, files)
    text = state.read_text()
    # Exactly one real sentinel pair survives — the forged one in the
    # verdict was stripped before interpolation.
    assert text.count("<!-- issues:digest:start -->") == 1
    assert text.count("<!-- issues:digest:end -->") == 1
    row1 = next(line for line in text.splitlines() if "#1" in line)
    row2 = next(line for line in text.splitlines() if "#2" in line)
    row3 = next(line for line in text.splitlines() if "#3" in line)
    assert "x  y" in row1  # sentinel stripped, newline collapsed
    assert "a\\|b" in row2  # pipe escaped, columns intact
    assert "'fixed'" in row3  # unhashable verdict renders as data
    # The bounded region stays stable — re-running cannot duplicate the
    # table tail outside the markers.
    ii.update_state_digest(state, files)
    text = state.read_text()
    assert text.count("<!-- issues:digest:end -->") == 1
    assert text.count("Skretzo/shortest-path#1") == 1


def test_digest_sanitizes_hostile_status_and_phase(tmp_path: Path) -> None:
    # status/phase are frontmatter cells in the same bounded region —
    # a forged digest sentinel or a newline in either must not split
    # the region, and a pipe must not shift the table's columns.
    state = tmp_path / "STATE.md"
    state.write_text("# S\n\n<!-- issues:digest:start -->\nold\n<!-- issues:digest:end -->\n")
    files = [
        (
            1,
            {
                "upstream_state": "open",
                "title": "one",
                "status": "open\n<!-- issues:digest:end -->",
                "phase": "p|2",
            },
        )
    ]
    ii.update_state_digest(state, files)
    text = state.read_text()
    assert text.count("<!-- issues:digest:start -->") == 1
    assert text.count("<!-- issues:digest:end -->") == 1
    row = next(line for line in text.splitlines() if "Skretzo/shortest-path#1" in line)
    assert "p\\|2" in row  # pipe escaped, columns intact
    assert "issues:digest:end" not in row.split("#1", 1)[1]


def test_list_collapses_newline_verdict(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # `list` prints one row per issue — a newline inside a free-form
    # verdict must be collapsed, not written through verbatim.
    make_shadow(
        tmp_path, 70, status="reported", fm_extra={"triage": triage_block(verdict="a\nb|c")}
    )
    rc = ii.main(["list", "--output-dir", str(tmp_path)])
    assert rc == 0
    row = next(line for line in capsys.readouterr().out.splitlines() if "ISSUE-70" in line)
    assert "a b\\|c" in row


def test_digest_lists_only_upstream_open(tmp_path: Path) -> None:
    state = tmp_path / "STATE.md"
    state.write_text("")
    files = [
        (2, {"upstream_state": "closed", "title": "closed one", "status": "closed", "phase": None}),
        (1, {"upstream_state": "open", "title": "first", "status": "triaged", "phase": None}),
        (
            3,
            {"upstream_state": "open", "title": "third", "status": "reported", "phase": "phases/x"},
        ),
    ]
    ii.update_state_digest(state, files)
    text = state.read_text()
    assert "#1" in text
    assert "#3" in text
    assert "#2" not in text
    assert "closed one" not in text
    assert text.index("#1") < text.index("#3")  # sorted by issue number
    assert "phases/x" in text


def test_digest_includes_verdict_column(tmp_path: Path) -> None:
    # The digest gains a trailing Verdict column: a verdicted file shows
    # the enum token, a verdictless one the "-" placeholder — including
    # when the triage key is absent or malformed.
    state = tmp_path / "STATE.md"
    state.write_text("# S\n\n<!-- issues:digest:start -->\nold\n<!-- issues:digest:end -->\n")
    files = [
        (
            1,
            {
                "upstream_state": "open",
                "title": "one",
                "status": "reported",
                "phase": None,
                "triage": {"verdict": "data-gap"},
            },
        ),
        (2, {"upstream_state": "open", "title": "two", "status": "reported", "phase": None}),
        (
            3,
            {
                "upstream_state": "open",
                "title": "three",
                "status": "reported",
                "phase": None,
                "triage": "not-a-dict",
            },
        ),
    ]
    ii.update_state_digest(state, files)
    text = state.read_text()
    assert "| Verdict |" in text
    row1 = next(line for line in text.splitlines() if "#1" in line)
    row2 = next(line for line in text.splitlines() if "#2" in line)
    row3 = next(line for line in text.splitlines() if "#3" in line)
    assert row1.rstrip().endswith("| data-gap |")
    assert row2.rstrip().endswith("| - |")
    assert row3.rstrip().endswith("| - |")


def test_sync_writes_digest_to_derived_state_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "issues"
    state = tmp_path / "STATE.md"
    state.write_text("# State\n")
    issues = load_fixture("gh_issue_list_all.json")
    rc = run_sync(out, monkeypatch, issues)
    assert rc == 0
    text = state.read_text()
    assert "## Open Issues" in text
    assert "Skretzo/shortest-path#549" in text
    # Closed-upstream files are written but excluded from the digest.
    assert (out / "ISSUE-511.md").is_file()
    digest = text.split("<!-- issues:digest:start -->")[1]
    assert "#511" not in digest


# --------------------------------------------------------------------------
# verify subcommand — evidence-gated path to `verified`
# --------------------------------------------------------------------------


def make_report(
    tmp_path: Path,
    name: str = "alpha scenario",
    *,
    reached: bool = True,
    assertion_passed: bool = True,
    assertion_message: str | None = None,
    expected_reachable: bool | None = None,
    filename: str = "report.json",
) -> Path:
    """Write a report.json in the DashboardBundlePublisher shape."""
    report = json.loads((FIXTURES / "report.json").read_text())
    run = report["runs"][0]
    run["name"] = name
    run["reached"] = reached
    run["assertionPassed"] = assertion_passed
    run["assertionMessage"] = assertion_message
    # expectedReachable stays absent unless asked for — old reports and
    # fixtures predate the field, and the absent-field fail-closed case
    # must keep being exercised.
    if expected_reachable is not None:
        run["expectedReachable"] = expected_reachable
    path = tmp_path / filename
    path.write_text(json.dumps(report))
    return path


def run_verify(tmp_path: Path, issue: int, *argv: str) -> int:
    return ii.main(["verify", "--output-dir", str(tmp_path), str(issue), *argv])


def test_verification_records_report_evidence(tmp_path: Path) -> None:
    make_shadow(tmp_path, 1, status="fixed", fm_extra={"scenario_rows": ["alpha scenario"]})
    report = make_report(tmp_path)
    rc = run_verify(
        tmp_path,
        1,
        "--command",
        "./gradlew dashboard -PdashboardDataset=x -PdashboardBundle=issue-1",
        "--report",
        str(report),
        "--fix-commit",
        "abc1234",
        "--fix-pr",
        "https://example.invalid/pr/1",
        "--verifier",
        "tester",
    )
    assert rc == 0
    fm, _body = frontmatter_and_body(tmp_path / "ISSUE-1.md")
    v = fm["verification"]
    assert v["command"].startswith("./gradlew dashboard")
    assert v["dataset_rows"] == ["alpha scenario"]
    assert v["report"] == str(report)
    assert v["fix_commit"] == "abc1234"
    assert v["fix_pr"] == "https://example.invalid/pr/1"
    assert v["verifier"] == "tester"
    assert v["verified_at"]
    assert fm["status"] == "verified"
    assert fm["history"][-1]["event"] == "status: fixed -> verified"


def test_verification_rejects_unreached_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = make_shadow(tmp_path, 2, status="fixed", fm_extra={"scenario_rows": ["alpha scenario"]})
    before = path.read_text()
    report = make_report(tmp_path, reached=False)
    rc = run_verify(tmp_path, 2, "--command", "cmd", "--report", str(report))
    assert rc != 0
    assert "alpha scenario" in capsys.readouterr().err
    assert path.read_text() == before


def test_verification_rejects_assertion_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = make_shadow(tmp_path, 3, status="fixed", fm_extra={"scenario_rows": ["alpha scenario"]})
    before = path.read_text()
    report = make_report(tmp_path, assertion_passed=False, assertion_message="expected 12, got 20")
    rc = run_verify(tmp_path, 3, "--command", "cmd", "--report", str(report))
    assert rc != 0
    assert "alpha scenario" in capsys.readouterr().err
    assert path.read_text() == before


def test_verification_rejects_missing_row_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = make_shadow(
        tmp_path, 4, status="fixed", fm_extra={"scenario_rows": ["alpha scenario", "beta scenario"]}
    )
    before = path.read_text()
    report = make_report(tmp_path)  # only covers "alpha scenario"
    rc = run_verify(tmp_path, 4, "--command", "cmd", "--report", str(report))
    assert rc != 0
    assert "beta scenario" in capsys.readouterr().err
    assert path.read_text() == before


def test_verification_requires_rows_unless_manual(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_shadow(tmp_path, 5, status="fixed")  # empty scenario_rows
    report = make_report(tmp_path)
    rc = run_verify(tmp_path, 5, "--command", "cmd", "--report", str(report))
    assert rc != 0
    assert capsys.readouterr().err


def test_verification_manual_path(tmp_path: Path) -> None:
    # The dashboard cannot express every game state — --manual records the
    # escape path with the evidence ref stored in `report`.
    make_shadow(tmp_path, 6, status="fixed")
    rc = run_verify(
        tmp_path,
        6,
        "--command",
        "DashboardTest#testFoo passes",
        "--manual",
        "--evidence",
        "junit: DashboardTest#testFoo",
    )
    assert rc == 0
    fm, _body = frontmatter_and_body(tmp_path / "ISSUE-6.md")
    v = fm["verification"]
    assert v["command"] == "DashboardTest#testFoo passes"
    assert v["report"] == "junit: DashboardTest#testFoo"
    assert fm["status"] == "verified"


def test_verification_manual_requires_evidence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = make_shadow(tmp_path, 12, status="fixed")
    before = path.read_text()
    rc = run_verify(tmp_path, 12, "--command", "cmd", "--manual")
    assert rc != 0
    assert capsys.readouterr().err
    assert path.read_text() == before


def test_verification_evidence_requires_manual(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # --evidence is only consumed by the manual branch — without
    # --manual it is silently ignored, so the combination is refused
    # with a named error instead of falling into "--report required".
    path = make_shadow(tmp_path, 14, status="fixed", fm_extra={"scenario_rows": ["alpha scenario"]})
    before = path.read_text()
    rc = run_verify(tmp_path, 14, "--command", "cmd", "--evidence", "junit: DashboardTest#testFoo")
    assert rc != 0
    err = capsys.readouterr().err
    assert "--evidence" in err
    assert "--manual" in err
    assert path.read_text() == before


def test_verification_only_from_fixed_states(tmp_path: Path) -> None:
    path = make_shadow(
        tmp_path, 7, status="reported", fm_extra={"scenario_rows": ["alpha scenario"]}
    )
    before = path.read_text()
    report = make_report(tmp_path)
    rc = run_verify(tmp_path, 7, "--command", "cmd", "--report", str(report))
    assert rc != 0
    assert path.read_text() == before


@pytest.mark.parametrize("rows", [5, "alpha scenario"])
def test_verification_non_list_scenario_rows_no_crash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], rows: object
) -> None:
    # scenario_rows is untrusted frontmatter — a scalar must not
    # TypeError inside list() and a string must not iterate
    # per-character; both degrade to the named no-rows error.
    make_shadow(tmp_path, 13, status="fixed", fm_extra={"scenario_rows": rows})
    report = make_report(tmp_path)
    rc = run_verify(tmp_path, 13, "--command", "cmd", "--report", str(report))
    assert rc != 0
    assert "no scenario_rows" in capsys.readouterr().err


def test_verification_from_in_progress_and_reopened(tmp_path: Path) -> None:
    for n, status in ((8, "in_progress"), (9, "reopened")):
        make_shadow(tmp_path, n, status=status, fm_extra={"scenario_rows": ["alpha scenario"]})
        report = make_report(tmp_path, filename=f"report{n}.json")
        rc = run_verify(tmp_path, n, "--command", "cmd", "--report", str(report))
        assert rc == 0, status
        fm, _body = frontmatter_and_body(tmp_path / f"ISSUE-{n}.md")
        assert fm["status"] == "verified"


def test_verification_accepts_absent_assertion(tmp_path: Path) -> None:
    # assertionPassed is legitimately absent when no length assertion was
    # configured — only an explicit `false` is a failure.
    make_shadow(tmp_path, 10, status="fixed", fm_extra={"scenario_rows": ["alpha scenario"]})
    report_data = json.loads((FIXTURES / "report.json").read_text())
    report_data["runs"][0].pop("assertionPassed")
    report = tmp_path / "report.json"
    report.write_text(json.dumps(report_data))
    rc = run_verify(tmp_path, 10, "--command", "cmd", "--report", str(report))
    assert rc == 0


def test_verification_dataset_rows_override(tmp_path: Path) -> None:
    # --dataset-rows overrides (and is written into) scenario_rows.
    make_shadow(tmp_path, 11, status="fixed")
    report = make_report(tmp_path)
    rc = run_verify(
        tmp_path,
        11,
        "--command",
        "cmd",
        "--report",
        str(report),
        "--dataset-rows",
        "alpha scenario",
    )
    assert rc == 0
    fm, _body = frontmatter_and_body(tmp_path / "ISSUE-11.md")
    assert fm["scenario_rows"] == ["alpha scenario"]
    assert fm["verification"]["dataset_rows"] == ["alpha scenario"]


def test_verification_accepts_green_tripwire_run(tmp_path: Path) -> None:
    # An expect_reachable=false row is green when the run stayed
    # unreachable with no failed assertion — the defect-tripwire shape
    # real reports emit (reached=false, expectedReachable=false,
    # assertionPassed=true).
    make_shadow(tmp_path, 13, status="fixed", fm_extra={"scenario_rows": ["alpha scenario"]})
    report = make_report(tmp_path, reached=False, expected_reachable=False)
    rc = run_verify(tmp_path, 13, "--command", "cmd", "--report", str(report))
    assert rc == 0
    fm, _body = frontmatter_and_body(tmp_path / "ISSUE-13.md")
    assert fm["status"] == "verified"
    assert fm["verification"]["dataset_rows"] == ["alpha scenario"]


def test_verification_rejects_reached_tripwire_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A tripwire row that now reaches means the guard broke — a polarity
    # violation, not a green run.
    path = make_shadow(tmp_path, 14, status="fixed", fm_extra={"scenario_rows": ["alpha scenario"]})
    before = path.read_text()
    report = make_report(tmp_path, reached=True, expected_reachable=False)
    rc = run_verify(tmp_path, 14, "--command", "cmd", "--report", str(report))
    assert rc != 0
    err = capsys.readouterr().err
    assert "alpha scenario" in err
    assert "expected unreachable" in err
    assert path.read_text() == before


def test_verification_rejects_tripwire_assertion_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # assertionPassed: false fails on either polarity — an
    # expected-unreachable row with a failed assertion still rejects.
    path = make_shadow(tmp_path, 15, status="fixed", fm_extra={"scenario_rows": ["alpha scenario"]})
    before = path.read_text()
    report = make_report(
        tmp_path,
        reached=False,
        expected_reachable=False,
        assertion_passed=False,
        assertion_message="tripwire assertion failed",
    )
    rc = run_verify(tmp_path, 15, "--command", "cmd", "--report", str(report))
    assert rc != 0
    assert "tripwire assertion failed" in capsys.readouterr().err
    assert path.read_text() == before


# --------------------------------------------------------------------------
# Verdict enum breadth, upstream-state gating edges, fix-candidate refresh,
# list filtering, digest membership, verify error paths
# --------------------------------------------------------------------------


def test_check_accepts_all_six_verdicts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Every member of the six-way enum must be able to lint clean when its
    # companions are populated — the ratchet is coverage, not a whitelist
    # of the easy verdicts.
    per_verdict = {
        # Row-backed verdicts without rows take the expressible: false
        # escape, which in turn requires blocked_on.
        "fixed": {"expressible": False, "blocked_on": "manual replay"},
        "data-gap": {"expressible": False, "blocked_on": "f2p-harness"},
        "plugin-bug": {"expressible": False, "blocked_on": "f2p-harness"},
        # Prose-only verdicts need unblock_conditions + pin_sha (defaults).
        "grammar-gap": {},
        "invalid": {},
        "feature": {"feature_size": "small"},
    }
    assert set(per_verdict) == set(ii.VERDICT_ENUM)
    for n, verdict in enumerate(sorted(per_verdict), start=80):
        make_shadow(
            tmp_path,
            n,
            status="reported",
            fm_extra={"triage": triage_block(verdict=verdict, **per_verdict[verdict])},
        )
    rc = run_check(tmp_path)
    assert rc == 0
    assert "check: clean" in capsys.readouterr().out


def test_check_verdict_is_case_sensitive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The enum is a lowercase vocabulary — a capitalized verdict is an
    # unknown token and fails coverage rather than silently matching.
    make_shadow(tmp_path, 86, status="reported", fm_extra={"triage": triage_block(verdict="Fixed")})
    assert run_check(tmp_path) != 0
    assert "lacks a valid triage.verdict" in capsys.readouterr().out


def test_check_upstream_state_gating_is_case_insensitive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The verdict gate compares upstream_state case-insensitively: a
    # hand-edited "Open" must still trigger coverage, while a "CLOSED"
    # file stays exempt from it.
    make_shadow(
        tmp_path, 87, status="reported", fm_extra={"triage": None, "upstream_state": "Open"}
    )
    make_shadow(
        tmp_path, 88, status="reported", fm_extra={"triage": None, "upstream_state": "CLOSED"}
    )
    rc = run_check(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert "ISSUE-87.md" in out
    assert "lacks a valid triage.verdict" in out
    assert "ISSUE-88.md" not in out


def test_check_non_dict_evidence_requires_pin_sha(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A malformed evidence block degrades to the pin_sha error, never a
    # crash — shadow frontmatter is not a trusted schema.
    make_shadow(
        tmp_path, 89, status="reported", fm_extra={"triage": triage_block(evidence="not-a-dict")}
    )
    rc = run_check(tmp_path)
    assert rc != 0
    assert "pin_sha" in capsys.readouterr().out


def test_resync_refreshes_fix_candidates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # fix_candidates is upstream-owned: a re-sync rebuilds it from the
    # latest fetch (new candidates appear, stale ones drop) while
    # maintainer-owned triage carries over untouched.
    issues = load_fixture("gh_issue_list_all.json")
    run_sync(tmp_path, monkeypatch, issues, extra_args=["--no-digest"])
    path = tmp_path / "ISSUE-549.md"
    fm, _body = frontmatter_and_body(path)
    assert any(e["pr"] == 99995 for e in fm["fix_candidates"])
    fm["triage"] = triage_block(verdict="plugin-bug")
    path.write_text(
        "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n## Triage Notes\n\nnote\n"
    )
    new_candidates = [
        {
            "pr": 88888,
            "url": "https://example.invalid/pull/88888",
            "author": "dev",
            "branch": "fix/549-new",
            "link": "confirmed",
        }
    ]
    monkeypatch.setattr(ii, "fetch_fix_candidates", lambda *_a, **_k: {549: new_candidates})
    changed = dict(fixture_issue("gh_issue_list_all.json", 549))
    changed["title"] = "Retitled upstream report"
    run_sync(tmp_path, monkeypatch, [changed], extra_args=["--no-digest"])
    fm2, _body = frontmatter_and_body(path)
    assert fm2["fix_candidates"] == new_candidates
    assert fm2["triage"]["verdict"] == "plugin-bug"


def test_fix_candidate_reference_without_repo_data_not_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # closingIssuesReferences only earns "confirmed" when the reference
    # resolves into the upstream repo itself — entries with missing
    # repository data, a foreign owner, or a foreign repo name are
    # dropped entirely when nothing else links them.
    prs = [
        {
            "number": 1,
            "title": "work",
            "state": "OPEN",
            "body": "",
            "author": {"login": "dev"},
            "headRefName": "work",
            "headRepositoryOwner": {"login": "dev"},
            "isDraft": False,
            "closingIssuesReferences": [
                {"number": 77, "repository": None},
                {"number": 78, "repository": {"owner": {"login": "Skretzo"}, "name": "other-repo"}},
                {
                    "number": 79,
                    "repository": {"owner": {"login": "someone-else"}, "name": "shortest-path"},
                },
            ],
            "url": "https://example.invalid/pull/1",
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z",
        }
    ]
    monkeypatch.setattr(ii, "gh_json", lambda _args: prs)
    out = ii.fetch_fix_candidates()
    assert 77 not in out
    assert 78 not in out
    assert 79 not in out


def test_fix_candidates_missing_number_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    # An upstream API payload missing `number`/`url` (or a
    # closingIssuesReferences entry missing `number`) is data from a
    # shape the schema didn't promise — degrade by skipping, never
    # KeyError.
    prs = [
        {
            "title": "work",
            "state": "OPEN",
            "body": "Fixes #504",
            "author": {"login": "dev"},
            "headRefName": "fix/504",
            "closingIssuesReferences": [
                {
                    "number": None,
                    "repository": {"owner": {"login": "Skretzo"}, "name": "shortest-path"},
                },
                {"repository": {"owner": {"login": "Skretzo"}, "name": "shortest-path"}},
            ],
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z",
        }
    ]
    monkeypatch.setattr(ii, "gh_json", lambda _args: prs)
    out = ii.fetch_fix_candidates()
    assert 504 not in out


def test_resync_closed_with_unmapped_reason_stays_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The closure-signal mapping is deliberately conservative: a closed
    # upstream issue whose stateReason is neither NOT_PLANNED nor
    # COMPLETED produces no suggestion and no history event.
    issue = dict(fixture_issue("gh_issue_list_all.json", 99996))
    issue["stateReason"] = "DUPLICATE"
    rc = run_sync(tmp_path, monkeypatch, [issue], extra_args=["--no-digest"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "suggest" not in out
    fm, _body = frontmatter_and_body(tmp_path / "ISSUE-99996.md")
    assert fm["upstream_state"] == "closed"
    assert fm["upstream_state_reason"] == "DUPLICATE"
    assert fm["status"] == "reported"
    events = [h["event"] for h in fm["history"]]
    assert not any(e.startswith("upstream-closed") for e in events)


def test_list_status_filter(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_shadow(tmp_path, 33, status="reported")
    make_shadow(tmp_path, 34, status="triaged", body_text=PRD_BODY)
    rc = ii.main(["list", "--output-dir", str(tmp_path), "--status", "triaged"])
    assert rc == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0].startswith("ISSUE-34")


def test_list_skips_unparseable_frontmatter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A shadow file whose frontmatter cannot be parsed is omitted from
    # the listing rather than crashing it — `check` is the tool that
    # reports malformed files.
    make_shadow(tmp_path, 35, status="reported")
    (tmp_path / "ISSUE-36.md").write_text("---\nbad: [unclosed\n---\nbody\n")
    rc = ii.main(["list", "--output-dir", str(tmp_path)])
    assert rc == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert [line.split()[0] for line in lines] == ["ISSUE-35"]


def test_sync_no_digest_leaves_state_file_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "STATE.md"
    state.write_text("# keep me\n")
    rc = run_sync(
        tmp_path / "issues",
        monkeypatch,
        [fixture_issue("gh_issue_list_all.json", 549)],
        extra_args=["--no-digest"],
    )
    assert rc == 0
    assert state.read_text() == "# keep me\n"


def test_sync_state_file_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # --state-file redirects the digest; the default sibling location is
    # left alone.
    default_state = tmp_path / "STATE.md"
    default_state.write_text("# default\n")
    alt = tmp_path / "ALT.md"
    alt.write_text("# alt\n")
    rc = run_sync(
        tmp_path / "issues",
        monkeypatch,
        [fixture_issue("gh_issue_list_all.json", 549)],
        extra_args=["--state-file", str(alt)],
    )
    assert rc == 0
    assert "Skretzo/shortest-path#549" in alt.read_text()
    assert default_state.read_text() == "# default\n"


def test_digest_excludes_missing_upstream_state(tmp_path: Path) -> None:
    # A file that never recorded upstream_state cannot be known-open, so
    # it stays out of the digest — matching the fail-closed lint that
    # flags the same file rather than silently exempting it.
    state = tmp_path / "STATE.md"
    state.write_text("# S\n\n<!-- issues:digest:start -->\nold\n<!-- issues:digest:end -->\n")
    files = [
        (1, {"title": "no state", "status": "reported", "phase": None}),
        (2, {"upstream_state": "Open", "title": "mixed case", "status": "reported", "phase": None}),
    ]
    ii.update_state_digest(state, files)
    text = state.read_text()
    assert "#1" not in text
    assert "#2" in text


def test_verification_rejects_unparseable_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = make_shadow(tmp_path, 21, status="fixed", fm_extra={"scenario_rows": ["alpha scenario"]})
    before = path.read_text()
    report = tmp_path / "report.json"
    report.write_text("{ not json")
    rc = run_verify(tmp_path, 21, "--command", "cmd", "--report", str(report))
    assert rc != 0
    assert "cannot parse" in capsys.readouterr().err
    assert path.read_text() == before


def test_verification_missing_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = run_verify(tmp_path, 99, "--command", "cmd", "--report", "report.json")
    assert rc != 0
    assert "file not found" in capsys.readouterr().err


def test_verify_manual_and_report_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # --manual stores its evidence ref in `report`, so combining it with
    # a --report path would silently discard the user's report — the
    # combination is refused with a named error, never ignored.
    path = make_shadow(tmp_path, 16, status="fixed")
    before = path.read_text()
    rc = run_verify(
        tmp_path,
        16,
        "--command",
        "cmd",
        "--manual",
        "--evidence",
        "junit: DashboardTest#testFoo",
        "--report",
        "some-report.json",
    )
    assert rc != 0
    err = capsys.readouterr().err
    assert "--manual" in err
    assert "--report" in err
    assert path.read_text() == before


def test_verify_unicode_report_fails_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A report file that is not valid UTF-8 raises UnicodeDecodeError on
    # read — it joins the named `cannot parse` family, never a traceback.
    path = make_shadow(tmp_path, 17, status="fixed", fm_extra={"scenario_rows": ["alpha scenario"]})
    before = path.read_text()
    report = tmp_path / "report.json"
    report.write_bytes(b'\xff\xfe{"runs": []}')
    rc = run_verify(tmp_path, 17, "--command", "cmd", "--report", str(report))
    assert rc != 0
    assert "cannot parse" in capsys.readouterr().err
    assert path.read_text() == before


# --------------------------------------------------------------------------
# gh_run seam — non-JSON gh calls (write ops)
# --------------------------------------------------------------------------


def test_gh_run_returns_completed_process(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = ii.subprocess.CompletedProcess(["gh"], 0, stdout="", stderr="")
    seen = {}

    def fake_run(cmd: list[str], **kwargs: object) -> ii.subprocess.CompletedProcess[str]:
        seen["cmd"] = cmd
        seen.update(kwargs)
        return proc

    monkeypatch.setattr(ii.subprocess, "run", fake_run)
    assert ii.gh_run(["issue", "close", "504"]) is proc
    assert seen["cmd"] == ["gh", "issue", "close", "504"]
    assert seen["timeout"] > 0
    assert seen["check"] is True
    assert seen["text"] is True


def test_gh_run_timeout_exits_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], *, timeout: float, **_kwargs: object) -> NoReturn:
        raise ii.subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(ii.subprocess, "run", fake_run)
    with pytest.raises(SystemExit) as exc:
        ii.gh_run(["issue", "close", "504"])
    assert "gh issue close" in str(exc.value)


def test_gh_run_called_process_error_exits_with_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], **_kwargs: object) -> NoReturn:
        raise ii.subprocess.CalledProcessError(2, cmd, stderr="boom details")

    monkeypatch.setattr(ii.subprocess, "run", fake_run)
    with pytest.raises(SystemExit) as exc:
        ii.gh_run(["issue", "close", "504"])
    assert "boom details" in str(exc.value)


def test_gh_timeout_is_systemexit() -> None:
    # GhTimeout must BE a SystemExit so every existing
    # pytest.raises(SystemExit) fixture still catches it — call sites
    # order `except GhTimeout` (abort) before `except SystemExit`
    # (per-entry flag).
    assert issubclass(ii.GhTimeout, SystemExit)


def test_gh_json_called_process_error_exits_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], **_kwargs: object) -> NoReturn:
        raise ii.subprocess.CalledProcessError(2, cmd, stderr="boom details")

    monkeypatch.setattr(ii.subprocess, "run", fake_run)
    with pytest.raises(SystemExit) as exc:
        ii.gh_json(["issue", "view", "504"])
    assert "boom details" in str(exc.value)


def test_gh_json_non_json_output_exits_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeProc:
        stdout = "not json {"

    monkeypatch.setattr(ii.subprocess, "run", lambda _cmd, **_kwargs: FakeProc())
    with pytest.raises(SystemExit) as exc:
        ii.gh_json(["issue", "view", "504"])
    assert "non-JSON" in str(exc.value)


# --------------------------------------------------------------------------
# plan-close / close — closure-plan emission and execution
# --------------------------------------------------------------------------


def fixed_shadow(
    tmp_path: Path,
    number: int = 504,
    fix_pr: str | None = "https://github.com/Skretzo/shortest-path/pull/539",
    scenario_rows: list[str] | None = None,
    status: str = "verified",
) -> Path:
    """Write a close-set shadow: open upstream, verdict fixed, fix_pr set.

    ``status="verified"`` (plus the populated verification block below)
    is what the plan-close eligibility gate checks — the conjunction of
    the label and the evidence artifact ``verify`` writes.
    """
    rows = ["alpha scenario"] if scenario_rows is None else scenario_rows
    return make_shadow(
        tmp_path,
        number,
        status=status,
        body_text=PRD_BODY,
        fm_extra={
            "scenario_rows": rows,
            "triage": triage_block(verdict="fixed", unblock_conditions=[]),
            "verification": {
                "command": ("./gradlew dashboard -PdashboardSuite=routing-issues"),
                "dataset_rows": rows,
                "report": "build/reports/bundles/sweep/report.json",
                "fix_commit": "31bc5e9",
                "fix_pr": fix_pr,
                "verifier": "tester",
                "verified_at": "2026-09-28T00:00:00Z",
            },
        },
    )


def run_plan_close(tmp_path: Path, *argv: str) -> int:
    return ii.main(["plan-close", "--output-dir", str(tmp_path), *argv])


def green_report(tmp_path: Path, *names: str, filename: str = "report.json") -> Path:
    """Write a bundle report where every named run reached with no failures."""
    return make_runs_report(
        tmp_path,
        [{"name": n, "reached": True, "assertionPassed": True} for n in names],
        filename=filename,
    )


def replay_entry(issue: int = 504, comment: str | None = None) -> dict[str, Any]:
    return {
        "issue": issue,
        "kind": "replay",
        "comment": comment
        or (
            "Fixed by Skretzo/shortest-path#539 — verified via "
            "scenario 'alpha scenario', now covered by "
            "the committed dashboard suites"
        ),
        "fix_pr": "https://github.com/Skretzo/shortest-path/pull/539",
        "fix_commit": "31bc5e9",
        "evidence_rows": ["alpha scenario"],
        "upstream_state_at_plan": "open",
        "reason": "completed",
    }


def make_closure_plan(
    tmp_path: Path,
    entries: list[dict[str, Any]],
    filename: str = "closure-plan.json",
    command: str | None = "cmd",
    report: str | None = "rep",
    pin_sha: str | None = "fixturepin",
) -> Path:
    plan = {
        "generated_at": "2026-09-28T00:00:00Z",
        "pin_sha": pin_sha,
        "command": command,
        "report": report,
        "entries": entries,
    }
    path = tmp_path / filename
    path.write_text(json.dumps(plan, indent=2))
    return path


def run_close(tmp_path: Path, plan_path: Path, *argv: str) -> int:
    return ii.main(["close", "--output-dir", str(tmp_path), "--plan", str(plan_path), *argv])


def test_plan_close_emits_replay_entry(tmp_path: Path) -> None:
    fixed_shadow(tmp_path, 504)
    report = green_report(tmp_path, "alpha scenario")
    rc = run_plan_close(tmp_path, "--report", str(report))
    assert rc == 0
    plan_path = tmp_path / "closure-plan.json"
    assert plan_path.is_file()
    plan = json.loads(plan_path.read_text())
    assert plan["pin_sha"] == "fixturepin"
    for key in ("generated_at", "command", "report", "entries"):
        assert key in plan
    assert len(plan["entries"]) == 1
    entry = plan["entries"][0]
    assert entry["issue"] == 504
    assert entry["kind"] == "replay"
    assert entry["reason"] == "completed"
    assert entry["upstream_state_at_plan"] == "open"
    assert entry["fix_pr"].endswith("/pull/539")
    assert entry["fix_commit"] == "31bc5e9"
    assert entry["evidence_rows"] == ["alpha scenario"]
    assert entry["comment"] == (
        "Fixed by Skretzo/shortest-path#539 — verified via "
        "scenario 'alpha scenario', now covered by "
        "the committed dashboard suites"
    )


def test_plan_close_dry_run_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixed_shadow(tmp_path, 504)
    report = green_report(tmp_path, "alpha scenario")
    rc = run_plan_close(tmp_path, "--report", str(report), "--dry-run")
    assert rc == 0
    assert not (tmp_path / "closure-plan.json").exists()
    out = capsys.readouterr().out
    assert "would close ISSUE-504" in out
    assert "Skretzo/shortest-path#539" in out


def test_plan_close_skips_missing_fix_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # verdict fixed but attribution not yet populated — the entry is
    # skipped with the merged-PR candidates listed as a hint, and the
    # empty plan writes nothing.  The eligibility gate already passed
    # (verified + populated evidence) so the fix_pr SKIP is what fires.
    make_shadow(
        tmp_path,
        504,
        status="verified",
        fm_extra={
            "scenario_rows": ["alpha scenario"],
            "triage": triage_block(verdict="fixed", unblock_conditions=[]),
            "verification": {
                "command": "./gradlew dashboard -PdashboardSuite=x",
                "dataset_rows": ["alpha scenario"],
                "report": "build/reports/bundles/sweep/report.json",
                "fix_commit": "31bc5e9",
                "fix_pr": None,
                "verifier": "tester",
                "verified_at": "2026-09-28T00:00:00Z",
            },
        },
    )
    monkeypatch.setattr(ii, "gh_json", lambda _args: load_fixture("gh_pr_list_merged.json"))
    rc = run_plan_close(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert "SKIP ISSUE-504" in out
    assert "#539" in out  # heuristic merged-PR hint names the fix
    assert not (tmp_path / "closure-plan.json").exists()


@pytest.mark.usefixtures("capsys")
def test_plan_close_skips_non_fixed_and_closed(tmp_path: Path) -> None:
    make_shadow(tmp_path, 1, fm_extra={"triage": triage_block(verdict="data-gap")})
    make_shadow(
        tmp_path,
        2,
        fm_extra={
            "upstream_state": "closed",
            "triage": triage_block(verdict="fixed", unblock_conditions=[]),
            "verification": {
                "command": "c",
                "dataset_rows": ["alpha scenario"],
                "report": "r",
                "fix_commit": "x",
                "fix_pr": "https://example.invalid/pull/2",
                "verifier": "t",
                "verified_at": "t",
            },
        },
    )
    rc = run_plan_close(tmp_path)
    assert rc != 0
    assert not (tmp_path / "closure-plan.json").exists()


def test_plan_close_explicit_plan_path(tmp_path: Path) -> None:
    fixed_shadow(tmp_path, 504)
    report = green_report(tmp_path, "alpha scenario")
    plan_path = tmp_path / "nested" / "plan.json"
    plan_path.parent.mkdir()
    rc = run_plan_close(tmp_path, "--plan", str(plan_path), "--report", str(report))
    assert rc == 0
    assert plan_path.is_file()


def test_close_dry_run_never_calls_gh_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    make_shadow(tmp_path, 504)
    plan_path = make_closure_plan(tmp_path, [replay_entry(504)])
    monkeypatch.setattr(ii, "gh_json", lambda _args: {"state": "OPEN", "stateReason": None})
    calls = []
    monkeypatch.setattr(ii, "gh_run", lambda args: calls.append(list(args)))
    rc = run_close(tmp_path, plan_path, "--dry-run")
    assert rc == 0
    out = capsys.readouterr().out
    assert "would close ISSUE-504" in out
    assert "Skretzo/shortest-path#539" in out
    assert calls == []
    # Dry-run must not touch the shadow file's verification block.
    fm, _ = frontmatter_and_body(tmp_path / "ISSUE-504.md")
    assert fm["verification"]["fix_pr"] is None


def test_close_already_closed_completed_writes_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A crash between `gh close` and the shadow write self-heals on
    # re-run: an already-CLOSED+COMPLETED pre-check applies the identical
    # write-back — gh_run is never called, and the reconcile hop
    # legitimizes the bookkeeping correction on the just-written file.
    path = make_shadow(tmp_path, 504)
    plan_path = make_closure_plan(tmp_path, [replay_entry(504)])
    monkeypatch.setattr(
        ii, "gh_json", lambda _args: load_fixture_object("gh_issue_view_closed.json")
    )
    calls = []
    monkeypatch.setattr(ii, "gh_run", lambda args: calls.append(list(args)))
    rc = run_close(tmp_path, plan_path)
    assert rc == 0
    assert "already closed" in capsys.readouterr().out
    assert calls == []
    fm, _ = frontmatter_and_body(path)
    assert fm["upstream_state"] == "closed"
    assert fm["upstream_state_reason"] == "COMPLETED"
    assert fm["status"] == "closed"
    assert fm["verification"]["fix_pr"] == replay_entry(504)["fix_pr"]
    events = [h["event"] for h in fm["history"]]
    assert events.count("upstream-close: executed (gh)") == 1
    assert events.count("status: reported -> closed") == 1


def test_close_already_closed_not_planned_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # An executed-close event can never misrecord a different close
    # reason — a non-COMPLETED already-CLOSED view flags the entry for
    # review and writes nothing.
    path = make_shadow(tmp_path, 504)
    before = path.read_text()
    plan_path = make_closure_plan(tmp_path, [replay_entry(504)])
    monkeypatch.setattr(
        ii, "gh_json", lambda _args: {"state": "CLOSED", "stateReason": "NOT_PLANNED"}
    )
    calls = []
    monkeypatch.setattr(ii, "gh_run", lambda args: calls.append(list(args)))
    rc = run_close(tmp_path, plan_path)
    assert rc != 0
    err = capsys.readouterr().err
    assert "ERROR ISSUE-504" in err
    assert calls == []
    assert path.read_text() == before


def test_close_rerun_no_duplicate_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A second close run over the same plan appends no duplicate events:
    # the already-CLOSED self-heal re-runs the write-back but history
    # dedupe holds, and the status hop is skipped on an already-terminal
    # file — no spurious ERROR flag.
    path = make_shadow(tmp_path, 504)
    plan_path = make_closure_plan(tmp_path, [replay_entry(504)])
    views = iter(
        [
            {"state": "OPEN", "stateReason": None},
            dict(load_fixture_object("gh_issue_view_closed.json")),
        ]
    )
    monkeypatch.setattr(ii, "gh_json", lambda _args: next(views))
    monkeypatch.setattr(ii, "gh_run", lambda args: ii.subprocess.CompletedProcess(["gh", *args], 0))
    rc = run_close(tmp_path, plan_path)
    assert rc == 0
    # Second run — upstream stays CLOSED+COMPLETED, so the already-
    # CLOSED pre-check re-runs the same write-back idempotently.
    monkeypatch.setattr(
        ii, "gh_json", lambda _args: load_fixture_object("gh_issue_view_closed.json")
    )
    rc = run_close(tmp_path, plan_path)
    assert rc == 0
    assert "ERROR" not in capsys.readouterr().err
    fm, _ = frontmatter_and_body(path)
    events = [h["event"] for h in fm["history"]]
    assert events.count("upstream-close: executed (gh)") == 1
    assert events.count("status: reported -> closed") == 1


@pytest.mark.parametrize("history", [None, 5, "imported", ["imported"]])
@pytest.mark.usefixtures("capsys")
def test_close_write_back_normalizes_malformed_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: object
) -> None:
    # The already-CLOSED self-heal write-back must survive malformed
    # history frontmatter — a corrupt file flags as a named ERROR at
    # worst, never an uncaught traceback mid-close-batch.
    path = make_shadow(tmp_path, 504, fm_extra={"history": history})
    plan_path = make_closure_plan(tmp_path, [replay_entry(504)])
    monkeypatch.setattr(
        ii, "gh_json", lambda _args: load_fixture_object("gh_issue_view_closed.json")
    )
    calls = []
    monkeypatch.setattr(ii, "gh_run", lambda args: calls.append(list(args)))
    rc = run_close(tmp_path, plan_path)
    assert rc == 0
    assert calls == []
    fm, _ = frontmatter_and_body(path)
    assert fm["status"] == "closed"
    events = [h["event"] for h in fm["history"] if isinstance(h, dict)]
    assert "upstream-close: executed (gh)" in events


def test_close_write_back_crash_flags_entry_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # One corrupt shadow file must never abort a partially-executed
    # batch — the write-back guard flags the entry and the remaining
    # entries still run to completion.
    make_shadow(tmp_path, 504)
    p505 = make_shadow(tmp_path, 505)
    plan_path = make_closure_plan(tmp_path, [replay_entry(504), replay_entry(505)])
    monkeypatch.setattr(
        ii, "gh_json", lambda _args: load_fixture_object("gh_issue_view_closed.json")
    )
    monkeypatch.setattr(ii, "gh_run", lambda args: ii.subprocess.CompletedProcess(["gh", *args], 0))
    real_write_back = ii.write_back_close

    def flaky_write_back(path: Path, entry: dict[str, Any], plan: dict[str, Any], now: str) -> bool:
        if entry["issue"] == 504:
            raise TypeError("corrupt history")
        return real_write_back(path, entry, plan, now)

    monkeypatch.setattr(ii, "write_back_close", flaky_write_back)
    rc = run_close(tmp_path, plan_path)
    assert rc != 0
    err = capsys.readouterr().err
    assert "ERROR ISSUE-504" in err
    assert "write-back" in err
    fm, _ = frontmatter_and_body(p505)
    assert fm["status"] == "closed"


def test_close_executes_and_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = make_shadow(tmp_path, 504)
    plan_path = make_closure_plan(tmp_path, [replay_entry(504)])
    upstream = {"open": True}

    def fake_gh_json(_args: list[str]) -> dict[str, Any]:
        if upstream["open"]:
            upstream["open"] = False
            return {"state": "OPEN", "stateReason": None}
        return dict(load_fixture_object("gh_issue_view_closed.json"))

    gh_run_calls = []

    def fake_gh_run(args: list[str]) -> ii.subprocess.CompletedProcess[str]:
        gh_run_calls.append(list(args))
        return ii.subprocess.CompletedProcess(["gh", *args], 0)

    monkeypatch.setattr(ii, "gh_json", fake_gh_json)
    monkeypatch.setattr(ii, "gh_run", fake_gh_run)
    rc = run_close(tmp_path, plan_path)
    assert rc == 0
    entry = replay_entry(504)
    assert gh_run_calls == [
        [
            "issue",
            "close",
            "504",
            "--repo",
            "Skretzo/shortest-path",
            "-c",
            entry["comment"],
            "-r",
            "completed",
        ]
    ]
    fm, _ = frontmatter_and_body(path)
    v = fm["verification"]
    assert v["fix_pr"] == entry["fix_pr"]
    assert v["fix_commit"] == "31bc5e9"
    assert v["dataset_rows"] == ["alpha scenario"]
    assert v["report"] == "rep"
    assert v["command"] == "cmd"
    assert v["verified_at"]
    # The confirmed close writes the lifecycle back too: the upstream
    # mirror fields and a maintainer status hop through the audited
    # transition path (reported -> closed is legal here because the
    # just-written file's own upstream_state is already closed).
    assert fm["upstream_state"] == "closed"
    assert fm["upstream_state_reason"] == "COMPLETED"
    assert fm["status"] == "closed"
    events = [h["event"] for h in fm["history"]]
    assert events.count("upstream-close: executed (gh)") == 1
    assert events.count("status: reported -> closed") == 1

    # Re-run with upstream reporting OPEN again: the close executes a
    # second time but the identical history event is not duplicated.
    upstream["open"] = True
    rc = run_close(tmp_path, plan_path)
    assert rc == 0
    fm, _ = frontmatter_and_body(path)
    events = [h["event"] for h in fm["history"]]
    assert events.count("upstream-close: executed (gh)") == 1
    assert events.count("status: reported -> closed") == 1


def test_close_fill_gap_merge_preserves_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A confirmed close must never overwrite a populated verify-event
    # field — plan/entry values fill ONLY empty slots, so the verify
    # event's audit trail is repudiation-proof.
    path = make_shadow(
        tmp_path,
        504,
        status="verified",
        fm_extra={
            "verification": {
                "command": "orig-command",
                "dataset_rows": ["orig row"],
                "report": "orig-report",
                "fix_commit": "origcommit",
                "fix_pr": "https://example.invalid/pull/1",
                "verifier": "orig-verifier",
                "verified_at": "2026-01-01T00:00:00Z",
            }
        },
    )
    plan_path = make_closure_plan(tmp_path, [replay_entry(504)])
    views = iter(
        [
            {"state": "OPEN", "stateReason": None},
            dict(load_fixture_object("gh_issue_view_closed.json")),
        ]
    )
    monkeypatch.setattr(ii, "gh_json", lambda _args: next(views))
    monkeypatch.setattr(ii, "gh_run", lambda args: ii.subprocess.CompletedProcess(["gh", *args], 0))
    rc = run_close(tmp_path, plan_path)
    assert rc == 0
    fm, _ = frontmatter_and_body(path)
    v = fm["verification"]
    assert v["command"] == "orig-command"  # plan "cmd" must not win
    assert v["dataset_rows"] == ["orig row"]
    assert v["report"] == "orig-report"
    assert v["fix_commit"] == "origcommit"
    assert v["fix_pr"] == "https://example.invalid/pull/1"
    assert v["verifier"] == "orig-verifier"
    assert v["verified_at"] == "2026-01-01T00:00:00Z"


def test_close_lifecycle_write_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A confirmed close writes the lifecycle back: the upstream mirror
    # fields and the maintainer status hop through the audited
    # transition path — never a bare fm["status"] assignment.
    path = make_shadow(
        tmp_path,
        504,
        status="verified",
        fm_extra={
            "verification": {
                "command": "cmd",
                "dataset_rows": ["alpha scenario"],
                "report": "rep",
                "fix_commit": "31bc5e9",
                "fix_pr": "https://example.invalid/pull/1",
                "verifier": "t",
                "verified_at": "2026-01-01T00:00:00Z",
            }
        },
    )
    plan_path = make_closure_plan(tmp_path, [replay_entry(504)])
    views = iter(
        [
            {"state": "OPEN", "stateReason": None},
            dict(load_fixture_object("gh_issue_view_closed.json")),
        ]
    )
    monkeypatch.setattr(ii, "gh_json", lambda _args: next(views))
    monkeypatch.setattr(ii, "gh_run", lambda args: ii.subprocess.CompletedProcess(["gh", *args], 0))
    rc = run_close(tmp_path, plan_path)
    assert rc == 0
    fm, _ = frontmatter_and_body(path)
    assert fm["upstream_state"] == "closed"
    assert fm["upstream_state_reason"] == "COMPLETED"
    assert fm["status"] == "closed"
    events = [h["event"] for h in fm["history"]]
    assert events.count("upstream-close: executed (gh)") == 1
    assert events.count("status: verified -> closed") == 1


def test_close_hop_failure_flags_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The upstream close is real even when the bookkeeping hop fails —
    # flag the entry for review rather than crashing or lying.
    make_shadow(tmp_path, 504)
    plan_path = make_closure_plan(tmp_path, [replay_entry(504)])
    views = iter(
        [
            {"state": "OPEN", "stateReason": None},
            dict(load_fixture_object("gh_issue_view_closed.json")),
        ]
    )
    monkeypatch.setattr(ii, "gh_json", lambda _args: next(views))
    monkeypatch.setattr(ii, "gh_run", lambda args: ii.subprocess.CompletedProcess(["gh", *args], 0))
    monkeypatch.setattr(
        ii, "transition_status", lambda _path, _new_status, **_kw: (False, "forced fail")
    )
    rc = run_close(tmp_path, plan_path)
    assert rc != 0
    err = capsys.readouterr().err
    assert "ERROR ISSUE-504" in err


def test_status_reconcile_hop_upstream_closed(tmp_path: Path) -> None:
    # Upstream-closed mirror truth legitimizes the hop from ANY
    # non-closed source status — the file's own upstream_state is the
    # gate, not the TRANSITIONS map.
    path = make_shadow(
        tmp_path,
        1,
        status="triaged",
        fm_extra={"upstream_state": "closed", "upstream_state_reason": "COMPLETED"},
    )
    rc = run_status(tmp_path, "1", "closed")
    assert rc == 0
    fm, _ = frontmatter_and_body(path)
    assert fm["status"] == "closed"
    events = [h["event"] for h in fm["history"]]
    assert "status: triaged -> closed" in events


def test_status_reconcile_refused_upstream_open(tmp_path: Path) -> None:
    # The map stays strict when the mirror is not closed — the
    # generalized edge cannot silently become a second primary.
    path = make_shadow(tmp_path, 1, status="triaged")
    before = path.read_text()
    rc = run_status(tmp_path, "1", "closed")
    assert rc != 0
    assert path.read_text() == before


def test_status_reconcile_refused_self_loop(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A closed -> closed self-loop fabricates history rather than
    # correcting drift — refused even on upstream-closed files.
    path = make_shadow(
        tmp_path,
        1,
        status="closed",
        fm_extra={"upstream_state": "closed", "upstream_state_reason": "COMPLETED"},
    )
    before = path.read_text()
    rc = run_status(tmp_path, "1", "closed")
    assert rc != 0
    assert "invalid transition closed -> closed" in capsys.readouterr().err
    assert path.read_text() == before


def test_close_refuses_malformed_plans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The plan file is untrusted input: a malformed top level or any
    # malformed entry must fail the run BEFORE a single gh call — one
    # bad entry poisons the whole plan, nothing partial executes.  The
    # fakes return benign values so an accepted entry proceeds to real
    # gh calls — `gh_calls == []` at the end is what proves the refusal
    # preceded every upstream call.
    make_shadow(tmp_path, 504)
    gh_calls = []
    monkeypatch.setattr(
        ii,
        "gh_json",
        lambda args: gh_calls.append(list(args)) or {"state": "OPEN", "stateReason": None},
    )
    monkeypatch.setattr(
        ii,
        "gh_run",
        lambda args: (
            gh_calls.append(list(args)) or ii.subprocess.CompletedProcess(["gh", *args], 0)
        ),
    )
    bad_plans = [
        "not a dict at all",
        {"entries": "not a list"},
        {"entries": ["a bare string is not an entry"]},
        {"entries": [{"issue": "oops", "comment": "c"}]},
        {"entries": [{"issue": 504}]},  # no comment
        {"entries": [{"issue": 504, "comment": ""}]},
        {"entries": [{"issue": 504, "comment": "   "}]},
        {"entries": [{"issue": 504, "comment": 12}]},
        {
            "entries": [{"issue": 504, "comment": "ok"}, {"issue": "bad", "comment": "x"}]
        },  # one bad poisons all
        # Field-shape defenses (WR-05): every field feeding gh argv or
        # shadow frontmatter is validated up front.
        {"entries": [{**replay_entry(504), "issue": 0}]},
        {"entries": [{**replay_entry(504), "issue": -5}]},
        {"entries": [{**replay_entry(504), "issue": True}]},
        {"entries": [{**replay_entry(504), "evidence_rows": "x"}]},
        {"entries": [{**replay_entry(504), "evidence_rows": [1]}]},
        {"entries": [{**replay_entry(504), "fix_pr": {"x": 1}}]},
        {"entries": [{**replay_entry(504), "fix_commit": 12}]},
        {"entries": [{**replay_entry(504), "kind": "bogus"}]},
        {"entries": [{**replay_entry(504), "reason": "not_planned"}]},
        {"entries": [{k: v for k, v in replay_entry(504).items() if k != "kind"}]},  # kind required
        {
            "entries": [{k: v for k, v in replay_entry(504).items() if k != "reason"}]
        },  # reason required
        # Top-level command/report reach shadow frontmatter through the
        # write-back merge — a non-string shape is refused up front too.
        {"entries": [replay_entry(504)], "command": ["x"]},
        {"entries": [replay_entry(504)], "report": {"a": 1}},
        {"entries": [replay_entry(504)], "report": 7},
    ]
    for i, bad in enumerate(bad_plans):
        path = tmp_path / f"bad-{i}.json"
        path.write_text(json.dumps(bad))
        assert run_close(tmp_path, path) != 0, f"plan {i} accepted"
    assert gh_calls == []
    assert "ERROR" in capsys.readouterr().err


def test_close_empty_plan_is_clean_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps({"entries": []}))
    calls = []
    monkeypatch.setattr(ii, "gh_json", lambda args: calls.append(list(args)))
    monkeypatch.setattr(ii, "gh_run", lambda args: calls.append(list(args)))
    rc = run_close(tmp_path, plan_path)
    assert rc == 0
    assert calls == []
    assert "nothing" in capsys.readouterr().out


def test_close_flags_unconfirmed_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A bare CLOSED with a non-COMPLETED reason means the close took an
    # unexpected path — flag it for maintainer review and write nothing.
    path = make_shadow(tmp_path, 504)
    before = path.read_text()
    plan_path = make_closure_plan(tmp_path, [replay_entry(504)])
    views = iter(
        [
            {"state": "OPEN", "stateReason": None},
            {"state": "CLOSED", "stateReason": "NOT_PLANNED"},
        ]
    )
    monkeypatch.setattr(ii, "gh_json", lambda _args: next(views))
    monkeypatch.setattr(ii, "gh_run", lambda args: ii.subprocess.CompletedProcess(["gh", *args], 0))
    rc = run_close(tmp_path, plan_path)
    assert rc != 0
    err = capsys.readouterr().err
    assert "ISSUE-504" in err
    assert path.read_text() == before


def test_close_recheck_failure_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A SystemExit on the pre-close recheck flags ONLY that entry — the
    # read is cheap and doubles as the systemic-outage tripwire, so the
    # batch keeps going to the next entry.
    p504 = make_shadow(tmp_path, 504)
    p505 = make_shadow(tmp_path, 505)
    before504 = p504.read_text()
    before505 = p505.read_text()
    plan_path = make_closure_plan(tmp_path, [replay_entry(504), replay_entry(505)])

    def fake_gh_json(_args: list[str]) -> NoReturn:
        raise SystemExit("gh issue view failed: boom")

    calls = []
    monkeypatch.setattr(ii, "gh_json", fake_gh_json)
    monkeypatch.setattr(ii, "gh_run", lambda args: calls.append(list(args)))
    rc = run_close(tmp_path, plan_path)
    assert rc != 0
    err = capsys.readouterr().err
    assert "ERROR ISSUE-504" in err
    assert "ERROR ISSUE-505" in err  # batch continued to the next entry
    assert calls == []
    assert p504.read_text() == before504
    assert p505.read_text() == before505


def test_close_write_failure_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A SystemExit on the `gh issue close` write flags that entry — the
    # close may have landed server-side, so it is fail-closed marked —
    # but the remaining entries are independent and still execute.
    p504 = make_shadow(tmp_path, 504)
    p505 = make_shadow(tmp_path, 505)
    before504 = p504.read_text()
    plan_path = make_closure_plan(tmp_path, [replay_entry(504), replay_entry(505)])
    views = iter(
        [
            {"state": "OPEN", "stateReason": None},  # 504 pre-view
            {"state": "OPEN", "stateReason": None},  # 505 pre-view
            dict(load_fixture_object("gh_issue_view_closed.json")),  # 505 confirm
        ]
    )
    monkeypatch.setattr(ii, "gh_json", lambda _args: next(views))
    gh_calls = []

    def fake_gh_run(args: list[str]) -> ii.subprocess.CompletedProcess[str]:
        gh_calls.append(list(args))
        if len(gh_calls) == 1:
            raise SystemExit("gh issue close failed: boom")
        return ii.subprocess.CompletedProcess(["gh", *args], 0)

    monkeypatch.setattr(ii, "gh_run", fake_gh_run)
    rc = run_close(tmp_path, plan_path)
    assert rc != 0
    err = capsys.readouterr().err
    assert "ERROR ISSUE-504" in err
    assert len(gh_calls) == 2  # entry 505's write still attempted
    assert p504.read_text() == before504
    fm, _ = frontmatter_and_body(p505)
    assert fm["verification"]["fix_pr"] == replay_entry(505)["fix_pr"]


def test_close_confirm_failure_aborts_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A close write that cannot be confirmed means the tool is blind —
    # the batch aborts immediately, remaining entries are never tried.
    make_shadow(tmp_path, 504)
    p505 = make_shadow(tmp_path, 505)
    before505 = p505.read_text()
    plan_path = make_closure_plan(tmp_path, [replay_entry(504), replay_entry(505)])
    view_calls = {"n": 0}

    def fake_gh_json(_args: list[str]) -> dict[str, Any]:
        view_calls["n"] += 1
        if view_calls["n"] == 1:
            return {"state": "OPEN", "stateReason": None}
        raise SystemExit("gh issue view failed: confirm boom")

    gh_calls = []

    def fake_gh_run(args: list[str]) -> ii.subprocess.CompletedProcess[str]:
        gh_calls.append(list(args))
        return ii.subprocess.CompletedProcess(["gh", *args], 0)

    monkeypatch.setattr(ii, "gh_json", fake_gh_json)
    monkeypatch.setattr(ii, "gh_run", fake_gh_run)
    rc = run_close(tmp_path, plan_path)
    assert rc != 0
    err = capsys.readouterr().err
    assert "ERROR ISSUE-504" in err
    # The abort path names the recovery: re-run sync or transition the
    # shadow manually.
    assert "sync" in err or "manual" in err
    assert len(gh_calls) == 1  # entry 505's write never attempted
    assert p505.read_text() == before505


@pytest.mark.parametrize("site", ["view", "close", "confirm"])
def test_close_timeout_aborts_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], site: str
) -> None:
    # A gh timeout at ANY call site aborts the batch — a wedged gh means
    # the tool is blind, and mutating while blind is never allowed.
    p504 = make_shadow(tmp_path, 504)
    p505 = make_shadow(tmp_path, 505)
    before504 = p504.read_text()
    before505 = p505.read_text()
    plan_path = make_closure_plan(tmp_path, [replay_entry(504), replay_entry(505)])
    view_calls = {"n": 0}

    def fake_gh_json(_args: list[str]) -> dict[str, Any]:
        view_calls["n"] += 1
        if site == "view":
            raise ii.GhTimeout("gh issue view timed out after 120s")
        if site == "confirm" and view_calls["n"] == 2:
            raise ii.GhTimeout("gh issue view timed out after 120s")
        return {"state": "OPEN", "stateReason": None}

    gh_calls = []

    def fake_gh_run(args: list[str]) -> ii.subprocess.CompletedProcess[str]:
        gh_calls.append(list(args))
        if site == "close":
            raise ii.GhTimeout("gh issue close timed out after 120s")
        return ii.subprocess.CompletedProcess(["gh", *args], 0)

    monkeypatch.setattr(ii, "gh_json", fake_gh_json)
    monkeypatch.setattr(ii, "gh_run", fake_gh_run)
    rc = run_close(tmp_path, plan_path)
    assert rc != 0
    err = capsys.readouterr().err
    assert "ERROR ISSUE-504" in err
    assert "sync" in err or "manual" in err
    assert p504.read_text() == before504
    assert p505.read_text() == before505  # entry 505 never attempted
    expected_writes = {"view": 0, "close": 1, "confirm": 1}[site]
    assert len(gh_calls) == expected_writes
    expected_views = {"view": 1, "close": 1, "confirm": 2}[site]
    assert view_calls["n"] == expected_views


# --------------------------------------------------------------------------
# sweep-report — per-issue verdict by outcome tally over a bundle report
# --------------------------------------------------------------------------


def make_runs_report(
    tmp_path: Path, runs: list[dict[str, Any]], filename: str = "report.json"
) -> Path:
    """Write a report.json carrying the given run records verbatim."""
    path = tmp_path / filename
    path.write_text(json.dumps({"runs": runs}))
    return path


def run_sweep_report(tmp_path: Path, report_path: Path, *argv: str) -> int:
    return ii.main(["sweep-report", "--output-dir", str(tmp_path), str(report_path), *argv])


def test_sweep_report_tallies_per_issue(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_shadow(
        tmp_path,
        1,
        fm_extra={
            "scenario_rows": ["alpha green", "beta tripwire"],
            "triage": triage_block(verdict="fixed", unblock_conditions=[]),
        },
    )
    make_shadow(
        tmp_path,
        2,
        fm_extra={"scenario_rows": ["gamma red"], "triage": triage_block(verdict="plugin-bug")},
    )
    report = make_runs_report(
        tmp_path,
        [
            {"name": "alpha green", "reached": True, "assertionPassed": True},
            {
                "name": "beta tripwire",
                "reached": False,
                "expectedReachable": False,
                "assertionPassed": True,
            },
            {"name": "gamma red", "reached": False, "assertionPassed": True},
        ],
    )
    rc = run_sweep_report(tmp_path, report)
    assert rc == 0
    out = capsys.readouterr().out
    line1 = next(line for line in out.splitlines() if line.startswith("ISSUE-1 "))
    assert "verdict=fixed" in line1
    assert "rows=2" in line1
    assert "green=2" in line1
    assert "red=0" in line1
    assert "missing=0" in line1
    assert "GREEN" in line1
    line2 = next(line for line in out.splitlines() if line.startswith("ISSUE-2 "))
    assert "verdict=plugin-bug" in line2
    assert "rows=1" in line2
    assert "red=1" in line2
    assert "gamma red" in line2  # offending row named inline
    assert "GREEN" not in line2
    assert "issues=2 fully-green=1 has-red=1 has-missing=0" in out


def test_sweep_report_missing_run_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A scenario_rows name with no run in the report surfaces as missing
    # — never silently skipped.
    make_shadow(
        tmp_path,
        3,
        fm_extra={
            "scenario_rows": ["alpha green", "staged but absent"],
            "triage": triage_block(verdict="fixed", unblock_conditions=[]),
        },
    )
    report = make_runs_report(tmp_path, [{"name": "alpha green", "reached": True}])
    rc = run_sweep_report(tmp_path, report)
    assert rc == 0
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if line.startswith("ISSUE-3 "))
    assert "missing=1" in line
    assert "staged but absent" in line
    assert "has-missing=1" in out


def test_sweep_report_rowless_issue_shows_zero_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # expressible: false files have no rows — the line still prints so
    # the table is a full census, but rows=0 must never read GREEN.
    make_shadow(
        tmp_path,
        520,
        fm_extra={
            "scenario_rows": [],
            "triage": triage_block(
                verdict="fixed",
                expressible=False,
                blocked_on="ui-teleport-highlight",
                unblock_conditions=[],
            ),
        },
    )
    report = make_runs_report(tmp_path, [])
    rc = run_sweep_report(tmp_path, report)
    assert rc == 0
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if line.startswith("ISSUE-520 "))
    assert "rows=0" in line
    assert "GREEN" not in line


def test_sweep_report_zero_runs_marks_all_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A report with zero runs is not a green sweep — every staged row
    # counts as missing.
    make_shadow(
        tmp_path,
        5,
        fm_extra={
            "scenario_rows": ["staged row"],
            "triage": triage_block(verdict="fixed", unblock_conditions=[]),
        },
    )
    report = make_runs_report(tmp_path, [])
    rc = run_sweep_report(tmp_path, report)
    assert rc == 0
    out = capsys.readouterr().out
    assert "missing=1" in out
    assert "has-missing=1" in out


def test_sweep_report_malformed_report_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_shadow(tmp_path, 1)
    bad = tmp_path / "report.json"
    bad.write_text("{ not json")
    assert run_sweep_report(tmp_path, bad) != 0
    assert "cannot parse" in capsys.readouterr().err


def test_sweep_report_sanitizes_verdict(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # verdict is hand-editable frontmatter — a newline or pipe in it
    # must collapse into the single ISSUE line, not split the tally
    # across rows or columns.
    make_shadow(tmp_path, 7, fm_extra={"triage": triage_block(verdict="data-gap\n| bogus")})
    report = make_runs_report(tmp_path, [])
    rc = run_sweep_report(tmp_path, report)
    assert rc == 0
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if line.startswith("ISSUE-7 "))
    assert "verdict=data-gap \\| bogus" in line
    assert not any(line.startswith("| bogus") for line in out.splitlines())


@pytest.mark.usefixtures("capsys")
def test_sweep_report_writes_nothing(tmp_path: Path) -> None:
    # Read tool: shadow files stay byte-identical.
    path = make_shadow(
        tmp_path,
        4,
        fm_extra={
            "scenario_rows": ["alpha green"],
            "triage": triage_block(verdict="fixed", unblock_conditions=[]),
        },
    )
    before = path.read_text()
    report = make_runs_report(tmp_path, [{"name": "alpha green", "reached": True}])
    rc = run_sweep_report(tmp_path, report)
    assert rc == 0
    assert path.read_text() == before


# --------------------------------------------------------------------------
# plan-close hardening — green gate, fallback, manual kind, pin uniformity
# --------------------------------------------------------------------------


def test_plan_close_green_gate_skips_red_row(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A red evidence row must never produce a close entry — the green
    # gate is per-row and fail-closed.
    fixed_shadow(tmp_path, 504)
    report = make_runs_report(
        tmp_path, [{"name": "alpha scenario", "reached": False, "assertionPassed": True}]
    )
    rc = run_plan_close(tmp_path, "--report", str(report))
    assert rc != 0
    out = capsys.readouterr().out
    assert "SKIP ISSUE-504" in out
    assert "rows not green" in out
    assert "alpha scenario" in out
    assert not (tmp_path / "closure-plan.json").exists()


def test_plan_close_green_gate_skips_missing_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A row name with no run record fails the gate exactly like a red
    # row — silent omission would launder unverified evidence.
    fixed_shadow(tmp_path, 504)
    report = make_runs_report(tmp_path, [{"name": "unrelated run", "reached": True}])
    rc = run_plan_close(tmp_path, "--report", str(report))
    assert rc != 0
    out = capsys.readouterr().out
    assert "SKIP ISSUE-504" in out
    assert "rows not green" in out


def test_plan_close_requires_report_for_row_backed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # An attributed replay candidate without --report cannot be
    # green-gated, so it is refused rather than emitted unverified.
    fixed_shadow(tmp_path, 504)
    rc = run_plan_close(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert "SKIP ISSUE-504" in out
    assert "--report" in out
    assert not (tmp_path / "closure-plan.json").exists()


def test_plan_close_unparseable_report_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixed_shadow(tmp_path, 504)
    bad = tmp_path / "report.json"
    bad.write_text("{ nope")
    rc = run_plan_close(tmp_path, "--report", str(bad))
    assert rc != 0
    assert "cannot parse" in capsys.readouterr().err


@pytest.mark.usefixtures("capsys")
def test_plan_close_fallback_emits_without_fix_pr(tmp_path: Path) -> None:
    # --fallback is the explicit opt-in for "no fixing PR identified" —
    # the entry emits with fix_pr: null and the documented wording.
    make_shadow(
        tmp_path,
        504,
        status="verified",
        fm_extra={
            "scenario_rows": ["alpha scenario"],
            "triage": triage_block(verdict="fixed", unblock_conditions=[]),
            "verification": {
                "command": "./gradlew dashboard -PdashboardSuite=x",
                "dataset_rows": ["alpha scenario"],
                "report": "build/reports/bundles/sweep/report.json",
                "fix_commit": "31bc5e9",
                "fix_pr": None,
                "verifier": "tester",
                "verified_at": "2026-09-28T00:00:00Z",
            },
        },
    )
    report = green_report(tmp_path, "alpha scenario")
    rc = run_plan_close(tmp_path, "--report", str(report), "--fallback", "504")
    assert rc == 0
    plan = json.loads((tmp_path / "closure-plan.json").read_text())
    entry = plan["entries"][0]
    assert entry["issue"] == 504
    assert entry["kind"] == "replay"
    assert entry["fix_pr"] is None
    # "fixturepin"[:7] — the shadow's evidence pin, first 7 chars.
    assert entry["comment"] == (
        "verified fixed on upstream/master @ fixture via dashboard replay; no fixing PR identified"
    )


@pytest.mark.usefixtures("capsys")
def test_plan_close_manual_kind_for_unexpressible(tmp_path: Path) -> None:
    # expressible: false + no rows = the manual-verification lane: a
    # `manual` kind entry, still fix_pr-gated, citing pin and blocked_on.
    # --manual stores its evidence ref in `report`, so a real manual
    # verification populates the same four fields the gate checks.
    make_shadow(
        tmp_path,
        520,
        status="verified",
        fm_extra={
            "scenario_rows": [],
            "triage": triage_block(
                verdict="fixed",
                expressible=False,
                blocked_on="ui-teleport-highlight",
                unblock_conditions=[],
            ),
            "verification": {
                "command": "manual UI check",
                "dataset_rows": [],
                "report": "manual: in-client UI check",
                "fix_commit": "abc1234",
                "fix_pr": "https://github.com/Skretzo/shortest-path/pull/462",
                "verifier": "tester",
                "verified_at": "2026-09-28T00:00:00Z",
            },
        },
    )
    rc = run_plan_close(tmp_path)
    assert rc == 0
    plan = json.loads((tmp_path / "closure-plan.json").read_text())
    entry = plan["entries"][0]
    assert entry["kind"] == "manual"
    assert entry["evidence_rows"] == []
    assert entry["fix_pr"].endswith("/pull/462")
    assert entry["comment"] == (
        "Fixed by Skretzo/shortest-path#462 — verified on "
        "upstream/master @ fixture; outside scenario coverage "
        "(ui-teleport-highlight)"
    )


def test_plan_close_expressible_without_rows_is_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # expressible: true but zero scenario_rows is a data bug — skip with
    # a named error, never a silent manual entry.
    make_shadow(
        tmp_path,
        55,
        status="verified",
        fm_extra={
            "scenario_rows": [],
            "triage": triage_block(verdict="fixed", expressible=True, unblock_conditions=[]),
            "verification": {
                "command": "c",
                "dataset_rows": [],
                "report": "r",
                "fix_commit": "x",
                "fix_pr": "https://example.invalid/pull/55",
                "verifier": "t",
                "verified_at": "t",
            },
        },
    )
    rc = run_plan_close(tmp_path)
    assert rc != 0
    out = capsys.readouterr().out
    assert "SKIP ISSUE-55" in out
    assert "expressible" in out
    assert not (tmp_path / "closure-plan.json").exists()


def test_plan_close_refuses_mixed_pins(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Emitted entries spanning different evidence pins would produce a
    # plan citing the wrong replay baseline — refuse, name the divergence.
    for n, pin in ((503, "pin-aaa"), (504, "pin-bbb")):
        make_shadow(
            tmp_path,
            n,
            status="verified",
            fm_extra={
                "scenario_rows": ["alpha scenario"],
                "triage": triage_block(
                    verdict="fixed",
                    unblock_conditions=[],
                    evidence={"pin_sha": pin, "report": None},
                ),
                "verification": {
                    "command": "c",
                    "dataset_rows": ["alpha scenario"],
                    "report": "r",
                    "fix_commit": "x",
                    "fix_pr": f"https://example.invalid/pull/{n}",
                    "verifier": "t",
                    "verified_at": "t",
                },
            },
        )
    report = green_report(tmp_path, "alpha scenario")
    rc = run_plan_close(tmp_path, "--report", str(report))
    assert rc != 0
    err = capsys.readouterr().err
    assert "pin" in err.lower()
    assert "ISSUE-503" in err
    assert "ISSUE-504" in err
    assert not (tmp_path / "closure-plan.json").exists()


def test_plan_close_multirow_comment(tmp_path: Path) -> None:
    fixed_shadow(tmp_path, 504, scenario_rows=["alpha scenario", "beta scenario"])
    report = green_report(tmp_path, "alpha scenario", "beta scenario")
    rc = run_plan_close(tmp_path, "--report", str(report))
    assert rc == 0
    plan = json.loads((tmp_path / "closure-plan.json").read_text())
    entry = plan["entries"][0]
    assert entry["evidence_rows"] == ["alpha scenario", "beta scenario"]
    assert entry["comment"] == (
        "Fixed by Skretzo/shortest-path#539 — verified via 2 dashboard "
        "scenarios incl. 'alpha scenario', now covered by "
        "the committed dashboard suites"
    )


def test_plan_close_command_and_report_recorded(tmp_path: Path) -> None:
    # --command carries the verbatim replay command into the plan so
    # `close` can propagate it into verification.command; the top-level
    # report is the path exactly as passed.
    fixed_shadow(tmp_path, 504)
    report = green_report(tmp_path, "alpha scenario")
    rc = run_plan_close(tmp_path, "--report", str(report), "--command", "the exact replay command")
    assert rc == 0
    plan = json.loads((tmp_path / "closure-plan.json").read_text())
    assert plan["command"] == "the exact replay command"
    assert plan["report"] == str(report)
    assert plan["pin_sha"] == "fixturepin"


@pytest.mark.usefixtures("capsys")
def test_plan_close_closed_upstream_never_emitted(tmp_path: Path) -> None:
    # upstream_state: closed at plan time means reconcile, not close —
    # even with fix_pr, rows, and --fallback the issue stays out.
    make_shadow(
        tmp_path,
        504,
        fm_extra={
            "upstream_state": "closed",
            "upstream_state_reason": "COMPLETED",
            "scenario_rows": ["alpha scenario"],
            "triage": triage_block(verdict="fixed", unblock_conditions=[]),
        },
    )
    report = green_report(tmp_path, "alpha scenario")
    rc = run_plan_close(tmp_path, "--report", str(report), "--fallback", "504")
    assert rc != 0  # write-mode empty plan still refuses
    assert not (tmp_path / "closure-plan.json").exists()


# --------------------------------------------------------------------------
# plan-close eligibility gate — verified + populated-evidence conjunction,
# untrusted-frontmatter guards, and the plan-path write guard
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["reported", "triaged", "fixed", "in_progress"])
def test_plan_close_skips_unverified_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    # Eligibility requires status `verified` — a label only
    # record_verification can write.  Any earlier lifecycle state is
    # skipped with the remediation spelled out, even when the evidence
    # block is already populated.
    fixed_shadow(tmp_path, 504, status=status)
    report = green_report(tmp_path, "alpha scenario")
    rc = run_plan_close(tmp_path, "--report", str(report))
    assert rc != 0
    out = capsys.readouterr().out
    assert "SKIP ISSUE-504" in out
    assert status in out
    assert "verify" in out
    assert not (tmp_path / "closure-plan.json").exists()


@pytest.mark.parametrize("field", ["command", "report", "verified_at", "verifier"])
def test_plan_close_skip_names_failed_verification_field(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str
) -> None:
    # The evidence half of the conjunction: `verified` alone is a
    # forgeable label — every verification field record_verification
    # writes must be populated, and the SKIP names the first empty one.
    verification = {
        "command": "./gradlew dashboard -PdashboardSuite=x",
        "dataset_rows": ["alpha scenario"],
        "report": "build/reports/bundles/sweep/report.json",
        "fix_commit": "31bc5e9",
        "fix_pr": "https://github.com/Skretzo/shortest-path/pull/539",
        "verifier": "tester",
        "verified_at": "2026-09-28T00:00:00Z",
    }
    verification[field] = None
    make_shadow(
        tmp_path,
        504,
        status="verified",
        fm_extra={
            "scenario_rows": ["alpha scenario"],
            "triage": triage_block(verdict="fixed", unblock_conditions=[]),
            "verification": verification,
        },
    )
    report = green_report(tmp_path, "alpha scenario")
    rc = run_plan_close(tmp_path, "--report", str(report))
    assert rc != 0
    out = capsys.readouterr().out
    assert "SKIP ISSUE-504" in out
    assert f"verification.{field}" in out
    assert "verify" in out
    assert not (tmp_path / "closure-plan.json").exists()


def test_plan_close_dry_run_prints_skips(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Gate refusals are visible in preview: the scan runs before the
    # dry-run early return, so a --dry-run approval diff names every
    # ineligible file and its remediation.
    fixed_shadow(tmp_path, 504, status="triaged")
    report = green_report(tmp_path, "alpha scenario")
    rc = run_plan_close(tmp_path, "--report", str(report), "--dry-run")
    assert rc == 0
    out = capsys.readouterr().out
    assert "SKIP ISSUE-504" in out
    assert "verified" in out
    assert "would close" not in out
    assert not (tmp_path / "closure-plan.json").exists()


def test_plan_close_unhashable_frontmatter_no_crash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Frontmatter is untrusted — a list-valued pin_sha, command, or
    # report is unhashable and must degrade cleanly through the set
    # builders, never crash the eligibility scan with a TypeError.
    make_shadow(
        tmp_path,
        504,
        status="verified",
        fm_extra={
            "scenario_rows": ["alpha scenario"],
            "triage": triage_block(
                verdict="fixed",
                unblock_conditions=[],
                evidence={"pin_sha": ["a", "b"], "report": None},
            ),
            "verification": {
                "command": ["x"],  # unhashable hostile shapes
                "dataset_rows": ["alpha scenario"],
                "report": ["r"],
                "fix_commit": "31bc5e9",
                "fix_pr": "https://github.com/Skretzo/shortest-path/pull/539",
                "verifier": "tester",
                "verified_at": "2026-09-28T00:00:00Z",
            },
        },
    )
    report = green_report(tmp_path, "alpha scenario")
    rc = run_plan_close(tmp_path, "--report", str(report))
    capsys.readouterr()
    assert rc == 0  # emitted — never a TypeError
    plan = json.loads((tmp_path / "closure-plan.json").read_text())
    assert plan["entries"][0]["issue"] == 504


def test_plan_close_nested_plan_path_creates_parents(tmp_path: Path) -> None:
    # --plan accepts a path whose parent directories don't exist yet.
    fixed_shadow(tmp_path, 504)
    report = green_report(tmp_path, "alpha scenario")
    plan_path = tmp_path / "deep" / "nested" / "plan.json"
    rc = run_plan_close(tmp_path, "--plan", str(plan_path), "--report", str(report))
    assert rc == 0
    assert plan_path.is_file()


def test_plan_close_unwritable_plan_path_named_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A --plan target that cannot be written (here: an existing
    # directory) fails with a named ERROR, never a traceback.
    fixed_shadow(tmp_path, 504)
    report = green_report(tmp_path, "alpha scenario")
    plan_dir = tmp_path / "as-dir"
    plan_dir.mkdir()
    rc = run_plan_close(tmp_path, "--plan", str(plan_dir), "--report", str(report))
    assert rc != 0
    err = capsys.readouterr().err
    assert "ERROR" in err
    assert "cannot write plan" in err
