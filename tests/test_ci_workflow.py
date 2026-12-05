"""Contract test for ``.github/workflows/ci.yml``.

Parses the committed workflow and asserts the deterministic PR/push
gate keeps its shape: a ``validate`` job that runs the pytest suite
in parallel (``-n auto``) and ``maintenance.py validate
--skip-freshness`` on Python 3.14, installs the locked uv environment
(whose dev group carries pytest-xdist), and checks out the
submodule recursively (the leaf checks enumerate ``git -C
shortest-path ls-files``).  Also asserts ``ci.yml`` carries no
``schedule`` trigger — scheduled validation was rejected in favour of
the existing ``update-submodule.yml`` daily bump.  A workflow edit
that removes or weakens the gate fails the suite it gates.
"""

import tomllib
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"


def _load_ci() -> dict[Any, Any]:
    return yaml.safe_load(CI.read_text())


def _validate_job() -> dict[str, Any]:
    return _load_ci()["jobs"]["validate"]


def _run_commands(job: dict[str, Any]) -> str:
    return str(" ".join(step.get("run", "") for step in job["steps"]))


def test_validate_job_exists_and_runs_gate() -> None:
    runs = _run_commands(_validate_job())
    assert "pytest tests/ -x -n auto" in runs
    assert "validate --skip-freshness" in runs


def test_validate_job_lints_and_type_checks() -> None:
    runs = _run_commands(_validate_job())
    for command in ("ruff check", "ruff format --check", "ty check"):
        assert command in runs


def test_ci_has_no_cron() -> None:
    doc = _load_ci()
    # PyYAML (YAML 1.1) parses the bare key ``on:`` as boolean True.
    on_block = doc.get("on") or doc.get(True) or {}
    assert "schedule" not in on_block


def test_ci_installs_test_deps() -> None:
    job = _validate_job()
    setups = [s for s in job["steps"] if str(s.get("uses", "")).startswith("astral-sh/setup-uv")]
    assert setups, "validate job does not set up uv"
    assert setups[0]["with"]["python-version"] == "3.14"
    assert setups[0]["with"]["enable-cache"] is True
    assert "uv sync --locked" in _run_commands(job)
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    deps = " ".join(project["project"]["dependencies"] + project["dependency-groups"]["dev"])
    for dep in ("pytest", "pytest-xdist", "pyyaml", "tqdm"):
        assert dep in deps


def test_ci_checks_out_submodules() -> None:
    steps = _validate_job()["steps"]
    checkouts = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout")]
    assert checkouts, "validate job has no actions/checkout step"
    assert checkouts[0].get("with", {}).get("submodules") == "recursive"


def test_runbook_documents_ci_gate() -> None:
    text = (ROOT / "docs" / "maintenance.md").read_text()
    assert "validate --skip-freshness" in text
    assert "pytest" in text.lower()
    assert "pytest tests/ -x -n auto" in text
