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


def test_verify_draft_checks_uploaded_bytes(tmp_path):
    from hashlib import sha256

    version, commit = "0.2.0", "a" * 40
    assets = []
    for name in release.asset_names(version):
        data = name.encode()
        (tmp_path / name).write_bytes(data)
        assets.append({
            "name": name, "state": "uploaded", "size": len(data),
            "digest": "sha256:" + sha256(data).hexdigest(),
        })
    draft = {"draft": True, "prerelease": False, "tag_name": "v0.2.0",
             "target_commitish": commit, "assets": assets}
    release.verify_draft(draft, version, tmp_path, commit)
    with pytest.raises(ValueError, match="intended draft"):
        release.verify_draft(draft, version, tmp_path, "b" * 40)
    with pytest.raises(ValueError, match="incomplete"):
        release.verify_draft({**draft, "assets": assets[:1]}, version, tmp_path, commit)
    (tmp_path / "latest.json").write_bytes(b"altered")
    with pytest.raises(ValueError, match="Uploaded bytes"):
        release.verify_draft(draft, version, tmp_path, commit)
