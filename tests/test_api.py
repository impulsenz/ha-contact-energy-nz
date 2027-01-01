"""Tests for the client, the parsers and the probe script."""

import asyncio
from datetime import UTC, date, datetime, timedelta
import importlib.util
import json
from pathlib import Path
import time

import aiohttp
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
    assert not client.can_carry_on(EMAIL, "wrong")


async def test_password_is_not_sent_again_to_a_locked_account():
    contact = FakeContact()
    contact.broken = {"/login": 423}
    client = make_client(contact)
    for _ in range(3):
        with pytest.raises(api.InvalidAuth):
            await client.async_get_account()
    assert contact.logins == 1


@pytest.mark.parametrize("problem", [400, 429, 503, TimeoutError()])
async def test_password_is_not_sent_again_soon_after_an_unclear_answer(problem):
    contact = FakeContact()
    contact.broken = {"/login": problem}
    client = make_client(contact)

    async def fail():
        with pytest.raises(api.CannotConnect):
            await client.async_get_account()

    for _ in range(5):
        await fail()
    assert contact.logins == 1
    assert client.can_carry_on(EMAIL, PASSWORD)
    assert not client.can_carry_on(EMAIL, "changed")

    # Each failure after that doubles the wait, up to 6 hours.
    waits = []
    for _ in range(9):
        waits.append(client._sign_in_after - time.monotonic())
        client._sign_in_after = 0
        await fail()
    assert contact.logins == 10
    assert waits[:3] == pytest.approx([300, 600, 1200], abs=10)
    assert waits[-1] == pytest.approx(6 * 60 * 60, abs=10)

    contact.broken = {}
    client._sign_in_after = 0
    assert await client.async_get_account() == ACCOUNT
    assert client._sign_in_wait == 0


async def test_sign_in_is_tried_again_at_once_if_it_never_connected():
    contact = FakeContact()
    contact.broken = {"/login": aiohttp.ClientConnectorError(None, OSError())}
    client = make_client(contact)
    for _ in range(2):
        with pytest.raises(api.CannotConnect):
            await client.async_get_account()
    contact.broken = {}
    assert await client.async_get_account() == ACCOUNT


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


@pytest.mark.parametrize("status", [401, 502])
async def test_expired_token_is_renewed_once_for_every_waiting_request(status):
    contact = FakeContact()
    contact.expired_status = status
    client = make_client(contact)
    await client.async_get_account()
    contact.valid_token = "replaced"
    client._token_time -= 120
    account, bill, (plans, complete) = await asyncio.gather(
        client.async_get_account(),
        client.async_get_bill("500"),
        client.async_get_plans("500"),
    )
    assert account == ACCOUNT
    assert bill and plans and complete
    assert contact.logins == 2


async def test_few_requests_are_sent_at_the_same_time():
    contact = FakeContact()
    client = make_client(contact)
    await client.async_get_account()
    await asyncio.gather(*(client.async_get_bill("500") for _ in range(20)))
    assert contact.most_open == api.MAX_AT_ONCE


async def test_missing_plan_details_are_reported():
    contact = FakeContact()
    client = make_client(contact)
    assert len((await client.async_get_plans("500"))[0]) == 2
    contact.broken = {"/panel-plans": 502}
    plans, complete = await client.async_get_plans("500")
    assert len(plans) == 1
    assert not complete
    # Nothing to give is an answer too.
    contact.broken = {"/panel-plans": 404}
    assert (await client.async_get_plans("500"))[1]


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
        "210.5",
        "token-",
        "9990001",
        "500",
    ):
        assert secret not in dumped
    assert api.describe({"1234567890": "a", "address2": None}) == {
        "<key>": "text",
        "address2": "null",
    }
    for personal in ("Secret Person", "12 Example Street", "Flat 2", "a@b.invalid"):
        assert api.describe({personal: 1}) == {"<key>": "int"}


async def test_shapes_include_what_went_wrong():
    contact = FakeContact()
    contact.broken = {"/accounts": TimeoutError()}
    client = make_client(contact)
    with pytest.raises(api.CannotConnect):
        await client.async_get_account()
    assert client.shapes["accounts"] == ["TimeoutError"]


def test_contract_kinds():
    kinds = [c.kind for c in models.parse_contracts("500", ACCOUNT["accountDetail"])]
    assert kinds == ["electricity", "gas", "broadband"]


def test_broadband_bundled_with_energy_is_known_without_its_plan():
    contracts = [
        {"id": "111", "contractType": 1, "broadband": {"ontSerial": "x"}},
        {"id": "222", "contractType": 1, "broadband": None},
        {"id": "333", "contractType": 4, "broadband": {"ontSerial": "x"}},
    ]
    found = models.parse_contracts("500", {"contracts": contracts})
    assert [(c.contract_id, c.kind) for c in found] == [
        ("111", "electricity"),
        ("111:broadband", "broadband"),
        ("222", "electricity"),
        ("333", "broadband"),
    ]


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


def test_gst_is_added_only_to_costs():
    row = {
        "date": "2026-11-01T00:00:00.000+13:00",
        "value": "2.000",
        "dollarValue": "0.500",
        "offpeakValue": "1.000",
        "offpeakDollarValue": None,
        "unchargedValue": "0.00",
    }
    for parse in (models.parse_hours, models.parse_months):
        assert list(parse([row]).values()) == [models.Usage(2, 0.5, 1, None, 0)]
        found = parse([row], include_gst=True)
        assert list(found.values()) == [models.Usage(2, 0.575, 1, None, 0)]


def test_adding_and_removing_gst_gives_back_the_same_cost():
    for tenths_of_a_cent in range(-2000, 20000):
        cost = tenths_of_a_cent / 1000
        assert models.change_gst(models.change_gst(cost, True), False) == cost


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


def charge(price, amount, description="Anytime", used="100", **extra):
    return {
        "Contract": "111",
        "Description": description,
        "Price": price,
        "Consumption": used,
        "AmountExclGST": amount,
        **extra,
    }


def read_rates(*charges):
    return models.parse_bill({"VariableCharges": list(charges)}).rates.get("111", {})


def test_one_odd_charge_does_not_hide_the_others():
    found = read_rates(
        charge("20", "20.00"),
        charge("10", "7.00", "Adjustment"),
        charge("10", "10.00", "Night"),
    )
    assert found == {"Anytime": pytest.approx(0.23), "Night": pytest.approx(0.115)}


def test_price_that_changed_during_the_bill_is_shown_twice():
    found = read_rates(
        charge("20", "20.00", UnitOfMeasure="KWH"), charge("30", "30.00")
    )
    assert found == {
        "Anytime": pytest.approx(0.345),
        "Anytime (other price)": pytest.approx(0.23),
    }
    # Listing the same price twice isn't a change.
    assert read_rates(*[charge("20", "20.00")] * 2) == {"Anytime": pytest.approx(0.23)}
    units = models.Bill(units={"Bottles": "each"})
    assert units.unit("Bottles (other price)") == "each"


def test_charge_too_small_to_tell_is_read_like_the_others():
    small = charge("10", "0.10", "Night", used="1")
    assert read_rates(small) == {}
    assert read_rates(small, charge("20", "20.00"))["Night"] == pytest.approx(0.115)
    # Not if the others disagree with each other.
    others = charge("20", "20.00"), charge("0.2", "20.00", "Peak")
    assert "Night" not in read_rates(small, *others)


def test_dates_that_mean_none_are_unknown():
    for value in ("9999-12-31", "31 Dec 9999", "99991231", "0001-01-01", "1900-01-01"):
        assert models.day(value) is None
    assert models.day("2026-12-01T10:00:00Z") == date(2026, 12, 1)
    for start in ("0001-01-01T00:00:00Z", "0001-01-01", "9999-12-31T23:00:00Z"):
        usage = {"rangeStart": start, "totalGigabytes": 1}
        assert models.parse_broadband({"services": [{"usage": [usage]}]}, NZ) == {}
        row = {"date": start, "value": "1", "unit": "kWh"}
        assert models.parse_hours([row]) == {}
        assert models.parse_months([row]) == {}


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


async def test_probe_finishes_if_one_account_fails(monkeypatch, capsys):
    class Session(FakeContact):
        def __init__(self):
            super().__init__()
            summary = [*ACCOUNT["accountsSummary"], {"id": "600"}]
            self.account = {**ACCOUNT, "accountsSummary": summary}
            self.second_account_status = 502

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    path = Path(__file__).parents[1] / "scripts" / "probe.py"
    spec = importlib.util.spec_from_file_location("probe", path)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    monkeypatch.setattr(probe.aiohttp, "ClientSession", Session)
    monkeypatch.setattr("builtins.input", lambda _: EMAIL)
    monkeypatch.setattr(probe, "getpass", lambda _: PASSWORD)
    await probe.main()
    printed = capsys.readouterr().out
    assert "One account: accounts failed (HTTP 502)" in printed
    assert "Contract type: electricity" in printed
    assert "Fields returned" in printed
    assert "Example Street" not in printed
