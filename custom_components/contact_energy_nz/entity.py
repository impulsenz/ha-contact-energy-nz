"""Base entities."""

from __future__ import annotations

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import AccountCoordinator, ContactEnergyConfigEntry, UsageCoordinator
from .models import OTHER, Contract, text


@callback
def register_account_devices(
    hass: HomeAssistant,
    entry: ContactEnergyConfigEntry,
    coordinator: AccountCoordinator,
) -> None:
    """Create the account devices, which contract devices link to by id."""
    registry = dr.async_get(hass)
    for account_id, detail in coordinator.data.accounts.items():
        device = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"account_{account_id}")},
            entry_type=DeviceEntryType.SERVICE,
            manufacturer=MANUFACTURER,
            name=f"Contact Energy {text(detail.get('nickname')) or 'account'}",
        )
        coordinator.device_ids[account_id] = device.id


def account_device(account_id: str) -> DeviceInfo:
    """Return the link to an account device that is already registered."""
    return DeviceInfo(identifiers={(DOMAIN, f"account_{account_id}")})


def contract_device(coordinator: AccountCoordinator, contract: Contract) -> DeviceInfo:
    """Return the device for a service on an account."""
    same_kind = [
        c for c in coordinator.data.contracts.values() if c.kind == contract.kind
    ]
    suffix = (
        f" {contract.contract_id.partition(':')[0][-4:]}" if len(same_kind) > 1 else ""
    )
    plan = coordinator.data.plans.get(contract.contract_id)
    kind = contract.kind
    if kind == OTHER:
        kind = (plan.service if plan else None) or "service"
    return DeviceInfo(
        identifiers={(DOMAIN, f"contract_{contract.contract_id}")},
        entry_type=DeviceEntryType.SERVICE,
        manufacturer=MANUFACTURER,
        name=f"Contact Energy {kind}{suffix}",
        via_device_id=coordinator.device_ids[contract.account_id],
    )


def broadband_device(coordinator: AccountCoordinator, account_id: str) -> DeviceInfo:
    """Return the device for an account's broadband, or the account's if it has none.

    Contact gives broadband usage for the account, not for each connection.
    """
    data = coordinator.data
    for contract in data.contracts.values():
        plan = data.plans.get(contract.contract_id)
        if (
            contract.kind == OTHER
            and contract.account_id == account_id
            and plan is not None
            and plan.service == "broadband"
        ):
            return contract_device(coordinator, contract)
    return account_device(account_id)


class ContactEnergyEntity[CoordinatorT: AccountCoordinator | UsageCoordinator](
    CoordinatorEntity[CoordinatorT]
):
    """Common parts of every entity."""

    _attr_has_entity_name = True
    _attr_attribution = "Data from Contact Energy"

    def __init__(
        self, coordinator: CoordinatorT, owner: str, key: str, device: DeviceInfo
    ) -> None:
        """Initialise."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{owner}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = device
