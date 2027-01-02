"""Queue real datapoint writes behind a pending access change."""

from __future__ import annotations

import ast
import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

COMPONENT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "samson_trovis_557x"
)


@pytest.mark.parametrize("change", ["disable", "unavailable", "unchanged"])
def test_recheck_datapoint_after_waiting_for_poll(monkeypatch, change):
    """The pre-lock grant and availability may expire while the poll owns the bus."""
    tree = ast.parse((COMPONENT / "__init__.py").read_text())
    entity = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TrovisEntity"
    )
    method = next(
        n
        for n in entity.body
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_async_write_datapoint"
    )
    ns = {"HomeAssistantError": RuntimeError}
    exec(compile(ast.Module(body=[method], type_ignores=[]), "<write>", "exec"), ns)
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

    async def run():
        lock = asyncio.Lock()
        queued = asyncio.Event()

        @asynccontextmanager
        async def guard():
            queued.set()
            async with lock:
                yield

        device = SimpleNamespace(writing_enabled=True)
        coordinator = SimpleNamespace(
            device=device,
            async_modbus_write_guard=guard,
            access_code=1,
            async_set_updated_data=lambda data: None,
        )
        write = AsyncMock(return_value=True)
        target = SimpleNamespace(
            coordinator=coordinator,
            _component="rk1",
            available=True,
            _subsystem=SimpleNamespace(async_write_datapoint=write),
        )

        async def pending_change():
            async with lock:
                if change == "disable":
                    device.writing_enabled = False
                if change == "unavailable":
                    target.available = False

        async with lock:
            previous = asyncio.create_task(pending_change())
            request = asyncio.create_task(
                ns["_async_write_datapoint"](target, "field", 17)
            )
            await asyncio.wait_for(queued.wait(), timeout=1)
        await previous
        if change == "unchanged":
            await request
            write.assert_awaited_once_with("field", 17, access_code=1)
        else:
            with pytest.raises(RuntimeError):
                await request
            write.assert_not_awaited()

    asyncio.run(run())
