"""Tests inside a real Home Assistant with a real recorder."""

from datetime import timedelta
import json
from unittest.mock import patch

from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.recorder import get_instance
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.contact_energy_nz.const import BACKFILL_DAYS, DOMAIN
from custom_components.contact_energy_nz.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .fake import ACCOUNT, BILL, EMAIL, NZ, PASSWORD, PLAN, FakeContact

PACKAGE = "custom_components.contact_energy_nz"


@pytest.fixture(autouse=True)
def contact(recorder_mock, enable_custom_integrations):
    fake = FakeContact()
    with (
        patch(f"{PACKAGE}.async_get_clientsession", return_value=fake),
        patch(f"{PACKAGE}.config_flow.async_get_clientsession", return_value=fake),
        patch(f"{PACKAGE}.coordinator.REQUEST_SPACING", 0),
    ):
        yield fake


async def setup(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=EMAIL, data={"email": EMAIL, "password": PASSWORD}
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)
    return entry


async def stored(hass, suffix):
    stat_id = f"{DOMAIN}:111_{suffix}"
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utcnow() - timedelta(days=500),
        None,
        {stat_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return found.get(stat_id, [])


def state(hass, key):

    for entity in er.async_get(hass).entities.values():
        if entity.unique_id == key and (found := hass.states.get(entity.entity_id)):
            return found.state
    return None


async def test_sensors_and_history(hass, contact):
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert float(state(hass, "500_balance")) == 12.34
    assert state(hass, "500_payment_due_date") == "2026-12-04"
    assert state(hass, "500_direct_debit") == "on"
    assert state(hass, "111_plan") == "Example Plan"
    assert state(hass, "111_next_meter_reading") == "2027-02-02"
    assert state(hass, "111_latest_day") == contact.published_to.isoformat()
    assert float(state(hass, "111_day_energy")) in (23, 24, 25)
    assert float(state(hass, "222_month_energy")) == 50
    assert state(hass, "222_day_energy") is None
    assert state(hass, "333_plan") == "Broadband"

    rows = await stored(hass, "consumption")
    assert len(rows) >= (BACKFILL_DAYS - 2) * 24
    assert rows[-1]["sum"] == pytest.approx(len(rows))
    assert (await stored(hass, "cost"))[-1]["sum"] == pytest.approx(len(rows) * 0.25)
    # No off-peak series for an account that never has any.
    assert await stored(hass, "offpeak_consumption") == []


async def test_second_update_adds_only_the_new_day(hass, contact):
    entry = await setup(hass)
    before = await stored(hass, "consumption")
    contact.published_to += timedelta(days=1)
    await entry.runtime_data.usage.async_refresh()
    await async_wait_recording_done(hass)
    after = await stored(hass, "consumption")
    assert len(after) - len(before) in (23, 24, 25)
    assert after[-1]["sum"] == pytest.approx(len(after))
    totals = [row["sum"] for row in after]
    assert totals == sorted(totals)


async def test_one_failing_day_is_filled_in_later(hass, contact):
    missing = contact.published_to - timedelta(days=1)
    contact.failing_days = {missing}
    entry = await setup(hass)
    before = await stored(hass, "consumption")
    contact.failing_days = set()
    await entry.runtime_data.usage.async_refresh()
    await async_wait_recording_done(hass)
    after = await stored(hass, "consumption")
    assert len(after) > len(before)
    assert after[-1]["sum"] == pytest.approx(len(after))


async def test_diagnostics_hold_no_values(hass):
    entry = await setup(hass)
    dumped = json.dumps(await async_get_config_entry_diagnostics(hass, entry))
    assert "interactive_bill" in dumped
    for secret in (EMAIL, PASSWORD, "Secret Person", "Example Street", "ICP-", "12.34"):
        assert secret not in dumped


async def test_config_flow(hass, contact):
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"email": EMAIL, "password": "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"email": EMAIL, "password": PASSWORD}
    )
    assert result["type"] == "create_entry"
    assert result["data"] == {"email": EMAIL, "password": PASSWORD}
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_changed_password_asks_to_sign_in_again(hass, contact):
    contact.password = "changed"
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert contact.logins == 1
    flow = hass.config_entries.flow.async_progress()[0]
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"password": "changed"}
    )
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED


async def test_contract_devices_belong_to_the_account(hass, caplog):
    entry = await setup(hass)
    devices = {
        identifier: device
        for device in dr.async_entries_for_config_entry(
            dr.async_get(hass), entry.entry_id
        )
        for _, identifier in device.identifiers
    }
    account = devices["account_500"]
    assert account.name == "Contact Energy Example Street"
    for contract in ("111", "222", "333"):
        assert devices[f"contract_{contract}"].via_device_id == account.id
    assert "deprecated" not in caplog.text


async def test_values_show_before_the_import_finishes(hass, contact):
    seen = {}

    def on_usage(contract, interval, day):
        oldest = contact.published_to - timedelta(days=BACKFILL_DAYS - 2)
        if interval == "hourly" and day == oldest:
            for key in ("111_latest_day", "111_day_energy", "111_month_energy"):
                seen[key] = state(hass, key)

    contact.on_usage = on_usage
    await setup(hass)
    assert seen["111_latest_day"] == contact.published_to.isoformat()
    assert float(seen["111_day_energy"]) in (23, 24, 25)
    assert float(seen["111_month_energy"]) == 50


async def test_bill_plan_and_meter_details(hass, contact):
    entry = await setup(hass)
    assert float(state(hass, "111_rate_peak")) == pytest.approx(0.23)
    assert float(state(hass, "111_rate_night")) == pytest.approx(0.115)
    assert float(state(hass, "111_daily_charge_daily")) == pytest.approx(1.15)
    assert float(state(hass, "500_bill_charges")) == 210.5
    assert state(hass, "500_bill_period_end") == "2026-12-22"
    assert float(state(hass, "500_last_payment_amount")) == 1120.5
    assert state(hass, "111_plan_end") == "2027-06-30"
    assert float(state(hass, "111_exit_fee")) == 150
    assert float(state(hass, "444_monthly_price")) == 85
    readings = [
        s for s in hass.states.async_all() if "meter_reading_any" in s.entity_id
    ]
    assert [float(s.state) for s in readings] == [12345]

    # A charge that first appears on a later bill gets its own sensor.
    bill = {**BILL, "VariableCharges": [*BILL["VariableCharges"]]}
    bill["VariableCharges"].append(
        {**bill["VariableCharges"][1], "Description": "Levy"}
    )
    with patch("tests.fake.BILL", bill):
        await entry.runtime_data.account.async_refresh()
        await hass.async_block_till_done()
    assert float(state(hass, "111_rate_levy")) == pytest.approx(0.115)


@pytest.mark.parametrize("status", [200, 404, 502])
async def test_unusual_or_failing_second_account(hass, contact, caplog, status):
    summary = [*ACCOUNT["accountsSummary"], {"id": "600"}]
    contact.account = {**ACCOUNT, "accountsSummary": summary}
    contact.second_account_status = status
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert float(state(hass, "500_balance")) == 12.34
    assert (state(hass, "777_month_energy") is not None) == (status == 200)
    assert "Traceback" not in caplog.text


async def test_hours_are_stored_without_monthly_figures(hass, contact):
    contact.monthly_fails = True
    await setup(hass)
    assert await stored(hass, "consumption")
    assert state(hass, "111_latest_day") == contact.published_to.isoformat()


async def test_broadband_usage(hass, contact):
    await setup(hass)
    assert float(state(hass, "500_broadband_period")) == 50.5
    assert float(state(hass, "500_broadband_previous_period")) == 200.5
    # Today is left out, as it isn't finished.
    assert float(state(hass, "500_broadband_day")) == 200.5


async def test_no_broadband_sensors_without_data(hass, contact):
    contact.broadband_status = 502
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert state(hass, "500_broadband_period") is None


def assert_continuous(rows, first_day, last_day):
    starts = [row["start"] for row in rows]
    days = [dt_util.utc_from_timestamp(s).astimezone(NZ).date() for s in starts]
    assert (days[0], days[-1]) == (first_day, last_day)
    # The made-up data has no second 2 am when daylight saving ends.
    gaps = [b - a for a, b in zip(starts, starts[1:], strict=False)]
    assert max(gaps) <= 2 * 3600
    assert sum(gap > 3600 for gap in gaps) <= 1
    assert [row["sum"] for row in rows] == pytest.approx(range(1, len(rows) + 1))


@pytest.mark.parametrize("ranges_work", [True, False])
async def test_older_history_is_added_once(hass, contact, ranges_work):
    contact.ranges_work = ranges_work
    contact.history_from = contact.published_to - timedelta(days=200)
    entry = await setup(hass)
    rows = await stored(hass, "consumption")
    assert_continuous(rows, contact.history_from, contact.published_to)
    assert entry.data["history_done"] == ["111"]
    if ranges_work:
        assert len(contact.calls) < 40

    contact.calls.clear()
    await entry.runtime_data.usage.async_refresh()
    await async_wait_recording_done(hass)
    assert len(contact.calls) < 10
    assert len(await stored(hass, "consumption")) == len(rows)


async def test_older_history_carries_on_after_a_failure(hass, contact):
    contact.failing_before = contact.published_to - timedelta(days=130)
    contact.history_from = contact.published_to - timedelta(days=200)
    entry = await setup(hass)
    assert "history_done" not in entry.data
    partial = await stored(hass, "consumption")
    assert_continuous(partial, contact.failing_before, contact.published_to)

    contact.failing_before = None
    await entry.runtime_data.usage.async_refresh()
    await async_wait_recording_done(hass)
    complete = await stored(hass, "consumption")
    assert_continuous(complete, contact.history_from, contact.published_to)
    assert entry.data["history_done"] == ["111"]


async def test_broadband_history(hass, contact):
    await setup(hass)
    stat_id = f"{DOMAIN}:500_broadband"
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utcnow() - timedelta(days=30),
        None,
        {stat_id},
        "hour",
        None,
        {"state", "sum"},
    )
    assert [row["sum"] for row in found[stat_id]] == [100.5, 301.0]


async def test_broadband_bundled_with_electricity(hass, contact):
    energy, broadband = PLAN["premises"][0]["services"]
    bundled = {
        **broadband,
        "serviceType": "BROADBAND",
        "consumptionRangeDescription": "Example Fibre",
        "contract": {"contractId": "111"},
    }
    contracts = ACCOUNT["accountDetail"]["contracts"][:1]
    contact.account = {
        **ACCOUNT,
        "accountDetail": {**ACCOUNT["accountDetail"], "contracts": contracts},
    }
    plan = {"premises": [{"services": [{**energy, "serviceType": "ELEC"}, bundled]}]}
    with patch("tests.fake.PLAN", plan):
        await setup(hass)
    assert state(hass, "111_plan") == "Example Plan"
    assert state(hass, "111_monthly_price") is None
    assert state(hass, "111:broadband_plan") == "Example Fibre"
    assert float(state(hass, "111:broadband_monthly_price")) == 85
    registry = er.async_get(hass)
    devices = {
        registry.async_get(
            registry.async_get_entity_id("sensor", DOMAIN, unique_id)
        ).device_id
        for unique_id in (
            "111:broadband_plan",
            "500_broadband_period",
            "500_broadband_previous_period",
            "500_broadband_day",
            "500_broadband_latest_day",
        )
    }
    assert len(devices) == 1
    assert float(state(hass, "500_broadband_period")) == 50.5


async def test_older_history_gives_up_if_it_never_gets_further(hass, contact):
    contact.failing_before = contact.published_to - timedelta(days=88)
    entry = await setup(hass)
    for _ in range(4):
        await entry.runtime_data.usage.async_refresh()
    await async_wait_recording_done(hass)
    contact.calls.clear()
    await entry.runtime_data.usage.async_refresh()
    asked = [params for _, path, params in contact.calls if path.endswith("/111")]
    oldest = str(contact.failing_before)
    assert all(p["from"] >= oldest for p in asked if p["interval"] == "hourly")


async def test_every_service_contact_offers(hass, contact):
    detail = ACCOUNT["accountDetail"]
    contact.account = {
        **ACCOUNT,
        "accountDetail": {
            **detail,
            "isPrepay": True,
            "accountBalance": {"currentBalance": 20, "remainingDays": 6},
            "contracts": [
                {"id": "111", "contractType": 1, "meterType": "STANDARD METER"},
                {"id": "222", "contractType": 2},
                {"id": "333", "contractType": 3},
                {"id": "555", "contractType": 99},
            ],
        },
    }
    sold = {
        "Contract": "111",
        "Description": "Solar buy-back",
        "Price": "12.5",
        "CurrencyType": "cents",
        "Consumption": "80",
        "AmountExclGST": "-10.00",
        "ElectricityExport": True,
    }
    bill = {
        **BILL,
        "VariableCharges": [*BILL["VariableCharges"], sold],
        "ClassificationHeaders": [
            {"Classification": "002", "AmountInclGST": "45.10"},
            {"Classification": "004", "AmountInclGST": "-10.00"},
            {"Classification": "999", "AmountInclGST": "1"},
        ],
    }
    with patch("tests.fake.BILL", bill):
        entry = await setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    # None of these have hourly figures, so none are asked for.
    assert not [p for _, _, p in contact.calls if p and p.get("interval") == "hourly"]
    for contract in ("111", "222", "333"):
        assert float(state(hass, f"{contract}_month_energy")) == 50
        assert state(hass, f"{contract}_day_energy") is None
    assert state(hass, "555_month_energy") is None
    assert float(state(hass, "500_prepay_days")) == 6
    assert float(state(hass, "111_solar_exported")) == 80
    assert float(state(hass, "111_export_rate_solar_buy_back")) == 0.125
    assert float(state(hass, "111_rate_peak")) == pytest.approx(0.23)
    assert float(state(hass, "500_bill_service_natural_gas")) == 45.1
    assert float(state(hass, "500_bill_service_solar")) == -10

    stat_id = f"{DOMAIN}:222_monthly_consumption"
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utcnow() - timedelta(days=600),
        None,
        {stat_id},
        "hour",
        None,
        {"sum"},
    )
    assert found[stat_id][-1]["sum"] == 150


async def test_meter_registers_with_the_same_name(hass, contact):
    register = {"registerType": "Load", "readingUnit": "kWH"}
    contract = {
        "id": "111",
        "contractType": 1,
        "devices": [
            {
                "id": "9",
                "registers": [
                    {**register, "id": "001", "previousMeterReading": "1000"},
                    {**register, "id": "002", "previousMeterReading": "2000"},
                ],
            }
        ],
    }
    contact.account = {
        **ACCOUNT,
        "accountDetail": {**ACCOUNT["accountDetail"], "contracts": [contract]},
    }
    await setup(hass)
    registry = er.async_get(hass)
    for number, reading in (("001", 1000), ("002", 2000)):
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"111_meter_reading_9_{number}"
        )
        found = hass.states.get(entity_id)
        assert float(found.state) == reading
        assert found.name.endswith(f"Last meter reading: Load {number}")
        assert found.attributes["unit_of_measurement"] == "kWh"
