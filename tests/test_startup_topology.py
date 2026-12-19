"""Exercise the startup topology gate without requiring HA Core in CI."""

from __future__ import annotations

import ast
import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

_COMPONENT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "samson_trovis_557x"
)


class ConfigEntryNotReady(Exception):
    """Minimal equivalent of the HA setup retry exception."""


class ModbusError(Exception):
    """Minimal equivalent of a Modbus read failure."""


def _load_gate():
    tree = ast.parse((_COMPONENT / "__init__.py").read_text(encoding="utf-8"))
    gate = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_async_ensure_configuration_topology"
    )
    namespace = {
        "Trovis557x": object,
        "ConfigEntryNotReady": ConfigEntryNotReady,
        "ModbusError": ModbusError,
        "_LOGGER": logging.getLogger(__name__),
    }
    exec(
        compile(ast.Module(body=[gate], type_ignores=[]), "<topology-gate>", "exec"),
        namespace,
    )
    return namespace[gate.name]


def test_known_topology_does_not_repeat_read():
    device = SimpleNamespace(
        configuration_topology=object(),
        async_read_system_code=AsyncMock(),
    )
    asyncio.run(_load_gate()(device))
    device.async_read_system_code.assert_not_awaited()


def test_missing_topology_recovers_before_setup():
    device = SimpleNamespace(configuration_topology=None, model=5576)

    async def read():
        device.configuration_topology = object()
        return 2.1

    device.async_read_system_code = AsyncMock(side_effect=read)
    asyncio.run(_load_gate()(device))
    device.async_read_system_code.assert_awaited_once()


@pytest.mark.parametrize(
    "error", [ModbusError("timeout"), OSError("link"), ValueError("excluded")]
)
def test_unreadable_mandatory_topology_retries_setup(error):
    device = SimpleNamespace(
        configuration_topology=None,
        async_read_system_code=AsyncMock(side_effect=error),
    )
    with pytest.raises(ConfigEntryNotReady, match="HR40002"):
        asyncio.run(_load_gate()(device))


def test_unrecognized_system_code_never_enables_fallback():
    device = SimpleNamespace(
        configuration_topology=None,
        async_read_system_code=AsyncMock(return_value=99.9),
    )
    with pytest.raises(ConfigEntryNotReady, match="99.9"):
        asyncio.run(_load_gate()(device))


def test_topology_gate_precedes_registry_and_platform_setup():
    tree = ast.parse((_COMPONENT / "__init__.py").read_text(encoding="utf-8"))
    setup = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    calls = {
        ast.unparse(node.func): node.lineno
        for node in ast.walk(setup)
        if isinstance(node, ast.Call)
    }
    assert (
        calls["coordinator.async_refresh"]
        < calls["_async_ensure_configuration_topology"]
    )
    assert (
        calls["_async_ensure_configuration_topology"]
        < calls["dr.async_get(hass).async_get_or_create"]
        < calls["hass.config_entries.async_forward_entry_setups"]
    )
