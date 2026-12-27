"""One-attempt FC16 writes without changing HA's shared Modbus client."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from copy import copy
from typing import Any

type WriteOnce = Callable[[int, list[int]], Awaitable[None]]
type WeeklyWriter = Callable[[Callable[[], None]], WriteOnce]


def weekly_writer(unit: Any) -> WeeklyWriter | None:
    """Resolve the supported Core backend in an executor, keeping reads independent."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        # ModbusUnit has no per-request retry policy. Keep the private backend
        # boundary here until it provides one. Never fall back to a retrying unit.
        if (version("modbus-connection"), version("tmodbus")) != ("4.12.8", "1.1.0"):
            return None
        from modbus_connection import ModbusError
        from modbus_connection.tmodbus import ModbusConnection, TmodbusUnit
        from tenacity import AsyncRetrying, retry_never
        from tmodbus.client.async_client import AsyncModbusClient
        from tmodbus.transport.async_smart import AsyncSmartTransport
    except (ImportError, PackageNotFoundError):
        return None

    if type(unit) is not TmodbusUnit or type(unit._conn) is not ModbusConnection:
        return None

    def validate(client: Any) -> None:
        # Core owns pacing. A separate transport view is safe only when the
        # smart transport itself needs no inter-request clock or reconnect state.
        if (
            type(client) is not AsyncModbusClient
            or type(client.transport) is not AsyncSmartTransport
            or not isinstance(client.transport._communication_lock, asyncio.Lock)
            or client.transport.auto_reconnect
            or client.transport.wait_between_requests != 0
        ):
            raise ModbusError("Unsupported weekly program write transport")

    def bind(check_ready: Callable[[], None]) -> WriteOnce:
        validate(unit._client)  # Before refreshing controller write access.

        class OneAttemptUnit(TmodbusUnit):
            @property
            def _client(self) -> Any:
                # The inherited write keeps connect, pacing and exception mapping.
                # Revalidate inside the pacer, in case the connection changed.
                shared = super()._client
                validate(shared)
                client = shared.for_unit_id(self._unit_id)
                # The copy shares the socket and communication lock, but owns
                # its retry policy. Check permission once that lock is held.
                client.transport = copy(shared.transport)
                client.transport.response_retry_strategy = AsyncRetrying(
                    retry=retry_never, before=lambda _: check_ready(), reraise=True
                )
                return client

        return OneAttemptUnit(unit._conn, unit._unit_id).write_registers

    return bind
