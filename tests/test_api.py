"""Tests for the client and parsers."""

from datetime import UTC, date, datetime, timedelta
import json

import pytest

from custom_components.contact_energy_nz import api, models

from .fake import ACCOUNT, EMAIL, NZ, PASSWORD, FakeContact


def make_client(contact, password=PASSWORD):
    return api.ContactEnergyClient(contact, EMAIL, password)


async def test_refused_password_is_sent_only_once():
    contact = FakeContact()
    client = make_client(contact, "wrong")
    for _ in range(3):
        with pytest.raises(api.InvalidAuth):
            await client.async_get_account()
    assert contact.logins == 1


@pytest.mark.parametrize("status", [401, 502])
async def test_expired_token_is_renewed(status):
    contact = FakeContact()
    contact.expired_status = status
    client = make_client(contact)
    await client.async_get_account()
    contact.valid_token = "replaced"
    client._token_time -= 120
    assert await client.async_get_account() == ACCOUNT
    assert contact.logins == 2


async def test_rejected_app_key_is_not_a_wrong_password():
    contact = FakeContact()
    contact.rejected_keys = {api.APP_KEYS[0]}
    assert await make_client(contact).async_get_account() == ACCOUNT
    contact.rejected_keys = set(api.APP_KEYS)
    with pytest.raises(api.CannotConnect):
        await make_client(contact).async_get_account()


async def test_shapes_hold_no_values():
    client = make_client(FakeContact())
    await client.async_get_account()
    await client.async_get_plans("500")
    await client.async_get_bill("500")
    await client.async_get_usage(
        "500", "111", "monthly", date(2026, 1, 1), date(2026, 2, 1)
    )
    dumped = json.dumps(client.shapes)
    for secret in (
        "Secret Person",
        "Example",
        "ICP-",
        "12.34",
        "356",
        "token-",
        "9990001",
        "500",
    ):
        assert secret not in dumped
    assert api.describe({"1234567890": "a", "address2": None}) == {
        "<key>": "text",
        "address2": "null",
    }


def test_contract_kinds():
    kinds = [c.kind for c in models.parse_contracts("500", ACCOUNT["accountDetail"])]
    assert kinds == ["electricity", "gas", "other"]


def test_running_totals_keep_missing_hours_and_apply_revisions():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    hour = [start + timedelta(hours=h) for h in range(4)]
    existing = [(hour[0], 1.0, 11.0), (hour[1], 2.0, 13.0), (hour[2], 3.0, 16.0)]
    rows = models.running_totals(existing, {hour[0]: 5.0, hour[3]: 4.0}, 999)
    assert [(v, t) for _, v, t in rows] == [(5, 15), (2, 17), (3, 20), (4, 24)]
    assert models.running_totals([], {hour[0]: 1.0}, 7)[0][2] == 8


def test_clock_change_hours_stay_separate():
    rows = [
        {"date": f"2026-04-05T02:00:00.000+{offset}:00", "value": "1", "unit": "kWh"}
        for offset in (13, 12)
    ]
    assert len(models.parse_hours(rows)) == 2


def test_unpublished_hours_are_skipped():
    assert (
        models.parse_hours([{"date": "2026-04-05T02:00:00.000+13:00", "value": None}])
        == {}
    )


@pytest.mark.parametrize(
    ("price", "amount"),
    [("0.2", "20.00"), ("20", "20.00"), ("0.23", "20.00"), ("23", "20.00")],
)
def test_rates_include_gst_however_the_bill_lists_them(price, amount):
    charge = {
        "Contract": "111",
        "Description": "Peak",
        "Price": price,
        "Consumption": "100",
        "AmountExclGST": amount,
    }
    bill = models.parse_bill({"VariableCharges": [charge]})
    assert bill.rates == {"111": {"Peak": pytest.approx(0.23)}}


def test_rates_that_do_not_add_up_are_left_out():
    charge = {"Contract": "111", "Description": "Peak", "Price": "20"}
    assert models.parse_bill({"VariableCharges": [charge]}).rates == {}
    charge |= {"Consumption": "100", "AmountExclGST": "57"}
    assert models.parse_bill({"VariableCharges": [charge]}).rates == {}


def test_open_ended_dates_are_unknown():
    assert models.day("9999-12-31") is None
    assert models.day("2026-12-23T10:00:00Z") == date(2026, 12, 23)


def test_rates_keep_the_unit_on_the_bill():
    charges = [
        {"Description": "Peak", "UnitOfMeasure": "KWH"},
        {"Description": "Bottle", "UnitOfMeasure": "each"},
    ]
    bill = models.parse_bill({"VariableCharges": charges})
    assert bill.units == {"Peak": "kWh", "Bottle": "each"}


def test_broadband_dates_sent_as_utc_are_new_zealand_days():
    def read(start):
        row = {"rangeStart": start, "totalGigabytes": "1.5"}
        return models.parse_broadband({"services": [{"usage": [row]}]}, NZ)

    for start in ("2026-12-31T11:00:00Z", "2027-01-01T00:00:00", "2027-01-01"):
        assert read(start) == {date(2027, 1, 1): 1.5}
    assert models.parse_broadband({"services": None}, NZ) == {}
