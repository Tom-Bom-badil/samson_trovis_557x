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
            if isinstance(node, ast.ClassDef) and node.name == "TrovisDiagnosticsSensor"
        )
    )
    code = ast.Module(
        body=ast.parse("from __future__ import annotations").body + nodes,
        type_ignores=[],
    )
    namespace = {
        "TrovisEntity": _Entity,
        "SensorEntity": object,
        "EntityCategory": SimpleNamespace(DIAGNOSTIC="diagnostic"),
        "read_software_versions": lambda: {
            "integration_version": "v2027.01.1",
            "library_version": "3.3.5",
            "modbus_connection_version": "4.12.8",
            "tmodbus_version": "1.1.0",
        },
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
    executor_calls = []

    async def executor_job(function):
        executor_calls.append(function)
        return function()

    hass = SimpleNamespace(async_add_executor_job=executor_job)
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
        "scan",
        "diagnostics",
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
    assert len(entities) == 5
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
        "scan",
        "diagnostics",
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
        "scan",
        "diagnostics",
    }
    coordinator.device.available_sensor_keys.add("fg1")
    coordinator.update()
    assert set(_by_key(entities)) == {
        "sensor_af1",
        "sensor_fg1",
        "scan",
        "diagnostics",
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
        "scan",
        "diagnostics",
    }
    entry.unload()
    assert not coordinator.listeners
    assert coordinator.removals == 1
    listener()
    assert set(_by_key(entities)) == {
        "sensor_af1",
        "scan",
        "diagnostics",
    }


@pytest.mark.parametrize("field", ["fg1", "fg2", "fg3"])
def test_each_detected_fg_can_be_initialized_after_recovery(sensor_code, field):
    coordinator = _Coordinator()
    coordinator.device.detected_sensors = {"af1", field}
    coordinator.device.available_sensor_keys = {"af1", field}
    entry, entities = _setup(sensor_code, coordinator)
    assert set(_by_key(entities)) == {
        "sensor_af1",
        "scan",
        "diagnostics",
    }
    coordinator.device.units[field] = "Ω"
    coordinator.device.values[field] = 1000
    coordinator.last_update_success = True
    coordinator.update()
    fg = _by_key(entities)[f"sensor_{field}"]
    assert fg._attr_native_unit_of_measurement == "Ω"
    assert fg.available
    assert fg.native_value == 1000
    assert len(entities) == 4
    assert not coordinator.listeners
    entry.unload()


def test_diagnostics_do_not_depend_on_polling(sensor_code):
    coordinator = _Coordinator()
    entry, entities = _setup(sensor_code, coordinator)
    by_key = _by_key(entities)
    diagnostics = by_key["diagnostics"]
    assert "integration_version" not in by_key
    assert "library_version" not in by_key
    assert diagnostics._attr_native_value == "v2027.01.1"
    assert diagnostics._attr_extra_state_attributes == {
        "integration_version": "v2027.01.1",
        "library_version": "3.3.5",
        "modbus_connection_version": "4.12.8",
        "tmodbus_version": "1.1.0",
    }
    assert diagnostics.available
    assert diagnostics._attr_entity_registry_enabled_default
    assert diagnostics._attr_entity_category == "diagnostic"
    assert not hasattr(diagnostics, "_attr_native_unit_of_measurement")
    assert not hasattr(diagnostics, "_attr_state_class")
    coordinator.last_update_success = True
    coordinator.update()
    assert diagnostics.available
    coordinator.last_update_success = False
    coordinator.update()
    assert diagnostics.available
    entry.unload()


def test_missing_software_version_remains_available(sensor_code):
    coordinator = _Coordinator()
    versions = {
        "integration_version": None,
        "library_version": "3.3.5",
        "modbus_connection_version": "4.12.8",
        "tmodbus_version": None,
    }
    entity = sensor_code.TrovisDiagnosticsSensor(coordinator, versions)
    assert entity.available
    assert entity._attr_native_value is None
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
            ("strings.json", "Diagnostics"),
            ("translations/en.json", "Diagnostics"),
            ("translations/de.json", "Diagnose"),
        ):
            with self.subTest(language=path):
                data = json.loads((COMPONENT / path).read_text(encoding="utf-8"))
                sensors = data["entity"]["sensor"]
                self.assertEqual(sensors["diagnostics"]["name"], name)
                self.assertNotIn("integration_version", sensors)
                self.assertNotIn("library_version", sensors)
