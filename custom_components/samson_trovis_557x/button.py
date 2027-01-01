"""Controller-local maintenance and read-only diagnostics buttons."""

from __future__ import annotations

from typing import Literal

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TrovisEntity, async_setup_extended_diagnostics_entities
from .const import DOMAIN
from .coordinator import TrovisConfigEntry, TrovisCoordinator
from .exclusion_state import clear_automatic

_START_STOP_SCAN = ButtonEntityDescription(
    key="datapoint_scan",
    name="ZZ - Sniffer Start / Stop (takes time!)",
    entity_category=EntityCategory.DIAGNOSTIC,
)


_RESET_AUTOMATIC = ButtonEntityDescription(
    key="clear_auto_exclusions",
    name="Auto-exclusions: Clear",
    entity_category=EntityCategory.CONFIG,
    entity_registry_enabled_default=True,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TrovisConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add controller-local maintenance buttons."""

    if not entry.pref_disable_new_entities:
        registry = er.async_get(hass)
        entity_id = registry.async_get_entity_id(
            "button",
            DOMAIN,
            f"{entry.entry_id}_{_RESET_AUTOMATIC.key}",
        )
        if entity_id is not None:
            registry_entry = registry.async_get(entity_id)
            if (
                registry_entry is not None
                and registry_entry.disabled_by == er.RegistryEntryDisabler.INTEGRATION
            ):
                registry.async_update_entity(entity_id, disabled_by=None)

    async_add_entities([TrovisResetAutoExclusionsButton(entry.runtime_data)])
    await async_setup_extended_diagnostics_entities(
        hass,
        entry,
        {
            "datapoint_scan": lambda: TrovisDatapointScanButton(entry.runtime_data),
            "diagnostics_read_registers": lambda: TrovisDiagnosticReadButton(
                entry.runtime_data, "registers"
            ),
            "diagnostics_read_coils": lambda: TrovisDiagnosticReadButton(
                entry.runtime_data, "coils"
            ),
        },
    )


class TrovisResetAutoExclusionsButton(TrovisEntity, ButtonEntity):
    """Forget auto-learned exclusions; never write anything over Modbus."""

    def __init__(self, coordinator: TrovisCoordinator) -> None:
        super().__init__(
            coordinator,
            _RESET_AUTOMATIC.key,
            "controller",
            "button",
            translation_key=_RESET_AUTOMATIC.key,
        )
        self.entity_description = _RESET_AUTOMATIC

    @property
    def available(self) -> bool:
        """Keep recovery/reset available even when polling has failed."""
        return True

    async def async_press(self) -> None:
        """Drop only the learned part and reload to rebuild the read plan."""
        if self.coordinator.scan_active:
            return
        entry = self.coordinator.config_entry
        updated = clear_automatic(entry.options)
        if updated != dict(entry.options):
            if self.hass.config_entries.async_update_entry(entry, options=updated):
                self.hass.config_entries.async_schedule_reload(entry.entry_id)


class TrovisDatapointScanButton(TrovisEntity, ButtonEntity):
    """Toggle one controller-local read-only address scan."""

    def __init__(self, coordinator: TrovisCoordinator) -> None:
        super().__init__(
            coordinator,
            _START_STOP_SCAN.key,
            "controller",
            "button",
            translation_key=_START_STOP_SCAN.key,
        )
        self.entity_description = _START_STOP_SCAN

    @property
    def available(self) -> bool:
        """Available during opt-in, independently of normal polling health."""
        return self.coordinator.extended_diagnostics_enabled

    async def async_press(self) -> None:
        """Return immediately; the coordinator manages the background task."""
        self.coordinator.async_toggle_scan()


class TrovisDiagnosticReadButton(TrovisEntity, ButtonEntity):
    """Read the selected zero-based PDU addresses, without changing polling."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = True

    def __init__(
        self, coordinator: TrovisCoordinator, space: Literal["registers", "coils"]
    ) -> None:
        super().__init__(
            coordinator, f"diagnostics_read_{space}", "controller", "button"
        )
        self._space = space

    @property
    def available(self) -> bool:
        return self.coordinator.extended_diagnostics_enabled

    async def async_press(self) -> None:
        await self.coordinator.async_read_diagnostic_addresses(self._space)
