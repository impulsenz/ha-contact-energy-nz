"""Yes/no settings on a Contact Energy account."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import AccountCoordinator, ContactEnergyConfigEntry
from .entity import ContactEnergyEntity, account_device, add_when_found
from .models import has_path, lookup

PARALLEL_UPDATES = 0

FLAGS: dict[str, tuple[str, ...]] = {
    "direct_debit": ("isDirectDebit",),
    "smooth_pay": ("isSmoothPay",),
    "prepay": ("isPrepay",),
    "control_pay": ("isControlpay",),
    "month_off_eligible": ("isEligibleMonthOff",),
    "refund_eligible": ("accountBalance", "refundEligible"),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ContactEnergyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a sensor for each flag the account has."""
    coordinator = entry.runtime_data.account
    add_when_found(
        entry,
        async_add_entities,
        lambda: (
            AccountFlag(coordinator, account_id, key, path)
            for account_id, detail in coordinator.data.accounts.items()
            for key, path in FLAGS.items()
            if has_path(detail, *path)
        ),
    )


class AccountFlag(ContactEnergyEntity[AccountCoordinator], BinarySensorEntity):
    """One yes/no setting."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: AccountCoordinator,
        account_id: str,
        key: str,
        path: tuple[str, ...],
    ) -> None:
        """Initialise."""
        super().__init__(coordinator, account_id, key, account_device(account_id))
        self._account_id = account_id
        self._path = path

    @property
    def is_on(self) -> bool | None:
        """Return the setting."""
        value = lookup(
            self.coordinator.data.accounts.get(self._account_id), *self._path
        )
        return value if isinstance(value, bool) else None
