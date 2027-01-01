"""Base entities."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import AccountCoordinator, UsageCoordinator
from .models import Contract, text


def account_device(coordinator: AccountCoordinator, account_id: str) -> DeviceInfo:
    """Return the device for a billing account."""
    nickname = text(coordinator.data.accounts[account_id].get("nickname"))
    return DeviceInfo(
        identifiers={(DOMAIN, f"account_{account_id}")},
        entry_type=DeviceEntryType.SERVICE,
        manufacturer=MANUFACTURER,
        name=f"Contact Energy {nickname or 'account'}",
    )


def contract_device(coordinator: AccountCoordinator, contract: Contract) -> DeviceInfo:
    """Return the device for a service on an account."""
    same_kind = [
        c for c in coordinator.data.contracts.values() if c.kind == contract.kind
    ]
    suffix = f" {contract.contract_id[-4:]}" if len(same_kind) > 1 else ""
    kind = "service" if contract.kind == "other" else contract.kind
    return DeviceInfo(
        identifiers={(DOMAIN, f"contract_{contract.contract_id}")},
        entry_type=DeviceEntryType.SERVICE,
        manufacturer=MANUFACTURER,
        name=f"Contact Energy {kind}{suffix}",
        via_device=(DOMAIN, f"account_{contract.account_id}"),
    )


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
