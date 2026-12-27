"""Standalone regression tests for the per-controller timing options."""

from __future__ import annotations

import ast
import asyncio
import importlib
import json
import sys
import types
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

COMPONENT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "samson_trovis_557x"
)
OPTION_KEYS = {
    "read_weekly_programs",
    "scan_interval",
    "modbus_timeout",
    "modbus_connect_delay",
    "modbus_message_spacing",
}


@pytest.fixture
def timing(monkeypatch):
    """Import the production helper without requiring Home Assistant in CI."""
    package = "test_standalone_trovis_timing"
    module = types.ModuleType(package)
    module.__path__ = [str(COMPONENT)]
    monkeypatch.setitem(sys.modules, package, module)
    try:
        importlib.import_module("trovis_modbus")
    except ModuleNotFoundError as err:
        if err.name != "trovis_modbus":
            raise
        # The repository-level CI does not install the device library.
        library = types.ModuleType("trovis_modbus")
        library.DEFAULT_MODBUS_TIMEOUT = 5.0
        library.DEFAULT_MODBUS_CONNECT_DELAY = 0.0
        library.DEFAULT_MODBUS_MESSAGE_SPACING = 0.2
        monkeypatch.setitem(sys.modules, "trovis_modbus", library)
    return importlib.import_module(f"{package}.timing")


def test_defaults_and_per_controller_overrides(timing):
    """Existing entries keep the defaults; zero is a valid explicit override."""
    assert timing.polling_interval({}) == timedelta(seconds=60)
    assert timing.modbus_timing({}) == {
        "timeout": 5.0,
        "connect_delay": 0.0,
        "message_spacing": 0.2,
    }
    options = {
        "scan_interval": 15,
        "modbus_timeout": 1,
        "modbus_connect_delay": 0.05,
        "modbus_message_spacing": 0,
        "heat_meter_indices": [1],
    }
    assert timing.polling_interval(options) == timedelta(seconds=15)
    assert timing.modbus_timing(options) == {
        "timeout": 1.0,
        "connect_delay": 0.05,
        "message_spacing": 0.0,
    }
    assert timing.modbus_timing({})["message_spacing"] == 0.2
    assert options["heat_meter_indices"] == [1]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("scan_interval", 0),
        ("scan_interval", float("inf")),
        ("modbus_timeout", 0),
        ("modbus_timeout", float("nan")),
        ("modbus_connect_delay", -0.01),
        ("modbus_message_spacing", -0.01),
        ("modbus_message_spacing", float("inf")),
    ],
)
def test_invalid_timing_is_rejected(timing, key, value):
    """Reject invalid durations before passing them to the shared stack."""
    with pytest.raises(ValueError):
        timing.polling_interval({key: value})
        timing.modbus_timing({key: value})


class _OptionsFlow:
    """Minimal flow double; Core owns the real form handling and reload."""

    def async_show_form(self, **kwargs):
        return kwargs

    def async_create_entry(self, **kwargs):
        return kwargs


def test_options_flow_keeps_unrelated_options(timing):
    """Run the actual flow step with lightweight form and entry doubles."""
    tree = ast.parse((COMPONENT / "config_flow.py").read_text())
    flow_class = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "TrovisOptionsFlow"
    )
    code = ast.Module(
        body=ast.parse("from __future__ import annotations").body + [flow_class],
        type_ignores=[],
    )
    namespace = {
        name: getattr(timing, name)
        for name in (
            "DEFAULT_TIMING_OPTIONS",
            "polling_interval",
            "modbus_timing",
            "CONF_SCAN_INTERVAL",
            "CONF_MODBUS_TIMEOUT",
            "CONF_MODBUS_CONNECT_DELAY",
            "CONF_MODBUS_MESSAGE_SPACING",
        )
    }
    namespace.update(
        supports_weekly_programs=lambda fw: fw in (233, 308),
        CONF_READ_WEEKLY_PROGRAMS="read_weekly_programs",
        CONF_FIRMWARE="firmware_reference",
        OptionsFlowWithReload=_OptionsFlow,
        vol=SimpleNamespace(
            Required=lambda key, default: (key, default),
            Schema=lambda schema: schema,
        ),
        NumberSelector=lambda config: config,
        NumberSelectorConfig=dict,
        NumberSelectorMode=SimpleNamespace(BOX="box"),
    )
    exec(compile(code, "<options flow>", "exec"), namespace)
    flow = namespace["TrovisOptionsFlow"]()
    existing = {
        "scan_interval": 25,
        "modbus_message_spacing": 0,
        "excluded_registers": {"manual": "4", "auto": "10"},
        "heat_meter_indices": [1],
        "detected_sensors": ["af1"],
    }
    flow.config_entry = SimpleNamespace(
        options=existing, data={"model": 5573, "firmware_reference": 233}
    )
    form = asyncio.run(flow.async_step_init())
    assert form["step_id"] == "init"
    assert dict(form["data_schema"].keys()) == {
        "scan_interval": 25,
        "modbus_timeout": 5.0,
        "modbus_connect_delay": 0.0,
        "modbus_message_spacing": 0,
        "read_weekly_programs": False,
    }
    assert form["data_schema"].pop(("read_weekly_programs", False)) is bool
    assert all(
        selector["unit_of_measurement"] == "s"
        for selector in form["data_schema"].values()
    )
    flow.config_entry.data.update(model=55781, firmware_reference=308)
    other = asyncio.run(flow.async_step_init())
    assert ("read_weekly_programs", False) in other["data_schema"]
    flow.config_entry.data.update(model=5573, firmware_reference=185)
    legacy = asyncio.run(flow.async_step_init())
    assert legacy["data_schema"] == form["data_schema"]
    flow.config_entry.data["firmware_reference"] = 233
    submitted = {
        "read_weekly_programs": True,
        "scan_interval": 15,
        "modbus_timeout": 1,
        "modbus_connect_delay": 0,
        "modbus_message_spacing": 0,
    }
    result = asyncio.run(flow.async_step_init(submitted))
    assert result["data"] == {**existing, **submitted}
    assert existing["scan_interval"] == 25
    invalid = asyncio.run(flow.async_step_init({**submitted, "modbus_timeout": 0}))
    assert invalid["errors"] == {"base": "invalid_timing"}


def test_timing_wiring_and_form_translations():
    """Cover both discovery paths and the coordinator's scan restore contract."""
    init = (COMPONENT / "__init__.py").read_text()
    flow = (COMPONENT / "config_flow.py").read_text()
    coordinator = (COMPONENT / "coordinator.py").read_text()
    assert "timing = modbus_timing(entry.options)" in init
    assert "async_identify(unit, **timing)" in init
    assert "firmware_reference=identity.firmware,\n            **timing," in init
    assert "interval = polling_interval(entry.options)" in init
    assert "polling_interval=interval" in init
    assert "async_probe(probe_unit)" in flow  # Fresh entry: library defaults.
    assert "async_identify(probe_unit, **timing)" in flow
    assert "                    **timing,\n                )" in flow
    assert "class TrovisOptionsFlow(OptionsFlowWithReload)" in flow
    assert "update_interval=polling_interval" in coordinator
    assert coordinator.count("update_interval = self._polling_interval") == 2

    for filename in ("strings.json", "translations/en.json", "translations/de.json"):
        strings = json.loads((COMPONENT / filename).read_text())
        options = strings["options"]
        assert set(options["step"]["init"]["data"]) == OPTION_KEYS
        assert set(options["step"]["init"]["data_description"]) == OPTION_KEYS
        assert "invalid_timing" in options["error"]


def test_timing_import_preserves_local_developer_override():
    """Do not load the device library before the local developer override."""
    tree = ast.parse((COMPONENT / "__init__.py").read_text())
    # timing.py imports trovis_modbus for its exported timing defaults. It
    # must not be imported by the integration's module-level imports.
    assert not any(
        isinstance(node, ast.ImportFrom) and node.level == 1 and node.module == "timing"
        for node in tree.body
    )
    setup = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    assert any(
        isinstance(node, ast.ImportFrom) and node.level == 1 and node.module == "timing"
        for node in setup.body
    )
