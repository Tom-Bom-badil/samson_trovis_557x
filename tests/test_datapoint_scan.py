"""Static contracts for HA wiring without importing Home Assistant in CI."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "samson_trovis_557x"


def test_scan_buttons_and_root_sensor_are_connected() -> None:
    button = (COMPONENT / "button.py").read_text(encoding="utf-8")
    sensor = (COMPONENT / "sensor.py").read_text(encoding="utf-8")
    coordinator = (COMPONENT / "coordinator.py").read_text(encoding="utf-8")
    init = (COMPONENT / "__init__.py").read_text(encoding="utf-8")
    assert "ZZ - Sniffer Start / Stop (takes time!)" in button
    assert "TrovisDatapointScanButton(entry.runtime_data)" in button
    assert '"controller",\n            "button"' in button
    assert "TrovisModbusAddressScanSensor(coordinator)" in sensor
    assert '"controller",\n            "sensor"' in sensor
    assert "_unrecorded_attributes = frozenset({MATCH_ALL})" in sensor
    assert "register_scan_listener(self.async_write_ha_state)" in sensor
    assert "async_toggle_scan" in coordinator
    assert "async_stop_scan_for_unload" in init
    assert "async_modbus_write_guard" in coordinator
    assert "async_modbus_write_guard" in init
    switch = (COMPONENT / "switch.py").read_text()
    assert "TrovisExtendedDiagnosticsSwitch(coordinator)" in switch
    assert "async_setup_extended_diagnostics_entities(" in sensor
    assert "TrovisExtendedDiagnosticsSensor(" in sensor
    assert "async_prepare_diagnostics_unload" in init
    assert "async_modbus_write_guard" in switch
    assert "async_modbus_write_guard" in (COMPONENT / "select.py").read_text()
    assert "update_interval = None" in coordinator
    assert coordinator.count("update_interval = self._polling_interval") == 2
    assert "async_scan_datapoints(" in coordinator
    assert "update.analyzed - self._scan_last_progress >= 200" in coordinator
    assert "_scan_last_update" not in coordinator
    assert "Starting read-only Modbus datapoint scan" in coordinator
    assert "Modbus datapoint scan cancelled; normal polling resuming" in coordinator
    assert "Modbus datapoint scan %s after %.1f s" in coordinator
    assert "_LOGGER.warning(" in coordinator
    assert "Modbus datapoint scan report (%s)" in coordinator


def test_translations_are_complete() -> None:
    strings = json.loads((COMPONENT / "strings.json").read_text())
    english = json.loads((COMPONENT / "translations" / "en.json").read_text())
    german = json.loads((COMPONENT / "translations" / "de.json").read_text())
    assert strings == english
    for value in (strings, german):
        assert value["entity"]["button"]["datapoint_scan"]["name"]
        assert (
            value["entity"]["sensor"]["datapoint_scan"]["name"] == "ZZ - Sniffer Status"
        )
    assert strings["entity"]["button"]["datapoint_scan"]["name"] == (
        "ZZ - Sniffer Start / Stop (takes time!)"
    )
    assert german["entity"]["button"]["datapoint_scan"]["name"] == (
        "ZZ - Sniffer Start / Stop (dauert!)"
    )


def _diagnostics_coordinator_module() -> dict:
    """Load real diagnostics and poll methods, replacing only HA and transport."""
    import ast
    import asyncio
    import logging
    import runpy
    from collections.abc import Mapping
    from datetime import UTC, datetime, timedelta
    from math import isfinite
    from time import monotonic

    class CoordinatorBase:
        def __init__(self, hass, logger, *, name, config_entry, update_interval):
            self.hass = hass
            self.config_entry = config_entry
            self.update_interval = update_interval
            self.last_update_success = True

        async def _async_diagnose_illegal_address(self, error):
            pass

    class ModbusError(Exception):
        pass

    class ModbusExceptionError(ModbusError):
        pass

    class UpdateFailed(Exception):
        pass

    namespace = {
        **runpy.run_path(str(COMPONENT / "const.py")),
        **runpy.run_path(str(COMPONENT / "read_exclusions.py")),
        "CoordinatorBase": CoordinatorBase,
        "ModbusError": ModbusError,
        "ModbusExceptionError": ModbusExceptionError,
        "UpdateFailed": UpdateFailed,
        "HomeAssistantError": RuntimeError,
        "asyncio": asyncio,
        "datetime": datetime,
        "UTC": UTC,
        "timedelta": timedelta,
        "monotonic": monotonic,
        "Mapping": Mapping,
        "isfinite": isfinite,
        "_LOGGER": logging.getLogger(__name__),
        "_DEV_LOGGER": logging.getLogger(__name__),
        "CONF_AUTO_EXCLUSIONS_FIRMWARE": "auto_exclusions_firmware",
        "DEFAULT_TIMING_OPTIONS": {
            "modbus_timeout": 5.0,
            "modbus_connect_delay": 0.0,
            "modbus_message_spacing": 0.2,
        },
    }

    def execute(nodes):
        future = ast.parse("from __future__ import annotations").body
        exec(
            compile(
                ast.Module(body=future + nodes, type_ignores=[]),
                "<diagnostic tests>",
                "exec",
            ),
            namespace,
        )

    for filename, names in (
        ("exclusion_state.py", {"option_parts"}),
        ("timing.py", {"_seconds", "modbus_timing"}),
        ("__init__.py", {"async_remove_entry"}),
    ):
        tree = ast.parse((COMPONENT / filename).read_text())
        execute([node for node in tree.body if getattr(node, "name", "") in names])

    tree = ast.parse((COMPONENT / "coordinator.py").read_text())
    coordinator = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "TrovisCoordinator"
    )
    coordinator.bases = [ast.Name(id="CoordinatorBase", ctx=ast.Load())]
    methods = {
        "__init__",
        "_communication_summary",
        "extended_diagnostics_enabled",
        "async_set_extended_diagnostics_enabled",
        "async_register_diagnostics_entities",
        "async_prepare_diagnostics_unload",
        "resume_diagnostics_after_failed_unload",
        "_async_reset_extended_diagnostics",
        "register_diagnostics_listener",
        "_notify_diagnostics",
        "_record_poll_result",
        "_format_read_ranges",
        "diagnostic_summary",
        "_async_update_data",
    }
    coordinator.body = [
        node for node in coordinator.body if getattr(node, "name", "") in methods
    ]
    execute([ast.fix_missing_locations(coordinator)])
    return namespace


def test_live_diagnostics_summary() -> None:
    import asyncio
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    module = _diagnostics_coordinator_module()
    coordinator_type = module["TrovisCoordinator"]
    hass = SimpleNamespace(data={})
    entry = SimpleNamespace(
        entry_id="test-controller",
        title="private title",
        data={
            "type": "serial",
            "device": "socket://private-host:1234",
            "unit_id": 246,
            "baudrate": 19200,
            "bytesize": 8,
            "parity": "N",
            "stopbits": 1,
            "access_code": 9876,
        },
        options={
            "auto_exclusions_firmware": 241,
            "excluded_registers": {"manual": "6", "auto": "13"},
            "excluded_coils": {"manual": "5", "auto": ""},
            "modbus_timeout": 3,
            "modbus_connect_delay": 0,
            "modbus_message_spacing": 0.1,
        },
    )
    device = SimpleNamespace(
        model=5573,
        firmware_reference=241,
        info=SimpleNamespace(
            firmware_version="2.41",
            hardware_version="1.00",
            system_code=4.0,
            register_ranges=((0, 5), (9, 30), (31, 32)),
            coil_ranges=((0, 4), (8, 8)),
        ),
        detected_sensors={"af1", "vf1"},
        excluded_registers={6, 13},
        excluded_coils={5},
        async_update=AsyncMock(),
    )
    versions = {
        "integration_version": "v2027.01.1",
        "library_version": "3.3.5",
        "modbus_connection_version": "4.12.8",
        "tmodbus_version": "1.1.0",
    }
    coordinator = coordinator_type(
        hass, entry, device, polling_interval=timedelta(seconds=30)
    )

    def summary():
        return coordinator.diagnostic_summary(versions)

    assert not coordinator.extended_diagnostics_enabled
    assert summary() is None
    # Polling runs normally even without diagnostics. Activating only formats
    # local state; it never schedules a second read.
    assert asyncio.run(coordinator._async_update_data()) is device
    device.async_update.assert_awaited_once()
    assert summary() is None
    notifications = []
    second_listener = []
    remove_first = coordinator.register_diagnostics_listener(
        lambda: notifications.append(coordinator.extended_diagnostics_enabled)
    )
    remove_second = coordinator.register_diagnostics_listener(
        lambda: second_listener.append(coordinator.extended_diagnostics_enabled)
    )
    asyncio.run(coordinator.async_set_extended_diagnostics_enabled(True))
    asyncio.run(coordinator.async_set_extended_diagnostics_enabled(True))
    assert notifications == second_listener == [True]
    remove_second()
    remove_first()
    device.async_update.assert_awaited_once()
    initial = summary()
    for expected in (
        "Controller: TROVIS 5573",
        "Firmware: 2.41",
        "System: 4.0",
        "Detected sensors: af1, vf1",
        "modbus-connection: 4.12.8",
        "Transport: Modbus/RTU over TCP",
        "Serial settings: 19200 baud, 8N1",
        "Timeout: 3 s",
        "Message spacing: 0.1 s",
        "Polling interval: 30 s",
        "0-5, 9-30, 31-32",
        "0-4, 8",
        "Register exclusions (configured manual): 6",
        "Register exclusions (configured auto): 13",
        "Coil exclusions (configured manual): 5",
        "Status: Successful",
        "MANUAL REGISTER QUERIES\n-----------------------\n(none)",
        "MANUAL COIL QUERIES\n-------------------\n(none)",
    ):
        assert expected in initial, (expected, initial)
    assert "Effective readable ranges" not in initial
    assert "exclusions (effective)" not in initial
    assert "private" not in initial
    assert "9876" not in initial
    assert "Duration:" in summary()
    device.async_update.assert_awaited_once()
    last_success = coordinator._last_successful_poll_at
    assert last_success is not None

    error = module["ModbusExceptionError"]("secret-host")
    error.exception_code = 2
    error.block = SimpleNamespace(space="holding", address=13, count=2)
    device.async_update.side_effect = error
    notifications = []
    unsubscribe = coordinator.register_diagnostics_listener(
        lambda: notifications.append(summary())
    )
    for attempt in range(2):
        try:
            asyncio.run(coordinator._async_update_data())
        except module["UpdateFailed"]:
            pass
        else:
            raise AssertionError("A failed read must still fail")
        assert "Status: Failed" in summary()
        assert "ModbusExceptionError (0x02), holding PDU 13-14" in summary()
        assert "secret-host" not in summary()
        assert coordinator._last_successful_poll_at == last_success
        assert len(notifications) == attempt
        coordinator.last_update_success = False
    unsubscribe()
    asyncio.run(coordinator.async_set_extended_diagnostics_enabled(False))
    assert summary() is None
    asyncio.run(coordinator.async_set_extended_diagnostics_enabled(True))
    assert "Status: Failed" in summary()
    coordinator._scan_active = True
    paused = summary()
    assert asyncio.run(coordinator._async_update_data()) is device
    assert summary() == paused
    assert device.async_update.await_count == 3

    # Future manual queries will append to these lists, not to the cache.
    coordinator._diagnostic_queries["registers"].append("query 1")
    coordinator._diagnostic_queries["coils"].append("query 2")
    reloaded = coordinator_type(hass, entry, device)
    assert reloaded.extended_diagnostics_enabled
    assert "query 1" in reloaded.diagnostic_summary(versions)
    assert "query 2" in reloaded.diagnostic_summary(versions)
    asyncio.run(reloaded.async_set_extended_diagnostics_enabled(False))
    assert reloaded.diagnostic_summary(versions) is None
    asyncio.run(reloaded.async_set_extended_diagnostics_enabled(True))
    assert "query 1" in reloaded.diagnostic_summary(versions)
    other_entry = SimpleNamespace(**{**vars(entry), "entry_id": "other-controller"})
    other = coordinator_type(hass, other_entry, device)
    assert not other.extended_diagnostics_enabled
    asyncio.run(other.async_set_extended_diagnostics_enabled(True))
    assert "query 1" not in other.diagnostic_summary(versions)
    fresh = coordinator_type(SimpleNamespace(data={}), entry, device)
    assert not fresh.extended_diagnostics_enabled
    asyncio.run(fresh.async_set_extended_diagnostics_enabled(True))
    assert "query 1" not in fresh.diagnostic_summary(versions)
    asyncio.run(module["async_remove_entry"](hass, entry))
    newly_added = coordinator_type(hass, entry, device)
    assert not newly_added.extended_diagnostics_enabled
    asyncio.run(newly_added.async_set_extended_diagnostics_enabled(True))
    assert "query 1" not in newly_added.diagnostic_summary(versions)
    assert other_entry.entry_id in hass.data[module["DIAGNOSTICS_SESSION_STATE"]]


def test_dynamic_diagnostics_toggle_is_serialized_and_unload_safe() -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    module = _diagnostics_coordinator_module()
    coordinator = module["TrovisCoordinator"](
        SimpleNamespace(data={}),
        SimpleNamespace(
            entry_id="test-controller",
            title="test-controller",
            data={"type": "tcp", "unit_id": 246},
            options={},
        ),
        SimpleNamespace(async_update=AsyncMock()),
    )

    async def exercise():
        calls = []
        adding = asyncio.Event()
        finish_add = asyncio.Event()

        async def handler(enabled):
            calls.append(enabled)
            if enabled:
                adding.set()
                await finish_add.wait()

        remove = await coordinator.async_register_diagnostics_entities(handler)
        assert calls == [False]
        turn_on = asyncio.create_task(
            coordinator.async_set_extended_diagnostics_enabled(True)
        )
        await adding.wait()
        turn_off = asyncio.create_task(
            coordinator.async_set_extended_diagnostics_enabled(False)
        )
        await asyncio.sleep(0)
        assert calls == [False, True]
        assert not turn_off.done()
        finish_add.set()
        await asyncio.gather(turn_on, turn_off)
        assert calls == [False, True, False]
        assert not coordinator.extended_diagnostics_enabled
        remove()

        async def failing_handler(enabled):
            calls.append(enabled)
            if enabled:
                raise RuntimeError("Could not add entity")

        unsubscribe = await coordinator.async_register_diagnostics_entities(
            failing_handler
        )
        try:
            await coordinator.async_set_extended_diagnostics_enabled(True)
        except RuntimeError as err:
            assert str(err) == "Could not add entity"
        else:
            raise AssertionError("Activation failure must be propagated")
        assert not coordinator.extended_diagnostics_enabled
        assert calls[-3:] == [False, True, False]
        unsubscribe()

        await coordinator.async_prepare_diagnostics_unload()
        try:
            await coordinator.async_set_extended_diagnostics_enabled(True)
        except RuntimeError as err:
            assert "unloaded" in str(err)
        else:
            raise AssertionError("No new diagnostics may be added during unload")
        coordinator.resume_diagnostics_after_failed_unload()
        await coordinator.async_set_extended_diagnostics_enabled(True)
        assert coordinator.extended_diagnostics_enabled

        # A registry/entity failure while restoring an opted-in config entry
        # on reload must not prevent the regular platform from setting up.
        remove_failed_setup = await coordinator.async_register_diagnostics_entities(
            failing_handler
        )
        assert calls[-2:] == [True, False]
        assert not coordinator.extended_diagnostics_enabled
        remove_failed_setup()

    asyncio.run(exercise())
    coordinator.device.async_update.assert_not_awaited()
