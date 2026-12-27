"""Contract tests for the optional Rk1 outdoor temperature settings."""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

COMPONENT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "samson_trovis_557x"
)
FIELDS = ("outdoor_cutoff_day", "outdoor_cutoff_night", "outdoor_activation_day")


@pytest.fixture
def platform():
    """Use the platform's descriptions and entity with lightweight HA doubles."""
    path = COMPONENT / "number.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    keep = {
        "_number",
        "_rk_number_descriptions",
        "_description_supported",
        "TrovisNumber",
        "async_setup_entry",
    }
    tree.body = [
        node
        for node in tree.body
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name in keep
            or isinstance(node, ast.Assign)
        )
    ]
    metadata = SimpleNamespace(
        writable=True, number=SimpleNamespace(min_value=-20, max_value=5, step=0.1)
    )

    class Entity:
        available = True

        def __init__(self, coordinator, *args, **kwargs):
            self.coordinator = coordinator
            self._subsystem = coordinator.device.rk1

    namespace = dict(
        metadata=metadata,
        callback=lambda fn: fn,
        require_number_metadata=lambda component, field: metadata.number,
        require_datapoint_metadata=lambda component, field: metadata,
        TrovisNumberDescription=SimpleNamespace,
        TrovisHelperNumberDescription=type("Helper", (), {}),
        TrovisEntity=Entity,
        NumberEntity=object,
        DOMAIN="samson_trovis_557x",
        HomeAssistantError=lambda **kw: RuntimeError(kw["translation_key"]),
        EntityCategory=SimpleNamespace(CONFIG="config"),
        NumberMode=SimpleNamespace(BOX="box"),
        component_supports_datapoint=lambda component, field: field in component,
    )
    exec(compile(tree, str(path), "exec"), namespace)
    return SimpleNamespace(**namespace)


def test_only_declared_rk1_thresholds_are_offered(platform):
    """Keep stable keys and respect older libraries and individual exclusions."""
    descriptions = {
        d.field: d for d in platform._rk_number_descriptions(1) if d.field in FIELDS
    }
    assert set(descriptions) == set(FIELDS)
    assert not any(
        d.field in FIELDS
        for index in (2, 3)
        for d in platform._rk_number_descriptions(index)
    )
    device = SimpleNamespace(rk1=set(FIELDS))
    coordinator = SimpleNamespace(device=device)
    for field, desc in descriptions.items():
        assert (desc.key, desc.translation_key, desc.mode) == (
            f"rk1_{field}",
            field,
            "box",
        )
        assert not platform._description_supported(coordinator, desc)
    device.has_rk1_outdoor_cutoffs = True
    device.rk1.remove("outdoor_cutoff_night")
    assert {
        field
        for field, desc in descriptions.items()
        if platform._description_supported(coordinator, desc)
    } == {"outdoor_cutoff_day", "outdoor_activation_day"}


@pytest.mark.parametrize(
    ("field", "reported", "invalid", "target"),
    [
        ("outdoor_cutoff_day", 16.2, (16.1, 16.5), 17),
        ("outdoor_cutoff_night", 10.3, (10.1, 10.5), 11),
        ("outdoor_activation_day", -15.2, (-15.1, -15.5), -16),
    ],
)
def test_whole_degree_threshold_preserves_read_and_service_precision(
    platform, field, reported, invalid, target
):
    """Show whole-degree controls while keeping fractional reports and requests."""
    desc = next(d for d in platform._rk_number_descriptions(1) if d.field == field)
    desc.native_unit_of_measurement = "°C"
    desc.device_class = "temperature"
    platform.metadata.number = SimpleNamespace(min_value=-20, max_value=50, step=1)
    device = SimpleNamespace(rk1={field}, has_rk1_outdoor_cutoffs=True)
    entity = platform.TrovisNumber(SimpleNamespace(device=device), desc)
    entity._subsystem = SimpleNamespace(**{field: reported})
    assert entity._attr_native_step == 1
    assert entity.native_value == reported

    # Only the library validates the step. Never round -15.1 to a valid write.
    for requested in invalid:
        entity._async_write_datapoint = AsyncMock(
            side_effect=RuntimeError("invalid step")
        )
        with pytest.raises(RuntimeError, match="invalid step"):
            asyncio.run(entity.async_set_native_value(requested))
        entity._async_write_datapoint.assert_awaited_once_with(field, requested)
        assert entity.native_value == reported

    entity._async_write_datapoint = AsyncMock()
    asyncio.run(entity.async_set_native_value(target))
    entity._async_write_datapoint.assert_awaited_once_with(field, target)


def test_threshold_appearing_after_mode_change_is_added_once(platform):
    """A later F28 update can make the activation register available."""
    added = []
    listeners = []
    cleanup = []
    fields = set(FIELDS[:2])

    def listen(callback):
        listeners.append(callback)
        return lambda: listeners.remove(callback)

    device = SimpleNamespace(
        rk1=set(FIELDS),
        has_rk4=False,
        has_buffer_tank_charging_parameters=False,
        has_solar=False,
        outdoor_threshold_field_available=fields.__contains__,
    )
    coordinator = SimpleNamespace(device=device, async_add_listener=listen)
    entry = SimpleNamespace(runtime_data=coordinator, async_on_unload=cleanup.append)
    scope = platform.async_setup_entry.__globals__
    scope.update(
        _CONTROLLER=(),
        _HELPERS=(),
        rk1_to_rk3_indices=lambda _: [1],
        _control_parameter_number_descriptions=lambda _: (),
        TrovisNumber=lambda c, d: d.field,
    )
    asyncio.run(platform.async_setup_entry(None, entry, added.extend))
    assert added == list(FIELDS[:2])
    coordinator._scan_unloading = True
    fields.add(FIELDS[2])
    for notify in list(listeners):
        notify()
    assert added == list(FIELDS[:2])
    coordinator._scan_unloading = False
    for _ in range(2):
        for notify in list(listeners):
            notify()
    assert added == list(FIELDS)
    for unsubscribe in cleanup:
        unsubscribe()
    assert not listeners


def test_threshold_requires_writable_numeric_limits(platform):
    """A readable datapoint can be read-only or lack usable number limits."""
    desc = next(d for d in platform._rk_number_descriptions(1) if d.field == FIELDS[2])
    device = SimpleNamespace(
        rk1=set(FIELDS), outdoor_threshold_field_available=set(FIELDS).__contains__
    )
    coordinator = SimpleNamespace(device=device)
    supported = platform._description_supported
    assert supported(coordinator, desc)
    metadata = platform.metadata
    metadata.writable = False
    assert not supported(coordinator, desc)
    metadata.writable = True
    for attr in ("min_value", "max_value", "step"):
        value = getattr(metadata.number, attr)
        setattr(metadata.number, attr, None)
        assert not supported(coordinator, desc)
        setattr(metadata.number, attr, value)
    metadata.number = None
    assert not supported(coordinator, desc)


def test_unavailable_threshold_blocks_writes_and_recovers(platform):
    """Check current support and actual readback on every edit."""
    field = "outdoor_activation_day"
    entity = platform.TrovisNumber.__new__(platform.TrovisNumber)
    entity.entity_description = next(
        d for d in platform._rk_number_descriptions(1) if d.field == field
    )
    device = SimpleNamespace(rk1={field}, has_rk1_outdoor_cutoffs=False)
    entity.coordinator = SimpleNamespace(device=device)
    entity._subsystem = SimpleNamespace(outdoor_activation_day=-5.0)
    entity._async_write_datapoint = AsyncMock()

    def blocked():
        assert not entity.available
        with pytest.raises(RuntimeError, match="outdoor_threshold_unavailable"):
            asyncio.run(entity.async_set_native_value(-8.5))
        entity._async_write_datapoint.assert_not_awaited()

    blocked()
    device.has_rk1_outdoor_cutoffs = True
    device.rk1.clear()
    blocked()
    device.rk1.add(field)
    entity._subsystem.outdoor_activation_day = None
    blocked()
    entity._subsystem.outdoor_activation_day = 0.0
    # A mode change can repurpose only HR41038 despite a valid Rk1 profile.
    device.outdoor_threshold_field_available = {FIELDS[0], FIELDS[1]}.__contains__
    blocked()
    device.outdoor_threshold_field_available = {field}.__contains__
    assert entity.available
    asyncio.run(entity.async_set_native_value(-8.5))
    entity._async_write_datapoint.assert_awaited_once_with(field, -8.5)


@pytest.mark.parametrize("language", ["en", "de"])
def test_threshold_translations(language):
    """Each translated number label includes the circuit placeholder."""
    path = COMPONENT / "translations" / f"{language}.json"
    strings = json.loads(path.read_text(encoding="utf-8"))
    for field in FIELDS:
        assert "{component}" in strings["entity"]["number"][field]["name"]
    assert strings["exceptions"]["outdoor_threshold_unavailable"]["message"]
