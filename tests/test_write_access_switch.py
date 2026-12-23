"""Exercise the write access switch without a running Home Assistant."""

import ast
import asyncio
import logging
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

_SWITCH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "samson_trovis_557x"
    / "switch.py"
)


class TrovisWriteAccessError(Exception):
    """Stand-in for the library exception."""


def _load_turn_off():
    tree = ast.parse(_SWITCH.read_text(encoding="utf-8"))
    cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "TrovisWriteAccessSwitch"
    )
    method = next(
        node
        for node in cls.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_turn_off"
    )
    namespace = {
        "TrovisWriteAccessError": TrovisWriteAccessError,
        "_LOGGER": logging.getLogger(__name__),
        "logging": logging,
    }
    code = ast.Module(body=[method], type_ignores=[])
    exec(compile(code, str(_SWITCH), "exec"), namespace)
    return namespace[method.name]


@pytest.mark.parametrize("confirmed", [True, False])
def test_turn_off_publishes_local_state_and_warns_only_if_unconfirmed(
    confirmed, caplog
):
    """Keep the service call successful and distinguish an unconfirmed reset."""
    device = SimpleNamespace(writing_enabled=True)

    async def disable():
        device.writing_enabled = False
        if not confirmed:
            raise TrovisWriteAccessError("private diagnostic")

    device.async_disable_writing = AsyncMock(side_effect=disable)
    published = []
    coordinator = SimpleNamespace(
        device=device,
        async_modbus_write_guard=nullcontext,
        async_set_updated_data=lambda data: published.append(data.writing_enabled),
    )
    entity = SimpleNamespace(coordinator=coordinator)
    with caplog.at_level(logging.WARNING):
        asyncio.run(_load_turn_off()(entity))

    device.async_disable_writing.assert_awaited_once()
    assert published == [False]
    if confirmed:
        assert not caplog.records
    else:
        assert len(caplog.records) == 1
        assert "did not confirm resetting TROVIS write access" in caplog.text
        assert "disabling the HA write gate only" in caplog.text
        assert "private diagnostic" not in caplog.text
