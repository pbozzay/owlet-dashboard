# Repository guide for agents

Owlet Dashboard is an unofficial, self-hosted web app with a Tauri desktop shell. The dashboard and its alerts supplement, and never replace, the official Owlet app and Base Station alarms. Use synthetic data for demos and smoke tests; do not use real credentials, readings, or push keys in fixtures or screenshots.

## Platform support and validation

| Surface | Distribution and capabilities | What to verify |
| --- | --- | --- |
| Windows desktop | Public installer and Tauri-signed in-app updater. Standalone collector or viewer for an existing server. Mini Mode, cross-desktop pinning, and close-to-tray/native alerts. | Use `--test` (alias `--sample-data`) for launch and Mini Mode. For pinning, actually switch virtual desktops on Windows 11; a CI build alone does not prove it works. For updater changes, test an upgrade from the last public version using the signed release candidate before calling it verified. |
| macOS desktop | Ad-hoc signed CI test app and local builds only. No public/notarized installer or stable updater. Mini Mode is present; Windows tray controls and cross-desktop pinning do not carry over. | Use the macOS smoke test for launch and compact/restore. Verify stacking, fullscreen, or Spaces on an actual Mac before claiming those behaviors work. |
| Self-hosted web (Docker/Unraid or local server) | Web UI, collector, and history; separate from native desktop packaging. No native Mini Mode in the browser. Run one collector per Owlet login. | Run the Python and JavaScript checks in the PR test workflow. Smoke-test the affected web flow with sample data. |
| Mobile web app (iOS/iPadOS and Android) | Install from the self-hosted site. The Web Push walkthrough is for supported installed mobile PWAs only. On iOS/iPadOS, push requires a Home Screen web app on 16.4 or later. | Use HTTPS and test installation, enablement, per-device alert settings, and notification delivery on real devices for any platform you claim to have verified. |
| Supported desktop browsers | Users can opt in to Web Push manually in Settings. No mobile walkthrough and no Web Push controls inside the native desktop shell or ordinary mobile browser tabs. | Test an actual push in the target browser. Do not promise delivery with the browser fully quit. |

See [desktop build and smoke-test instructions](desktop/README.md) and [Web Push setup and limitations](docs/web-push.md). The desktop sample mode uses an isolated loopback server; it does not hit the Owlet API, read the live database, or send system alerts.

## Releasing desktop builds

- After the release automation lands, pushes to `main` run tests and produce downloadable Windows and macOS test artifacts. These artifacts do not update the public installer or stable updater. The GHCR `:latest` server image has its own build workflow.
- For an intentional public release, bump the same version in `pyproject.toml`, `desktop/src-tauri/tauri.conf.json`, `desktop/src-tauri/Cargo.toml`, and the desktop app entry in `desktop/src-tauri/Cargo.lock`. Add `docs/releases/vX.Y.Z.md`. The release planner checks for a version increase and new matching notes on `main`; ordinary merges skip publication.
- **Merging a version-bump PR can publish the release.** Get explicit maintainer approval before merging one, pushing a release tag, or dispatching the release workflow. A review request or green CI is not approval to publish.
- The workflow stages a GitHub draft and verifies its target commit and both uploaded Windows assets (installer and updater manifest) against the local files before making it public. Keep the existing updater signing identity and never commit keys. Verify the published installer and manifest; if publication fails, inspect the run and do not move an existing tag or overwrite a public release as a shortcut.
- Source of truth: [desktop build workflow](.github/workflows/desktop-build.yml), [release workflow](.github/workflows/release.yml), and [release planner](desktop/ci/plan_release.py). Keep this guide current when distribution or validation changes. Use release notes for version-specific details; use the [README](README.md) for what users can install today.
