# Owlet Dashboard — Windows desktop app (Tauri)

A native Windows shell around the same app: a frozen `owlet-server.exe` sidecar
(FastAPI + SQLite, data in `%LOCALAPPDATA%\owlet-dashboard\`) plus a Tauri window
pointed at it. There is **no login** — it's a single-user local app bound to
127.0.0.1, so every request is implicitly the local user and the app opens
straight into the dashboard.

Unlike the hosted version, desktop mode **stores your Owlet login locally**
(in the SQLite file under `%LOCALAPPDATA%`). That way a refresh token that died
while the PC was off never strands collection — the app just signs in again.
Nothing leaves your machine.

> **Important limitation — read before relying on it**
> The desktop app only collects readings **while it is running**. If you close it
> or your PC sleeps overnight, those readings are gone for good (Owlet's API has no
> backfill). Gaps are shown honestly in the charts as "collector off" bands.
> For uninterrupted 24/7 history, run the Docker/server version instead.
>
> **One collector per Owlet login.** The desktop app is its own collector, not a
> viewer for a server instance. If a Docker/server instance is already polling
> your Owlet account, don't run this app alongside it — the two refresh the same
> Owlet token and sign each other out, leaving gaps on both sides. Server users
> should open the server's web page in a browser (installable as a PWA) instead.

## Build prerequisites (one-time)

1. Rust toolchain: `winget install Rustlang.Rustup` then `rustup default stable-msvc`
2. Visual Studio Build Tools with the "Desktop development with C++" workload:
   `winget install Microsoft.VisualStudio.2022.BuildTools`
3. Tauri CLI: `cargo install tauri-cli --version "^2"`
4. Python deps (repo venv): `.venv\Scripts\python -m pip install -e ".[dev]" pyinstaller`

## Build

From the repository root:

```powershell
.\desktop\build-sidecar.ps1                       # freeze the server -> sidecar exe
cd desktop\src-tauri
cargo tauri icon ..\..\app\static\icon-512.png    # generate icons/ (first build only)
cargo tauri build                                  # NSIS installer in target\release\bundle\nsis\
```

For iterating without an installer: `cargo tauri dev` (spawns the sidecar and opens
the window; it reuses an already-running server on port 8877 if one exists).

## How it fits together

- `server_entry.py` — sidecar entry point; sets desktop defaults (`OWLET_DESKTOP=1`,
  `SEED_DEFAULT_ADMIN=true`, DB in `%LOCALAPPDATA%`) and runs uvicorn on `127.0.0.1:8877`.
- `build-sidecar.ps1` — PyInstaller freeze + copy to `src-tauri/binaries/` with the
  target-triple name Tauri requires.
- `src-tauri/src/main.rs` — spawns the sidecar, waits for the port, opens the window,
  kills the sidecar on window close.

## Mini Mode (Windows and macOS)

Click **Mini** in the upper-right dashboard toolbar or choose **View → Toggle
Mini Mode**. The same window becomes a borderless card that stays on top. Drag
the header to move it or the lower-right corner to resize it. **Expand** or
**Esc** restores the full window and previous dashboard view.

Click a measurement to graph fresh readings from this visit. In **Settings**,
pick visible measurements and optionally set local visual thresholds; they
don't change the Owlet alarms. On Windows the pin button tells you how to use
Task View's **Show this window on all desktops** setting.

The card shows the selected sock's oxygen, heart rate, battery, reading age and
latest recent dashboard notification. It also works with older connected
servers that support the authenticated accounts, devices, readings and
notifications APIs, using the same signed-in session.

Missing, stale, or historical readings are not shown as current vitals. The
notification strip is supplementary and does not add a new alarm, sound, or
delivery path. Keep using the Owlet app and base station.

## Windows notification area

Closing the desktop window keeps it running in the Windows tray by default.
The first close-to-tray shows a Windows notification. Right-click the tray
icon to **Open Owlet Dashboard**, turn off **Keep running when closed**, or
**Quit Owlet Dashboard**. Quit stops the local collector if the app owns it.
There is no auto-start at sign-in.

While hidden, the native app checks new dashboard alerts for the selected
account (or the sole connected account), using the existing signed-in session.
This does not depend on a hidden WebView timer. Stale or already-read alerts
are not replayed. Closing does not change your alert settings or make
notifications available while Windows is asleep, signed out, or offline.
Owlet's own alerting remains separate.

## Build on macOS

On an Apple Silicon Mac with the Xcode command-line tools, Rust, Python 3.12,
and Node installed, run from the repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install . pyinstaller
bash desktop/build-sidecar-macos.sh
cd desktop/src-tauri
npx --yes @tauri-apps/cli@^2 icon ../../app/static/icon-512.png
npx --yes @tauri-apps/cli@^2 build --bundles app
```

This is a local build recipe, not a signed public download. The sidecar keeps data
under `~/Library/Application Support/Owlet Dashboard`. Connect to the existing
server to use it as a viewer; don't run another collector for the same Owlet login.
The Mac build does not use the Windows update feed. Sign and notarize a public
Mac release separately.


### Test the branch without touching your Owlet account

Run `owlet-dashboard-desktop.exe --sample-data` (alias `--test`) to start
only the synthetic dashboard, on localhost:8878. On macOS use
`open -n -a "Owlet Dashboard" --args --sample-data`. Quit and start normally
to return to live mode. A sample-only launch does not reuse a live sidecar,
open its database, run in the tray, or start the desktop updater.


The **Desktop build check** runs the native executable against a temporary
loopback fixture with no Owlet credentials. On Windows it checks the actual
topmost flag and confirms that the same OS window shrinks and restores. On
macOS it checks app launch and the WebView's compact and restored dimensions;
it does not prove macOS window stacking, fullscreen or Spaces behavior.

Use an isolated test machine or VM for either **test app** artifact. The
Windows ZIP is portable (keep the two executables together), not an installer;
the Mac bundle is an ad-hoc signed test app, not a notarized distribution.

To try the Apple Silicon test bundle, unpack the GitHub artifact and the ZIP
inside it. From the folder containing the extracted app, run:

```bash
open -n "./Owlet Dashboard.app" --args --sample-data
```

Click **Mini**, try a live chart, then click **Expand** and quit the app. The
Windows cross-desktop pin and tray controls are not part of the Mac build.
The hosted smoke test covers launch and compact/restore; always-on-top behavior
alongside real apps and behavior across Spaces still need a physical Mac check.
These do not use the production updater. Do not run them beside a production
desktop collector: the normal app name and default local port are shared.
For a real-window UI check without reading live data, run this from a branch
checkout on an isolated machine:

```text
python desktop/ci/smoke_mini.py /path/to/desktop-executable
```

The harness refuses to start if the desktop port is in use. It does not change
the deployed server or use Owlet data. Pass `--legacy` to test the fallback for
an older connected server.
