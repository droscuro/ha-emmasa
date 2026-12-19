"""Tests for EmmasaDataUpdateCoordinator and Recorder external statistics sync."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.recorder import get_instance
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.emmasa.api import (
    ContractInfo,
    ContractSnapshot,
    EmmasaAuthError,
    EmmasaConnectionError,
    EmmasaMfaRequiredError,
    EmmasaQueryError,
    HourlyReading,
    MeterReading,
)
from custom_components.emmasa.api.const import EMMASA_TIMEZONE
from custom_components.emmasa.const import (
    CONF_ADAPTIVE_POLLING,
    CONF_BACKFILL_DAYS,
    CONF_SCAN_INTERVAL_HOURS,
    DOMAIN,
)
from custom_components.emmasa.coordinator import (
    EmmasaDataUpdateCoordinator,
    statistic_id_for_contract,
)


async def test_coordinator_backfill_incremental_and_idempotent(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_emmasa_client: MagicMock,
    sample_contract: ContractInfo,
    sample_snapshot: ContractSnapshot,
    mock_recorder_stats: dict[str, Any],
) -> None:
    """Coordinator performs initial backfill, incremental monotonic sums, and idempotent no-op."""
    mock_config_entry.add_to_hass(hass)
    coordinator = EmmasaDataUpdateCoordinator(hass, mock_config_entry, mock_emmasa_client)
    assert coordinator.update_interval == timedelta(hours=8)

    # 1. Initial backfill (3 hourly points: 0.004, 0.044, 0.007)
    data1 = await coordinator._async_update_data()
    assert data1.imported_statistics_counts[sample_contract.contract_id] == 3
    assert len(mock_recorder_stats["added_calls"]) == 1

    meta, stats = mock_recorder_stats["added_calls"][0]
    assert meta["source"] == DOMAIN
    assert meta["statistic_id"] == statistic_id_for_contract(sample_contract)
    assert meta["mean_type"] == StatisticMeanType.NONE
    assert meta["has_sum"] is True
    assert meta["unit_class"] == "volume"
    assert meta["unit_of_measurement"] == UnitOfVolume.CUBIC_METERS
    assert [s["sum"] for s in stats] == [0.004, 0.048, 0.055]

    # 2. Idempotent re-sync with same readings -> zero new imports
    data2 = await coordinator._async_update_data()
    assert data2.imported_statistics_counts[sample_contract.contract_id] == 0
    assert len(mock_recorder_stats["added_calls"]) == 1

    # 3. Incremental sync with one newer completed hour + one incomplete current hour
    newer_ts = sample_snapshot.hourly_readings[-1].timestamp_utc + timedelta(hours=1)
    incomplete_current_hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    updated_snapshot = ContractSnapshot(
        contract=sample_contract,
        hourly_readings=(
            *sample_snapshot.hourly_readings,
            HourlyReading(timestamp_utc=newer_ts, volume_m3=0.015),
            HourlyReading(timestamp_utc=incomplete_current_hour, volume_m3=0.999),
        ),
        latest_meter_reading=sample_snapshot.latest_meter_reading,
        current_period_consumption=sample_snapshot.current_period_consumption,
        yesterday_consumption_liters=sample_snapshot.yesterday_consumption_liters,
        latest_billed_consumption=sample_snapshot.latest_billed_consumption,
        latest_invoice=sample_snapshot.latest_invoice,
        alerts=sample_snapshot.alerts,
        last_reading_timestamp_utc=newer_ts,
    )
    mock_emmasa_client.async_fetch_contract_snapshot.return_value = updated_snapshot

    data3 = await coordinator._async_update_data()
    assert data3.imported_statistics_counts[sample_contract.contract_id] == 1
    assert len(mock_recorder_stats["added_calls"]) == 2
    _, inc_stats = mock_recorder_stats["added_calls"][1]
    assert len(inc_stats) == 1
    assert inc_stats[0]["start"] == newer_ts
    assert inc_stats[0]["state"] == 0.015
    assert inc_stats[0]["sum"] == 0.07


def _build_recent_snapshot(
    sample_contract: ContractInfo,
    sample_snapshot: ContractSnapshot,
) -> ContractSnapshot:
    """Return a snapshot with hourly readings anchored 6 hours before current UTC hour."""
    base_ts = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=6)
    readings = tuple(
        HourlyReading(timestamp_utc=base_ts + timedelta(hours=idx), volume_m3=reading.volume_m3)
        for idx, reading in enumerate(sample_snapshot.hourly_readings)
    )
    return ContractSnapshot(
        contract=sample_contract,
        hourly_readings=readings,
        latest_meter_reading=sample_snapshot.latest_meter_reading,
        current_period_consumption=sample_snapshot.current_period_consumption,
        yesterday_consumption_liters=sample_snapshot.yesterday_consumption_liters,
        latest_billed_consumption=sample_snapshot.latest_billed_consumption,
        latest_invoice=sample_snapshot.latest_invoice,
        alerts=sample_snapshot.alerts,
        last_reading_timestamp_utc=readings[-1].timestamp_utc,
    )


async def test_coordinator_retroactive_backfill_on_options_increase(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_emmasa_client: MagicMock,
    sample_contract: ContractInfo,
    sample_snapshot: ContractSnapshot,
    mock_recorder_stats: dict[str, Any],
) -> None:
    """Increasing backfill_days retroactively prepends older hours and shifts existing sums."""
    mock_config_entry.add_to_hass(hass)
    recent_snapshot = _build_recent_snapshot(sample_contract, sample_snapshot)
    mock_emmasa_client.async_fetch_contract_snapshot.return_value = recent_snapshot

    # 1. Initial sync with default 30 days imports T0..T2 (sums: 0.004, 0.048, 0.055)
    coord_initial = EmmasaDataUpdateCoordinator(hass, mock_config_entry, mock_emmasa_client)
    await coord_initial._async_update_data()
    assert len(mock_recorder_stats["added_calls"]) == 1

    # 2. Simulate OptionsFlowWithReload: user increases backfill_days to 90 -> new coordinator
    hass.config_entries.async_update_entry(
        mock_config_entry,
        options={CONF_SCAN_INTERVAL_HOURS: 8, CONF_BACKFILL_DAYS: 90},
    )
    first_ts = recent_snapshot.hourly_readings[0].timestamp_utc
    last_ts = recent_snapshot.hourly_readings[-1].timestamp_utc
    older_1 = HourlyReading(timestamp_utc=first_ts - timedelta(days=45, hours=2), volume_m3=0.100)
    older_2 = HourlyReading(timestamp_utc=first_ts - timedelta(days=45, hours=1), volume_m3=0.250)
    newer_1 = HourlyReading(timestamp_utc=last_ts + timedelta(hours=1), volume_m3=0.015)

    expanded_snapshot = ContractSnapshot(
        contract=sample_contract,
        hourly_readings=(
            older_1,
            older_2,
            *recent_snapshot.hourly_readings,
            newer_1,
        ),
        latest_meter_reading=recent_snapshot.latest_meter_reading,
        current_period_consumption=recent_snapshot.current_period_consumption,
        yesterday_consumption_liters=recent_snapshot.yesterday_consumption_liters,
        latest_billed_consumption=recent_snapshot.latest_billed_consumption,
        latest_invoice=recent_snapshot.latest_invoice,
        alerts=recent_snapshot.alerts,
        last_reading_timestamp_utc=newer_1.timestamp_utc,
    )
    mock_emmasa_client.async_fetch_contract_snapshot.return_value = expanded_snapshot

    coord_reloaded = EmmasaDataUpdateCoordinator(hass, mock_config_entry, mock_emmasa_client)
    data_expanded = await coord_reloaded._async_update_data()

    # Verify EMMASA was queried back ~90 days (much earlier than the 48h incremental window)
    since_arg: datetime = mock_emmasa_client.async_fetch_contract_snapshot.await_args.args[1]
    assert (datetime.now(UTC) - since_arg) >= timedelta(days=89)

    # 2 older + 1 newer = 3 newly imported hours; 3 existing hours shifted by +0.350
    assert data_expanded.imported_statistics_counts[sample_contract.contract_id] == 3
    _, batch_stats = mock_recorder_stats["added_calls"][1]
    assert [s["sum"] for s in batch_stats] == [0.100, 0.350, 0.354, 0.398, 0.405, 0.420]
    assert [s["state"] for s in batch_stats] == [0.100, 0.250, 0.004, 0.044, 0.007, 0.015]

    # 3. Subsequent periodic poll on same coordinator uses incremental 48h window, not 90d
    await coord_reloaded._async_update_data()
    since_next: datetime = mock_emmasa_client.async_fetch_contract_snapshot.await_args.args[1]
    assert (datetime.now(UTC) - since_next) <= timedelta(days=3)

    # 4. Reload when backfill_days is already covered (e.g. lowered to 30) skips backward query
    hass.config_entries.async_update_entry(
        mock_config_entry,
        options={CONF_SCAN_INTERVAL_HOURS: 8, CONF_BACKFILL_DAYS: 30},
    )
    coord_covered = EmmasaDataUpdateCoordinator(hass, mock_config_entry, mock_emmasa_client)
    data_covered = await coord_covered._async_update_data()
    assert data_covered.imported_statistics_counts[sample_contract.contract_id] == 0
    since_covered: datetime = mock_emmasa_client.async_fetch_contract_snapshot.await_args.args[1]
    assert (datetime.now(UTC) - since_covered) <= timedelta(days=3)

    # 5. Zero-volume older hours prepend cleanly without rewriting existing rows
    hass.config_entries.async_update_entry(
        mock_config_entry,
        options={CONF_SCAN_INTERVAL_HOURS: 8, CONF_BACKFILL_DAYS: 120},
    )
    zero_older = HourlyReading(timestamp_utc=older_1.timestamp_utc - timedelta(days=20), volume_m3=0.0)
    mock_emmasa_client.async_fetch_contract_snapshot.return_value = ContractSnapshot(
        contract=sample_contract,
        hourly_readings=(zero_older, *expanded_snapshot.hourly_readings),
        latest_meter_reading=recent_snapshot.latest_meter_reading,
        current_period_consumption=recent_snapshot.current_period_consumption,
        yesterday_consumption_liters=recent_snapshot.yesterday_consumption_liters,
        latest_billed_consumption=recent_snapshot.latest_billed_consumption,
        latest_invoice=recent_snapshot.latest_invoice,
        alerts=recent_snapshot.alerts,
        last_reading_timestamp_utc=newer_1.timestamp_utc,
    )
    coord_zero = EmmasaDataUpdateCoordinator(hass, mock_config_entry, mock_emmasa_client)
    data_zero = await coord_zero._async_update_data()
    assert data_zero.imported_statistics_counts[sample_contract.contract_id] == 1
    _, zero_batch = mock_recorder_stats["added_calls"][2]
    assert len(zero_batch) == 1
    assert zero_batch[0]["start"] == zero_older.timestamp_utc
    assert zero_batch[0]["sum"] == 0.0


async def test_coordinator_real_recorder_external_statistics_e2e(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_emmasa_client: MagicMock,
    sample_contract: ContractInfo,
) -> None:
    """Verify real Home Assistant Recorder accepts and persists EMMASA external statistics."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    stat_id = statistic_id_for_contract(sample_contract)
    last_stats = await get_instance(hass).async_add_executor_job(
        get_last_statistics,
        hass,
        1,
        stat_id,
        True,
        {"sum", "state"},
    )
    assert stat_id in last_stats
    assert last_stats[stat_id][0]["sum"] == pytest.approx(0.055)
    assert last_stats[stat_id][0]["state"] == pytest.approx(0.007)


async def test_coordinator_real_recorder_retroactive_backfill_e2e(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_emmasa_client: MagicMock,
    sample_contract: ContractInfo,
    sample_snapshot: ContractSnapshot,
) -> None:
    """Verify real SQLite Recorder preserves exact hourly changes after retroactive backfill."""
    mock_config_entry.add_to_hass(hass)
    recent_snapshot = _build_recent_snapshot(sample_contract, sample_snapshot)
    mock_emmasa_client.async_fetch_contract_snapshot.return_value = recent_snapshot
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    # Expand history via options reload with older + existing + newer hours
    first_ts = recent_snapshot.hourly_readings[0].timestamp_utc
    last_ts = recent_snapshot.hourly_readings[-1].timestamp_utc
    older_1 = HourlyReading(timestamp_utc=first_ts - timedelta(days=50, hours=2), volume_m3=0.120)
    older_2 = HourlyReading(timestamp_utc=first_ts - timedelta(days=50, hours=1), volume_m3=0.080)
    newer_1 = HourlyReading(timestamp_utc=last_ts + timedelta(hours=1), volume_m3=0.025)
    mock_emmasa_client.async_fetch_contract_snapshot.return_value = ContractSnapshot(
        contract=sample_contract,
        hourly_readings=(older_1, older_2, *recent_snapshot.hourly_readings, newer_1),
        latest_meter_reading=recent_snapshot.latest_meter_reading,
        current_period_consumption=recent_snapshot.current_period_consumption,
        yesterday_consumption_liters=recent_snapshot.yesterday_consumption_liters,
        latest_billed_consumption=recent_snapshot.latest_billed_consumption,
        latest_invoice=recent_snapshot.latest_invoice,
        alerts=recent_snapshot.alerts,
        last_reading_timestamp_utc=newer_1.timestamp_utc,
    )

    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_ADAPTIVE_POLLING: True,
            CONF_SCAN_INTERVAL_HOURS: 8,
            CONF_BACKFILL_DAYS: 90,
        },
    )
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    stat_id = statistic_id_for_contract(sample_contract)
    period_stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime.fromtimestamp(0, tz=UTC),
        None,
        {stat_id},
        "hour",
        None,
        {"state", "sum", "change"},
    )
    rows = period_stats[stat_id]
    assert len(rows) == 6
    expected_vols = [0.120, 0.080, 0.004, 0.044, 0.007, 0.025]
    expected_sums = [0.120, 0.200, 0.204, 0.248, 0.255, 0.280]
    assert [r["state"] for r in rows] == pytest.approx(expected_vols)
    assert [r["sum"] for r in rows] == pytest.approx(expected_sums)
    assert [r["change"] for r in rows] == pytest.approx(expected_vols)


async def test_coordinator_real_recorder_dst_transitions_preserve_zero_offset_e2e(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_emmasa_client: MagicMock,
    sample_contract: ContractInfo,
    sample_snapshot: ContractSnapshot,
) -> None:
    """Real Recorder in Atlantic/Canary keeps 0 h offset across WET, WEST, and DST transitions."""
    await hass.config.async_set_time_zone(EMMASA_TIMEZONE)
    mock_config_entry.add_to_hass(hass)

    dst_readings = (
        # Spring-forward DST (2026-03-29: 23 h local day; 00:59 WET -> 02:00 WEST)
        HourlyReading(timestamp_utc=datetime(2026, 3, 28, 23, 0, tzinfo=UTC), volume_m3=0.011),
        HourlyReading(timestamp_utc=datetime(2026, 3, 29, 0, 0, tzinfo=UTC), volume_m3=0.005),
        HourlyReading(timestamp_utc=datetime(2026, 3, 29, 1, 0, tzinfo=UTC), volume_m3=0.002),
        HourlyReading(timestamp_utc=datetime(2026, 3, 29, 2, 0, tzinfo=UTC), volume_m3=0.006),
        # Summer WEST (UTC+1)
        HourlyReading(timestamp_utc=datetime(2026, 10, 18, 15, 0, tzinfo=UTC), volume_m3=0.029),
        # Fall-back DST (2026-10-25: 25 h local day; two distinct 01:00 local hours)
        HourlyReading(timestamp_utc=datetime(2026, 10, 24, 23, 0, tzinfo=UTC), volume_m3=0.008),
        HourlyReading(timestamp_utc=datetime(2026, 10, 25, 0, 0, tzinfo=UTC), volume_m3=0.010),
        HourlyReading(timestamp_utc=datetime(2026, 10, 25, 1, 0, tzinfo=UTC), volume_m3=0.009),
        HourlyReading(timestamp_utc=datetime(2026, 10, 25, 2, 0, tzinfo=UTC), volume_m3=0.010),
        # Winter WET (UTC+0)
        HourlyReading(timestamp_utc=datetime(2026, 11, 28, 21, 0, tzinfo=UTC), volume_m3=0.064),
    )
    mock_emmasa_client.async_fetch_contract_snapshot.return_value = ContractSnapshot(
        contract=sample_contract,
        hourly_readings=dst_readings,
        latest_meter_reading=sample_snapshot.latest_meter_reading,
        current_period_consumption=sample_snapshot.current_period_consumption,
        yesterday_consumption_liters=sample_snapshot.yesterday_consumption_liters,
        latest_billed_consumption=sample_snapshot.latest_billed_consumption,
        latest_invoice=sample_snapshot.latest_invoice,
        alerts=sample_snapshot.alerts,
        last_reading_timestamp_utc=dst_readings[-1].timestamp_utc,
    )

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    stat_id = statistic_id_for_contract(sample_contract)
    period_stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime.fromtimestamp(0, tz=UTC),
        None,
        {stat_id},
        "hour",
        None,
        {"state", "sum", "change"},
    )
    rows = period_stats[stat_id]
    assert len(rows) == len(dst_readings)

    expected_starts = [r.timestamp_utc.timestamp() for r in dst_readings]
    expected_vols = [r.volume_m3 for r in dst_readings]
    expected_sums = [0.011, 0.016, 0.018, 0.024, 0.053, 0.061, 0.071, 0.080, 0.090, 0.154]

    assert [r["start"] for r in rows] == expected_starts
    assert [r["state"] for r in rows] == pytest.approx(expected_vols)
    assert [r["change"] for r in rows] == pytest.approx(expected_vols)
    assert [r["sum"] for r in rows] == pytest.approx(expected_sums)

    # Confirm both repeated 01:00 local hours on 2026-10-25 survived without collision
    canary_tz = ZoneInfo(EMMASA_TIMEZONE)
    fall_first = datetime.fromtimestamp(float(rows[6]["start"]), tz=UTC).astimezone(canary_tz)
    fall_second = datetime.fromtimestamp(float(rows[7]["start"]), tz=UTC).astimezone(canary_tz)
    assert (fall_first.hour, fall_first.utcoffset(), fall_first.fold) == (1, timedelta(hours=1), 0)
    assert (fall_second.hour, fall_second.utcoffset(), fall_second.fold) == (1, timedelta(0), 1)


async def test_coordinator_filters_selected_contract_and_handles_missing(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_emmasa_client: MagicMock,
    sample_contract: ContractInfo,
    sample_contract_2: ContractInfo,
    sample_snapshot: ContractSnapshot,
    mock_recorder_stats: dict[str, Any],
) -> None:
    """Coordinator polls only the configured CONF_CONTRACT_ID and raises UpdateFailed if missing."""
    mock_config_entry.add_to_hass(hass)
    mock_emmasa_client.async_get_contracts.return_value = [sample_contract, sample_contract_2]
    coordinator = EmmasaDataUpdateCoordinator(hass, mock_config_entry, mock_emmasa_client)

    data = await coordinator._async_update_data()
    assert list(data.contracts.keys()) == [sample_contract.contract_id]
    assert mock_emmasa_client.async_fetch_contract_snapshot.await_count == 1
    assert mock_emmasa_client.async_fetch_contract_snapshot.await_args.args[0] == sample_contract

    # Configured contract no longer returned by EMMASA -> UpdateFailed
    mock_emmasa_client.async_get_contracts.return_value = [sample_contract_2]
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_coordinator_removes_stale_devices(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_legacy_config_entry: MockConfigEntry,
    mock_emmasa_client: MagicMock,
    sample_contract: ContractInfo,
    sample_contract_2: ContractInfo,
    sample_snapshot: ContractSnapshot,
    mock_recorder_stats: dict[str, Any],
) -> None:
    """Stale devices persisted across restarts and contracts removed later are both cleaned up."""
    mock_legacy_config_entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    # Pre-register a stale device from a previous HA run
    stale_pre_id = "99999999-8888-4777-8666-555555555555"
    dev_reg.async_get_or_create(
        config_entry_id=mock_legacy_config_entry.entry_id,
        identifiers={(DOMAIN, stale_pre_id)},
        name="EMMASA Contrato Old",
    )

    snapshot_2 = ContractSnapshot(
        contract=sample_contract_2,
        hourly_readings=(),
        latest_meter_reading=None,
        current_period_consumption=None,
        yesterday_consumption_liters=None,
        latest_billed_consumption=None,
        latest_invoice=None,
        alerts=(),
        last_reading_timestamp_utc=None,
    )
    mock_emmasa_client.async_get_contracts.return_value = [sample_contract, sample_contract_2]
    mock_emmasa_client.async_fetch_contract_snapshot.side_effect = [sample_snapshot, snapshot_2]

    assert await hass.config_entries.async_setup(mock_legacy_config_entry.entry_id)
    await hass.async_block_till_done()

    # Pre-existing stale device was removed on startup refresh
    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, stale_pre_id),
            mock_legacy_config_entry.entry_id,
        )
        is None
    )
    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, sample_contract_2.contract_id),
            mock_legacy_config_entry.entry_id,
        )
        is not None
    )

    # Second contract disappears on a subsequent refresh
    mock_emmasa_client.async_get_contracts.return_value = [sample_contract]
    mock_emmasa_client.async_fetch_contract_snapshot.side_effect = None
    mock_emmasa_client.async_fetch_contract_snapshot.return_value = sample_snapshot

    await mock_legacy_config_entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, sample_contract_2.contract_id),
            mock_legacy_config_entry.entry_id,
        )
        is None
    )


@pytest.mark.parametrize(
    ("api_error", "expected_ha_error"),
    [
        (EmmasaAuthError("unauthorized"), ConfigEntryAuthFailed),
        (EmmasaMfaRequiredError("mfa"), ConfigEntryAuthFailed),
        (EmmasaConnectionError("timeout"), UpdateFailed),
        (EmmasaQueryError("bad sql"), UpdateFailed),
    ],
)
async def test_coordinator_error_translation(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_emmasa_client: MagicMock,
    api_error: Exception,
    expected_ha_error: type[Exception],
) -> None:
    """Coordinator translates auth and network/query exceptions appropriately."""
    mock_config_entry.add_to_hass(hass)
    mock_emmasa_client.async_get_contracts.side_effect = api_error
    coordinator = EmmasaDataUpdateCoordinator(hass, mock_config_entry, mock_emmasa_client)

    with pytest.raises(expected_ha_error):
        await coordinator._async_update_data()


def test_statistic_id_fallback_for_non_slug_name() -> None:
    """Fallback to contract UUID slug when contract name has no slugifiable chars."""
    c = ContractInfo(
        contract_id="11111111-2222-4333-8444-555555555555",
        name="---",
        allows_alert_configuration=True,
    )
    assert statistic_id_for_contract(c) == "emmasa:water_consumption_11111111_2222_4333_8444_555555555555"
    assert datetime(2026, 11, 25, tzinfo=UTC).tzinfo is UTC


async def test_coordinator_prevents_last_reading_timestamp_regression(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_emmasa_client: MagicMock,
    sample_contract: ContractInfo,
    sample_snapshot: ContractSnapshot,
    mock_recorder_stats: dict[str, Any],
) -> None:
    """When EMMASA skips a day (>48h), last_reading_timestamp_utc never regresses to vol_acc."""
    mock_config_entry.add_to_hass(hass)
    stat_id = statistic_id_for_contract(sample_contract)
    latest_hourly = datetime(2026, 12, 12, 20, 0, tzinfo=UTC)
    mock_recorder_stats["rows"][stat_id] = {
        latest_hourly.timestamp(): {"start": latest_hourly.timestamp(), "state": 0.01, "sum": 1.0}
    }

    # Incremental query returned empty hourly readings and only daily vol_acc at 00:00Z
    regressed_snapshot = ContractSnapshot(
        contract=sample_contract,
        hourly_readings=(),
        latest_meter_reading=MeterReading(
            timestamp_utc=datetime(2026, 12, 12, 0, 0, tzinfo=UTC),
            volume_acc_m3=150.0,
        ),
        current_period_consumption=sample_snapshot.current_period_consumption,
        yesterday_consumption_liters=sample_snapshot.yesterday_consumption_liters,
        latest_billed_consumption=sample_snapshot.latest_billed_consumption,
        latest_invoice=sample_snapshot.latest_invoice,
        alerts=sample_snapshot.alerts,
        last_reading_timestamp_utc=datetime(2026, 12, 12, 0, 0, tzinfo=UTC),
    )
    mock_emmasa_client.async_fetch_contract_snapshot.return_value = regressed_snapshot

    coordinator = EmmasaDataUpdateCoordinator(hass, mock_config_entry, mock_emmasa_client)
    data = await coordinator._async_update_data()
    assert data.contracts[sample_contract.contract_id].last_reading_timestamp_utc == latest_hourly


async def test_coordinator_transient_error_grace_and_exponential_backoff(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_emmasa_client: MagicMock,
    sample_contract: ContractInfo,
    mock_recorder_stats: dict[str, Any],
) -> None:
    """Transient errors keep cached data for 2 attempts and back off 15->30->60->120m."""
    mock_config_entry.add_to_hass(hass)
    coordinator = EmmasaDataUpdateCoordinator(hass, mock_config_entry, mock_emmasa_client)

    initial_data = await coordinator._async_update_data()
    coordinator.data = initial_data
    assert coordinator.consecutive_failures == 0

    # Transient failures 1 and 2 keep cached data with 15m and 30m retry intervals
    mock_emmasa_client.async_get_contracts.side_effect = EmmasaConnectionError("timeout")
    d1 = await coordinator._async_update_data()
    coordinator.data = d1
    assert d1.contracts == initial_data.contracts
    assert d1.schedule_phase == "error_retry"
    assert d1.consecutive_failures == 1
    assert coordinator.update_interval == timedelta(minutes=15)

    d2 = await coordinator._async_update_data()
    coordinator.data = d2
    assert d2.contracts == initial_data.contracts
    assert d2.consecutive_failures == 2
    assert coordinator.update_interval == timedelta(minutes=30)

    # 3rd and 4th consecutive failures raise UpdateFailed with retry_after=60m, 120m
    with pytest.raises(UpdateFailed) as exc3:
        await coordinator._async_update_data()
    assert exc3.value.retry_after == 3600.0
    assert coordinator.update_interval == timedelta(minutes=60)

    with pytest.raises(UpdateFailed) as exc4:
        await coordinator._async_update_data()
    assert exc4.value.retry_after == 7200.0
    assert coordinator.update_interval == timedelta(minutes=120)

    # Auth error has zero grace even when cached data exists
    mock_emmasa_client.async_get_contracts.side_effect = EmmasaAuthError("expired")
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()

    # Recovery resets consecutive failures and restores normal scheduling
    mock_emmasa_client.async_get_contracts.side_effect = None
    recovered = await coordinator._async_update_data()
    assert recovered.consecutive_failures == 0
    assert coordinator.consecutive_failures == 0
    assert recovered.schedule_phase != "error_retry"


async def test_coordinator_adaptive_learning_persistence_and_fixed_mode(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_emmasa_client: MagicMock,
    sample_contract: ContractInfo,
    sample_snapshot: ContractSnapshot,
    mock_recorder_stats: dict[str, Any],
) -> None:
    """Coordinator persists learned arrival times and honors adaptive_polling=False."""
    mock_config_entry.add_to_hass(hass)
    t_poll1 = datetime(2026, 12, 18, 5, 0, tzinfo=UTC)
    t_poll2 = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)
    r1 = datetime(2026, 12, 17, 20, 0, tzinfo=UTC)
    r2 = datetime(2026, 12, 18, 20, 0, tzinfo=UTC)

    snap1 = ContractSnapshot(
        contract=sample_contract,
        hourly_readings=(HourlyReading(timestamp_utc=r1, volume_m3=0.05),),
        latest_meter_reading=sample_snapshot.latest_meter_reading,
        current_period_consumption=sample_snapshot.current_period_consumption,
        yesterday_consumption_liters=sample_snapshot.yesterday_consumption_liters,
        latest_billed_consumption=sample_snapshot.latest_billed_consumption,
        latest_invoice=sample_snapshot.latest_invoice,
        alerts=sample_snapshot.alerts,
        last_reading_timestamp_utc=r1,
    )
    snap2 = ContractSnapshot(
        contract=sample_contract,
        hourly_readings=(HourlyReading(timestamp_utc=r2, volume_m3=0.06),),
        latest_meter_reading=sample_snapshot.latest_meter_reading,
        current_period_consumption=sample_snapshot.current_period_consumption,
        yesterday_consumption_liters=sample_snapshot.yesterday_consumption_liters,
        latest_billed_consumption=sample_snapshot.latest_billed_consumption,
        latest_invoice=sample_snapshot.latest_invoice,
        alerts=sample_snapshot.alerts,
        last_reading_timestamp_utc=r2,
    )

    coord1 = EmmasaDataUpdateCoordinator(hass, mock_config_entry, mock_emmasa_client)
    mock_emmasa_client.async_fetch_contract_snapshot.return_value = snap1
    with patch("custom_components.emmasa.coordinator.datetime") as mock_dt:
        mock_dt.now.return_value = t_poll1
        mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
        data1 = await coord1._async_update_data()
    assert data1.schedule_phase == "cold_rest"
    assert data1.arrival_samples_counts[sample_contract.contract_id] == 0

    mock_emmasa_client.async_fetch_contract_snapshot.return_value = snap2
    with patch("custom_components.emmasa.coordinator.datetime") as mock_dt:
        mock_dt.now.return_value = t_poll2
        mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
        data2 = await coord1._async_update_data()
    assert data2.schedule_phase == "learned_rest"
    assert data2.learned_arrivals_utc[sample_contract.contract_id] == "05:30Z"
    assert data2.arrival_samples_counts[sample_contract.contract_id] == 1

    # New coordinator instance reloads persisted arrival sample from .storage
    hass.config_entries.async_update_entry(
        mock_config_entry,
        options={CONF_ADAPTIVE_POLLING: False, CONF_SCAN_INTERVAL_HOURS: 6},
    )
    coord_fixed = EmmasaDataUpdateCoordinator(hass, mock_config_entry, mock_emmasa_client)
    data_fixed = await coord_fixed._async_update_data()
    assert data_fixed.schedule_phase == "fixed"
    assert coord_fixed.update_interval == timedelta(hours=6)
    assert data_fixed.learned_arrivals_utc[sample_contract.contract_id] == "05:30Z"
    assert coord_fixed.schedule_states[sample_contract.contract_id].arrival_minutes_utc == [330]

    # Empty contract list in fixed mode falls back cleanly to base_scan_interval
    mock_emmasa_client.async_get_contracts.return_value = []
    mock_config_entry_legacy = MockConfigEntry(
        domain=DOMAIN,
        title="EMMASA legacy",
        unique_id="legacy-no-contracts",
        data={},
        options={CONF_ADAPTIVE_POLLING: False, CONF_SCAN_INTERVAL_HOURS: 6},
    )
    mock_config_entry_legacy.add_to_hass(hass)
    coord_empty = EmmasaDataUpdateCoordinator(hass, mock_config_entry_legacy, mock_emmasa_client)
    data_empty = await coord_empty._async_update_data()
    assert data_empty.schedule_phase == "fixed"
    assert coord_empty.update_interval == timedelta(hours=6)
