"""Model-aware Rk4 charging controls without a Home Assistant dependency."""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

COMPONENT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "samson_trovis_557x"
)
PRIMARY = "intermediate_heating_function_enabled"
MIRROR = "intermediate_heating_operation"
FIELDS = {
    "binary_sensor": ["parallel_pump_operation_enabled"],
    "number": ["parallel_pump_abort_time", "parallel_pump_flow_limit"],
    "switch": ["circulation_during_charging"],
}


@dataclass
class Switch:
    field: str
    key: str
    translation_key: str
    component: str = "rk4"


def _platform(name):
    """Load real platform descriptions and selection logic with small doubles."""
    path = COMPONENT / f"{name}.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    tree.body = [
        n
        for n in tree.body
        if (
            isinstance(n, ast.ImportFrom)
            and n.module == "__future__"
            or isinstance(n, ast.Assign)
            and isinstance(n.value, ast.Dict)
            or isinstance(n, ast.AnnAssign)
            and n.target.id in {"_RK4", "_RK4_FIELDS"}
            or isinstance(n, ast.FunctionDef)
            and n.name
            in {
                "_description_supported",
                "_switch_description_supported",
                "_rk4_switch_descriptions",
                "_binary",
                "_number",
            }
        )
    ]
    ns = dict(
        replace=replace,
        _switch=lambda component, field, name, **kw: Switch(
            field, kw["key"], kw["translation_key"]
        ),
        TrovisBinaryDescription=SimpleNamespace,
        TrovisNumberDescription=SimpleNamespace,
        BinarySensorDeviceClass=SimpleNamespace(COLD="cold", RUNNING="running"),
        NumberMode=SimpleNamespace(BOX="box"),
        EntityCategory=SimpleNamespace(CONFIG="config", DIAGNOSTIC="diagnostic"),
        component_supports_datapoint=lambda component, field: field in component,
    )
    helper = ast.parse((COMPONENT / "__init__.py").read_text())
    tree.body.extend(
        n
        for n in helper.body
        if isinstance(n, ast.FunctionDef) and n.name == "dhw_charging_field_supported"
    )
    exec(compile(tree, str(path), "exec"), ns)
    return SimpleNamespace(**ns)


@pytest.mark.parametrize("name", FIELDS)
def test_charging_field_selection(name):
    """Require both individual field support and the library's profile check."""
    platform = _platform(name)
    supported = (
        platform._switch_description_supported
        if name == "switch"
        else platform._description_supported
    )
    for field in FIELDS[name]:
        entries = [desc for desc in platform._RK4 if desc.field == field]
        assert len(entries) == 1
        desc = entries[0]
        assert desc.key == f"rk4_{field}"
        device = SimpleNamespace(rk4={field})
        coordinator = SimpleNamespace(device=device)
        assert not supported(coordinator, desc)
        device.dhw_charging_field_available = lambda f: False
        assert not supported(coordinator, desc)
        device.dhw_charging_field_available = {field}.__contains__
        assert supported(coordinator, desc)
        device.rk4.clear()
        assert not supported(coordinator, desc)
        for lang in ("en", "de"):
            data = json.loads((COMPONENT / f"translations/{lang}.json").read_text())
            label = data["entity"][name][desc.translation_key]["name"]
            assert "{component}" in label
            if name == "binary_sensor":
                assert desc.entity_category == "diagnostic"
                assert desc.device_class is None
                if lang == "de":
                    assert "Pumpenparallellauf (Einstellung)" in label


def test_intermediate_heating_selects_one_address_with_stable_identity():
    """Earlier libraries use the primary field. A changed mapping invalidates it."""
    platform = _platform("switch")
    device = SimpleNamespace(rk4={PRIMARY, MIRROR}, intermediate_heating_available=True)
    coordinator = SimpleNamespace(device=device)

    def selected():
        return [
            d
            for d in platform._rk4_switch_descriptions(coordinator)
            if d.field in (PRIMARY, MIRROR)
            and platform._switch_description_supported(coordinator, d)
        ]

    (primary,) = selected()
    assert primary.field == PRIMARY
    device.intermediate_heating_field = MIRROR
    assert not platform._switch_description_supported(coordinator, primary)
    (fallback,) = selected()
    assert fallback.field == MIRROR
    assert fallback.key == primary.key == f"rk4_{PRIMARY}"
    assert fallback.translation_key == primary.translation_key == PRIMARY
    device.intermediate_heating_field = None
    assert not selected()
    device.intermediate_heating_field = PRIMARY
    device.intermediate_heating_available = False
    assert not selected()


def test_stale_field_blocks_queued_write(monkeypatch):
    """A changed F07 mapping during guard acquisition must prevent bus access."""
    import asyncio
    import sys
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    tree = ast.parse((COMPONENT / "__init__.py").read_text())
    tree.body = [
        n
        for n in tree.body
        if (
            isinstance(n, ast.ImportFrom)
            and n.module == "__future__"
            or isinstance(n, ast.ClassDef)
            and n.name == "TrovisEntity"
            or isinstance(n, ast.FunctionDef)
            and n.name == "dhw_charging_field_supported"
            or isinstance(n, ast.Assign)
            and n.targets[0].id == "_DHW_CHARGING_FIELDS"
        )
    ]

    class Entity:
        available = True

        def __class_getitem__(cls, name):
            return cls

    monkeypatch.setitem(
        sys.modules,
        "trovis_modbus",
        SimpleNamespace(
            TrovisValueValidationError=ValueError,
            TrovisWriteAccessDisabledError=ValueError,
            TrovisWriteAccessError=ValueError,
            TrovisWriteNotImplementedError=ValueError,
            TrovisWriteVerificationError=ValueError,
        ),
    )
    ns = dict(
        CoordinatorEntity=Entity,
        HomeAssistantError=RuntimeError,
        component_supports_datapoint=lambda component, field: hasattr(component, field),
    )
    exec(compile(tree, "<init>", "exec"), ns)
    entity = ns["TrovisEntity"].__new__(ns["TrovisEntity"])
    entity._component = "rk4"
    entity.entity_description = SimpleNamespace(field=PRIMARY)
    device = SimpleNamespace(
        rk4=SimpleNamespace(
            async_write_datapoint=AsyncMock(),
            intermediate_heating_function_enabled=False,
        ),
        intermediate_heating_field=PRIMARY,
        intermediate_heating_available=True,
        writing_enabled=True,
    )

    @asynccontextmanager
    async def guard():
        device.intermediate_heating_field = MIRROR
        yield

    entity.coordinator = SimpleNamespace(
        device=device,
        async_modbus_write_guard=guard,
        access_code=1,
        async_request_refresh=AsyncMock(),
    )
    assert entity.available
    with pytest.raises(RuntimeError):
        asyncio.run(entity._async_write_datapoint(PRIMARY, True))
    assert not entity.available
    device.rk4.async_write_datapoint.assert_not_awaited()
