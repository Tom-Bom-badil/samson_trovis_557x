"""The Samson Trovis 557x integration."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import voluptuous as vol
from homeassistant.components.modbus import async_get_unit
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform, UnitOfTemperature
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
    service,
)
from homeassistant.helpers.entity import DeviceInfo, async_generate_entity_id
from homeassistant.helpers.entity_platform import async_get_current_platform
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify
from modbus_connection import (
    ModbusError,
    ModbusSerialParams,
    ModbusTcpParams,
    ModbusTimeoutError,
)

from .const import (
    CONF_BAUDRATE,
    CONF_BYTESIZE,
    CONF_CONNECTION_TYPE,
    CONF_DETECTED_SENSORS,
    CONF_DEVICE,
    CONF_EXCLUDED_COILS,
    CONF_EXCLUDED_REGISTERS,
    CONF_FIRMWARE,
    CONF_FRAMER,
    CONF_HEAT_METER_INDICES,
    CONF_HOST,
    CONF_MODEL,
    CONF_PARITY,
    CONF_PORT,
    CONF_SLUG,
    CONF_STOPBITS,
    CONF_UNIT_ID,
    CONNECTION_TYPE_SERIAL,
    CONNECTION_TYPE_TCP,
    DEFAULT_BAUDRATE,
    DEFAULT_BYTESIZE,
    DEFAULT_PARITY,
    DEFAULT_SLUG,
    DEFAULT_STOPBITS,
    DIAGNOSTICS_SESSION_STATE,
    DOMAIN,
    FRAMER_RTU,
    FRAMER_SOCKET,
)
from .exclusion_state import effective_addresses, invalidate_stale_automatic

if TYPE_CHECKING:
    from trovis_modbus import Trovis557x
    from trovis_modbus.metadata import (
        BooleanMetadata,
        DatapointMetadata,
        EnumMetadata,
        NumberMetadata,
    )

    from .coordinator import TrovisCoordinator


SERVICE_SET_SIMULATION_VALUE = "set_simulation_value"
SERVICE_RESET_SIMULATION = "reset_simulation"
ATTR_SIMULATION_FIELD = "field"
ATTR_SIMULATION_VALUE = "value"
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_LOGGER = logging.getLogger(__name__)
_READ_RETRIES = 2


def _installed_version(distribution: str) -> str | None:
    """Read installed distribution metadata, not imported source metadata."""
    try:
        value = version(distribution)
    except (PackageNotFoundError, OSError, ValueError):
        return None
    return value if isinstance(value, str) and value.strip() else None


def read_software_versions() -> dict[str, str | None]:
    """Return local integration and installed distribution version strings.

    Call from an executor: manifest and distribution metadata access may
    perform filesystem I/O. Installed distribution metadata does not identify
    a developer override of the imported library source code.
    """
    integration_version = None
    try:
        manifest = json.loads(
            Path(__file__).with_name("manifest.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        pass
    else:
        if isinstance(manifest, dict):
            value = manifest.get("version")
            if isinstance(value, str) and value.strip():
                integration_version = value

    return {
        "integration_version": integration_version,
        "library_version": _installed_version("trovis-modbus"),
        "modbus_connection_version": _installed_version("modbus-connection"),
        "tmodbus_version": _installed_version("tmodbus"),
    }


def _socket_device(host: str, port: int) -> str:
    """Return a socket:// serial device, including brackets for IPv6."""
    address = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"socket://{address}:{port}"


def _serial_modbus_params(
    data: Mapping[str, Any],
    device: str,
) -> ModbusSerialParams:
    """Build TROVIS RTU serial parameters."""
    return ModbusSerialParams(
        device=device,
        baudrate=int(data.get(CONF_BAUDRATE, DEFAULT_BAUDRATE)),
        bytesize=cast(
            Literal[7, 8],
            int(data.get(CONF_BYTESIZE, DEFAULT_BYTESIZE)),
        ),
        parity=cast(
            Literal["N", "E", "O"],
            str(data.get(CONF_PARITY, DEFAULT_PARITY)),
        ),
        stopbits=cast(
            Literal[1, 2],
            int(data.get(CONF_STOPBITS, DEFAULT_STOPBITS)),
        ),
        framer=FRAMER_RTU,
    )


def create_modbus_params(
    data: Mapping[str, Any],
) -> ModbusSerialParams | ModbusTcpParams:
    """Build Modbus connection parameters for the Home Assistant shared stack."""
    connection_type = str(data[CONF_CONNECTION_TYPE])

    if connection_type == CONNECTION_TYPE_TCP:
        host = str(data[CONF_HOST])
        port = int(data[CONF_PORT])
        framer = str(data.get(CONF_FRAMER, FRAMER_SOCKET))

        if framer == FRAMER_SOCKET:
            return ModbusTcpParams(
                host=host,
                port=port,
            )

        # Compatibility with config entries created before modbus-connection
        # 4.12, where socket:// was stored as TCP + RTU framing.
        if framer == FRAMER_RTU:
            return _serial_modbus_params(
                data,
                _socket_device(host, port),
            )

        raise ValueError(f"Unsupported TCP framer: {framer!r}")

    if connection_type == CONNECTION_TYPE_SERIAL:
        return _serial_modbus_params(
            data,
            str(data[CONF_DEVICE]),
        )

    raise ValueError(f"Unsupported Modbus connection type: {connection_type!r}")


def require_datapoint_metadata(
    component: Any,
    field: str,
) -> DatapointMetadata:
    """Return neutral TROVIS metadata for a component field."""
    if hasattr(component, "metadata_for"):
        metadata = component.metadata_for(field)
        if metadata is not None:
            return metadata
    if hasattr(component, "require_metadata_for"):
        try:
            return component.require_metadata_for(field)
        except (AttributeError, KeyError) as err:
            raise ValueError(f"TROVIS field {field!r} has no metadata") from err

    raise ValueError(f"TROVIS field {field!r} has no metadata")


def component_supports_datapoint(
    component: Any,
    field: str,
) -> bool:
    """Return whether a component exposes metadata for a datapoint."""
    # Metadata alone is insufficient: model ranges, per-device exclusions,
    # and firmware ``None`` overrides can remove fields that remain declared.
    readable = getattr(component, "is_field_readable", None)
    if callable(readable) and not readable(field):
        return False
    try:
        require_datapoint_metadata(component, field)
    except ValueError:
        return False

    return True


def require_number_metadata(
    component: Any,
    field: str,
) -> NumberMetadata:
    """Return number metadata for a component field."""
    metadata = require_datapoint_metadata(component, field)
    if metadata.number is None:
        raise ValueError(f"TROVIS field {field!r} is not numeric")

    return metadata.number


def require_enum_metadata(
    component: Any,
    field: str,
) -> EnumMetadata:
    """Return enum metadata for a component field."""
    metadata = require_datapoint_metadata(component, field)

    if metadata.enum is None:
        raise ValueError(f"TROVIS field {field!r} is not an enum")

    return metadata.enum


def require_boolean_metadata(
    component: Any,
    field: str,
) -> BooleanMetadata:
    """Return boolean metadata for a component field."""
    metadata = require_datapoint_metadata(component, field)

    if metadata.boolean is None:
        raise ValueError(f"TROVIS field {field!r} is not boolean")

    return metadata.boolean


def ha_unit_from_number(number: NumberMetadata) -> str | None:
    """Map a neutral TROVIS unit to a Home Assistant unit."""
    if number.unit == "°C":
        return UnitOfTemperature.CELSIUS

    if number.unit == "K":
        return UnitOfTemperature.KELVIN

    if number.unit is None or number.unit.strip() == "":
        return None

    return number.unit


## this is relevant for developers only
try:
    from ._local_dev_overrides import (
        DEVELOPER_MODE,
        apply_local_function_overrides,
        apply_local_log_overrides,
        log_dev_info,
    )
except ModuleNotFoundError:
    DEVELOPER_MODE = False
    log_dev_info = None
else:
    if DEVELOPER_MODE:
        apply_local_function_overrides()
        apply_local_log_overrides()


class _ReadRetryModbusUnit:
    """TROVIS-local ModbusUnit proxy with timeout retries for pure reads.

    The Home Assistant unit may be shared, so do not monkeypatch methods on the
    Core-owned object itself. This proxy affects only the TROVIS consumer while
    forwarding the complete remaining ModbusUnit surface unchanged.
    """

    # Let trovis-modbus avoid replaying a reset after the final read timeout.
    trovis_retries_read_timeouts = _READ_RETRIES > 0

    def __init__(self, unit: Any, device_name: str) -> None:
        self._unit = unit
        self._device_name = device_name

    def __getattr__(self, name: str) -> Any:
        """Forward every operation not overridden below to the shared unit."""
        return getattr(self._unit, name)

    async def _read_with_retry(
        self,
        method_name: str,
        address: int,
        count: int,
    ) -> Any:
        method = getattr(self._unit, method_name)

        for attempt in range(_READ_RETRIES + 1):
            try:
                result = await method(address, count)
            except ModbusTimeoutError:
                if attempt >= _READ_RETRIES:
                    _log_read_retry(
                        "%s: %s(%d, %d) timed out on all %d attempts.",
                        self._device_name,
                        method_name,
                        address,
                        count,
                        _READ_RETRIES + 1,
                    )
                    raise

                _log_read_retry(
                    "%s: %s(%d, %d) timed out, retry %d/%d.",
                    self._device_name,
                    method_name,
                    address,
                    count,
                    attempt + 1,
                    _READ_RETRIES,
                )
                continue

            if attempt:
                _log_read_retry(
                    "%s: %s(%d, %d) retry succeeded on attempt %d/%d.",
                    self._device_name,
                    method_name,
                    address,
                    count,
                    attempt + 1,
                    _READ_RETRIES + 1,
                )
            return result

        raise AssertionError("unreachable")

    async def read_holding_registers(self, address: int, count: int) -> list[int]:
        """Read holding registers with up to two timeout retries."""
        return await self._read_with_retry("read_holding_registers", address, count)

    async def read_coils(self, address: int, count: int) -> list[bool]:
        """Read coils with up to two timeout retries."""
        return await self._read_with_retry("read_coils", address, count)


def _log_read_retry(message: str, *args: object) -> None:
    """Log retry diagnostics only in developer mode or normal DEBUG logging."""
    if DEVELOPER_MODE and log_dev_info is not None:
        log_dev_info(message, *args)
        return
    _LOGGER.debug(message, *args)


def with_read_retries(unit: Any, device_name: str) -> Any:
    """Return a TROVIS-local unit view with pure-read timeout retries."""
    if isinstance(unit, _ReadRetryModbusUnit):
        return unit
    return _ReadRetryModbusUnit(unit, device_name)


def rk1_to_rk3_indices(coordinator: TrovisCoordinator) -> tuple[int, ...]:
    """Return active technical Rk1-Rk3 slots for this hydronic system."""
    return tuple(
        index for index in coordinator.device.control_circuit_indices if index <= 3
    )


def _rk_sub_device(
    coordinator: TrovisCoordinator,
    index: int,
) -> tuple[str, str, str]:
    """Return identity and role-aware presentation for one Rk sub-device."""
    from trovis_modbus import ControlCircuitRole

    role = coordinator.device.control_circuit_role(index)
    component = f"rk{index}"

    if role is ControlCircuitRole.HEATING:
        return (
            component,
            f"Rk{index} – Heating circuit {index}",
            f"{component}_heating",
        )

    if role is ControlCircuitRole.PRECONTROL:
        return (
            component,
            f"Rk{index} – Precontrol circuit",
            f"{component}_precontrol",
        )
    if role is ControlCircuitRole.BUFFER_TANK:
        return (
            component,
            f"Rk{index} – Buffer tank circuit",
            f"{component}_buffer_tank",
        )

    if role is ControlCircuitRole.DOMESTIC_HOT_WATER:
        return (
            component,
            "Rk4 – Domestic hot water",
            "rk4_dhw",
        )

    return (
        component,
        f"Rk{index} – Control circuit {index}",
        component,
    )


def _sub_device(
    coordinator: TrovisCoordinator,
    component: str,
) -> tuple[str, str, str] | None:
    """Return (sub-device id, fallback name, translation key), or None."""
    if component == "sensors":
        return "measurements", "Measurements", "measurements"

    if component == "solar":
        return "solar", "Solar – Solar circuit", "solar"

    if component == "pumps_and_valves":
        return "pumps_and_valves", "Pumps and Valves", "pumps_and_valves"
    if component == "buffer_tank":
        return _rk_sub_device(coordinator, 1)

    if component in {"wmz1", "wmz2", "wmz3"}:
        index = int(component[-1])
        return component, f"WMZ{index} – Heat meter {index}", component

    if component.startswith("rk") and component[2:].isdigit():
        index = int(component[2:])
        if 1 <= index <= 4:
            return _rk_sub_device(coordinator, index)

    return None


def _entry_slug(value: object) -> str:
    """Return a Home Assistant friendly entity prefix."""
    return slugify(str(value or "")) or DEFAULT_SLUG


class TrovisEntity(CoordinatorEntity["TrovisCoordinator"]):
    """Common identity + device-info for every TROVIS entity."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: TrovisCoordinator,
        key: str,
        component: str,
        platform: str,
        translation_key: str | None = None,
        translation_placeholders: Mapping[str, str] | None = None,
        device_component: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._component = component
        entry = coordinator.config_entry

        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_translation_key = translation_key or key
        self._attr_translation_placeholders = dict(translation_placeholders or {})

        entity_slug = _entry_slug(entry.data.get(CONF_SLUG, entry.title))
        object_id = f"{entity_slug}_{key}"
        self._attr_suggested_object_id = object_id
        self.entity_id = async_generate_entity_id(
            f"{platform}.{{}}",
            object_id,
            hass=coordinator.hass,
        )

        info = coordinator.device.info
        sub = _sub_device(coordinator, device_component or component)
        if sub is None:
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, entry.entry_id)},
                manufacturer=info.manufacturer,
                model=info.model,
                name=entry.title,
                sw_version=info.firmware_version,
                hw_version=info.hardware_version,
                serial_number=info.serial_number,
            )
        else:
            sub_id, sub_name, sub_translation_key = sub
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, f"{entry.entry_id}_{sub_id}")},
                manufacturer=info.manufacturer,
                name=sub_name,
                translation_key=sub_translation_key,
                via_device_id=dr.async_get_device_id_by_identifier(
                    coordinator.hass,
                    (DOMAIN, entry.entry_id),
                    config_entry_id=entry.entry_id,
                ),
            )

    @property
    def _subsystem(self) -> Any:
        """Return the shared library component used by this entity."""
        return getattr(
            self.coordinator.device,
            self._component,
        )

    async def _async_write_datapoint(
        self,
        field: str,
        value: object,
    ) -> None:
        """Write one library datapoint and refresh the shared coordinator."""
        from trovis_modbus import (
            TrovisValueValidationError,
            TrovisWriteAccessDisabledError,
            TrovisWriteAccessError,
            TrovisWriteNotImplementedError,
            TrovisWriteVerificationError,
        )

        if not self.coordinator.device.writing_enabled:
            raise HomeAssistantError("Please enable writing for changes!")
        try:
            async with self.coordinator.async_modbus_write_guard():
                # Access or field availability can change while waiting for a poll.
                if not self.coordinator.device.writing_enabled:
                    raise HomeAssistantError("Please enable writing for changes!")
                if not self.available:
                    raise HomeAssistantError("TROVIS data point is no longer available")
                verified = await self._subsystem.async_write_datapoint(
                    field,
                    value,
                    access_code=self.coordinator.access_code,
                )
        except (
            TrovisWriteAccessDisabledError,
            TrovisWriteAccessError,
            TrovisWriteVerificationError,
            TrovisValueValidationError,
        ) as err:
            raise HomeAssistantError(str(err)) from err
        except TrovisWriteNotImplementedError as err:
            raise HomeAssistantError(
                "Writing TROVIS data points is not implemented yet"
            ) from err

        if verified is True:
            # The library has already read the exact written field back and
            # updated its local component cache. Publish that verified state
            # immediately instead of waiting for the coordinator's debounce
            # window plus another complete 4-5 second controller poll.
            self.coordinator.async_set_updated_data(self.coordinator.device)
            return

        # Explicit command/trigger fields such as Rk4 CL1807 deliberately skip
        # readback/retry because repeating them may execute the action twice.
        # Keep the old full-refresh path for those exceptional writes only.
        await self.coordinator.async_request_refresh()

    async def _async_set_operating_mode(self, value: object) -> None:
        """Set one external operating mode without the HA write-access gate."""
        from trovis_modbus import (
            TrovisValueValidationError,
            TrovisWriteAccessDisabledError,
            TrovisWriteAccessError,
            TrovisWriteVerificationError,
        )

        try:
            async with self.coordinator.async_modbus_write_guard():
                await self._subsystem.async_set_operating_mode(
                    value,
                    access_code=self.coordinator.access_code,
                )
        except (
            TrovisWriteAccessDisabledError,
            TrovisWriteAccessError,
            TrovisWriteVerificationError,
            TrovisValueValidationError,
        ) as err:
            raise HomeAssistantError(str(err)) from err

        # The library verified the effective mode and refreshed ownership. Publish
        # those targeted cache updates without a full controller refresh.
        self.coordinator.async_set_updated_data(self.coordinator.device)

    async def _async_release_operating_mode_control(self) -> None:
        """Release this circuit's operating-mode ownership back to AUTARK."""
        from trovis_modbus import (
            TrovisWriteAccessDisabledError,
            TrovisWriteAccessError,
            TrovisWriteVerificationError,
        )

        try:
            async with self.coordinator.async_modbus_write_guard():
                await self._subsystem.async_release_operating_mode_control(
                    access_code=self.coordinator.access_code,
                )
        except (
            TrovisWriteAccessDisabledError,
            TrovisWriteAccessError,
            TrovisWriteVerificationError,
        ) as err:
            raise HomeAssistantError(str(err)) from err

        # The library verified ownership=AUTARK and refreshed active_mode.
        self.coordinator.async_set_updated_data(self.coordinator.device)


async def _async_set_simulation_value(
    entity: Any,
    service_call: ServiceCall,
) -> None:
    """Route a local simulation-value action to a simulation helper entity."""
    from .simulation import TrovisHeatingCurveSimulationSensor

    if not isinstance(entity, TrovisHeatingCurveSimulationSensor):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="not_simulation_entity",
            translation_placeholders={"entity_id": entity.entity_id},
        )

    await entity.async_set_simulation_value(
        field=str(service_call.data[ATTR_SIMULATION_FIELD]),
        value=float(service_call.data[ATTR_SIMULATION_VALUE]),
    )


async def _async_reset_simulation(
    entity: Any,
    _service_call: ServiceCall,
) -> None:
    """Route a reset action to a simulation helper entity."""
    from .simulation import TrovisHeatingCurveSimulationSensor

    if not isinstance(entity, TrovisHeatingCurveSimulationSensor):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="not_simulation_entity",
            translation_placeholders={"entity_id": entity.entity_id},
        )
    await entity.async_reset_simulation()


async def async_setup(
    hass: HomeAssistant,
    _config: Mapping[str, Any],
) -> bool:
    """Set up integration-wide TROVIS entity actions."""
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_SET_SIMULATION_VALUE,
        entity_domain="sensor",
        schema={
            vol.Required(ATTR_SIMULATION_FIELD): cv.string,
            vol.Required(ATTR_SIMULATION_VALUE): vol.Coerce(float),
        },
        func=_async_set_simulation_value,
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_RESET_SIMULATION,
        entity_domain="sensor",
        schema=None,
        func=_async_reset_simulation,
    )
    return True


PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    # Temporarily disabled; dedicated redesign pending - this is NOT a thermostat!
    # Platform.CLIMATE,
    Platform.DATE,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
    Platform.TIME,
    Platform.WATER_HEATER,
]


async def _async_ensure_configuration_topology(device: Trovis557x) -> None:
    """Never register circuit entities using the model-only topology fallback."""
    if device.configuration_topology is not None:
        return

    try:
        system_code = await device.async_read_system_code()
    except (ModbusError, OSError, ValueError) as err:
        raise ConfigEntryNotReady(
            f"Cannot read mandatory TROVIS system code (HR40002): {err}"
        ) from err

    if device.configuration_topology is None:
        raise ConfigEntryNotReady(f"Unknown TROVIS hydronic system {system_code:.1f}")

    _LOGGER.info(
        "TROVIS %s: Recovered system code %.1f via HR40002 before entity setup",
        device.model,
        system_code,
    )


async def async_setup_extended_diagnostics_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    factories: Mapping[str, Callable[[], TrovisEntity]],
) -> None:
    """Register optional entities for the current platform, without a reload."""
    platform = async_get_current_platform()
    registry = er.async_get(hass)

    async def reconcile(enabled: bool) -> None:
        for key, factory in factories.items():
            unique_id = f"{entry.entry_id}_{key}"
            entity_id = registry.async_get_entity_id(platform.domain, DOMAIN, unique_id)
            if enabled:
                if entity_id is None or entity_id not in platform.entities:
                    # The normal setup callback schedules a task. Await the
                    # public platform method here so OFF/ON cannot race it.
                    await platform.async_add_entities([factory()])
                    entity_id = registry.async_get_entity_id(
                        platform.domain, DOMAIN, unique_id
                    )
                    registry_entry = (
                        registry.async_get(entity_id) if entity_id else None
                    )
                    # Respect HA/user-disabled entities; do not override the
                    # registry's disabled_by flag, even on an explicit opt-in.
                    if registry_entry is None or (
                        not registry_entry.disabled
                        and entity_id not in platform.entities
                    ):
                        raise HomeAssistantError(
                            "Could not add TROVIS extended diagnostics entity"
                        )
            elif entity_id is not None:
                if (entity := platform.entities.get(entity_id)) is not None:
                    # A normal remove leaves a restored 'unavailable' state.
                    # Force removal and await unsubscription before deleting
                    # the registry entry or permitting the next activation.
                    await entity.async_remove(force_remove=True)
                # Also remove leftover registry entries from a previous HA
                # session. The registry handles its restored state itself.
                registry.async_remove(entity_id)

    unsubscribe = await entry.runtime_data.async_register_diagnostics_entities(
        reconcile
    )
    entry.async_on_unload(unsubscribe)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[TrovisCoordinator],
) -> bool:
    """Set up Trovis 557x from a config entry."""

    from trovis_modbus import Trovis557x

    from .coordinator import TrovisCoordinator

    # Timing imports the library; defer until the local developer override ran.
    from .timing import modbus_timing, polling_interval

    if not hasattr(Trovis557x, "async_read_system_code"):
        raise ConfigEntryNotReady(
            "Install the updated trovis-modbus library before starting "
            "this version of the HA integration"
        )

    settings = {
        **entry.data,
        **entry.options,
    }
    try:
        unit_id = int(settings[CONF_UNIT_ID])
        model = int(settings[CONF_MODEL])
        detected_sensors = tuple(settings[CONF_DETECTED_SENSORS])
        heat_meter_indices = tuple(settings.get(CONF_HEAT_METER_INDICES, ()))
        timing = modbus_timing(entry.options)
        interval = polling_interval(entry.options)
        params = create_modbus_params(settings)
        unit = with_read_retries(
            async_get_unit(hass, entry, params, unit_id),
            entry.title,
        )
    except (KeyError, TypeError, ValueError, OverflowError) as err:
        raise ConfigEntryNotReady(
            "The TROVIS config entry does not contain valid "
            "connection, probe or timing data"
        ) from err
    except HomeAssistantError as err:
        raise ConfigEntryNotReady(str(err)) from err

    # A mandatory two-register identity read precedes ALL polling-plan
    # creation.  The HA integration does not interpret firmware address maps;
    # the Library alone selects applicable field overrides.
    try:
        identity = await Trovis557x.async_identify(unit, **timing)
    except (ModbusError, OSError, ValueError) as err:
        raise ConfigEntryNotReady(
            f"Cannot read mandatory TROVIS model/firmware identity: {err}"
        ) from err
    if identity.model != model:
        raise ConfigEntryNotReady(
            f"Configured TROVIS {model}, controller reports TROVIS "
            f"{identity.model}; use Reconfigure to update this device"
        )
    try:
        options = invalidate_stale_automatic(entry.options, identity.firmware)
        excluded_registers = effective_addresses(
            options, CONF_EXCLUDED_REGISTERS, identity.firmware
        )
        excluded_coils = effective_addresses(
            options, CONF_EXCLUDED_COILS, identity.firmware
        )
    except (TypeError, ValueError) as err:
        raise ConfigEntryNotReady(f"Invalid TROVIS exclusion settings: {err}") from err

    try:
        device = Trovis557x(
            unit,
            model=model,
            detected_sensors=detected_sensors,
            heat_meter_indices=heat_meter_indices,
            excluded_registers=excluded_registers,
            excluded_coils=excluded_coils,
            firmware_reference=identity.firmware,
            **timing,
        )
    except ValueError as err:
        raise ConfigEntryNotReady(str(err)) from err

    # A firmware update invalidates only the old auto-learned exclusions.
    # Existing manual exclusions and WMZ selection survive unchanged.
    if options != dict(entry.options):
        hass.config_entries.async_update_entry(entry, options=options)
    if entry.data.get(CONF_FIRMWARE) != identity.firmware:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_FIRMWARE: identity.firmware}
        )

    coordinator = TrovisCoordinator(
        hass,
        entry,
        device,
        polling_interval=interval,
        developer_mode=DEVELOPER_MODE,
    )

    # old (failing at 5573-1):
    # await coordinator.async_config_entry_first_refresh()
    # new:
    # Populate as much controller state as possible before platform setup, but
    # do not prevent the config entry from loading when single optional Modbus
    # blocks (coils or registers) cannot be read.
    await coordinator.async_refresh()

    # The first pooled read may fail on an optional block before HR40002 is
    # cached. Never let the model-only fallback create permanent HA entities.
    # A targeted read can recover topology without blocking on optional data.
    await _async_ensure_configuration_topology(device)

    # Register the physical TROVIS controller before any platform constructs
    # sub-device entities. Home Assistant 2026.9 deprecates identifier tuples
    # passed as ``via_device``; child DeviceInfo must now reference the actual
    # parent device-registry ID via ``via_device_id``. Pre-registering the
    # controller here makes that ID available independently of platform setup
    # order and keeps all existing device identifiers stable.
    info = coordinator.device.info
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        manufacturer=info.manufacturer,
        model=info.model,
        name=entry.title,
        sw_version=info.firmware_version,
        hw_version=info.hardware_version,
        serial_number=info.serial_number,
    )

    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(
        entry,
        PLATFORMS,
    )
    return True


async def async_unload_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[TrovisCoordinator],
) -> bool:
    """Unload a Trovis 557x config entry."""
    coordinator = entry.runtime_data
    await coordinator.async_prepare_diagnostics_unload()
    try:
        await coordinator.async_stop_scan_for_unload()
        await coordinator.async_wait_for_diagnostics_queries()
        unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    except BaseException:
        coordinator.resume_diagnostics_after_failed_unload()
        raise
    if not unloaded:
        coordinator.resume_diagnostics_after_failed_unload()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Discard session diagnostics when a controller is actually removed."""
    sessions = hass.data.get(DIAGNOSTICS_SESSION_STATE)
    if sessions is not None:
        sessions.pop(entry.entry_id, None)
