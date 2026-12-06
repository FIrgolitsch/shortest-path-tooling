"""Structure checks for the plugin's collision-map extraction workflow.

The workflow must regenerate the routing-components layer after the cuts, gate on it, and
commit all three generated artifacts. The workflow file lives in the read-only plugin
submodule, so it is only parsed here, never edited.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOW = (
    Path(__file__).resolve().parent.parent
    / "shortest-path"
    / ".github"
    / "workflows"
    / "ExtractCollisionMap.yml"
)
LAYER = "src/main/resources/routing-components.bin"


@pytest.fixture(scope="module")
def steps() -> list[dict[str, Any]]:
    if not WORKFLOW.is_file():
        pytest.skip("plugin submodule not checked out")
    doc = yaml.safe_load(WORKFLOW.read_text())
    jobs = doc["jobs"]
    assert len(jobs) == 1
    return next(iter(jobs.values()))["steps"]


def _index(steps: list[dict[str, Any]], name: str) -> int:
    return next(i for i, s in enumerate(steps) if s.get("name") == name)


def test_layer_is_generated_after_cuts_and_before_the_gate(steps: list[dict[str, Any]]) -> None:
    cuts = _index(steps, "Generate routing cuts")
    layer = _index(steps, "Generate routing components")
    gate = _index(steps, "Verify generated artifacts")
    tests = _index(steps, "Build and test plugin with new data")
    assert cuts < layer < gate < tests
    run = steps[layer]["run"]
    assert "routingComponents" in run
    assert LAYER in run
    assert "src/test/resources/routing-cuts.bin" in run


def test_gate_requires_a_non_empty_layer(steps: list[dict[str, Any]]) -> None:
    assert f"test -s {LAYER}" in steps[_index(steps, "Verify generated artifacts")]["run"]


def test_commit_step_stages_all_three_artifacts(steps: list[dict[str, Any]]) -> None:
    commit = steps[_index(steps, "Commit changes")]["with"]["add"].split()
    assert sorted(commit) == sorted(
        ["src/main/resources/collision-map.zip", "src/test/resources/routing-cuts.bin", LAYER]
    )
