# Owlet Dashboard

See live readings, keep your own history, and explore sleep and oxygen trends from an Owlet Dream Sock or Smart Sock.

**Run it as a desktop app or a web service.** The Windows app can collect on your PC without a separate server. Or [self-host the Owlet Dashboard server](#run-with-docker-recommended) on Docker, Unraid, or an always-on computer. That server collects the readings and serves the same dashboard in any browser. On your phone, you can install that dashboard as a web app (PWA).

| Windows desktop app | Self-hosted web app on iPhone |
| :---: | :---: |
| <img src="docs/screenshots/owlet-desktop-workflow.gif" width="620" alt="Windows desktop workflow with the dashboard shrinking to Mini Mode with sample vitals updating while the user works and switches desktops."> | <img src="docs/screenshots/owlet-mobile-workflow.gif" width="205" alt="iPhone workflow from opening the dashboard in Safari, installing it on the Home Screen, watching sample vitals update, and receiving an illustrated low-battery notification."> |

<sub>The readings update from a simulated feed. The Windows workspace and desktop switch are composited. The iPhone system screens show an illustrated low-battery notification using the app’s actual alert text.</sub>

**Choose how you run it:**

- **Standalone desktop app:** Install on Windows and collect directly on your PC. No Docker or separate server needed. Try the sample dashboard before connecting a sock.
- **Self-hosted web app:** Run the server on Docker/Unraid or an always-on computer you control. Open it in a browser on any device, or install it on your phone’s Home Screen as a web app (PWA). There’s no public sign-up site.
- **Both together:** Connect the desktop app to your self-hosted server to get Mini Mode without starting a second collector.

> Unofficial and not endorsed by Owlet. Use the official Owlet app and base station for alarms. This dashboard is not a medical monitor.

## Features

- **Mini Mode:** A borderless, always-on-top card for live oxygen, heart rate, and battery. Drag or resize it, click a tile for its live graph, or pin it across Windows virtual desktops. It remembers where you left it.
- **Live dashboard:** Watch vitals and battery, pan and zoom synchronized charts, distinguish offline gaps from actual readings, and export filtered readings as CSV. For the complete stored history, use the [authenticated CSV export API](docs/development.md).
- **Mobile web app (PWA):** Open your self-hosted dashboard on a phone or tablet. A one-time tip after sign-in shows how to add it to your Home Screen.
- **Optional Web Push:** Enable [Web Push](docs/web-push.md) on your server. The installed mobile app walks you through **Enable alerts → Send test → Configure notifications**. On a supported desktop browser, opt in from **Settings → Alerts & reports** without installing anything. Choose battery, base-station power, Owlet oxygen, and monitoring interruption alerts per device. Keep Owlet's own alerts enabled.
- **Sleep and oxygen trends:** **Tonight** distinguishes five-minute blocks with live oxygen readings from blocks available only in Owlet history. Use **Rhythms** to compare sleep patterns across days. Drill into time buckets from five minutes to a day, or mark an optional oxygen challenge to compare before and after.
- **Local history and backfill:** Keep your own SQLite history. Import older Owlet averages where available to fill gaps without replacing full-detail readings. Short dips can be lost in the imported averages.
- **Windows background mode:** Close to the tray and keep collecting while your PC stays awake. The tray can show native alerts; quit from the tray or turn background mode off in settings.
- **Multiple socks and baby profiles:** Switch between linked socks and choose which child’s history to import. The dashboard can use the profile from Owlet or your own saved name and details.
- **Sample mode, no login:** Try two weeks of sample history and a simulated live feed. Trigger a low-battery event, oxygen dip, disconnect, or recovery without using a real sock.

## Screenshots

**Mini Mode** · Choose visible tiles and visual thresholds with the gear. A fresh low-oxygen reading tints the inside red and clears when oxygen recovers. **Expand** returns to the full dashboard.

<img src="docs/screenshots/mini-mode.png" width="430" alt="Owlet Mini Mode preview with sample oxygen, heart rate, and battery">

**Today** · Follow live vitals, zoom into a dip, and see the latest sleep and battery status.

![Today dashboard with vitals and charts](docs/screenshots/today.png)

| **Tonight** · Review the night in one report | **Rhythms** · Compare sleep patterns across days |
| --- | --- |
| ![Tonight report](docs/screenshots/tonight.png) | ![Rhythms dashboard](docs/screenshots/rhythms.png) |

## Try it without an Owlet account

In the desktop app choose **Try with sample data**, or use **Instance → Switch server…**.
You get two weeks of sample history, a live simulated feed, and controls for oxygen dips, low battery, disconnects, and recovery.

![Owlet first-launch chooser](docs/screenshots/launcher.png)

To launch directly into a disposable sample session:

```powershell
.\owlet-dashboard-desktop.exe --sample-data
```

`--test` is an alias. On macOS: `open -n -a "Owlet Dashboard" --args --sample-data`.
The flag starts only the sample server on loopback port 8878, with no Owlet API calls, live database, or system alerts. Quit and relaunch without the flag to return to your usual setup.

## Run with real data

- **Desktop:** [Download the latest release](https://github.com/pbozzay/owlet-dashboard/releases/latest) and choose **Collect on this PC**, or **Connect to a live server**. A sleeping or powered-off PC cannot collect.
- **Docker/Unraid:** Use the setup below for an always-on collector, then open it in a browser, install the web app, or connect from the desktop viewer.

On your phone, visit your server’s HTTPS address. On iPhone, use **Safari → Share → Add to Home Screen**. On Android, use **Chrome → menu → Install app** (the wording can also be **Add to Home screen**).

Run only one collector per Owlet login; two collectors can sign each other out. If needed, pick the correct child in **Settings → Baby** before importing any history. Manual profile edits take precedence over imported details.

## Run with Docker (recommended)

```bash
docker run -d --name owlet-dashboard \
  -p 8888:8888 \
  -v /path/to/appdata/owlet-dashboard:/data \
  ghcr.io/pbozzay/owlet-dashboard:latest
```

Images are published to the GitHub Container Registry
(`ghcr.io/pbozzay/owlet-dashboard:latest`, rebuilt on every push to main; each build is
also tagged with its commit SHA if you want to pin one).

The container stores everything in `/data` (SQLite database + WAL). It starts as
root only long enough to make that volume writable for the runtime user, then drops
privileges. By default it runs as uid/gid `1000:1000`; set `PUID`/`PGID` to match
your host share's owner if you prefer (on **Unraid**, the appdata share is usually
`nobody:users` = `99:100`):

```bash
docker run -d --name owlet-dashboard \
  -e PUID=99 -e PGID=100 \
  -p 8888:8888 \
  -v /mnt/user/appdata/owlet-dashboard:/data \
  ghcr.io/pbozzay/owlet-dashboard:latest
```

Put your reverse proxy (nginx, Nginx Proxy Manager, ...) in front of port 8888 with
HTTPS; the app trusts `X-Forwarded-*` headers. On Unraid: add a container using the
GHCR image, map `/data` to an appdata share, map the port, and (optionally) add
`PUID=99` / `PGID=100` variables so the database files are owned by `nobody:users`.
The container fixes `/data` ownership on startup, so a fresh install initializes its
own database with no manual `chown` needed.

Open the site, create an account (the first signup adopts any data from a
pre-multi-user database), and link your Owlet login on the onboarding page. Owlet
passwords are verified once with Owlet and never stored — only access tokens.
Region options: `world` (typical US/global account) or `europe` (EU account).

## More details

- [Desktop builds, native smoke tests, and troubleshooting](desktop/README.md)
- [History backfill, settings, and manual import](docs/history-backfill.md)
- [Deployment, reverse proxy, and privacy](docs/deployment.md)
- [Local development, API reference, and tests](docs/development.md)
- [How reading rollups work](docs/reading-rollups.md)
- [Optional Web Push setup](docs/web-push.md)

## Contributors and inspiration

- [claroscuro24](https://github.com/claroscuro24) built Web Push and fixed the reconnect edge case ([#19](https://github.com/pbozzay/owlet-dashboard/pull/19)). Also authored and helped test the collector retry, Tonight coverage, and full-history CSV changes ([#22](https://github.com/pbozzay/owlet-dashboard/pull/22), [#23](https://github.com/pbozzay/owlet-dashboard/pull/23), [#24](https://github.com/pbozzay/owlet-dashboard/pull/24)).
- [CosminNechifor](https://github.com/CosminNechifor) added Owlet history backfill ([#1](https://github.com/pbozzay/owlet-dashboard/pull/1)).
- [albertominetti](https://github.com/albertominetti) contributed Rhythms resolution controls, history lookback and timezone fixes, and the rollup precompute idea ([#2](https://github.com/pbozzay/owlet-dashboard/pull/2), [#13](https://github.com/pbozzay/owlet-dashboard/pull/13), [#15](https://github.com/pbozzay/owlet-dashboard/pull/15)).
- [tthom289](https://github.com/tthom289) added the baby pronouns setting ([#4](https://github.com/pbozzay/owlet-dashboard/pull/4)).
- [petemess95](https://github.com/petemess95)'s independent Windows widget inspired Mini Mode ([#20](https://github.com/pbozzay/owlet-dashboard/pull/20)).

## Roadmap

- Configurable retention and downsampling, and reusable daily sleep rollups.
- Optional Prometheus/Grafana metrics.
