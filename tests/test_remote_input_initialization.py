"""Exercise sensor setup, diagnostics and FG state without running HA."""

from __future__ import annotations

import ast
import asyncio
import json
import unittest
from enum import IntEnum
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest.mock import call, patch

import pytest

SENSOR = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "samson_trovis_557x"
    / "sensor.py"
)


class _Sensors:
    declared_fields = {"af1", "fg1", "fg2", "fg3"}

    def __init__(self):
        self.readable = set(self.declared_fields)

    def is_field_readable(self, field):
        return field in self.readable


class _Device:
    def __init__(self):
        self.sensors = _Sensors()
        self.controller = object()
        self.detected_sensors = {"af1", "fg1", "fg2"}
        self.available_sensor_keys = set(self.detected_sensors)
        self.added_override_fields = {}
        self.units = {"af1": "°C", "fg1": None, "fg2": None, "fg3": None}
        self.values = {"af1": 12.5, "fg1": 952, "fg2": 2.5}
        self.has_rk4 = False
        self.has_buffer_tank_circuit = False
        self.has_solar = False
        self.heat_meter_indices = ()
        self.room_heating_circuit_indices = ()
        self.valve_control_circuit_indices = ()

    def remote_input_role(self, index):
        return self.units[f"fg{index}"]

    def sensor_number_metadata(self, field):
        return SimpleNamespace(unit=self.units[field])

    def sensor_value(self, field):
        return self.values.get(field)


class _Coordinator:
    def __init__(self):
        self.device = _Device()
        self.last_update_success = False
        self.scan_active = False
        self.listeners = []
        self.removals = 0
        self.summary = "Test summary"
        self.summary_calls = 0
        self.extended_diagnostics_enabled = False
        self.diagnostics_listeners = set()
        self.diagnostics_handlers = []
        self.scan_status = "Idle"
        self.scan_report = None
        self.scan_timestamp = None
        self.scan_requests = 0
        self.scan_listener = None
        self.scan_toggles = 0

    def register_scan_listener(self, listener):
        self.scan_listener = listener

        def remove():
            self.scan_listener = None

        return remove

    def async_toggle_scan(self):
        if self.extended_diagnostics_enabled:
            self.scan_toggles += 1

    def async_add_listener(self, listener):
        self.listeners.append(listener)

        def remove():
            self.listeners.remove(listener)
            self.removals += 1

        return remove

    def diagnostic_attributes(self, versions):
        self.summary_calls += 1
        return {
            "summary": self.summary,
            "last_poll": "Successful",
            "register_queries": "",
            "coil_queries": "",
        }

    async def async_register_diagnostics_entities(self, handler):
        await handler(self.extended_diagnostics_enabled)
        self.diagnostics_handlers.append(handler)

        def remove():
            self.diagnostics_handlers.remove(handler)

        return remove

    async def async_set_extended_diagnostics_enabled(self, enabled):
        changed = self.extended_diagnostics_enabled != enabled
        self.extended_diagnostics_enabled = enabled
        for handler in self.diagnostics_handlers:
            await handler(enabled)
        if changed:
            for listener in tuple(self.diagnostics_listeners):
                listener()

    def register_diagnostics_listener(self, listener):
        self.diagnostics_listeners.add(listener)

        def remove():
            self.diagnostics_listeners.discard(listener)

        return remove

    def update(self):
        for listener in tuple(self.listeners):
            listener()


class _Entry:
    def __init__(self, coordinator):
        self.runtime_data = coordinator
        self.entry_id = "test-entry"
        self.state = "loaded"
        self.pref_disable_new_entities = True
        self.unload_callbacks = []

    def async_on_unload(self, callback):
        self.unload_callbacks.append(callback)

    def unload(self):
        self.state = "unload_in_progress"
        for callback in reversed(self.unload_callbacks):
            callback()


class _Entity:
    def __init__(self, coordinator, key, component, *args, **kwargs):
        self.coordinator = coordinator
        self.key = key
        self._subsystem = getattr(coordinator.device, component)
        self.remove_callbacks = []
        self.state_writes = 0

    async def async_added_to_hass(self):
        pass

    def async_on_remove(self, callback):
        self.remove_callbacks.append(callback)

    def async_write_ha_state(self):
        self.state_writes += 1

    async def async_remove(self, *, force_remove=False):
        assert force_remove
        for callback in reversed(self.remove_callbacks):
            callback()
        self.remove_callbacks.clear()

    @property
    def available(self):
        return self.coordinator.last_update_success


class _Registry:
    def __init__(self):
        self.entries = {}
        self.deleted = {}
        self.removed = []

    def async_get_entity_id(self, domain, platform, unique_id):
        entry = self.entries.get((domain, platform, unique_id))
        return entry.entity_id if entry else None

    def async_get(self, entity_id):
        return next(
            (entry for entry in self.entries.values() if entry.entity_id == entity_id),
            None,
        )

    def async_remove(self, entity_id):
        for key, entry in tuple(self.entries.items()):
            if entry.entity_id == entity_id:
                self.deleted[key] = self.entries.pop(key)
                self.removed.append(entity_id)
                return

    def add(self, key, *, entity_id=None, disabled=False):
        entry = self.deleted.pop(key, None) or SimpleNamespace(
            entity_id=entity_id
            or f"{key[0]}.test_{key[-1].removeprefix('test-entry_')}",
            disabled=disabled,
        )
        self.entries[key] = entry
        return entry


class _Platform:
    def __init__(self, registry, entities, domain="sensor"):
        self.domain = domain
        self.registry = registry
        self.all_entities = entities
        self.entities = {}
        self.add_count = 0

    async def async_add_entities(self, entities):
        for entity in entities:
            self.add_count += 1
            key = (self.domain, "samson_trovis_557x", f"test-entry_{entity.key}")
            registry_entry = self.registry.entries.get(key) or self.registry.add(key)
            if registry_entry.disabled:
                continue
            entity.entity_id = registry_entry.entity_id
            assert entity.entity_id not in self.entities
            self.entities[entity.entity_id] = entity
            self.all_entities.append(entity)

            def remove(current=entity):
                del self.entities[current.entity_id]
                self.all_entities.remove(current)

            entity.async_on_remove(remove)
            await entity.async_added_to_hass()


class _Statistics:
    def __init__(self, hass):
        self.started = False

    def start(self):
        self.started = True

    def stop(self):
        self.started = False


def _description(field):
    return SimpleNamespace(
        key=f"sensor_{field}",
        field=field,
        component="sensors",
        value_kind="number",
        translation_key=field,
        translation_placeholders=None,
        device_component=None,
        native_unit_of_measurement=None,
        device_class=None,
        state_class="measurement",
        entity_category=None,
        entity_registry_enabled_default=True,
    )


@pytest.fixture
def sensor_code():
    """Compile the actual setup, filter and FG state methods with minimal doubles."""
    tree = ast.parse(SENSOR.read_text(encoding="utf-8"))
    functions = {
        "_description_supported",
        "_uses_physical_sensor_statistics",
        "_is_remote_input",
        "_remote_input_unit",
        "async_setup_entry",
    }
    nodes = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in functions
    ]
    assert {node.name for node in nodes} == functions
    entity = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "TrovisSensor"
    )
    methods = {"__init__", "available", "native_value"}
    entity.body = [
        node
        for node in entity.body
        if isinstance(node, ast.FunctionDef) and node.name in methods
    ]
    assert {node.name for node in entity.body} == methods
    nodes.append(entity)
    nodes.append(
        next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "TrovisUnassignedSensor"
        )
    )
    nodes.append(
        next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            and node.name == "TrovisExtendedDiagnosticsSensor"
        )
    )
    nodes.append(
        next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            and node.name == "TrovisModbusAddressScanSensor"
        )
    )
    button_tree = ast.parse(SENSOR.with_name("button.py").read_text(encoding="utf-8"))
    for node in button_tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in {"_START_STOP_SCAN", "_RESET_AUTOMATIC"}
            for t in node.targets
        ):
            nodes.append(node)
        elif isinstance(node, ast.ClassDef) and node.name in {
            "TrovisDatapointScanButton",
            "TrovisDiagnosticReadButton",
            "TrovisResetAutoExclusionsButton",
        }:
            nodes.append(node)
        elif (
            isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
        ):
            node.name = "async_setup_button_entry"
            nodes.append(node)
    switch_tree = ast.parse(SENSOR.with_name("switch.py").read_text(encoding="utf-8"))
    nodes.append(
        next(
            node
            for node in switch_tree.body
            if isinstance(node, ast.ClassDef)
            and node.name == "TrovisExtendedDiagnosticsSwitch"
        )
    )
    init_tree = ast.parse(SENSOR.with_name("__init__.py").read_text(encoding="utf-8"))
    nodes.append(
        next(
            node
            for node in init_tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "async_setup_extended_diagnostics_entities"
        )
    )
    platform_context = SimpleNamespace(current=None)
    code = ast.Module(
        body=ast.parse("from __future__ import annotations").body + nodes,
        type_ignores=[],
    )
    namespace = {
        "TrovisEntity": _Entity,
        "DOMAIN": "samson_trovis_557x",
        "er": SimpleNamespace(async_get=lambda hass: hass.registry),
        "async_get_current_platform": lambda: platform_context.current,
        "platform_context": platform_context,
        "HomeAssistantError": RuntimeError,
        "SensorEntity": object,
        "SwitchEntity": object,
        "ButtonEntity": object,
        "ButtonEntityDescription": SimpleNamespace,
        "MATCH_ALL": "*",
        "EntityCategory": SimpleNamespace(DIAGNOSTIC="diagnostic", CONFIG="config"),
        "read_software_versions": lambda: {
            "integration_version": "v2027.01.1",
            "library_version": "3.3.5",
            "modbus_connection_version": "4.12.8",
            "tmodbus_version": "1.1.0",
        },
        "SensorStateClass": SimpleNamespace(MEASUREMENT="measurement"),
        "SensorDeviceClass": SimpleNamespace(ENUM="enum", TEMPERATURE="temperature"),
        "ConfigEntryState": SimpleNamespace(
            LOADED="loaded", SETUP_IN_PROGRESS="setup_in_progress"
        ),
        "callback": lambda function: function,
        "IntEnum": IntEnum,
        "ha_unit_from_number": lambda number: number.unit,
        "_sensor_device_class_from_number": lambda number: None,
        "component_supports_datapoint": lambda component, field: True,
        "_GLOBAL": [_description(field) for field in ("af1", "fg1", "fg2", "fg3")],
        "rk1_to_rk3_indices": lambda coordinator: (),
        "_added_override_sensor_descriptions": lambda coordinator: [],
        "PhysicalSensorStatisticsManager": _Statistics,
    }
    exec(compile(ast.fix_missing_locations(code), str(SENSOR), "exec"), namespace)
    return SimpleNamespace(**namespace)


def _setup(sensor_code, coordinator, registry=None):
    entry = _Entry(coordinator)
    entities = []
    executor_calls = []

    async def executor_job(function):
        executor_calls.append(function)
        return function()

    registry = registry or _Registry()
    platform = _Platform(registry, entities)
    sensor_code.platform_context.current = platform
    hass = SimpleNamespace(async_add_executor_job=executor_job, registry=registry)
    entry.platform = platform
    entry.registry = registry
    asyncio.run(sensor_code.async_setup_entry(hass, entry, entities.extend))
    assert executor_calls
    assert executor_calls == [sensor_code.read_software_versions]
    return entry, entities


def _by_key(entities):
    return {entity.key: entity for entity in entities}


def test_failed_first_refresh_defers_only_detected_remote_inputs(sensor_code):
    coordinator = _Coordinator()
    entry, entities = _setup(sensor_code, coordinator)
    assert set(_by_key(entities)) == {
        "sensor_af1",
    }
    assert len(coordinator.listeners) == 1

    # Even if the cache has a role, do not add during a failed update.
    coordinator.device.units["fg1"] = "Ω"
    coordinator.update()
    assert "sensor_fg1" not in _by_key(entities)

    coordinator.last_update_success = True
    coordinator.update()
    fg1 = _by_key(entities)["sensor_fg1"]
    assert fg1._attr_native_unit_of_measurement == "Ω"
    assert fg1.available
    assert fg1.native_value == 952
    af1 = _by_key(entities)["sensor_af1"]
    assert fg1._statistics_manager is af1._statistics_manager
    assert "sensor_fg2" not in _by_key(entities)

    coordinator.device.units["fg2"] = "K"
    coordinator.update()
    fg2 = _by_key(entities)["sensor_fg2"]
    assert fg2._attr_native_unit_of_measurement == "K"
    assert fg2.available
    assert fg2.native_value == 2.5
    assert "sensor_fg3" not in _by_key(entities)
    assert coordinator.listeners == []
    assert coordinator.removals == 1
    coordinator.update()
    assert len(entities) == 3
    entry.unload()
    assert coordinator.removals == 1


def test_successful_start_preserves_normal_initialization(sensor_code):
    coordinator = _Coordinator()
    coordinator.last_update_success = True
    coordinator.device.units.update(fg1="Ω", fg2="K")
    entry, entities = _setup(sensor_code, coordinator)
    assert set(_by_key(entities)) == {
        "sensor_af1",
        "sensor_fg1",
        "sensor_fg2",
    }
    assert _by_key(entities)["sensor_af1"].native_value == 12.5
    assert _by_key(entities)["sensor_fg1"].native_value == 952
    assert _by_key(entities)["sensor_fg2"].native_value == 2.5
    assert not coordinator.listeners
    entry.unload()


def test_successful_read_with_unresolved_role_and_later_recovery(sensor_code):
    coordinator = _Coordinator()
    coordinator.last_update_success = True
    entry, entities = _setup(sensor_code, coordinator)
    assert "sensor_fg1" not in _by_key(entities)
    coordinator.device.units["fg1"] = "Ω"
    coordinator.scan_active = True
    coordinator.update()
    assert "sensor_fg1" not in _by_key(entities)
    coordinator.scan_active = False
    coordinator.update()
    assert _by_key(entities)["sensor_fg1"].available
    entry.unload()
    assert not coordinator.listeners


def test_pending_respects_readability_and_logical_availability(sensor_code):
    coordinator = _Coordinator()
    coordinator.device.sensors.readable.remove("fg2")
    entry, entities = _setup(sensor_code, coordinator)
    coordinator.device.units.update(fg1="Ω", fg2="K", fg3="Ω")
    coordinator.device.available_sensor_keys.remove("fg1")
    coordinator.last_update_success = True
    coordinator.update()
    assert set(_by_key(entities)) == {
        "sensor_af1",
    }
    coordinator.device.available_sensor_keys.add("fg1")
    coordinator.update()
    assert set(_by_key(entities)) == {
        "sensor_af1",
        "sensor_fg1",
    }
    assert not coordinator.listeners
    entry.unload()


@pytest.mark.parametrize("unit,other", [("Ω", "K"), ("K", "Ω")])
def test_existing_fg_never_publishes_values_with_wrong_unit(sensor_code, unit, other):
    coordinator = _Coordinator()
    coordinator.last_update_success = True
    coordinator.device.units.update(fg1=unit, fg2="K")
    entry, entities = _setup(sensor_code, coordinator)
    fg = _by_key(entities)["sensor_fg1"]
    expected = 952 if unit == "Ω" else 2.5
    coordinator.device.values["fg1"] = expected
    assert fg.available
    assert fg.native_value == expected

    for current in (None, other):
        coordinator.device.units["fg1"] = current
        assert not fg.available
        assert fg.native_value is None
        assert fg._attr_native_unit_of_measurement == unit

    coordinator.device.units["fg1"] = unit
    coordinator.last_update_success = False
    assert not fg.available
    assert fg.native_value is None
    assert fg._attr_native_unit_of_measurement == unit
    coordinator.last_update_success = True
    assert fg.available
    assert fg.native_value == expected
    entry.unload()


def test_unload_removes_pending_listener_and_blocks_late_additions(sensor_code):
    coordinator = _Coordinator()
    entry, entities = _setup(sensor_code, coordinator)
    listener = coordinator.listeners[0]
    entry.state = "unload_in_progress"
    coordinator.last_update_success = True
    coordinator.device.units.update(fg1="Ω", fg2="K")
    listener()
    assert set(_by_key(entities)) == {
        "sensor_af1",
    }
    entry.unload()
    assert not coordinator.listeners
    assert coordinator.removals == 1
    listener()
    assert set(_by_key(entities)) == {
        "sensor_af1",
    }


@pytest.mark.parametrize("field", ["fg1", "fg2", "fg3"])
def test_each_detected_fg_can_be_initialized_after_recovery(sensor_code, field):
    coordinator = _Coordinator()
    coordinator.device.detected_sensors = {"af1", field}
    coordinator.device.available_sensor_keys = {"af1", field}
    entry, entities = _setup(sensor_code, coordinator)
    assert set(_by_key(entities)) == {
        "sensor_af1",
    }
    coordinator.device.units[field] = "Ω"
    coordinator.device.values[field] = 1000
    coordinator.last_update_success = True
    coordinator.update()
    fg = _by_key(entities)[f"sensor_{field}"]
    assert fg._attr_native_unit_of_measurement == "Ω"
    assert fg.available
    assert fg.native_value == 1000
    assert len(entities) == 2
    assert not coordinator.listeners
    entry.unload()


def test_extended_diagnostics_switch_controls_sensor(sensor_code):
    coordinator = _Coordinator()
    registry = _Registry()
    key = ("sensor", "samson_trovis_557x", "test-entry_extended_diagnostics")
    # Simulate the registry entry still existing after a HA restart, including
    # a user-customized entity_id. OFF at setup must remove the stale entry.
    registry.add(key, entity_id="sensor.user_renamed_diagnostics")
    scan_key = ("sensor", "samson_trovis_557x", "test-entry_datapoint_scan")
    registry.add(scan_key, entity_id="sensor.previous_scan")
    entry, entities = _setup(sensor_code, coordinator, registry)
    switch = sensor_code.TrovisExtendedDiagnosticsSwitch(coordinator)
    asyncio.run(switch.async_added_to_hass())
    assert switch.available
    assert not switch.is_on
    assert "extended_diagnostics" not in _by_key(entities)
    assert not registry.entries
    assert registry.removed == [
        "sensor.user_renamed_diagnostics",
        "sensor.previous_scan",
    ]
    assert entry.platform.add_count == 0
    assert coordinator.summary_calls == 0

    # Activation works even if the latest poll failed.
    assert not coordinator.last_update_success
    asyncio.run(switch.async_turn_on())
    diagnostics = _by_key(entities)["extended_diagnostics"]
    scan = _by_key(entities)["datapoint_scan"]
    assert scan.entity_id == "sensor.previous_scan"
    assert scan.available
    assert scan.native_value == "Idle"
    assert coordinator.scan_listener == scan.async_write_ha_state
    assert switch.is_on
    assert diagnostics.available
    assert diagnostics.entity_id == "sensor.user_renamed_diagnostics"
    assert diagnostics.key == switch.key
    assert diagnostics._attr_native_value == "see_attributes"
    assert diagnostics._attr_device_class == "enum"
    assert diagnostics._attr_options == ["see_attributes"]
    assert diagnostics._attr_extra_state_attributes == {
        "integration_version": "v2027.01.1",
        "library_version": "3.3.5",
        "modbus_connection_version": "4.12.8",
        "tmodbus_version": "1.1.0",
    }
    assert diagnostics._unrecorded_attributes == frozenset(
        {"summary", "last_poll", "register_queries", "coil_queries"}
    )
    assert diagnostics.extra_state_attributes["summary"] == "Test summary"
    assert coordinator.summary_calls == 1
    assert diagnostics.state_writes == switch.state_writes == 1

    asyncio.run(switch.async_turn_on())
    assert entry.platform.add_count == 2
    coordinator.summary = "Updated summary"
    for listener in tuple(coordinator.diagnostics_listeners):
        listener()
    assert diagnostics.extra_state_attributes["summary"] == "Updated summary"
    coordinator.last_update_success = True
    coordinator.update()
    assert diagnostics.available
    coordinator.last_update_success = False
    coordinator.update()
    assert diagnostics.available
    assert switch.available
    assert diagnostics._attr_entity_registry_enabled_default
    assert switch._attr_entity_registry_enabled_default
    assert diagnostics._attr_entity_category == "diagnostic"
    assert switch._attr_entity_category == "diagnostic"

    asyncio.run(switch.async_turn_off())
    assert not switch.is_on
    assert "extended_diagnostics" not in _by_key(entities)
    assert not entry.platform.entities
    assert not registry.entries
    assert not diagnostics.remove_callbacks
    assert not scan.remove_callbacks
    assert coordinator.scan_listener is None
    assert coordinator.diagnostics_listeners == {switch.async_write_ha_state}
    assert coordinator.summary_calls == 2

    asyncio.run(switch.async_turn_off())
    asyncio.run(switch.async_turn_on())
    second = _by_key(entities)["extended_diagnostics"]
    assert second is not diagnostics
    assert second.entity_id == diagnostics.entity_id
    assert entry.platform.add_count == 4
    asyncio.run(switch.async_turn_off())
    for remove in switch.remove_callbacks:
        remove()
    assert not coordinator.diagnostics_listeners
    entry.unload()
    assert not coordinator.diagnostics_handlers


def test_sniffer_button_follows_extended_diagnostics(sensor_code):
    coordinator = _Coordinator()
    registry = _Registry()
    entry = _Entry(coordinator)
    key = ("button", "samson_trovis_557x", "test-entry_datapoint_scan")
    registry.add(key, entity_id="button.previous_scan")
    entities = []
    platform = _Platform(registry, entities, domain="button")
    sensor_code.platform_context.current = platform
    hass = SimpleNamespace(registry=registry)
    asyncio.run(sensor_code.async_setup_button_entry(hass, entry, entities.extend))
    assert set(_by_key(entities)) == {"clear_auto_exclusions"}
    assert key not in registry.entries

    asyncio.run(coordinator.async_set_extended_diagnostics_enabled(True))
    button = _by_key(entities)["datapoint_scan"]
    assert button.available
    assert button.entity_id == "button.previous_scan"
    asyncio.run(button.async_press())
    assert coordinator.scan_toggles == 1

    asyncio.run(coordinator.async_set_extended_diagnostics_enabled(False))
    assert set(_by_key(entities)) == {"clear_auto_exclusions"}
    assert key not in registry.entries
    assert not button.available
    asyncio.run(button.async_press())
    assert coordinator.scan_toggles == 1
    entry.unload()


def test_extended_diagnostics_respects_user_disabled_registry_entry(sensor_code):
    coordinator = _Coordinator()
    registry = _Registry()
    key = ("sensor", "samson_trovis_557x", "test-entry_extended_diagnostics")
    registry.add(key, disabled=True)
    entry, entities = _setup(sensor_code, coordinator, registry)
    switch = sensor_code.TrovisExtendedDiagnosticsSwitch(coordinator)
    asyncio.run(switch.async_turn_on())
    assert switch.is_on
    assert registry.entries[key].disabled
    assert "extended_diagnostics" not in _by_key(entities)
    asyncio.run(switch.async_turn_off())
    assert not registry.entries
    entry.unload()


def test_missing_software_version_remains_available(sensor_code):
    coordinator = _Coordinator()
    coordinator.extended_diagnostics_enabled = True
    versions = {
        "integration_version": None,
        "library_version": "3.3.5",
        "modbus_connection_version": "4.12.8",
        "tmodbus_version": None,
    }
    entity = sensor_code.TrovisExtendedDiagnosticsSensor(coordinator, versions)
    assert entity.available
    assert entity._attr_native_value == "see_attributes"
    assert entity._attr_extra_state_attributes == versions
    assert entity._attr_extra_state_attributes is not versions


def _version_module() -> ModuleType:
    """Compile the real local metadata helper and its imports without HA."""
    init = SENSOR.with_name("__init__.py")
    tree = ast.parse(init.read_text(encoding="utf-8"))
    functions = {"_installed_version", "read_software_versions"}
    nodes = [
        node
        for node in tree.body
        if (
            isinstance(node, ast.FunctionDef)
            and node.name in functions
            or isinstance(node, ast.Import)
            and any(alias.name == "json" for alias in node.names)
            or isinstance(node, ast.ImportFrom)
            and node.module in {"__future__", "importlib.metadata", "pathlib"}
        )
    ]
    assert {
        node.name for node in nodes if isinstance(node, ast.FunctionDef)
    } == functions
    module = ModuleType("trovis_test_versions")
    module.__file__ = str(init)
    code = ast.Module(body=nodes, type_ignores=[])
    exec(compile(ast.fix_missing_locations(code), str(init), "exec"), module.__dict__)
    return module


COMPONENT = SENSOR.parent
VERSIONS = _version_module()

INSTALLED = {
    "trovis-modbus": "3.3.5",
    "modbus-connection": "4.12.8",
    "tmodbus": "1.1.0",
}


class SoftwareVersionTests(unittest.TestCase):
    def test_reads_current_manifest_and_installed_packages(self):
        manifest = json.loads((COMPONENT / "manifest.json").read_text("utf-8"))
        with patch.object(
            VERSIONS, "version", side_effect=INSTALLED.__getitem__
        ) as read:
            result = VERSIONS.read_software_versions()
        self.assertEqual(read.call_args_list, [call(name) for name in INSTALLED])
        self.assertEqual(
            result,
            {
                "integration_version": manifest["version"],
                "library_version": "3.3.5",
                "modbus_connection_version": "4.12.8",
                "tmodbus_version": "1.1.0",
            },
        )

    def test_developer_distribution_is_not_inferred_from_manifest(self):
        installed = {**INSTALLED, "trovis-modbus": "0.0.0"}
        with patch.object(VERSIONS, "version", side_effect=installed.__getitem__):
            self.assertEqual(
                VERSIONS.read_software_versions()["library_version"], "0.0.0"
            )

    def test_each_missing_distribution_does_not_hide_other_versions(self):
        for distribution, key in (
            ("trovis-modbus", "library_version"),
            ("modbus-connection", "modbus_connection_version"),
            ("tmodbus", "tmodbus_version"),
        ):

            def read_version(name, missing=distribution):
                if name == missing:
                    raise PackageNotFoundError(name)
                return INSTALLED[name]

            with self.subTest(distribution=distribution):
                with patch.object(VERSIONS, "version", side_effect=read_version):
                    result = VERSIONS.read_software_versions()
                self.assertIsNone(result[key])
                self.assertIsNotNone(result["integration_version"])
                self.assertEqual(sum(value is None for value in result.values()), 1)

    def test_missing_or_invalid_manifest_does_not_hide_distributions(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            with (
                patch.object(VERSIONS, "__file__", str(path.with_name("__init__.py"))),
                patch.object(VERSIONS, "version", side_effect=INSTALLED.__getitem__),
            ):
                self.assertIsNone(
                    VERSIONS.read_software_versions()["integration_version"]
                )
                for content in (
                    "invalid json",
                    "[]",
                    "{}",
                    '{"version": 42}',
                    '{"version": ""}',
                ):
                    with self.subTest(content=content):
                        path.write_text(content, encoding="utf-8")
                        self.assertEqual(
                            VERSIONS.read_software_versions(),
                            {
                                "integration_version": None,
                                "library_version": "3.3.5",
                                "modbus_connection_version": "4.12.8",
                                "tmodbus_version": "1.1.0",
                            },
                        )

    def test_all_package_metadata_unavailable(self):
        with patch.object(VERSIONS, "version", side_effect=PackageNotFoundError):
            result = VERSIONS.read_software_versions()
        self.assertIsNotNone(result["integration_version"])
        self.assertIsNone(result["library_version"])
        self.assertIsNone(result["modbus_connection_version"])
        self.assertIsNone(result["tmodbus_version"])

    def test_invalid_package_metadata_independent_of_other_packages(self):
        for value in (None, "", "   "):
            with self.subTest(value=value):
                installed = {**INSTALLED, "tmodbus": value}
                with patch.object(
                    VERSIONS, "version", side_effect=installed.__getitem__
                ):
                    result = VERSIONS.read_software_versions()
                self.assertIsNone(result["tmodbus_version"])
                self.assertEqual(result["library_version"], "3.3.5")
                self.assertEqual(result["modbus_connection_version"], "4.12.8")

    def test_translation_keys_match(self):
        for path, name in (
            ("strings.json", "Extended diagnostics"),
            ("translations/en.json", "Extended diagnostics"),
            ("translations/de.json", "Diagnose (erweitert)"),
        ):
            with self.subTest(language=path):
                data = json.loads((COMPONENT / path).read_text(encoding="utf-8"))
                sensors = data["entity"]["sensor"]
                sensor_name = (
                    "Diagnose - Werte"
                    if path.endswith("/de.json")
                    else f"{name} - values"
                )
                self.assertEqual(sensors["extended_diagnostics"]["name"], sensor_name)
                self.assertEqual(
                    sensors["extended_diagnostics"]["state"],
                    {
                        "see_attributes": "Siehe Attribute"
                        if path.endswith("/de.json")
                        else "See attributes"
                    },
                )
                self.assertEqual(
                    data["entity"]["switch"]["extended_diagnostics"]["name"], name
                )
                self.assertNotIn("diagnostics", sensors)
                self.assertNotIn("integration_version", sensors)
                self.assertNotIn("library_version", sensors)


def test_unassigned_sensor_is_added_after_successful_poll(sensor_code):
    coordinator = _Coordinator()
    reading = SimpleNamespace(
        field="vf2",
        maker_reference=40014,
        label="VF?",
        candidate_sensor_keys=("vf2", "vf3", "vf4"),
        unit="°C",
    )
    coordinator.device.unassigned_sensor_readings = (reading,)
    coordinator.device.unassigned_sensor_value = lambda reading: 31.5
    entry, entities = _setup(sensor_code, coordinator)
    assert "sensor_unassigned_hr40014" not in _by_key(entities)
    coordinator.last_update_success = True
    coordinator.update()
    sensor = _by_key(entities)["sensor_unassigned_hr40014"]
    assert sensor.native_value == 31.5
    assert sensor._attr_native_unit_of_measurement == "°C"
    assert sensor._attr_extra_state_attributes["register"] == 40014
    coordinator.update()
    assert sum(entity.key == sensor.key for entity in entities) == 1
