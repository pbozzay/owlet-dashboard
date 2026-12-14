# Owlet Dashboard

A private, self-hosted dashboard and desktop app for Owlet Dream Sock and Smart Sock.
See live readings, keep your own history, and explore sleep and oxygen trends beyond the recent view in the Owlet app.

> Unofficial and not endorsed by Owlet. Use the official Owlet app and base station for alarms. This dashboard is not a medical monitor.

## What you can do

- **Keep vitals in view.** Mini Mode is a compact, movable, always-on-top window with live oxygen, heart rate, battery, and recent notifications. Click a tile for its live graph. On Windows you can pin Mini across virtual desktops.
- **See patterns over time.** Pan and zoom live and historical readings, compare oxygen trends, and explore sleep timing in Rhythms. Five-minute through daily summaries let you start broad and drill down.
- **Keep collecting when you step away.** Run the server on Docker/Unraid, or let the Windows app keep running in the tray. Use the desktop app as a viewer if you already have a collector.
- **Catch up after downtime.** History backfill imports Owlet's older averages where available without replacing higher-resolution live readings.

### Mini Mode

Use **Mini** in the dashboard toolbar. The window starts at the bottom right, remembers where you move it, and can be resized. The gear lets you choose tiles and local visual thresholds. A red tint stays inside the card while a fresh oxygen reading is low and clears when it recovers. Use **Expand** to go back.

![Owlet Mini Mode showing sample oxygen, heart rate, and battery](docs/screenshots/mini-mode.png)

## Try it without an Owlet account

In the desktop app choose **Try with sample data**, or use **Instance → Switch server…**.
You get two weeks of sample history, a live simulated feed, and controls for oxygen dips, low battery, disconnects, and recovery.

To launch directly into a disposable sample session:

```powershell
.\owlet-dashboard-desktop.exe --sample-data
```

`--test` is an alias. On macOS: `open -n -a "Owlet Dashboard" --args --sample-data`.
The flag starts only the sample server on loopback port 8878, with no Owlet API calls, live database, or system alerts. Quit and relaunch without the flag to return to your usual setup.

## Run with real data

- **Desktop:** [Download the latest release](https://github.com/pbozzay/owlet-dashboard/releases/latest) and choose **Collect on this PC**, or **Connect to a live server**. A sleeping or powered-off PC cannot collect.
- **Docker/Unraid:** Use the setup below for an always-on collector, then open it in a browser, install the web app, or connect from the desktop viewer.

Run only one collector per Owlet login; two collectors can sign each other out. If needed, pick the correct child in **Settings → Baby** before importing any history. Manual profile edits take precedence over imported details.

### Main dashboard

![Today page with live vitals and charts](docs/screenshots/today.png)

[See the Tonight report](docs/screenshots/tonight.png) · [See sleep rhythms](docs/screenshots/rhythms.png)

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

## Roadmap

- Opt-in Web Push for phone notifications.
- Configurable retention and downsampling, and reusable daily sleep rollups.
- CSV API endpoint and optional Prometheus/Grafana metrics.
