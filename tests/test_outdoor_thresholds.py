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
    }
    tree.body = [
        node
        for node in tree.body
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            or isinstance(node, (ast.FunctionDef, ast.ClassDef))
            and node.name in keep
            or isinstance(node, ast.Assign)
        )
    ]
    namespace = dict(
        TrovisNumberDescription=SimpleNamespace,
        TrovisHelperNumberDescription=type("Helper", (), {}),
        TrovisEntity=type("Entity", (), {"available": True}),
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
