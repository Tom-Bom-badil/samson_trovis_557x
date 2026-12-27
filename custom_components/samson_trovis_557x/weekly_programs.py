"""Optional snapshots of controller weekly programs."""

from __future__ import annotations

import asyncio
import logging
from time import monotonic
from typing import TYPE_CHECKING

import trovis_modbus
from modbus_connection import ModbusError

if TYPE_CHECKING:
    from trovis_modbus import Trovis557x, WeeklyProgram

_LOGGER = logging.getLogger(__name__)


def supports_weekly_programs(firmware: int | None) -> bool:
    """Keep the option hidden with older supported library versions."""
    supports = getattr(trovis_modbus, "supports_weekly_programs", None)
    return supports is not None and supports(firmware)


class WeeklyPrograms:
    """Keep optional program failures separate from normal polling."""

    def __init__(self, device: Trovis557x, enabled: bool) -> None:
        self.device = device
        self.enabled = enabled is True and supports_weekly_programs(
            device.firmware_reference
        )
        self.values: dict[str, WeeklyProgram] = {}
        self._next_read = 0.0
        self._rejected: set[str] = set()

    @property
    def keys(self) -> tuple[str, ...]:
        """Resolve the available programs after the normal topology read."""
        if not self.enabled:
            return ()
        return tuple(
            key for key in self.device.weekly_program_keys if key not in self._rejected
        )

    @property
    def due(self) -> bool:
        return self.enabled and monotonic() >= self._next_read

    def invalidate(self, key: str) -> None:
        """Stop serving an uncertain schedule and retry on the next poll."""
        self.values.pop(key, None)
        self._next_read = 0.0

    async def async_reload(self, key: str) -> None:
        """Reconcile a failed edit under the existing Modbus lock."""
        try:
            self.values[key] = await self.device.async_read_weekly_program(key)
        except asyncio.CancelledError:
            self.invalidate(key)
            raise
        except (ModbusError, OSError, ValueError):
            self.invalidate(key)

    async def async_refresh(self) -> None:
        """Read at most once an hour under the coordinator's Modbus lock."""
        if not self.due:
            return
        if not (keys := self.keys):
            self.values = {}
            return
        self._next_read = monotonic() + 3600
        values = {}
        for key in keys:
            try:
                values[key] = await self.device.async_read_weekly_program(key)
            except (ModbusError, OSError, ValueError) as err:
                _LOGGER.warning("Cannot read %s weekly program: %s", key, err)
                # Illegal function/address/value: skip just this program until
                # reload without changing the normal polling exclusions.
                if getattr(err, "exception_code", None) in (1, 2, 3):
                    self._rejected.add(key)
                if isinstance(err, TimeoutError):
                    break  # The shared unit already retries timeouts.
        self.values = values
