"""Account, contract and usage sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import (
    EntityCategory,
    UnitOfEnergy,
    UnitOfInformation,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import NZ_TIME_ZONE
from .coordinator import AccountCoordinator, ContactEnergyConfigEntry, UsageCoordinator
from .entity import (
    ContactEnergyEntity,
    account_device,
    broadband_device,
    contract_device,
)
from .models import (
    OTHER,
    SERVICES,
    AccountData,
    Bill,
    Broadband,
    Contract,
    Plan,
    Usage,
    UsageData,
    day,
    has_path,
    identifier,
    items,
    latest,
    latest_payment,
    lookup,
    number,
    text,
)

PARALLEL_UPDATES = 0

type Value = str | float | date | None


@dataclass(frozen=True, kw_only=True)
class AccountSensorDescription(SensorEntityDescription):
    """A value read from one field of the account response."""

    path: tuple[str, ...]
    read: Callable[[Any], Value]


@dataclass(frozen=True, kw_only=True)
class ContractSensorDescription(SensorEntityDescription):
    """A value worked out from a contract."""

    exists: Callable[[dict[str, Any]], bool]
    value: Callable[[dict[str, Any]], Value]


@dataclass(frozen=True, kw_only=True)
class UsageSensorDescription(SensorEntityDescription):
    """A value worked out from usage."""

    value: Callable[[UsageData], Value]
    hourly_only: bool = False


def _money(key: str, *path: str) -> AccountSensorDescription:
    return AccountSensorDescription(
        key=key,
        path=path,
        read=number,
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="NZD",
        suggested_display_precision=2,
    )


def _date(key: str, *path: str) -> AccountSensorDescription:
    return AccountSensorDescription(
        key=key, path=path, read=day, device_class=SensorDeviceClass.DATE
    )


def _setting(key: str, *path: str) -> AccountSensorDescription:
    return AccountSensorDescription(
        key=key, path=path, read=text, entity_category=EntityCategory.DIAGNOSTIC
    )


ACCOUNT_SENSORS = (
    _money("balance", "accountBalance", "currentBalance"),
    _money("prepay_debt", "accountBalance", "prepayDebtBalance"),
    _money("maximum_refund", "accountBalance", "refundMax"),
    _money("amount_due", "invoice", "amountDue"),
    _money("amount_paid", "invoice", "amountPaid"),
    _money("discount", "invoice", "discountTotal"),
    _date("payment_due_date", "invoice", "paymentDueDate"),
    _money("next_bill_amount", "nextBill", "amount"),
    _date("next_bill_date", "nextBill", "date"),
    _money("refund_in_progress", "accountBalance", "refundInProgress"),
    _setting("payment_method", "paymentMethod"),
    _setting("billing_frequency", "billingFrequency"),
    _setting("correspondence", "correspondencePreference"),
    _setting("account_type", "accountType"),
)


def _agreed(values: list[Any]) -> Any:
    """Return the value if every meter gives the same one."""
    return values[0] if values and all(v == values[0] for v in values) else None


def _devices(contract: dict[str, Any]) -> list[dict[str, Any]]:
    return items(contract, "devices")


def _registers(contract: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return the billed meter registers by id."""
    return {
        f"{identifier(device.get('id'))}_{register_id}": register
        for device in _devices(contract)
        for register in items(device, "registers")
        if (register_id := identifier(register.get("id")))
    }


def _next_reading(contract: dict[str, Any]) -> date | None:
    return _agreed([day(d.get("nextMeterReadDate")) for d in _devices(contract)])


def _previous_reading(contract: dict[str, Any]) -> date | None:
    return _agreed(
        [
            day(register.get("previousMeterReadingDate"))
            for register in _registers(contract).values()
        ]
    )


CONTRACT_SENSORS = (
    ContractSensorDescription(
        key="next_meter_reading",
        device_class=SensorDeviceClass.DATE,
        exists=lambda c: bool(_devices(c)),
        value=_next_reading,
    ),
    ContractSensorDescription(
        key="previous_meter_reading",
        device_class=SensorDeviceClass.DATE,
        exists=lambda c: bool(_devices(c)),
        value=_previous_reading,
    ),
    ContractSensorDescription(
        key="contract_status",
        entity_category=EntityCategory.DIAGNOSTIC,
        exists=lambda c: has_path(c, "status"),
        value=lambda c: text(c.get("status")),
    ),
    ContractSensorDescription(
        key="meter_type",
        entity_category=EntityCategory.DIAGNOSTIC,
        exists=lambda c: has_path(c, "meterType"),
        value=lambda c: text(c.get("meterType")),
    ),
    ContractSensorDescription(
        key="icp",
        entity_category=EntityCategory.DIAGNOSTIC,
        # Identifies the property, so it is off unless the user wants it.
        entity_registry_enabled_default=False,
        exists=lambda c: has_path(c, "icp"),
        value=lambda c: text(c.get("icp")),
    ),
)


@dataclass(frozen=True, kw_only=True)
class DetailSensorDescription(SensorEntityDescription):
    """A value for one account or contract, found by its id."""

    value: Callable[[AccountData, str], Value]
    # Set when Contact names the item, such as a charge on the bill
    label: str | None = None
    label_key: str | None = None


def _detail(
    key: str, value: Callable[[AccountData, str], Value], money: bool = False
) -> DetailSensorDescription:
    if money:
        return DetailSensorDescription(
            key=key,
            value=value,
            device_class=SensorDeviceClass.MONETARY,
            native_unit_of_measurement="NZD",
            suggested_display_precision=2,
        )
    return DetailSensorDescription(
        key=key, value=value, device_class=SensorDeviceClass.DATE
    )


def _from_bill(attribute: str) -> Callable[[AccountData, str], Value]:
    return lambda data, account_id: getattr(
        data.bills.get(account_id, Bill()), attribute
    )


def _from_plan(attribute: str) -> Callable[[AccountData, str], Value]:
    return lambda data, contract_id: getattr(
        data.plans.get(contract_id, Plan()), attribute
    )


def _prepay_days(data: AccountData, account_id: str) -> Value:
    detail = data.accounts.get(account_id, {})
    if detail.get("isPrepay") is not True:
        return None
    return number(lookup(detail, "accountBalance", "remainingDays"))


def _exported(data: AccountData, contract_id: str) -> Value:
    contract = data.contracts.get(contract_id)
    bill = data.bills.get(contract.account_id, Bill()) if contract else Bill()
    return bill.exported.get(contract_id.lstrip("0"))


def _bill_service(name: str) -> DetailSensorDescription:
    """Describe what one kind of service came to on the latest bill."""
    return DetailSensorDescription(
        key=f"bill_service_{slugify(name)}",
        label=name,
        label_key="bill_service",
        value=lambda data, account_id: data.bills.get(account_id, Bill()).services.get(
            name
        ),
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="NZD",
        suggested_display_precision=2,
    )


def _payment(index: int) -> Callable[[AccountData, str], Value]:
    def value(data: AccountData, account_id: str) -> Value:
        payment = latest_payment(data.accounts.get(account_id, {}))
        return payment[index] if payment else None

    return value


def _broadband(key: str, attribute: str, position: int = 1) -> DetailSensorDescription:
    def value(data: AccountData, account_id: str) -> Value:
        usage = getattr(data.broadband.get(account_id, Broadband()), attribute)
        found = latest(usage, position)
        return found[1] if found else None

    return DetailSensorDescription(
        key=key,
        value=value,
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        suggested_display_precision=1,
    )


def _broadband_day(data: AccountData, account_id: str) -> Value:
    found = latest(data.broadband.get(account_id, Broadband()).days)
    return found[0] if found else None


BROADBAND_DETAILS = (
    _broadband("broadband_period", "periods"),
    _broadband("broadband_previous_period", "periods", 2),
    _broadband("broadband_day", "days"),
    _detail("broadband_latest_day", _broadband_day),
)
ACCOUNT_DETAILS = (
    DetailSensorDescription(
        key="prepay_days",
        value=_prepay_days,
        native_unit_of_measurement=UnitOfTime.DAYS,
    ),
    *(_bill_service(name) for name in SERVICES.values()),
    _detail("last_payment_date", _payment(0)),
    _detail("last_payment_amount", _payment(1), money=True),
    _detail("bill_charges", _from_bill("charges"), money=True),
    _detail("bill_date", _from_bill("issued")),
    _detail("bill_period_start", _from_bill("period_start")),
    _detail("bill_period_end", _from_bill("period_end")),
)
PLAN_DETAILS = (
    DetailSensorDescription(
        key="solar_exported",
        value=_exported,
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    _detail("plan_start", _from_plan("start")),
    _detail("plan_end", _from_plan("end")),
    _detail("exit_fee", _from_plan("exit_fee"), money=True),
    _detail("monthly_price", _from_plan("monthly_price"), money=True),
)


def _charge(
    contract: Contract, charge: str, attribute: str, label_key: str, unit: str
) -> DetailSensorDescription:
    """Describe the price of one charge named on the bill."""

    def value(data: AccountData, contract_id: str) -> Value:
        bill = data.bills.get(contract.account_id, Bill())
        prices = getattr(bill, attribute).get(contract_id.lstrip("0"), {})
        return prices.get(charge)

    return DetailSensorDescription(
        key=f"{label_key}_{slugify(charge)}",
        label=charge,
        label_key=label_key,
        value=value,
        native_unit_of_measurement=unit,
        suggested_display_precision=4,
    )


def _register(
    register_id: str, registers: dict[str, dict[str, Any]]
) -> DetailSensorDescription:
    """Describe the last reading of one meter register."""
    register = registers[register_id]
    label = text(register.get("registerType")) or register_id
    if [text(r.get("registerType")) for r in registers.values()].count(label) > 1:
        # Contact can give every register the same name, so add its number.
        label = f"{label} {identifier(register.get('id'))}"
    unit = text(register.get("readingUnit"))

    def value(data: AccountData, contract_id: str) -> Value:
        contract = data.contracts.get(contract_id)
        registers = _registers(contract.details) if contract else {}
        return number(lookup(registers.get(register_id), "previousMeterReading"))

    return DetailSensorDescription(
        key=f"meter_reading_{register_id}",
        label=label,
        label_key="meter_reading",
        value=value,
        native_unit_of_measurement=(
            UnitOfEnergy.KILO_WATT_HOUR if unit and unit.lower() == "kwh" else unit
        ),
    )


def _named_details(
    data: AccountData, contract: Contract
) -> list[DetailSensorDescription]:
    """Describe the charges and meter registers that Contact lists now."""
    bill = data.bills.get(contract.account_id, Bill())
    contract_id = contract.contract_id.lstrip("0")
    registers = _registers(contract.details)
    return [
        *(
            _charge(
                contract,
                charge,
                "rates",
                "rate",
                f"NZD/{bill.units.get(charge, 'kWh')}",
            )
            for charge in bill.rates.get(contract_id, {})
        ),
        *(
            _charge(
                contract,
                charge,
                "export_rates",
                "export_rate",
                f"NZD/{bill.units.get(charge, 'kWh')}",
            )
            for charge in bill.export_rates.get(contract_id, {})
        ),
        *(
            _charge(contract, charge, "daily_charges", "daily_charge", "NZD/d")
            for charge in bill.daily_charges.get(contract_id, {})
        ),
        *(_register(i, registers) for i in registers),
    ]


def _month(data: UsageData, months_ago: int) -> Usage | None:
    today = dt_util.now(NZ_TIME_ZONE).date()
    index = today.year * 12 + today.month - 1 - months_ago
    return data.months.get(date(index // 12, index % 12 + 1, 1))


def _usage(
    key: str,
    period: Callable[[UsageData], Usage | None],
    attribute: str,
    hourly_only: bool = False,
) -> UsageSensorDescription:
    is_money = attribute.endswith("cost")

    def value(data: UsageData) -> float | None:
        usage = period(data)
        return None if usage is None else getattr(usage, attribute)

    return UsageSensorDescription(
        key=key,
        value=value,
        hourly_only=hourly_only,
        # No state class: these describe past periods, and the hourly history
        # is stored separately at the right times.
        device_class=(
            SensorDeviceClass.MONETARY if is_money else SensorDeviceClass.ENERGY
        ),
        native_unit_of_measurement=("NZD" if is_money else UnitOfEnergy.KILO_WATT_HOUR),
        suggested_display_precision=2,
    )


USAGE_SENSORS = (
    UsageSensorDescription(
        key="latest_day",
        device_class=SensorDeviceClass.DATE,
        value=lambda data: data.latest_day,
        hourly_only=True,
    ),
    _usage("day_energy", lambda d: d.day, "energy", True),
    _usage("day_cost", lambda d: d.day, "cost", True),
    _usage("day_offpeak_energy", lambda d: d.day, "offpeak_energy", True),
    _usage("day_offpeak_cost", lambda d: d.day, "offpeak_cost", True),
    _usage("day_free_energy", lambda d: d.day, "free_energy", True),
    _usage("month_energy", lambda d: _month(d, 0), "energy"),
    _usage("month_cost", lambda d: _month(d, 0), "cost"),
    _usage("last_month_energy", lambda d: _month(d, 1), "energy"),
    _usage("last_month_cost", lambda d: _month(d, 1), "cost"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ContactEnergyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add sensors for the fields this login actually has."""
    account = entry.runtime_data.account
    usage = entry.runtime_data.usage
    entities: list[SensorEntity] = [
        AccountSensor(account, account_id, description)
        for account_id, detail in account.data.accounts.items()
        for description in ACCOUNT_SENSORS
        if has_path(detail, *description.path)
    ]
    entities.extend(
        DetailSensor(account, account_id, account_device(account_id), description)
        for account_id in account.data.accounts
        for description in ACCOUNT_DETAILS
        if description.value(account.data, account_id) is not None
    )
    entities.extend(
        DetailSensor(
            account, account_id, broadband_device(account, account_id), description
        )
        for account_id in account.data.accounts
        for description in BROADBAND_DETAILS
        if description.value(account.data, account_id) is not None
    )
    for contract in account.data.contracts.values():
        entities.extend(
            DetailSensor(
                account,
                contract.contract_id,
                contract_device(account, contract),
                description,
            )
            for description in PLAN_DETAILS
            if description.value(account.data, contract.contract_id) is not None
        )
        entities.append(PlanSensor(account, contract))
        entities.extend(
            ContractSensor(account, contract, description)
            for description in CONTRACT_SENSORS
            if description.exists(contract.details)
        )
        if contract.kind != OTHER:
            entities.extend(
                UsageSensor(usage, contract, description)
                for description in USAGE_SENSORS
                if contract.hourly or not description.hourly_only
            )
    async_add_entities(entities)

    known: set[tuple[str, str]] = set()

    @callback
    def add_named_details() -> None:
        """Add charges and registers, including any that appear on later bills."""
        new = []
        for contract in account.data.contracts.values():
            if contract.account_id not in account.device_ids:
                # A new account needs a reload, which registers its device.
                continue
            for description in _named_details(account.data, contract):
                if (found := (contract.contract_id, description.key)) in known:
                    continue
                known.add(found)
                new.append(
                    DetailSensor(
                        account,
                        contract.contract_id,
                        contract_device(account, contract),
                        description,
                    )
                )
        if new:
            async_add_entities(new)

    add_named_details()
    entry.async_on_unload(account.async_add_listener(add_named_details))


class AccountSensor(ContactEnergyEntity[AccountCoordinator], SensorEntity):
    """A billing value."""

    entity_description: AccountSensorDescription

    def __init__(
        self,
        coordinator: AccountCoordinator,
        account_id: str,
        description: AccountSensorDescription,
    ) -> None:
        """Initialise."""
        super().__init__(
            coordinator,
            account_id,
            description.key,
            account_device(account_id),
        )
        self.entity_description = description
        self._account_id = account_id

    @property
    def native_value(self) -> Value:
        """Return the value."""
        description = self.entity_description
        detail = self.coordinator.data.accounts.get(self._account_id)
        return description.read(lookup(detail, *description.path))


class ContractSensor(ContactEnergyEntity[AccountCoordinator], SensorEntity):
    """A value describing a contract."""

    entity_description: ContractSensorDescription

    def __init__(
        self,
        coordinator: AccountCoordinator,
        contract: Contract,
        description: ContractSensorDescription,
    ) -> None:
        """Initialise."""
        super().__init__(
            coordinator,
            contract.contract_id,
            description.key,
            contract_device(coordinator, contract),
        )
        self.entity_description = description
        self._contract_id = contract.contract_id

    @property
    def native_value(self) -> Value:
        """Return the value."""
        contract = self.coordinator.data.contracts.get(self._contract_id)
        return self.entity_description.value(contract.details) if contract else None


class DetailSensor(ContactEnergyEntity[AccountCoordinator], SensorEntity):
    """A figure from the bill, plan, payments or meter."""

    entity_description: DetailSensorDescription

    def __init__(
        self,
        coordinator: AccountCoordinator,
        owner: str,
        device: DeviceInfo,
        description: DetailSensorDescription,
    ) -> None:
        """Initialise."""
        super().__init__(coordinator, owner, description.key, device)
        self.entity_description = description
        self._owner = owner
        if description.label is not None:
            self._attr_translation_key = description.label_key
            self._attr_translation_placeholders = {"name": description.label}

    @property
    def native_value(self) -> Value:
        """Return the value."""
        return self.entity_description.value(self.coordinator.data, self._owner)


class PlanSensor(ContactEnergyEntity[AccountCoordinator], SensorEntity):
    """The name of the plan."""

    def __init__(self, coordinator: AccountCoordinator, contract: Contract) -> None:
        """Initialise."""
        super().__init__(
            coordinator,
            contract.contract_id,
            "plan",
            contract_device(coordinator, contract),
        )
        self._contract_id = contract.contract_id

    @property
    def native_value(self) -> str | None:
        """Return the plan's name, from whichever response has it."""
        data = self.coordinator.data
        contract = data.contracts.get(self._contract_id)
        return data.plans.get(self._contract_id, Plan()).name or text(
            lookup(contract.details if contract else None, "product", "name")
        )


class UsageSensor(ContactEnergyEntity[UsageCoordinator], SensorEntity):
    """Usage or cost over a recent period."""

    entity_description: UsageSensorDescription

    def __init__(
        self,
        coordinator: UsageCoordinator,
        contract: Contract,
        description: UsageSensorDescription,
    ) -> None:
        """Initialise."""
        super().__init__(
            coordinator,
            contract.contract_id,
            description.key,
            contract_device(coordinator.account, contract),
        )
        self.entity_description = description
        self._contract_id = contract.contract_id

    @property
    def available(self) -> bool:
        """Unavailable until the first import has finished."""
        return super().available and self._contract_id in (self.coordinator.data or {})

    @property
    def native_value(self) -> Value:
        """Return the value."""
        return self.entity_description.value(self.coordinator.data[self._contract_id])
