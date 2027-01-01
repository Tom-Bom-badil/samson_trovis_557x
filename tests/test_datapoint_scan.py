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
    assert (
        '"datapoint_scan": lambda: TrovisDatapointScanButton(entry.runtime_data)'
        in button
    )
    assert '"controller",\n            "button"' in button
    assert (
        '"datapoint_scan": lambda: TrovisModbusAddressScanSensor(coordinator)' in sensor
    )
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
        for key in ("diagnostics_read_registers", "diagnostics_read_coils"):
            assert value["entity"]["button"][key]["name"]
        assert value["entity"]["text"]["diagnostics_addresses"]["name"]
    assert (
        strings["entity"]["sensor"]["datapoint_scan"]["name"] == "ZZ - Sniffer Status"
    )
    assert strings["entity"]["button"]["datapoint_scan"]["name"] == (
        "ZZ - Sniffer Start / Stop (takes time!)"
    )
    assert german["entity"]["button"]["datapoint_scan"]["name"] == (
        "Diagnose - Sniffer starten"
    )
    assert (
        german["entity"]["sensor"]["datapoint_scan"]["name"]
        == "Diagnose - Sniffer status"
    )
    assert (
        german["entity"]["button"]["diagnostics_read_coils"]["name"]
        == "Diagnose - Coils lesen"
    )
    assert (
        german["entity"]["button"]["diagnostics_read_registers"]["name"]
        == "Diagnose - Register lesen"
    )
    assert german["entity"]["text"]["diagnostics_addresses"]["name"] == (
        "Diagnose - Adressen eingeben (max. 100; 0-basiert, z.B. '3,5-6,8')"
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

        def async_set_updated_data(self, data):
            self.data = data

        async def async_refresh(self):
            await self._async_update_data()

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
        "REGISTER_REFERENCE_BASE": 40001,
        "REGISTER_REFERENCE_MAX": 99999,
        "DEFAULT_BLOCK_SIZE": 32,
        "REGISTER_COUNT": 10000,
        "COIL_COUNT": 10000,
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
        "_diagnostic_error",
        "_format_last_poll",
        "_diagnostic_identity_key",
        "_build_diagnostic_context",
        "diagnostic_attributes",
        "diagnostic_address_list",
        "set_diagnostic_address_list",
        "_diagnostic_read_blocks",
        "_diagnostic_address_label",
        "async_read_diagnostic_addresses",
        "_async_read_diagnostic_blocks",
        "async_wait_for_diagnostics_queries",
        "_async_update_data",
        "scan_active",
        "register_scan_listener",
        "_notify_scan",
        "_request_scan_cancellation",
        "async_toggle_scan",
        "_scan_progress",
        "_async_run_scan",
        "async_stop_scan_for_unload",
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
        return coordinator.diagnostic_attributes(versions)["summary"]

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
    attributes = coordinator.diagnostic_attributes(versions)
    assert attributes["last_poll"] in initial
    assert attributes["register_queries"] == attributes["coil_queries"] == ""
    static_context = coordinator._diagnostic_static_summary
    assert static_context is not None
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
        assert coordinator._diagnostic_static_summary is static_context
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

    # Independent session histories survive only entry reloads.
    coordinator._diagnostic_queries["registers"] = "query 1"
    coordinator._diagnostic_queries["coils"] = "query 2"
    reloaded = coordinator_type(hass, entry, device)
    assert reloaded.extended_diagnostics_enabled
    assert "query 1" in reloaded.diagnostic_attributes(versions)["summary"]
    assert "query 2" in reloaded.diagnostic_attributes(versions)["summary"]
    asyncio.run(reloaded.async_set_extended_diagnostics_enabled(False))
    assert reloaded.diagnostic_attributes(versions)["summary"] is None
    asyncio.run(reloaded.async_set_extended_diagnostics_enabled(True))
    assert "query 1" in reloaded.diagnostic_attributes(versions)["summary"]
    other_entry = SimpleNamespace(**{**vars(entry), "entry_id": "other-controller"})
    other = coordinator_type(hass, other_entry, device)
    assert not other.extended_diagnostics_enabled
    asyncio.run(other.async_set_extended_diagnostics_enabled(True))
    assert "query 1" not in other.diagnostic_attributes(versions)["summary"]
    fresh = coordinator_type(SimpleNamespace(data={}), entry, device)
    assert not fresh.extended_diagnostics_enabled
    asyncio.run(fresh.async_set_extended_diagnostics_enabled(True))
    assert "query 1" not in fresh.diagnostic_attributes(versions)["summary"]
    asyncio.run(module["async_remove_entry"](hass, entry))
    newly_added = coordinator_type(hass, entry, device)
    assert not newly_added.extended_diagnostics_enabled
    asyncio.run(newly_added.async_set_extended_diagnostics_enabled(True))
    assert "query 1" not in newly_added.diagnostic_attributes(versions)["summary"]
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


def test_manual_diagnostic_queries_are_read_only_session_history() -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import pytest

    module = _diagnostics_coordinator_module()
    error = module["ModbusExceptionError"]("secret endpoint")
    error.exception_code = 2
    error.block = None

    async def registers(address, count):
        if address <= 7 < address + count:
            raise error
        return [
            65535 if pdu == 8 else 1000 + pdu for pdu in range(address, address + count)
        ]

    unit = SimpleNamespace(
        read_holding_registers=AsyncMock(side_effect=registers),
        read_coils=AsyncMock(
            side_effect=lambda address, count: [
                bool(pdu % 2) for pdu in range(address, address + count)
            ]
        ),
    )
    device = SimpleNamespace(
        _unit=unit,
        async_update=AsyncMock(),
        model=5578,
        firmware_reference=263,
        info=SimpleNamespace(
            firmware_version="2.63",
            hardware_version="1.00",
            system_code=6.1,
            register_ranges=((0, 4), (9, 20)),
            coil_ranges=((0, 4),),
        ),
        detected_sensors={"af1"},
        excluded_registers={5, 6, 7, 8, 144},
        excluded_coils={5},
    )
    hass = SimpleNamespace(data={})
    entry = SimpleNamespace(
        entry_id="test-controller",
        title="test-controller",
        data={"type": "tcp", "unit_id": 246},
        options={},
    )
    coordinator_type = module["TrovisCoordinator"]
    coordinator = coordinator_type(hass, entry, device)
    versions = {
        "integration_version": "v2027.01.1",
        "library_version": "3.3.5",
        "modbus_connection_version": "4.12.8",
        "tmodbus_version": "1.1.0",
    }

    async def exercise():
        await coordinator.async_read_diagnostic_addresses("registers")
        coordinator.set_diagnostic_address_list("3,5-8,144")
        assert coordinator.diagnostic_address_list == ""
        await coordinator.async_set_extended_diagnostics_enabled(True)
        await coordinator.async_read_diagnostic_addresses("coils")
        unit.read_coils.assert_not_awaited()
        unit.read_holding_registers.assert_not_awaited()
        coordinator.set_diagnostic_address_list("3,5-8,144,6")
        assert coordinator.diagnostic_address_list == "3,5-8,144"
        with pytest.raises(RuntimeError, match="at most 100"):
            coordinator.set_diagnostic_address_list("0-100")
        assert coordinator.diagnostic_address_list == "3,5-8,144"
        initial_poll = coordinator.diagnostic_attributes(versions)["last_poll"]
        await coordinator.async_read_diagnostic_addresses("registers")
        first = coordinator.diagnostic_attributes(versions)["register_queries"]
        assert first
        for line in (
            "PDU 3 (HR40004): 1003 | 0x03EB | 0000 0011 1110 1011",
            "PDU 5 (HR40006): (redacted)",
            "PDU 6 (HR40007): 1006 | 0x03EE | 0000 0011 1110 1110",
            "PDU 7 (HR40008): Illegal data address (0x02)",
            "PDU 8 (HR40009): 65535 | 0xFFFF | 1111 1111 1111 1111",
            "PDU 144 (HR40145): (redacted)",
        ):
            assert "  " + line in first.splitlines()
        assert "secret endpoint" not in first
        assert "1005" not in first
        assert "1144" not in first
        for call in unit.read_holding_registers.await_args_list:
            start, count = call.args
            assert set(range(start, start + count)) <= {3, 5, 6, 7, 8, 144}
        await coordinator.async_read_diagnostic_addresses("registers")
        await coordinator.async_read_diagnostic_addresses("coils")
        attributes = coordinator.diagnostic_attributes(versions)
        assert attributes["register_queries"].startswith(first + "\n\n")
        assert attributes["register_queries"].count("PDU 3 (HR40004)") == 2
        coil_lines = attributes["coil_queries"].splitlines()
        assert "  PDU 5 (CL6): 1 | 0x1 | 0001" in coil_lines
        assert "  PDU 6 (CL7): 0 | 0x0 | 0000" in coil_lines
        assert len(coil_lines) == 7
        assert attributes["last_poll"] == initial_poll
        assert attributes["register_queries"] in attributes["summary"]
        assert attributes["coil_queries"] in attributes["summary"]
        assert attributes["last_poll"] in attributes["summary"]
        device.async_update.assert_not_awaited()
        assert device.excluded_registers == {5, 6, 7, 8, 144}
        assert device.excluded_coils == {5}
        assert entry.options == {}
        cached_registers = attributes["register_queries"]
        await coordinator._async_update_data()
        assert (
            coordinator.diagnostic_attributes(versions)["register_queries"]
            is cached_registers
        )
        assert (
            "Status: Successful"
            in coordinator.diagnostic_attributes(versions)["last_poll"]
        )

        unit.read_holding_registers.reset_mock()
        coordinator._scan_active = True
        with pytest.raises(RuntimeError, match="scan is running"):
            await coordinator.async_read_diagnostic_addresses("registers")
        coordinator._scan_active = False
        await coordinator.async_set_extended_diagnostics_enabled(False)
        await coordinator.async_read_diagnostic_addresses("registers")
        unit.read_holding_registers.assert_not_awaited()
        await coordinator.async_set_extended_diagnostics_enabled(True)
        assert (
            coordinator.diagnostic_attributes(versions)["register_queries"]
            is cached_registers
        )
        reloaded = coordinator_type(hass, entry, device)
        assert reloaded.diagnostic_address_list == "3,5-8,144"
        assert (
            reloaded.diagnostic_attributes(versions)["register_queries"]
            is cached_registers
        )
        fresh = coordinator_type(SimpleNamespace(data={}), entry, device)
        assert fresh.diagnostic_address_list == ""
        assert fresh.diagnostic_attributes(versions)["register_queries"] == ""
        # A failed communication stops the request, rather than retrying all
        # remaining blocks individually.
        unit.read_holding_registers.side_effect = TimeoutError("private endpoint")
        await coordinator.async_read_diagnostic_addresses("registers")
        unit.read_holding_registers.assert_awaited_once_with(3, 1)
        result = coordinator.diagnostic_attributes(versions)["register_queries"]
        assert "Stopped on communication error" in result
        assert "private endpoint" not in result
        await coordinator.async_prepare_diagnostics_unload()
        await coordinator.async_wait_for_diagnostics_queries()
        await coordinator.async_read_diagnostic_addresses("registers")
        assert unit.read_holding_registers.await_count == 1

    asyncio.run(exercise())


def test_diagnostics_query_entities_share_the_opt_in_gate() -> None:
    text = (COMPONENT / "text.py").read_text()
    button = (COMPONENT / "button.py").read_text()
    assert "async_setup_extended_diagnostics_entities(" in text
    assert "async_setup_extended_diagnostics_entities(" in button
    assert "set_diagnostic_address_list(value)" in text
    assert "async_read_diagnostic_addresses(self._space)" in button
    assert "self.coordinator.extended_diagnostics_enabled" in text
    assert "self.coordinator.extended_diagnostics_enabled" in button
    assert '"diagnostics_addresses", "controller", "text"' in text


def test_scan_is_opt_in_and_disabling_restores_polling() -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    module = _diagnostics_coordinator_module()
    device = SimpleNamespace(
        model=5578,
        info=SimpleNamespace(
            firmware_version="2.63", hardware_version="1.00", system_code=6.1
        ),
        firmware_reference=263,
        _unit=object(),
        async_update=AsyncMock(),
    )

    def background_task(hass, coro, *, name, eager_start):
        return asyncio.create_task(coro, name=name)

    coordinator = module["TrovisCoordinator"](
        SimpleNamespace(data={}),
        SimpleNamespace(
            entry_id="test-controller",
            title="test-controller",
            data={"type": "tcp", "unit_id": 246},
            options={},
            async_create_background_task=background_task,
        ),
        device,
    )

    async def exercise():
        started = asyncio.Event()
        finish = asyncio.Event()

        async def scan(*args, **kwargs):
            started.set()
            await finish.wait()
            return SimpleNamespace(
                status="Complete", report="Scan report", requests=10, elapsed_seconds=1
            )

        module["async_scan_datapoints"] = AsyncMock(side_effect=scan)
        coordinator.async_toggle_scan()
        assert coordinator._scan_task is None
        assert not coordinator.scan_active

        await coordinator.async_set_extended_diagnostics_enabled(True)
        coordinator.async_toggle_scan()
        task = coordinator._scan_task
        assert task is not None
        assert coordinator.scan_active
        assert coordinator.update_interval is None
        await started.wait()
        finish.set()
        await task
        assert coordinator.scan_status == "Complete"
        assert coordinator.scan_report == "Scan report"
        assert not coordinator.scan_active
        assert coordinator.update_interval == coordinator._polling_interval

        await coordinator.async_set_extended_diagnostics_enabled(False)
        coordinator.async_toggle_scan()
        assert coordinator._scan_task is None
        assert coordinator.scan_report == "Scan report"
        await coordinator.async_set_extended_diagnostics_enabled(True)
        assert coordinator.scan_report == "Scan report"

        started.clear()
        finish.clear()
        coordinator.async_toggle_scan()
        task = coordinator._scan_task
        await started.wait()
        assert coordinator.scan_active
        await coordinator.async_set_extended_diagnostics_enabled(False)
        # Repeated OFF cannot double-cancel; a stale button cannot start a scan.
        await coordinator.async_set_extended_diagnostics_enabled(False)
        coordinator.async_toggle_scan()
        await task
        assert coordinator.scan_status == "Cancelled"
        assert coordinator.scan_report is None
        assert not coordinator.scan_active
        assert coordinator._scan_task is None
        assert coordinator.update_interval == coordinator._polling_interval
        assert device.async_update.await_count == 2

        await coordinator.async_set_extended_diagnostics_enabled(True)
        await coordinator.async_prepare_diagnostics_unload()
        coordinator.async_toggle_scan()
        assert coordinator._scan_task is None

    asyncio.run(exercise())
