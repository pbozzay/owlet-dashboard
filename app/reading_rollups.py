"""Threshold-independent, mergeable UTC reading aggregates (schema v1).

Durations are estimates anchored to the earlier observation, not clock-window
coverage or episode counts. This preserves existing Rhythms behavior. The
source, offline and challenge partitions keep the view's filters reversible.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.analytics import _duration_to_next
from app.models import OwletReading
from app.oxygen_challenges import reading_in_any_period
from app.quality import is_offline_reading

STATS_VERSION = 1
FIVE_MINUTES = timedelta(minutes=5)
MEASURES = (
    "heart_rate",
    "oxygen_saturation",
    "battery",
    "movement",
    "skin_temperature",
    "signal_strength",
    "battery_minutes",
    "movement_bucket",
    "oxygen_10_av",
)
DISTRIBUTIONS = ("oxygen_saturation", "movement")


@dataclass
class ReadingStats:
    """Per-measure non-null count, sum, min and max, plus exact-value histograms."""

    samples: int = 0
    seconds: int = 0
    routine_seconds: int = 0
    measures: dict[str, list] = field(default_factory=dict)
    # Each value maps to [count, seconds, routine_seconds].
    distributions: dict[str, dict[float, list[int]]] = field(default_factory=dict)
    # Each observed state maps to [seconds, routine_seconds].
    sleep: dict[str, list[int]] = field(default_factory=dict)

    def _add_measure(self, name: str, value: float) -> None:
        stat = self.measures.get(name)
        if stat is None:
            self.measures[name] = [1, value, value, value]
        else:
            stat[0] += 1
            stat[1] += value
            stat[2] = min(stat[2], value)
            stat[3] = max(stat[3], value)

    def add(self, reading: OwletReading, seconds: int, routine_seconds: int) -> None:
        self.samples += 1
        self.seconds += seconds
        self.routine_seconds += routine_seconds
        for name in MEASURES:
            value = getattr(reading, name)
            if value is not None:
                self._add_measure(name, value)
        # The sensor's zero/negative temperature is not a valid measurement.
        temp = reading.skin_temperature
        if temp is not None and temp > 0:
            self._add_measure("positive_skin_temperature", temp)
        for name in DISTRIBUTIONS:
            value = getattr(reading, name)
            if value is not None:
                counts = self.distributions.setdefault(name, {}).setdefault(value, [0, 0, 0])
                counts[0] += 1
                counts[1] += seconds
                counts[2] += routine_seconds
        if reading.sleep_state is not None:
            durations = self.sleep.setdefault(str(reading.sleep_state), [0, 0])
            durations[0] += seconds
            durations[1] += routine_seconds

    def merge(self, other: ReadingStats) -> None:
        self.samples += other.samples
        self.seconds += other.seconds
        self.routine_seconds += other.routine_seconds
        for name, values in other.measures.items():
            stat = self.measures.get(name)
            if stat is None:
                self.measures[name] = values.copy()
            else:
                stat[0] += values[0]
                stat[1] += values[1]
                stat[2] = min(stat[2], values[2])
                stat[3] = max(stat[3], values[3])
        for name, distribution in other.distributions.items():
            merged = self.distributions.setdefault(name, {})
            for value, counts in distribution.items():
                dest = merged.setdefault(value, [0, 0, 0])
                for index in range(3):
                    dest[index] += counts[index]
        for state, durations in other.sleep.items():
            dest = self.sleep.setdefault(state, [0, 0])
            dest[0] += durations[0]
            dest[1] += durations[1]

    def encode(self) -> dict:
        # Numeric keys become JSON strings; use numeric pairs to preserve exact values.
        return {
            "samples": self.samples,
            "seconds": self.seconds,
            "routine_seconds": self.routine_seconds,
            "measures": self.measures,
            "distributions": {
                name: list(values.items()) for name, values in self.distributions.items()
            },
            "sleep": self.sleep,
        }

    @classmethod
    def decode(cls, data: dict) -> ReadingStats:
        return cls(
            samples=data["samples"],
            seconds=data["seconds"],
            routine_seconds=data["routine_seconds"],
            measures=data["measures"],
            sleep=data["sleep"],
            distributions={name: dict(values) for name, values in data["distributions"].items()},
        )

    def mean(self, name: str) -> float | None:
        stat = self.measures.get(name)
        return None if stat is None else stat[1] / stat[0]

    def seconds_below(self, name: str, threshold: float, *, routine: bool = False) -> int:
        return sum(
            counts[2 if routine else 1]
            for value, counts in self.distributions.get(name, {}).items()
            if value < threshold
        )


# Source, offline, in an oxygen challenge. Device-specific coverage still uses
# raw data, since filtering devices can also change the next-observation rule.
Partition = tuple[str, bool, bool]
StatsWindow = dict[str, dict[Partition, ReadingStats]]


def summarize_readings(
    readings: list[OwletReading], intervals: list[tuple[datetime, datetime]]
) -> StatsWindow:
    challenged = [reading_in_any_period(row, intervals) for row in readings]
    routine_index = 0
    routine = (
        readings if not intervals else [row for i, row in enumerate(readings) if not challenged[i]]
    )
    buckets: StatsWindow = {}
    last_start: datetime | None = None
    last_end: datetime | None = None
    parts: dict[Partition, ReadingStats] = {}
    for i, row in enumerate(readings):
        at = row.recorded_at
        if last_start is None or last_end is None or not last_start <= at < last_end:
            # Input comes from UTC-normalized source rows.
            utc = at.astimezone(UTC)
            last_start = utc.replace(minute=(utc.minute // 5) * 5, second=0, microsecond=0)
            last_end = last_start + FIVE_MINUTES
            parts = buckets.setdefault(last_start.isoformat(), {})
        source = row.raw.get("source")
        source = source if isinstance(source, str) and source else "live"
        key = (source, is_offline_reading(row), challenged[i])
        if key not in parts:
            parts[key] = ReadingStats()
        seconds = _duration_to_next(readings, i)
        if challenged[i]:
            routine_seconds = 0
        else:
            routine_seconds = (
                seconds if not intervals else _duration_to_next(routine, routine_index)
            )
            routine_index += 1
        parts[key].add(row, seconds, routine_seconds)
    return buckets


def encode_window(window: StatsWindow) -> dict:
    return {
        "version": STATS_VERSION,
        "buckets": {
            key: [
                [source, offline, challenge, stat.encode()]
                for (source, offline, challenge), stat in parts.items()
            ]
            for key, parts in window.items()
        },
    }


def decode_window(payload: dict) -> StatsWindow:
    return {
        key: {
            (source, offline, challenge): ReadingStats.decode(stat)
            for source, offline, challenge, stat in parts
        }
        for key, parts in payload["buckets"].items()
    }


def combine_buckets(window: StatsWindow, minutes: int) -> StatsWindow:
    """Combine aligned base buckets into epoch-aligned multiples of five minutes."""
    if minutes <= 0 or minutes % 5:
        raise ValueError("Bucket length must be a positive multiple of five minutes")
    if minutes == 5:
        return window
    interval = timedelta(minutes=minutes)
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    merged: StatsWindow = {}
    for key, parts in window.items():
        start = (epoch + ((datetime.fromisoformat(key) - epoch) // interval) * interval).isoformat()
        grouped = merged.setdefault(start, {})
        for partition, stat in parts.items():
            if partition not in grouped:
                grouped[partition] = ReadingStats()
            grouped[partition].merge(stat)
    return merged
