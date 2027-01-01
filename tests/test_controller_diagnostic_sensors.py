"""Contract tests for controller sensor categories and identity translations."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "samson_trovis_557x"
TRANSLATIONS = COMPONENT / "translations"


def _load_json(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def _sensor_descriptions() -> dict:
    """Execute the actual description factories with minimal HA doubles."""
    tree = ast.parse((COMPONENT / "sensor.py").read_text(encoding="utf-8"))
    functions = {
        "_number_sensor",
        "_enum_sensor",
        "_operating_mode_code_sensor",
        "_rk_sensor_descriptions",
        "_pumps_and_valves_sensor_descriptions",
        "_heat_meter_sensor_descriptions",
        "_added_override_sensor_descriptions",
    }
    declarations = {"_GLOBAL", "_RK4", "_BUFFER_TANK", "_SOLAR"}
    nodes = [
        node
        for node in tree.body
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            or isinstance(node, ast.FunctionDef)
            and node.name in functions
            or isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id in declarations
        )
    ]

    def description(**kwargs):
        return SimpleNamespace(**{"entity_category": None, **kwargs})

    ns = {
        "TrovisSensorDescription": description,
        "SensorDeviceClass": SimpleNamespace(
            ENUM="enum", ENERGY="energy", POWER="power", DURATION="duration"
        ),
        "SensorStateClass": SimpleNamespace(
            MEASUREMENT="measurement", TOTAL_INCREASING="total_increasing"
        ),
        "EntityCategory": SimpleNamespace(DIAGNOSTIC="diagnostic"),
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "<sensor>", "exec"), ns)
    return ns


def test_controller_identity_and_error_sensor_categories() -> None:
    """Device identity is normal sensor data; actual faults remain diagnostic."""
    descriptions = {d.key: d for d in _sensor_descriptions()["_GLOBAL"]}
    expected = {
        "controller_model_code": "model_code",
        "controller_firmware": "firmware_version",
        "controller_hardware_version": "hardware_version",
        "controller_serial_number": "serial_number",
    }
    for key, field in expected.items():
        assert descriptions[key].field == field
        assert descriptions[key].component == "info"
        assert descriptions[key].entity_category is None
    assert {
        d.key for d in descriptions.values() if d.entity_category == "diagnostic"
    } == {
        "error_count",
        "error_status",
        "special_functions",
    }
    for key in (
        "system_code",
        "station_address",
        "sensor_af1",
        "sensor_fg1",
        "sensor_ae_voltage",
        "system_overall_status",
        "switch_top",
        "max_flow_setpoint",
    ):
        assert descriptions[key].entity_category is None


def test_functional_sensor_categories() -> None:
    """Keep normal heating/actuator/measurement states in the Sensors group."""
    ns = _sensor_descriptions()
    for index in (1, 2, 3):
        prefix = f"rk{index}"
        descriptions = ns["_rk_sensor_descriptions"](index)
        assert {d.key for d in descriptions if d.entity_category == "diagnostic"} == {
            f"{prefix}_operating_mode_code",
            f"{prefix}_curves",
        }
        assert all(
            d.entity_category is None
            for d in ns["_pumps_and_valves_sensor_descriptions"](index)
        )
    assert {d.key for d in ns["_RK4"] if d.entity_category == "diagnostic"} == {
        "rk4_operating_mode_code"
    }
    assert all(d.entity_category is None for d in (*ns["_BUFFER_TANK"], *ns["_SOLAR"]))
    for index in (1, 2, 3):
        descriptions = ns["_heat_meter_sensor_descriptions"](index)
        assert {d.field for d in descriptions if d.entity_category is None} == {
            "energy",
            "volume",
            "power",
            "flow_rate",
        }
        assert all(
            d.entity_category == "diagnostic"
            for d in descriptions
            if d.field not in {"energy", "volume", "power", "flow_rate"}
        )


def test_firmware_override_sensors_remain_secondary() -> None:
    """Do not promote unclassified, opt-in firmware-specific fields."""
    ns = _sensor_descriptions()
    component = SimpleNamespace(
        is_field_readable=lambda _field: True,
        metadata_for=lambda field: SimpleNamespace(
            description=field,
            writable=False,
            value_kind=field,
            number=object() if field == "number" else None,
            enum=object() if field == "enum" else None,
        ),
    )
    device = SimpleNamespace(
        sensors=component,
        added_override_fields={"sensors": {"number", "enum"}},
        control_circuit_indices=(),
        has_rk4=False,
        has_buffer_tank_circuit=False,
        has_solar=False,
        heat_meter_indices=(),
    )
    descriptions = ns["_added_override_sensor_descriptions"](
        SimpleNamespace(device=device)
    )
    assert {d.field for d in descriptions} == {"number", "enum"}
    assert all(
        d.entity_category == "diagnostic" and not d.entity_registry_enabled_default
        for d in descriptions
    )


def test_controller_identity_translations() -> None:
    """Keep requested German names and matching English translations."""
    strings = _load_json(COMPONENT / "strings.json")
    english = _load_json(TRANSLATIONS / "en.json")
    german = _load_json(TRANSLATIONS / "de.json")

    assert strings == english
    assert german["entity"]["sensor"]["controller_model_code"]["name"] == (
        "Regler: Modellcode"
    )
    assert german["entity"]["sensor"]["controller_firmware"]["name"] == (
        "Regler: Firmware"
    )
    assert german["entity"]["sensor"]["controller_hardware_version"]["name"] == (
        "Regler: Hardwareversion"
    )
    assert german["entity"]["sensor"]["controller_serial_number"]["name"] == (
        "Regler: Seriennummer"
    )
