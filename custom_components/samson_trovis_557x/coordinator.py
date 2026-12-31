"""DataUpdateCoordinator that polls the Trovis controller."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from time import monotonic

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from modbus_connection import ModbusError, ModbusExceptionError
from trovis_modbus import (
    DEFAULT_WRITE_ACCESS_CODE,
    ScanProgress,
    Trovis557x,
    async_scan_datapoints,
)
from trovis_modbus.sniffer import COIL_COUNT, REGISTER_COUNT
from trovis_modbus.utils import (
    async_confirm_illegal_addresses,
    illegal_address_block,
)

from .const import (
    CONF_ACCESS_CODE,
    CONF_BAUDRATE,
    CONF_BYTESIZE,
    CONF_CONNECTION_TYPE,
    CONF_DEVICE,
    CONF_EXCLUDED_COILS,
    CONF_EXCLUDED_REGISTERS,
    CONF_FRAMER,
    CONF_PARITY,
    CONF_STOPBITS,
    CONF_UNIT_ID,
    CONNECTION_TYPE_SERIAL,
    CONNECTION_TYPE_TCP,
    DEFAULT_BAUDRATE,
    DEFAULT_BYTESIZE,
    DEFAULT_PARITY,
    DEFAULT_STOPBITS,
    DIAGNOSTICS_SESSION_STATE,
    DOMAIN,
    FRAMER_RTU,
    FRAMER_SOCKET,
    SCAN_INTERVAL,
)
from .exclusion_state import (
    CONF_AUTO_EXCLUSIONS_FIRMWARE,
    option_parts,
    with_confirmed_automatic,
)
from .read_exclusions import parse_address_list
from .timing import modbus_timing

_LOGGER = logging.getLogger(__name__)
_DEV_LOGGER = logging.getLogger("TROVIS dev log")

type TrovisConfigEntry = ConfigEntry["TrovisCoordinator"]


class TrovisCoordinator(DataUpdateCoordinator[Trovis557x]):
    """Poll a TROVIS controller through its Modbus unit."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: TrovisConfigEntry,
        device: Trovis557x,
        *,
        polling_interval: timedelta = SCAN_INTERVAL,
        developer_mode: bool = False,
    ) -> None:
        """Initialize the TROVIS coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=polling_interval,
        )

        self._polling_interval = polling_interval
        self.device = device
        self._developer_mode = developer_mode
        self._exclusion_reload_pending = False
        self._modbus_lock = asyncio.Lock()
        self._scan_active = False
        self._scan_task: asyncio.Task[None] | None = None
        self._scan_listener: Callable[[], None] | None = None
        self._scan_last_progress = 0
        self._scan_last_phase: str | None = None
        self._scan_unloading = False
        self.scan_status = "Idle"
        self.scan_report: str | None = None
        self.scan_timestamp: str | None = None
        self.scan_requests = 0

        self._diagnostics_listeners: set[Callable[[], None]] = set()
        self._diagnostics_entity_handlers: list[Callable[[bool], Awaitable[None]]] = []
        self._diagnostics_toggle_lock = asyncio.Lock()
        self._diagnostics_unloading = False
        self._last_poll_completed_at: str | None = None
        self._last_successful_poll_at: str | None = None
        self._last_poll_duration: float | None = None
        self._last_poll_error: str | None = None
        self._diagnostic_communication = self._communication_summary()
        # Retain this controller's opt-in and query history across an entry
        # reload, but never store them beyond the running HA session.
        sessions = hass.data.setdefault(DIAGNOSTICS_SESSION_STATE, {})
        self._diagnostics_session = sessions.setdefault(
            entry.entry_id,
            {"enabled": False, "queries": {"registers": [], "coils": []}},
        )
        self._diagnostic_queries: dict[str, list[str]] = self._diagnostics_session[
            "queries"
        ]

        if developer_mode:
            _DEV_LOGGER.setLevel(logging.INFO)

    @property
    def access_code(self) -> int:
        """Return the configured TROVIS write access code."""
        return int(
            self.config_entry.data.get(
                CONF_ACCESS_CODE,
                DEFAULT_WRITE_ACCESS_CODE,
            )
        )

    @property
    def scan_active(self) -> bool:
        """Whether the controller is reserved for its read-only address scan."""
        return self._scan_active

    def register_scan_listener(
        self, listener: Callable[[], None]
    ) -> Callable[[], None]:
        """Publish scan state only to the scan entity, not all TROVIS entities."""
        self._scan_listener = listener

        def unsubscribe() -> None:
            if self._scan_listener is listener:
                self._scan_listener = None

        return unsubscribe

    def _notify_scan(self) -> None:
        if self._scan_listener is not None:
            self._scan_listener()

    @property
    def extended_diagnostics_enabled(self) -> bool:
        """Whether the user opted into extended diagnostics this HA session."""
        return self._diagnostics_session["enabled"]

    async def async_register_diagnostics_entities(
        self, handler: Callable[[bool], Awaitable[None]]
    ) -> Callable[[], None]:
        """Register a platform's opt-in entities and reconcile its startup state."""
        async with self._diagnostics_toggle_lock:
            self._diagnostics_entity_handlers.append(handler)
            try:
                await handler(self.extended_diagnostics_enabled)
            except Exception:
                # A failure to restore an optional support feature must not
                # prevent the normal sensor/button/text platform from loading.
                _LOGGER.exception("Could not initialize TROVIS extended diagnostics")
                await self._async_reset_extended_diagnostics()
                self._notify_diagnostics()

        def unsubscribe() -> None:
            if handler in self._diagnostics_entity_handlers:
                self._diagnostics_entity_handlers.remove(handler)

        return unsubscribe

    async def async_set_extended_diagnostics_enabled(self, enabled: bool) -> None:
        """Add/remove only the opt-in entities, serializing concurrent switches."""
        async with self._diagnostics_toggle_lock:
            if self._diagnostics_unloading:
                raise HomeAssistantError("TROVIS diagnostics are being unloaded")
            changed = self.extended_diagnostics_enabled != enabled
            self._diagnostics_session["enabled"] = enabled
            handlers = tuple(self._diagnostics_entity_handlers)
            try:
                for handler in handlers:
                    await handler(enabled)
            except Exception:
                # A partially activated group must not leave the read gate open.
                # Remove any already-added diagnostics; the normal entities and
                # polling are not touched.
                await self._async_reset_extended_diagnostics()
                raise
            finally:
                if changed or self.extended_diagnostics_enabled != enabled:
                    self._notify_diagnostics()

    async def _async_reset_extended_diagnostics(self) -> None:
        """Close the read gate and best-effort clean up partially added entities."""
        self._diagnostics_session["enabled"] = False
        for handler in tuple(self._diagnostics_entity_handlers):
            try:
                await handler(False)
            except Exception:
                _LOGGER.exception("Could not remove TROVIS diagnostics")

    async def async_prepare_diagnostics_unload(self) -> None:
        """Wait for a toggle already in progress and block new ones on unload."""
        async with self._diagnostics_toggle_lock:
            self._diagnostics_unloading = True

    def resume_diagnostics_after_failed_unload(self) -> None:
        """Allow toggles again if HA could not unload the config entry."""
        self._diagnostics_unloading = False

    def register_diagnostics_listener(
        self, listener: Callable[[], None]
    ) -> Callable[[], None]:
        """Notify only diagnostics-related entities on local state changes."""
        self._diagnostics_listeners.add(listener)

        def unsubscribe() -> None:
            self._diagnostics_listeners.discard(listener)

        return unsubscribe

    def _notify_diagnostics(self) -> None:
        for listener in tuple(self._diagnostics_listeners):
            listener()

    def _record_poll_result(
        self, started: float, error: Exception | None = None
    ) -> None:
        """Track an actual full-read attempt, not a scan pause or a write."""
        completed = datetime.now(UTC).isoformat(timespec="seconds")
        self._last_poll_completed_at = completed
        self._last_poll_duration = monotonic() - started
        self._last_poll_error = None
        if error is None:
            self._last_successful_poll_at = completed
            return

        # Do not publish arbitrary exception text: it can contain hostnames,
        # addresses or other details that must not leave the local system.
        self._last_poll_error = type(error).__name__
        if isinstance(error, ModbusExceptionError):
            if error.exception_code is not None:
                self._last_poll_error += f" (0x{error.exception_code:02X})"
            if error.block is not None and error.block.space in {"holding", "coil"}:
                start = error.block.address
                stop = start + error.block.count - 1
                self._last_poll_error += f", {error.block.space} PDU {start}-{stop}"

        # HA notifies coordinator listeners after success or a transition to
        # failure, but suppresses consecutive failed updates. Refresh just
        # the diagnostics entity in that case, without changing poll health.
        if self.extended_diagnostics_enabled and not self.last_update_success:
            self._notify_diagnostics()

    def _communication_summary(self) -> tuple[str, ...]:
        """Describe only the configured transport and timing, never endpoints."""
        entry = self.config_entry
        settings = {**entry.data, **entry.options}
        connection = settings.get(CONF_CONNECTION_TYPE)
        framer = settings.get(CONF_FRAMER, FRAMER_SOCKET)
        if connection == CONNECTION_TYPE_TCP and framer == FRAMER_SOCKET:
            transport = "Modbus/TCP"
        elif connection == CONNECTION_TYPE_TCP and framer == FRAMER_RTU:
            transport = "Modbus/RTU over TCP"
        elif connection == CONNECTION_TYPE_SERIAL:
            transport = (
                "Modbus/RTU over TCP"
                if str(settings.get(CONF_DEVICE, "")).startswith("socket://")
                else "Modbus/RTU (serial)"
            )
        else:
            transport = "Unknown"
        lines = [
            f"Transport: {transport}",
            f"Unit ID: {int(settings[CONF_UNIT_ID])}",
        ]
        if transport.startswith("Modbus/RTU"):
            baud = int(settings.get(CONF_BAUDRATE, DEFAULT_BAUDRATE))
            bits = int(settings.get(CONF_BYTESIZE, DEFAULT_BYTESIZE))
            parity = settings.get(CONF_PARITY, DEFAULT_PARITY)
            parity = parity if parity in ("N", "E", "O") else "?"
            stop = int(settings.get(CONF_STOPBITS, DEFAULT_STOPBITS))
            lines.append(f"Serial settings: {baud} baud, {bits}{parity}{stop}")
        timing = modbus_timing(entry.options)
        lines.extend(
            (
                f"Polling interval: {self._polling_interval.total_seconds():g} s",
                f"Timeout: {timing['timeout']:g} s",
                f"Connect delay: {timing['connect_delay']:g} s",
                f"Message spacing: {timing['message_spacing']:g} s",
            )
        )
        return tuple(lines)

    @staticmethod
    def _format_read_ranges(ranges: tuple[tuple[int, int], ...] | None) -> str:
        """Keep the original inclusive PDU range boundaries visible."""
        if ranges is None:
            return "(unknown)"
        spans = [str(low) if low == high else f"{low}-{high}" for low, high in ranges]
        if not spans:
            return "(none)"
        return ",\n  ".join(
            ", ".join(spans[index : index + 8]) for index in range(0, len(spans), 8)
        )

    def diagnostic_summary(self, versions: dict[str, str | None]) -> str | None:
        """Format the human-readable summary only after explicit opt-in."""
        if not self.extended_diagnostics_enabled:
            return None

        device = self.device
        info = device.info
        firmware = info.firmware_version
        if firmware is None and device.firmware_reference is not None:
            firmware = f"{device.firmware_reference / 100:.2f}"
        system_code = (
            f"{info.system_code:.1f}" if info.system_code is not None else "unknown"
        )
        if self._last_poll_completed_at is None:
            poll_status = "Not yet polled"
        elif self._last_poll_error is None:
            poll_status = "Successful"
        else:
            poll_status = "Failed; cached values may be stale or incomplete"
        options = self.config_entry.options
        auto_matches = (
            options.get(CONF_AUTO_EXCLUSIONS_FIRMWARE) == device.firmware_reference
        )
        lines = [
            "TROVIS DIAGNOSTICS",
            "==================",
            f"Controller: TROVIS {device.model}",
            f"Firmware: {firmware or 'unknown'}",
            f"Hardware: {info.hardware_version or 'unknown'}",
            f"System: {system_code}",
            "Detected sensors: "
            + (", ".join(sorted(device.detected_sensors)) or "(none)"),
            "",
            "SOFTWARE VERSIONS",
            "-----------------",
            f"Integration: {versions['integration_version'] or 'unknown'}",
            f"trovis-modbus: {versions['library_version'] or 'unknown'}",
            f"modbus-connection: {versions['modbus_connection_version'] or 'unknown'}",
            f"tmodbus: {versions['tmodbus_version'] or 'unknown'}",
            "",
            "MODBUS CONFIGURATION",
            "--------------------",
            *self._diagnostic_communication,
            "",
            "READ RANGES AND EXCLUSIONS (zero-based PDU addresses)",
            "----------------------------------------------------",
            "Holding registers:",
            "  " + self._format_read_ranges(info.register_ranges),
            "Coils:",
            "  " + self._format_read_ranges(info.coil_ranges),
        ]
        for label, key in (
            ("Register", CONF_EXCLUDED_REGISTERS),
            ("Coil", CONF_EXCLUDED_COILS),
        ):
            manual, auto = option_parts(options.get(key))
            lines.extend(
                (
                    f"{label} exclusions (configured manual): {manual or '(none)'}",
                    f"{label} exclusions (configured auto): "
                    + ((auto or "(none)") if auto_matches else "(firmware mismatch)"),
                )
            )
        lines.extend(
            (
                "",
                "LAST POLLING RESULT (UTC)",
                "-------------------------",
                f"Status: {poll_status}",
                f"Completed: {self._last_poll_completed_at or '(none)'}",
                f"Last successful: {self._last_successful_poll_at or '(none)'}",
            )
        )
        if self._last_poll_duration is not None:
            lines.append(f"Duration: {self._last_poll_duration:.2f} s")
        if self._last_poll_error is not None:
            lines.append(f"Error: {self._last_poll_error}")
        lines.extend(
            (
                "",
                "MANUAL REGISTER QUERIES",
                "-----------------------",
                *(self._diagnostic_queries["registers"] or ["(none)"]),
                "",
                "MANUAL COIL QUERIES",
                "-------------------",
                *(self._diagnostic_queries["coils"] or ["(none)"]),
            )
        )
        return "\n".join(lines)

    @asynccontextmanager
    async def async_modbus_write_guard(self) -> AsyncIterator[None]:
        """Never allow HA-originated Modbus writes to overlap a scan/poll."""
        if self._scan_active:
            raise HomeAssistantError(
                "TROVIS datapoint scan is running; writing is paused"
            )
        async with self._modbus_lock:
            if self._scan_active:
                raise HomeAssistantError(
                    "TROVIS datapoint scan is running; writing is paused"
                )
            yield

    def async_toggle_scan(self) -> None:
        """Start a fresh scan or request cancellation of the running scan."""
        if self._scan_task is not None and not self._scan_task.done():
            if self._scan_active and self.scan_status != "Cancelling":
                self.scan_status = "Cancelling"
                self._scan_task.cancel()
                self._notify_scan()
            return
        if self._scan_unloading:
            return
        self._scan_active = True
        self.update_interval = None
        self.scan_report = None
        self.scan_timestamp = None
        self.scan_requests = 0
        self.scan_status = f"0/{REGISTER_COUNT} registers analyzed"
        self._scan_last_phase = None
        self._scan_last_progress = 0
        self._notify_scan()
        _LOGGER.info(
            "%s: Starting read-only Modbus datapoint scan (model=%s, "
            "firmware=%s, %d registers, %d coils); normal polling paused",
            self.config_entry.title,
            self.device.model,
            self.device.info.firmware_version or self.device.firmware_reference,
            REGISTER_COUNT,
            COIL_COUNT,
        )
        try:
            self._scan_task = self.config_entry.async_create_background_task(
                self.hass,
                self._async_run_scan(),
                name=f"TROVIS datapoint scan: {self.config_entry.title}",
                eager_start=True,
            )
        except Exception:
            _LOGGER.exception(
                "%s: Could not start Modbus datapoint scan",
                self.config_entry.title,
            )
            self._scan_active = False
            self.update_interval = self._polling_interval
            self.scan_status = "Failed"
            self.async_set_updated_data(self.device)
            self._notify_scan()
            raise

    def _scan_progress(self, update: ScanProgress) -> None:
        """Throttle only the scan entity; avoid updating all polled entities."""
        self.scan_requests = update.requests
        if (
            update.space != self._scan_last_phase
            or update.analyzed == update.total
            or update.analyzed - self._scan_last_progress >= 200
        ):
            self.scan_status = (
                f"{update.analyzed}/{update.total} {update.space} analyzed"
            )
            self._scan_last_phase = update.space
            self._scan_last_progress = update.analyzed
            self._notify_scan()

    async def _async_run_scan(self) -> None:
        """Own the Modbus unit until the scan finishes; always resume polling."""
        try:
            # A poll or HA write already in progress is allowed to finish first.
            async with self._modbus_lock:
                info = self.device.info
                result = await async_scan_datapoints(
                    self.device._unit,
                    model=self.device.model,
                    firmware=(
                        info.firmware_version or str(self.device.firmware_reference)
                    ),
                    hardware=info.hardware_version,
                    system_code=(
                        str(info.system_code) if info.system_code is not None else None
                    ),
                    # The HA-local unit proxy already retries timeouts twice.
                    retries=0,
                    progress=self._scan_progress,
                )
            self.scan_status = result.status
            self.scan_report = result.report
            self.scan_timestamp = datetime.now(UTC).isoformat(timespec="seconds")
            self.scan_requests = result.requests
            _LOGGER.info(
                "%s: Modbus datapoint scan %s after %.1f s / %d read operations; "
                "normal polling resuming",
                self.config_entry.title,
                result.status,
                result.elapsed_seconds,
                result.requests,
            )
            # Keep the complete report visible with HA's default WARNING level.
            _LOGGER.warning(
                "%s: Modbus datapoint scan report (%s):\n%s",
                self.config_entry.title,
                result.status,
                result.report,
            )
        except asyncio.CancelledError:
            self.scan_status = "Cancelled"
            _LOGGER.info(
                "%s: Modbus datapoint scan cancelled; normal polling resuming",
                self.config_entry.title,
            )
            # Cancellation is an expected user action; do not retain a partial
            # report as if all addresses had been classified.
        except Exception:
            self.scan_status = "Failed"
            _LOGGER.exception(
                "%s: Modbus datapoint scan failed", self.config_entry.title
            )
        finally:
            self._scan_active = False
            self.update_interval = self._polling_interval
            self._notify_scan()
            try:
                if not self._scan_unloading:
                    # Re-arm scheduled polling even if the immediate refresh fails.
                    self.async_set_updated_data(self.device)
                    await self.async_refresh()
            finally:
                self._scan_task = None

    async def async_stop_scan_for_unload(self) -> None:
        """Cancel and await scan cleanup before unloading the config entry."""
        self._scan_unloading = True
        task = self._scan_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _async_update_data(self) -> Trovis557x:
        """Refresh all TROVIS data."""
        started = monotonic()

        if self._scan_active:
            # A scheduled/manual refresh can still arrive during the pause.
            # Keep the last known values without touching the Modbus unit.
            return self.device
        try:
            async with self._modbus_lock:
                if self._scan_active:
                    return self.device
                await self.device.async_update()
        except ModbusError as err:
            self._record_poll_result(started, err)
            # Auto-exclusion confirmation also performs Modbus reads. It must
            # finish before a scan takes ownership of the consumer-local unit.
            if not self._scan_active:
                async with self._modbus_lock:
                    if not self._scan_active:
                        await self._async_diagnose_illegal_address(err)
            if self._developer_mode:
                _DEV_LOGGER.info(
                    "%s: Full read failed after %.2fs.",
                    self.config_entry.title,
                    monotonic() - started,
                )

            raise UpdateFailed(f"Error communicating with Trovis: {err}") from err
        except Exception as err:
            self._record_poll_result(started, err)
            raise

        self._record_poll_result(started)
        if self._developer_mode:
            _DEV_LOGGER.info(
                "%s: Full read took %.2fs.",
                self.config_entry.title,
                monotonic() - started,
            )

        return self.device

    async def _async_diagnose_illegal_address(self, error: ModbusError) -> None:
        """Learn only confirmed single-address 0x02 errors from bounded blocks."""
        if self._exclusion_reload_pending:
            return
        block = illegal_address_block(error)
        firmware = getattr(self.device, "firmware_reference", None)
        if block is None or not isinstance(firmware, int):
            return
        entry = self.config_entry
        key = (
            CONF_EXCLUDED_REGISTERS if block.space == "holding" else CONF_EXCLUDED_COILS
        )
        try:
            confirmed = await async_confirm_illegal_addresses(self.device._unit, block)
        except ModbusError as diagnostic_error:
            _LOGGER.warning(
                "%s: Cannot confirm illegal %s block %d..%d: %s; "
                "no automatic exclusion learned",
                entry.title,
                block.space,
                block.address,
                block.address + block.count - 1,
                diagnostic_error,
            )
            return
        if not confirmed:
            _LOGGER.warning(
                "%s: Read block %s %d..%d was rejected with 0x02, "
                "but every single address succeeded; no exclusion learned",
                entry.title,
                block.space,
                block.address,
                block.address + block.count - 1,
            )
            return
        try:
            manually, automatically = option_parts(entry.options.get(key))
            firmware_matches = (
                entry.options.get(CONF_AUTO_EXCLUSIONS_FIRMWARE) == firmware
            )
            already_excluded = parse_address_list(manually) | (
                parse_address_list(automatically) if firmware_matches else frozenset()
            )
            to_add = confirmed - already_excluded
            if not to_add:
                return
            options = with_confirmed_automatic(
                entry.options,
                firmware,
                set(to_add) if block.space == "holding" else set(),
                set(to_add) if block.space == "coil" else set(),
            )
        except ValueError as err:
            _LOGGER.error(
                "%s: Cannot persist automatic Modbus exclusions: %s",
                entry.title,
                err,
            )
            return
        _LOGGER.warning(
            "%s: Model %s / firmware %d: confirmed Modbus 0x02 for %s "
            "block %d..%d; excluding only addresses %s (zero-based)",
            entry.title,
            self.device.model,
            firmware,
            block.space,
            block.address,
            block.address + block.count - 1,
            ",".join(str(address) for address in sorted(to_add)),
        )
        if self.hass.config_entries.async_update_entry(entry, options=options):
            self._exclusion_reload_pending = True
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
