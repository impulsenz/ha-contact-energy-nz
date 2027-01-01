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
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import NZ_TIME_ZONE
from .coordinator import AccountCoordinator, ContactEnergyConfigEntry, UsageCoordinator
from .entity import ContactEnergyEntity, account_device, contract_device
from .models import (
    ELECTRICITY,
    OTHER,
    Contract,
    Usage,
    UsageData,
    day,
    has_path,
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
    electricity_only: bool = False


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
    _setting("payment_method", "paymentMethod"),
    _setting("billing_frequency", "billingFrequency"),
    _setting("correspondence", "correspondencePreference"),
)


def _agreed(values: list[Any]) -> Any:
    """Return the value if every meter gives the same one."""
    return values[0] if values and all(v == values[0] for v in values) else None


def _devices(contract: dict[str, Any]) -> list[dict[str, Any]]:
    devices = contract.get("devices")
    if not isinstance(devices, list):
        return []
    return [d for d in devices if isinstance(d, dict)]


def _next_reading(contract: dict[str, Any]) -> date | None:
    return _agreed([day(d.get("nextMeterReadDate")) for d in _devices(contract)])


def _previous_reading(contract: dict[str, Any]) -> date | None:
    return _agreed(
        [
            day(lookup(register, "previousMeterReadingDate"))
            for device in _devices(contract)
            if isinstance(device.get("registers"), list)
            for register in device["registers"]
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
        key="icp",
        entity_category=EntityCategory.DIAGNOSTIC,
        # Identifies the property, so it is off unless the user wants it.
        entity_registry_enabled_default=False,
        exists=lambda c: has_path(c, "icp"),
        value=lambda c: text(c.get("icp")),
    ),
)


def _month(data: UsageData, months_ago: int) -> Usage | None:
    today = dt_util.now(NZ_TIME_ZONE).date()
    index = today.year * 12 + today.month - 1 - months_ago
    return data.months.get(date(index // 12, index % 12 + 1, 1))


def _usage(
    key: str,
    period: Callable[[UsageData], Usage | None],
    attribute: str,
    electricity_only: bool = False,
) -> UsageSensorDescription:
    is_money = attribute.endswith("cost")

    def value(data: UsageData) -> float | None:
        usage = period(data)
        return None if usage is None else getattr(usage, attribute)

    return UsageSensorDescription(
        key=key,
        value=value,
        electricity_only=electricity_only,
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
        electricity_only=True,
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
    for contract in account.data.contracts.values():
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
                if contract.kind == ELECTRICITY or not description.electricity_only
            )
    async_add_entities(entities)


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
            account_device(coordinator, account_id),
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
        return data.plans.get(self._contract_id) or text(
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
