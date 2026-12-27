"""Contract tests for the model-dependent common manual-mode binary sensor."""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

COMPONENT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "samson_trovis_557x"
)


def _platform_namespace() -> dict:
    """Load the real selection functions without importing Home Assistant."""
    source = ast.parse((COMPONENT / "binary_sensor.py").read_text(encoding="utf-8"))
    functions = {
        "_binary",
        "_description_supported",
        "_added_override_binary_descriptions",
        "async_setup_entry",
    }
    declarations = {"_CONTROLLER", "_CIRCUIT_STATES", "_RK4"}
    nodes = [
        node
        for node in source.body
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in functions
            or isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id in declarations
        )
    ]
    namespace = {
        "TrovisBinaryDescription": SimpleNamespace,
        "BinarySensorDeviceClass": SimpleNamespace(
            PROBLEM="problem", COLD="cold", HEAT="heat", RUNNING="running"
        ),
        "EntityCategory": SimpleNamespace(DIAGNOSTIC="diagnostic"),
        "_ROOM_HEATING_ONLY_BINARY_FIELDS": frozenset(),
        "_PUMPS_AND_VALVES_RK4": (),
        "_SOLAR": (),
        "_PUMPS_AND_VALVES_SOLAR": (),
        "_pumps_and_valves_rk_binary_descriptions": lambda _index: (),
        "rk1_to_rk3_indices": lambda coordinator: (
            coordinator.device.control_circuit_indices
        ),
        "component_supports_datapoint": lambda component, field: (
            component.is_field_readable(field)
        ),
        "dhw_charging_field_supported": lambda *_: False,
        "TrovisBinarySensor": lambda _coordinator, description: description,
    }
    exec(
        compile(ast.Module(body=nodes, type_ignores=[]), "<binary_sensor>", "exec"),
        namespace,
    )
    return namespace


@pytest.mark.parametrize("common_manual_mode", (True, False))
def test_manual_mode_binary_sensor_selection(common_manual_mode: bool) -> None:
    namespace = _platform_namespace()
    metadata = SimpleNamespace(
        value_kind="boolean",
        boolean=SimpleNamespace(inverted=False),
        writable=False,
        description="Status Handbetrieb",
    )
    controller = SimpleNamespace(
        is_field_readable=lambda field: (
            common_manual_mode if field == "manual_active" else True
        ),
        metadata_for=lambda _field: metadata,
    )
    circuit = SimpleNamespace(
        is_field_readable=lambda field: (
            not common_manual_mode if field == "manual_active" else True
        )
    )
    device = SimpleNamespace(
        controller=controller,
        rk1=circuit,
        rk2=circuit,
        rk4=circuit,
        control_circuit_indices=(1, 2),
        room_heating_circuit_indices=(1, 2),
        has_rk4=True,
        has_solar=False,
        has_buffer_tank_circuit=False,
        heat_meter_indices=(),
        added_override_fields=(
            {"controller": {"manual_active"}} if common_manual_mode else {}
        ),
    )
    entry = SimpleNamespace(runtime_data=SimpleNamespace(device=device))
    entities = []
    asyncio.run(namespace["async_setup_entry"](None, entry, entities.extend))
    manual_entities = [
        description for description in entities if description.field == "manual_active"
    ]

    if common_manual_mode:
        # Explicit description wins over the disabled dynamic override entry.
        assert len(manual_entities) == 1
        description = manual_entities[0]
        assert description.key == "controller_manual_active"
        assert description.translation_key == "controller_manual_active"
        assert description.entity_registry_enabled_default is True
    else:
        assert {description.key for description in manual_entities} == {
            "rk1_mode_manual",
            "rk2_mode_manual",
            "rk4_manual_active",
        }


def test_manual_mode_translation() -> None:
    for path, name in (
        ("strings.json", "Manual mode active"),
        ("translations/en.json", "Manual mode active"),
        ("translations/de.json", "Handbetrieb aktiv"),
    ):
        data = json.loads((COMPONENT / path).read_text(encoding="utf-8"))
        assert (
            data["entity"]["binary_sensor"]["controller_manual_active"]["name"] == name
        )
