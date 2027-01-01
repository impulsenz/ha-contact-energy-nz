"""Tests inside a real Home Assistant with a real recorder."""

from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import partial
import json
from unittest.mock import patch

from aiohttp import DummyCookieJar
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import CoreState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.recorder import get_instance
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.recorder.common import async_wait_recording_done

from custom_components.contact_energy_nz.const import DOMAIN
from custom_components.contact_energy_nz.coordinator import UsageCoordinator
from custom_components.contact_energy_nz.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.contact_energy_nz.history import (
    async_flush,
    async_store,
    async_store_broadband,
)
from custom_components.contact_energy_nz.models import Usage

from .fake import ACCOUNT, BILL, EMAIL, NZ, PASSWORD, PLAN, FakeContact

PACKAGE = "custom_components.contact_energy_nz"
SOON = timedelta(minutes=15)
NORMAL = timedelta(hours=6)


@pytest.fixture(autouse=True)
def contact(recorder_mock, enable_custom_integrations):
    fake = FakeContact()
    with (
        patch(f"{PACKAGE}.config_flow.async_create_clientsession", return_value=fake),
        patch(f"{PACKAGE}.coordinator.REQUEST_SPACING", 0),
    ):
        yield fake


def add_login(hass, email=EMAIL, **kwargs):
    """Add a login without setting it up."""
    defaults = {"title": "Contact Energy", "minor_version": 2}
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=email,
        data={"email": email, "password": PASSWORD},
        **{**defaults, **kwargs},
    )
    entry.add_to_hass(hass)
    return entry


async def finish(hass):
    """Wait for everything that has started, and for its history to be stored."""
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)


async def setup(hass, entry=None):
    entry = entry or add_login(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await finish(hass)
    return entry


async def update_usage(hass, entry):
    await entry.runtime_data.usage.async_refresh()
    await finish(hass)


async def let_pass(hass, time):
    """Run whatever is due within some time."""
    async_fire_time_changed(hass, dt_util.utcnow() + time + timedelta(minutes=1))
    await finish(hass)


@contextmanager
def watch_saving():
    """Give a list of the statistics that may not be stored yet."""
    unsaved = []

    def save(hass, metadata, rows):
        unsaved.append(metadata["statistic_id"])
        async_add_external_statistics(hass, metadata, rows)

    async def flush(hass):
        await async_flush(hass)
        unsaved.clear()

    with (
        patch(f"{PACKAGE}.history.async_add_external_statistics", save),
        patch(f"{PACKAGE}.coordinator.async_flush", flush),
    ):
        yield unsaved


async def stored(hass, suffix, owner="111", since=None):
    stat_id = f"{DOMAIN}:{owner}_{suffix}"
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        since or dt_util.utcnow() - timedelta(days=600),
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


def days_of(rows):
    return [
        dt_util.utc_from_timestamp(row["start"]).astimezone(NZ).date() for row in rows
    ]


def hourly_requests(contact):
    """Return the first and last day of each request for hourly usage."""
    return [
        (params["from"], params["to"])
        for _, _, params in contact.calls
        if params and params.get("interval") == "hourly"
    ]


def account_with(contracts=None, more_accounts=()):
    detail = ACCOUNT["accountDetail"]
    if contracts is not None:
        detail = {**detail, "contracts": contracts}
    summary = [*ACCOUNT["accountsSummary"], *more_accounts]
    return {**ACCOUNT, "accountDetail": detail, "accountsSummary": summary}


ONLY_ELECTRICITY = ACCOUNT["accountDetail"]["contracts"][:1]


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
    # Starting up is quicker if requests don't wait for each other.
    assert 1 < contact.most_open <= 4

    rows = await stored(hass, "consumption")
    assert_continuous(rows, contact.history_from, contact.published_to)
    assert (await stored(hass, "cost"))[-1]["sum"] == pytest.approx(len(rows) * 0.25)
    # No off-peak series for an account that never has any.
    assert await stored(hass, "offpeak_consumption") == []


async def test_second_update_adds_only_the_new_day(hass, contact):
    entry = await setup(hass)
    before = await stored(hass, "consumption")
    contact.published_to += timedelta(days=1)
    await update_usage(hass, entry)
    after = await stored(hass, "consumption")
    assert len(after) - len(before) in (23, 24, 25)
    assert after[-1]["sum"] == pytest.approx(len(after))
    totals = [row["sum"] for row in after]
    assert totals == sorted(totals)


@pytest.mark.parametrize("ranges_work", [True, False])
@pytest.mark.parametrize(
    ("failing", "wait"),
    [
        # The newest days are read again in every update anyway.
        ((1,), NORMAL),
        ((20, 50), SOON),
        (range(20, 30), SOON),
    ],
)
async def test_failing_days_are_filled_in_later(
    hass, contact, ranges_work, failing, wait
):
    contact.ranges_work = ranges_work
    contact.failing_days = {contact.published_to - timedelta(days=n) for n in failing}
    entry = await setup(hass)
    assert not contact.failing_days & set(days_of(await stored(hass, "consumption")))
    assert entry.runtime_data.usage.update_interval == wait

    contact.failing_days = set()
    await let_pass(hass, wait)
    rows = await stored(hass, "consumption")
    assert_continuous(rows, contact.history_from, contact.published_to)
    assert entry.data["history_done"] == ["111"]
    assert entry.runtime_data.usage.update_interval == NORMAL


async def test_gaps_left_by_earlier_versions_are_filled(hass, contact):
    """They could miss days and late costs, yet note that history was complete."""
    missing = {contact.published_to - timedelta(days=n) for n in (20, 21, 50)}
    contact.failing_days = missing
    contact.costs_to = contact.published_to - timedelta(days=15)
    entry = await setup(hass)
    await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "history_done": ["111"]}, minor_version=1
    )
    rows = await stored(hass, "consumption")
    assert not missing & set(days_of(rows))
    assert len(await stored(hass, "cost")) < len(rows)

    contact.failing_days = set()
    contact.costs_to = None
    await setup(hass, entry)
    rows = await stored(hass, "consumption")
    assert_continuous(rows, contact.history_from, contact.published_to)
    costs = await stored(hass, "cost")
    assert len(costs) == len(rows)
    assert costs[-1]["sum"] == pytest.approx(len(rows) * 0.25)


async def test_late_costs_are_added(hass, contact):
    contact.costs_to = contact.published_to - timedelta(days=12)
    entry = await setup(hass)
    assert days_of(await stored(hass, "cost"))[-1] == contact.costs_to

    contact.costs_to = None
    await update_usage(hass, entry)
    costs = await stored(hass, "cost")
    assert len(costs) == len(await stored(hass, "consumption"))
    assert costs[-1]["sum"] == pytest.approx(len(costs) * 0.25)


async def test_history_is_fetched_again_if_it_is_deleted(hass, contact):
    contact.history_from = contact.published_to - timedelta(days=120)
    entry = await setup(hass)
    await update_usage(hass, entry)
    get_instance(hass).async_clear_statistics(
        [f"{DOMAIN}:111_consumption", f"{DOMAIN}:111_cost"]
    )
    await async_wait_recording_done(hass)
    assert not await stored(hass, "consumption")

    await update_usage(hass, entry)
    rows = await stored(hass, "consumption")
    assert_continuous(rows, contact.history_from, contact.published_to)


@pytest.mark.parametrize("new_service", [False, True])
async def test_interrupted_import_carries_on(hass, contact, new_service):
    contact.ranges_work = False
    contact.history_from = contact.published_to - timedelta(days=200)
    entry = add_login(hass)
    if new_service:
        contact.account = account_with([])
        await setup(hass, entry)
        contact.account = ACCOUNT

    def on_usage(contract, interval, day):
        if day == contact.published_to - timedelta(days=120):
            contact.on_usage = None
            hass.async_create_task(hass.config_entries.async_unload(entry.entry_id))

    contact.on_usage = on_usage
    if new_service:
        await entry.runtime_data.account.async_refresh()
        await finish(hass)
    else:
        await setup(hass, entry)
    assert entry.state is ConfigEntryState.NOT_LOADED
    saved = {str(day) for day in days_of(await stored(hass, "consumption"))}
    assert 60 < len(saved) < 180

    contact.calls.clear()
    await setup(hass, entry)
    rows = await stored(hass, "consumption")
    assert_continuous(rows, contact.history_from, contact.published_to)
    # Besides the newest days, nothing that was saved is asked for again.
    asked = {first for first, last in hourly_requests(contact) if first == last}
    assert len(asked & saved) < 10


async def test_interrupted_save_loses_nothing(hass, contact):
    """A day with usage isn't asked for again, so that has to be saved last."""
    older = []

    def save(hass, metadata, rows):
        ours = metadata["statistic_id"].startswith(f"{DOMAIN}:111_")
        if ours and rows[0]["start"] < dt_util.utcnow() - timedelta(days=30):
            older.append(metadata["statistic_id"])
            if len(older) == 2:
                raise OSError("Interrupted")
        async_add_external_statistics(hass, metadata, rows)

    with patch(f"{PACKAGE}.history.async_add_external_statistics", save):
        entry = await setup(hass)
    assert len(older) == 2
    assert entry.runtime_data.usage.update_interval == SOON
    await let_pass(hass, SOON)
    rows = await stored(hass, "consumption")
    assert_continuous(rows, contact.history_from, contact.published_to)
    assert_costs(await stored(hass, "cost"), 0.25, len(rows))


async def test_history_is_noted_as_complete_only_once_saved(hass, contact):
    """That outlasts a crash, so anything lost after it would never be asked for."""
    when_noted = []
    set_done = UsageCoordinator._set_done

    def note(self, contract_id, done):
        if done:
            when_noted.append(list(unsaved))
        set_done(self, contract_id, done)

    with watch_saving() as unsaved, patch.object(UsageCoordinator, "_set_done", note):
        entry = await setup(hass)
    assert entry.data["history_done"] == ["111"]
    assert when_noted == [[]]


async def test_closed_service_needs_few_requests(hass, contact):
    contact.published_to -= timedelta(days=60)
    entry = await setup(hass)
    assert state(hass, "111_latest_day") == contact.published_to.isoformat()
    contact.calls.clear()
    await update_usage(hass, entry)
    assert len(hourly_requests(contact)) < 10


async def test_update_stops_if_contact_says_too_many_requests(hass, contact):
    contact.broken = {"/usage/v2/111": 429}
    await setup(hass)
    assert len(hourly_requests(contact)) == 1


async def test_history_grows_while_every_sensor_is_disabled(hass, contact):
    await setup(hass, add_login(hass, pref_disable_new_entities=True))
    assert state(hass, "111_latest_day") is None
    contact.published_to += timedelta(days=1)
    await let_pass(hass, NORMAL)
    rows = await stored(hass, "consumption")
    assert_continuous(rows, contact.history_from, contact.published_to)


async def test_diagnostics_hold_no_values(hass):
    entry = await setup(hass)
    dumped = json.dumps(await async_get_config_entry_diagnostics(hass, entry))
    assert "interactive_bill" in dumped
    for secret in (EMAIL, PASSWORD, "Secret Person", "Example Street", "ICP-", "12.34"):
        assert secret not in dumped


async def test_diagnostics_after_setup_failed(hass, contact):
    entry = add_login(hass)
    found = await async_get_config_entry_diagnostics(hass, entry)
    assert found["state"] == "not_loaded"

    contact.broken = {"/accounts": 502}
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    found = await async_get_config_entry_diagnostics(hass, entry)
    assert json.dumps(found)
    assert found["state"] == "setup_retry"
    assert found["responses"]["accounts"] == ["HTTP 502"]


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
    assert result["title"] == "Contact Energy"
    assert result["data"] == {"email": EMAIL, "password": PASSWORD}
    await finish(hass)


async def choose_gst(hass, entry, include):
    """Change the setting on its form, which sets the login up again."""
    forms = hass.config_entries.options
    form = await forms.async_init(entry.entry_id)
    assert form["type"] == "form"
    result = await forms.async_configure(form["flow_id"], {"include_gst": include})
    assert result["type"] == "create_entry"


async def name_of(hass, suffix, owner="111"):
    stat_id = f"{DOMAIN}:{owner}_{suffix}"
    found = await get_instance(hass).async_add_executor_job(
        partial(get_metadata, hass, statistic_ids={stat_id})
    )
    return found[stat_id][1]["name"]


async def test_costs_can_include_gst(hass, contact):
    entry = await setup(hass)
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    ids = {entity.unique_id: entity.entity_id for entity in entities}
    usage, costs = await stored(hass, "consumption"), await stored(hass, "cost")
    assert_costs(costs, 0.25, len(usage))
    assert await name_of(hass, "cost") == "Contact Energy 111 cost excl. GST"

    await choose_gst(hass, entry, True)
    await finish(hass)
    assert_costs(await stored(hass, "cost"), 0.2875, len(usage))
    assert await name_of(hass, "cost") == "Contact Energy 111 cost incl. GST"
    months = await stored(hass, "monthly_cost", "222")
    assert [row["state"] for row in months] == [28.75, 14.375]
    assert float(state(hass, "111_month_cost")) == 14.375
    assert float(state(hass, "111_day_cost")) == pytest.approx(
        float(state(hass, "111_day_energy")) * 0.2875
    )
    shown = hass.states.get(ids["111_month_cost"])
    assert shown.name.endswith("This month cost (incl. GST)")
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["costs_include_gst"] is True
    # Everything else stays as it was.
    assert await stored(hass, "consumption") == usage
    assert float(state(hass, "111_rate_peak")) == pytest.approx(0.23)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert {entity.unique_id: entity.entity_id for entity in entities} == ids

    await choose_gst(hass, entry, False)
    await finish(hass)
    assert await stored(hass, "cost") == costs
    assert await name_of(hass, "cost") == "Contact Energy 111 cost excl. GST"
    assert float(state(hass, "111_month_cost")) == 12.5


async def test_past_costs_follow_the_gst_setting_when_contact_is_down(hass, contact):
    entry = await setup(hass)
    # From before this home had a smart meter, and named as the first version did
    start = (dt_util.utcnow() - timedelta(days=500)).replace(
        minute=0, second=0, microsecond=0
    )
    with patch(f"{PACKAGE}.history.EXCLUDES_GST", ""):
        await async_store(hass, "111_monthly", "Old", {start: Usage(100, 20)}, False)
    await async_wait_recording_done(hass)
    assert await name_of(hass, "monthly_cost") == "Old cost"

    contact.broken = {"/usage/v2/111": 502, "/usage/v2/222": 502}
    await choose_gst(hass, entry, True)
    await finish(hass)
    assert state(hass, "111_month_cost") == "unavailable"
    rows = await stored(hass, "consumption")
    assert_costs(await stored(hass, "cost"), 0.2875, len(rows))
    assert_costs(await stored(hass, "monthly_cost"), 23, 1)
    months = await stored(hass, "monthly_cost", "222")
    assert [row["state"] for row in months] == [28.75, 14.375]


async def test_converted_costs_are_saved_before_they_are_read_again(hass, contact):
    """Otherwise, any that are read half way through could be converted twice."""
    entry = await setup(hass)
    when_asked = []
    contact.on_usage = lambda *_: when_asked.append(list(unsaved))
    with watch_saving() as unsaved:
        await choose_gst(hass, entry, True)
        await finish(hass)
    assert when_asked[0] == []
    assert await name_of(hass, "monthly_cost", "222") == (
        "Contact Energy 222 monthly cost incl. GST"
    )


async def test_gst_setting_changed_just_before_a_restart(hass, contact):
    entry = await setup(hass)
    await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_update_entry(entry, options={"include_gst": True})
    hass.set_state(CoreState.starting)
    await setup(hass, entry)
    rows = await stored(hass, "consumption")
    assert_costs(await stored(hass, "cost"), 0.2875, len(rows))
    assert await name_of(hass, "cost") == "Contact Energy 111 cost incl. GST"


async def test_gst_setting_changed_during_the_first_import(hass, contact):
    contact.ranges_work = False
    entry = add_login(hass)

    def on_usage(contract, interval, day):
        if day == contact.published_to - timedelta(days=50):
            contact.on_usage = None
            hass.async_create_task(choose_gst(hass, entry, True))

    contact.on_usage = on_usage
    await setup(hass, entry)
    assert entry.options == {"include_gst": True}
    rows = await stored(hass, "consumption")
    assert_continuous(rows, contact.history_from, contact.published_to)
    assert_costs(await stored(hass, "cost"), 0.2875, len(rows))


async def test_account_on_two_logins_is_shown_once(hass, contact, caplog):
    first = await setup(hass)
    contact.email = "other@example.invalid"
    second = await setup(hass, add_login(hass, contact.email))
    assert second.state is ConfigEntryState.LOADED
    registry = er.async_get(hass)
    assert er.async_entries_for_config_entry(registry, first.entry_id)
    assert not er.async_entries_for_config_entry(registry, second.entry_id)
    assert "unique ID" not in caplog.text

    await hass.config_entries.async_remove(first.entry_id)
    await let_pass(hass, NORMAL)
    assert float(state(hass, "500_balance")) == 12.34
    assert float(state(hass, "111_month_energy")) == 50


async def test_login_that_adds_no_accounts_is_refused(hass, contact):
    await setup(hass)
    contact.email = "other@example.invalid"
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"email": contact.email, "password": PASSWORD}
    )
    assert result["reason"] == "accounts_shown"


async def test_email_address_stays_out_of_the_log(hass, contact, caplog):
    """Home Assistant logs titles, which used to be the email address."""
    contact.password = "changed"
    entry = await setup(hass, add_login(hass, title=EMAIL, minor_version=1))
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.title == "Contact Energy"
    assert "could not authenticate" in caplog.text
    assert EMAIL not in caplog.text


async def test_titles_from_earlier_versions(hass, contact):
    titles = []
    for email, title in (
        (EMAIL, "My own title"),
        ("a@example.invalid", "a@example.invalid"),
        ("b@example.invalid", "b@example.invalid"),
    ):
        entry = add_login(hass, email, title=title, minor_version=1)
        await setup(hass, entry)
        titles.append(entry.title)
    assert titles == ["My own title", "Contact Energy", "Contact Energy 2"]


async def test_setup_retries_do_not_resend_the_password(hass, contact):
    contact.broken = {"/login": 503}
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    for _ in range(3):
        await let_pass(hass, SOON)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert "next try in 5 min" in entry.reason
    assert contact.logins == 1

    contact.broken = {}
    entry.runtime_data.client._sign_in_after = 0
    await let_pass(hass, SOON)
    assert entry.state is ConfigEntryState.LOADED
    assert contact.logins == 2


async def test_each_try_has_a_session_of_its_own_without_cookies(hass, contact):
    sessions = []

    def create(hass, **kwargs):
        """Make a real session, but have the stand-in answer its requests."""
        session = async_create_clientsession(hass, **kwargs)

        def request(*args, **kwargs):
            assert not session.closed
            return contact.request(*args, **kwargs)

        session.request = request
        sessions.append(session)
        return session

    with patch(f"{PACKAGE}.config_flow.async_create_clientsession", create):
        contact.broken = {"/accounts": 502}
        entry = await setup(hass)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert sessions[0].closed
        contact.broken = {}
        await let_pass(hass, SOON)
        assert entry.state is ConfigEntryState.LOADED
    # The client is kept between tries, and with it the sign-in.
    assert contact.logins == 1
    assert entry.runtime_data.client.session is sessions[-1]
    assert all(isinstance(s.cookie_jar, DummyCookieJar) for s in sessions)
    await hass.config_entries.async_unload(entry.entry_id)
    assert all(s.closed for s in sessions)


async def test_updates_that_people_ask_for_are_spaced_out(hass, contact):
    """Anyone who can sign in to Home Assistant can ask, as often as they like."""
    await async_setup_component(hass, "homeassistant", {})
    await setup(hass)
    registry = er.async_get(hass)
    sensors = [
        registry.async_get_entity_id("sensor", DOMAIN, key)
        for key in ("500_balance", "111_month_energy")
    ]

    def updates():
        """Count the updates of the account and of the usage."""
        calls = contact.calls
        return (
            sum(path == "/accounts/v2" for _, path, _ in calls),
            sum(
                path == "/usage/v2/111" and params["interval"] == "monthly"
                for _, path, params in calls
            ),
        )

    assert updates() == (1, 1)
    for seconds in range(0, 240, 20):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
        await hass.services.async_call(
            "homeassistant", "update_entity", {"entity_id": sensors}, blocking=True
        )
        await finish(hass)
    assert updates() == (2, 2)

    # One more update covers everything that was asked for in the meantime.
    await let_pass(hass, timedelta(minutes=5))
    assert updates() == (3, 3)


async def test_only_so_many_accounts_and_services_are_shown(hass, contact, caplog):
    def give(first):
        """Have a login with many accounts and services that all start from a number."""
        contact.account = account_with(
            [{"id": str(first + n), "contractType": 2} for n in range(20)],
            [{"id": str(first + n)} for n in range(20)],
        )

    with (
        patch(f"{PACKAGE}.coordinator.MAX_ACCOUNTS", 3),
        patch(f"{PACKAGE}.coordinator.MAX_SERVICES", 4),
    ):
        give(1000)
        entry = await setup(hass)
        # Different ones each time don't count as new.
        for more in (2000, 3000):
            give(more)
            await entry.runtime_data.account.async_refresh()
            await finish(hass)
    devices = {
        identifier
        for device in dr.async_entries_for_config_entry(
            dr.async_get(hass), entry.entry_id
        )
        for _, identifier in device.identifiers
    }
    assert devices == {
        *(f"account_{i}" for i in (500, 1000, 1001)),
        *(f"contract_{i}" for i in (1000, 1001, 1002, 1003)),
    }
    for what in ("3 accounts", "4 services"):
        assert f"Only the first {what} on this login are shown" in caplog.text


async def test_only_so_many_sensors_are_added(hass, contact):
    contact.account = account_with(ONLY_ELECTRICITY)
    with patch(f"{PACKAGE}.entity.MAX_ENTITIES", 20):
        entry = await setup(hass)
        contact.account = ACCOUNT
        await entry.runtime_data.account.async_refresh()
        await finish(hass)
    sensors = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert sum(sensor.domain == "sensor" for sensor in sensors) == 20


async def test_only_so_many_meter_registers_are_shown(hass, contact):
    registers = [{"id": str(n), "previousMeterReading": "1"} for n in range(200)]
    devices = [{"id": str(n), "registers": registers} for n in range(3)]
    contact.account = account_with(
        [{"id": "111", "contractType": 1, "devices": devices}]
    )
    entry = await setup(hass)
    sensors = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert sum("_meter_reading_" in sensor.unique_id for sensor in sensors) == 50


async def test_usage_outside_the_dates_asked_for_is_ignored(hass, contact):
    contact.odd_dates = [datetime(year, 6, 1) for year in (1995, 2020, 2095, 9990)]
    await setup(hass)
    today = datetime.now(NZ).date()
    for suffix, owner in (("monthly_consumption", "222"), ("broadband", "500")):
        rows = await stored(hass, suffix, owner, since=datetime(1990, 1, 1, tzinfo=NZ))
        assert rows
        for day in days_of(rows):
            assert today - timedelta(days=500) < day <= today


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
        # Look when older history is first asked for.
        older = day < contact.published_to - timedelta(days=7)
        if interval == "hourly" and older and not seen:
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
    assert state(hass, "500_bill_period_end") == "2026-11-30"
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


@pytest.mark.parametrize(("status", "wait"), [(404, NORMAL), (502, SOON)])
async def test_bill_that_was_missing_appears(hass, contact, status, wait):
    """A new customer has no bill yet, which isn't an error."""
    contact.broken = {"/interactive-bill": status}
    entry = await setup(hass)
    assert state(hass, "500_bill_charges") is None
    assert state(hass, "111_rate_peak") is None
    assert entry.runtime_data.account.update_interval == wait

    contact.broken = {}
    await let_pass(hass, wait)
    assert float(state(hass, "500_bill_charges")) == 210.5
    assert float(state(hass, "111_rate_peak")) == pytest.approx(0.23)
    assert entry.runtime_data.account.update_interval == NORMAL


async def test_services_that_were_missing_appear(hass, contact):
    contact.account = account_with(more_accounts=[{"id": "600"}])
    contact.second_account_status = 502
    contact.broken = {"/devoli": 502, "/usage/v2/plan-details": 502}
    await setup(hass)
    for key in ("777_month_energy", "500_broadband_period", "444_monthly_price"):
        assert state(hass, key) is None

    contact.broken = {}
    contact.second_account_status = 200
    await let_pass(hass, SOON)
    assert float(state(hass, "777_month_energy")) == 50
    assert float(state(hass, "500_broadband_period")) == 50.5
    assert float(state(hass, "444_monthly_price")) == 85


async def test_service_that_appears_during_a_usage_update(hass, contact):
    """Home Assistant ignores a request for an update while one is running."""
    contact.account = account_with(ONLY_ELECTRICITY)
    entry = add_login(hass)

    def on_usage(contract, interval, day):
        contact.on_usage = None
        contact.account = ACCOUNT
        hass.async_create_task(entry.runtime_data.account.async_refresh())

    contact.on_usage = on_usage
    await setup(hass, entry)
    assert float(state(hass, "222_month_energy")) == 50


async def test_parts_that_fail_keep_their_last_values(hass, contact):
    entry = await setup(hass)
    contact.broken = {
        path: 502 for path in ("/devoli", "/interactive-bill", "/usage/v2/plan-details")
    }
    await entry.runtime_data.account.async_refresh()
    assert entry.runtime_data.account.update_interval == SOON
    assert state(hass, "111_plan") == "Example Plan"
    assert state(hass, "111_plan_end") == "2027-06-30"
    assert float(state(hass, "111_rate_peak")) == pytest.approx(0.23)
    assert float(state(hass, "500_broadband_period")) == 50.5


async def test_months_stay_if_only_hours_fail(hass, contact):
    contact.account = account_with(ONLY_ELECTRICITY)
    entry = await setup(hass)
    contact.failing_before = contact.published_to + timedelta(days=30)
    await update_usage(hass, entry)
    assert float(state(hass, "111_month_energy")) == 50
    assert state(hass, "111_latest_day") == contact.published_to.isoformat()
    assert entry.runtime_data.usage.update_interval == SOON


async def test_failed_updates_are_tried_again_sooner(hass, contact):
    entry = await setup(hass)
    account = entry.runtime_data.account
    assert account.update_interval == NORMAL
    contact.broken = {"/accounts": 502}
    waits = []
    for _ in range(7):
        await account.async_refresh()
        waits.append(account.update_interval / timedelta(minutes=1))
    assert waits == [15, 30, 60, 120, 240, 360, 360]
    assert state(hass, "500_balance") == "unavailable"

    contact.broken = {}
    await let_pass(hass, NORMAL)
    assert float(state(hass, "500_balance")) == 12.34
    assert account.update_interval == NORMAL


@pytest.mark.parametrize("status", [200, 404, 502])
async def test_unusual_or_failing_second_account(hass, contact, caplog, status):
    contact.account = account_with(more_accounts=[{"id": "600"}])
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
    days = days_of(rows)
    assert (days[0], days[-1]) == (first_day, last_day)
    # The made-up data has no second 2 am when daylight saving ends.
    gaps = [b - a for a, b in zip(starts, starts[1:], strict=False)]
    assert max(gaps) <= 2 * 3600
    assert sum(gap > 3600 for gap in gaps) <= 1
    assert [row["sum"] for row in rows] == pytest.approx(range(1, len(rows) + 1))


def assert_costs(rows, each, count):
    """Check that every row has the same cost, and that the totals add up."""
    assert [row["state"] for row in rows] == pytest.approx([each] * count)
    totals = [each * n for n in range(1, count + 1)]
    assert [row["sum"] for row in rows] == pytest.approx(totals)


@pytest.mark.parametrize("ranges_work", [True, False])
async def test_older_history_is_added_once(hass, contact, ranges_work):
    contact.ranges_work = ranges_work
    contact.history_from = contact.published_to - timedelta(days=200)
    entry = await setup(hass)
    rows = await stored(hass, "consumption")
    assert_continuous(rows, contact.history_from, contact.published_to)
    assert entry.data["history_done"] == ["111"]
    if ranges_work:
        assert len(contact.calls) < 70

    contact.calls.clear()
    await update_usage(hass, entry)
    assert len(contact.calls) < 15
    assert len(await stored(hass, "consumption")) == len(rows)


async def test_older_history_carries_on_after_a_failure(hass, contact):
    contact.failing_before = contact.published_to - timedelta(days=130)
    contact.history_from = contact.published_to - timedelta(days=200)
    entry = await setup(hass)
    assert "history_done" not in entry.data
    partial = await stored(hass, "consumption")
    assert_continuous(partial, contact.failing_before, contact.published_to)

    contact.failing_before = None
    await update_usage(hass, entry)
    complete = await stored(hass, "consumption")
    assert_continuous(complete, contact.history_from, contact.published_to)
    assert entry.data["history_done"] == ["111"]


async def test_broadband_history(hass, contact):
    await setup(hass)
    rows = await stored(hass, "broadband", "500")
    assert [row["sum"] for row in rows] == [100.5, 301.0]


async def test_broadband_history_has_no_gap_after_an_outage(hass, contact):
    today = datetime.now(NZ).date()
    await async_store_broadband(hass, "500", {today - timedelta(days=60): 1.0})
    await async_wait_recording_done(hass)
    contact.broadband_from = today - timedelta(days=90)
    await setup(hass)
    rows = await stored(hass, "broadband", "500")
    assert days_of(rows) == [today - timedelta(days=n) for n in range(60, 0, -1)]
    assert rows[-1]["sum"] == 60


async def test_broadband_bundled_with_electricity(hass, contact):
    energy, broadband = PLAN["premises"][0]["services"]
    bundled = {
        **broadband,
        "serviceType": "BROADBAND",
        "consumptionRangeDescription": "Example Fibre",
        "contract": {"contractId": "111"},
    }
    contact.account = account_with(ONLY_ELECTRICITY)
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
        await update_usage(hass, entry)
    contact.calls.clear()
    await update_usage(hass, entry)
    oldest = str(contact.failing_before)
    assert all(first >= oldest for first, _ in hourly_requests(contact))
    assert entry.runtime_data.usage.update_interval == NORMAL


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
    assert not hourly_requests(contact)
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

    assert (await stored(hass, "monthly_consumption", "222"))[-1]["sum"] == 150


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
    contact.account = account_with([contract])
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
