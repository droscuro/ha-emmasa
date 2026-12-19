"""Unit tests for the adaptive polling scheduler and storage helper."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from custom_components.emmasa.schedule import (
    ACTIVE_WINDOW_POLL_INTERVAL,
    MAX_ARRIVAL_SAMPLES,
    MAX_JITTER_SECONDS,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
    ContractScheduleState,
    EmmasaScheduleStore,
    _parse_iso_utc,
    circular_median_minute_of_day,
    compute_adaptive_delay,
    compute_retry_delay,
    deterministic_jitter_seconds,
    format_minute_of_day_utc,
)

from .conftest import MOCK_CONTRACT_UUID


def test_deterministic_jitter_and_formatting() -> None:
    """Jitter is stable per contract UUID and bounded; formatter handles None/wrap."""
    j1 = deterministic_jitter_seconds(MOCK_CONTRACT_UUID)
    j2 = deterministic_jitter_seconds(MOCK_CONTRACT_UUID)
    assert j1 == j2
    assert 0 <= j1 <= MAX_JITTER_SECONDS

    assert format_minute_of_day_utc(None) is None
    assert format_minute_of_day_utc(0) == "00:00Z"
    assert format_minute_of_day_utc(6 * 60 + 5) == "06:05Z"
    assert format_minute_of_day_utc(1440 + 90) == "01:30Z"


def test_circular_median_minute_of_day() -> None:
    """Circular median handles empty, single, standard, and midnight-wrapping samples."""
    assert circular_median_minute_of_day([]) is None
    assert circular_median_minute_of_day([360]) == 360
    assert circular_median_minute_of_day([300, 360, 420]) == 360
    assert circular_median_minute_of_day([300, 360, 420, 480]) == 390
    # Wrap around midnight
    assert circular_median_minute_of_day([23 * 60 + 50, 5, 10]) == 5
    assert circular_median_minute_of_day([23 * 60 + 50, 10]) == 0


def test_compute_retry_delay() -> None:
    """Retry backoff follows 15 -> 30 -> 60 -> 120 minutes capped at max_interval."""
    cap = timedelta(hours=8)
    assert compute_retry_delay(1, cap) == timedelta(minutes=15)
    assert compute_retry_delay(2, cap) == timedelta(minutes=30)
    assert compute_retry_delay(3, cap) == timedelta(minutes=60)
    assert compute_retry_delay(4, cap) == timedelta(minutes=120)
    assert compute_retry_delay(10, cap) == timedelta(minutes=120)
    assert compute_retry_delay(4, timedelta(hours=1)) == timedelta(hours=1)
    assert compute_retry_delay(0, cap) == timedelta(minutes=15)


def test_schedule_state_serialization_and_defensive_parsing() -> None:
    """Round-trip serialization preserves fields while corrupt JSON degrades gracefully."""
    assert _parse_iso_utc("") is None
    assert _parse_iso_utc("not-a-date") is None
    assert _parse_iso_utc("2026-12-19T06:00:00") == datetime(2026, 12, 19, 6, 0, tzinfo=UTC)

    assert ContractScheduleState.from_dict("bad") == ContractScheduleState()
    corrupt = ContractScheduleState.from_dict(
        {
            "arrival_minutes_utc": [True, "bad", 1500, 300, 310, 320, 330, 340, 350, 360],
            "last_poll_utc": "invalid",
            "last_reading_utc": None,
            "consecutive_early_hits": -5,
        }
    )
    assert len(corrupt.arrival_minutes_utc) == MAX_ARRIVAL_SAMPLES
    assert corrupt.arrival_minutes_utc == [300, 310, 320, 330, 340, 350, 360]
    assert corrupt.consecutive_early_hits == 0

    now = datetime(2026, 12, 19, 6, 30, tzinfo=UTC)
    reading = datetime(2026, 12, 18, 20, 0, tzinfo=UTC)
    state = ContractScheduleState(
        arrival_minutes_utc=[360, 390],
        last_poll_utc=now,
        last_reading_utc=reading,
        consecutive_early_hits=1,
    )
    restored = ContractScheduleState.from_dict(state.to_dict())
    assert restored == state


def test_record_poll_unbiased_learning_and_early_hit_shift() -> None:
    """Unbiased short-gap hits record midpoint; 2 consecutive early hits shift median left."""
    state = ContractScheduleState()
    r0 = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    state.record_poll(datetime(2026, 12, 11, 5, 0, tzinfo=UTC), r0)
    assert state.arrival_minutes_utc == []

    # Gap of 1 h (<= 2h15m) with newer batch -> learns midpoint 05:30Z (330)
    r1 = datetime(2026, 12, 11, 20, 0, tzinfo=UTC)
    state.record_poll(datetime(2026, 12, 11, 6, 0, tzinfo=UTC), r1)
    assert state.arrival_minutes_utc == [330]
    assert state.consecutive_early_hits == 0

    # No new reading resets early hit counter
    state.record_poll(datetime(2026, 12, 12, 0, 0, tzinfo=UTC), r1)
    assert state.consecutive_early_hits == 0

    # Censored long gap (6 h) with new reading increments early hits (1 -> no shift yet)
    r2 = datetime(2026, 12, 12, 20, 0, tzinfo=UTC)
    state.record_poll(datetime(2026, 12, 12, 6, 0, tzinfo=UTC), r2)
    assert state.consecutive_early_hits == 1
    assert state.arrival_minutes_utc == [330]

    # Second consecutive early hit after long gap shifts learned median left by 30 min (300)
    r3 = datetime(2026, 12, 13, 20, 0, tzinfo=UTC)
    state.record_poll(datetime(2026, 12, 13, 6, 0, tzinfo=UTC), r3)
    assert state.consecutive_early_hits == 0
    assert state.arrival_minutes_utc == [330, 300]

    # Cap rolling history at MAX_ARRIVAL_SAMPLES
    for day in range(14, 24):
        state.record_poll(
            datetime(2026, 12, day, 4, 0, tzinfo=UTC),
            datetime(2026, 12, day - 1, 20, 0, tzinfo=UTC),
        )
        state.record_poll(
            datetime(2026, 12, day, 5, 0, tzinfo=UTC),
            datetime(2026, 12, day, 20, 0, tzinfo=UTC),
        )
    assert len(state.arrival_minutes_utc) == MAX_ARRIVAL_SAMPLES


def test_compute_adaptive_delay_all_phases() -> None:
    """Adaptive delay covers no_telemetry, cold_start, learned phases, and outage backoff."""
    fallback = timedelta(hours=8)
    now = datetime(2026, 12, 19, 6, 0, tzinfo=UTC)
    empty = ContractScheduleState()

    # No telemetry
    dec_none = compute_adaptive_delay(MOCK_CONTRACT_UUID, empty, now, None, fallback)
    assert dec_none.phase == "no_telemetry"
    assert dec_none.delay == fallback

    # Cold start: lag < 28h -> cold_rest
    dec_cold_rest = compute_adaptive_delay(
        MOCK_CONTRACT_UUID,
        empty,
        now,
        now - timedelta(hours=10),
        fallback,
    )
    assert dec_cold_rest.phase == "cold_rest"
    assert timedelta(hours=18) <= dec_cold_rest.delay <= timedelta(hours=18, minutes=15)

    # Cold start: 28h <= lag < 42h -> cold_window (1h)
    dec_cold_win = compute_adaptive_delay(
        MOCK_CONTRACT_UUID,
        empty,
        now,
        now - timedelta(hours=30),
        fallback,
    )
    assert dec_cold_win.phase == "cold_window"
    assert dec_cold_win.delay == ACTIVE_WINDOW_POLL_INTERVAL

    # Cold start: lag >= 42h -> outage_backoff
    dec_cold_out = compute_adaptive_delay(
        MOCK_CONTRACT_UUID,
        empty,
        now,
        now - timedelta(hours=50),
        fallback,
    )
    assert dec_cold_out.phase == "outage_backoff"
    assert dec_cold_out.delay == fallback

    # Learned arrival at 06:00Z (360) -> wake around 05:30Z + jitter
    learned = ContractScheduleState(arrival_minutes_utc=[360, 360, 360])

    # Fresh batch received right before wake-up (lag 10h < 20h, next_wake < 6h away) advances 1 day
    dec_early = compute_adaptive_delay(
        MOCK_CONTRACT_UUID,
        learned,
        datetime(2026, 12, 19, 5, 0, tzinfo=UTC),
        datetime(2026, 12, 18, 20, 0, tzinfo=UTC),
        fallback,
    )
    assert dec_early.phase == "learned_rest"
    assert dec_early.learned_arrival_utc == "06:00Z"
    assert dec_early.delay == timedelta(hours=24)

    # Inside learned active window (lag 34h, now 06:00Z)
    dec_learn_win = compute_adaptive_delay(
        MOCK_CONTRACT_UUID,
        learned,
        now,
        now - timedelta(hours=34),
        fallback,
    )
    assert dec_learn_win.phase == "learned_window"
    assert dec_learn_win.delay == ACTIVE_WINDOW_POLL_INTERVAL

    # After learned active window ends (15:00Z, lag 30h) -> rest until tomorrow's wake
    dec_post_win = compute_adaptive_delay(
        MOCK_CONTRACT_UUID,
        learned,
        datetime(2026, 12, 19, 15, 0, tzinfo=UTC),
        datetime(2026, 12, 18, 9, 0, tzinfo=UTC),
        fallback,
    )
    assert dec_post_win.phase == "learned_rest"
    assert timedelta(hours=14) <= dec_post_win.delay <= timedelta(hours=15)

    # Learned outage backoff (lag >= 42h)
    dec_learn_out = compute_adaptive_delay(
        MOCK_CONTRACT_UUID,
        learned,
        now,
        now - timedelta(hours=60),
        fallback,
    )
    assert dec_learn_out.phase == "outage_backoff"
    assert dec_learn_out.delay <= fallback


async def test_schedule_store_round_trip_and_invalid_payloads(hass: HomeAssistant) -> None:
    """EmmasaScheduleStore persists per-contract states and handles missing/corrupt data."""
    store = EmmasaScheduleStore(hass, "test-entry-id")
    assert await store.async_load() == {}

    now = datetime(2026, 12, 19, 7, 0, tzinfo=UTC)
    states = {
        MOCK_CONTRACT_UUID: ContractScheduleState(
            arrival_minutes_utc=[330, 345],
            last_poll_utc=now,
            last_reading_utc=now - timedelta(hours=11),
            consecutive_early_hits=0,
        )
    }
    await store.async_save(states)
    loaded = await store.async_load()
    assert loaded == states

    # Corrupt stored shape (missing contracts dict) -> returns empty mapping
    raw_store: Store[dict[str, object]] = Store(
        hass,
        STORAGE_VERSION,
        f"{STORAGE_KEY_PREFIX}_corrupt-entry-id",
    )
    await raw_store.async_save({"contracts": "not-a-dict"})
    corrupt_store = EmmasaScheduleStore(hass, "corrupt-entry-id")
    assert await corrupt_store.async_load() == {}
