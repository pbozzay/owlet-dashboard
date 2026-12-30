# History backfill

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
- If the EU profile-list endpoint answers HTTP 500, the dashboard tries the authenticated
  account's services list and only accepts one unambiguous profile associated with the
  connected sock (or the account's latest live sock for a manual refresh/import).
  This recovers the profile identity, not missing baby metadata. Other regions/errors
  do not use this fallback, and a conflicting saved selection is not silently changed.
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

