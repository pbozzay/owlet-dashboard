# Owlet Dashboard

The missing Owlet desktop app — an **unofficial**, open-source, provided-as-is history
collector and dashboard for Owlet Dream Sock / Smart Sock data. Not affiliated with or
endorsed by Owlet Baby Care.

Owlet Dashboard stores local historical vitals from the unofficial Owlet cloud API and shows oxygen, heart-rate, movement, and sleep/wake trends in a private web dashboard. It is designed for parents who want retrospective history beyond the short recent window shown in the Owlet app.

The Owlet app only exposes a short recent window. This server polls Owlet's unofficial cloud API via [`pyowletapi`](https://pypi.org/project/pyowletapi/), stores readings locally, and serves a simple historical dashboard.

> Safety note: this is for retrospective trend viewing only. Do **not** use it as a medical alerting system or as a replacement for the Owlet app/base station.

## Baby profile settings

The dashboard imports available name, birth date, and gender from the Owlet account
profile API when an account connects. One profile is selected automatically; if
there are several, choose the correct child under **Settings → Baby**.

You can still edit the name, date of birth, and she/he/they pronouns yourself.
Manual edits take precedence and survive **Refresh from Owlet**. Choose
**Use Owlet details instead of my edits** to clear those overrides. Missing or
unavailable profile data never prevents live readings from being collected.

## Screenshots

**Today** — live vitals with personal baselines, touch/drag/zoom charts, sleep at a glance,
and one-tap supplemental-O₂ logging:

![Today page](docs/screenshots/today.png)

| **Tonight** — the narrative night report | **Rhythms** — the pattern reader |
| --- | --- |
| ![Tonight page](docs/screenshots/tonight.png) | ![Rhythms page](docs/screenshots/rhythms.png) |

## Try it in two minutes — the Windows app

The fastest way in: **[download the desktop app from the releases
page](https://github.com/pbozzay/owlet-dashboard/releases/latest)**, run the installer.
On first launch it asks how you want to use it — no account, nothing to configure:

![The first-launch chooser](docs/screenshots/launcher.png)

There are three ways to run Owlet Dashboard, and the app can be any of them:

- **Standalone app — _Collect on this PC._** The app polls Owlet and stores everything
  locally (`%LOCALAPPDATA%\owlet-dashboard`), no server needed. The catch: it only
  records **while the app is open and the PC is awake**, so a closed laptop or sleeping
  PC leaves gaps in the full-detail data. Next time it runs, [history backfill](#history-backfill)
  fills them with Owlet's 10-minute averages. Great for trying it out or for travel.
- **Always-on server — the [Docker/Unraid deployment](#run-with-docker-recommended).** Runs 24/7
  and never sleeps, so you get gapless history. Reach it from any browser.
- **Connected viewer app — _Connect to a live server._** Point the desktop app at your
  always-on server's URL and it becomes a pure **viewer**: full 24/7 history, nothing
  lost when your PC sleeps, and **native Windows toast alerts** on your machine — without
  running a second collector. This is the best of both worlds if you already run the
  server.

Only run one collector per Owlet login: two collectors refresh the same Owlet token and
sign each other out. So if you have the server, use **Connect to a live server** rather
than _Collect on this PC_. You can switch modes anytime from the window's **Instance** menu.

Prefer to compile it yourself? Build steps live in
[`desktop/README.md`](desktop/README.md) (PyInstaller sidecar + Tauri shell).

## What it stores

Each poll stores:

- timestamp
- device serial
- heart rate
- oxygen saturation / SpO₂
- movement
- sleep state, when available
- battery
- skin temperature, when available
- raw normalized payload for future fields

## History backfill

The live feed only remembers the last few minutes, so time the collector was off used to be
lost. Owlet's own app draws its History screen from separate services that keep **10-minute
averages** of heart rate, SpO₂ and movement, plus minute-by-minute sleep states, for weeks.
Each collector now pulls those about a minute after it starts, then once a day:

**Settings → Device → Fill gaps from Owlet history** is on by default for each
linked account. Turning it off cancels its pending import and keeps existing data.
The status shows the last check and whether history was imported, already covered
by live readings, unavailable, or could not be fetched. `HISTORY_BACKFILL=false`
disables automatic imports for the entire server after restart and disables the
account toggles. The explicit command-line import below remains a manual action.

Empty responses do not mark the initial scan complete. Live readings take priority
even if they arrive during or after an import; adjacent averaged rows are removed.

- The first run reaches back `HISTORY_BACKFILL_DAYS` (default 365). Later runs refresh
  the last week, or the time since the last successful run plus overlap after a longer
  outage, capped at `HISTORY_BACKFILL_DAYS`. An increased lookback triggers a full rescan
  before returning to daily refreshes; the largest lookback already covered is remembered,
  so lowering and re-raising the setting does not rescan twice. Existing explicit
  settings are respected. Sleep requests use the account's explicit IANA timezone, or its
  stored UTC offset when the zone is left on "Auto"; imported timestamps remain UTC.
- Choose the correct child under **Settings → Baby** before backfilling. No profile
  means no import; the first child in an account is never assumed. If you need to
  change children after importing, remove the old backfilled rows first with the
  account-scoped `--remove` command below. Live readings are kept.
- Each window is stored as **one reading per minute** carrying the window's averages and
  that minute's sleep state, so the charts draw continuous (stepped) lines rather than dots.
  The window's min/max and sample count go in `raw_json`.
- Backfilled rows are tagged `raw_json.source = "owlet_history_backfill"`. They never replace
  a live reading, and minutes with live data in the same or an adjacent minute are skipped, so
  full-detail data always wins. Re-runs update earlier backfilled minutes in place and never
  delete older nights.
- Sign-in reuses the stored Firebase refresh token: no password, and the live Ayla session is
  untouched, so it does not count as a second collector.
- A run that fails (Owlet outage, rate limit) is retried within the hour, not the next day.

| Setting | Default | |
| --- | --- | --- |
| `HISTORY_BACKFILL` | `true` | set `false` to turn it off |
| `HISTORY_BACKFILL_DAYS` | `365` | how far back the first run reaches |
| `HISTORY_BACKFILL_INTERVAL_HOURS` | `24` | how often it runs |

Run it by hand, or undo it:

```bash
python -m app.owlet_history                 # backfill every linked sock now
python -m app.owlet_history --days 30
python -m app.owlet_history --remove        # delete backfilled rows; live readings stay
python -m app.owlet_history --account 2 --remove
# in Docker (run as the app's user, so the database files stay writable by it):
docker exec -u 1000 owlet-dashboard python -m app.owlet_history
```

Caveats: these are undocumented Owlet services, so they can change. They hold averages only,
so brief SpO₂ dips inside a 10-minute window aren't visible in backfilled time, and averaged
movement rarely crosses the awake threshold, so movement-based figures run low there. It was
verified with an EU Dream Sock (the requests send `version=smartSock4`); older socks may
reject that, in which case the job logs the error and live collection carries on.

## Push notifications (optional, off by default)

The dashboard can send a Web Push notification to phones and browsers you
choose, even when the dashboard is closed. Every subscribed device gets the
device alerts: **low or critical sock battery**, **Base Station lost power**,
and **sock off** or **sock stopped reporting** (only when it lasts a minute,
and never while the sock is on its charger).
**Low-oxygen alerts** are a separate switch on each device and stay off until
you turn them on there. All of it is a convenience on top of the Owlet app,
not a replacement for it, and not a medical alarm.

To turn it on, set two variables and restart:

```bash
WEB_PUSH_ENABLED=true
WEB_PUSH_CONTACT=mailto:you@your-domain.com   # or https://your-domain.com (no path)
```

Use a real address: push services read it as the operator's contact, and Apple
answers `403 BadJwtToken` to placeholder domains such as `example.test`.

Then, on each device, open **Settings → Alerts & reports → Push notifications
on this device**, tap **Turn on**, and use **Send test** to check it.

- **iPhone / iPad (iOS 16.4+)**: add the dashboard to the Home Screen first
  (Share → Add to Home Screen) and open it from that icon. The dashboard must
  be served over HTTPS.
- **Low-oxygen alerts (optional, per device)**: under the push row, **Low-oxygen
  alerts on this device → Turn on**. That device then also gets a push when
  Owlet raises its own low-oxygen alert, and when a reading crosses the
  **Low-O₂ alert** level you chose in Settings. A push can be late or never
  arrive (no signal, a Focus mode, the push service), so keep the Owlet app
  and the Base Station alarm as your alarms; silence from the dashboard does
  not mean everything is fine. A new episode is announced at most once every
  5 minutes per sock.
- **Privacy**: notifications carry fixed, generic text ("Sock battery is low.
  Open the dashboard to check.") — never names, readings, or serial numbers.
  Subscriptions belong to the signed-in user; shared read-only links cannot
  subscribe. Signing out on a device also turns its notifications off
  (enforced on the server, so it works even from a stale page).
- **Limits**: delivery depends on Apple's/Google's/Mozilla's push services and
  on the device's notification and Focus settings, so it is best-effort. Each
  device event is announced at most once every 30 minutes per sock, and only while it
  is current (within 5 minutes). If the dashboard itself is down, it cannot
  send anything.
- **Key**: the server creates a VAPID key at `<data dir>/vapid_private.pem`
  (mode 0600) on first use. Keep it with your data backups and out of Git;
  deleting it invalidates every device's subscription. Override the location
  with `WEB_PUSH_VAPID_KEY_FILE`.
- **Turning it off**: set `WEB_PUSH_ENABLED=false` and restart. Nothing else
  changes; the `push_subscriptions` and `push_deliveries` tables are simply
  left unused.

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

## Local development

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"   # .venv/bin/... on mac/linux
.venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port 8888
```

Open:

- Sign in / sign up: <http://127.0.0.1:8888/>
- Health: <http://127.0.0.1:8888/api/health>
- All readings JSON (session required): <http://127.0.0.1:8888/api/readings>
- Recent readings JSON: <http://127.0.0.1:8888/api/readings?hours=24>
- Summary JSON: <http://127.0.0.1:8888/api/summary>

Dashboard features:

- installable PWA shell with manifest, icons, service worker, and an in-app install button
- live auto-refresh every 15 seconds with the countdown folded into the Refresh button
- first-load overlay that shows progress while readings load and charts draw, so the dashboard does not feel frozen during startup
- primary full-width vitals trace with synchronized drag/pan/zoom, plus a dotted red 85% SpO₂ reference line for spotting deeper drops
- top-bar device selector with `device=<serial>` URL filtering, compact mobile sock labels, and a one-row mobile control strip with live pulse, notification badge, O₂ challenge shortcut, battery, and refresh icon
- range, smoothing, overlay toggles, and export inside a single grouped main graph toolbar; raw points are the default, and smoothed lines keep offline/no-signal points at zero without letting them contribute to averages
- mobile defaults to a 6-hour range and uses direct horizontal touch-drag panning on time-series charts; desktop drag-select still zooms
- compact `O₂+` menu in the main graph header for creating oxygen challenges from the current graph window or manually entered times
- at-a-glance sleep card shows the current sleep/wake state with duration, while retaining 24h light/deep/awake totals underneath
- oxygen challenge tracking for marked off-oxygen windows, shown as blue chart bands and excluded from normal averages/stats
- mobile-safe oxygen challenge modal with an explicit Add new O₂ challenge form, editable start/end times, notes, delete action, per-challenge duration, avg/min O₂, avg HR, low/critical O₂ samples, sleep/awake time, and same-length prior-window comparison
- compact sleep/wake accessory strip directly under the main vitals trace with aligned time labels, time-based hover mapping, and hover-highlighted sleep-phase bands on the main chart
- optional full-height sleep/wake highlights on the main chart, with exact state windows or a "guess sleep windows" mode
- ballpark sleep/wake highlights exclude exact disconnected/no-signal spans and treat meaningful movement bursts as awake evidence
- compact O₂ trend companion chart inside the main vitals card, calculated after the primary dashboard renders, using a MACD-style 30m average vs 4h baseline signal with darker, thicker red/green bars and visible gaps across offline/missing-data periods
- synchronized horizontal time scrollbar for panning the visible window across all aligned charts, with extra history loaded behind the default range, lazy older-history loading near the left edge, and refreshes that preserve the current zoom/pan window unless the scrollbar is already at the latest edge
- grey disconnected/offline bands when Owlet reports zero-valued vitals or explicit sock disconnected/off flags, including stale nonzero vitals held during disconnects
- offline/no-signal readings are zeroed in the dashboard trace/table, kept in raw payloads for debugging, and excluded from averages, trends, and sleep analysis
- Owlet alert/notification capture for low oxygen, sock disconnect/off, heart-rate, battery, and base-power alerts emitted by Owlet/API data; measured SpO₂ dips are shown in stats/challenges/graphs but do not create notification-pane alerts
- BTC/ETH/XMR price glance powered by CoinGecko, plus an optional hidden-by-default BTC price overlay on the main vitals chart
- "today at a glance" latest vitals card plus top-bar battery indicator with percent and remaining-time tooltip when available
- breathing trend card comparing recent vs prior oxygen averages
- sleep/awake estimate using Owlet sleep-state codes (`1=awake`, `8=light sleep`, `15=deep sleep`)
- 5m/15m/30m/1h/6h/12h/daily drill-down averages for oxygen, HR, sleep, and awake time
- compact mobile layout with true fixed modals for notifications and oxygen challenges
- click a row to inspect that normalized reading
- CSV download for the current filtered view

Analytics endpoints:

- Insights: <http://127.0.0.1:8888/api/insights?hours=24>
- Hourly rollups: <http://127.0.0.1:8888/api/rollups?bucket=hour&hours=24>
- Daily rollups: <http://127.0.0.1:8888/api/rollups?bucket=day&hours=168>
- Notifications: <http://127.0.0.1:8888/api/notifications?hours=24>
- Oxygen challenges: <http://127.0.0.1:8888/api/oxygen-challenges?hours=24>
- Compact widget JSON: <http://127.0.0.1:8888/api/widget?hours=24>

The same compact widget payload is available on the tokenized share path at `/share/<token>/api/widget?hours=24`. iOS PWAs cannot create native Home Screen or Lock Screen widgets, but apps like Widgy or Scriptable can poll this JSON URL for a private glanceable widget.

## Internet access

Any HTTPS reverse proxy works; every page requires sign-in, so exposure is gated by
the app's own auth. Deployment notes live in [`docs/deployment.md`](docs/deployment.md).

## Run tests

```bash
.venv/Scripts/python -m pytest -q   # .venv/bin/... on mac/linux
```

## Built with

Credit to the open-source libraries this project stands on:

- [FastAPI](https://fastapi.tiangolo.com/) + [Uvicorn](https://www.uvicorn.org/) — web framework and ASGI server
- [pyowletapi](https://pypi.org/project/pyowletapi/) — unofficial Owlet cloud client
- [aiosqlite](https://github.com/omnilib/aiosqlite) — async SQLite storage
- [Pydantic](https://docs.pydantic.dev/) + [pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/) — models and configuration
- [Chart.js](https://www.chartjs.org/) + [chartjs-plugin-zoom](https://www.chartjs.org/chartjs-plugin-zoom/latest/) + [Hammer.js](https://hammerjs.github.io/) — charts with drag/pan/zoom
- [argon2-cffi](https://argon2-cffi.readthedocs.io/) — password hashing
- [pytest](https://docs.pytest.org/) + [HTTPX](https://www.python-httpx.org/) + [Ruff](https://docs.astral.sh/ruff/) — tests and linting

## Notes on Owlet API fragility

Owlet has no documented public API for this. This project intentionally isolates the unofficial dependency in `app/owlet_client.py`, so if Owlet changes auth/endpoints, the storage/API/dashboard should remain intact and only the adapter should need updates.

Libraries I checked while scaffolding:

- `pyowletapi` — current PyPI package, used here.
- `jlamendo/ha-sensor.owlet` — Home Assistant integration using the modern API.
- `hmostafa17/owlet-dream-logger` — real-time logger/dashboard with more aggressive reconnect logic.
- `edfincham/owlet-sock-scraper` — Go + Postgres + Grafana approach.

## Next improvements

- Retention/downsampling job so cold rollup computes stay fast as readings grow.
- Add daily sleep rollups in a `sessions` table.
- Add CSV export endpoint.
- Add Grafana/Prometheus option if you want more powerful charts.
