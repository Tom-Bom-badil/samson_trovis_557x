"""Exercise the FG setup and entity methods without a running HA instance."""

from __future__ import annotations

import ast
import asyncio
from enum import IntEnum
from pathlib import Path
from types import SimpleNamespace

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
        self.weekly_programs = SimpleNamespace(enabled=False)
        self.last_update_success = False
        self.scan_active = False
        self.listeners = []
        self.removals = 0

    def async_add_listener(self, listener):
        self.listeners.append(listener)

        def remove():
            self.listeners.remove(listener)
            self.removals += 1

        return remove

    def update(self):
        for listener in tuple(self.listeners):
            listener()


class _Entry:
    def __init__(self, coordinator):
        self.runtime_data = coordinator
        self.state = "loaded"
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

    @property
    def available(self):
        return self.coordinator.last_update_success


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
        "_setup_weekly_sensors",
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
    code = ast.Module(
        body=ast.parse("from __future__ import annotations").body + nodes,
        type_ignores=[],
    )
    namespace = {
        "TrovisEntity": _Entity,
        "SensorEntity": object,
        "SensorStateClass": SimpleNamespace(MEASUREMENT="measurement"),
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
        "TrovisModbusAddressScanSensor": lambda coordinator: SimpleNamespace(
            key="scan"
        ),
    }
    exec(compile(ast.fix_missing_locations(code), str(SENSOR), "exec"), namespace)
    return SimpleNamespace(**namespace)


def _setup(sensor_code, coordinator):
    entry = _Entry(coordinator)
    entities = []
    asyncio.run(sensor_code.async_setup_entry(None, entry, entities.extend))
    return entry, entities


def _by_key(entities):
    return {entity.key: entity for entity in entities}


def test_failed_first_refresh_defers_only_detected_remote_inputs(sensor_code):
    coordinator = _Coordinator()
    entry, entities = _setup(sensor_code, coordinator)
    assert set(_by_key(entities)) == {"sensor_af1", "scan"}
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
    assert len(entities) == 4
    entry.unload()
    assert coordinator.removals == 1


def test_successful_start_preserves_normal_initialization(sensor_code):
    coordinator = _Coordinator()
    coordinator.last_update_success = True
    coordinator.device.units.update(fg1="Ω", fg2="K")
    entry, entities = _setup(sensor_code, coordinator)
    assert set(_by_key(entities)) == {"sensor_af1", "sensor_fg1", "sensor_fg2", "scan"}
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
    assert set(_by_key(entities)) == {"sensor_af1", "scan"}
    coordinator.device.available_sensor_keys.add("fg1")
    coordinator.update()
    assert set(_by_key(entities)) == {"sensor_af1", "sensor_fg1", "scan"}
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
    assert set(_by_key(entities)) == {"sensor_af1", "scan"}
    entry.unload()
    assert not coordinator.listeners
    assert coordinator.removals == 1
    listener()
    assert set(_by_key(entities)) == {"sensor_af1", "scan"}


@pytest.mark.parametrize("field", ["fg1", "fg2", "fg3"])
def test_each_detected_fg_can_be_initialized_after_recovery(sensor_code, field):
    coordinator = _Coordinator()
    coordinator.device.detected_sensors = {"af1", field}
    coordinator.device.available_sensor_keys = {"af1", field}
    entry, entities = _setup(sensor_code, coordinator)
    assert set(_by_key(entities)) == {"sensor_af1", "scan"}
    coordinator.device.units[field] = "Ω"
    coordinator.device.values[field] = 1000
    coordinator.last_update_success = True
    coordinator.update()
    fg = _by_key(entities)[f"sensor_{field}"]
    assert fg._attr_native_unit_of_measurement == "Ω"
    assert fg.available
    assert fg.native_value == 1000
    assert len(entities) == 3
    assert not coordinator.listeners
    entry.unload()
