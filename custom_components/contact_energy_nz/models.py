"""Turns Contact Energy's responses into the values the integration uses."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import UTC, date, datetime, tzinfo
import re
from typing import Any

ELECTRICITY = "electricity"
GAS = "gas"
LPG = "LPG"
BROADBAND = "broadband"
OTHER = "other"
# Added to a charge's name for the first price, when a bill lists two
OTHER_PRICE = " (other price)"
# Most objects read from one list. The longest real one has 15 months of days.
MAX_ITEMS = 1000


@dataclass(frozen=True)
class Contract:
    """One service on an account."""

    contract_id: str
    account_id: str
    kind: str
    details: dict[str, Any] = field(repr=False)

    @property
    def is_energy(self) -> bool:
        """Whether Contact has usage in kWh for it."""
        return self.kind in (ELECTRICITY, GAS, LPG)

    @property
    def hourly(self) -> bool:
        """Whether there are hourly figures: only from electricity smart meters."""
        meter = str(self.details.get("meterType")).upper()
        return self.kind == ELECTRICITY and meter != "STANDARD METER"


@dataclass
class Plan:
    """A plan's terms. Money in NZD; None if not given."""

    name: str | None = None
    service: str | None = None
    start: date | None = None
    end: date | None = None
    exit_fee: float | None = None
    monthly_price: float | None = None

    def fill_from(self, other: Plan) -> None:
        """Take whatever isn't known here from another plan."""
        for item in fields(self):
            if getattr(self, item.name) is None:
                setattr(self, item.name, getattr(other, item.name))


@dataclass
class Bill:
    """Figures from the latest bill. Prices in NZD including GST."""

    charges: float | None = None
    issued: date | None = None
    period_start: date | None = None
    period_end: date | None = None
    # Price per unit, and per day, by contract id and then charge description
    rates: dict[str, dict[str, float]] = field(default_factory=dict)
    daily_charges: dict[str, dict[str, float]] = field(default_factory=dict)
    # Solar: price per unit excluding GST, and units sold, by contract id
    export_rates: dict[str, dict[str, float]] = field(default_factory=dict)
    exported: dict[str, float] = field(default_factory=dict)
    # Total including GST for each kind of service
    services: dict[str, float] = field(default_factory=dict)
    # What each rate is per, by charge description
    units: dict[str, str] = field(default_factory=dict)

    def unit(self, charge: str) -> str:
        """Return what a charge's rate is per."""
        return self.units.get(charge.removesuffix(OTHER_PRICE), "kWh")


@dataclass
class Broadband:
    """Broadband usage in GB, by the first day of the period."""

    periods: dict[date, float] = field(default_factory=dict)
    days: dict[date, float] = field(default_factory=dict)


@dataclass
class AccountData:
    """Everything known about a login apart from usage."""

    # Keyed by account id
    accounts: dict[str, dict[str, Any]]
    # Keyed by contract id
    contracts: dict[str, Contract]
    plans: dict[str, Plan]
    # Keyed by account id
    bills: dict[str, Bill] = field(default_factory=dict)
    broadband: dict[str, Broadband] = field(default_factory=dict)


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
    """Read a number that may be sent as text, unless it is too big to be real.

    Even one of those would spoil a running total for good.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if abs(result) < 1e10 else None


def money(value: Any) -> float | None:
    """Read an amount that may be written like $1,234.50."""
    if isinstance(value, str):
        value = value.replace("$", "").replace(",", "").strip()
    return number(value)


def text(value: Any) -> str | None:
    """Read non-empty text short enough to be a state.

    It ends up in names and logs, so line breaks become spaces and other characters
    that can't be seen are left out. So are < and >, as Home Assistant's pages have had
    flaws that let a name run code.
    """
    if not isinstance(value, str):
        return None
    line = " ".join(value[:1000].split())
    shown = "".join(c for c in line if c.isprintable() and c not in "<>")
    return shown.strip()[:255] or None


def day(value: Any) -> date | None:
    """Read a date in any of the formats Contact uses."""
    found = _read_date(value.strip()) if isinstance(value, str) else None
    return found if found and _is_real(found) else None


def _read_date(value: str) -> date | None:
    for date_format in ("%d %b %Y", "%Y%m%d"):
        try:
            return datetime.strptime(value, date_format).date()
        except ValueError:
            continue
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _is_real(moment: date) -> bool:
    """Whether a date isn't a stand-in for having none.

    Contact writes "no end date" as the year 9999. Years 1 and 1900 are other
    common stand-ins, and changing the time zone fails in years 1 and 9999.
    """
    return 1990 <= moment.year < 9999


# Up to 64 plain characters other than < and >, with a letter or digit among them. Ids
# are used in addresses, where ".." would lead somewhere else, and in some names.
_ID = re.compile(r"(?=[^A-Za-z0-9]{0,63}[A-Za-z0-9])[ -;=?-~]{1,64}")


def identifier(value: Any) -> str | None:
    """Read an id sent as text or a whole number."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    found = str(value).strip()
    return found if _ID.fullmatch(found) else None


def account_ids(response: dict[str, Any]) -> list[str]:
    """Return the ids of every account on the login, without duplicates."""
    ids = [identifier(item.get("id")) for item in items(response, "accountsSummary")]
    ids.append(identifier(lookup(response, "accountDetail", "id")))
    return list(dict.fromkeys(i for i in ids if i))


def parse_contracts(account_id: str, detail: dict[str, Any]) -> list[Contract]:
    """Return the contracts on an account."""
    contracts = []
    for item in items(detail, "contracts"):
        contract_id = identifier(item.get("id")) or identifier(item.get("contractId"))
        if contract_id:
            contract = Contract(contract_id, account_id, _contract_kind(item), item)
            contracts.append(contract)
            if contract.is_energy and item.get("broadband"):
                contracts.append(
                    Contract(_bundled_id(contract_id), account_id, BROADBAND, {})
                )
    return contracts


def _bundled_id(contract_id: str) -> str:
    """Return the key for broadband that shares its contract with energy."""
    return f"{contract_id}:broadband"


def _contract_kind(item: dict[str, Any]) -> str:
    code = item.get("contractType")
    if code is not None:
        kinds = {"1": ELECTRICITY, "2": GAS, "3": LPG, "4": BROADBAND}
        return kinds.get(str(code), OTHER)
    label = str(item.get("type") or "").lower()
    if "lpg" in label:
        return LPG
    if "gas" in label:
        return GAS
    if "broadband" in label:
        return BROADBAND
    # Only electricity and gas connections have an ICP number.
    if item.get("icp") or label in ("energy", "electricity"):
        return ELECTRICITY
    return OTHER


def items(data: Any, *path: str) -> list[dict[str, Any]]:
    """Return the objects in a nested list; empty if it isn't there."""
    found = lookup(data, *path)
    if not isinstance(found, list):
        return []
    return [item for item in found[:MAX_ITEMS] if isinstance(item, dict)]


def merge_plans(
    plans: dict[str, Plan], response: dict[str, Any], energy_ids: set[str]
) -> None:
    """Add a plan response's details to plans, which is keyed by contract id.

    Broadband bundled with energy has the same contract id as the energy, so it
    gets a key of its own.
    """
    services = [
        service
        for premise in items(response, "premises")
        for service in items(premise, "services")
    ]
    for service in services[:MAX_ITEMS]:
        contract_id = identifier(lookup(service, "contract", "contractId"))
        if contract_id is None:
            continue
        details = service.get("planDetails")
        name = text(lookup(details, "externalPlanDescription"))
        label = text(service.get("serviceDescription"))
        kinds = (service.get("serviceType"), label)
        if BROADBAND in [str(kind).lower() for kind in kinds]:
            # Contact's website shows this as the broadband plan's name.
            name = text(service.get("consumptionRangeDescription")) or name
            label = BROADBAND
            if contract_id in energy_ids:
                contract_id = _bundled_id(contract_id)
        found = {
            "name": name,
            "service": label,
            "start": day(lookup(details, "benefitStartDate")),
            "end": day(lookup(details, "benefitEndDate")),
            "exit_fee": money(lookup(details, "earlyTerminationFeeAmount")),
            "monthly_price": money(
                lookup(details, "price", "gstInclusiveMonthlyPrice")
            ),
        }
        plan = plans.setdefault(contract_id, Plan())
        for name, value in found.items():
            if value is not None:
                setattr(plan, name, value)


def parse_broadband(
    response: dict[str, Any] | None, time_zone: tzinfo
) -> dict[date, float]:
    """Return GB by the first day of each period, over all connections."""
    usage: dict[date, float] = {}
    for service in items(response, "services"):
        for row in items(service, "usage"):
            gigabytes = number(row.get("totalGigabytes"))
            start = _local_day(row.get("rangeStart"), time_zone)
            if gigabytes is not None and start is not None:
                usage[start] = usage.get(start, 0.0) + gigabytes
    return usage


def _local_day(value: Any, time_zone: tzinfo) -> date | None:
    """Read a date, allowing for midnight in New Zealand being sent as UTC."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return day(value)
    if not _is_real(moment):
        return None
    return moment.astimezone(time_zone).date() if moment.tzinfo else moment.date()


def latest(usage: dict[date, float], position: int = 1) -> tuple[date, float] | None:
    """Return the newest period and its usage, or an earlier one by position."""
    return sorted(usage.items())[-position] if len(usage) >= position else None


def latest_payment(detail: dict[str, Any]) -> tuple[date, float | None] | None:
    """Return the date and amount of the newest payment."""
    payments = [
        (paid, money(item.get("amount")))
        for item in items(detail, "payments")
        if (paid := day(item.get("date")))
    ]
    return max(payments, key=lambda payment: payment[0]) if payments else None


def parse_bill(response: dict[str, Any]) -> Bill:
    """Read the figures from a bill, leaving out everything personal."""
    variable = items(response, "VariableCharges")
    used = [c for c in variable if c.get("ElectricityExport") is not True]
    sold = [c for c in variable if c.get("ElectricityExport") is True]
    exported: dict[str, float] = {}
    for charge in sold:
        contract_id = identifier(charge.get("Contract"))
        units = number(charge.get("Consumption"))
        if contract_id and units is not None:
            key = contract_id.lstrip("0")
            exported[key] = exported.get(key, 0.0) + abs(units)
    services: dict[str, float] = {}
    for header in items(response, "ClassificationHeaders"):
        name = SERVICES.get(str(header.get("Classification")))
        amount = money(header.get("AmountInclGST"))
        if name and amount is not None:
            services[name] = round(services.get(name, 0.0) + amount, 2)
    return Bill(
        charges=money(response.get("TotalCurrentCharges")),
        issued=day(response.get("PrintDate")),
        period_start=day(response.get("StartBillingPeriod")),
        period_end=day(response.get("EndBillingPeriod")),
        rates=_unit_prices(used, "Consumption"),
        # Whether GST applies to what a household sells varies, so leave it off.
        export_rates=_unit_prices(sold, "Consumption", gst=1),
        exported=exported,
        services=services,
        daily_charges=_unit_prices(items(response, "FixedCharges"), "Days"),
        units={
            description: "kWh" if unit.lower() == "kwh" else unit
            for charge in variable
            if (description := text(charge.get("Description")))
            and (unit := text(charge.get("UnitOfMeasure")))
        },
    )


# Contact's codes for the services on a bill
SERVICES = {
    "001": "Electricity",
    "002": "Natural gas",
    "003": "Piped LPG",
    "004": "Solar",
    "005": "Broadband",
    "007": "Other charges",
    "008": "Other credits",
}
GST = 1.15
# What a listed price can be multiplied by to give dollars excluding GST: it may
# be in dollars or cents, with or without GST.
_PRICE_SCALES = (1, 0.01, 1 / GST, 0.01 / GST)


def _unit_prices(
    charges: list[dict[str, Any]], quantity: str, gst: float = GST
) -> dict[str, dict[str, float]]:
    """Return prices by contract id and description, with GST added unless it is 1.

    The bill doesn't say plainly how its prices are expressed, so that is worked
    out from each charge's amount, which is in dollars excluding GST. A charge that
    doesn't add up is left out rather than guessed at. One whose figures can't tell
    is read the same way as the rest in its currency, if they agree.
    """
    scales = [_price_scale(charge, quantity) for charge in charges]
    proven: dict[str, set[float]] = {}
    for charge, scale in zip(charges, scales, strict=True):
        if scale:
            proven.setdefault(str(charge.get("CurrencyType")), set()).add(scale)

    listed: dict[tuple[str, str], list[float]] = {}
    for charge, scale in zip(charges, scales, strict=True):
        if scale is None:
            others = proven.get(str(charge.get("CurrencyType")), set())
            scale = next(iter(others)) if len(others) == 1 else 0
        price = number(charge.get("Price"))
        contract_id = identifier(charge.get("Contract"))
        description = text(charge.get("Description"))
        if price is None or not scale or not contract_id or not description:
            continue
        found = listed.setdefault((contract_id.lstrip("0"), description), [])
        if (value := round(abs(price) * scale * gst, 5)) not in found:
            found.append(value)

    prices: dict[str, dict[str, float]] = {}
    for (contract_id, description), found in listed.items():
        # A price that changed during the period is listed once for each price.
        names = (description, description + OTHER_PRICE)
        prices.setdefault(contract_id, {}).update(
            zip(names, reversed(found), strict=False)
        )
    return prices


def _price_scale(charge: dict[str, Any], quantity: str) -> float | None:
    """Return what turns a charge's price into dollars excluding GST.

    None if its figures are missing or too small to tell, 0 if they don't add up.
    """
    price = number(charge.get("Price"))
    amount = number(charge.get("AmountExclGST"))
    used = number(charge.get(quantity))
    # Small amounts are rounded too coarsely to tell the options apart.
    if not price or not used or amount is None or abs(amount) < 0.5:
        return None
    # Solar credits can be negative.
    ratio = abs(amount / used / price)
    return next((s for s in _PRICE_SCALES if abs(ratio / s - 1) < 0.03), 0)


def change_gst(cost: float, include: bool) -> float:
    """Add GST to a cost, or take it off again.

    Rounded so that doing one and then the other gives back the same cost.
    """
    return round(cost * GST if include else cost / GST, 5)


def parse_usage(
    row: dict[str, Any], include_gst: bool = False
) -> tuple[datetime, Usage] | None:
    """Read one usage record; None if it has no time or no usage yet."""
    energy = number(row.get("value"))
    unit = row.get("unit")
    if energy is None or (isinstance(unit, str) and unit.strip().lower() != "kwh"):
        return None
    try:
        start = datetime.fromisoformat(row["date"])
    except (KeyError, TypeError, ValueError):
        return None
    if start.tzinfo is None or not _is_real(start):
        return None

    def cost(key: str) -> float | None:
        # Contact leaves GST out of these.
        found = number(row.get(key))
        return change_gst(found, True) if include_gst and found is not None else found

    return start, Usage(
        energy=energy,
        cost=cost("dollarValue"),
        offpeak_energy=number(row.get("offpeakValue")),
        offpeak_cost=cost("offpeakDollarValue"),
        free_energy=number(row.get("unchargedValue")),
    )


def parse_hours(
    rows: list[dict[str, Any]], include_gst: bool = False
) -> dict[datetime, Usage]:
    """Return hourly usage keyed by the start of the hour in UTC."""
    hours = {}
    for row in rows:
        if parsed := parse_usage(row, include_gst):
            start, usage = parsed
            hours[start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)] = (
                usage
            )
    return hours


def parse_months(
    rows: list[dict[str, Any]], include_gst: bool = False
) -> dict[date, Usage]:
    """Return monthly usage keyed by the first day of the month."""
    months = {}
    for row in rows:
        if parsed := parse_usage(row, include_gst):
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
