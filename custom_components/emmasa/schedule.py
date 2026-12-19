"""Adaptive polling scheduler, arrival-time learner, and persistence for EMMASA."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN

STORAGE_VERSION: Final = 1
STORAGE_KEY_PREFIX: Final = f"{DOMAIN}_schedule"

MAX_ARRIVAL_SAMPLES: Final = 7
MAX_UNBIASED_POLL_GAP: Final = timedelta(hours=2, minutes=15)

COLD_START_TARGET_LAG: Final = timedelta(hours=28)
ACTIVE_WINDOW_MAX_LAG: Final = timedelta(hours=42)
ACTIVE_WINDOW_POLL_INTERVAL: Final = timedelta(hours=1)

LEARNED_LEAD_TIME: Final = timedelta(minutes=30)
LEARNED_ACTIVE_WINDOW_DURATION: Final = timedelta(hours=6)
FRESH_BATCH_MAX_LAG: Final = timedelta(hours=20)
EARLY_HIT_ADVANCE_THRESHOLD: Final = timedelta(hours=6)
EARLY_HIT_SHIFT_MINUTES: Final = 30

MIN_REST_INTERVAL: Final = timedelta(hours=1)
MAX_REST_INTERVAL: Final = timedelta(hours=24)
MIN_WAKE_INTERVAL: Final = timedelta(minutes=5)
MAX_JITTER_SECONDS: Final = 15 * 60

RETRY_BACKOFF_MINUTES: Final[tuple[int, ...]] = (15, 30, 60, 120)
TRANSIENT_FAILURE_GRACE_ATTEMPTS: Final = 2

_MINUTES_PER_DAY: Final = 1440


def deterministic_jitter_seconds(contract_id: str) -> int:
    """Return a stable per-contract jitter offset in [0, MAX_JITTER_SECONDS]."""
    digest = hashlib.sha256(contract_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % (MAX_JITTER_SECONDS + 1)


def circular_median_minute_of_day(minutes: Sequence[int]) -> int | None:
    """Compute the circular median minute-of-day in [0, 1439] handling midnight wrap."""
    if not minutes:
        return None
    vals = sorted(minute % _MINUTES_PER_DAY for minute in minutes)
    count = len(vals)
    if count == 1:
        return vals[0]

    gaps = [vals[idx + 1] - vals[idx] for idx in range(count - 1)]
    gaps.append(vals[0] + _MINUTES_PER_DAY - vals[-1])
    max_gap_idx = max(range(count), key=lambda idx: gaps[idx])

    start_idx = (max_gap_idx + 1) % count
    unwrapped: list[int] = []
    for offset in range(count):
        raw_val = vals[(start_idx + offset) % count]
        if offset > 0 and raw_val < unwrapped[-1]:
            raw_val += _MINUTES_PER_DAY
        unwrapped.append(raw_val)

    median_val = (unwrapped[(count - 1) // 2] + unwrapped[count // 2]) // 2
    return median_val % _MINUTES_PER_DAY


def format_minute_of_day_utc(minute: int | None) -> str | None:
    """Format a UTC minute-of-day integer as HH:MMZ."""
    if minute is None:
        return None
    normalized = minute % _MINUTES_PER_DAY
    return f"{normalized // 60:02d}:{normalized % 60:02d}Z"


def compute_retry_delay(consecutive_failures: int, max_interval: timedelta) -> timedelta:
    """Return capped exponential retry backoff for transient failures."""
    idx = min(max(consecutive_failures - 1, 0), len(RETRY_BACKOFF_MINUTES) - 1)
    return min(timedelta(minutes=RETRY_BACKOFF_MINUTES[idx]), max_interval)


def _parse_iso_utc(raw: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string into an aware UTC datetime."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


@dataclass(slots=True)
class ContractScheduleState:
    """Persisted arrival-time observations for a single water supply contract."""

    arrival_minutes_utc: list[int] = field(default_factory=list)
    last_poll_utc: datetime | None = None
    last_reading_utc: datetime | None = None
    consecutive_early_hits: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize schedule state to a JSON-compatible dictionary."""
        return {
            "arrival_minutes_utc": list(self.arrival_minutes_utc),
            "last_poll_utc": self.last_poll_utc.isoformat() if self.last_poll_utc else None,
            "last_reading_utc": (
                self.last_reading_utc.isoformat() if self.last_reading_utc else None
            ),
            "consecutive_early_hits": self.consecutive_early_hits,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> ContractScheduleState:
        """Deserialize schedule state defensively from persisted JSON data."""
        if not isinstance(raw, dict):
            return cls()

        raw_minutes = raw.get("arrival_minutes_utc")
        minutes = (
            [
                item % _MINUTES_PER_DAY
                for item in raw_minutes
                if isinstance(item, int) and not isinstance(item, bool)
            ][-MAX_ARRIVAL_SAMPLES:]
            if isinstance(raw_minutes, list)
            else []
        )

        raw_early = raw.get("consecutive_early_hits", 0)
        early_hits = (
            max(raw_early, 0)
            if isinstance(raw_early, int) and not isinstance(raw_early, bool)
            else 0
        )

        return cls(
            arrival_minutes_utc=minutes,
            last_poll_utc=_parse_iso_utc(raw.get("last_poll_utc")),
            last_reading_utc=_parse_iso_utc(raw.get("last_reading_utc")),
            consecutive_early_hits=early_hits,
        )

    def record_poll(self, now_utc: datetime, reading_utc: datetime | None) -> None:
        """Update arrival-time observations after a successful poll."""
        if (
            reading_utc is not None
            and self.last_reading_utc is not None
            and reading_utc > self.last_reading_utc
        ):
            if self.last_poll_utc is not None:
                gap = now_utc - self.last_poll_utc
                if timedelta(0) < gap <= MAX_UNBIASED_POLL_GAP:
                    midpoint = self.last_poll_utc + gap / 2
                    self.arrival_minutes_utc.append(midpoint.hour * 60 + midpoint.minute)
                    self.arrival_minutes_utc = self.arrival_minutes_utc[-MAX_ARRIVAL_SAMPLES:]
                    self.consecutive_early_hits = 0
                elif self.arrival_minutes_utc:
                    self._handle_censored_early_hit()
            elif self.arrival_minutes_utc:
                self._handle_censored_early_hit()
        else:
            self.consecutive_early_hits = 0

        self.last_poll_utc = now_utc
        if reading_utc is not None and (
            self.last_reading_utc is None or reading_utc > self.last_reading_utc
        ):
            self.last_reading_utc = reading_utc

    def _handle_censored_early_hit(self) -> None:
        """Shift the learned median earlier after repeated early hits across long gaps."""
        self.consecutive_early_hits += 1
        if self.consecutive_early_hits >= 2:
            current_med = circular_median_minute_of_day(self.arrival_minutes_utc)
            if current_med is not None:
                shifted = (current_med - EARLY_HIT_SHIFT_MINUTES) % _MINUTES_PER_DAY
                self.arrival_minutes_utc.append(shifted)
                self.arrival_minutes_utc = self.arrival_minutes_utc[-MAX_ARRIVAL_SAMPLES:]
            self.consecutive_early_hits = 0


@dataclass(slots=True, frozen=True)
class ScheduleDecision:
    """Scheduling decision returned for a contract after a poll."""

    delay: timedelta
    phase: str
    learned_arrival_utc: str | None
    samples_count: int


def compute_adaptive_delay(
    contract_id: str,
    state: ContractScheduleState,
    now_utc: datetime,
    reading_utc: datetime | None,
    fallback_interval: timedelta,
) -> ScheduleDecision:
    """Compute the next adaptive poll delay for a contract."""
    samples = len(state.arrival_minutes_utc)
    if reading_utc is None:
        return ScheduleDecision(fallback_interval, "no_telemetry", None, samples)

    lag = max(now_utc - reading_utc, timedelta(0))
    jitter = timedelta(seconds=deterministic_jitter_seconds(contract_id))
    learned_min = circular_median_minute_of_day(state.arrival_minutes_utc)
    learned_str = format_minute_of_day_utc(learned_min)

    if learned_min is not None:
        today_target = now_utc.replace(
            hour=learned_min // 60,
            minute=learned_min % 60,
            second=0,
            microsecond=0,
        )
        wake_today = today_target - LEARNED_LEAD_TIME + jitter
        next_wake = wake_today if wake_today > now_utc else wake_today + timedelta(days=1)
        prev_wake = next_wake - timedelta(days=1)

        if lag < FRESH_BATCH_MAX_LAG:
            if (next_wake - now_utc) < EARLY_HIT_ADVANCE_THRESHOLD:
                next_wake += timedelta(days=1)
            delay = min(max(next_wake - now_utc, MIN_REST_INTERVAL), MAX_REST_INTERVAL)
            return ScheduleDecision(delay, "learned_rest", learned_str, samples)

        if (now_utc - prev_wake) <= LEARNED_ACTIVE_WINDOW_DURATION and lag < ACTIVE_WINDOW_MAX_LAG:
            return ScheduleDecision(ACTIVE_WINDOW_POLL_INTERVAL, "learned_window", learned_str, samples)

        if lag >= ACTIVE_WINDOW_MAX_LAG:
            delay = min(fallback_interval, max(next_wake - now_utc, MIN_REST_INTERVAL))
            return ScheduleDecision(delay, "outage_backoff", learned_str, samples)

        delay = min(max(next_wake - now_utc, MIN_WAKE_INTERVAL), MAX_REST_INTERVAL)
        return ScheduleDecision(delay, "learned_rest", learned_str, samples)

    if lag < COLD_START_TARGET_LAG:
        target_wake = reading_utc + COLD_START_TARGET_LAG + jitter
        delay = min(max(target_wake - now_utc, MIN_REST_INTERVAL), MAX_REST_INTERVAL)
        return ScheduleDecision(delay, "cold_rest", None, 0)

    if lag < ACTIVE_WINDOW_MAX_LAG:
        return ScheduleDecision(ACTIVE_WINDOW_POLL_INTERVAL, "cold_window", None, 0)

    return ScheduleDecision(fallback_interval, "outage_backoff", None, 0)


class EmmasaScheduleStore:
    """Persist per-contract adaptive schedule state in Home Assistant .storage."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[dict[str, Any]] = Store(
            hass,
            STORAGE_VERSION,
            f"{STORAGE_KEY_PREFIX}_{entry_id}",
        )

    async def async_load(self) -> dict[str, ContractScheduleState]:
        """Load persisted schedule states keyed by contract UUID."""
        raw = await self._store.async_load()
        if not isinstance(raw, dict):
            return {}
        contracts = raw.get("contracts")
        if not isinstance(contracts, dict):
            return {}
        return {
            str(contract_id): ContractScheduleState.from_dict(state_raw)
            for contract_id, state_raw in contracts.items()
        }

    async def async_save(self, states: dict[str, ContractScheduleState]) -> None:
        """Persist schedule states keyed by contract UUID."""
        await self._store.async_save(
            {"contracts": {cid: st.to_dict() for cid, st in states.items()}}
        )
