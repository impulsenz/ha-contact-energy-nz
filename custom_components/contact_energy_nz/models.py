"""Turns Contact Energy's responses into the values the integration uses."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
import math
from typing import Any

ELECTRICITY = "electricity"
GAS = "gas"
OTHER = "other"


@dataclass(frozen=True)
class Contract:
    """One service on an account."""

    contract_id: str
    account_id: str
    kind: str
    details: dict[str, Any] = field(repr=False)


@dataclass
class AccountData:
    """Everything known about a login apart from usage."""

    # Keyed by account id
    accounts: dict[str, dict[str, Any]]
    # Keyed by contract id
    contracts: dict[str, Contract]
    plans: dict[str, str]


@dataclass(frozen=True)
class Usage:
    """Usage over one period. Energy in kWh, cost in NZD; None if not given."""

    energy: float
    cost: float | None = None
    offpeak_energy: float | None = None
    offpeak_cost: float | None = None
    free_energy: float | None = None


@dataclass
class UsageData:
    """The newest usage for one contract."""

    latest_day: date | None = None
    day: Usage | None = None
    # Keyed by the first day of the month
    months: dict[date, Usage] = field(default_factory=dict)


def lookup(data: Any, *path: str) -> Any:
    """Follow keys through nested objects; None if any is missing."""
    for key in path:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def has_path(data: Any, *path: str) -> bool:
    """Whether the field exists, even if it is null at the moment."""
    parent = lookup(data, *path[:-1])
    return isinstance(parent, dict) and path[-1] in parent


def number(value: Any) -> float | None:
    """Read a finite number that may be sent as text."""
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def text(value: Any) -> str | None:
    """Read non-empty text short enough to be a state."""
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:255]


def day(value: Any) -> date | None:
    """Read a date in any of the formats Contact uses."""
    if not isinstance(value, str):
        return None
    for date_format in ("%d %b %Y", "%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(value.strip(), date_format).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(value.strip()).date()
    except ValueError:
        return None


def identifier(value: Any) -> str | None:
    """Read an id sent as text or a whole number."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    return str(value).strip() or None


def account_ids(response: dict[str, Any]) -> list[str]:
    """Return the ids of every account on the login, without duplicates."""
    summary = response.get("accountsSummary")
    items = summary if isinstance(summary, list) else []
    ids = [identifier(lookup(item, "id")) for item in items]
    ids.append(identifier(lookup(response, "accountDetail", "id")))
    return list(dict.fromkeys(i for i in ids if i))


def parse_contracts(account_id: str, detail: dict[str, Any]) -> list[Contract]:
    """Return the contracts on an account."""
    contracts = []
    items = detail.get("contracts")
    for item in items if isinstance(items, list) else []:
        contract_id = identifier(lookup(item, "id")) or identifier(
            lookup(item, "contractId")
        )
        if contract_id:
            contracts.append(
                Contract(contract_id, account_id, _contract_kind(item), item)
            )
    return contracts


def _contract_kind(item: dict[str, Any]) -> str:
    code = item.get("contractType")
    if code is not None:
        return {"1": ELECTRICITY, "2": GAS}.get(str(code), OTHER)
    label = str(item.get("type") or "").lower()
    if "gas" in label:
        return GAS
    # Only electricity and gas connections have an ICP number.
    if item.get("icp") or label in ("energy", "electricity"):
        return ELECTRICITY
    return OTHER


def parse_plan_names(response: dict[str, Any]) -> dict[str, str]:
    """Return plan names by contract id."""
    names = {}
    premises = response.get("premises")
    for premise in premises if isinstance(premises, list) else []:
        services = lookup(premise, "services")
        for service in services if isinstance(services, list) else []:
            contract_id = identifier(lookup(service, "contract", "contractId"))
            name = text(lookup(service, "planDetails", "externalPlanDescription"))
            if contract_id and name:
                names[contract_id] = name
    return names


def parse_usage(row: dict[str, Any]) -> tuple[datetime, Usage] | None:
    """Read one usage record; None if it has no time or no usage yet."""
    energy = number(row.get("value"))
    unit = row.get("unit")
    if energy is None or (isinstance(unit, str) and unit.strip().lower() != "kwh"):
        return None
    try:
        start = datetime.fromisoformat(row["date"])
    except (KeyError, TypeError, ValueError):
        return None
    if start.tzinfo is None:
        return None
    return start, Usage(
        energy=energy,
        cost=number(row.get("dollarValue")),
        offpeak_energy=number(row.get("offpeakValue")),
        offpeak_cost=number(row.get("offpeakDollarValue")),
        free_energy=number(row.get("unchargedValue")),
    )


def parse_hours(rows: list[dict[str, Any]]) -> dict[datetime, Usage]:
    """Return hourly usage keyed by the start of the hour in UTC."""
    hours = {}
    for row in rows:
        if parsed := parse_usage(row):
            start, usage = parsed
            hours[start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)] = (
                usage
            )
    return hours


def parse_months(rows: list[dict[str, Any]]) -> dict[date, Usage]:
    """Return monthly usage keyed by the first day of the month."""
    months = {}
    for row in rows:
        if parsed := parse_usage(row):
            start, usage = parsed
            months[start.date().replace(day=1)] = usage
    return months


def total(hours: list[Usage]) -> Usage:
    """Add up hours; a field stays None if no hour has it."""

    def add(name: str) -> float | None:
        values = [v for hour in hours if (v := getattr(hour, name)) is not None]
        return round(sum(values), 3) if values else None

    return Usage(
        energy=add("energy") or 0.0,
        cost=add("cost"),
        offpeak_energy=add("offpeak_energy"),
        offpeak_cost=add("offpeak_cost"),
        free_energy=add("free_energy"),
    )


def running_totals(
    existing: list[tuple[datetime, float, float]],
    fresh: dict[datetime, float],
    previous_sum: float,
) -> list[tuple[datetime, float, float]]:
    """Merge new hours into stored (start, state, sum) rows and re-add the sums.

    Stored hours that Contact left out this time are kept. previous_sum is the
    total so far, used when no stored row falls inside the period.
    """
    values = {start: state for start, state, _ in existing}
    if existing:
        _, state, first_sum = min(existing)
        previous_sum = first_sum - state
    values.update(fresh)
    rows = []
    for start in sorted(values):
        previous_sum += values[start]
        rows.append((start, values[start], previous_sum))
    return rows
