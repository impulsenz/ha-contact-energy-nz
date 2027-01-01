"""Stores hourly usage as long-term statistics for the Energy dashboard.

Contact publishes usage a day or more late. A normal sensor would record it at
the time it arrived, so it is written to the hours it was actually used instead.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime, time
from functools import partial

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy, UnitOfInformation
from homeassistant.core import HomeAssistant
from homeassistant.util import slugify
from homeassistant.util.unit_conversion import EnergyConverter, InformationConverter

from .const import DOMAIN, NZ_TIME_ZONE
from .models import Usage, change_gst, running_totals

# Usage field, statistic id suffix, name and whether it is money. Consumption goes
# last, as a day counts as stored once it has that: if writing is interrupted, the
# whole day is asked for again.
SERIES = (
    ("cost", "cost", "cost", True),
    ("offpeak_energy", "offpeak_consumption", "off-peak consumption", False),
    ("offpeak_cost", "offpeak_cost", "off-peak cost", True),
    ("free_energy", "free_consumption", "free consumption", False),
    ("energy", "consumption", "consumption", False),
)
# How the names of costs end. The first versions said nothing, and left GST out.
INCLUDES_GST = " incl. GST"
EXCLUDES_GST = " excl. GST"


def statistic_id(contract_id: str, suffix: str) -> str:
    """Return the id of one of a contract's statistics."""
    return f"{DOMAIN}:{slugify(contract_id)}_{suffix}"


async def async_last_hour(hass: HomeAssistant, contract_id: str) -> datetime | None:
    """Return the newest hour stored for a contract."""
    last = await _async_last(hass, statistic_id(contract_id, "consumption"))
    return None if last is None else last[0]


async def _async_last(
    hass: HomeAssistant, stat_id: str
) -> tuple[datetime, float] | None:
    """Return the start and running total of a statistic's newest hour."""
    found = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, stat_id, True, {"sum"}
    )
    if not found.get(stat_id):
        return None
    row = found[stat_id][0]
    return datetime.fromtimestamp(row["start"], UTC), row.get("sum") or 0.0


async def async_complete_days(
    hass: HomeAssistant, contract_id: str, since: date
) -> set[date]:
    """Return the days with nothing missing from a contract's stored history."""
    usage, costs = [
        await get_instance(hass).async_add_executor_job(
            _rows_by_day, hass, statistic_id(contract_id, suffix), since
        )
        for suffix in ("consumption", "cost")
    ]
    # Contact can publish a day's cost later than its usage, or never give costs.
    first_cost = min(costs, default=date.max)
    return {
        day
        for day, hours in usage.items()
        # The day that daylight saving starts has 23 hours.
        if hours >= 23 and (day in costs or day < first_cost)
    }


async def async_broadband_days(
    hass: HomeAssistant, account_id: str, since: date
) -> set[date]:
    """Return the days with an account's broadband usage stored."""
    return set(
        await get_instance(hass).async_add_executor_job(
            _rows_by_day, hass, statistic_id(account_id, "broadband"), since
        )
    )


def _rows_by_day(hass: HomeAssistant, stat_id: str, since: date) -> Counter[date]:
    found = statistics_during_period(
        hass,
        datetime.combine(since, time(), NZ_TIME_ZONE).astimezone(UTC),
        None,
        {stat_id},
        # Days would start at midnight in Home Assistant's time zone, not Contact's.
        "hour",
        None,
        {"state"},
    )
    return Counter(
        datetime.fromtimestamp(row["start"], NZ_TIME_ZONE).date()
        for row in found.get(stat_id, [])
    )


async def async_flush(hass: HomeAssistant) -> None:
    """Wait until statistics written earlier can be read back.

    Waits for Home Assistant to finish starting, so never call it during setup.
    """
    await get_instance(hass).async_block_till_done()


async def async_store(
    hass: HomeAssistant,
    contract_id: str,
    name: str,
    hours: dict[datetime, Usage],
    include_gst: bool,
) -> None:
    """Write hours, updating the totals that follow.

    Costs stored before the GST setting was changed are converted to match it, even
    if there are no hours to write.
    """
    for attribute, suffix, label, is_money in SERIES:
        stat_id = statistic_id(contract_id, suffix)
        fresh = {
            start: value
            for start, usage in hours.items()
            if (value := getattr(usage, attribute)) is not None
        }
        convert = None
        if is_money:
            label += INCLUDES_GST if include_gst else EXCLUDES_GST
            if await _async_includes_gst(hass, stat_id) is not include_gst:
                convert = partial(change_gst, include=include_gst)
        await _async_write(
            hass,
            stat_id,
            f"{name} {label}",
            "NZD" if is_money else UnitOfEnergy.KILO_WATT_HOUR,
            None if is_money else EnergyConverter.UNIT_CLASS,
            fresh,
            convert,
        )


async def _async_includes_gst(hass: HomeAssistant, stat_id: str) -> bool:
    """Return whether GST is in the costs that are stored now.

    Home Assistant saves a statistic's name together with its figures, so going by
    the name is right even if an earlier conversion was interrupted.
    """
    found = await get_instance(hass).async_add_executor_job(
        partial(get_metadata, hass, statistic_ids={stat_id})
    )
    name = found[stat_id][1]["name"] if stat_id in found else None
    return (name or "").endswith(INCLUDES_GST)


async def async_store_broadband(
    hass: HomeAssistant, account_id: str, days: dict[date, float]
) -> None:
    """Write daily broadband usage, in GB, at the start of each day."""
    if not days:
        return
    fresh = {
        datetime.combine(day, time(), NZ_TIME_ZONE).astimezone(UTC): used
        for day, used in days.items()
    }
    await _async_write(
        hass,
        statistic_id(account_id, "broadband"),
        f"Contact Energy {account_id} broadband",
        UnitOfInformation.GIGABYTES,
        InformationConverter.UNIT_CLASS,
        fresh,
    )


async def _async_write(
    hass: HomeAssistant,
    stat_id: str,
    name: str,
    unit: str,
    unit_class: str | None,
    fresh: dict[datetime, float],
    convert: Callable[[float], float] | None = None,
) -> None:
    """Add to a statistic, first converting everything in it if asked to."""
    if not fresh and convert is None:
        return
    last = await _async_last(hass, stat_id)
    if last is None and not any(fresh.values()):
        # Don't create, for example, an off-peak series on a flat-rate plan.
        return
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        min(fresh) if convert is None else datetime.fromtimestamp(0, UTC),
        None,
        {stat_id},
        "hour",
        None,
        {"state", "sum"},
    )
    existing = [
        (
            datetime.fromtimestamp(row["start"], UTC),
            row.get("state") or 0.0,
            row.get("sum") or 0.0,
        )
        for row in found.get(stat_id, [])
    ]
    if convert is not None:
        existing = [(s, convert(state), convert(total)) for s, state, total in existing]
    rows = running_totals(existing, fresh, last[1] if last else 0.0)
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=name,
            source=DOMAIN,
            statistic_id=stat_id,
            unit_class=unit_class,
            unit_of_measurement=unit,
        ),
        [StatisticData(start=s, state=v, sum=t) for s, v, t in rows],
    )
