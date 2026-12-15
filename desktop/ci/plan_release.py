"""Fail closed when deciding whether to promote an Owlet build to stable."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib


def version_tuple(version):
    if not re.fullmatch(r"(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}", version):
        raise ValueError(f"Expected a stable x.y.z version, got {version!r}")
    return tuple(map(int, version.split(".")))


def should_publish(event, ref, version, previous=None, new_notes=False):
    current = version_tuple(version)
    if event not in {"push", "workflow_dispatch"}:
        return False
    if ref == f"refs/tags/v{version}":
        return True
    if ref != "refs/heads/main":
        raise ValueError("Only main or the matching stable tag can publish")
    if event == "workflow_dispatch":
        return True
    old = version_tuple(previous)
    if current == old:
        return False
    if current < old or not new_notes:
        raise ValueError("A release requires a version increase and new matching notes")
    return True


def git(*args, check=True):
    return subprocess.run(
        ["git", *args], check=check, capture_output=True, text=True
    )


def output(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as sink:
        for key, value in values.items():
            print(f"{key}={value}", file=sink)


def plan():
    version = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
    event, ref = os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_REF"]
    previous = None
    new_notes = False
    if event == "push" and ref == "refs/heads/main":
        before = os.environ.get("BEFORE_SHA", "")
        if not re.fullmatch(r"[0-9a-f]{40}", before) or before == "0" * 40:
            raise ValueError("Missing previous main commit")
        git("merge-base", "--is-ancestor", before, "HEAD")
        previous = tomllib.loads(git("show", f"{before}:pyproject.toml").stdout)["project"]["version"]
        note = f"docs/releases/v{version}.md"
        new_notes = Path(note).is_file() and git(
            "cat-file", "-e", f"{before}:{note}", check=False
        ).returncode != 0
    publish = should_publish(event, ref, version, previous, new_notes)
    print(f"Release {version}: {'publish' if publish else 'no version bump; skip'}")
    output(version=version, publish=str(publish).lower())


def asset_names(version):
    return (f"Owlet-Dashboard-{version}-windows-setup.exe", "latest.json")


def uploaded_assets(release, version):
    assets = {
        a["name"]: a for a in release["assets"]
        if a["state"] == "uploaded" and a["size"] > 0
    }
    missing = set(asset_names(version)) - assets.keys()
    if missing:
        raise ValueError(f"Release assets are incomplete: {sorted(missing)}")
    return assets


def verify_draft(release, version, directory, sha):
    if (not release["draft"] or release["prerelease"]
            or release["tag_name"] != f"v{version}"
            or release["target_commitish"] != sha):
        raise ValueError("This is not the intended draft release")
    assets = uploaded_assets(release, version)
    for name in asset_names(version):
        path = Path(directory) / name
        with path.open("rb") as stream:
            digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
        if assets[name].get("digest") != digest or assets[name]["size"] != path.stat().st_size:
            raise ValueError(f"Uploaded bytes do not match {name}")


def verify_artifacts(releases_path, version, directory):
    tag = f"v{version}"
    found = git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}", check=False)
    if found.returncode == 0 and found.stdout.strip() != os.environ["GITHUB_SHA"]:
        raise ValueError(f"Existing tag {tag} points to a different commit")
    pages = json.loads(Path(releases_path).read_text())
    releases = [release for page in pages for release in page]
    stable = [r for r in releases if not r["draft"] and not r["prerelease"]]
    same_tag = [r for r in releases if r["tag_name"] == tag]
    if len(same_tag) > 1:
        raise ValueError(f"Multiple releases claim {tag}")
    if same_tag:
        current = same_tag[0]
        if current in stable:
            uploaded_assets(current, version)
            print(f"{tag} is already published with both assets; leave it untouched")
            output(publish="false")
            return
        if (not current["draft"] or current["prerelease"]
                or current["target_commitish"] != os.environ["GITHUB_SHA"]):
            raise ValueError(f"Refusing to modify a release not staged for this commit: {tag}")
    target = version_tuple(version)
    for release in stable:
        existing = release["tag_name"]
        if re.fullmatch(r"v\d+\.\d+\.\d+", existing) and version_tuple(existing[1:]) > target:
            raise ValueError(f"Not replacing newer stable release {existing}")
    path = Path(directory)
    filename = f"Owlet-Dashboard-{version}-windows-setup.exe"
    manifest = json.loads((path / "latest.json").read_text())
    windows = manifest["platforms"]["windows-x86_64"]
    expected_url = f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/releases/download/{tag}/{filename}"
    if (manifest["version"] != version or windows["url"] != expected_url
            or not windows["signature"].strip() or not (path / filename).stat().st_size):
        raise ValueError("Installer or updater manifest does not match the release")
    output(publish="true")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        plan()
    elif len(sys.argv) == 5 and sys.argv[1] == "--verify-artifacts":
        verify_artifacts(*sys.argv[2:])
    elif len(sys.argv) == 5 and sys.argv[1] == "--verify-draft":
        verify_draft(json.loads(Path(sys.argv[2]).read_text()), *sys.argv[3:], os.environ["GITHUB_SHA"])
    else:
        raise SystemExit("Usage: plan_release.py [--verify-artifacts|--verify-draft JSON VERSION DIR]")
