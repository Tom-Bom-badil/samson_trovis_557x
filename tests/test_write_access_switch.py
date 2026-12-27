"""Exercise the write access switch and coordinator without Home Assistant."""

from __future__ import annotations

import ast
import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

_COMPONENT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "samson_trovis_557x"
)


class TrovisWriteAccessError(Exception):
    """Stand-in for the library exception."""


class HomeAssistantError(Exception):
    """Stand-in for the HA service error."""


def _load_methods(file, name, methods):
    tree = ast.parse((_COMPONENT / file).read_text(encoding="utf-8"))
    cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == name
    )
    cls.bases.clear()
    cls.body = [
        node
        for node in cls.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name in methods
    ]
    namespace = {
        "asyncio": asyncio,
        "asynccontextmanager": asynccontextmanager,
        "HomeAssistantError": HomeAssistantError,
        "TrovisWriteAccessError": TrovisWriteAccessError,
        "_LOGGER": logging.getLogger(__name__),
    }
    code = ast.Module(body=[cls], type_ignores=[])
    exec(compile(code, file, "exec"), namespace)
    return namespace[name]


@pytest.fixture
def switch():
    coordinator = _load_methods(
        "coordinator.py",
        "TrovisCoordinator",
        {
            "writing_enabled",
            "revoke_write_access",
            "_revoke_device_writing",
            "async_modbus_write_guard",
            "_async_bus_guard",
            "async_stop_scan_for_unload",
        },
    )()
    entity = _load_methods(
        "switch.py",
        "TrovisWriteAccessSwitch",
        {"is_on", "async_turn_on", "async_turn_off", "extra_state_attributes"},
    )()
    entity.coordinator = coordinator
    entity._last_disable_result = None
    coordinator.local_write_lock = False
    coordinator._scan_unloading = False
    coordinator._scan_active = False
    coordinator._scan_task = None
    coordinator._write_generation = coordinator._granted_generation = 0
    coordinator._write_access_timeout = 1
    coordinator._write_reset_pending = False
    coordinator._modbus_lock = asyncio.Lock()
    coordinator.access_code = 1
    coordinator.device = SimpleNamespace(writing_enabled=True)
    coordinator.published = []
    coordinator.async_update_listeners = lambda: coordinator.published.append(
        entity.is_on
    )
    return entity


@pytest.mark.parametrize("confirmed", [True, False])
def test_turn_off_publishes_local_state_and_warns_only_if_unconfirmed(
    confirmed, caplog, switch
):
    """Keep the service call successful and distinguish an unconfirmed reset."""
    coordinator = switch.coordinator
    device = coordinator.device

    async def disable():
        assert coordinator.published == [False]
        assert not switch.is_on
        device.writing_enabled = False
        if not confirmed:
            raise TrovisWriteAccessError("private diagnostic")

    device.async_disable_writing = AsyncMock(side_effect=disable)
    with caplog.at_level(logging.WARNING):
        asyncio.run(switch.async_turn_off())

    device.async_disable_writing.assert_awaited_once()
    assert coordinator.published == ([False, False] if confirmed else [False])
    assert switch.extra_state_attributes["last_disable_result"] == (
        "controller_confirmed" if confirmed else "unconfirmed"
    )
    if confirmed:
        assert not caplog.records
    else:
        assert len(caplog.records) == 1
        assert "did not confirm resetting TROVIS write access" in caplog.text
        assert "disabling the HA write gate only" in caplog.text
        assert "private diagnostic" not in caplog.text


@pytest.mark.parametrize("has_revoke", [False, True])
def test_local_only_off_does_not_wait_or_touch_bus(switch, has_revoke):
    co = switch.coordinator
    co.local_write_lock = True
    co.device.async_disable_writing = AsyncMock()
    if has_revoke:
        co.device.revoke_local_writing = Mock(
            side_effect=lambda: setattr(co.device, "writing_enabled", False)
        )

    async def run():
        async with co._modbus_lock:
            await asyncio.wait_for(switch.async_turn_off(), 1)
            assert not switch.is_on
            assert co.published == [False]
        co.device.async_disable_writing.assert_not_called()
        assert switch.extra_state_attributes["last_disable_result"] == "local_only"
        if has_revoke:
            co.device.revoke_local_writing.assert_called_once_with()
        else:
            assert co.device.writing_enabled
        for action in ("write", "mode"):
            with pytest.raises(HomeAssistantError):
                async with co.async_modbus_write_guard(action=action):
                    pytest.fail("write after local OFF")
        co.device.async_enable_writing = AsyncMock(
            side_effect=lambda **kwargs: setattr(co.device, "writing_enabled", True)
        )
        await switch.async_turn_on()
        assert switch.is_on
        assert not switch.extra_state_attributes
        co.device.async_enable_writing.assert_awaited_once()
        async with co.async_modbus_write_guard(action="mode"):
            assert co._modbus_lock.locked()

    asyncio.run(run())


def test_enable_attempt_clears_previous_confirmation(switch):
    co = switch.coordinator
    co.device.async_disable_writing = AsyncMock()
    co.device.async_enable_writing = AsyncMock(side_effect=TrovisWriteAccessError)
    assert not switch.extra_state_attributes
    asyncio.run(switch.async_turn_off())
    assert switch.extra_state_attributes == {
        "last_disable_result": "controller_confirmed"
    }
    with pytest.raises(HomeAssistantError):
        asyncio.run(switch.async_turn_on())
    assert not switch.extra_state_attributes


def test_reload_prevents_queued_mode_writes_from_previous_options(switch):
    co = switch.coordinator

    async def change_mode():
        async with co.async_modbus_write_guard(action="mode"):
            pytest.fail("stale mode change after reload")

    async def run():
        async with co._modbus_lock:
            pending = asyncio.create_task(change_mode())
            await asyncio.sleep(0)
            co._scan_unloading = True
        with pytest.raises(HomeAssistantError, match="unload"):
            await pending

    asyncio.run(run())


def test_local_only_off_invalidates_late_enable_and_queued_mode(switch):
    co = switch.coordinator
    co.local_write_lock = True

    async def change_mode():
        async with co.async_modbus_write_guard(action="mode"):
            pytest.fail("queued mode change after local OFF")

    async def run():
        async with co._modbus_lock:
            queued = asyncio.create_task(change_mode())
            await asyncio.sleep(0)
            await switch.async_turn_off()
        with pytest.raises(HomeAssistantError):
            await queued

        async def late_enable(**kwargs):
            await switch.async_turn_off()
            co.device.writing_enabled = True

        co.device.async_enable_writing = late_enable
        with pytest.raises(HomeAssistantError):
            await switch.async_turn_on()
        assert not switch.is_on

    asyncio.run(asyncio.wait_for(run(), 1))


def test_off_invalidates_queued_writes_and_enables(switch):
    """An earlier request may win the lock after OFF has revoked permission."""
    co = switch.coordinator
    co.device.async_enable_writing = AsyncMock()
    co.device.async_disable_writing = AsyncMock()

    async def edit():
        async with co.async_modbus_write_guard():
            pytest.fail("stale edit sent")

    async def run():
        async with co._modbus_lock:
            pending = [asyncio.create_task(fn()) for fn in (edit, switch.async_turn_on)]
            await asyncio.sleep(0)
            off = asyncio.create_task(switch.async_turn_off())
            await asyncio.sleep(0)
            assert not switch.is_on
        for task in pending:
            with pytest.raises(HomeAssistantError):
                await task
        await off
        co.device.async_enable_writing.assert_not_awaited()
        co.device.async_disable_writing.assert_awaited_once()
        await switch.async_turn_on()
        assert switch.is_on
        async with co.async_modbus_write_guard():
            assert co._modbus_lock.locked()

    asyncio.run(run())


def test_cancelled_off_does_not_restore_late_enable(switch):
    co = switch.coordinator

    async def enable(**kwargs):
        off = asyncio.create_task(switch.async_turn_off())
        await asyncio.sleep(0)
        off.cancel()
        with pytest.raises(asyncio.CancelledError):
            await off
        co.device.writing_enabled = True

    co.device.async_enable_writing = enable
    with pytest.raises(HomeAssistantError):
        asyncio.run(switch.async_turn_on())
    assert not switch.is_on
    assert not co._modbus_lock.locked()


def test_rejected_enable_masks_previous_device_grant(switch):
    co = switch.coordinator
    co.device.async_enable_writing = AsyncMock(side_effect=TrovisWriteAccessError)
    with pytest.raises(HomeAssistantError):
        asyncio.run(switch.async_turn_on())
    assert co.device.writing_enabled
    assert co.published == [False]
    assert not switch.is_on


def test_duplicate_off_supersedes_intervening_enable(switch):
    """OFF, ON, OFF during a poll must leave the gate closed with one reset."""
    co = switch.coordinator
    co.device.async_disable_writing = AsyncMock()
    co.device.async_enable_writing = AsyncMock()

    async def run():
        async with co._modbus_lock:
            off = asyncio.create_task(switch.async_turn_off())
            await asyncio.sleep(0)
            on = asyncio.create_task(switch.async_turn_on())
            await asyncio.sleep(0)
            with pytest.raises(HomeAssistantError, match="reset in progress"):
                await switch.async_turn_off()
        await off
        with pytest.raises(HomeAssistantError, match="changed while waiting"):
            await on
        co.device.async_disable_writing.assert_awaited_once()
        co.device.async_enable_writing.assert_not_awaited()
        assert not switch.is_on

    asyncio.run(run())


def test_waiting_reset_expires_without_sending_or_releasing_poll_lock(switch):
    co = switch.coordinator
    co.device.async_disable_writing = AsyncMock()
    co._write_access_timeout = 0.02

    async def run():
        async with co._modbus_lock:
            off = asyncio.create_task(switch.async_turn_off())
            await asyncio.sleep(0)
            assert not switch.is_on
            with pytest.raises(HomeAssistantError):
                await switch.async_turn_off()
            await off
            assert co._modbus_lock.locked()
        co.device.async_disable_writing.assert_not_awaited()
        assert not co._write_reset_pending

    asyncio.run(asyncio.wait_for(run(), 1))


def test_queued_enable_timeout_cannot_keep_old_permission(switch):
    co = switch.coordinator
    co._write_access_timeout = 0.01
    co.device.async_enable_writing = AsyncMock()

    async def run():
        async with co._modbus_lock:
            with pytest.raises(HomeAssistantError):
                await switch.async_turn_on()
        co.device.async_enable_writing.assert_not_awaited()
        assert not switch.is_on

    asyncio.run(asyncio.wait_for(run(), 1))


@pytest.mark.parametrize("enable", [False, True])
def test_stalled_access_change_releases_bus(switch, enable, caplog):
    co = switch.coordinator
    co._write_access_timeout = 0.01

    async def stall(**kwargs):
        await asyncio.Future()

    co.device.async_enable_writing = co.device.async_disable_writing = stall

    async def run():
        if enable:
            with pytest.raises(HomeAssistantError):
                await switch.async_turn_on()
        else:
            await switch.async_turn_off()
            assert "did not confirm resetting TROVIS write access" in caplog.text
        assert not switch.is_on
        assert not co._modbus_lock.locked()
        async with co.async_modbus_write_guard(action="mode"):
            assert co._modbus_lock.locked()

    asyncio.run(asyncio.wait_for(run(), 1))


@pytest.mark.parametrize("has_revoke", [False, True])
def test_unload_revokes_immediately_and_drains_current_write(switch, has_revoke):
    """Stop admitting work before waiting for the last owner of the bus."""
    co = switch.coordinator
    if has_revoke:
        co.device.revoke_local_writing = Mock()

    async def run():
        async with co.async_modbus_write_guard():
            unload = asyncio.create_task(co.async_stop_scan_for_unload())
            await asyncio.sleep(0)
            assert not switch.is_on and co.published == [False]
            assert not unload.done()
            if has_revoke:
                co.device.revoke_local_writing.assert_called_once_with()
            with pytest.raises(HomeAssistantError, match="unload"):
                async with co.async_modbus_write_guard(action="mode"):
                    pytest.fail("unloading must block exempt mode writes too")
        assert await unload
        assert not co._modbus_lock.locked()

    asyncio.run(asyncio.wait_for(run(), 1))


def test_unload_timeout_preserves_active_lock_and_closed_gate(switch, monkeypatch):
    co = switch.coordinator
    timeout = asyncio.timeout
    monkeypatch.setattr(asyncio, "timeout", lambda _: timeout(0.01))

    async def run():
        async with co._modbus_lock:
            assert await co.async_stop_scan_for_unload() is False
            assert not switch.is_on and co._modbus_lock.locked()
        assert await co.async_stop_scan_for_unload() is True

    asyncio.run(asyncio.wait_for(run(), 1))


def test_reenable_publishes_revocation_while_waiting_for_poll(switch):
    co = switch.coordinator
    co.device.async_enable_writing = AsyncMock()

    async def run():
        async with co._modbus_lock:
            enable = asyncio.create_task(switch.async_turn_on())
            await asyncio.sleep(0)
            assert not switch.is_on
            assert co.published == [False]
        await enable
        assert co.published == [False, True]

    asyncio.run(asyncio.wait_for(run(), 1))


@pytest.mark.parametrize("drained", [False, True])
def test_failed_unload_never_restores_stale_access(switch, drained):
    """Keep the former entry closed even if some platforms cannot unload."""
    tree = ast.parse((_COMPONENT / "__init__.py").read_text(encoding="utf-8"))
    tree.body = [
        n
        for n in tree.body
        if isinstance(n, ast.ImportFrom)
        and n.module == "__future__"
        or isinstance(n, ast.AsyncFunctionDef)
        and n.name == "async_unload_entry"
    ]
    ns = {"PLATFORMS": ()}
    exec(compile(tree, "__init__.py", "exec"), ns)
    unload = AsyncMock(return_value=False)
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_unload_platforms=unload)
    )
    co = switch.coordinator
    entry = SimpleNamespace(runtime_data=co)

    async def run():
        if not drained:
            co.async_stop_scan_for_unload = AsyncMock(return_value=False)
        assert not await ns["async_unload_entry"](hass, entry)
        if not drained:
            unload.assert_not_awaited()
            return
        unload.assert_awaited_once()
        assert co.device.writing_enabled  # older library without local revoke
        assert not switch.is_on
        with pytest.raises(HomeAssistantError, match="unload"):
            await switch.async_turn_on()

    asyncio.run(asyncio.wait_for(run(), 1))
