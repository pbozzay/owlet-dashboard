import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "plan_release", Path(__file__).resolve().parents[1] / "desktop/ci/plan_release.py"
)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


@pytest.mark.parametrize(
    "event,ref,current,previous,notes,expected",
    [
        ("push", "refs/heads/main", "0.2.0", "0.1.14", True, True),
        ("push", "refs/heads/main", "0.2.0", "0.2.0", False, False),
        ("push", "refs/heads/main", "0.2.0", "0.2.0", True, False),
        ("pull_request", "refs/pull/26/merge", "0.2.0", None, True, False),
        ("push", "refs/tags/v0.2.0", "0.2.0", None, False, True),
        ("workflow_dispatch", "refs/heads/main", "0.2.0", None, False, True),
    ],
)
def test_release_plan(event, ref, current, previous, notes, expected):
    assert release.should_publish(event, ref, current, previous, notes) == expected


@pytest.mark.parametrize(
    "event,ref,current,previous,notes",
    [
        ("push", "refs/heads/main", "0.2.0", "0.1.14", False),
        ("push", "refs/heads/main", "0.1.14", "0.2.0", True),
        ("push", "refs/heads/main", "0.2.0-rc.1", "0.1.14", True),
        ("push", "refs/tags/v0.1.14", "0.2.0", None, True),
        ("workflow_dispatch", "refs/heads/feature", "0.2.0", None, True),
    ],
)
def test_reject_unsafe_release(event, ref, current, previous, notes):
    with pytest.raises(ValueError):
        release.should_publish(event, ref, current, previous, notes)
