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
PARALLEL = "parallel_pump_operation_enabled"
FIELDS = {
    "number": ["parallel_pump_abort_time", "parallel_pump_flow_limit"],
    "switch": [PARALLEL, "circulation_during_charging"],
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
            or isinstance(n, (ast.FunctionDef, ast.ClassDef))
            and n.name
            in {
                "TrovisNumber",
                "_description_supported",
                "_switch_description_supported",
                "_rk4_switch_descriptions",
                "_number",
            }
        )
    ]
    metadata = SimpleNamespace(
        writable=True,
        number=SimpleNamespace(min_value=0, max_value=10, step=1)
        if name == "number"
        else None,
        boolean=True if name == "switch" else None,
    )

    class Entity:
        def __init__(self, coordinator, *args, **kwargs):
            self.coordinator = coordinator
            self._subsystem = coordinator.device.rk4

    ns = dict(
        metadata=metadata,
        require_number_metadata=lambda component, field: metadata.number,
        TrovisHelperNumberDescription=type("Helper", (), {}),
        TrovisEntity=Entity,
        NumberEntity=object,
        require_datapoint_metadata=lambda component, field: metadata,
        replace=replace,
        _switch=lambda component, field, name, **kw: Switch(
            field, kw["key"], kw["translation_key"]
        ),
        TrovisNumberDescription=SimpleNamespace,
        NumberMode=SimpleNamespace(BOX="box"),
        EntityCategory=SimpleNamespace(CONFIG="config"),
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
        platform.metadata.writable = False
        assert not supported(coordinator, desc)
        platform.metadata.writable = True
        if name == "number":
            for attr in ("min_value", "max_value", "step"):
                value = getattr(platform.metadata.number, attr)
                setattr(platform.metadata.number, attr, None)
                assert not supported(coordinator, desc)
                setattr(platform.metadata.number, attr, value)
        else:
            platform.metadata.boolean = None
            assert not supported(coordinator, desc)
            platform.metadata.boolean = True
        device.rk4.clear()
        assert not supported(coordinator, desc)
        for lang in ("en", "de"):
            data = json.loads((COMPONENT / f"translations/{lang}.json").read_text())
            label = data["entity"][name][desc.translation_key]["name"]
            assert "{component}" in label
            if field == PARALLEL:
                assert ("Einstellung" if lang == "de" else "setting") in label
                assert field not in data["entity"]["binary_sensor"]


def test_whole_degree_flow_limit_preserves_read_and_service_precision():
    """Pass fractional requests unchanged to the library for validation."""
    import asyncio
    from unittest.mock import AsyncMock

    platform = _platform("number")
    field = "parallel_pump_flow_limit"
    desc = next(d for d in platform._RK4 if d.field == field)
    desc.native_unit_of_measurement = "°C"
    desc.device_class = "temperature"
    platform.metadata.number = SimpleNamespace(min_value=20, max_value=90, step=1)
    device = SimpleNamespace(rk4=SimpleNamespace(parallel_pump_flow_limit=40.1))
    entity = platform.TrovisNumber(SimpleNamespace(device=device), desc)
    assert entity._attr_native_step == 1
    assert entity.native_value == 40.1

    for requested in (40.1, 40.5):
        entity._async_write_datapoint = AsyncMock(
            side_effect=RuntimeError("invalid step")
        )
        with pytest.raises(RuntimeError, match="invalid step"):
            asyncio.run(entity.async_set_native_value(requested))
        entity._async_write_datapoint.assert_awaited_once_with(field, requested)
        assert entity.native_value == 40.1

    entity._async_write_datapoint = AsyncMock()
    asyncio.run(entity.async_set_native_value(41))
    entity._async_write_datapoint.assert_awaited_once_with(field, 41)


def test_parallel_pump_setting_is_only_a_switch():
    """The setting must never be shown as actual pump activity."""
    source = (COMPONENT / "binary_sensor.py").read_text(encoding="utf-8")
    assert PARALLEL not in source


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
    device.intermediate_heating_available = False  # CL407 unavailable to legacy clients
    device.intermediate_heating_field = MIRROR
    assert not platform._switch_description_supported(coordinator, primary)
    (fallback,) = selected()
    assert fallback.field == MIRROR
    assert fallback.key == primary.key == f"rk4_{PRIMARY}"
    assert fallback.translation_key == primary.translation_key == PRIMARY
    device.intermediate_heating_field = None
    assert not selected()
    device.intermediate_heating_available = True
    assert not selected()  # An explicit None must never fall back to CL407.
    device.intermediate_heating_field = PRIMARY
    assert selected() == [primary]
    del device.intermediate_heating_field
    device.intermediate_heating_available = False
    assert not selected()


@pytest.mark.parametrize(
    "field", [PRIMARY, MIRROR, *FIELDS["switch"], *FIELDS["number"]]
)
def test_stale_field_blocks_queued_write(monkeypatch, field):
    """Recheck both F07 paths, F06 settings and F11 after waiting for the bus."""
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
    numeric = field in FIELDS["number"]
    ns = dict(
        require_datapoint_metadata=lambda *_: SimpleNamespace(
            writable=True,
            boolean=None if numeric else True,
            number=SimpleNamespace(min_value=0, max_value=10, step=1)
            if numeric
            else None,
        ),
        CoordinatorEntity=Entity,
        HomeAssistantError=RuntimeError,
        component_supports_datapoint=lambda component, field: hasattr(component, field),
    )
    exec(compile(tree, "<init>", "exec"), ns)
    entity = ns["TrovisEntity"].__new__(ns["TrovisEntity"])
    entity._component = "rk4"
    entity.entity_description = SimpleNamespace(field=field)
    device = SimpleNamespace(
        rk4=SimpleNamespace(
            async_write_datapoint=AsyncMock(),
            **{field: 1 if numeric else False},
        ),
        dhw_charging_field_available={field}.__contains__,
        intermediate_heating_field=MIRROR if field == MIRROR else PRIMARY,
        intermediate_heating_available=True,
        writing_enabled=True,
    )

    @asynccontextmanager
    async def guard():
        device.intermediate_heating_field = PRIMARY if field == MIRROR else MIRROR
        device.dhw_charging_field_available = lambda f: False
        yield

    entity.coordinator = SimpleNamespace(
        device=device,
        async_modbus_write_guard=guard,
        access_code=1,
        async_request_refresh=AsyncMock(),
    )
    assert entity.available
    with pytest.raises(RuntimeError):
        asyncio.run(entity._async_write_datapoint(field, 3 if numeric else True))
    assert not entity.available
    device.rk4.async_write_datapoint.assert_not_awaited()
