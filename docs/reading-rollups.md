# Reusable reading rollups

Rhythms is the first consumer of an account-scoped, versioned SQLite snapshot.
The collector's original readings, imports, retention, and API authorization
remain unchanged. The snapshot is a rebuildable optimization, not a source
of truth.

## Stored data

- One set of 5-minute UTC buckets, without graph labels, chosen alert
  thresholds, or a duplicate payload for each chart resolution.
- Each bucket separates the source recorded on the reading (including Owlet's
  historical averages), offline status, and oxygen-challenge membership.
  Unlabeled readings use the app's default `live` category.
- Numeric signals carry per-signal non-null count, sum, minimum and maximum.
  Oxygen and movement also retain sparse, exact-value counts and estimated
  durations. A value such as 89.9 is not rounded to 90 before comparing it
  against a threshold. Coverage and sleep-state durations stay separate.
- Durations use the existing earlier-sample attribution: a low sample five
  seconds before midnight with the next normal sample five seconds after
  midnight contributes ten estimated low seconds before midnight. No time
  is inferred for gaps over 30 minutes or after the last reading. This is
  not exact elapsed coverage inside every wall-clock window. The routine
  duration series is also retained because Rhythms excludes challenge samples
  before calculating durations.

## Reuse

An authorized backend consumer can call
`ReadingRollups(store).read_window(account_id, start, end)` with a fully saved,
5-minute-aligned UTC window, then use `combine_buckets(stats, minutes)`, or
`ReadingStats.merge()` to combine partitions of interest and calculate an
oxygen threshold it chooses. Means are weighted by the number of present
measurements, not averaged across bucket averages. A covered interval with no
readings returns an empty mapping; a missing, stale, partial, or uncovered
interval returns `None`. Read raw data for partial windows, a device-specific
duration calculation, exact episode boundaries, or missing coverage. Imported
averages cannot reconstruct dips absent from the source data.

The daily refresh becomes due at 11 a.m. in the account's time zone. It
targets 10:30 a.m. local, aligned down to the UTC half-hour grid. When the
latest reading does not yet provide the full duration lookahead, the job
uses an earlier safe cutoff and catches up on a later tick.

Rhythms adds the live tail and partial leading bucket from raw readings and
derives the existing graph fields at request time. Changes to chart thresholds
do not invalidate the summary. Historical corrections and challenge changes
do; identical history updates do not. No new public endpoint is introduced.
The prior chart-specific snapshot table is neither used nor overwritten by
this alternative, so switching back does not need a data migration.

## Local comparison

On the same 80,640 synthetic readings in a 390 px headless Chromium viewport
(three runs per branch, application restarted between cold runs, valid
SQLite snapshot), the median first-chart time was 0.38 s on PR #16 and
0.45 s on this alternative. The four chart response bodies matched
byte for byte on this fixture. Serialized snapshot payload was 1,841,545
bytes on #16 and 638,091 bytes here. These are local benchmarks, not a
physical-phone or live-account test.

### Initial build and collection

Without a saved snapshot, the graphs use the existing raw-readings fallback;
the first view does not get the saved-snapshot speedup. With 80,640 synthetic
readings, the 30-minute and 5-minute API responses took about 5 seconds when
requested together, and matched the raw reference. In one local run with
accelerated five-second sample timestamps through `insert_reading`, the
initial build took 1.9 seconds (20 completed writes overlapped it); the
incremental daily refresh took 0.25 seconds (one overlapping write). All
four resolutions matched the raw calculation after each refresh. These are
not production latency estimates. A deterministic regression also checks
that a late historical write prevents the refresh from publishing stale
stats and that a retry catches up.
