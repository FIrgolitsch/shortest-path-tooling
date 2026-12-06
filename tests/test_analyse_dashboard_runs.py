"""Tests for ``scripts/analyse_dashboard_runs.py``.

The script is imported by name because pytest puts ``scripts/`` on the import
path.  Fixtures build fabricated bundle trees under
``tmp_path`` — no Gradle or real dashboard output needed.
"""

import json
import sys
from typing import TYPE_CHECKING, Any

import pytest

import analyse_dashboard_runs as adr

if TYPE_CHECKING:
    from pathlib import Path


def _write_report(bundle_dir: Path, runs: list[dict[str, Any]] | None = None) -> Path:
    bundle_dir.mkdir(parents=True, exist_ok=True)
    report_path = bundle_dir / "report.json"
    report_path.write_text(json.dumps({"runs": runs or []}))
    return report_path


def _write_index(bundles_dir: Path, entries: list[dict[str, Any]]) -> None:
    (bundles_dir / "index.json").write_text(json.dumps({"bundles": entries}))


def test_find_bundles_prefers_bundles_subdir(tmp_path: Path) -> None:
    root = tmp_path / "out"
    report = _write_report(root / "bundles" / "a")
    # Flat-layout reports alongside bundles/ must not win — a real
    # dashboard output root keeps its bundles under bundles/.
    _write_report(root / "legacy")
    (root / "report.json").write_text("{}")
    assert adr.find_bundles(root) == {"a": report}


def test_find_bundles_flat_fallback(tmp_path: Path) -> None:
    root = tmp_path / "out"
    report = _write_report(root / "a")
    assert adr.find_bundles(root) == {"a": report}


def test_index_titles_label_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    for root in (baseline, candidate):
        _write_report(
            root / "bundles" / "a",
            runs=[{"name": "r1", "reached": True, "stats": {"elapsedNanos": 5_000_000}}],
        )
        _write_index(
            root / "bundles", [{"name": "a", "title": "My Title", "reportPath": "a/report.json"}]
        )
    monkeypatch.setattr(sys, "argv", ["analyse_dashboard_runs.py", str(baseline), str(candidate)])
    assert adr.main() == 0
    out = capsys.readouterr().out
    assert "My Title" in out
    assert "### `a`" not in out


@pytest.mark.usefixtures("tmp_path")
def test_per_route_deltas_flags_assertion_failures() -> None:
    base = [
        {
            "name": "ok",
            "reached": True,
            "assertionPassed": True,
            "stats": {"elapsedNanos": 1_000_000},
        },
        # Reached on both sides but failed its length assertion —
        # the reached-bit comparison alone would report nothing.
        {
            "name": "len-fail",
            "reached": True,
            "assertionPassed": False,
            "assertionMessage": "Expected minimum path length 100 but got 12",
            "stats": {"elapsedNanos": 1_000_000},
        },
        # Expected-unreachable row reached by *both* runs — an
        # assertion failure on each side, not a reachability flip.
        {
            "name": "expect-unreach",
            "reached": True,
            "assertionPassed": False,
            "expectedReachable": False,
            "assertionMessage": "Expected unreachable",
            "stats": {"elapsedNanos": 1_000_000},
        },
        # Expected-unreachable row correctly unreached — a pass, not a
        # warning.
        {
            "name": "correctly-unreached",
            "reached": False,
            "assertionPassed": True,
            "expectedReachable": False,
            "assertionMessage": "Expected unreachable",
            "stats": {"elapsedNanos": 1_000_000},
        },
    ]
    cand = [
        {
            "name": "ok",
            "reached": True,
            "assertionPassed": True,
            "stats": {"elapsedNanos": 1_000_000},
        },
        {
            "name": "len-fail",
            "reached": True,
            "assertionPassed": True,
            "stats": {"elapsedNanos": 1_000_000},
        },
        {
            "name": "expect-unreach",
            "reached": True,
            "assertionPassed": False,
            "expectedReachable": False,
            "assertionMessage": "Expected unreachable",
            "stats": {"elapsedNanos": 1_000_000},
        },
        {
            "name": "correctly-unreached",
            "reached": False,
            "assertionPassed": True,
            "expectedReachable": False,
            "assertionMessage": "Expected unreachable",
            "stats": {"elapsedNanos": 1_000_000},
        },
    ]
    _rows, warnings = adr.per_route_deltas(base, cand)
    assert any("assertion failure: len-fail" in w for w in warnings)
    assert any("assertion failure: expect-unreach" in w for w in warnings)
    assert not any("correctly-unreached" in w for w in warnings)
    assert not any("ok" in w for w in warnings)


def test_load_runs_missing_and_malformed(tmp_path: Path) -> None:
    assert adr.load_runs(tmp_path / "nope" / "report.json") == []
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "report.json").write_text("{not json")
    assert adr.load_runs(bad / "report.json") == []
