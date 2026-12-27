"""Exercise the actual HA transport stack with no sockets."""

import asyncio
import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

COMPONENT = Path(__file__).parents[1] / "custom_components" / "samson_trovis_557x"


@pytest.fixture
def transport():
    spec = importlib.util.spec_from_file_location(
        "weekly_transport", COMPONENT / "weekly_transport.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_busy_does_not_replay_or_reconfigure_the_shared_transport(transport):
    backend = pytest.importorskip("modbus_connection.tmodbus")
    from tmodbus.exceptions import ServerDeviceBusyError

    async def run():
        connection = backend.ModbusConnection(backend.ModbusTcpParams(host="unused"))
        connection._client = await connection._create_client()
        connection.connect = AsyncMock()
        unit = connection.for_unit(1)
        shared = unit._client.transport
        strategy = shared.response_retry_strategy
        send = shared.base_transport.send_and_receive = AsyncMock(
            side_effect=[ServerDeviceBusyError(16), 6]
        )
        writer = transport.weekly_writer(unit)
        with pytest.raises(backend.ModbusExceptionError) as err:
            await writer(lambda: None)(2999, [1] * 6)
        assert err.value.exception_code == 6
        send.assert_awaited_once()
        assert send.await_args.args[1].encode_request().hex() == (
            "100bb700060c000100010001000100010001"
        )
        assert shared.response_retry_strategy is strategy
        assert unit._client.transport is shared

    asyncio.run(run())


def test_unknown_backend_disables_only_the_writer(transport):
    assert transport.weekly_writer(object()) is None


def test_unknown_dependency_version_is_not_used(transport, monkeypatch):
    backend = pytest.importorskip("modbus_connection.tmodbus")
    connection = backend.ModbusConnection(backend.ModbusTcpParams(host="unused"))
    monkeypatch.setattr("importlib.metadata.version", lambda _: "999.0")
    assert transport.weekly_writer(connection.for_unit(1)) is None


def test_recheck_on_reconnect_and_at_dispatch(transport):
    backend = pytest.importorskip("modbus_connection.tmodbus")

    async def run():
        connection = backend.ModbusConnection(backend.ModbusTcpParams(host="unused"))
        connection._client = await connection._create_client()
        connection.connect = AsyncMock()
        unit = connection.for_unit(1)
        shared = unit._client.transport
        send = shared.base_transport.send_and_receive = AsyncMock(return_value=6)
        writer = transport.weekly_writer(unit)
        allowed = True

        def check_ready():
            if not allowed:
                raise RuntimeError("unloading")

        write = writer(check_ready)
        async with shared._communication_lock:
            task = asyncio.create_task(write(2999, [1] * 6))
            await asyncio.sleep(0)
            assert not task.done()
            allowed = False
        with pytest.raises(RuntimeError, match="unloading"):
            await task
        send.assert_not_awaited()

        allowed = True
        shared.auto_reconnect = True
        with pytest.raises(backend.ModbusError):
            await write(2999, [1] * 6)
        send.assert_not_awaited()

    asyncio.run(run())
